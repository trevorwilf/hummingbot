"""HB-5.4: what happens after the user stream was interrupted.

The balances and the orders are asked for, and new orders stay blocked until both are settled and the stream is subscribed
again. The connector under test is the real one with its real data source of the user stream, and with the fake exchange
of test_nonkyc_cancelling.
"""
import asyncio
import itertools
from collections import deque
from decimal import Decimal
from test.hummingbot.connector.exchange.nonkyc.test_nonkyc_cancelling import _CancellingTestCase, _FakeSharedAccount
from test.hummingbot.connector.exchange.nonkyc.test_nonkyc_unknown_orders import UNKNOWN, error_answer, http_error
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp

from hummingbot.connector.exchange.nonkyc import nonkyc_constants as CONSTANTS
from hummingbot.core.utils.async_utils import safe_ensure_future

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
        # No second request two seconds after a large difference or an incomplete answer. TestTheConfirmationOfABalance has
        # it, like the bot.
        self.ex._balance_recheck_in_progress = True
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

    async def subscribe(self, *open_orders):
        """The stream is connected again. The exchange confirms the subscription and lists the open orders."""
        await self.subscribe_with_result(list(open_orders))

    async def subscribe_with_result(self, result):
        sent = []

        async def send(request):
            sent.append(request.payload)

        async def messages():
            yield SimpleNamespace(data={
                "id": sent[-1]["id"], "jsonrpc": "2.0", "method": "subscribeReports", "result": result})

        await self.ex._user_stream_tracker.data_source._subscribe_channels(
            SimpleNamespace(send=send, iter_messages=messages))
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
        """New orders are allowed. If the test has not subscribed the stream again, that is the last thing they wait for,
        and it sends nothing."""
        if not self.ex._stream_subscribed.is_set():
            self.assertTrue(self.ex.is_balance_settling)
            requests = list(self.exchange.requests)
            await self.subscribe(*self.exchange.active_orders)
            self.assertEqual(requests, self.exchange.requests)
        self.assertFalse(self.ex.is_balance_settling)
        self.assertTrue(await self.is_a_new_order_sent())


