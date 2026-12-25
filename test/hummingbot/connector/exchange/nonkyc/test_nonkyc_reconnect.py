"""HB-5.4: what happens after the user stream was interrupted.

The balances and the orders are asked for, and new orders stay blocked until both are settled. The connector under test
is the real one with its real data source of the user stream, and with the fake exchange of test_nonkyc_cancelling.
"""
import asyncio
import itertools
from collections import deque
from decimal import Decimal
from test.hummingbot.connector.exchange.nonkyc.test_nonkyc_cancelling import _CancellingTestCase, _FakeSharedAccount
from test.hummingbot.connector.exchange.nonkyc.test_nonkyc_unknown_orders import error_answer, http_error
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import aiohttp

from hummingbot.connector.exchange.nonkyc import nonkyc_constants as CONSTANTS

BALANCES = CONSTANTS.USER_BALANCES_PATH_URL
ACTIVE_ORDERS = CONSTANTS.ACCOUNT_ORDERS_PATH_URL
NORMAL = object()  # stands for the answer that the fake exchange gives by itself


class _FakeNonkycWithFailures(_FakeSharedAccount):

    def __init__(self):
        super().__init__()
        self.requests = []  # the path of every request that reads something
        # For the next requests: an answer, an exception, NORMAL, or a future with one of them.
        self.next_answers_to = {BALANCES: deque(), ACTIVE_ORDERS: deque()}

    async def get(self, path_url, params=None, **kwargs):
        self.requests.append(path_url)
        answers = self.next_answers_to.get(path_url)
        answer = answers.popleft() if answers else NORMAL
        if isinstance(answer, asyncio.Future):
            answer = await answer
        if answer is not NORMAL:
            return self._answer(answer)
        return await super().get(path_url, params, **kwargs)


class _ReconnectTestCase(_CancellingTestCase):

    def start_over(self):
        self.exchange = _FakeNonkycWithFailures()
        self.start_connector()

    def start_connector(self, saved_states=None):
        super().start_connector(saved_states)
        del self.ex._update_balances  # here it is the real one
        self.ex._balance_recheck_in_progress = True  # no second request two seconds after a large difference
        self.new_order_ids = (f"new-{number}" for number in itertools.count(1))
        self.pauses = []  # the seconds of every pause between two attempts
        self.end_of_pause = asyncio.Event()
        self.ex._sleep = self.sleep

    async def sleep(self, seconds):
        self.pauses.append(seconds)
        await self.end_of_pause.wait()

    async def end_the_pause(self):
        event, self.end_of_pause = self.end_of_pause, asyncio.Event()
        event.set()
        await self.let_the_tracker_finish()

    async def interrupt(self):
        await self.ex._user_stream_tracker.data_source._on_user_stream_interruption(None)
        await self.let_the_tracker_finish()

    def hold_back(self, path):
        """The next answer to such a request comes when the test sets it."""
        answer = asyncio.get_running_loop().create_future()
        self.exchange.next_answers_to[path].append(answer)
        return answer

    def requests_sent(self):
        """How often the balances and the active orders were asked for."""
        return self.exchange.requests.count(BALANCES), self.exchange.requests.count(ACTIVE_ORDERS)

    async def is_a_new_order_sent(self):
        client_id = next(self.new_order_ids)
        sent_before = len(self.exchange.creations)
        await self.create({"id": f"EX-{client_id}", "createdAt": 1}, client_id=client_id)
        self.exchange.creation_answers.clear()
        return len(self.exchange.creations) > sent_before

    async def assert_blocked(self):
        self.assertTrue(self.ex.is_balance_settling)
        self.assertFalse(await self.is_a_new_order_sent())

    async def assert_open(self):
        self.assertFalse(self.ex.is_balance_settling)
        self.assertTrue(await self.is_a_new_order_sent())


