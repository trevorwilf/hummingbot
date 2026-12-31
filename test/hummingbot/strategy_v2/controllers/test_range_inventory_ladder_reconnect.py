"""HB-8.2: what the ladder makes of an open order that is nearly filled, and of a connector that settles after a lost
connection or is not ready at all.

Unless a test says otherwise, a ladder has 300 USDT, all of it for its three buy levels.
"""
import asyncio
from pathlib import Path
from test.hummingbot.strategy_v2.controllers.test_range_inventory_ladder_out_of_range_exit import _set_prices
from test.hummingbot.strategy_v2.controllers.test_range_inventory_ladder_preflight_retry import (
    D,
    _Harness,
    _make_mdp,
    _resting,
    _terminate,
)

from hummingbot.connector.trading_rule import TradingRule
from hummingbot.core.data_type.common import OrderType, TradeType
from hummingbot.core.data_type.in_flight_order import InFlightOrder, OrderState

LEVELS = {"buy_321", "buy_318", "buy_315"}
SELL_LEVELS = {"sell_350", "sell_355", "sell_360"}
HEAL = "range_ladder_intended_vs_live_heal"  # the event of an attempt to place what is missing


class _ReconnectTestCase(_Harness):

    def a_ladder(self, quote=300, base=0, **config):
        """Its first rebuild is due."""
        self._state_path = Path(self._tmp.name) / "state.json"
        self.balances = {"XMR": [D(base), D(base)], "USDT": [D(quote), D(quote)]}
        self.mdp = _make_mdp(balances=self.balances, connector_style="nonkyc")
        self.connector = self.mdp.get_connector.return_value
        self.ctrl = self._build(self.mdp, **config)
        self._init_state(self.ctrl, owned_quote=quote, owned_base=base, seed_value=quote + 335 * base)
        self._prime(self.ctrl, self.mdp, 1000.0)
        self.ctrl._mark_side_dirty("buy", "initial_placement")
        self.ctrl._mark_side_dirty("sell", "initial_placement")

    def run_cycle(self, t):
        """All that the ladder does at this time. Only the orders of its buy levels can hold money here."""
        held = sum((e.config.amount * e.config.price for e in self.ctrl.executors_info if e.is_active), D(0))
        self.balances["USDT"][1] = self.balances["USDT"][0] - held
        return self._full(self.ctrl, self.mdp, t)

    def cycle(self, t):
        """What the ladder issues at this time: by level, the configuration of the executor."""
        configs = [action.executor_config for action in self._creates(self.run_cycle(t))]
        issued = {config.level_id: config for config in configs}
        self.assertEqual(sorted(issued), sorted(config.level_id for config in configs))  # no level twice
        return issued

    def place_all_but_one(self, t=2000.0):
        """The first rebuild, of which one level gets no executor. Returns that one."""
        issued = self.cycle(t)
        self.assertEqual(LEVELS, set(issued))
        missing = {"buy_315": issued.pop("buy_315")}
        self.ctrl.executors_info = [
            _resting(level_id, config.side, config.price, config.amount, f"e-{level_id}")
            for level_id, config in issued.items()]
        return missing

    def assert_same_amounts(self, expected, placed):
        self.assertEqual({level_id: config.amount for level_id, config in expected.items()},
                         {level_id: config.amount for level_id, config in placed.items()})