class TestOneReconnect(_ReconnectTestCase):

    async def test_the_normal_case_asks_once_for_the_balances_and_once_for_the_orders(self):
        for number in (1, 2):
            self.track_with_status(number, "Active")
        self.exchange.active_orders = [self.entry(), self.entry("c-2", "EX-2"), self.entry("", "EX-9")]

        await self.interrupt()
        await self.assert_blocked()
        await self.subscribe(*self.exchange.active_orders)

        self.assertEqual(sorted([BALANCES, ACTIVE_ORDERS]), sorted(self.exchange.requests))
        self.assertEqual([], self.pauses)
        self.assertTrue(self.ex._settling_task.done())
        self.assertEqual({"c-1", "c-2"}, set(self.ex.in_flight_orders))
        self.assertEqual([], self.event_order)
        await self.assert_open()

    async def test_new_orders_wait_for_both_parts(self):
        for last, is_subscribed_before in itertools.product((BALANCES, ACTIVE_ORDERS), (False, True)):
            with self.subTest(last=last, is_subscribed_before=is_subscribed_before):
                self.start_over()
                answer = self.hold_back(last)
                await self.interrupt()
                if is_subscribed_before:
                    await self.subscribe()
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

    async def test_the_end_of_an_order_is_known_before_new_ones_are_allowed(self):
        # The balances and the subscription come first here, so the answer about the order is what ends the wait.
        self.track_with_status(1, "Filled", executed="10")
        self.exchange.trades.append(self.row("t-1", quantity="10"))
        known_then = []
        emit = self.ex._emit_structured_event

        def note(event_type, payload):
            if event_type == "balance_settling_exited":
                known_then.append((list(self.ex.in_flight_orders), list(self.event_order)))
            emit(event_type, payload)

        self.ex._emit_structured_event = note
        orders = self.hold_back(ACTIVE_ORDERS)
        await self.interrupt()
        await self.subscribe(self.entry())  # it fills after that, and the message about it is late
        self.assertTrue(self.ex._balances_settled_after_reconnect)
        self.assertEqual([], known_then)

        orders.set_result(NORMAL)
        await self.let_the_tracker_finish()

        self.assertEqual([([], ["OrderFilledEvent", "BuyOrderCompletedEvent"])], known_then)
        await self.assert_open()

    async def test_an_order_that_the_exchange_does_not_find(self):
        # That ends no order, and it does not say what the order has filled. So it settles nothing either.
        self.track(amount="10")
        self.ex._poll_notifier.clear()

        await self.interrupt()

        self.assert_waits()
        self.assertEqual((["EX-1"], (1, 1), [2]), (self.exchange.order_requests, self.requests_sent(), self.pauses))
        await self.assert_blocked()

        self.set_order_status("Filled", "10")
        self.exchange.trades.append(self.row("t-1", quantity="10"))
        await self.end_the_pause()
        self.assert_recorded_once(["t-1"])
        self.assertEqual(1, len(self.completed.event_log))
        await self.assert_open()

    async def test_an_order_that_the_exchange_never_finds(self):
        # The status poll ends it after three misses, and that settles the orders too.
        self.track(amount="10")
        await self.interrupt()
        for after in (300, 150, 150):
            self.assertTrue(self.ex.is_balance_settling)
            self.assert_kept()
            await self.look(after=after)
        self.assert_failed_once()

        await self.end_the_pause()
        await self.assert_open()

    async def test_an_order_that_fills_before_its_creation_is_answered(self):
        # Its exchange id is not known, so it is asked for by its client order id.
        confirmation = asyncio.get_running_loop().create_future()
        creation = asyncio.ensure_future(self.create(confirmation))
        await self.let_the_tracker_finish()
        self.set_order_status("Filled", "10")
        self.exchange.trades.append(self.row("t-1", quantity="10"))

        await self.interrupt()

        self.assertEqual((["c-1"], (1, 1), []), (self.exchange.order_requests, self.requests_sent(), self.pauses))
        self.assert_recorded_once(["t-1"])
        self.assertEqual(1, len(self.completed.event_log))
        await self.assert_open()

        confirmation.set_result({"id": "EX-1", "createdAt": 1})
        await creation
        self.assertNotIn("c-1", self.ex.in_flight_orders)
        self.assert_recorded_once(["t-1"])
        self.assertEqual(1, len(self.completed.event_log))

    async def test_an_order_that_the_exchange_does_not_have_yet(self):
        confirmation = asyncio.get_running_loop().create_future()
        creation = asyncio.ensure_future(self.create(confirmation))
        await self.let_the_tracker_finish()

        await self.interrupt()
        self.assertEqual((["c-1"], [2]), (self.exchange.order_requests, self.pauses))
        self.assertTrue(self.ex.is_balance_settling)

        self.exchange.active_orders = [self.entry()]
        confirmation.set_result({"id": "EX-1", "createdAt": 1})
        await creation
        await self.end_the_pause()
        self.assertEqual((["c-1"], (1, 2)), (self.exchange.order_requests, self.requests_sent()))
        self.assert_kept()
        await self.assert_open()

    async def test_an_order_that_was_never_sent_is_not_asked_for(self):
        self.track(exchange_id=None, amount="10")
        await self.interrupt()
        self.assertEqual(([], []), (self.exchange.order_requests, self.pauses))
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
        self.exchange.active_orders = [self.entry()]
        balances = self.hold_back(BALANCES)
        await self.interrupt()
        self.assertEqual([], self.exchange.order_requests)  # the list names it by its client order id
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


