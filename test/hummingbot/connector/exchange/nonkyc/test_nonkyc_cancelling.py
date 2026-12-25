"""HB-5.3: cancelling, and order types.

The answer to a cancellation ends no order. The order is asked for afterwards, and ends only if the exchange calls it
cancelled and its fills are recorded. The connector under test is the real one, with the fake exchange of
test_nonkyc_unknown_orders.
"""
import asyncio
from decimal import Decimal
from pathlib import Path
from test.hummingbot.connector.exchange.nonkyc.test_nonkyc_fill_recovery import PAIR, SYMBOL
from test.hummingbot.connector.exchange.nonkyc.test_nonkyc_unknown_orders import (
    UNKNOWN,
    _FakeNonkycWithCreations,
    _UnknownOrdersTestCase,
    error_answer,
    http_error,
)
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import aiohttp

from hummingbot.client.config.client_config_map import ClientConfigMap
from hummingbot.connector.exchange.nonkyc import nonkyc_constants as CONSTANTS
from hummingbot.connector.exchange.nonkyc.nonkyc_exchange import NonkycExchange
from hummingbot.core.clock import Clock, ClockMode
from hummingbot.core.data_type.cancellation_result import CancellationResult
from hummingbot.core.data_type.common import OrderType, TradeType
from hummingbot.core.data_type.order_book import OrderBook
from hummingbot.core.event.event_forwarder import EventForwarder
from hummingbot.core.event.events import MarketEvent
from hummingbot.core.trading_core import TradingCore
from hummingbot.model.order_status import OrderStatus
from hummingbot.model.trade_fill import TradeFill
from hummingbot.strategy_v2.executors.position_executor.position_executor import PositionExecutor

NOT_FOUND = http_error(
    400, error_answer(20002, "Active order not found for cancellation"), path=CONSTANTS.CANCEL_ORDER_PATH_URL)
# Answers to the cancellation of the order "c-1", which has the exchange id "EX-1".
NAMES_THE_ORDER = ({"success": True, "id": "EX-1"}, {"id": "EX-1"}, {"id": "c-1"})
DOES_NOT_NAME_IT = (
    {"success": True, "id": "EX-9"}, {"id": "c-9"}, {}, {"success": True}, {"id": None}, {"id": ""}, {"id": ["EX-1"]},
    None, "", "OK", 5, [], ["EX-1"], [{"id": "EX-1"}], error_answer(20002), NOT_FOUND)
# These name it, but the id can be just the one that was sent.
REFUSES_IT = (
    {"success": False, "id": "EX-1"}, {"success": "false", "id": "EX-1"}, {"success": None, "id": "EX-1"},
    {"id": "EX-1", **error_answer(20002)}, {"success": True, "id": "c-1", **error_answer("20002")},
    {"id": "EX-1", "error": "Order not found"}, {"id": "EX-1", "code": 20002})
PROVES_NOTHING = DOES_NOT_NAME_IT + REFUSES_IT


class _FakeSharedAccount(_FakeNonkycWithCreations):
    """The list of the active orders has 80 entries at most, unless `limit` asks for more. A cancellation is answered with
    the id that was sent, unless the test has another answer for it."""

    def __init__(self):
        super().__init__()
        self.cancel_answers = {}  # by the id that was sent, an answer or an exception
        self.on_cancel = None  # called with the id before a cancellation is answered; can be async
        self.symbol_cancels = []  # the symbol in every request that cancels a whole market
        self.symbol_answers = {}  # by symbol, an answer or an exception

    async def get(self, path_url, params=None, **kwargs):
        answer = await super().get(path_url, params, **kwargs)
        if path_url == CONSTANTS.ACCOUNT_ORDERS_PATH_URL and isinstance(answer, list):
            return answer[:int(params.get("limit", 80))]
        return answer

    async def post(self, path_url, data=None, **kwargs):
        if path_url == CONSTANTS.CANCEL_ALL_ORDERS_PATH_URL:
            self.symbol_cancels.append(data["symbol"])
            return self._answer(self.symbol_answers.get(data["symbol"], []))
        if path_url == CONSTANTS.CANCEL_ORDER_PATH_URL:
            self.cancels.append(data["id"])
            if self.on_cancel is not None:
                meanwhile = self.on_cancel(data["id"])
                if meanwhile is not None:
                    await meanwhile
            return self._answer(self.cancel_answers.get(data["id"], {"success": True, "id": data["id"]}))
        return await super().post(path_url, data, **kwargs)


class _CancellingTestCase(_UnknownOrdersTestCase):

    def start_over(self):
        self.exchange = _FakeSharedAccount()
        self.start_connector()

    def start_connector(self, saved_states=None):
        super().start_connector(saved_states)
        self.event_order = []  # the names of the fills and the ends of all orders, as the connector has reported them
        self.event_order_listener = EventForwarder(lambda event: self.event_order.append(type(event).__name__))
        for event_tag in (MarketEvent.OrderFilled, MarketEvent.OrderCancelled, MarketEvent.BuyOrderCompleted):
            self.ex.add_listener(event_tag, self.event_order_listener)

    def track_with_status(self, number, status, executed="0"):
        """The order "c-number" with the exchange id "EX-number", and what the exchange says about it."""
        self.set_order_status(status, executed, client_id=f"c-{number}", exchange_id=f"EX-{number}")
        return self.track(f"c-{number}", f"EX-{number}", amount="10")

    async def cancel(self, client_id="c-1"):
        self.ex._poll_notifier.clear()
        result = await self.ex._execute_cancel(PAIR, client_id)
        await self.let_the_tracker_finish()
        return result

    async def cancel_all(self, timeout_seconds=10):
        """The results in the order in which they come."""
        self.ex._poll_notifier.clear()
        results = [(result.order_id, result.success) for result in await self.ex.cancel_all(timeout_seconds)]
        await self.let_the_tracker_finish()
        return results

    def assert_waits(self, client_id="c-1"):
        """The order is open, nobody has heard of an end, and its status is asked for without a delay."""
        self.assert_kept(client_id)
        self.assertNotIn(client_id, [event.order_id for event in self.cancelled.event_log])
        self.assertTrue(self.ex._poll_notifier.is_set())

    def assert_cancelled_once(self, *client_ids):
        self.assertEqual(sorted(client_ids), sorted(event.order_id for event in self.cancelled.event_log))
        for client_id in client_ids:
            self.assertNotIn(client_id, self.ex.in_flight_orders)
        self.assertEqual([], self.failed.event_log)