class TestAnOpenOrderThatIsNearlyFilled(_ReconnectTestCase):

    def an_order(self, executed, state=OrderState.OPEN):
        """It is for 200000 units, with a step of 0.0001."""
        order = InFlightOrder(
            client_order_id="OID-1", trading_pair="XMR-USDT", order_type=OrderType.LIMIT, trade_type=TradeType.BUY,
            amount=D(200000), price=D("0.001"), creation_timestamp=1000.0, exchange_order_id="EX-1",
            initial_state=state)
        order.executed_amount_base = D(executed)
        self.connector.trading_rules = {
            "XMR-USDT": TradingRule("XMR-USDT", min_base_amount_increment=D("0.0001"))}
        self.connector.in_flight_orders = {"OID-1": order}
        return order

    def test_no_second_ladder_is_built_beside_it(self):
        self.a_ladder()
        order = self.an_order("199999.9999")
        self.assertTrue(order.is_done)  # although the last 0.0001 can still fill

        self.assertEqual({}, self.cycle(2000.0))
        self.assertEqual(["OID-1"], self.ctrl._unowned_order_summary["client_order_ids"])

        order.current_state = OrderState.CANCELED
        self.assertEqual(LEVELS, set(self.cycle(2001.0)))

    def test_what_an_order_still_reserves(self):
        self.a_ladder()
        executor = _resting("buy_321", TradeType.BUY, "0.001", "200000", "e1")
        executor.custom_info = {"order_id": "OID-1"}
        for executed, state, remaining in (
                ("199999.9999", OrderState.OPEN, "0.0001"),
                ("199999.9999", OrderState.PARTIALLY_FILLED, "0.0001"),
                ("199999.9999", OrderState.PENDING_CANCEL, "0.0001"),
                ("0", OrderState.PENDING_CREATE, "200000"),
                ("199999.9999", OrderState.CANCELED, "0"),
                ("199999.9999", OrderState.FILLED, "0"),
                # The state can follow a moment after the last fill, and less than a step cannot fill.
                ("200000", OrderState.OPEN, "0"),
                ("199999.99995", OrderState.PARTIALLY_FILLED, "0")):
            with self.subTest(executed=executed, state=state):
                order = self.an_order(executed, state)
                price, base, _ = self.ctrl._remaining_open_order_amounts(executor)
                quote = self.ctrl._wave_reservation_of(executor, TradeType.BUY)
                self.assertEqual(D("0.001"), price)
                self.assertEqual((D(remaining), D(remaining) * D("0.001")), (base, quote))
                self.assertEqual([order] if D(remaining) else [], self.ctrl._same_pair_unowned_connector_orders())