class TestTheWarningAboutOrdersOfOthers(_ReconnectTestCase):
    """HB-8.1: the bot asks its owner to cancel by hand what it does not track. That must never be an order of its own.
    """

    async def assert_warned_of(self, *exchange_ids):
        """Settles after an interruption. Only these orders are in the warning. Without one there is no warning."""
        with self.assertLogs(self.ex.logger(), level="INFO") as logs:
            await self.interrupt()
        self.assertEqual([], self.pauses)
        warnings = [record.getMessage() for record in logs.records if "not tracked locally" in record.getMessage()]
        self.assertEqual(1 if exchange_ids else 0, len(warnings), warnings)
        for exchange_id in exchange_ids:
            self.assertIn(f"'{exchange_id}'", warnings[0])
        self.assertNotIn("'EX-1'", "".join(warnings))
        self.assertEqual(set(exchange_ids), self.ex._warned_orphan_ids)

    async def test_an_order_whose_creation_is_not_answered_yet(self):
        # The list names it by its client order id, or its exchange id is only in the answer to the question about it.
        for client_id, others in itertools.product(("c-1", None), ([], ["EX-9"])):
            with self.subTest(client_id=client_id, others=others):
                self.start_over()
                confirmation = asyncio.get_running_loop().create_future()
                creation = asyncio.ensure_future(self.create(confirmation))
                await self.let_the_tracker_finish()
                self.set_order_status("Active", "0")
                self.exchange.active_orders = [
                    self.entry(client_id), *(self.entry("", exchange_id) for exchange_id in others)]

                await self.assert_warned_of(*others)

                self.assertEqual([] if client_id else ["c-1"], self.exchange.order_requests)
                confirmation.set_result({"id": "EX-1", "createdAt": 1})
                await creation
                self.assert_kept()

    async def test_an_order_whose_exchange_id_is_unknown(self):
        self.track(exchange_id=UNKNOWN, amount="10")
        self.exchange.active_orders = [self.entry(), self.entry("", "EX-9")]
        await self.assert_warned_of("EX-9")

    async def test_an_order_that_has_ended_since_the_list_was_made(self):
        self.track_with_status(1, "Active")
        late_list = self.hold_back(ACTIVE_ORDERS)
        await self.interrupt()
        await self.receive(self.report("Cancelled", "0"))
        self.assert_cancelled_once("c-1")

        with self.assertLogs(self.ex.logger(), level="INFO") as logs:
            late_list.set_result([self.entry()])
            await self.let_the_tracker_finish()

        self.assertFalse(any("not tracked locally" in line for line in logs.output))
        await self.assert_open()

    async def test_an_order_that_is_confirmed_while_another_one_is_asked_for(self):
        # The entry does not say that it is an order of this bot, and the question about it has no usable answer. The
        # creation is answered in the meantime, so the bot knows the order just before the warning.
        confirmation = asyncio.get_running_loop().create_future()
        creation = asyncio.ensure_future(self.create(confirmation))
        await self.let_the_tracker_finish()
        self.exchange.active_orders = [self.entry("")]
        may_answer = asyncio.Event()
        self.exchange.before_order_answer = may_answer.wait
        with self.assertLogs(self.ex.logger(), level="INFO") as logs:
            await self.interrupt()
            confirmation.set_result({"id": "EX-1", "createdAt": 1})
            await creation
            may_answer.set()
            await self.let_the_tracker_finish()
        self.assertEqual((["c-1"], [2]), (self.exchange.order_requests, self.pauses))  # so the attempt is over
        self.assertFalse(any("not tracked locally" in line for line in logs.output))
        self.assertEqual("EX-1", self.ex.in_flight_orders["c-1"].exchange_order_id)

    async def test_somebody_else_has_the_exchange_id_of_an_order_as_client_order_id(self):
        self.track_with_status(1, "Active")
        self.exchange.active_orders = [self.entry(), self.entry("EX-1", "EX-9")]
        await self.assert_warned_of("EX-9")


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

    async def test_an_entry_of_the_balances_that_cannot_be_read(self):
        # Nothing is taken from the answer, also not from the entries before it.
        entry = {"asset": "USDT", "available": "0", "held": "0"}
        for changes in ({"available": False}, {"held": True}, {"available": "NaN"}, {"held": "Infinity"},
                        {"available": float("nan")}, {"available": ""}, {"available": "text"}, {"held": []},
                        {"held": None}, {"asset": None}, {"asset": ""}, {"asset": 5}):
            with self.subTest(changes=changes):
                self.start_over()
                self.exchange.next_answers_to[BALANCES].append(
                    [{"asset": "XMR", "available": "5", "held": "0"}, {**entry, **changes}])

                await self.interrupt()

                self.assertEqual([2], self.pauses)
                self.assertEqual(
                    (Decimal("1000"), Decimal("1000"), Decimal("0")),
                    (self.ex.get_balance("USDT"), self.ex.get_available_balance("USDT"), self.ex.get_balance("XMR")))
                await self.assert_blocked()

                await self.end_the_pause()
                self.assertEqual((2, 1), self.requests_sent())
                await self.assert_open()

    async def test_a_very_large_balance_can_be_read(self):
        # The database has a limit for the numbers of a fill. A balance has none.
        self.exchange.balances["PEPE"] = ("20000000000000", "0")
        await self.interrupt()
        self.assertEqual(([], Decimal("20000000000000")), (self.pauses, self.ex.get_balance("PEPE")))
        await self.assert_open()

    async def test_a_later_balance_answer_that_is_incomplete(self):
        # The balances are settled, and then the status poll gets an answer without USDT while the orders are not yet
        # known. The balances have to be asked for again, also after the orders are.
        orders = self.hold_back(ACTIVE_ORDERS)
        await self.interrupt()
        await self.subscribe()
        self.assertTrue(self.ex._balances_settled_after_reconnect)
        self.exchange.next_answers_to[BALANCES].extend([[], []])
        await self.ex._update_balances()

        orders.set_result(NORMAL)
        await self.let_the_tracker_finish()
        self.assertEqual(((2, 1), [2]), (self.requests_sent(), self.pauses))
        await self.assert_blocked()

        self.ex._balance_settle_start -= 3600
        with self.assertLogs(self.ex.logger(), level="ERROR") as logs:
            await self.end_the_pause()
        self.assertIn("(balances: the answer is without ['USDT'])", logs.records[0].getMessage())
        self.assertEqual(((3, 1), [2, 4]), (self.requests_sent(), self.pauses))
        await self.assert_blocked()

        await self.end_the_pause()
        self.assertEqual((4, 1), self.requests_sent())
        await self.assert_open()

    async def test_an_entry_of_the_orders_that_cannot_be_read(self):
        # Such a list does not say what the orders of others hold. The last amounts stay until another one does.
        manual = self.entry("", "EX-9")
        damaged_entries = [{field: value for field, value in manual.items() if field != missing}
                           for missing in ("userProvidedId", "side", "symbol", "price", "quantity", "executedQuantity")]
        damaged_entries += [{**manual, **changes} for changes in (
            {"userProvidedId": False}, {"userProvidedId": []}, {"userProvidedId": 1.5}, {"userProvidedId": " "},
            {"side": None}, {"side": "both"}, {"symbol": None}, {"symbol": 5}, {"price": None}, {"price": "text"},
            {"price": True}, {"quantity": None}, {"quantity": "NaN"}, {"executedQuantity": None},
            {"executedQuantity": False})]
        for damaged in damaged_entries:
            with self.subTest(damaged=damaged):
                self.start_over()
                self.track_with_status(1, "Active")
                self.ex._external_order_holds = {"XMR-USDT": {"quote": Decimal("5"), "base": Decimal("0")}}
                self.exchange.active_orders = [self.entry(), manual]
                self.exchange.next_answers_to[ACTIVE_ORDERS].append([self.entry(), damaged])

                await self.interrupt()

                self.assertEqual([2], self.pauses)
                self.assertEqual(Decimal("5"), self.ex.external_order_holds("XMR-USDT")["quote"])
                await self.assert_blocked()

                await self.end_the_pause()
                self.assertEqual(Decimal("100"), self.ex.external_order_holds("XMR-USDT")["quote"])
                await self.subscribe(self.entry(), damaged)  # the list that comes with the subscription
                self.assertEqual(Decimal("100"), self.ex.external_order_holds("XMR-USDT")["quote"])
                self.assertEqual((1, 2), self.requests_sent())
                await self.assert_open()

    async def test_unusual_entries_of_the_orders_that_can_be_read(self):
        # An order of somebody else must not block this bot because its market is not known here, because it has no client
        # order id, or because a sale has no price: that holds only what it sells.
        self.exchange.active_orders = [
            {**self.entry("", "EX-8"), "symbol": "GONE/USDT"},
            {**self.entry(None, "EX-9"), "side": "Sell", "price": None}]
        await self.interrupt()
        self.assertEqual([], self.pauses)
        self.assertEqual({"quote": Decimal("0"), "base": Decimal("10")}, self.ex.external_order_holds("XMR-USDT"))
        await self.assert_open()

    async def test_an_entry_that_does_not_say_that_the_order_is_one_of_this_bot(self):
        # The creation is not answered yet, so the entry cannot be recognized by the exchange id either. What the order
        # holds must not count as a hold of somebody else.
        without_id = {field: value for field, value in self.entry().items() if field != "userProvidedId"}
        for damaged, is_readable in (
                (without_id, False), ({**self.entry(), "userProvidedId": ["c-1"]}, False),
                ({**self.entry(), "userProvidedId": None}, True), ({**self.entry(), "userProvidedId": ""}, True)):
            with self.subTest(damaged=damaged):
                self.start_over()
                confirmation = asyncio.get_running_loop().create_future()
                creation = asyncio.ensure_future(self.create(confirmation))
                await self.let_the_tracker_finish()
                self.set_order_status("Active", "0")
                self.ex._external_order_holds = {"XMR-USDT": {"quote": Decimal("5"), "base": Decimal("0")}}
                self.exchange.active_orders = [self.entry()]
                self.exchange.next_answers_to[ACTIVE_ORDERS].append([damaged])

                await self.interrupt()

                self.assertEqual(["c-1"], self.exchange.order_requests)
                if not is_readable:
                    self.assertEqual([2], self.pauses)
                    self.assertEqual(Decimal("5"), self.ex.external_order_holds("XMR-USDT")["quote"])
                    await self.assert_blocked()
                    await self.end_the_pause()
                self.assertEqual((1, 1 if is_readable else 2), self.requests_sent())
                self.assertEqual(Decimal("0"), self.ex.external_order_holds("XMR-USDT")["quote"])
                await self.assert_open()

                confirmation.set_result({"id": "EX-1", "createdAt": 1})
                await creation

    async def test_an_order_that_has_ended_since_the_list_was_made(self):
        # It holds nothing any more, and it was never an order of somebody else.
        self.track_with_status(1, "Active")
        late_list = self.hold_back(ACTIVE_ORDERS)
        await self.interrupt()
        await self.receive(self.report("Cancelled", "0"))
        self.assert_cancelled_once("c-1")

        late_list.set_result([self.entry()])
        await self.let_the_tracker_finish()

        self.assertEqual(Decimal("0"), self.ex.external_order_holds("XMR-USDT")["quote"])
        await self.assert_open()

    async def test_somebody_else_has_the_exchange_id_of_an_order_as_client_order_id(self):
        # On a shared account anybody chooses the client order ids. This one must not hide that the order has ended.
        other = self.entry("EX-1", "EX-9")
        for is_filled_before_the_list in (True, False):
            with self.subTest(is_filled_before_the_list=is_filled_before_the_list):
                self.start_over()
                self.track_with_status(1, "Active")
                self.exchange.active_orders = [self.entry(), other]
                if not is_filled_before_the_list:
                    await self.interrupt()
                self.set_order_status("Filled", "10")
                self.exchange.trades.append(self.row("t-1", quantity="10"))
                self.exchange.active_orders = [other]
                if is_filled_before_the_list:
                    await self.interrupt()
                else:
                    await self.subscribe(other)

                self.assertEqual(["EX-1"], self.exchange.order_requests)
                self.assert_recorded_once(["t-1"])
                self.assertEqual(1, len(self.completed.event_log))
                self.assertEqual(Decimal("100"), self.ex.external_order_holds("XMR-USDT")["quote"])
                await self.assert_open()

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
                self.exchange.active_orders = [self.entry()]  # for the subscription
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
        for is_subscribed_between in (True, False):
            with self.subTest(is_subscribed_between=is_subscribed_between):
                self.start_over()
                for count in (1, 2):
                    await self.interrupt()
                    self.assertEqual((count, count), self.requests_sent())
                    self.assertTrue(self.ex.is_balance_settling)
                    if is_subscribed_between:
                        await self.subscribe()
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

    async def test_interruptions_during_every_attempt(self):
        # No request fails, but no answer is from after the last interruption. Only the first time the next attempt
        # follows at once. After that it is a failure like any other, with pauses and with the error in the log.
        lists = [self.hold_back(ACTIVE_ORDERS) for _ in range(5)]
        await self.interrupt()
        self.ex._balance_settle_start -= 3600
        await self.interrupt()
        lists[0].set_result(NORMAL)
        await self.let_the_tracker_finish()
        self.assertEqual(((2, 2), []), (self.requests_sent(), self.pauses))

        for number, pauses in ((1, [2]), (2, [2, 4]), (3, [2, 4, 8])):
            await self.interrupt()
            with self.assertLogs(self.ex.logger(), level="ERROR") as logs:
                lists[number].set_result(NORMAL)
                await self.let_the_tracker_finish()
            self.assertEqual(1, len(logs.records))
            for part in ("balances", "orders"):
                self.assertIn(f"{part}: there is no usable answer", logs.records[0].getMessage())
            self.assertEqual(((number + 1, number + 1), pauses), (self.requests_sent(), self.pauses))
            await self.assert_blocked()
            await self.end_the_pause()

        lists[4].set_result(NORMAL)
        await self.let_the_tracker_finish()
        self.assertEqual((5, 5), self.requests_sent())
        await self.assert_open()

    async def test_an_interruption_soon_after_a_failure_that_is_over(self):
        # The status poll has settled the balances during the pause. The next interruption does not wait for its end.
        self.exchange.next_answers_to[BALANCES].append(IOError("boom"))
        await self.interrupt()
        await self.ex._update_balances()
        await self.subscribe()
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