class TestTheAnswerToACancellation(_CancellingTestCase):

    async def test_no_answer_ends_an_order_that_is_still_active(self):
        for answer in NAMES_THE_ORDER + PROVES_NOTHING:
            with self.subTest(answer=answer):
                self.start_over()
                self.track_with_status(1, "Active")
                self.exchange.cancel_answers["EX-1"] = answer

                self.assertIsNone(await self.cancel())
                self.assert_waits()
                self.assertEqual((["EX-1"], ["EX-1"]), (self.exchange.cancels, self.exchange.order_requests))

                self.set_order_status("Cancelled", "0")
                await self.look()
                self.assert_cancelled_once("c-1")
                self.assertEqual(["EX-1"], self.exchange.cancels)

    async def test_the_status_ends_the_order_with_its_fills(self):
        for answer in NAMES_THE_ORDER + PROVES_NOTHING:
            with self.subTest(answer=answer):
                self.start_over()
                order = self.track_with_status(1, "Cancelled", executed="3")
                self.exchange.trades.append(self.row("t-1", quantity="3"))
                self.exchange.cancel_answers["EX-1"] = answer

                self.assertEqual("c-1", await self.cancel())

                self.assert_recorded_once(["t-1"])
                self.assertEqual(Decimal("3"), order.executed_amount_base)
                self.assert_cancelled_once("c-1")
                self.assertEqual(["OrderFilledEvent", "OrderCancelledEvent"], self.event_order)
                self.assertEqual(["EX-1"], self.exchange.order_requests)

    async def test_only_an_answer_that_names_the_order_says_that_it_exists(self):
        # The status request has not found the order twice. The third time in a row would end it.
        for answers, misses in ((NAMES_THE_ORDER, 0), (PROVES_NOTHING, 2)):
            for answer in answers:
                with self.subTest(answer=answer):
                    self.start_over()
                    self.track(amount="10")
                    await self.look(after=300)
                    await self.look(after=150)
                    self.assertEqual(2, self.misses())
                    self.exchange.cancel_answers["EX-1"] = answer

                    self.assertIsNone(await self.cancel())

                    self.assert_waits()
                    self.assertEqual(misses, self.misses())

    async def test_the_log_says_that_an_answer_does_not_name_the_order(self):
        for answer, warnings in ((NAMES_THE_ORDER[0], 0), (DOES_NOT_NAME_IT[0], 1), ([], 1), (REFUSES_IT[0], 1)):
            with self.subTest(answer=answer):
                self.start_over()
                self.track_with_status(1, "Active")
                self.exchange.cancel_answers["EX-1"] = answer
                with self.assertLogs(self.ex.logger(), level="DEBUG") as logs:
                    await self.cancel()
                self.assertEqual(warnings, sum("does not name it" in line for line in logs.output))

    async def test_an_order_whose_exchange_id_is_not_known(self):
        # It is cancelled by its client order id. The answer names an id that nobody can connect with the order.
        for answer in ({"success": True, "id": "EX-1"}, {"success": True, "id": "c-1"}):
            with self.subTest(answer=answer):
                self.start_over()
                order = self.track(exchange_id=UNKNOWN, amount="10")
                self.set_order_status("Cancelled", "0")
                self.exchange.cancel_answers["c-1"] = answer

                self.assertEqual("c-1", await self.cancel())

                self.assertEqual((["c-1"], ["c-1"]), (self.exchange.cancels, self.exchange.order_requests))
                self.assertEqual("EX-1", order.exchange_order_id)
                self.assert_cancelled_once("c-1")

    async def test_an_order_that_has_filled_already(self):
        for answer in (NOT_FOUND, NAMES_THE_ORDER[0]):
            for is_listed in (True, False):
                with self.subTest(answer=answer, is_listed=is_listed):
                    self.start_over()
                    order = self.track_with_status(1, "Filled", executed="10")
                    self.exchange.cancel_answers["EX-1"] = answer
                    if is_listed:
                        self.exchange.trades.append(self.row("t-1", quantity="10"))

                    self.assertIsNone(await self.cancel())

                    if not is_listed:
                        self.assert_waits()
                        self.assertEqual([], self.completed.event_log)
                        self.exchange.trades.append(self.row("t-1", quantity="10"))
                        await self.look(after=120)
                    self.assert_recorded_once(["t-1"])
                    self.assertTrue(order.is_filled)
                    self.assertEqual((1, 0), (len(self.completed.event_log), len(self.cancelled.event_log)))
                    self.assertNotIn("c-1", self.ex.in_flight_orders)

    async def test_an_order_that_the_exchange_does_not_know(self):
        self.track(amount="10")
        self.exchange.cancel_answers["EX-1"] = NOT_FOUND
        for count in range(1, 6):
            self.assertIsNone(await self.cancel())
            self.assert_waits()
            self.assertEqual(count, len(self.exchange.order_requests))
        self.assertEqual(0, self.misses())  # only the status poll counts them, and only with the list of active orders

    async def test_an_order_that_this_bot_does_not_track(self):
        self.set_order_status("Active", "0", client_id="c-9", exchange_id="EX-9")
        self.assertIsNone(await self.cancel("c-9"))
        self.assertIsNone(await self.cancel("EX-9"))
        self.assertEqual(([], []), (self.exchange.cancels, self.exchange.order_requests))

    async def test_a_fill_while_the_order_is_cancelled(self):
        for way in ("with the order", "on the stream first", "listed late"):
            with self.subTest(way=way):
                self.start_over()
                order = self.track_with_status(1, "Active")

                def fill_and_cancel(_):
                    self.set_order_status("Cancelled", "4")
                    if way != "listed late":
                        self.exchange.trades.append(self.row("t-1", quantity="4"))
                    if way == "on the stream first":
                        return self.receive(self.report("Active", "4", trade_id="t-1", quantity="4"))

                self.exchange.on_cancel = fill_and_cancel
                result = await self.cancel()

                if way == "listed late":
                    self.assertIsNone(result)
                    self.assert_waits()
                    self.exchange.trades.append(self.row("t-1", quantity="4"))
                    await self.look(after=120)
                else:
                    self.assertEqual("c-1", result)
                self.assert_recorded_once(["t-1"])
                self.assertEqual(Decimal("4"), order.executed_amount_base)
                self.assert_cancelled_once("c-1")
                self.assertEqual(["OrderFilledEvent", "OrderCancelledEvent"], self.event_order)

    async def test_the_stream_reports_the_end_first(self):
        self.track_with_status(1, "Active")

        def cancel(_):
            self.set_order_status("Cancelled", "0")
            return self.receive(self.report("Cancelled", "0"))

        self.exchange.on_cancel = cancel
        self.assertEqual("c-1", await self.cancel())
        self.assert_cancelled_once("c-1")

    async def test_the_status_cannot_be_read(self):
        for answer in (IOError("boom"), http_error(500), aiohttp.ServerDisconnectedError(), asyncio.TimeoutError(),
                       "text", [], {}, {"id": "EX-1", "status": "Cancelled"}, "no answer in time"):
            with self.subTest(answer=answer):
                self.start_over()
                self.track_with_status(1, "Cancelled")
                if answer == "no answer in time":
                    self.ex._CANCEL_REQUEST_TIMEOUT = 0.01
                    self.exchange.before_order_answer = lambda: asyncio.sleep(30)
                else:
                    self.exchange.next_order_answers.append(answer)

                self.assertIsNone(await self.cancel())
                self.assert_waits()

                self.exchange.before_order_answer = None
                await self.look()
                self.assert_cancelled_once("c-1")
                self.assertEqual(["EX-1"], self.exchange.cancels)

    async def test_the_cancellation_itself_fails(self):
        # The exchange can have cancelled the order all the same.
        path = CONSTANTS.CANCEL_ORDER_PATH_URL
        for answer in (asyncio.TimeoutError(), aiohttp.ServerDisconnectedError(), http_error(500, path=path),
                       http_error(429, path=path), http_error(400, error_answer(10001), path=path),
                       "no answer in time"):
            with self.subTest(answer=answer):
                self.start_over()
                self.track_with_status(1, "Cancelled")
                if answer == "no answer in time":
                    self.ex._CANCEL_REQUEST_TIMEOUT = 0.01
                    self.exchange.on_cancel = lambda _: asyncio.sleep(30)
                else:
                    self.exchange.cancel_answers["EX-1"] = answer

                self.assertIsNone(await self.cancel())
                self.assert_waits()

                await self.look()
                self.assert_cancelled_once("c-1")

    async def test_the_log_does_not_show_the_headers_of_a_request(self):
        request = SimpleNamespace(
            real_url="https://exchange.test/api/v2/getorderwithtrades", headers={"X-API-KEY": "throwaway-key"})
        error = aiohttp.ContentTypeError(request, (), status=200, message="unexpected mimetype: text/html")
        self.assertIn("throwaway-key", repr(error))
        self.track_with_status(1, "Active")
        for failing in ("status", "cancellation"):
            with self.subTest(failing=failing):
                if failing == "status":
                    self.exchange.next_order_answers.append(error)
                else:
                    self.exchange.cancel_answers["EX-1"] = error
                with self.assertLogs(self.ex.logger(), level="DEBUG") as logs:
                    self.assertIsNone(await self.cancel())
                self.assertIn("unexpected mimetype", "\n".join(logs.output))
                self.assertNotIn("throwaway-key", "\n".join(logs.output))