class TestOneReconnect(_ReconnectTestCase):

    async def test_the_normal_case_asks_once_for_the_balances_and_once_for_the_orders(self):
        for number in (1, 2):
            self.track_with_status(number, "Active")
        self.exchange.active_orders = [self.entry(), self.entry("c-2", "EX-2"), self.entry("", "EX-9")]

        await self.interrupt()

        self.assertEqual(sorted([BALANCES, ACTIVE_ORDERS]), sorted(self.exchange.requests))
        self.assertEqual([], self.pauses)
        self.assertTrue(self.ex._settling_task.done())
        self.assertEqual({"c-1", "c-2"}, set(self.ex.in_flight_orders))
        self.assertEqual([], self.event_order)
        await self.assert_open()

    async def test_new_orders_wait_for_both_parts(self):
        for last in (BALANCES, ACTIVE_ORDERS):
            with self.subTest(last=last):
                self.start_over()
                answer = self.hold_back(last)
                await self.interrupt()
                await self.assert_blocked()

                answer.set_result(NORMAL)
                await self.let_the_tracker_finish()
                await self.assert_open()
                self.assertEqual(((1, 1), []), (self.requests_sent(), self.pauses))

    async def test_an_order_that_ended_during_the_interruption(self):
        for status, executed, events in (
                ("Filled", "10", ["OrderFilledEvent", "BuyOrderCompletedEvent"]),
                ("Cancelled", "4", ["OrderFilledEvent", "OrderCancelledEvent"]),
                ("Cancelled", "0", ["OrderCancelledEvent"])):
            with self.subTest(status=status, executed=executed):
                self.start_over()
                order = self.track_with_status(1, status, executed)
                self.track_with_status(2, "Active")
                self.exchange.active_orders = [self.entry("c-2", "EX-2")]
                trade_ids = []
                if executed != "0":
                    trade_ids.append("t-1")
                    self.exchange.trades.append(self.row("t-1", quantity=executed))
                balances = self.hold_back(BALANCES)

                await self.interrupt()

                # All of this is known before a new order can be sent.
                self.assertEqual(["c-2"], list(self.ex.in_flight_orders))
                self.assertEqual(events, self.event_order)
                self.assertEqual(Decimal(executed), order.executed_amount_base)
                self.assertEqual(["EX-1"], self.exchange.order_requests)
                await self.assert_blocked()

                balances.set_result(NORMAL)
                await self.let_the_tracker_finish()
                await self.assert_open()
                await self.look(after=120)
                self.assert_recorded_once(trade_ids)

    async def test_an_order_that_the_exchange_does_not_find(self):
        # That ends no order, and it holds up no other one. The status poll goes on asking.
        self.track(amount="10")
        self.ex._poll_notifier.clear()

        await self.interrupt()

        self.assert_waits()
        self.assertEqual((["EX-1"], (1, 1), []), (self.exchange.order_requests, self.requests_sent(), self.pauses))
        await self.assert_open()

    async def test_cancelling_works_while_new_orders_are_blocked(self):
        for number in (1, 2):
            self.track_with_status(number, "Cancelled")
        self.exchange.next_answers_to[ACTIVE_ORDERS].append(IOError("boom"))
        await self.interrupt()
        self.assertTrue(self.ex.is_balance_settling)

        self.assertEqual("c-1", await self.cancel())
        self.assertEqual([("c-2", True)], await self.cancel_all())

        self.assertEqual(["EX-1", "EX-2"], self.exchange.cancels)
        self.assert_cancelled_once("c-1", "c-2")
        await self.assert_blocked()

    async def test_an_order_is_confirmed_while_the_balances_are_asked_for(self):
        # The answer to that request is not used for the asset of the order, so it does not settle the balances.
        confirmation = asyncio.get_running_loop().create_future()
        creation = asyncio.ensure_future(self.create(confirmation))
        await self.let_the_tracker_finish()
        balances = self.hold_back(BALANCES)
        await self.interrupt()
        confirmation.set_result({"id": "EX-1", "createdAt": 1})
        await creation
        balances.set_result([{"asset": "USDT", "available": "700", "held": "0"}])
        await self.let_the_tracker_finish()

        self.assertEqual([2], self.pauses)
        await self.assert_blocked()

        self.ex._pre_adjusted_assets.clear()  # the next request comes later, also if the clock of the PC stands still
        self.exchange.balances["USDT"] = ("599.85", "100.15")
        await self.end_the_pause()
        self.assertEqual(Decimal("599.85"), self.ex.get_available_balance("USDT"))
        self.assertEqual(Decimal("700"), self.ex.get_balance("USDT"))
        await self.assert_open()