class _FakeStreamConnection:
    """One connection of the user stream. It is made once the test allows it. The exchange confirms the login, and the
    subscription with the list of the active orders."""

    def __init__(self, exchange, may_connect):
        self.exchange = exchange
        self.may_connect = may_connect
        self.messages = asyncio.Queue()  # None is the end of the connection
        self.last_recv_time = 1.0

    async def connect(self, **kwargs):
        await self.may_connect.wait()

    async def send(self, request):
        method = request.payload["method"]
        if method != CONSTANTS.WS_METHOD_SUBSCRIBE_USER_BALANCE:
            result = True if method == "login" else list(self.exchange.active_orders)
            self.messages.put_nowait(
                {"id": request.payload["id"], "jsonrpc": "2.0", "method": method, "result": result})

    async def iter_messages(self):
        while (message := await self.messages.get()) is not None:
            yield SimpleNamespace(data=message)

    async def ping(self):
        pass

    async def disconnect(self):
        pass


class TestBothWaysOfStarting(_ReconnectTestCase):
    """HB-7.4: a bot calls start_network. The Hummingbot API calls stop_network and then starts the parts that it needs
    one by one, because start_network would start the tracker of the order books too. The user stream runs here as it
    does in the connector, only its connections are fake ones."""

    WAYS = ("start_network", "part by part")

    def start_connector(self, saved_states=None):
        super().start_connector(saved_states)
        self.ex._trading_required = True  # without it start_network leaves the user stream out
        self.ex._set_order_book_tracker(MagicMock())
        self.ex._update_trading_rules = AsyncMock()
        self.ex._update_trading_fees = AsyncMock()
        # Only start_network starts the status poll. It asks for nothing here, so every request is one of the settling.
        self.ex._update_time_synchronizer = AsyncMock()
        self.ex._status_polling_loop_fetch_updates = AsyncMock()
        self.may_connect = asyncio.Event()
        self.may_connect.set()
        self.connections = []
        self.ex._user_stream_tracker.data_source._api_factory = SimpleNamespace(get_ws_assistant=self.new_connection)

    async def new_connection(self):
        self.connections.append(_FakeStreamConnection(self.exchange, self.may_connect))
        return self.connections[-1]

    async def start(self, way):
        if way == "start_network":
            await self.ex.start_network()
        else:
            await self.ex.stop_network()
            self.ex._trading_rules_polling_task = safe_ensure_future(self.ex._trading_rules_polling_loop())
            self.ex._trading_fees_polling_task = safe_ensure_future(self.ex._trading_fees_polling_loop())
            self.ex._user_stream_tracker_task = self.ex._create_user_stream_tracker_task()
            self.ex._user_stream_event_listener_task = safe_ensure_future(self.ex._user_stream_event_listener())
            self.ex._lost_orders_update_task = safe_ensure_future(self.ex._lost_orders_update_polling_loop())
        await self.let_the_tracker_finish()

    async def interrupt(self):
        """The connection ends. The next one waits for connect_again."""
        self.may_connect.clear()
        self.connections[-1].messages.put_nowait(None)
        await self.let_the_tracker_finish()

    async def connect_again(self):
        self.may_connect.set()
        await self.let_the_tracker_finish()

    def fill_the_order(self):
        """The exchange fills the order "c-1", and no message tells it."""
        self.set_order_status("Filled", "10")
        self.exchange.trades.append(self.row("t-1", quantity="10"))
        self.exchange.active_orders = []

    async def assert_settled_once(self):
        """What was missed is known after one request for each part. New orders wait for the new subscription."""
        self.assertEqual((1, 1), self.requests_sent())
        self.assert_recorded_once(["t-1"])
        self.assertEqual(1, len(self.completed.event_log))
        await self.assert_blocked()

        await self.connect_again()
        self.assertFalse(self.ex.is_balance_settling)
        self.assertEqual((1, 1), self.requests_sent())
        await self.assert_open()

    async def stop_and_assert_that_nothing_is_asked_for(self):
        requests, interruptions = list(self.exchange.requests), self.ex._ws_reconnect_count
        await self.ex.stop_network()
        await self.let_the_tracker_finish()
        self.assertEqual(interruptions + 1, self.ex._ws_reconnect_count)  # the end of the stream
        self.assertTrue(self.ex.is_balance_settling)
        self.assertIsNone(self.ex._settling_task)
        self.assertEqual(requests, self.exchange.requests)

    async def test_an_interruption_and_then_a_stop(self):
        for way in self.WAYS:
            with self.subTest(way=way):
                self.start_over()
                self.track_with_status(1, "Active")
                self.exchange.active_orders = [self.entry()]
                await self.start(way)
                self.assertTrue(self.ex._stream_subscribed.is_set())
                self.assertEqual((1, (0, 0)), (len(self.connections), self.requests_sent()))
                self.assertFalse(self.ex.is_balance_settling)

                self.fill_the_order()
                await self.interrupt()

                await self.assert_settled_once()
                await self.stop_and_assert_that_nothing_is_asked_for()

    async def test_a_stop_while_the_settling_is_under_way(self):
        for way in self.WAYS:
            with self.subTest(way=way):
                self.start_over()
                await self.start(way)
                self.exchange.next_answers_to[ACTIVE_ORDERS].append(IOError("boom"))
                await self.interrupt()
                self.assertEqual(((1, 1), 1), (self.requests_sent(), self.pauses.count(2)))
                settling = self.ex._settling_task
                self.assertFalse(settling.done())

                await self.stop_and_assert_that_nothing_is_asked_for()

                self.assertTrue(settling.done())
                await self.end_the_pause()
                self.assertEqual((1, 1), self.requests_sent())
                await self.assert_blocked()

    async def test_a_start_after_a_stop(self):
        # The stop ends the stream, and the order fills before the next start. That start asks for what was missed.
        for first, second in itertools.product(self.WAYS, self.WAYS):
            with self.subTest(first=first, second=second):
                self.start_over()
                self.track_with_status(1, "Active")
                self.exchange.active_orders = [self.entry()]
                await self.start(first)
                await self.stop_and_assert_that_nothing_is_asked_for()
                self.fill_the_order()
                self.may_connect.clear()

                await self.start(second)

                await self.assert_settled_once()
                await self.stop_and_assert_that_nothing_is_asked_for()