class TestCancelAll(_CancellingTestCase):
    """The default mode: only the orders of this bot, one by one."""

    async def test_it_says_true_only_for_a_confirmed_cancellation(self):
        self.track_with_status(1, "Cancelled")
        self.track_with_status(2, "Active")
        self.track_with_status(3, "Filled", executed="10")
        self.exchange.trades.append(self.row("t-3", order_id="EX-3", quantity="10"))
        self.track("c-4", "EX-4", amount="10")  # the exchange does not find it
        self.track_with_status(5, "Cancelled")
        self.track_with_status(6, "Cancelled", executed="2")  # its fill is not listed yet
        self.exchange.cancel_answers.update(
            {"EX-2": {"success": True, "id": "EX-2"}, "EX-3": NOT_FOUND, "EX-4": {}, "EX-5": {"id": "EX-1"}})

        results = await self.cancel_all()

        self.assertEqual(
            [("c-1", True), ("c-2", False), ("c-3", False), ("c-4", False), ("c-5", True), ("c-6", False)], results)
        self.assertEqual([f"EX-{number}" for number in range(1, 7)], sorted(self.exchange.cancels))
        self.assert_cancelled_once("c-1", "c-5")
        self.assertEqual(["c-3"], [event.order_id for event in self.completed.event_log])
        self.assertEqual({"c-2", "c-4", "c-6"}, set(self.ex.in_flight_orders))

    async def test_it_says_which_cancellations_were_accepted(self):
        # HB-8.1: it says so of an order that is not confirmed as cancelled. The first two are cancelled twice, as when
        # the bot stops: the strategy has done it before. The first request can be why the second one is refused.
        self.track_with_status(1, "Active")
        self.track_with_status(2, "Active")
        self.track_with_status(3, "Cancelled")
        self.exchange.cancel_answers["EX-2"] = REFUSES_IT[0]
        for client_id in ("c-1", "c-2"):
            self.assertIsNone(await self.cancel(client_id))
        self.exchange.cancel_answers["EX-1"] = NOT_FOUND

        self.assertEqual(
            [CancellationResult("c-1", False, accepted=True), CancellationResult("c-2", False),
             CancellationResult("c-3", True)],
            await self.ex.cancel_all(10))
        await self.let_the_tracker_finish()
        self.assertEqual({"c-1", "c-3"}, self.ex._accepted_cancellations)

        # It is forgotten with the order.
        self.set_order_status("Cancelled", "0")
        await self.look()
        self.assert_cancelled_once("c-1", "c-3")
        self.ex._order_tracker._cached_orders.clear()
        await self.look(after=120)
        self.assertEqual(set(), self.ex._accepted_cancellations)

    async def test_the_answer_names_an_exchange_id_that_only_the_status_connects_with_the_order(self):
        # HB-8.1: the order is cancelled by its client order ID, and is still active when it is asked for.
        for answer, is_accepted in (
                (NAMES_THE_ORDER[0], True), (DOES_NOT_NAME_IT[0], False), (REFUSES_IT[0], False)):
            with self.subTest(answer=answer):
                self.start_over()
                order = self.track(exchange_id=UNKNOWN, amount="10")
                self.set_order_status("Active", "0")
                self.exchange.cancel_answers["c-1"] = answer

                self.assertEqual(
                    [CancellationResult("c-1", False, accepted=is_accepted)], await self.ex.cancel_all(10))

                await self.let_the_tracker_finish()
                self.assertEqual(("EX-1", ["c-1"]), (order.exchange_order_id, self.exchange.cancels))
                self.assert_waits()

    async def test_the_time_runs_out_after_a_cancellation_was_accepted(self):
        # HB-8.1: the exchange has accepted it, and does not answer the question what became of the order.
        self.track_with_status(1, "Active")
        self.exchange.before_order_answer = lambda: asyncio.sleep(30)
        self.assertEqual([CancellationResult("c-1", False, accepted=True)], await self.ex.cancel_all(0.1))
        self.assertEqual((["EX-1"], ["EX-1"]), (self.exchange.cancels, self.exchange.order_requests))
        self.assert_waits()

    async def test_an_order_that_is_nearly_or_completely_filled_is_not_left_out(self):
        # InFlightOrder.is_done is true for both. Of the first one a whole quantity step is left, which still trades. Of
        # the second one nothing is left, but the exchange has not said yet that it has ended.
        for is_orphan_mode in (False, True):
            for executed, status in (("199999.9999", "Cancelled"), ("200000", "Filled")):
                with self.subTest(is_orphan_mode=is_orphan_mode, executed=executed):
                    self.start_over()
                    self.ex._cancel_exchange_orphans = is_orphan_mode
                    order = self.track(amount="200000")
                    self.exchange.trades.append(self.row("t-1", quantity=executed))
                    self.set_order_status("Active", executed, amount="200000")
                    await self.look()
                    self.assert_kept()
                    self.assertTrue(order.is_done)

                    self.set_order_status(status, executed, amount="200000")
                    self.assertEqual([("c-1", status == "Cancelled")], await self.cancel_all())

                    self.assertEqual(([SYMBOL], []) if is_orphan_mode else ([], ["EX-1"]),
                                     (self.exchange.symbol_cancels, self.exchange.cancels))
                    self.assert_recorded_once(["t-1"])
                    self.assertEqual({}, self.ex.in_flight_orders)
                    end = "OrderCancelledEvent" if status == "Cancelled" else "BuyOrderCompletedEvent"
                    self.assertEqual(["OrderFilledEvent", end], self.event_order)

    async def test_the_time_runs_out(self):
        for mode in ("default", "a market that fails", "a list that fails"):
            with self.subTest(mode=mode):
                self.start_over()
                self.track_with_status(1, "Cancelled")
                self.track_with_status(2, "Cancelled")
                self.ex._cancel_exchange_orphans = mode != "default"
                self.exchange.symbol_answers[SYMBOL] = http_error(500, path=CONSTANTS.CANCEL_ALL_ORDERS_PATH_URL)
                if mode == "a list that fails":
                    self.exchange.list_answer = IOError("boom")
                self.exchange.on_cancel = lambda order_id: asyncio.sleep(30) if order_id == "EX-2" else None

                # What was confirmed before stays confirmed.
                self.assertEqual([("c-1", True), ("c-2", False)], await self.cancel_all(timeout_seconds=0.1))
                self.assert_waits("c-2")

                await self.look()
                self.assert_cancelled_once("c-1", "c-2")

    async def test_a_cancellation_that_only_the_stream_confirms(self):
        self.track_with_status(1, "Cancelled")
        self.exchange.on_cancel = lambda _: self.receive(self.report("Cancelled", "0"))
        self.exchange.cancel_answers["EX-1"] = asyncio.TimeoutError()
        self.assertEqual([("c-1", True)], await self.cancel_all())
        self.assertEqual([], self.exchange.order_requests)
        self.assert_cancelled_once("c-1")

    async def test_81_orders(self):
        # An EventLogger, which the other tests use, keeps only the last 50 of these events.
        cancelled_ids = []
        listener = EventForwarder(lambda event: cancelled_ids.append(event.order_id))
        self.ex.add_listener(MarketEvent.OrderCancelled, listener)
        for number in range(81):
            self.track_with_status(number, "Cancelled")
        self.assertEqual([(f"c-{number}", True) for number in range(81)], await self.cancel_all())
        self.assertEqual({f"EX-{number}" for number in range(81)}, set(self.exchange.cancels))
        self.assertEqual(81, len(self.exchange.cancels))
        self.assertEqual(sorted(f"c-{number}" for number in range(81)), sorted(cancelled_ids))
        self.assertEqual(({}, []), (self.ex.in_flight_orders, self.failed.event_log))

    async def test_orders_of_others_are_left_alone(self):
        # They are in the same market, and one of them comes from another bot of the same kind.
        self.exchange.active_orders = [
            self.entry(), self.entry("", "EX-8"), self.entry(f"{CONSTANTS.HBOT_ORDER_ID_PREFIX}-other", "EX-9")]
        self.assertEqual([], await self.cancel_all())
        self.assertEqual([], self.exchange.cancels)

        self.track_with_status(1, "Cancelled")
        self.assertEqual([("c-1", True)], await self.cancel_all())
        self.assertEqual(["EX-1"], self.exchange.cancels)
        self.assertEqual(([], []), (self.exchange.symbol_cancels, self.exchange.list_requests))

    async def test_a_whole_market_is_cancelled_only_in_the_orphan_mode(self):
        requests = {
            "one market": lambda: self.ex._cancel_all_for_symbol(SYMBOL),
            "one pair": lambda: self.ex._cancel_all_for_pair(PAIR),
            "all orders of a pair": lambda: self.ex.cancel_all_orders_on_exchange(PAIR),
            "all orders": lambda: self.ex.cancel_all_orders_on_exchange(),
        }
        for name, request in requests.items():
            with self.subTest(request=name):
                self.start_over()
                self.track_with_status(1, "Active")
                with self.assertRaises(PermissionError):
                    await request()
                self.assertEqual([], self.exchange.symbol_cancels)

                self.ex._cancel_exchange_orphans = True
                await request()
                self.assertEqual([SYMBOL], self.exchange.symbol_cancels)


