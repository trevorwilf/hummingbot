"""HB-8.2: what the ladder makes of an open order that is nearly filled, and of a connector that settles after a lost
connection or is not ready at all.

Every ladder here has 300 USDT, all of it for its three buy levels.
"""
import asyncio
from pathlib import Path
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
HEAL = "range_ladder_intended_vs_live_heal"  # the event of an attempt to place what is missing


class _ReconnectTestCase(_Harness):

    def a_ladder(self, **config):
        """Its first rebuild is due."""
        self._state_path = Path(self._tmp.name) / "state.json"
        self.balances = {"XMR": [D(0), D(0)], "USDT": [D(300), D(300)]}
        self.mdp = _make_mdp(balances=self.balances, connector_style="nonkyc")
        self.connector = self.mdp.get_connector.return_value
        self.ctrl = self._build(self.mdp, **config)
        self._init_state(self.ctrl, owned_quote=300, owned_base=0, seed_value=300)
        self._prime(self.ctrl, self.mdp, 1000.0)
        self.ctrl._mark_side_dirty("buy", "initial_placement")

    def run_cycle(self, t):
        held = sum((e.config.amount * e.config.price for e in self.ctrl.executors_info if e.is_active), D(0))
        self.balances["USDT"][1] = self.balances["USDT"][0] - held
        return self._full(self.ctrl, self.mdp, t)

    def cycle(self, t):
        """What the ladder buys at this time: by level, the configuration of the executor."""
        return {action.executor_config.level_id: action.executor_config for action in self._creates(self.run_cycle(t))
                if action.executor_config.side == TradeType.BUY}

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
                _, base, quote, _ = self.ctrl._remaining_open_order_amounts(executor)
                self.assertEqual((D(remaining), D(remaining) * D("0.001")), (base, quote))
                self.assertEqual([order] if D(remaining) else [], self.ctrl._same_pair_unowned_connector_orders())


class TestAnInterruption(_ReconnectTestCase):
    """The record of a rebuild expires after 900 seconds."""

    def test_nothing_is_placed_until_the_connector_has_settled(self):
        self.a_ladder()
        self.connector.is_balance_settling = True
        for t in (2000.0, 2001.0, 3200.0):
            self.assertEqual({}, self.cycle(t))
            self.assertEqual("initial_placement", self.ctrl._buy_dirty_reason)

        self.connector.is_balance_settling = False
        self.assertEqual(LEVELS, set(self.cycle(3201.0)))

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

    def test_the_time_before_and_after_it_still_counts(self):
        self.a_ladder(reconcile_max_attempts=1)
        missing = self.place_all_but_one(2000.0)
        self.assert_same_amounts(missing, self.cycle(2001.0))  # the one attempt, and it gets no executor again
        self.assertEqual({}, self.cycle(2500.0))
        self.connector.is_balance_settling = True
        self.assertEqual({}, self.cycle(3500.0))
        self.connector.is_balance_settling = False

        self.assertEqual({}, self.cycle(3890.0))
        self.assertIsNotNone(self.ctrl._refresh_wave["buy"])
        self.assertEqual({}, self.cycle(3901.0))
        self.assertIsNone(self.ctrl._refresh_wave["buy"])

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