class TestTheNewSubscription(_ReconnectTestCase):
    """The balances and the orders are asked for before the stream is subscribed again. The list of open orders that comes
    with the subscription shows whether an order has ended in between. New orders are not allowed before that."""

    async def test_an_order_that_ends_before_the_stream_is_subscribed_again(self):
        for is_list_late in (False, True):
            with self.subTest(is_list_late=is_list_late):
                self.start_over()
                for number in (1, 2):
                    self.track_with_status(number, "Active")
                both, only_the_second = [self.entry(), self.entry("c-2", "EX-2")], [self.entry("c-2", "EX-2")]
                self.exchange.active_orders = both
                late_list = self.hold_back(ACTIVE_ORDERS) if is_list_late else None
                await self.interrupt()
                self.assertEqual(not is_list_late, self.ex._orders_reconciled_after_reconnect)

                self.set_order_status("Filled", "10")
                self.exchange.trades.append(self.row("t-1", quantity="10"))
                self.exchange.active_orders = only_the_second
                await self.assert_blocked()  # the connector still takes the first order for active
                self.assertIn("c-1", self.ex.in_flight_orders)
                new_list = self.hold_back(ACTIVE_ORDERS)
                await self.subscribe(*only_the_second)
                if is_list_late:
                    late_list.set_result(both)  # from before the order has filled
                    await self.let_the_tracker_finish()
                self.assertEqual([], self.completed.event_log)
                await self.assert_blocked()

                new_list.set_result(NORMAL)
                await self.let_the_tracker_finish()
                self.assertEqual(
                    ((2, 2), ["EX-1"], []), (self.requests_sent(), self.exchange.order_requests, self.pauses))
                self.assert_recorded_once(["t-1"])
                self.assertEqual(1, len(self.completed.event_log))
                self.assertEqual(["c-2"], list(self.ex.in_flight_orders))
                await self.assert_open()

    async def test_a_subscription_without_a_list_of_open_orders(self):
        # It does not say whether an order has ended in between, so both parts are asked for once more.
        for result in (None, True, {}, "text"):
            for has_order in (True, False):
                with self.subTest(result=result, has_order=has_order):
                    self.start_over()
                    if has_order:
                        self.track_with_status(1, "Active")
                        self.exchange.active_orders = [self.entry()]
                    await self.interrupt()
                    self.ex._external_order_holds = {"XMR-USDT": {"quote": Decimal("5"), "base": Decimal("0")}}
                    if has_order:
                        self.set_order_status("Filled", "10")
                        self.exchange.trades.append(self.row("t-1", quantity="10"))
                        self.exchange.active_orders = [self.entry("", "EX-9")]

                    await self.subscribe_with_result(result)

                    self.assertEqual((2, 2) if has_order else (1, 1), self.requests_sent())
                    self.assert_recorded_once(["t-1"] if has_order else [])
                    self.assertEqual(
                        Decimal("100") if has_order else Decimal("5"),
                        self.ex.external_order_holds("XMR-USDT")["quote"])
                    self.assertEqual([], self.pauses)
                    await self.assert_open()

    async def test_an_incomplete_balance_answer_before_the_subscription(self):
        # Both parts are settled, and then the status poll gets an answer without USDT. After the subscription the
        # balances are asked for until they are complete.
        await self.interrupt()
        self.exchange.next_answers_to[BALANCES].extend([[], []])
        await self.ex._update_balances()
        self.assertEqual((2, 1), self.requests_sent())

        await self.subscribe()
        self.assertEqual(((3, 1), [2]), (self.requests_sent(), self.pauses))
        await self.assert_blocked()

        await self.end_the_pause()
        self.assertEqual((4, 1), self.requests_sent())
        await self.assert_open()

    async def test_the_stream_cannot_connect_for_a_long_time(self):
        # Every failed connection is one more interruption. The answers alone do not open anything, and the log has an
        # error, but not for every one of them.
        await self.interrupt()
        self.ex._balance_settle_start -= 3600
        for count, seconds_since_the_error, errors in ((2, None, 1), (3, 0, 0), (4, 60, 1)):
            if seconds_since_the_error is not None:
                self.ex._last_subscription_error -= seconds_since_the_error
            with self.assertLogs(self.ex.logger(), level="INFO") as logs:
                await self.interrupt()
            messages = [record.getMessage() for record in logs.records if record.levelname == "ERROR"]
            self.assertEqual(errors, len(messages))
            for message in messages:
                self.assertIn("(user stream: it is not subscribed again)", message)
            self.assertEqual(((count, count), []), (self.requests_sent(), self.pauses))
            await self.assert_blocked()

        await self.assert_open()
        self.assertTrue(self.ex._settling_task.done())

    async def test_the_stream_says_nothing_for_a_long_time(self):
        # A connection can hang, or wait for the end of a pause of the API key. The log has the error then too.
        self.ex._SETTLE_ERROR_AFTER = self.ex._SETTLE_MAX_PAUSE = 0.05
        with self.assertLogs(self.ex.logger(), level="ERROR") as logs:
            await self.interrupt()
            for _ in range(500):
                if len(logs.records) >= 2:
                    break
                await asyncio.sleep(0.01)
        self.assertGreaterEqual(len(logs.records), 2)
        for record in logs.records:
            self.assertIn("(user stream: it is not subscribed again)", record.getMessage())
        self.assertEqual(((1, 1), []), (self.requests_sent(), self.pauses))
        await self.assert_blocked()
        await self.assert_open()

    async def test_the_first_subscription_after_the_start_asks_for_nothing(self):
        self.track_with_status(1, "Filled", executed="10")
        await self.subscribe()
        self.assertEqual([], self.exchange.requests)
        await self.assert_open()