class TestTheOrphanMode(_CancellingTestCase):
    """The explicit mode for an account that nobody else uses. It cancels whole markets."""

    def start_connector(self, saved_states=None):
        super().start_connector(saved_states)
        self.ex._cancel_exchange_orphans = True

    async def test_81_active_orders(self):
        # Without a limit the exchange lists 80. The last one is the only one in its market.
        self.exchange.active_orders = [self.entry("", f"EX-{number}") for number in range(80)]
        self.exchange.active_orders.append({**self.entry("", "EX-80"), "symbol": "BTC/USDT"})
        with self.assertLogs(self.ex.logger(), level="INFO") as logs:
            self.assertEqual([], await self.cancel_all())
        self.assertEqual(["BTC/USDT", SYMBOL], self.exchange.symbol_cancels)
        self.assertEqual([{"status": "active", "limit": 3000}], self.exchange.list_requests)
        self.assertEqual(81, sum("Orphaned order detected" in line for line in logs.output))
        self.assertFalse(any("there may be more" in line for line in logs.output))

    async def test_the_answer_for_a_market_confirms_no_order(self):
        for answer in ([], [{"id": "EX-1"}, {"id": "EX-2"}], {"success": True}, None):
            with self.subTest(answer=answer):
                self.start_over()
                self.track_with_status(1, "Cancelled", executed="3")
                self.exchange.trades.append(self.row("t-1", quantity="3"))
                self.track_with_status(2, "Active")
                self.exchange.symbol_answers[SYMBOL] = answer

                self.assertEqual([("c-1", True), ("c-2", False)], await self.cancel_all())

                self.assertEqual(([SYMBOL], []), (self.exchange.symbol_cancels, self.exchange.cancels))
                self.assertEqual(["EX-1", "EX-2"], sorted(self.exchange.order_requests))
                self.assert_recorded_once(["t-1"])
                self.assert_cancelled_once("c-1")
                self.assertEqual(["OrderFilledEvent", "OrderCancelledEvent"], self.event_order)
                self.assert_waits("c-2")

    async def test_the_answer_for_a_market_is_no_acceptance_for_an_order_that_can_arrive_later(self):
        # HB-8.1: nobody knows whether the exchange had the second order when it cancelled the market. It had the third
        # one, whose exchange ID the bot does not know either, because the list of the active orders has it.
        self.track_with_status(1, "Active")
        self.track("c-2", None, amount="10")
        self.track("c-3", UNKNOWN, amount="10")
        for number in (2, 3):
            self.set_order_status("Active", "0", client_id=f"c-{number}", exchange_id=f"EX-{number}")
        self.exchange.active_orders = [self.entry("c-3", "EX-3")]

        results = await self.ex.cancel_all(10)

        await self.let_the_tracker_finish()
        self.assertEqual(
            [CancellationResult("c-1", False, accepted=True), CancellationResult("c-2", False),
             CancellationResult("c-3", False, accepted=True)], results)
        self.assertEqual(([SYMBOL], []), (self.exchange.symbol_cancels, self.exchange.cancels))

    async def test_a_market_that_is_not_cancelled(self):
        for answer in (http_error(500, path=CONSTANTS.CANCEL_ALL_ORDERS_PATH_URL), error_answer(500)):
            with self.subTest(answer=answer):
                self.start_over()
                self.track_with_status(1, "Cancelled")
                self.exchange.symbol_answers[SYMBOL] = answer
                self.assertEqual([("c-1", True)], await self.cancel_all())
                self.assertEqual(["EX-1"], self.exchange.cancels)
                self.assert_cancelled_once("c-1")

    async def test_a_list_that_cannot_be_used(self):
        for answer in (IOError("boom"), {}, "text", error_answer(500)):
            with self.subTest(answer=answer):
                self.start_over()
                self.track_with_status(1, "Cancelled")
                self.exchange.list_answer = answer
                self.assertEqual([("c-1", True)], await self.cancel_all())
                self.assertEqual(([], ["EX-1"]), (self.exchange.symbol_cancels, self.exchange.cancels))

    async def test_entries_that_cannot_be_read(self):
        self.exchange.list_answer = [
            "text", None, 5, [], {}, {"id": "EX-5", "symbol": None}, {"id": "EX-6", "symbol": 5},
            {"id": "EX-7", "market": "text"}, {"id": "EX-8", "market": {"symbol": "LTC/USDT"}},
            {**self.entry("", "EX-9"), "symbol": "BTC/USDT"}]
        self.assertEqual([], await self.cancel_all())
        self.assertEqual(["BTC/USDT", "LTC/USDT"], self.exchange.symbol_cancels)

    async def test_an_order_whose_exchange_id_is_not_known_is_no_orphan(self):
        self.track(exchange_id=UNKNOWN, amount="10")
        self.set_order_status("Cancelled", "0")
        self.exchange.active_orders = [self.entry(), self.entry("", "EX-9")]
        with self.assertLogs(self.ex.logger(), level="INFO") as logs:
            self.assertEqual([("c-1", True)], await self.cancel_all())
        orphans = [line for line in logs.output if "Orphaned order detected" in line]
        self.assertEqual(1, len(orphans))
        self.assertIn("EX-9", orphans[0])