class TestFailures(_ReconnectTestCase):

    async def assert_it_is_tried_until_it_succeeds(self, failures):
        """Before every further attempt there is a pause, twice as long as the one before."""
        await self.interrupt()
        for count in range(1, failures + 1):
            self.assertEqual([2, 4, 8][:count], self.pauses)
            await self.assert_blocked()
            await self.end_the_pause()
        self.assertEqual(failures, len(self.pauses))
        await self.assert_open()

    async def test_a_failed_balance_refresh(self):
        for answer in (IOError("boom"), http_error(500, path=BALANCES), asyncio.TimeoutError(), None, {}, "text",
                       error_answer(500), [None], [{"asset": "USDT"}],
                       [{"asset": "USDT", "available": None, "held": "0"}]):
            with self.subTest(answer=answer):
                self.start_over()
                self.exchange.next_answers_to[BALANCES].extend([answer] * 3)
                await self.assert_it_is_tried_until_it_succeeds(failures=3)
                self.assertEqual((4, 1), self.requests_sent())  # the orders are settled, so nobody asks for them again

    async def test_an_incomplete_balance_snapshot(self):
        self.exchange.next_answers_to[BALANCES].extend([[], []])
        with self.assertLogs(self.ex.logger(), level="WARNING") as logs:
            await self.assert_it_is_tried_until_it_succeeds(failures=2)
        self.assertTrue(any("the answer is without ['USDT']" in line for line in logs.output))
        self.assertEqual(Decimal("1000"), self.ex.get_balance("USDT"))
        self.assertEqual((3, 1), self.requests_sent())

    async def test_a_failed_list_of_orders(self):
        for answer in (IOError("boom"), http_error(500, path=ACTIVE_ORDERS), asyncio.TimeoutError(), None, {}, "text",
                       error_answer(500), [None], ["text"], [{}], [{"id": None}], [{"id": ["EX-1"]}]):
            with self.subTest(answer=answer):
                self.start_over()
                self.track_with_status(1, "Active")
                self.exchange.active_orders = [self.entry()]
                self.exchange.next_answers_to[ACTIVE_ORDERS].extend([answer] * 3)
                await self.assert_it_is_tried_until_it_succeeds(failures=3)
                self.assertEqual((1, 4), self.requests_sent())
                self.assertIn("c-1", self.ex.in_flight_orders)

    async def test_a_list_of_orders_that_may_be_incomplete(self):
        self.track_with_status(1, "Active")
        self.exchange.active_orders = [self.entry()]
        with patch.object(CONSTANTS, "ACCOUNT_ORDERS_LIMIT", 1):
            await self.interrupt()
        await self.assert_blocked()
        await self.end_the_pause()
        await self.assert_open()

    async def test_the_status_of_a_missing_order_cannot_be_read(self):
        for answer in (IOError("boom"), http_error(500), asyncio.TimeoutError(), "text", {}, error_answer(500)):
            with self.subTest(answer=answer):
                self.start_over()
                self.track_with_status(1, "Filled", executed="10")
                self.exchange.trades.append(self.row("t-1", quantity="10"))
                self.track_with_status(2, "Cancelled")
                self.exchange.next_order_answers.append(answer)

                await self.interrupt()

                self.assert_kept()
                self.assert_cancelled_once("c-2")  # the other one is asked for all the same
                await self.assert_blocked()

                await self.end_the_pause()
                self.assert_recorded_once(["t-1"])
                self.assertEqual(["c-1"], [event.order_id for event in self.completed.event_log])
                self.assertEqual(["EX-1", "EX-2", "EX-1"], self.exchange.order_requests)
                await self.assert_open()

    async def test_the_fills_of_a_missing_order_are_listed_late(self):
        self.track_with_status(1, "Filled", executed="10")
        await self.interrupt()
        self.assert_kept()
        self.assertEqual([], self.completed.event_log)
        await self.assert_blocked()

        self.exchange.trades.append(self.row("t-1", quantity="10"))
        await self.end_the_pause()
        self.assert_recorded_once(["t-1"])
        self.assertEqual(1, len(self.completed.event_log))
        await self.assert_open()

    async def test_no_answer_in_time(self):
        for silent in (BALANCES, ACTIVE_ORDERS, "status"):
            with self.subTest(silent=silent):
                self.start_over()
                self.track_with_status(1, "Active")
                self.ex._SETTLE_ATTEMPT_TIMEOUT = 0.05
                if silent == "status":
                    self.exchange.before_order_answer = lambda: asyncio.sleep(30)
                else:
                    self.hold_back(silent)

                await self.interrupt()
                for _ in range(500):
                    if self.pauses:
                        break
                    await asyncio.sleep(0.01)
                self.assertEqual([2], self.pauses)
                await self.assert_blocked()

                self.ex._SETTLE_ATTEMPT_TIMEOUT = 30
                self.exchange.before_order_answer = None
                await self.end_the_pause()
                await self.assert_open()

    async def test_a_long_failure_and_then_a_recovery(self):
        for path in (BALANCES, ACTIVE_ORDERS):
            self.exchange.next_answers_to[path].extend([IOError("boom")] * 8)
        with self.assertLogs(self.ex.logger(), level="WARNING") as logs:
            await self.interrupt()
        self.assertEqual(["WARNING", "WARNING"], [record.levelname for record in logs.records])

        self.ex._balance_settle_start -= 3600
        for _ in range(7):
            with self.assertLogs(self.ex.logger(), level="ERROR") as logs:
                await self.end_the_pause()
            self.assertEqual(1, len(logs.records))
            for missing in ("balances: OSError boom", "orders: OSError boom"):
                self.assertIn(missing, logs.records[0].getMessage())
        self.assertEqual([2, 4, 8, 16, 30, 30, 30, 30], self.pauses)
        await self.assert_blocked()  # an hour after the interruption

        await self.end_the_pause()
        await self.assert_open()
        self.assertEqual((9, 9), self.requests_sent())

        # The next failure has nothing to do with this one.
        self.pauses.clear()
        self.exchange.next_answers_to[BALANCES].append(IOError("boom"))
        with self.assertLogs(self.ex.logger(), level="WARNING") as logs:
            await self.interrupt()
        self.assertNotIn("ERROR", [record.levelname for record in logs.records])
        self.assertEqual([2], self.pauses)

    async def test_the_log_does_not_show_the_headers_of_a_request(self):
        request = SimpleNamespace(
            real_url="https://exchange.test/api/v2/balances", headers={"X-API-KEY": "throwaway-key"})
        error = aiohttp.ContentTypeError(request, (), status=200, message="unexpected mimetype: text/html")
        self.assertIn("throwaway-key", repr(error))
        for failing in (BALANCES, ACTIVE_ORDERS, "status"):
            with self.subTest(failing=failing):
                self.start_over()
                self.track_with_status(1, "Active")
                if failing == "status":
                    self.exchange.next_order_answers.append(error)
                else:
                    self.exchange.next_answers_to[failing].append(error)
                with self.assertLogs(self.ex.logger(), level="DEBUG") as logs:
                    await self.interrupt()
                self.assertIn("unexpected mimetype", "\n".join(logs.output))
                self.assertNotIn("throwaway-key", "\n".join(logs.output))


