"""The ladder's durable books and the request times of NonKYC balance snapshots."""
import asyncio
import json
import os
import time
from decimal import Decimal as D
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from bidict import bidict

from hummingbot.connector.exchange.nonkyc import nonkyc_constants, nonkyc_exchange
from hummingbot.connector.trading_rule import TradingRule
from test.stack_files.stand_in_exchange import StandInExchange
from hummingbot.connector.markets_recorder import MarketsRecorder
from hummingbot.core.data_type.common import OrderType, TradeType
from hummingbot.core.data_type.in_flight_order import InFlightOrder, OrderState, TradeUpdate
from hummingbot.core.data_type.trade_fee import AddedToCostTradeFee, TokenAmount
from hummingbot.core.web_assistant.connections.connections_factory import ConnectionsFactory
from hummingbot.strategy_v2.executors.order_executor.order_executor import OrderExecutor
from test.hummingbot.strategy_v2.controllers.test_range_inventory_ladder_preflight_retry import (
    RangeInventoryLadderController,
    _Harness,
    _filled_exec,
    _make_mdp,
    _resting,
)


class _PreRunV10(RangeInventoryLadderController):
    """Exercise the shared v10 controller with the pre-R13 state contract.

    The historical checkout is unavailable here. Pin the older fee restriction
    and the absence of run handling. The loader, priced cycle, order tracker,
    finish, booking, atomic writes and journal all run on the controller.
    """

    STATE_SCHEMA_VERSION = 10
    SUPPORTED_STATE_SCHEMA_VERSIONS = {10}

    def _validate_loaded_state(self, raw):
        state = super()._validate_loaded_state(raw)
        for sample in (state.get("booked_fill_progress") or {}).values():
            if self._d(sample.get("fees")) < 0:
                raise ValueError("Negative v10 fees")
        return state

    def _adopt_loaded_state(self):
        # Pre-R13 startup follows the stored entries without interpreting run.
        self._carried_prune_drift_quote_cum = self._d(self._state.get("carried_prune_drift_quote_cum"))
        self._take_over_orders_left_open()
        self._report_orders_left_open()
        self._state_loaded = True

    def _commit_state(self, mutations, *, reason):
        # This writer never supplies a run mutation. Whether unknown keys
        # survive depends on the controller's own copy-forward and disk writes.
        changes = {key: value for key, value in mutations.items() if key != "run"}
        return super()._commit_state(changes, reason=reason)