class TestTheListOfActiveOrders(_CancellingTestCase):

    async def test_it_says_when_it_may_be_incomplete(self):
        self.ex._cancel_exchange_orphans = True
        users = {"cancel all": self.cancel_all, "reconnect": self.ex._reconcile_active_orders_after_reconnect}
        with patch.object(CONSTANTS, "ACCOUNT_ORDERS_LIMIT", 3):
            for count, is_complete in ((0, True), (2, True), (3, False), (4, False)):
                self.exchange.active_orders = [self.entry("", f"EX-{number}") for number in range(count)]
                entries, says_complete = await self.ex._read_active_orders()
                self.assertEqual((min(count, 3), is_complete), (len(entries), says_complete))
                for user, use in users.items():
                    with self.subTest(count=count, user=user), \
                            self.assertLogs(self.ex.logger(), level="DEBUG") as logs:
                        self.ex.logger().debug("assertLogs wants at least one line")
                        await use()
                        self.assertEqual(not is_complete, any("there may be more" in line for line in logs.output))

    async def test_everybody_asks_for_the_same_list(self):
        self.track(amount="10")
        self.ex._cancel_exchange_orphans = True
        await self.cancel_all()
        await self.ex._reconcile_active_orders_after_reconnect()
        await self.ex._find_active_order(self.ex.in_flight_orders["c-1"])
        self.assertEqual([{"status": "active", "limit": 3000}] * 3, self.exchange.list_requests)

    async def test_an_answer_that_is_no_list(self):
        for answer in ({}, "text", 5, error_answer(500)):
            with self.subTest(answer=answer):
                self.exchange.list_answer = answer
                with self.assertRaises(IOError):
                    await self.ex._read_active_orders()

                # HB-5.4: after a reconnect it settles nothing. It is asked for again, see test_nonkyc_reconnect.
                self.ex._orders_reconciled_after_reconnect = False
                with self.assertLogs(self.ex.logger(), level="WARNING") as logs:
                    await self.ex._reconcile_active_orders_after_reconnect()
                self.assertTrue(any("reconciliation failed" in line for line in logs.output))
                self.assertFalse(self.ex._orders_reconciled_after_reconnect)


