"""Exercise the controller through the three trading connectors, their recorders and loopback exchanges."""
import asyncio
import json
import os
import tempfile
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from test.hummingbot.connector.exchange.crypto_com.crypto_com_dialect import CryptoComDialect, CryptoComOrdersTestCase
from test.hummingbot.connector.exchange.robinhood.robinhood_dialect import RobinhoodOrdersTestCase
from test.hummingbot.connector.exchange.webull.test_webull_orders import WebullOrdersTestCase
from test.hummingbot.connector.exchange.webull.webull_dialect import WebullDialect
from unittest.mock import patch

from pydantic import ValidationError

from controllers.generic import one_order_test
from controllers.generic.one_order_test import OneOrderTest, OneOrderTestConfig
from hummingbot.client.config.trade_fee_schema_loader import TradeFeeSchemaLoader
from hummingbot.connector.markets_recorder import MarketsRecorder
from hummingbot.connector.utilities.polled_exchange import polled_constants
from hummingbot.core.data_type.common import MarketDict
from hummingbot.core.data_type.in_flight_order import OrderState
from hummingbot.core.data_type.trade_fee import TradeFeeSchema
from hummingbot.core.trading_core import GatewayHttpClient, TradingCore
from hummingbot.data_feed.market_data_provider import MarketDataProvider


def config(**changes):
    return OneOrderTestConfig(**{
        "id": "first", "test_id": "trial-1", "connector_name": "webull", "trading_pair": "BTC-USD",
        "amount": "0.025", "limit_price": "99", "min_distance_pct": "1",
        "send_until": datetime.now(timezone.utc).replace(microsecond=0) + timedelta(hours=1), **changes})


class TestConfig(unittest.TestCase):
    def test_loading_and_reloading_from_the_dashboard(self):
        terms = config(send_until="2031-01-01T17:30:00-07:00")
        self.assertIs(OneOrderTest, terms.get_controller_class())
        self.assertIn("send_until", OneOrderTestConfig.model_json_schema()["required"])
        description = OneOrderTestConfig.model_json_schema()["properties"]["test_id"]["description"]
        self.assertIn("data folder", description)
        self.assertIn("fresh deployment can send again", description)
        self.assertEqual({"webull": {"BTC-USD", "ETH-USD"}}, terms.update_markets(MarketDict(webull={"ETH-USD"})))
        self.assertEqual(Decimal("3"), terms.max_cost_quote)
        self.assertEqual("2031-01-01T17:30:00-07:00", terms.model_dump(mode="json")["send_until"])
        new = dict(test_id="next", connector_name="robinhood", trading_pair="ETH-USD", amount="0.03",
                   limit_price="100", min_distance_pct="0", max_cost_quote="5", send_until="2032-10-01T12:00:00Z")
        controller = OneOrderTest(terms, None, asyncio.Queue())
        controller.update_config(config(**new))
        for key, value in new.items():
            with self.subTest(key=key):
                self.assertEqual(getattr(terms, key), getattr(controller.config, key))
                with self.assertRaises(ValidationError):
                    setattr(controller.config, key, value)

    def test_unsafe_or_ambiguous_settings(self):
        for key, values in {
            "send_until": [datetime(2030, 1, 1), "2031-01-01T00:00:00", 2000000000, "2000000000"],
            "trading_pair": ["BTC", "BTC-EUR", "BTC-USD\nmore"], "connector_name": ["other", "webull_paper_trade"],
            "test_id": ["", "../trial", "trial/1", r"trial\1", "trial:1", "trial\n", " "],
            "max_cost_quote": ["0", "5.0000000000000001", "Infinity"], "amount": ["-1", "0", "NaN"],
            "limit_price": ["-1", "0", "Infinity"], "min_distance_pct": ["-1", "100", "NaN"]
        }.items():
            for value in values:
                with self.subTest(key=key, value=value), self.assertRaises(ValidationError):
                    config(**{key: value})