class TestLadderPurse(_Harness):
    def setUp(self):
        super().setUp()
        self.balances = {"USDT": [D(250), D(250)], "XMR": [D(0), D(0)]}
        self.md = _make_mdp(balances=self.balances, mid=101, bid=100.5, ask=101.5, connector_style="nonkyc")
        self.connector = self.md.get_connector.return_value
        self.tracker = SimpleNamespace(all_fillable_orders={}, all_updatable_orders={})
        self.connector._order_tracker = self.tracker
        self.recorder = Mock()
        self.recorder.get_recorded_end.return_value = None
        self.recorder.get_trades_of_controller.return_value = []
        self.enterContext(patch.object(MarketsRecorder, "_shared_instance", self.recorder))
        self.clock = self.enterContext(patch("range_inventory_ladder.time", wraps=time))
        self.clock.time.side_effect = lambda: self.md.time() + 10000

    def poll_balances(self, started, *, newer_quote_hold=False):
        """Run the real REST balance path with a controlled request clock."""
        if not hasattr(self, "wire"):
            self.enterContext(patch.object(ConnectionsFactory, "_instance", None))
            exchange = StandInExchange(self)
            self.enterContext(patch.object(nonkyc_constants, "REST_URL", exchange.host + "/api/"))
            carry_out = exchange._carry_out

            def answer(path, parameters, body):
                if path == nonkyc_constants.USER_BALANCES_PATH_URL:
                    return 200, [{"asset": asset, "available": str(free), "held": str(total - free)}
                                 for asset, (total, free) in self.balances.items()]
                return carry_out(path, parameters, body)

            exchange._carry_out = answer
            self.io = asyncio.Runner()
            self.addCleanup(self.io.close)

            async def connect():
                market = nonkyc_exchange.NonkycExchange(exchange.key, exchange.secret,
                                                         trading_pairs=["XMR-USDT"], trading_required=False)
                market._set_trading_pair_symbol_map(bidict({"XMR/USDT": "XMR-USDT"}))
                market._trading_rules["XMR-USDT"] = TradingRule(
                    "XMR-USDT", min_price_increment=D("0.01"), min_base_amount_increment=D("0.000001"))
                tracker = market.order_book_tracker
                tracker._order_books["XMR-USDT"] = await market._orderbook_ds.get_new_order_book("XMR-USDT")
                tracker._order_books_initialized.set()
                return market

            self.wire = self.io.run(connect())
            self.addCleanup(lambda: self.io.run(self.wire._web_assistants_factory.close()))
            self.md.get_connector.return_value = self.wire
            self.md.get_balance.side_effect = lambda name, asset: self.wire.get_balance(asset)
            self.md.get_available_balance.side_effect = lambda name, asset: self.wire.get_available_balance(asset)

        # An intervening order hold makes just that asset's answer stale.
        holds = {"USDT": started + 1} if newer_quote_hold else {}
        with patch.object(nonkyc_exchange, "time", wraps=time) as clock, patch.dict(self.wire._pre_adjusted_assets, holds):
            clock.time.return_value = started
            self.io.run(self.wire._update_balances())
        self.assertTrue(self.wire.ready)
        self.assertEqual(started, self.wire.balance_generation("XMR"))
        if not newer_quote_hold:
            self.assertEqual(started, self.wire.balance_generation("USDT"))

    def ladder(self, **settings):
        options = dict(total_amount_quote=D(101), fee_rate=D("0.01"), ledger_funded_budgets=True,
                       buy_prices=[100], buy_amounts_pct=[1], sell_prices=[110], sell_amounts_pct=[1],
                       diagnostic_log_enabled=False)
        ctrl = self._build(self.md, **{**options, **settings})
        self.addCleanup(ctrl.stop_awaiting_late_fills)
        return ctrl

    def cycle(self, ctrl, now=1000):
        self.md.time.return_value = now
        asyncio.run(ctrl.update_processed_data())

    def state(self):
        return json.loads(self._state_path.read_text(encoding="utf-8"))

    def assert_money(self, base, quote):
        state = self.state()
        self.assertEqual((D(base), D(quote)), (D(state["owned_base"]), D(state["owned_quote"])))

    def proposals(self, ctrl):
        return [(a.executor_config.side, a.executor_config.price, a.executor_config.amount)
                for a in self._creates(ctrl.determine_executor_actions())]

    def buy(self, base="1", fees=None):
        ex = _filled_exec("buy_100", TradeType.BUY, 100, "buy", filled_base=base,
                          filled_quote=D(base) * 100, close_ts=self.md.time(), fees="1")
        ex.custom_info["native_fees"] = fees
        return ex

    @staticmethod
    def unresolved():
        return dict(connector="nonkyc", order_id="prior", executor_id="buy",
                    filled_base="0", filled_quote="0", trade_ids=[])

    def restore(self, oid="prior"):
        order = InFlightOrder(client_order_id=oid, trading_pair="XMR-USDT", order_type=OrderType.LIMIT,
                              trade_type=TradeType.BUY, amount=D(1), price=D(100), creation_timestamp=999,
                              exchange_order_id="UNKNOWN", initial_state=OrderState.OPEN)
        order.controller_id, order.executor_id = "ctrl-pfr", "buy"
        self.tracker.all_updatable_orders[oid] = order
        self.tracker.all_fillable_orders[oid] = order
        self.connector.in_flight_orders[oid] = order
        return order

    def fill(self, order, tid, base, fee):
        order.update_with_trade_update(TradeUpdate(
            trade_id=tid, client_order_id=order.client_order_id, exchange_order_id=order.exchange_order_id,
            trading_pair=order.trading_pair,
            fill_timestamp=self.md.time(), fill_price=D(100), fill_base_amount=D(base), fill_quote_amount=D(base) * 100,
            fee=AddedToCostTradeFee(flat_fees=[TokenAmount("USDT", D(fee))])))
        self.balances["XMR"] = [order.executed_amount_base] * 2

    def end(self, order, state=OrderState.FILLED):
        order.current_state = state
        self.tracker.all_updatable_orders.pop(order.client_order_id)
        self.connector.in_flight_orders.pop(order.client_order_id)

    def test_01_previous_order_books_now_and_advances_with_its_entry(self):
        old = self.ladder()
        self.cycle(old)
        self.assertEqual([(TradeType.BUY, 100, 1)], self.proposals(old))
        old.finish([], [self.unresolved()])
        order = self.restore()
        ctrl = self.ladder()
        self.cycle(ctrl)
        self.assertEqual([], self.proposals(ctrl))
        self.fill(order, "one", "0.4", "0.2")
        self.cycle(ctrl, 1001)
        self.assert_money("0.4", "60.8")
        entry, = self.state()["unresolved_orders"]
        self.assertEqual(["one"], entry["trade_ids"])
        self.assertEqual(D("0.4"), D(entry["booked_base"]))
        self.assertEqual([], self.proposals(ctrl))
        self.fill(order, "two", "0.6", "0.3")
        self.end(order)
        self.cycle(ctrl, 1002)
        self.assert_money(1, "0.5")
        self.assertEqual([(TradeType.SELL, 110, 1)], self.proposals(ctrl))
        self.assertEqual(2, ctrl._purse.fills_seen_total())
        self.assertEqual("nothing_to_book", ctrl.finish([], [])["result"])
        self.assert_money(1, "0.5")
        self.assertEqual([], self.state()["unresolved_orders"])

    def test_clean_round_trip_without_optional_connector_or_executor_fields(self):
        # One old-style NonKYC rung per side. The first buy spends exactly 101
        # including its 1% fee. Sale proceeds of 108.90 fund the next buy.
        del self.connector.balance_generation
        del self.connector.is_total_complete
        del self.connector.unsellable_amount
        ctrl = self.ladder()
        self.cycle(ctrl)
        self.assert_money(0, 101)
        self.assertEqual([(TradeType.BUY, 100, 1)], self.proposals(ctrl))
        ctrl.executors_info = [_filled_exec("buy_100", TradeType.BUY, 100, "purchase",
                                           filled_base="1", filled_quote="100", close_ts=1001, fees="1")]
        self.balances.update(XMR=[D(1)] * 2, USDT=[D(149)] * 2)
        self.cycle(ctrl, 1001)
        self.assert_money(1, 0)
        self.assertEqual([(TradeType.SELL, 110, 1)], self.proposals(ctrl))
        ctrl.executors_info.append(_filled_exec("sell_110", TradeType.SELL, 110, "sale",
                                                filled_base="1", filled_quote="110", close_ts=1201, fees="1.1"))
        self.balances.update(XMR=[D(0)] * 2, USDT=[D("257.9")] * 2)
        self.cycle(ctrl, 1201)
        self.assert_money(0, "108.9")
        self.assertEqual([(TradeType.BUY, 100, D("1.078217"))], self.proposals(ctrl))
        self.assertEqual("nothing_to_book", ctrl.finish(ctrl.executors_info, [])["result"])
        self.assertNotIn("run", self.state())
        rollup, = [r for r in ctrl._purse.records() if r["kind"] == "fills_rollup"]
        self.assertEqual((0, D("7.9"), D("2.1"), 2),
                         (D(rollup["base_delta_cum"]), D(rollup["quote_delta_cum"]),
                          D(rollup["fees_quote_cum"]), rollup["fills_seen"]))
        current = self.ladder()
        self.cycle(current, 1202)
        self.assert_money(0, "108.9")
        self.assertEqual([(TradeType.BUY, 100, D("1.078217"))], self.proposals(current))

    def review(self, missing, reseed):
        old = self.ladder()
        self.cycle(old)
        run = self.state()["run"]
        self.assertEqual([(TradeType.BUY, 100, 1)], self.proposals(old))
        if missing:
            old.finish([], [self.unresolved()])
            self.assertNotIn("run", self.state())
        else:
            # The terminal fill is in the recorder only. It is evidence for the owner.
            self.recorder.get_trades_of_controller.return_value = [
                SimpleNamespace(timestamp=1000123, order_id="terminal", trade_type="BUY",
                                symbol="XMR-USDT", amount=D("1"), price=D("100"))]
        since = self._state_path.stat().st_mtime
        self.balances["USDT"] = [D(75)] * 2
        self.balances["XMR"] = [D(1)] * 2
        ctrl = self.ladder(ledger_overclaim_reanchor_seconds=0, reseed_fund_from_wallet_once=True)
        with self.assertLogs(ctrl.logger(), "ERROR") as logs:
            self.cycle(ctrl)
            marker = self.state()["run"]
            if not missing:
                self.assertEqual(dict(run, review_since=since), marker)
            self.cycle(ctrl, 1005)
            self.assertEqual([], self.proposals(ctrl))
            self.assert_money(0, 101)
            self.assertNotIn("last_reseed_token", self.state())
        self.recorder.get_trades_of_controller.assert_called_once_with(ctrl.config.id, since)
        self.recorder.get_recorded_order.assert_not_called()
        self.recorder.get_origin_of_order.assert_not_called()
        report = ctrl.get_custom_info()["after_crash"]
        self.assertEqual([report], [line.getMessage() for line in logs.records])
        self.assertIn(report, ctrl.to_format_status())
        for part in (marker["id"], str(marker["started_at"]), "Purse 0 XMR, 101 USDT",
                     "Wallet 1 XMR, 75 USDT", "may be incomplete", "Open or unknown orders",
                     "prior" if missing else "terminal BUY 1 XMR-USDT at 100"):
            self.assertIn(part, report)
        ctrl.config.after_crash = "go_on wrong"
        self.cycle(ctrl, 1006)
        self.assertEqual([], self.proposals(ctrl))
        if reseed:
            ctrl.config.reseed_generation = 1
        else:
            ctrl.config.after_crash = f"go_on {marker['id']}"
        if missing:
            self.cycle(ctrl, 1007)
            self.assertEqual([], self.proposals(ctrl))
            self.assertEqual(marker, self.state()["run"])
            self.recorder.get_recorded_end.return_value = "OrderCancelled"
        self.cycle(ctrl, 1008)
        if missing and reseed:
            self.assertEqual([], self.proposals(ctrl))
            self.cycle(ctrl, 1008 + OrderExecutor._LATE_FILL_WAIT_S)
        self.assertNotEqual(marker["id"], self.state()["run"]["id"])
        self.assert_money(0, 75 if reseed else 101)
        self.assertEqual("1:101" if reseed else None, self.state().get("last_reseed_token"))
        self.assertEqual([(TradeType.BUY, 100, D("0.742574"))], self.proposals(ctrl))
        self.assertEqual(0, ctrl._purse.fills_seen_total())
        # A second kill cannot be answered by leaving either hot setting alone.
        again = self.ladder(after_crash=ctrl.config.after_crash, reseed_generation=ctrl.config.reseed_generation,
                            reseed_fund_from_wallet_once=True)
        self.cycle(again, 1400)
        self.assertEqual([], self.proposals(again))
        self.assertIn("waiting for owner", again.to_format_status()[0])

    def test_02_terminal_fill_go_on(self):
        self.review(missing=False, reseed=False)

    def test_02_terminal_fill_reseed(self):
        self.review(missing=False, reseed=True)

    def test_03_unknown_order_go_on(self):
        self.review(missing=True, reseed=False)

    def test_03_unknown_order_reseed(self):
        self.review(missing=True, reseed=True)

    def test_unanswered_restart_keeps_the_original_trade_window(self):
        self.cycle(self.ladder())
        run = self.state()["run"]
        os.utime(self._state_path, (1000, 1000))
        trade = SimpleNamespace(timestamp=1000123, order_id="terminal", trade_type="BUY",
                                symbol="XMR-USDT", amount=D("0.4"), price=D(100))
        self.recorder.get_trades_of_controller.side_effect = (
            lambda controller_id, since: [trade] if trade.timestamp >= since * 1000 else [])
        order = self.restore()
        first = self.ladder()
        self.cycle(first)
        self.assertIn("terminal BUY 0.4", first.to_format_status()[0])
        self.fill(order, "during-review", "0.2", "0.1")
        self.cycle(first, 1001)
        self.assertGreater(self._state_path.stat().st_mtime, trade.timestamp / 1000)
        second = self.ladder()
        with self.assertLogs(second.logger(), "ERROR") as logs:
            self.cycle(second, 1002)
        self.assertEqual([call(second.config.id, 1000)] * 2,
                         self.recorder.get_trades_of_controller.call_args_list)
        self.assertIn("terminal BUY 0.4", logs.output[0])
        self.assertIn("terminal BUY 0.4", second.get_custom_info()["after_crash"])
        self.assertEqual(dict(run, review_since=1000), self.state()["run"])
        self.assertEqual([], self.proposals(second))
        self.assert_money("0.2", "80.9")
        self.end(order, OrderState.CANCELED)
        second.config.after_crash = f"go_on {run['id']}"
        self.cycle(second, 1003)
        self.assertNotIn("review_since", self.state()["run"])

    def test_damaged_run_preserves_books_and_requires_an_explicit_answer(self):
        for case, bad in enumerate(({"id": "broken"}, {"started_at": 1000}, None, "broken",
                                    {"id": "broken", "started_at": 999, "reseed_generation": "bad"})):
            with self.subTest(marker=bad):
                self._state_path = self._state_path.with_name(f"damaged{case}.json")
                state = self.write_previous_state([])
                self._state_path.write_text(json.dumps(dict(state, run=bad)), encoding="utf-8")
                self.balances["USDT"] = [D(75)] * 2
                ctrl = self.ladder(after_crash="go_on broken", reseed_generation=2,
                                   reseed_fund_from_wallet_once=True, ledger_overclaim_reanchor_seconds=0)
                with self.assertLogs(ctrl.logger(), "ERROR") as logs:
                    self.cycle(ctrl)
                    self.cycle(ctrl, 1020)
                self.assertIn("started at unknown", logs.output[0])
                self.assertEqual("after_crash", ctrl._waiting_reason())
                self.assertEqual([], self.proposals(ctrl))
                self.assert_money(0, 101)
                self.assertNotIn("last_reseed_token", self.state())
                marker = self.state()["run"]
                self.assertIn(f"go_on {marker['id']}", ctrl.to_format_status()[0])
                ctrl.finish([], [])
                self.assertEqual(marker, self.state()["run"])
                again = self.ladder(after_crash=f"go_on {marker['id']}", reseed_generation=2)
                self.cycle(again, 1021)
                self.assertNotIn("after_crash", again.get_custom_info())
                self.assert_money(0, 101)
                self.assertEqual([(TradeType.BUY, 100, D("0.742574"))], self.proposals(again))

    def test_cancel_retries_after_id_is_known_and_status_follows_resolution(self):
        self.cycle(self.ladder())
        order = self.restore()
        ctrl = self.ladder()
        sent = []

        def cancel(pair, oid):
            if order.exchange_order_id == "UNKNOWN":
                return False
            sent.append((pair, oid, order.exchange_order_id))
            return True

        self.connector.cancel.side_effect = cancel
        with self.assertLogs(ctrl.logger(), "ERROR") as logs:
            self.cycle(ctrl)
            self.assertEqual([], sent)
            self.assertIn("Open or unknown orders ['prior']", ctrl.get_custom_info()["after_crash"])
            order.update_exchange_order_id("known")
            self.md.get_price_by_type.side_effect = lambda *args: D("NaN")
            self.cycle(ctrl, 1059)
            self.connector.cancel.assert_called_once_with("XMR-USDT", "prior")
            self.cycle(ctrl, 1060)
            self.assertEqual([("XMR-USDT", "prior", "known")], sent)
            self.assertIn("Open or unknown orders ['prior']", ctrl.to_format_status()[0])
            self.assertEqual([], self.proposals(ctrl))
            self.fill(order, "partial", "0.4", "0.2")
            self.balances["USDT"] = [D("209.8")] * 2
            self.end(order, OrderState.CANCELED)
            self.cycle(ctrl, 1120)
            self.assertEqual(2, self.connector.cancel.call_count)
            self.assertEqual(1, len(logs.records))
        report = ctrl.get_custom_info()["after_crash"]
        self.assertEqual(report, ctrl.to_format_status()[0])
        self.assertIn("Open or unknown orders []", report)
        self.assertIn("Purse 0.4 XMR, 60.8 USDT", report)
        self.assertIn("Wallet 0.4 XMR, 209.8 USDT", report)
        self.assert_money("0.4", "60.8")
        self.assertEqual([], self.proposals(ctrl))

    def test_reseed_answer_waits_for_cancel_between_attachment_and_first_cycle(self):
        old = self.ladder()
        self.cycle(old)
        marker = self.state()["run"]
        marker["review_since"] = self._state_path.stat().st_mtime
        order = self.restore()
        ctrl = self.ladder(reseed_generation=1, reseed_fund_from_wallet_once=False)
        asyncio.run(ctrl.on_start())
        self.end(order, OrderState.CANCELED)
        self.balances["USDT"] = [D(75)] * 2
        self.poll_balances(11001)
        self.cycle(ctrl, 1001)
        self.assertEqual(marker, self.state()["run"])
        self.assertEqual([], self.proposals(ctrl))
        self.cycle(ctrl, 1001 + OrderExecutor._LATE_FILL_WAIT_S)
        self.assert_money(0, 101)
        self.assertNotIn("last_reseed_token", self.state())
        self.assertEqual([], self.proposals(ctrl))
        self.poll_balances(11002)
        self.cycle(ctrl, 1002 + OrderExecutor._LATE_FILL_WAIT_S)
        self.assert_money(0, 75)
        self.assertEqual("1:101", self.state()["last_reseed_token"])
        self.assertNotEqual(marker["id"], self.state()["run"]["id"])
        self.assertEqual([(TradeType.BUY, 100, D("0.742574"))], self.proposals(ctrl))

    def test_restored_order_cancellation_and_fills_before_the_first_price(self):
        old = self.ladder()
        self.cycle(old)
        run = self.state()["run"]
        run["review_since"] = self._state_path.stat().st_mtime
        order = self.restore()
        # The first trade was already visible before startup. There is no
        # durable order entry to say whether it was booked.
        self.fill(order, "before", "0.2", "0.1")
        ctrl = self.ladder(after_crash=f"go_on {run['id']}")
        asyncio.run(ctrl.on_start())
        self.fill(order, "during", "0.3", "0.2")
        self.connector.cancel.side_effect = TimeoutError()
        prices = self.md.get_price_by_type.side_effect
        self.md.get_price_by_type.side_effect = lambda *args: D("NaN")
        self.cycle(ctrl, 1001)
        self.assertIn("prior", ctrl.to_format_status()[0])
        self.assert_money("0.3", "70.8")
        self.assertEqual(["before", "during"], self.state()["unresolved_orders"][0]["trade_ids"])
        self.md.get_price_by_type.side_effect = prices
        self.cycle(ctrl, 1002)
        self.connector.cancel.assert_called_once_with("XMR-USDT", "prior")
        self.assertEqual(run, self.state()["run"])
        self.assertEqual([], self.proposals(ctrl))
        self.cycle(ctrl, 1061)
        self.assertEqual([call("XMR-USDT", "prior")] * 2, self.connector.cancel.call_args_list)
        self.assertEqual([], self.proposals(ctrl))
        self.fill(order, "after", "0.5", "0.2")
        self.end(order)
        self.cycle(ctrl, 1062)
        self.assert_money("0.8", "20.6")
        self.assertNotEqual(run["id"], self.state()["run"]["id"])
        self.assertEqual(2, ctrl._purse.fills_seen_total())
        self.assertEqual("nothing_to_book", ctrl.finish([], [])["result"])
        self.assertNotIn("run", self.state())

    def test_failed_previous_order_booking_retries_without_advancing_the_entry(self):
        old = self.ladder()
        self.cycle(old)
        old.finish([], [self.unresolved()])
        order = self.restore()
        ctrl = self.ladder()
        self.cycle(ctrl)
        self.fill(order, "one", "1", "0")
        self.end(order)
        with patch.object(ctrl, "_write_state_to_disk", side_effect=OSError("disk full")):
            self.cycle(ctrl, 1001)
            self.assertEqual([], self.proposals(ctrl))
            self.assertEqual([], self.state()["unresolved_orders"][0]["trade_ids"])
            self.assert_money(0, 101)
        self.cycle(ctrl, 1002)
        self.cycle(ctrl, 1003)
        self.assert_money(1, 1)
        self.assertEqual(["one"], self.state()["unresolved_orders"][0]["trade_ids"])
        self.assertEqual(1, ctrl._purse.fills_seen_total())
        self.assertEqual([(TradeType.SELL, 110, 1)], self.proposals(ctrl))

    def test_two_restored_orders_of_one_executor_advance_together(self):
        self.cycle(self.ladder())
        first, second = self.restore(), self.restore("replacement")
        ctrl = self.ladder()
        self.cycle(ctrl)
        self.fill(first, "partial", "0.1", "0.05")
        self.cycle(ctrl, 1001)
        self.assert_money("0.1", "90.95")
        self.fill(first, "late", "0.2", "0.1")
        self.fill(second, "other", "0.3", "0.15")
        self.balances["XMR"] = [D("0.6")] * 2
        with patch.object(ctrl, "_write_state_to_disk", side_effect=OSError("disk full")):
            self.cycle(ctrl, 1002)
        self.assert_money("0.1", "90.95")
        self.assertEqual([["partial"], []], [o["trade_ids"] for o in self.state()["unresolved_orders"]])
        self.cycle(ctrl, 1003)
        self.assert_money("0.6", "40.7")
        entries = self.state()["unresolved_orders"]
        self.assertEqual([["partial", "late"], ["other"]], [o["trade_ids"] for o in entries])
        for entry in entries:
            self.assertEqual((D("0.6"), 60, D("0.3")),
                             tuple(D(entry["booked_" + k]) for k in ("base", "quote", "fees")))
        # The journal counts one booking per executor per pass.
        self.assertEqual(2, ctrl._purse.fills_seen_total())
        rollup, = [r for r in ctrl._purse.records() if r["kind"] == "fills_rollup"]
        self.assertEqual((D("0.6"), D("-60.3"), D("0.3")),
                         tuple(D(rollup[k]) for k in ("base_delta_cum", "quote_delta_cum", "fees_quote_cum")))
        self.end(first, OrderState.CANCELED)
        self.fill(second, "last", "0.4", "0.2")
        self.end(second)
        self.assertEqual("booked", ctrl.finish([], [])["result"])
        self.assert_money(1, "0.5")
        self.assertEqual(3, ctrl._purse.fills_seen_total())
        self.assertEqual("nothing_to_book", ctrl.book_late_fills([], [])["result"])
        self.assert_money(1, "0.5")

    def test_tracker_restores_after_attachment_before_the_first_cycle(self):
        old = self.ladder()
        self.cycle(old)
        marker = self.state()["run"]
        ctrl = self.ladder(after_crash=f"go_on {marker['id']}")
        asyncio.run(ctrl.on_start())
        order = self.restore()
        self.fill(order, "old", "0.2", "0.1")
        self.cycle(ctrl)
        self.connector.cancel.assert_called_once_with("XMR-USDT", "prior")
        self.assertEqual([], self.proposals(ctrl))
        self.assertEqual(["old"], self.state()["unresolved_orders"][0]["trade_ids"])
        self.assert_money(0, 101)
        self.fill(order, "new", "0.8", "0.4")
        self.end(order)
        self.cycle(ctrl, 1001)
        self.assert_money("0.8", "20.6")
        self.assertEqual(1, ctrl._purse.fills_seen_total())
        self.assertNotEqual(marker["id"], self.state()["run"]["id"])

    def test_reseed_waits_for_an_earlier_cancel_during_a_price_outage(self):
        old = self.ladder()
        self.cycle(old)
        old.finish([], [self.unresolved()])
        order = self.restore()
        ctrl = self.ladder(reseed_fund_from_wallet_once=True)
        prices = self.md.get_price_by_type.side_effect
        self.md.get_price_by_type.side_effect = lambda *args: D("NaN")
        self.cycle(ctrl)
        self.end(order, OrderState.CANCELED)
        self.cycle(ctrl, 1001)
        self.md.get_price_by_type.side_effect = prices
        self.poll_balances(11001)
        self.cycle(ctrl, 1002)
        self.assertEqual([], self.proposals(ctrl))
        self.cycle(ctrl, 1001 + OrderExecutor._LATE_FILL_WAIT_S)
        self.assertNotIn("last_reseed_token", self.state())
        self.assertEqual([], self.proposals(ctrl))
        self.poll_balances(11002)
        self.cycle(ctrl, 1002 + OrderExecutor._LATE_FILL_WAIT_S)
        self.assertEqual("0:101", self.state()["last_reseed_token"])
        self.assert_money(0, 101)
        self.assertEqual([(TradeType.BUY, 100, 1)], self.proposals(ctrl))

    def test_executor_fill_during_outage_refreshes_once_on_recovery(self):
        old = self.ladder()
        self.cycle(old)
        old.finish([], [self.unresolved()])
        order = self.restore()
        ctrl = self.ladder()
        self.cycle(ctrl)
        self.end(order, OrderState.CANCELED)
        self._prime(ctrl, self.md, 1001)
        self.assertFalse(ctrl._sell_side_dirty)
        prices = self.md.get_price_by_type.side_effect
        self.md.get_price_by_type.side_effect = lambda *args: D("NaN")
        ctrl.executors_info = [_filled_exec("buy_100", TradeType.BUY, 100, "purchase",
                                           filled_base="1", filled_quote="100", close_ts=1002, fees="1")]
        self.balances.update(XMR=[D(1)] * 2, USDT=[D(149)] * 2)
        self.poll_balances(11002)
        self.cycle(ctrl, 1002)
        self.assert_money(1, 0)
        self.cycle(ctrl, 1003)
        self.assertEqual([], self.proposals(ctrl))
        self.md.get_price_by_type.side_effect = prices
        self.cycle(ctrl, 1004)
        self.assertTrue(ctrl._sell_side_dirty)
        self.assertEqual("buy_fill", ctrl._sell_dirty_reason)
        self.assertTrue(ctrl._buy_cooldown_armed)
        self.assertEqual(1004, ctrl._last_buy_fill_ts)
        self.assertEqual([], self.proposals(ctrl))
        self.poll_balances(11005)
        self.cycle(ctrl, 1005)
        self.assertEqual([(TradeType.SELL, 110, 1)], self.proposals(ctrl))
        self.assertEqual(1004, ctrl._last_buy_fill_ts)
        self.assertEqual(1, ctrl._purse.fills_seen_total())

    def test_outage_booking_error_does_not_skip_hard_pause(self):
        self.cycle(self.ladder())
        self.restore()
        ctrl = self.ladder(max_market_data_unavailable_seconds=5)
        self.md.get_price_by_type.side_effect = lambda *args: D("NaN")
        self.cycle(ctrl)
        ctrl.executors_info = [self.buy("0.5", {"USDT": "bad"})]
        with self.assertLogs(ctrl.logger(), "ERROR") as logs:
            self.cycle(ctrl, 1005)
        self.assertIn("fill booking without prices failed", logs.output[0])
        self.assertTrue(ctrl.processed_data["market_data_hard_pause"])
        self.assertFalse(ctrl.processed_data["market_data_ready"])
        self.assertEqual([], self.proposals(ctrl))
        self.assert_money(0, 101)

    def test_transient_reseed_read_error_recovers_without_a_state_write(self):
        ctrl = self.ladder()
        self.cycle(ctrl)
        ctrl.config.reseed_fund_from_wallet_once = True
        self.balances["USDT"][1] = D("NaN")
        with self.assertLogs(ctrl.logger(), "ERROR") as logs:
            self.cycle(ctrl, 1001)
        self.assertIn("fund re-seed failed", logs.output[0])
        self.assertEqual([], self.proposals(ctrl))
        self.assertNotIn("last_reseed_token", self.state())
        self.balances["USDT"][1] = D(250)
        ctrl.config.reseed_fund_from_wallet_once = False
        with patch.object(ctrl, "_write_state_to_disk", wraps=ctrl._write_state_to_disk) as writes:
            self.cycle(ctrl, 1002)
            writes.assert_not_called()
        self.assert_money(0, 101)
        self.assertEqual([(TradeType.BUY, 100, 1)], self.proposals(ctrl))

    def test_09_reseed_waits_for_end_late_fill_and_both_fresh_balances(self):
        self.balances.update(XMR=[D("0.4")] * 2, USDT=[D(60)] * 2)
        ctrl = self.ladder(use_wallet_balance=True, claimed_base_amount=D("0.4"), total_amount_quote=D(100))
        self.cycle(ctrl)
        self.assert_money("0.4", "59.6")
        ex = _resting("sell_110", TradeType.SELL, 110, "0.4", "sale")
        ctrl.executors_info = [ex]
        ctrl.config.reseed_fund_from_wallet_once = True
        self.poll_balances(11000)
        self.cycle(ctrl, 1001)
        self.assertNotIn("last_reseed_token", self.state())
        ctrl.executors_info = [_filled_exec("sell_110", TradeType.SELL, 110, "sale", filled_base="0.4",
                                           filled_quote="44", close_ts=1011, fees="0.418")]
        self.cycle(ctrl, 1011)
        self.assert_money(0, "103.182")
        self.assertEqual([], self.proposals(ctrl))
        self.assertEqual(1, ctrl._purse.fills_seen_total())
        self.balances.update(XMR=[D(0)] * 2, USDT=[D("103.582")] * 2)
        self.poll_balances(11012, newer_quote_hold=True)
        self.assertEqual(11000, self.wire.balance_generation("USDT"))
        self.cycle(ctrl, 1011 + OrderExecutor._LATE_FILL_WAIT_S)
        self.assertNotIn("last_reseed_token", self.state())
        self.assertEqual([], self.proposals(ctrl))
        self.poll_balances(11012)
        self.cycle(ctrl, 1400)
        self.assert_money(0, 100)
        self.assertEqual("0:100", self.state()["last_reseed_token"])
        self.assertEqual(D("0.418"), D(self.state()["booked_fill_progress"]["sale"]["fees"]))
        self.assertEqual([(TradeType.BUY, 100, D("0.990099"))], self.proposals(ctrl))
        self.cycle(ctrl, 1401)
        self.assert_money(0, 100)

    def test_cancel_without_a_fill_also_requires_a_new_request(self):
        ctrl = self.ladder()
        self.cycle(ctrl)
        ctrl.executors_info = [self.buy("0", {"USDT": "0"})]
        ctrl.config.reseed_fund_from_wallet_once = True
        self.poll_balances(11000)
        self.cycle(ctrl)
        self.cycle(ctrl, 1400)
        self.assertEqual([], self.proposals(ctrl))
        self.assertNotIn("last_reseed_token", self.state())
        self.poll_balances(11001)
        self.cycle(ctrl, 1401)
        self.assertEqual("0:101", self.state()["last_reseed_token"])
        self.assertEqual(D(0), D(self.state()["booked_fill_progress"]["buy"]["base"]))

    def test_late_fill_after_cancel_moves_the_reseed_balance_boundary(self):
        ctrl = self.ladder()
        self.cycle(ctrl)
        ctrl.config.reseed_fund_from_wallet_once = True
        ctrl.executors_info = [self.buy("0", {"USDT": "0"})]
        self.cycle(ctrl, 1001)
        self.poll_balances(11002)
        ctrl.executors_info = [self.buy("0.25", {"USDT": "0.1"})]
        self.cycle(ctrl, 1002)
        self.cycle(ctrl, 1400)
        self.assert_money("0.25", "75.9")
        self.assertNotIn("last_reseed_token", self.state())
        self.assertEqual([], self.proposals(ctrl))
        self.poll_balances(11003)
        self.cycle(ctrl, 1401)
        self.assert_money(0, 101)
        progress = self.state()["booked_fill_progress"]["buy"]
        self.assertEqual((D("0.25"), D("25"), D("0.1")), tuple(D(progress[k]) for k in ("base", "quote", "fees")))
        self.cycle(ctrl, 1402)
        self.assert_money(0, 101)
        self.assertEqual(1, ctrl._purse.fills_seen_total())

    def test_10_smaller_target_caps_both_forms_of_the_claim(self):
        self.balances["XMR"] = [D(4)] * 2
        for option, value in (("claimed_base_value_quote", 303), ("claimed_base_amount", 3)):
            with self.subTest(option=option):
                self._state_path = self._state_path.with_name(option + ".json")
                ctrl = self.ladder(total_amount_quote=D(606), use_wallet_balance=True, **{option: D(value)})
                self.cycle(ctrl)
                ctrl.config.reseed_fund_from_wallet_once = True
                ctrl.config.reseed_fund_target_quote = D(101)
                self.cycle(ctrl, 1001)
                self.assert_money(1, 0)
                self.assertEqual(D(101), D(self.state()["seed_value_quote"]))
                self.assertEqual([(TradeType.SELL, 110, 1)], self.proposals(ctrl))

    def test_12_named_zero_and_decreasing_quote_fee_through_finish(self):
        ctrl = self.ladder()
        self.cycle(ctrl)
        for base, fee, quote in (("0.2", "0", "81"), ("0.5", "0.5", "50.5"), ("1", "0.1", "0.9")):
            ctrl.executors_info = [self.buy(base, {"USDT": fee})]
            self.cycle(ctrl)
            self.assert_money(base, quote)
            self.assertEqual(D(fee), D(self.state()["booked_fill_progress"]["buy"]["fees"]))
        self.assertEqual("nothing_to_book", ctrl.finish(ctrl.executors_info, [])["result"])
        self.assert_money(1, "0.9")
        rollup, = [r for r in ctrl._purse.records() if r["kind"] == "fills_rollup"]
        self.assertEqual((D("0.1"), D("-100.1"), 3),
                         (D(rollup["fees_quote_cum"]), D(rollup["quote_delta_cum"]), rollup["fills_seen"]))

    def test_13_native_charges_credits_and_third_token(self):
        self.balances["XMR"] = [D(4)] * 2
        ctrl = self.ladder()
        self.cycle(ctrl)
        ctrl.executors_info = [self.buy(fees={"XMR": "0.0025", "OTHER": "7"})]
        self.cycle(ctrl)
        self.assert_money("0.9975", 1)
        self.assertEqual([(TradeType.SELL, 110, D("0.9975"))], self.proposals(ctrl))
        progress = self.state()["booked_fill_progress"]["buy"]
        self.assertEqual("7", progress["native_fees"]["OTHER"])
        sale = _filled_exec("sell_110", TradeType.SELL, 110, "sale", filled_base="0.5",
                            filled_quote="55", close_ts=1001)
        sale.custom_info["native_fees"] = {"USDT": "-0.1", "XMR": "0.002"}
        ctrl.executors_info.append(sale)
        self.cycle(ctrl, 1001)
        self.assert_money("0.4955", "56.1")
        self.assertEqual("-0.1", self.state()["booked_fill_progress"]["sale"]["native_fees"]["USDT"])
        self.assertEqual("nothing_to_book", ctrl.finish(ctrl.executors_info, [])["result"])
        self.cycle(self.ladder(), 1002)
        self.assert_money("0.4955", "56.1")

    def test_quote_fee_crosses_zero_in_both_directions(self):
        ctrl = self.ladder()
        self.cycle(ctrl)
        for base, fee, quote in (("0.2", "0.2", "80.8"), ("0.5", "-0.1", "51.1"), ("1", "0.1", "0.9")):
            ctrl.executors_info = [self.buy(base, {"USDT": fee})]
            self.cycle(ctrl)
            self.assert_money(base, quote)
            progress = self.state()["booked_fill_progress"]["buy"]
            self.assertEqual(D(fee), D(progress.get("native_fees", {}).get("USDT", progress["fees"])))
            rollup, = [r for r in ctrl._purse.records() if r["kind"] == "fills_rollup"]
            self.assertEqual(max(0, D(fee)), D(rollup["fees_quote_cum"]))
            self.assertEqual(D(quote) - 101, D(rollup["quote_delta_cum"]))
        self.assertEqual("nothing_to_book", ctrl.finish(ctrl.executors_info, [])["result"])
        self.assert_money(1, "0.9")

    def test_native_totals_and_filled_amounts_advance_together(self):
        ctrl = self.ladder()
        self.cycle(ctrl)
        ex = _resting("buy_100", TradeType.BUY, 100, 1, "buy")
        ex.custom_info = dict(self.buy("0.2", {"USDT": "0.5"}).custom_info, order_id="prior")
        ctrl.executors_info = [ex]
        # The connector has already seen the second fill when the ladder reads
        # the executor's first report. Charging the first fee on both loses the refund.
        order = self.restore()
        self.fill(order, "first", "0.2", "0.5")
        self.fill(order, "second", "0.8", "-0.4")
        self.cycle(ctrl, 1001)
        self.assert_money("0.2", "80.5")
        ex.custom_info.update(self.buy("1", {"USDT": "0.1"}).custom_info)
        self.cycle(ctrl, 1002)
        self.assert_money(1, "0.9")
        self.assertTrue(ctrl.has_booked(ex))
        self.end(order)
        self.assertEqual("nothing_to_book", ctrl.finish([ex], [])["result"])
        self.assert_money(1, "0.9")
        self.assertEqual(2, ctrl._purse.fills_seen_total())

    def test_15_refresh_waits_for_the_requested_generation_and_warns_once(self):
        ctrl = self.ladder()
        self.cycle(ctrl)
        self.assertEqual([(TradeType.BUY, 100, 1)], self.proposals(ctrl))
        ctrl.executors_info = [self.buy(fees={"USDT": "1"})]
        self.balances.update(XMR=[D(1)] * 2, USDT=[D(0)] * 2)
        self.poll_balances(11001)
        with self.assertLogs(ctrl.logger(), "WARNING") as logs:
            for t in (1001, 1151, 1181):
                self.cycle(ctrl, t)
                self.assertEqual([], self.proposals(ctrl))
                self.assertTrue(ctrl._sell_side_dirty)
        self.assertEqual(1, sum("still waiting for a balance" in msg for msg in logs.output))
        self.poll_balances(11002)
        self.cycle(ctrl, 1182)
        self.assertEqual([(TradeType.SELL, 110, 1)], self.proposals(ctrl))

    def test_15_without_generation_empty_refresh_stays_owed(self):
        ctrl = self.ladder()
        self.cycle(ctrl)
        self.proposals(ctrl)
        ctrl.executors_info = [self.buy(fees={"USDT": "1"})]
        self.cycle(ctrl, 1001)
        self.assertEqual([], self.proposals(ctrl))
        self.assertTrue(ctrl._sell_side_dirty)
        self.balances["XMR"] = [D(1)] * 2
        self.cycle(ctrl, 1002)
        self.assertEqual([(TradeType.SELL, 110, 1)], self.proposals(ctrl))

    def test_exit_requires_a_request_after_the_last_fill(self):
        ctrl = self.ladder(out_of_range_action="market_exit", regime_dwell_seconds=0)
        self.cycle(ctrl)
        self.assertEqual([(TradeType.BUY, 100, 1)], self.proposals(ctrl))
        ctrl.executors_info = [self.buy(fees={"USDT": "1"})]
        self.balances.update(XMR=[D(1), D("0.9")], USDT=[D(0)] * 2)
        self.md.get_price_by_type.side_effect = lambda *args: D(115)
        self.poll_balances(11001)
        self.cycle(ctrl, 1001)
        self.assertEqual([], self.proposals(ctrl))
        self.poll_balances(11002)
        self.cycle(ctrl, 1002)
        self.assertEqual([(TradeType.SELL, 110, D("0.9"))], self.proposals(ctrl))

    def test_five_interruptions_keep_the_last_durable_books(self):
        for moment in ("before_proposal", "placing", "filled", "booked", "stopping"):
            with self.subTest(moment=moment):
                self._state_path = self._state_path.with_name(moment + ".json")
                old = self.ladder()
                self.cycle(old)
                run = self.state()["run"]
                if moment != "before_proposal":
                    self.assertEqual([(TradeType.BUY, 100, 1)], self.proposals(old))
                if moment == "placing":
                    self.restore()
                if moment in ("filled", "booked", "stopping"):
                    old.executors_info = [self.buy(fees={"USDT": "0.5"})]
                if moment == "booked":
                    self.cycle(old)
                if moment == "stopping":
                    write = old._write_state_to_disk

                    def interrupt(candidate):
                        if "run" not in candidate:
                            raise OSError("stop interrupted")
                        write(candidate)

                    with patch.object(old, "_write_state_to_disk", side_effect=interrupt):
                        self.assertEqual("failed", old.finish(old.executors_info, [])["result"])
                run["review_since"] = self._state_path.stat().st_mtime
                current = self.ladder()
                self.cycle(current)
                self.assertEqual([], self.proposals(current))
                self.assertIn(run["id"], current.to_format_status()[0])
                self.assertNotEqual("failed", current.finish([], [])["result"])
                self.assertEqual(run, self.state()["run"])
                if moment in ("booked", "stopping"):
                    self.assert_money(1, "0.5")
                else:
                    self.assert_money(0, 101)
                self.tracker.all_updatable_orders.clear()
                self.tracker.all_fillable_orders.clear()
                self.connector.in_flight_orders.clear()

    def write_previous_state(self, orders):
        # A minimal v10 file from before the optional progress and purse markers.
        state = dict(schema_version=10, controller_name="range_inventory_ladder", controller_type="market_making",
                     controller_id="ctrl-pfr", connector_name="nonkyc", trading_pair="XMR-USDT",
                     base_asset="XMR", quote_asset="USDT", initialized=True, initialized_timestamp="900",
                     initial_managed_quote="101", initial_claimed_base_amount="0", initial_reference_price="101",
                     reserve_quote_balance="149", reserve_base_balance="0", seed_value_quote="101",
                     owned_quote="101", owned_base="0", tracked_fill_executor_ids=[], unresolved_orders=orders,
                     previous_extension={"value": "kept"})
        self._state_path.write_text(json.dumps(state), encoding="utf-8")
        return state

    def assert_v10_fields(self, state):
        # Check the file independently of any defaults or migrations in the loader.
        self.assertEqual(10, state["schema_version"])
        self.assertIs(True, state["initialized"])
        self.assertEqual(("range_inventory_ladder", "market_making", "ctrl-pfr", "nonkyc", "XMR-USDT", "XMR", "USDT"),
                         tuple(state[k] for k in ("controller_name", "controller_type", "controller_id",
                                                  "connector_name", "trading_pair", "base_asset", "quote_asset")))

        def amount(value):
            parsed = D(value)
            self.assertTrue(parsed.is_finite())
            self.assertGreaterEqual(parsed, 0)
            return parsed

        for key in ("initialized_timestamp", "initial_managed_quote", "initial_claimed_base_amount",
                    "initial_reference_price", "reserve_quote_balance", "reserve_base_balance", "seed_value_quote",
                    "owned_quote", "owned_base"):
            amount(state[key])
        progress = state.get("booked_fill_progress", {})
        for eid, sample in progress.items():
            self.assertIsInstance(eid, str)
            for key in ("base", "quote", "fees"):
                amount(sample[key])
        for entry in state.get("unresolved_orders", []):
            self.assertEqual((state["connector_name"], "prior", "buy"),
                             (entry["connector"], entry["order_id"], entry["executor_id"]))
            for key in ("base", "quote"):
                self.assertEqual(amount(entry["booked_" + key]), amount(entry["filled_" + key]))
            amount(entry["booked_fees"])

    def start_v10(self):
        with patch(f"{_Harness.__module__}.RangeInventoryLadderController", _PreRunV10):
            previous = self.ladder()
        asyncio.run(previous.on_start())
        if self._state_path.exists():
            saved = self.state()
            self.assert_v10_fields(saved)
            previous._load_state()
            # Check before the first cycle can retire progress or seed a new fund.
            self.assertEqual(saved, previous._state)
        self.cycle(previous)
        self.assertIsNone(previous._state_recovery_reason)
        self.assertTrue(previous.processed_data["initialization_ready"])
        self.assertTrue(previous._purse.loaded)
        self.assertNotIn("after_crash", previous.get_custom_info())
        return previous

    def restore_from_tracker_state(self, order):
        restored = InFlightOrder.from_json(json.loads(json.dumps(order.to_json())))
        oid = restored.client_order_id
        self.tracker.all_updatable_orders[oid] = restored
        self.tracker.all_fillable_orders[oid] = restored
        self.connector.in_flight_orders[oid] = restored
        return restored

    def test_start_on_a_v10_stop_with_and_without_an_open_order(self):
        for left_open in (False, True):
            with self.subTest(left_open=left_open):
                self._state_path = self._state_path.with_name(f"v10-{left_open}.json")
                self.balances.update(XMR=[D(0)] * 2, USDT=[D(250)] * 2)
                previous = self.start_v10()
                self.assertNotIn("run", self.state())
                self.assertEqual([(TradeType.BUY, 100, 1)], self.proposals(previous))
                order = self.restore()
                base, fee = ("0.2", "0.1") if left_open else ("1", "0.5")
                self.fill(order, "old", base, fee)
                unresolved = []
                if left_open:
                    unresolved = [dict(self.unresolved(), filled_base=base, filled_quote="20", trade_ids=["old"])]
                else:
                    self.end(order)
                purchase = _filled_exec("buy_100", TradeType.BUY, 100, "buy", filled_base=base,
                                        filled_quote=order.executed_amount_quote, fees=fee, close_ts=1000)
                result = previous.finish([purchase], unresolved)
                self.assertEqual("booked", result["result"])
                saved = self.state()
                self.assertNotIn("run", saved)
                self.assert_v10_fields(saved)
                self.assertEqual(result["unresolved_orders"], saved.get("unresolved_orders", []))
                self.assertEqual(["prior"] if left_open else [], [e["order_id"] for e in result["unresolved_orders"]])
                self.tracker.all_fillable_orders.clear()
                if left_open:
                    order = self.restore_from_tracker_state(order)
                current = self.ladder()
                self.cycle(current, 1001)
                self.assertNotIn("after_crash", current.get_custom_info())
                self.assertEqual(1, current._purse.fills_seen_total())
                if left_open:
                    self.assert_money("0.2", "80.9")
                    self.assertEqual([], self.proposals(current))
                    self.fill(order, "next", "0.8", "0.4")
                    self.end(order)
                    self.cycle(current, 1002)
                    self.assertEqual(2, current._purse.fills_seen_total())
                self.assert_money(1, "0.5")
                self.assertEqual([(TradeType.SELL, 110, 1)], self.proposals(current))
                self.assertEqual("nothing_to_book", current.finish([], [])["result"])

    def test_previous_state_without_an_order_and_back_again(self):
        before = self.write_previous_state([])
        ctrl = self.ladder()
        self.cycle(ctrl)
        self.assertEqual([(TradeType.BUY, 100, 1)], self.proposals(ctrl))
        ctrl.executors_info = [self.buy("0.5", {"USDT": "-0.1"})]
        self.cycle(ctrl)
        running = self.state()
        self.assertIn("run", running)
        self.assertEqual(before["schema_version"], running["schema_version"])
        # The previous reader copies the object and rejects negative legacy money fields.
        for value in running["booked_fill_progress"].values():
            for key in ("base", "quote", "fees"):
                self.assertGreaterEqual(D(value[key]), 0)
        self.assertEqual("nothing_to_book", ctrl.finish(ctrl.executors_info, [])["result"])
        rollback = self.state()
        self.assertNotIn("run", rollback)
        self.assertTrue(before.keys() <= rollback.keys())
        self.assertEqual(D("-0.1"), D(rollback["booked_fill_progress"]["buy"]["native_fees"]["USDT"]))
        previous = self.start_v10()
        self.assert_money("0.5", "51.1")
        self.assertEqual(1, previous._purse.fills_seen_total())
        sale = _filled_exec("sell_111", TradeType.SELL, 111, "sale", filled_base="0.25",
                            filled_quote="27.75", fees="0.25", close_ts=1000)
        previous.executors_info = [sale]
        self.cycle(previous)
        self.assert_money("0.25", "78.6")
        self.assertEqual("nothing_to_book", previous.finish([sale], [])["result"])
        self.assertNotIn("run", self.state())
        self.assert_v10_fields(self.state())
        self.assert_money("0.25", "78.6")
        current = self.ladder()
        self.cycle(current)
        self.assert_money("0.25", "78.6")
        self.assertEqual(2, current._purse.fills_seen_total())
        self.assertEqual(before["previous_extension"], self.state()["previous_extension"])
        self.assertNotEqual(running["run"]["id"], self.state()["run"]["id"])
        self.assertEqual([(TradeType.BUY, 100, D("0.778217"))], self.proposals(current))

    def test_back_and_forward_with_an_open_order(self):
        ctrl = self.ladder()
        self.cycle(ctrl)
        order = self.restore()
        self.fill(order, "before", "0.2", "0.1")
        entry = dict(self.unresolved(), filled_base="0.2", filled_quote="20", trade_ids=["before"])
        self.assertEqual("booked", ctrl.finish([self.buy("0.2", {"USDT": "0.1"})], [entry])["result"])
        self.assertNotIn("run", self.state())
        self.assert_money("0.2", "80.9")
        order = self.restore_from_tracker_state(order)
        previous = self.start_v10()
        self.assertEqual([], self.proposals(previous))
        self.assertEqual([("buy", order)], previous.get_earlier_orders())
        self.assertEqual(1, previous._purse.fills_seen_total())
        self.assert_money("0.2", "80.9")
        before, = self.state()["unresolved_orders"]
        self.assertEqual(["before"], before["trade_ids"])
        # Only the tracker knows this fill. It arrives after the last priced
        # cycle, so the stop has to book it and carry the still-open order.
        self.fill(order, "rollback", "0.3", "0.15")
        self.assertTrue(set(before["trade_ids"]) < set(order.order_fills))
        result = previous.finish([], [])
        self.assertEqual("booked", result["result"])
        saved = self.state()
        self.assertNotIn("run", saved)
        self.assert_v10_fields(saved)
        self.assertEqual(result["unresolved_orders"], saved["unresolved_orders"])
        carried, = saved["unresolved_orders"]
        self.assertEqual(["before", "rollback"], carried["trade_ids"])
        for key, expected in (("base", "0.5"), ("quote", "50"), ("fees", "0.25")):
            self.assertEqual(D(expected), D(carried["booked_" + key]))
            self.assertEqual(D(expected), D(saved["booked_fill_progress"]["buy"][key]))
        self.assert_money("0.5", "50.75")
        order = self.restore_from_tracker_state(order)
        current = self.ladder()
        self.cycle(current, 1001)
        self.assertNotIn("after_crash", current.get_custom_info())
        self.assertEqual([], self.proposals(current))
        self.assert_money("0.5", "50.75")
        self.assertEqual(2, current._purse.fills_seen_total())
        self.fill(order, "forward", "0.5", "0.25")
        self.end(order)
        self.cycle(current, 1002)
        self.assert_money(1, "0.5")
        self.assertEqual(3, current._purse.fills_seen_total())
        self.assertEqual([(TradeType.SELL, 110, 1)], self.proposals(current))
        self.assertEqual("nothing_to_book", current.finish([], [])["result"])
        self.assertEqual([], self.state()["unresolved_orders"])
        self.assert_money(1, "0.5")

    def test_rollback_preserving_an_interrupted_run_still_needs_its_answer(self):
        self.cycle(self.ladder())
        marker = self.state()["run"]
        previous = self.start_v10()
        self.assertEqual([(TradeType.BUY, 100, 1)], self.proposals(previous))
        self.assertEqual(marker, self.state()["run"])
        purchase = _filled_exec("buy_100", TradeType.BUY, 100, "rollback", filled_base="0.4",
                                filled_quote="40", fees="0.2", close_ts=1000)
        self.assertEqual("booked", previous.finish([purchase], [])["result"])
        self.assert_v10_fields(self.state())
        self.assertEqual(marker, self.state()["run"])
        self.assert_money("0.4", "60.8")
        current = self.ladder()
        self.cycle(current, 1001)
        self.assertEqual([], self.proposals(current))
        self.assertIn(f"go_on {marker['id']}", current.to_format_status()[0])
        self.assertEqual(1, current._purse.fills_seen_total())
        current.config.after_crash = f"go_on {marker['id']}"
        self.cycle(current, 1002)
        self.assert_money("0.4", "60.8")
        self.assertNotEqual(marker["id"], self.state()["run"]["id"])
        self.assertEqual([(TradeType.BUY, 100, D("0.601980"))], self.proposals(current))

    def test_previous_state_with_open_order_keeps_its_booked_part(self):
        order = self.restore()
        self.fill(order, "old", "0.2", "0.1")
        entry = dict(self.unresolved(), filled_base="0.2", filled_quote="20", trade_ids=["old"],
                     booked_base="0.2", booked_quote="20", booked_fees="0.1")
        previous = self.write_previous_state([entry])
        previous.update(owned_quote="80.9", owned_base="0.2")
        self._state_path.write_text(json.dumps(previous), encoding="utf-8")
        ctrl = self.ladder()
        self.cycle(ctrl)
        self.assertEqual([], self.proposals(ctrl))
        self.assert_money("0.2", "80.9")
        self.fill(order, "new", "0.8", "0.4")
        self.end(order)
        self.cycle(ctrl, 1001)
        self.assert_money(1, "0.5")
        self.assertEqual([(TradeType.SELL, 110, 1)], self.proposals(ctrl))
        self.assertEqual(1, ctrl._purse.fills_seen_total())

    def test_failed_start_write_cannot_propose_and_retries(self):
        self.write_previous_state([])
        ctrl = self.ladder()
        with patch.object(ctrl, "_write_state_to_disk", side_effect=OSError("disk full")):
            self.cycle(ctrl)
            self.assertEqual([], self.proposals(ctrl))
            self.assertNotIn("run", self.state())
        self.cycle(ctrl, 1001)
        self.assertIn("run", self.state())
        self.assertEqual([(TradeType.BUY, 100, 1)], self.proposals(ctrl))

    def test_stale_totals_neither_begin_nor_clear_the_watch(self):
        ctrl = self.ladder(ledger_overclaim_reanchor_seconds=120)
        self.cycle(ctrl)
        ctrl.executors_info = [self.buy("0.5", {"USDT": "0"})]
        self.balances.update(USDT=[D(20)] * 2, XMR=[D("0.5")] * 2)
        self.poll_balances(11000)
        self.cycle(ctrl, 1001)
        self.cycle(ctrl, 1200)
        self.assertIsNone(ctrl._overclaim_since)
        self.poll_balances(11002)
        self.cycle(ctrl, 1201)
        self.assertEqual(1201, ctrl._overclaim_since)
        self.balances["USDT"] = [D(250)] * 2
        self.poll_balances(11001)
        self.cycle(ctrl, 1300)
        self.assertEqual(1201, ctrl._overclaim_since)
        self.assert_money("0.5", 51)
        self.balances["USDT"] = [D(20)] * 2
        self.poll_balances(11320)
        self.cycle(ctrl, 1322)
        self.assert_money("0.5", 20)