class TestTheConfirmationOfABalance(_ReconnectTestCase):
    """The connector itself asks for the balances a second time, two seconds after an answer that is incomplete or far off.
    The other tests of this file switch that off."""

    def setUp(self):
        super().setUp()
        sleep = asyncio.sleep

        async def sleep_or_wait_for_the_test(seconds, *args):
            if seconds != 2.0:
                return await sleep(seconds, *args)
            self.confirmations += 1
            await self.before_the_confirmation.wait()

        patcher = patch(
            "hummingbot.connector.exchange.nonkyc.nonkyc_exchange.asyncio.sleep", new=sleep_or_wait_for_the_test)
        patcher.start()
        self.addCleanup(patcher.stop)

    def start_connector(self, saved_states=None):
        super().start_connector(saved_states)
        self.ex._balance_recheck_in_progress = False
        self.confirmations = 0
        self.before_the_confirmation = asyncio.Event()

    async def confirm(self):
        self.before_the_confirmation.set()
        await self.let_the_tracker_finish()

    async def test_an_incomplete_answer(self):
        for is_second_incomplete in (False, True):
            with self.subTest(is_second_incomplete=is_second_incomplete):
                self.start_over()
                self.exchange.next_answers_to[BALANCES].extend([[], [] if is_second_incomplete else NORMAL])
                await self.interrupt()
                self.assertEqual(((1, 1), 1, []), (self.requests_sent(), self.confirmations, self.pauses))
                await self.assert_blocked()

                await self.confirm()
                self.assertEqual((2, 1), self.requests_sent())
                if is_second_incomplete:
                    self.assertEqual([2], self.pauses)
                    await self.assert_blocked()
                    await self.end_the_pause()
                    self.assertEqual((3, 1), self.requests_sent())
                else:
                    self.assertEqual([], self.pauses)
                self.assertEqual(1, self.confirmations)
                self.assertEqual(Decimal("1000"), self.ex.get_balance("USDT"))
                await self.assert_open()

    async def test_a_large_difference(self):
        self.exchange.balances["USDT"] = ("500", "0")
        await self.interrupt()
        self.assertEqual(((1, 1), 1, []), (self.requests_sent(), self.confirmations, self.pauses))
        await self.assert_blocked()

        await self.confirm()
        self.assertEqual(((2, 1), 1, []), (self.requests_sent(), self.confirmations, self.pauses))
        self.assertEqual(Decimal("500"), self.ex.get_balance("USDT"))
        await self.assert_open()

    async def test_a_confirmation_that_was_sent_before_the_next_reconnect(self):
        # Its answer comes after the second interruption, and it does not know what was missed then.
        self.exchange.next_answers_to[BALANCES].append([])
        confirmation, last = self.hold_back(BALANCES), self.hold_back(BALANCES)
        await self.interrupt()
        await self.confirm()
        self.assertEqual((2, 1), self.requests_sent())
        await self.interrupt()

        confirmation.set_result(NORMAL)
        await self.let_the_tracker_finish()
        self.assertFalse(self.ex._balance_snapshot_incomplete)
        self.assertEqual((3, 2), self.requests_sent())
        await self.assert_blocked()

        last.set_result(NORMAL)
        await self.let_the_tracker_finish()
        self.assertEqual(((3, 2), 1, []), (self.requests_sent(), self.confirmations, self.pauses))
        await self.assert_open()

    async def test_a_confirmation_that_is_sent_after_the_next_reconnect(self):
        # It was planned before the second interruption, but its answer is from after it. Only the orders are missing.
        self.exchange.next_answers_to[BALANCES].append([])
        await self.interrupt()
        await self.interrupt()
        await self.assert_blocked()

        await self.confirm()
        self.assertEqual(((2, 2), 1, []), (self.requests_sent(), self.confirmations, self.pauses))
        await self.assert_open()