class TestSeveralReconnects(_ReconnectTestCase):

    async def test_two_reconnects_in_a_row(self):
        for count in (1, 2):
            await self.interrupt()
            self.assertEqual((count, count), self.requests_sent())
            self.assertFalse(self.ex.is_balance_settling)
        self.assertEqual([], self.pauses)
        await self.assert_open()

    async def test_a_late_answer_of_an_earlier_reconnect_settles_nothing(self):
        late_answers = {BALANCES: [{"asset": "USDT", "available": "900", "held": "0"}], ACTIVE_ORDERS: [self.entry()]}
        for late in (BALANCES, ACTIVE_ORDERS):
            with self.subTest(late=late):
                self.start_over()
                first, second = self.hold_back(late), self.hold_back(late)
                self.track_with_status(1, "Filled", executed="10")  # the late list still calls it active
                self.exchange.trades.append(self.row("t-1", quantity="10"))
                await self.interrupt()
                await self.interrupt()
                await self.assert_blocked()

                first.set_result(late_answers[late])
                await self.let_the_tracker_finish()
                self.assertEqual((2, 2), self.requests_sent())  # both parts are asked for again, and at once
                await self.assert_blocked()

                second.set_result(NORMAL)
                await self.let_the_tracker_finish()
                self.assert_recorded_once(["t-1"])
                self.assertEqual(1, len(self.completed.event_log))
                self.assertEqual(Decimal("1000"), self.ex.get_balance("USDT"))
                self.assertEqual(((2, 2), []), (self.requests_sent(), self.pauses))
                await self.assert_open()

    async def test_a_late_list_does_not_replace_what_others_hold(self):
        self.ex._external_order_holds = {"XMR-USDT": {"quote": Decimal("5"), "base": Decimal("0")}}
        late_list = self.hold_back(ACTIVE_ORDERS)
        self.hold_back(ACTIVE_ORDERS)
        await self.interrupt()
        await self.interrupt()
        late_list.set_result([self.entry("", "EX-9")])
        await self.let_the_tracker_finish()
        self.assertEqual(Decimal("5"), self.ex.external_order_holds("XMR-USDT")["quote"])

    async def test_a_balance_that_the_status_poll_has_asked_for(self):
        old_answer = self.hold_back(BALANCES)
        old_request = asyncio.ensure_future(self.ex._update_balances())
        await self.let_the_tracker_finish()
        self.exchange.next_answers_to[BALANCES].append(IOError("boom"))
        await self.interrupt()

        old_answer.set_result(NORMAL)  # it was asked for before the interruption
        await old_request
        await self.assert_blocked()

        await self.ex._update_balances()  # this one is asked for after it
        await self.assert_open()
        await self.end_the_pause()
        self.assertTrue(self.ex._settling_task.done())
        self.assertEqual((3, 1), self.requests_sent())

    async def test_interruptions_during_a_pause(self):
        # Without a connection the stream reports one every few seconds. That sends nothing more, and the pauses grow.
        self.exchange.next_answers_to[ACTIVE_ORDERS].extend([IOError("boom")] * 3)
        await self.interrupt()
        for count in (1, 2, 3):
            for _ in range(5):
                await self.interrupt()
            self.assertEqual((count, count), self.requests_sent())
            self.assertEqual([2, 4, 8][:count], self.pauses)
            await self.assert_blocked()
            await self.end_the_pause()
        await self.assert_open()

    async def test_an_interruption_soon_after_a_failure_that_is_over(self):
        # The status poll has settled the balances during the pause. The next interruption does not wait for its end.
        self.exchange.next_answers_to[BALANCES].append(IOError("boom"))
        await self.interrupt()
        await self.ex._update_balances()
        self.assertFalse(self.ex.is_balance_settling)

        await self.interrupt()

        self.assertEqual(([2], (3, 2)), (self.pauses, self.requests_sent()))
        await self.assert_open()

    async def test_the_network_is_stopped_and_started_again(self):
        self.ex._set_order_book_tracker(MagicMock())
        self.exchange.next_answers_to[ACTIVE_ORDERS].append(IOError("boom"))
        await self.interrupt()
        settling = self.ex._settling_task

        await self.ex.stop_network()
        await self.let_the_tracker_finish()
        self.assertTrue(settling.done())
        await self.interrupt()  # the end of the stream
        self.assertEqual((1, 1), self.requests_sent())
        await self.assert_blocked()

        await self.ex.start_network()
        await self.let_the_tracker_finish()
        self.assertEqual((2, 2), self.requests_sent())
        await self.assert_open()