class _OrderChecks:
    """Each fixture supplies a real connector and recorder. Run its usual status passes on demand."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.patch(one_order_test, "data_path", return_value=folder.name)
        self.clock = self.patch(one_order_test, "monotonic", return_value=10.0)
        self.provider = MarketDataProvider({self.connector.name: self.connector})
        self.controller = self.make_controller()
        await self.connector.order_book_tracker._init_order_books()
        await self.connector._status_polling_loop_fetch_updates()
        self.assertTrue(self.connector.ready)
        self.assertFalse(self.connector.is_balance_settling)

    def make_controller(self, **changes):
        terms = config(**{"connector_name": self.connector.name, "trading_pair": self.PAIR, **changes})
        return OneOrderTest(terms, self.provider, asyncio.Queue())

    def lines(self, controller=None):
        return "\n".join((controller or self.controller).to_format_status())

    def assert_private(self, text):
        for value in self.stand_in.secrets():
            self.assertFalse(value in text, "A stand-in secret or a request detail was disclosed.")

    async def assert_placements(self, count):
        # buy() schedules a task. Give even an unexpected placing the time to reach the stand-in.
        await self.until(lambda: not self.connector._pending_sends and not self.connector._placing_in_progress)
        self.assertEqual(count, len(self.stand_in.requests_for(self.PLACE)))

    async def send(self):
        await self.controller.control_task()
        order_id = self.controller._client_id
        self.assertIsNotNone(order_id, self.lines())
        order = await self.outcome_of(order_id)
        await self.assert_placements(1)
        return order

    async def assert_never_again(self):
        # When the connector has no order left, only the spent flag and the durable claim prevent another buy.
        for controller in (self.controller, self.make_controller(id="restarted", limit_price="98")):
            for _ in range(3):
                await controller.control_task()
        await self.assert_placements(1)

    async def test_limit_buy_then_open_partial_fill_repeat_and_fill(self):
        connections = self.connector._web_assistants_factory._connections_factory
        check_request, apply_report = connections._check_before_sending, self.connector._apply_snapshot
        with self.assertLogs(self.controller.logger(), level="INFO") as logs:
            order = await self.send()
            order_id = order.client_order_id
            placed = self.stand_in.orders[order_id]
            self.assertEqual(("BUY", "LIMIT", Decimal("0.025"), Decimal("99")),
                             (placed.side.upper(), placed.order_type.upper(), placed.amount, placed.price))
            self.assertEqual(self.PAIR, order.trading_pair)
            self.assertEqual(placed.exchange_order_id, order.exchange_order_id)
            self.assertEqual(check_request, connections._check_before_sending)
            self.assertNotIn("open on exchange", self.lines())
            self.clock.return_value = 12.0
            self.assertTrue(await self.read())
            self.assertEqual(apply_report, self.connector._apply_snapshot)
            self.clock.return_value = 13.0
            self.stand_in.fill(order_id, "0.01", "98", "0.005")
            self.assertTrue(await self.read())
            self.assertEqual(OrderState.PARTIALLY_FILLED, order.current_state)
            self.assertIn("State PARTIALLY_FILLED", self.lines())
            self.assertTrue(await self.read())
            await self.controller.control_task()
            self.clock.return_value = 17.0
            self.stand_in.fill(order_id, "0.015", "98", "0.006")
            self.assertTrue(await self.read())
            self.assertEqual(OrderState.FILLED, order.current_state)
            self.assertFalse(self.connector.in_flight_orders)
            await self.controller.control_task()
        lines = [record.getMessage() for record in logs.records]
        self.assertEqual(6, len(lines))
        self.assertEqual([f"+0.0s sent {order_id}", "+0.0s exchange order id received", "+2.0s open on exchange"],
                         lines[:3])
        self.assertRegex(lines[3], r"^\+3\.0s fill 0\.010* at 98(\.0+)? fee 0\.0050* USD$")
        self.assertRegex(lines[4], r"^\+7\.0s fill 0\.0150* at 98(\.0+)? fee 0\.0060* USD$")
        self.assertEqual("+7.0s ended FILLED", lines[-1])
        self.assertEqual(lines, self.controller.to_format_status()[-6:])
        self.assert_private(self.lines())
        self.assertTrue(self.controller.actions_queue.empty())
        await self.assert_never_again()

    async def test_refusal_is_final_and_discloses_no_answer(self):
        self.stand_in.refuse_next(self.PLACE, *self.REFUSAL)
        with self.assertLogs(self.controller.logger(), level="INFO") as logs:
            order = await self.send()
            self.assertEqual(OrderState.FAILED, order.current_state)
            self.assertFalse(self.stand_in.orders)
            self.assertIn("ended refused", self.lines())
            self.assertNotIn("exchange order id received", self.lines())
            await self.assert_never_again()
        self.assert_private(self.lines() + "\n".join(logs.output))

    async def test_an_id_without_an_open_report_still_warns_until_shown(self):
        order = await self.send()
        self.stand_in.hide_order(order.client_order_id)
        await self.read()
        self.assertIn("exchange order id received", self.lines())
        self.assertNotIn("open on exchange", self.lines())
        self.clock.return_value += 60
        with self.assertLogs(self.controller.logger(), level="WARNING") as logs:
            await self.controller.control_task()
        self.assertEqual(1, len(logs.records))
        self.stand_in.hide_order(order.client_order_id, seconds=0)
        self.assertTrue(await self.read())
        self.assertIn("+60.0s open on exchange", self.lines())
        self.clock.return_value += 60
        with self.assertNoLogs(self.controller.logger(), level="WARNING"):
            await self.controller.control_task()
        await self.assert_placements(1)

    async def test_lost_answer_then_unseen_then_filled_before_the_first_sighting(self):
        self.patch(polled_constants, "PLACE_ORDER_TIMEOUT", 0.5)
        self.stand_in.lose_next_answer(self.PLACE)
        order = await self.send()
        order_id = order.client_order_id
        self.assertIn(order_id, self.stand_in.orders)
        self.assertEqual(polled_constants.UNKNOWN_EXCHANGE_ORDER_ID, order.exchange_order_id)
        self.stand_in.hide_order(order_id)
        await self.read()
        with self.assertLogs(self.controller.logger(), level="WARNING") as logs:
            for elapsed in (59, 60, 61, 119, 120, 121):
                self.clock.return_value = 10.0 + elapsed
                await self.controller.control_task()
        self.assertEqual(["+60.0s", "+120.0s"], [record.getMessage().split()[0] for record in logs.records])
        self.assertIn("outcome unknown", self.lines())
        self.assertNotIn("open on exchange", self.lines())
        self.assertNotIn("exchange order id received", self.lines())
        self.assertNotIn("ended", self.lines())
        self.stand_in.fill(order_id, "0.025", "97")
        self.stand_in.hide_order(order_id, seconds=0)
        self.assertTrue(await self.read())
        self.assertEqual(OrderState.FILLED, order.current_state)
        self.assertIn("exchange order id received", self.lines())
        self.assertNotIn("open on exchange", self.lines())
        self.assertIn("estimated", self.lines())
        self.assertIn("ended FILLED", self.lines())
        self.clock.return_value += 60
        with self.assertNoLogs(self.controller.logger(), level="WARNING"):
            await self.controller.control_task()
        await self.assert_never_again()

    async def test_partial_fill_then_cancel_from_outside(self):
        order = await self.send()
        self.stand_in.fill(order.client_order_id, "0.01", "98", "0.005")
        self.assertTrue(await self.read())
        self.stand_in.end_order(order.client_order_id, self.dialect.CANCELED)
        self.assertTrue(await self.read())
        self.assertEqual(OrderState.CANCELED, order.current_state)
        self.assertEqual(1, self.lines().count("fill 0.01"))
        self.assertIn("ended CANCELED", self.lines())
        self.assertFalse(self.stand_in.requests_for(self.dialect.CANCEL_PATH))
        await self.assert_never_again()

    async def test_ordinary_bot_stop_cancels_and_reports_the_open_order(self):
        order = await self.send()
        self.assertTrue(await self.read())
        self.controller.stop()
        self.controller.finish([], [])
        with patch.object(GatewayHttpClient, "get_instance"):
            core = TradingCore({})
        core.connector_manager.connectors[self.connector.name] = self.connector
        self.assertTrue(await core.cancel_outstanding_orders())
        self.assertEqual(1, len(self.stand_in.requests_for(self.dialect.CANCEL_PATH)))
        self.assertEqual(self.dialect.CANCELED, self.stand_in.orders[order.client_order_id].state)
        self.assertEqual(OrderState.CANCELED, order.current_state)
        self.assertIn("ended CANCELED", self.lines())
        self.controller.stop_awaiting_late_fills()
        await self.assert_never_again()


class TestRobinhood(_OrderChecks, RobinhoodOrdersTestCase):
    PAIR = "BTC-USD"
    REFUSAL = (400, "validation_error")

    async def test_foreign_open_order_does_not_exhaust_the_shared_read_budget(self):
        other = self.stand_in.place_order(str(uuid.uuid4()), "ETH-USD", "buy", "limit", "5", "1")
        other.exchange_order_id = str(uuid.uuid4())
        before = len(self.stand_in.requests_for(self.LIST))
        # Two pairs, each with pending and open. Simulate a minute of one-second ticks.
        with self.assertLogs(self.controller.logger(), level="INFO") as logs:
            for second in range(60):
                await self.controller.control_task()
                scans = 1 + second // (2 * self.connector.ORDER_POLL_INTERVAL)
                self.assertEqual(before + 4 * scans, len(self.stand_in.requests_for(self.LIST)))
                self.clock.return_value += 1
        self.assertEqual(["waiting for no open orders on the exchange"], [r.getMessage() for r in logs.records])
        self.assertEqual(12, len(self.stand_in.requests_for(self.LIST)) - before)
        self.assertFalse(list(self.folder.iterdir()))
        await self.assert_placements(0)
        self.stand_in.end_order(other.client_order_id, self.dialect.CANCELED)
        await self.send()
        self.assertEqual(16, len(self.stand_in.requests_for(self.LIST)) - before)


class TestCryptoCom(_OrderChecks, CryptoComOrdersTestCase):
    PLACE = CryptoComDialect.PLACE_PATH
    REFUSAL = CryptoComDialect.INVALID_QUANTITY

    async def test_restart_before_during_and_after_sending(self):
        gate = asyncio.Event()
        before = self.make_controller()
        before.set_startup_gate(gate)
        await before.control_task()
        before.stop()
        self.assertFalse(list(self.folder.iterdir()))
        await self.assert_placements(0)

        # A fresh controller after the durable write but before the connector's scheduled task has begun.
        with patch.object(self.connector, "buy", wraps=self.connector.buy) as buy:
            await self.controller.control_task()
            buy.assert_called_once()
            path, = self.folder.iterdir()
            original = path.read_bytes()
            saved = json.loads(original)
            terms = self.controller.config.model_dump(mode="json")
            for field in ("test_id", "connector_name", "trading_pair", "limit_price", "amount", "max_cost_quote",
                          "min_distance_pct", "send_until"):
                self.assertEqual(terms[field], saved[field])
            self.assertIsNotNone(datetime.fromisoformat(saved["created_at"]).utcoffset())
            self.assert_private(original.decode())
            during = self.make_controller()
            await during.control_task()
            self.assertIn("already used", self.lines(during))
            order = await self.outcome_of(self.controller._client_id)
            self.assertEqual(OrderState.OPEN, order.current_state)
            buy.assert_called_once()
        await self.connector.stop_network()
        await self.restart()
        self.provider.connectors[self.connector.name] = self.connector
        await self.connector.order_book_tracker._init_order_books()
        await self.connector._status_polling_loop_fetch_updates()
        self.assertIn(order.client_order_id, self.connector.in_flight_orders)
        await self.make_controller().control_task()
        self.stand_in.end_order(order.client_order_id, self.dialect.CANCELED)
        self.assertTrue(await self.read())
        self.assertFalse(self.connector.in_flight_orders)
        self.assertTrue(self.connector.ready)
        await self.assert_never_again()
        self.assertEqual(original, path.read_bytes())

    async def test_commit_failure_in_the_connector_is_final(self):
        with patch.object(MarketsRecorder, "_shared_instance", None):
            await self.controller.control_task()
            order = await self.outcome_of(self.controller._client_id)
        self.assertEqual(OrderState.FAILED, order.current_state)
        self.assertIn("ended not sent", self.lines())
        await self.controller.control_task()
        await self.make_controller().control_task()
        await self.assert_placements(0)

    async def test_failed_buy_call_consumes_the_id_without_exposing_the_exception(self):
        with patch.object(self.connector, "buy", side_effect=RuntimeError("private")) as buy:
            with self.assertLogs(self.controller.logger(), level="ERROR") as logs:
                await self.controller.control_task()
                await self.controller.control_task()
            buy.assert_called_once()
        self.assertNotIn("private", self.lines() + "\n".join(logs.output))
        self.assertIn("outcome unknown", self.lines())
        await self.make_controller().control_task()
        await self.assert_placements(0)

    async def test_default_fee_is_a_floor_and_configured_fee_can_be_larger(self):
        # The fixture sets a 1% taker fee. The connector also knows a 0.5% default.
        with patch.object(self.connector, "buy", wraps=self.connector.buy) as buy:
            await self.make_controller(max_cost_quote="2.49").control_task()
            buy.assert_not_called()
            low = TradeFeeSchema(taker_percent_fee_decimal=Decimal("0.001"))
            with patch.object(TradeFeeSchemaLoader, "configured_schema_for_exchange", return_value=low):
                await self.make_controller(max_cost_quote="2.48").control_task()
                buy.assert_not_called()
            with patch.object(self.connector, "_default_fee_percent", None):
                await self.controller.control_task()
                buy.assert_not_called()
        await self.assert_placements(0)
        await self.send()


class TestWebull(_OrderChecks, WebullOrdersTestCase):
    PLACE = WebullDialect.PLACE_PATH
    REFUSAL = (417, "TRADING_SESSION_MUST_BE_CORE")

    async def test_waits_once_for_each_condition_then_sends_the_same_terms(self):
        gate = asyncio.Event()
        self.controller.set_startup_gate(gate)
        with self.assertLogs(self.controller.logger(), level="INFO") as logs:
            async def waiting_for(reason):
                count = len(logs.records)
                for _ in range(3):
                    await self.controller.control_task()
                self.assertEqual(count + 1, len(logs.records))
                self.assertIn(reason, logs.records[-1].getMessage())
                self.assertIn(reason, self.lines())
                self.assertFalse(list(self.folder.iterdir()))
                await self.assert_placements(0)

            await waiting_for("permission")
            gate.set()
            self.connector.order_book_tracker._order_books_initialized.clear()
            await waiting_for("trading connector")
            self.connector.order_book_tracker._order_books_initialized.set()
            self.connector._note_incomplete_pass()
            await waiting_for("account update")
            await self.connector._status_polling_loop_fetch_updates()
            rule = self.connector.trading_rules.pop(self.PAIR)
            await waiting_for("trading rule")
            self.connector.trading_rules[self.PAIR] = rule
            with patch.object(polled_constants, "PRICE_MAX_AGE", -1):
                await waiting_for("fresh bid")
            self.stand_in.set_quote(self.PAIR, "99.99", "101")
            await self.update_quotes([self.PAIR])
            await waiting_for("distance")
            self.stand_in.set_quote(self.PAIR, "100", "101")
            await self.update_quotes([self.PAIR])
            self.stand_in.set_balance("USD", "20", "2.48")  # enough before fees
            await self.connector._update_balances()
            await waiting_for("available funds")
            self.stand_in.set_balance("USD", "20", "2.49975")
            await self.connector._update_balances()
            self.stand_in.place_order("elsewhere", self.OTHER_PAIR, "BUY", "LIMIT", "5", "1")
            await waiting_for("open orders on the exchange")
            self.stand_in.end_order("elsewhere", self.dialect.CANCELED)
            self.clock.return_value += len(self.connector.trading_pairs) * self.connector.ORDER_POLL_INTERVAL
            order = await self.send()
            self.assertEqual((Decimal("0.025"), Decimal("99")), (order.amount, order.price))
        text = self.lines() + "\n".join(logs.output)
        self.assert_private(text)
        self.assertNotIn("2.48", text)
        self.assertNotIn("2.49975", text)

    async def test_bad_terms_never_reach_buy_or_consume_an_id(self):
        with patch.object(self.connector, "buy", wraps=self.connector.buy) as buy:
            for changes in ({"amount": "0.02501"}, {"limit_price": "98.999"}, {"amount": "0.00001"},
                            {"amount": "0.02"}, {"max_cost_quote": "2.49"}, {"amount": "0.0301"},
                            {"amount": "0.0501", "max_cost_quote": "5"}, {"min_distance_pct": "1.0001"},
                            {"send_until": datetime.now(timezone.utc)}, {"manual_kill_switch": True}):
                with self.subTest(**changes):
                    waiting = self.make_controller(**changes)
                    await waiting.control_task()
                    await waiting.control_task()
                    buy.assert_not_called()
                    self.assertFalse(list(self.folder.iterdir()))
        await self.assert_placements(0)

    async def test_wait_names_the_blocking_rule_once_without_account_details(self):
        for changes, reason in (
            ({"limit_price": "0.001"}, "lower than the price step"),
            ({"amount": "0.00001"}, "lower than minimum order size"),
            ({"amount": "0.02"}, "lower than minimum notional size"),
            ({"amount": "5001"}, "higher than maximum order size"),
            ({"amount": "1200"}, "higher than the maximum value"),
        ):
            with self.subTest(**changes):
                waiting = self.make_controller(**changes)
                with self.assertLogs(waiting.logger(), level="INFO") as logs:
                    await waiting.control_task()
                    await waiting.control_task()
                self.assertEqual(1, len(logs.records))
                self.assertIn(reason, logs.records[0].getMessage())
                self.assertIn(reason, self.lines(waiting))
                self.assert_private(self.lines(waiting) + logs.output[0])
        self.connector._note_refused_cancel(403)
        await self.controller.control_task()
        self.assertIn("refuses the key or the signature", self.lines())
        self.assert_private(self.lines())
        self.assertFalse(list(self.folder.iterdir()))
        await self.assert_placements(0)

    async def test_zero_distance_allows_crossing_and_the_inclusive_cost_boundary(self):
        self.controller = self.make_controller(limit_price="101", min_distance_pct="0", max_cost_quote="2.55025")
        order = await self.send()
        self.assertEqual(Decimal("101"), self.stand_in.orders[order.client_order_id].price)

    async def test_damaged_saved_order_blocks_even_when_ready(self):
        self.connector.restore_tracking_states({"damaged": {}})
        self.assertTrue(self.connector.ready)
        await self.controller.control_task()
        self.assertIn("unresolved", self.lines())
        self.assertFalse(list(self.folder.iterdir()))
        await self.assert_placements(0)

    async def test_other_pending_and_unknown_order_even_on_another_pair_blocks(self):
        self.stand_in.drop_next_request(self.PLACE, is_closed=True)
        other = self.start_order(trading_pair=self.OTHER_PAIR, amount="1", price="5")
        await self.controller.control_task()
        self.assertIn("unresolved", self.lines())
        order = await self.outcome_of(other)
        self.assertEqual(polled_constants.UNKNOWN_EXCHANGE_ORDER_ID, order.exchange_order_id)
        await self.make_controller().control_task()
        self.assertFalse(list(self.folder.iterdir()))
        await self.assert_placements(1)

    async def test_a_failed_open_order_read_cannot_mean_empty(self):
        before = len(self.stand_in.requests_for(self.dialect.OPEN_ORDERS_PATH))
        self.stand_in.refuse_next(self.dialect.OPEN_ORDERS_PATH, 503, "BUSY")
        with self.assertLogs(self.controller.logger(), level="INFO") as logs:
            await self.controller.control_task()
            await self.controller.control_task()
        self.assertEqual(1, len(logs.records))
        self.assertIn("PolledAnswerIncompleteError", logs.records[0].getMessage())
        self.assertIn("PolledAnswerIncompleteError", self.lines())
        self.assert_private(self.lines() + logs.output[0])
        self.assertEqual(before + 1, len(self.stand_in.requests_for(self.dialect.OPEN_ORDERS_PATH)))
        await self.assert_placements(0)
        self.assertFalse(list(self.folder.iterdir()))
        self.clock.return_value += len(self.connector.trading_pairs) * self.connector.ORDER_POLL_INTERVAL
        await self.send()

    async def test_no_connection_at_dispatch_is_reported_as_not_sent(self):
        waiting, release = self.hold_back_the_placing()
        with self.assertLogs(self.controller.logger(), level="INFO") as logs:
            await self.controller.control_task()
            await asyncio.wait_for(waiting.wait(), 5)
            self.stand_in.stop()
            try:
                release.set()
                order = await self.outcome_of(self.controller._client_id)
            finally:
                self.stand_in.start()
        self.assertEqual("NoConnectionError", self.failure_of(order.client_order_id)[0])
        self.assertEqual(OrderState.FAILED, order.current_state)
        self.assertIn("ended not sent (no connection)", logs.records[-1].getMessage())
        self.assertIn("ended not sent (no connection)", self.lines())
        self.assert_private(self.lines() + "\n".join(logs.output))
        await self.controller.control_task()
        await self.make_controller().control_task()
        await self.assert_placements(0)

    async def test_a_booked_fill_stops_warnings_even_if_the_report_lacks_the_rest(self):
        order = await self.send()
        self.stand_in.fill(order.client_order_id, "0.01", "98", "0.005")
        for _ in range(2):
            self.change_row(order, status=self.dialect.FILLED)
            self.assertFalse(await self.read())
            self.assertEqual(OrderState.PARTIALLY_FILLED, order.current_state)
            self.assertEqual(1, self.lines().count("fill 0.01"))
            self.assertNotIn("ended", self.lines())
            self.assertNotIn("open on exchange", self.lines())
            self.clock.return_value += 60
            with self.assertNoLogs(self.controller.logger(), level="WARNING"):
                await self.controller.control_task()
        self.assertTrue(await self.read())
        self.assertEqual(1, self.lines().count("open on exchange"))
        self.stand_in.fill(order.client_order_id, "0.015", "98", "0.006")
        self.assertTrue(await self.read())
        self.assertIn("ended FILLED", self.lines())
        await self.assert_never_again()

    async def test_two_controllers_that_both_saw_no_file_can_only_claim_it_once(self):
        gate = asyncio.Event()
        other = self.make_controller(id="second")
        for controller in (self.controller, other):
            controller.set_startup_gate(gate)
            await controller.control_task()
        self.assertFalse(list(self.folder.iterdir()))
        gate.set()
        order = await self.send()
        self.stand_in.end_order(order.client_order_id, self.dialect.CANCELED)
        self.assertTrue(await self.read())
        self.assertFalse(self.connector.in_flight_orders)
        await other.control_task()
        self.assertIn("already used", self.lines(other))
        await self.assert_placements(1)

    async def test_deadline_rechecked_after_durable_write(self):
        with patch.object(one_order_test, "_now", return_value=datetime.now(timezone.utc)) as now:
            real_sync = os.fsync

            def sync_then_expire(fd):
                real_sync(fd)
                now.return_value = self.controller.config.send_until

            with patch.object(os, "fsync", side_effect=sync_then_expire):
                await self.controller.control_task()
        self.assertEqual(1, len(list(self.folder.iterdir())))
        self.assertIsNone(self.controller._client_id)
        await self.controller.control_task()
        await self.make_controller().control_task()
        await self.assert_placements(0)

    async def test_marker_fsynced_before_buy_and_never_replaced_even_if_damaged(self):
        original_buy = self.connector.buy
        evidence = []
        with patch.object(os, "fsync", wraps=os.fsync) as sync:
            def at_buy(*args, **kwargs):
                path, = self.folder.iterdir()
                evidence.append((sync.call_count, json.loads(path.read_bytes())["test_id"]))
                return original_buy(*args, **kwargs)

            with patch.object(self.connector, "buy", side_effect=at_buy):
                order = await self.send()
        self.assertEqual([(2 if os.name == "posix" else 1, "trial-1")], evidence)
        self.stand_in.end_order(order.client_order_id, self.dialect.CANCELED)
        self.assertTrue(await self.read())
        path, = self.folder.iterdir()
        for damaged in (b"{", b""):
            path.write_bytes(damaged)
            restarted = self.make_controller(test_id="trial-1", id="changed")
            await restarted.control_task()
            self.assertIn("already used", self.lines(restarted))
            self.assertEqual(damaged, path.read_bytes())
        await self.assert_never_again()

    async def test_failed_open_and_failed_fsync_are_permanent_even_after_recovery(self):
        unavailable = self.make_controller()
        with patch.object(Path, "open", side_effect=PermissionError("private")):
            await unavailable.control_task()
        await unavailable.control_task()
        self.assertFalse(list(self.folder.iterdir()))
        with self.assertLogs(self.controller.logger(), level="ERROR") as logs:
            with patch.object(os, "fsync", side_effect=OSError("private")):
                await self.controller.control_task()
        self.assertNotIn("private", self.lines() + "\n".join(logs.output))
        self.assertEqual(1, len(list(self.folder.iterdir())))
        await self.controller.control_task()
        await self.make_controller().control_task()
        await self.assert_placements(0)

    async def test_stop_during_the_last_open_order_read_prevents_buy(self):
        waiting, release = asyncio.Event(), asyncio.Event()
        read_orders = self.connector.open_order_ids_on_exchange

        async def hold_last_answer(pair):
            result = await read_orders(pair)
            if pair == self.OTHER_PAIR:
                waiting.set()
                await release.wait()
            return result

        self.controller.update_interval = 0
        with patch.object(self.connector, "open_order_ids_on_exchange", hold_last_answer), \
                patch.object(self.connector, "buy", wraps=self.connector.buy) as buy, \
                self.assertLogs(self.controller.logger(), level="INFO") as logs:
            self.controller.start()
            try:
                await asyncio.wait_for(waiting.wait(), 5)
            finally:
                self.controller.stop()
                release.set()
                await asyncio.wait_for(self.controller.control_loop_task, 5)
            buy.assert_not_called()
        self.assertIn("permission to start", self.lines())
        for text in (logs.records[0].getMessage(), self.lines()):
            self.assertIn("one_order_test_trial-1.json", text)
            self.assertIn("this bot's data folder", text)
            self.assertIn("fresh deployment can send again", text)
            self.assert_private(text)
        self.assertFalse(list(self.folder.iterdir()))
        await self.assert_placements(0)

    async def test_stop_while_waiting_for_the_rate_limit_prevents_dispatch(self):
        waiting, release = self.hold_back_the_placing()
        await self.controller.control_task()
        await asyncio.wait_for(waiting.wait(), 5)
        self.controller.stop()
        release.set()
        order = await self.outcome_of(self.controller._client_id)
        self.assertEqual(OrderState.FAILED, order.current_state)
        self.assertIn("ended not sent", self.lines())
        self.assertNotIn(f"sent {order.client_order_id}", self.lines())
        restarted = self.make_controller()
        await restarted.control_task()
        self.assertIn("already used", self.lines(restarted))
        await self.assert_placements(0)

    async def test_deadline_expires_while_waiting_for_the_rate_limit(self):
        waiting, release = self.hold_back_the_placing()
        await self.controller.control_task()
        await asyncio.wait_for(waiting.wait(), 5)
        await self.make_controller().control_task()
        with patch.object(one_order_test, "_now", return_value=self.controller.config.send_until):
            release.set()
            order = await self.outcome_of(self.controller._client_id)
        self.assertEqual(OrderState.FAILED, order.current_state)
        self.assertIn("ended not sent", self.lines())
        await self.controller.control_task()
        await self.make_controller().control_task()
        await self.assert_placements(0)

    async def test_bid_moves_while_waiting_for_the_rate_limit(self):
        waiting, release = self.hold_back_the_placing()
        await self.controller.control_task()
        await asyncio.wait_for(waiting.wait(), 5)
        self.stand_in.set_quote(self.PAIR, 98, 99)
        await self.update_quotes([self.PAIR])
        release.set()
        order = await self.outcome_of(self.controller._client_id)
        self.assertEqual(OrderState.FAILED, order.current_state)
        await self.assert_placements(0)

    async def test_missing_order_rule_is_final_and_never_retries(self):
        # First prove the lookup to the connector with a different, already finished order.
        known = await self.place(amount="0.025")
        self.stand_in.end_order(known.client_order_id, self.dialect.CANCELED)
        self.assertTrue(await self.read())
        self.assertEqual(OrderState.CANCELED, known.current_state)
        self.patch(polled_constants, "MISSING_ORDER_MIN_SECONDS", 0)
        self.patch(polled_constants, "MISSING_ORDER_CHECK_INTERVAL", 0)
        self.stand_in.drop_next_request(self.PLACE, is_closed=True)
        await self.controller.control_task()
        order = await self.outcome_of(self.controller._client_id)
        self.assertEqual(polled_constants.UNKNOWN_EXCHANGE_ORDER_ID, order.exchange_order_id)
        for _ in range(polled_constants.MISSING_ORDER_MIN_MISSES):
            self.assertIn(order.client_order_id, self.connector.in_flight_orders)
            await self.controller.control_task()
            await self.read()
        await self.until(lambda: order.is_failure)
        self.assertIn("ended missing", self.lines())
        await self.controller.control_task()
        await self.make_controller().control_task()
        await self.assert_placements(2)
        self.assertEqual(1, len(self.sent_orders(order.client_order_id)))