class TestOrderTypes(_CancellingTestCase):

    async def create_of_type(self, order_type, trade_type, price=Decimal("NaN")):
        """Creates an order for 10.12345 at a time when the order book has a price. A quantity step is 0.0001."""
        with patch.object(self.ex, "get_price", return_value=Decimal("10")):
            await self.create_with_the_order_book(order_type, trade_type, price)

    async def create_with_the_order_book(self, order_type, trade_type, price=Decimal("NaN")):
        self.exchange.creation_answers.append({"id": "EX-1", "createdAt": int(self.now * 1e3)})
        await self.ex._create_order(
            trade_type=trade_type, order_id="c-1", trading_pair=PAIR, amount=Decimal("10.12345"),
            order_type=order_type, price=price)
        await self.let_the_tracker_finish()

    def assert_sent_as_market_order(self, side):
        self.assertEqual(
            [{"symbol": SYMBOL, "side": side, "quantity": "10.1234", "type": "market", "userProvidedId": "c-1"}],
            self.exchange.creations)
        self.assert_kept()

    def assert_refused(self):
        self.assertEqual([], self.exchange.creations)
        self.assert_failed_once()
        self.assertEqual([], self.created.event_log)
        self.assertEqual(Decimal("1000"), self.ex._account_available_balances["USDT"])
        self.assertEqual(({}, {}), (self.ex._creations_in_progress, self.ex._creation_holds))
        # The position executor does not try an order again that the connector will always refuse.
        message = self.failed.event_log[0].error_message.lower()
        self.assertTrue(any(pattern in message for pattern in PositionExecutor._TERMINAL_ERROR_PATTERNS), message)

    async def test_a_market_buy_is_refused(self):
        await self.create_of_type(OrderType.MARKET, TradeType.BUY)
        self.assert_refused()

    async def test_a_market_buy_is_refused_also_if_there_is_no_price(self):
        # The base class wants one before it sends an order, and raises if the order book is missing or empty.
        for order_books in ({}, {PAIR: OrderBook()}):
            with self.subTest(order_books=order_books):
                self.start_over()
                self.ex.order_book_tracker.order_books.update(order_books)
                await self.create_with_the_order_book(OrderType.MARKET, TradeType.BUY)
                self.assert_refused()

    async def test_nothing_sends_a_market_buy(self):
        with self.assertRaises(ValueError):
            await self.ex._place_order(
                order_id="c-1", trading_pair=PAIR, amount=Decimal("10"), trade_type=TradeType.BUY,
                order_type=OrderType.MARKET, price=Decimal("NaN"))
        self.assertEqual([], self.exchange.creations)

    async def test_a_post_only_order_is_refused(self):
        for trade_type in (TradeType.BUY, TradeType.SELL):
            with self.subTest(trade_type=trade_type):
                self.start_over()
                await self.create_of_type(OrderType.LIMIT_MAKER, trade_type, price=Decimal("10"))
                self.assert_refused()
        with self.assertRaises(ValueError):
            NonkycExchange.nonkyc_order_type(OrderType.LIMIT_MAKER)

    async def test_the_setting_that_allows_a_market_buy(self):
        connector = NonkycExchange(
            nonkyc_api_key="k", nonkyc_api_secret="s", trading_pairs=[PAIR], trading_required=False,
            allow_market_buys=True)
        self.assertEqual((True, False), (connector._allow_market_buys, self.ex._allow_market_buys))

        self.ex._allow_market_buys = True
        await self.create_of_type(OrderType.MARKET, TradeType.BUY)
        self.assert_sent_as_market_order("buy")

    async def test_a_market_sell_is_sent(self):
        await self.create_of_type(OrderType.MARKET, TradeType.SELL)
        self.assert_sent_as_market_order("sell")