class TestAnInterruption(_ReconnectTestCase):
    """The record of a rebuild expires after 900 seconds."""

    def test_nothing_is_placed_until_the_connector_has_settled(self):
        self.a_ladder(base=1)  # which is for its three sell levels
        self.connector.is_balance_settling = True
        for t in (2000.0, 2001.0, 3200.0):
            self.assertEqual({}, self.cycle(t))
            self.assertEqual("initial_placement", self.ctrl._buy_dirty_reason)
            self.assertEqual("initial_placement", self.ctrl._sell_dirty_reason)

        self.connector.is_balance_settling = False
        self.assertEqual(LEVELS | SELL_LEVELS, set(self.cycle(3201.0)))

    def test_the_exit_above_the_range_waits_too(self):
        # It is one order for the whole base, and does not go by the dirty flags.
        self.a_ladder(quote=0, base=1, out_of_range_action="market_exit")
        _set_prices(self.mdp, mid=370, bid=369.9, ask=370.1)
        self.connector.is_balance_settling = True
        for t in (2000.0, 2040.0):  # the price counts as above the range after 30 seconds
            self.assertEqual({}, self.cycle(t))
        self.assertEqual("above_sell_range", self.ctrl.processed_data["price_regime"])

        self.connector.is_balance_settling = False
        self.assertEqual({"sell_oob"}, set(self.cycle(2041.0)))

    def test_what_is_missing_is_placed_once_the_connector_has_settled(self):
        self.a_ladder(reconcile_max_attempts=1)
        missing = self.place_all_but_one()
        self.connector.is_balance_settling = True
        for t in (2001.0, 2301.0, 2601.0, 2901.0, 3201.0):
            self.assertEqual({}, self.cycle(t))
        self.assertEqual([], self._events(self.ctrl, HEAL))  # the one attempt is not used up

        self.connector.is_balance_settling = False
        self.assert_same_amounts(missing, self.cycle(3202.0))
        self.assertEqual([1], [event.kwargs["attempt"] for event in self._events(self.ctrl, HEAL)])

    def test_what_is_missing_is_placed_once_the_connector_is_ready(self):
        self.a_ladder()
        missing = self.place_all_but_one()
        self.mdp.ready = False  # so the ladder has no cycle
        for t in (2001.0, 2301.0, 2601.0, 2901.0, 3201.0):
            self.mdp.time.return_value = t
            asyncio.run(self.ctrl.control_task())

        self.mdp.ready = True
        self.assert_same_amounts(missing, self.cycle(3202.0))

    def test_what_is_owed_survives_wave_expiry_and_settling(self):
        self.a_ladder(reconcile_max_attempts=1)
        missing = self.place_all_but_one(2000.0)
        self.assert_same_amounts(missing, self.cycle(2001.0))
        self.assert_same_amounts(missing, self.cycle(2500.0))
        self.connector.is_balance_settling = True
        self.assertEqual({}, self.cycle(3500.0))
        self.connector.is_balance_settling = False
        self.assert_same_amounts(missing, self.cycle(3890.0))
        self.assert_same_amounts(missing, self.cycle(3901.0))
        self.assertEqual(0, self.ctrl._pace["buy_315"].attempts)  # no send or preflight drop

    def test_cancelling_goes_on(self):
        self.a_ladder()
        self.place_all_but_one()
        self.connector.is_balance_settling = True
        self.ctrl._mark_side_dirty("buy", "global_timer")

        actions = self.run_cycle(2001.0)
        self.assertEqual({"e-buy_321", "e-buy_318"}, {action.executor_id for action in self._stops(actions)})
        self.assertEqual([], self._creates(actions))

        _terminate(self.ctrl.executors_info, 2002.0)
        self.assertEqual({}, self.cycle(2003.0))
        self.connector.is_balance_settling = False
        self.assertEqual(LEVELS, set(self.cycle(2004.0)))

    def test_a_rebuild_stays_owed_while_the_price_is_below_every_level(self):
        self.a_ladder()
        self.place_all_but_one()
        self.connector.is_balance_settling = True
        self.ctrl._mark_side_dirty("buy", "global_timer")
        self.assertEqual(2, len(self._stops(self.run_cycle(2001.0))))
        _terminate(self.ctrl.executors_info, 2002.0)

        _set_prices(self.mdp, mid=315.1, bid=315, ask=315.2)  # no level is passive, and no order rests
        self.assertEqual({}, self.cycle(2003.0))
        self.assertEqual("global_timer", self.ctrl._buy_dirty_reason)

        _set_prices(self.mdp, mid=335, bid=334.9, ask=335.1)
        self.connector.is_balance_settling = False
        self.assertEqual(LEVELS, set(self.cycle(2004.0)))

    def test_a_refresh_of_resting_orders_stays_owed_while_the_price_is_below_every_level(self):
        self.a_ladder()
        self.place_all_but_one()
        self.connector.is_balance_settling = True
        self.ctrl._mark_side_dirty("buy", "global_timer")
        _set_prices(self.mdp, mid=315.1, bid=315, ask=315.2)
        self.assertEqual([], self.run_cycle(2001.0))  # there is nothing to put in the place of the two orders
        self.assertEqual("global_timer", self.ctrl._buy_dirty_reason)

        _set_prices(self.mdp, mid=335, bid=334.9, ask=335.1)
        self.connector.is_balance_settling = False
        self.assertEqual(2, len(self._stops(self.run_cycle(2002.0))))

    def test_what_a_sale_has_brought_is_placed_once_the_balance_shows_it(self):
        self.a_ladder()
        self.ctrl.executors_info = [
            _resting(level_id, config.side, config.price, config.amount, f"e-{level_id}")
            for level_id, config in self.cycle(2000.0).items()]
        self.connector.is_balance_settling = True
        self.ctrl._state["owned_quote"] = "600"
        self.ctrl._mark_side_dirty("buy", "sell_fill")
        self.assertEqual([], self.run_cycle(2001.0))  # with the old balance the orders are as they should be
        self.assertEqual("sell_fill", self.ctrl._buy_dirty_reason)

        self.balances["USDT"][0] = D(600)
        self.connector.is_balance_settling = False
        self.assertEqual({f"e-{level_id}" for level_id in LEVELS},
                         {action.executor_id for action in self._stops(self.run_cycle(2002.0))})