class TestTheStopOfTheBot(_CancellingTestCase):
    """HB-4.2 reads what cancel_all returns. Here the real TradingCore stops the bot with this connector."""

    def setUp(self):
        super().setUp()
        for target in ("hummingbot.core.trading_core.RateOracle", "hummingbot.core.connector_manager.RateOracle"):
            patcher = patch(target)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.create_core()

    def create_core(self):
        with patch("hummingbot.core.gateway.gateway_http_client.GatewayHttpClient.start_monitor"):
            self.core = TradingCore(ClientConfigMap(), Path("no_scripts"))
        self.core._gateway_monitor = None
        self.core.LATE_FILLS_TIMEOUT = 0.1
        self.core.CONNECTOR_STOP_TIMEOUT = 5

    async def stop_the_bot(self):
        """The connector is on the clock, its status poll runs, and the real recorder writes into a database in memory."""
        self.create_database()
        self.start_recorder()
        self.ex._update_time_synchronizer = AsyncMock()
        self.ex._poll_notifier.clear()
        self.ex._status_polling_task = asyncio.ensure_future(self.ex._status_polling_loop())
        self.core.connector_manager.connectors["nonkyc"] = self.ex
        self.core.markets_recorder = self.recorder
        self.core.clock = Clock(ClockMode.REALTIME)
        self.core.clock.add_iterator(self.ex)
        self.core._is_running = True

        is_complete = await asyncio.wait_for(self.core.shutdown(), 30)

        self.assertTrue(is_complete, self.core.stop_record.error_texts)
        self.assertEqual({}, self.core.connectors)
        return self.core.stop_record

    async def test_every_order_is_cancelled(self):
        self.track_with_status(1, "Cancelled", executed="3")
        self.exchange.trades.append(self.row("t-1", quantity="3"))
        # Nobody can say at first what became of the second order. The next status poll says it.
        self.track_with_status(2, "Cancelled")
        self.exchange.next_order_answers.extend([None, IOError("boom")])
        self.exchange.active_orders = [self.entry("", "EX-9")]

        record = await self.stop_the_bot()

        self.assertEqual(([], []), (record.cancel_failures, record.in_flight_orders))
        self.assertEqual(["EX-1", "EX-2"], self.exchange.cancels)
        self.assertEqual(2, self.exchange.order_requests.count("EX-2"))
        self.assertEqual([], self.exchange.symbol_cancels)
        self.assert_cancelled_once("c-1", "c-2")
        with self.sql.get_new_session() as session:
            fills = [(fill.order_id, fill.exchange_trade_id, fill.amount) for fill in session.query(TradeFill).all()]
            statuses = [(row.order_id, row.status) for row in session.query(OrderStatus).order_by(OrderStatus.id)]
        self.assertEqual([("c-1", "t-1", Decimal("3"))], fills)
        for client_id, expected in (("c-1", ["BuyOrderCreated", "OrderFilled", "OrderCancelled"]),
                                    ("c-2", ["BuyOrderCreated", "OrderCancelled"])):
            self.assertEqual(expected, [status for order_id, status in statuses if order_id == client_id])

    async def test_an_order_that_stays_open(self):
        self.core.CANCEL_CONFIRMATION_TIMEOUT = 0.1
        self.track_with_status(1, "Cancelled")
        self.track_with_status(2, "Active")  # although the exchange says that it has cancelled it

        record = await self.stop_the_bot()

        self.assertEqual(
            [{"connector": "nonkyc", "order_id": "c-2", "reason": "not confirmed"}], record.cancel_failures)
        self.assertEqual([{"connector": "nonkyc", "order_id": "c-2"}], record.in_flight_orders)
        self.assert_cancelled_once("c-1")

    async def test_the_reason_why_an_order_stays_open(self):
        for is_orphan_mode, answer, reason in (
                (False, NAMES_THE_ORDER[0], "not confirmed"), (False, REFUSES_IT[0], "failed"),
                (False, NOT_FOUND, "failed"), (False, asyncio.TimeoutError(), "failed"),
                (True, [], "not confirmed"), (True, {"success": True}, "not confirmed"),
                (True, error_answer(500), "failed"), (True, {"success": False}, "failed"),
                (True, {"code": 500, "message": "Some text"}, "failed")):
            with self.subTest(is_orphan_mode=is_orphan_mode, answer=answer):
                self.start_over()
                self.create_core()
                self.core.CANCEL_CONFIRMATION_TIMEOUT = 0.1
                self.ex._cancel_exchange_orphans = is_orphan_mode
                self.track_with_status(1, "Active")
                if is_orphan_mode:
                    self.exchange.symbol_answers[SYMBOL] = answer
                    self.exchange.cancel_answers["EX-1"] = NOT_FOUND  # what comes after a failure for the whole market
                else:
                    self.exchange.cancel_answers["EX-1"] = answer

                record = await self.stop_the_bot()

                self.assertEqual(
                    [{"connector": "nonkyc", "order_id": "c-1", "reason": reason}], record.cancel_failures)
                self.assertEqual([{"connector": "nonkyc", "order_id": "c-1"}], record.in_flight_orders)

    async def test_the_reason_if_the_time_runs_out_after_a_cancellation_was_accepted(self):
        self.core.KILL_TIMEOUT = 0.1
        self.core.CANCEL_CONFIRMATION_TIMEOUT = 0.5
        self.track_with_status(1, "Active")
        self.exchange.before_order_answer = lambda: asyncio.sleep(30)

        record = await self.stop_the_bot()

        self.assertEqual(
            [{"connector": "nonkyc", "order_id": "c-1", "reason": "not confirmed"}], record.cancel_failures)

    async def test_the_cancellation_of_the_strategy_is_answered_after_the_one_of_the_stop(self):
        # HB-8.1: the exchange refuses the second one. When it accepts the first one, cancel_all has returned already.
        self.core.CANCEL_CONFIRMATION_TIMEOUT = 0.5
        self.track_with_status(1, "Active")
        is_sweep_answered = asyncio.Event()

        async def answer(order_id):
            if len(self.exchange.cancels) == 1:
                await is_sweep_answered.wait()
                self.exchange.cancel_answers[order_id] = NAMES_THE_ORDER[0]
            else:
                self.exchange.cancel_answers[order_id] = NOT_FOUND

        self.exchange.on_cancel = answer
        self.ex.cancel(PAIR, "c-1")
        await self.let_the_tracker_finish()
        self.assertEqual(["EX-1"], self.exchange.cancels)
        cancel_all, results = self.ex.cancel_all, []

        async def noted_cancel_all(timeout_seconds):
            results.extend(await cancel_all(timeout_seconds))
            is_sweep_answered.set()
            return results

        with patch.object(self.ex, "cancel_all", noted_cancel_all):
            record = await self.stop_the_bot()

        self.assertEqual([CancellationResult("c-1", False)], results)
        self.assertEqual(["EX-1", "EX-1"], self.exchange.cancels)
        self.assertEqual(
            [{"connector": "nonkyc", "order_id": "c-1", "reason": "not confirmed"}], record.cancel_failures)

    async def test_a_stop_while_it_is_not_known_what_an_interruption_has_missed(self):
        # HB-5.4: the connector goes on asking until it knows, but not after it was stopped. The orders are cancelled.
        self.track_with_status(1, "Cancelled")
        self.exchange.list_answer = IOError("boom")
        data_source = self.ex._user_stream_tracker.data_source
        await data_source._on_user_stream_interruption(None)
        await self.let_the_tracker_finish()
        settling = self.ex._settling_task
        self.assertFalse(settling.done())
        self.assertTrue(self.ex.is_balance_settling)

        record = await self.stop_the_bot()

        self.assertEqual(([], []), (record.cancel_failures, record.in_flight_orders))
        self.assert_cancelled_once("c-1")
        self.assertTrue(settling.done())
        requests = len(self.exchange.list_requests)
        await data_source._on_user_stream_interruption(None)  # the stream can report its end last
        await self.let_the_tracker_finish()
        self.assertIsNone(self.ex._settling_task)
        self.assertEqual(requests, len(self.exchange.list_requests))
