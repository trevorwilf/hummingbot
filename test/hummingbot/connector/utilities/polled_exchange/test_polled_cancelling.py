"""Cancelling: only the exchange itself says that an order is cancelled. No answer to a cancel does, and no missing one."""

import asyncio
import json
import math
from decimal import Decimal
from test.hummingbot.connector.utilities.polled_exchange.plain_polled_exchange import (
    PlainExchangeThatCannotSayNotFound,
    ReadingTestCase,
    trade_id_of,
)
from test.hummingbot.connector.utilities.polled_exchange.polled_stand_in import PlainDialect
from unittest.mock import AsyncMock, patch

from hummingbot.connector.utilities.polled_exchange import polled_constants as CONSTANTS
from hummingbot.connector.utilities.polled_exchange.polled_errors import PolledRefusalError
from hummingbot.connector.utilities.polled_exchange.polled_exchange_base import PolledOrderTracker
from hummingbot.core.data_type.cancellation_result import CancellationResult
from hummingbot.core.data_type.in_flight_order import OrderState
from hummingbot.core.data_type.trade_fee import TokenAmount

UNKNOWN = CONSTANTS.UNKNOWN_EXCHANGE_ORDER_ID
CANCEL_PATH, ORDER_PATH = PlainDialect.CANCEL_PATH, PlainDialect.ORDER_PATH
CREATED, FILLED, CANCELLED = "BuyOrderCreatedEvent", "OrderFilledEvent", "OrderCancelledEvent"


async def wait_for_what_is_cancelled(_):
    """In place of a request about an order. What it waits for is cancelled, and not the task that makes the request."""
    something = asyncio.get_running_loop().create_future()
    something.cancel()
    await something


class CancellingTestCase(ReadingTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.process_not_found = self.patch(PolledOrderTracker, "process_order_not_found", AsyncMock())

    async def asyncTearDown(self):
        self.process_not_found.assert_not_awaited()
        self.assertEqual({}, self.connector._order_tracker.lost_orders)
        # However a cancel ends, it is over then. An order with one under way never ends by the rule for missing orders.
        self.assertEqual({}, dict(self.connector._cancels_under_way))
        await super().asyncTearDown()

    async def cancel(self, order):
        """The whole way that a cancel of a strategy takes. Gives the client order id if it is a success, and None if not."""
        return await self.connector._execute_cancel(order.trading_pair, order.client_order_id)

    def cancels(self):
        """The client order id of each cancel that has arrived at the exchange."""
        return [json.loads(request.body)["client_order_id"] for request in self.stand_in.requests_for(CANCEL_PATH)]

    def state_on_exchange(self, order):
        return self.stand_in.orders[order.client_order_id].state

    def assert_open(self, order, state=OrderState.OPEN):
        self.assertEqual(state, order.current_state)
        self.assertIs(order, self.connector.in_flight_orders.get(order.client_order_id))
        self.assertIn(order.client_order_id, self.saved_orders())

    async def assert_next_pass_ends(self, order, state=OrderState.CANCELED):
        self.connector._no_orders_until = -math.inf  # the wait after HTTP 429 has tests of its own
        self.assertTrue(await self.read())
        self.assertEqual(state, order.current_state)
        self.assertNotIn(order.client_order_id, self.connector.in_flight_orders)


class TestCancelsOfOneOrder(CancellingTestCase):
    async def test_giving_up_an_order_at_the_rate_limit_sends_neither_request(self):
        waiting, release = self.hold_the_rate_limit()
        for number, how in enumerate(("cancel", "cancel_all", "stop"), 1):
            with self.subTest(how=how):
                order_id = self.start_order(amount="0.5")
                await self.until(lambda: len(waiting) == number)
                self.assertIn(order_id, self.saved_orders())
                if how == "cancel":
                    self.assertEqual(order_id, self.connector.cancel(self.PAIR, order_id))
                elif how == "cancel_all":
                    self.assertEqual([CancellationResult(order_id, False)], await self.connector.cancel_all(5))
                else:
                    await self.connector.stop_network()
                self.assertNotIn(order_id, self.saved_orders())  # a restart need not wait for the failure event
                order = await asyncio.wait_for(self.outcome_of(order_id), timeout=5)
                self.assertIs(OrderState.FAILED, order.current_state)
                self.assertEqual("OrderNotSentError", self.events[-1].error_type)
                self.assertNotIn(order_id, self.saved_orders())
                self.assertNotIn(order_id, self.connector.in_flight_orders)
        release.set()
        await self.connector._update_balances()
        self.assertEqual(([], [], {}, {}), (self.cancels(), self.sent_orders(), self.stand_in.orders, self.connector._holds))
        self.assertEqual(["MarketOrderFailureEvent"] * 3, self.event_names)

    async def test_a_stop_saves_only_the_order_already_at_the_exchange(self):
        may_arrive = self.hold_the_answers()
        sent = self.start_order()
        await self.until(lambda: sent in self.answered)
        waiting, release = self.hold_the_rate_limit()
        queued = [self.start_order() for _ in range(2)]
        await self.until(lambda: len(waiting) == len(queued))
        self.assertEqual({sent, *queued}, set(self.saved_orders()))
        await self.connector.stop_network()
        saved = self.saved_orders()
        self.assertEqual({sent}, set(saved))
        self.assertIn("polled_hold", saved[sent])
        release.set()
        may_arrive.set()
        for order_id in queued:
            self.assertIs(OrderState.FAILED, (await self.outcome_of(order_id)).current_state)
        self.assertIs(OrderState.OPEN, (await self.outcome_of(sent)).current_state)
        await self.restart_with(saved)
        self.assertTrue(await self.read())
        self.assertEqual({sent}, set(self.connector.in_flight_orders))
        self.assertEqual(self.stand_in.orders[sent].exchange_order_id, self.connector.in_flight_orders[sent].exchange_order_id)
        self.assertEqual([sent], [body["client_order_id"] for body in self.sent_orders()])
        self.assertEqual([], self.cancels())

    async def test_cancel_before_the_first_step_of_placing_and_as_the_limit_opens(self):
        first = self.start_order()
        self.connector.cancel(self.PAIR, first)
        self.assertIs(OrderState.FAILED, (await self.outcome_of(first)).current_state)
        second = self.start_order()
        await self.connector.cancel_all(5)
        self.assertIs(OrderState.FAILED, (await self.outcome_of(second)).current_state)
        waiting, release = self.hold_the_rate_limit()
        third = self.start_order()
        await self.until(lambda: waiting)
        release.set()  # the placing task gets to run before a newly scheduled task
        self.connector.cancel(self.PAIR, third)
        self.assertIs(OrderState.FAILED, (await self.outcome_of(third)).current_state)
        self.assertEqual(([], [], {}), (self.cancels(), self.sent_orders(), self.saved_orders()))

    async def test_after_sending_a_cancel_does_not_turn_a_lost_placing_answer_into_a_failure(self):
        self.patch(CONSTANTS, "PLACE_ORDER_TIMEOUT", 1.0)
        self.stand_in.lose_next_answer(PlainDialect.PLACE_PATH)
        order_id = self.start_order()
        await self.until(lambda: order_id in self.stand_in.orders)
        order = self.connector.in_flight_orders[order_id]
        self.assertIsNone(await self.cancel(order))
        self.assertEqual((OrderState.PENDING_CREATE, [order_id]), (order.current_state, self.cancels()))
        self.assertIs(order, await self.outcome_of(order_id))
        self.assert_open(order)
        self.assertEqual(UNKNOWN, order.exchange_order_id)
        self.assertIn("polled_hold", self.saved_orders()[order_id])
        self.assertEqual(1, len(self.sent_orders(order_id)))
        await self.assert_next_pass_ends(order)
        self.assertEqual([CREATED, CANCELLED], self.event_names)

    async def test_the_order_ends_once_the_exchange_calls_it_cancelled(self):
        order = await self.place()
        order_id = order.client_order_id
        with self.assertNoLogs(self.connector.logger(), level="WARNING"):
            self.assertEqual(order_id, await self.cancel(order))
            await asyncio.sleep(0.05)  # the base class reports the end once more
        self.assertEqual((OrderState.CANCELED, [CREATED, CANCELLED]), (order.current_state, self.event_names))
        self.assertEqual(([order_id], 1), (self.cancels(), self.reads_of(order_id)))
        self.assertEqual({}, self.connector.in_flight_orders)
        self.assertEqual(frozenset(), self.connector.accepted_cancellations)  # it is for orders that are still open
        self.assertIsNone(await self.cancel(order))
        self.assertEqual([order_id], self.cancels())

    async def test_what_has_filled_before_is_booked_before_the_end(self):
        order = await self.place()
        order_id = order.client_order_id
        self.stand_in.fill(order_id, "0.4", "99", fee="0.1")
        self.assertEqual(order_id, await self.cancel(order))
        self.assertEqual((OrderState.CANCELED, Decimal("0.4")), (order.current_state, order.executed_amount_base))
        self.assertEqual([trade_id_of(order_id, Decimal("0.4"))], list(order.order_fills))
        self.assertEqual([CREATED, FILLED, CANCELLED], self.event_names)

    async def test_a_partial_fill_then_a_cancel_that_times_out_and_then_one_that_is_accepted(self):
        """What was booked before the first cancel stays as it is. What fills between the two is booked with the end, once."""
        order = await self.place()
        order_id = order.client_order_id
        first = trade_id_of(order_id, Decimal("0.4")), Decimal("0.4"), Decimal("39.6"), [TokenAmount("USD", Decimal("0.1"))]
        second = trade_id_of(order_id, Decimal("0.6")), Decimal("0.2"), Decimal("19.6"), [TokenAmount("USD", Decimal("0.05"))]

        def booked():
            return [(trade_id, fill.fill_base_amount, fill.fill_quote_amount, fill.fee.flat_fees)
                    for trade_id, fill in order.order_fills.items()]

        self.stand_in.fill(order_id, "0.4", "99", fee="0.1")
        self.assertTrue(await self.read())
        self.patch(CONSTANTS, "CANCEL_REQUEST_TIMEOUT", 0.5)
        self.stand_in.drop_next_request(CANCEL_PATH)
        self.assertIsNone(await self.cancel(order))
        self.assert_open(order, OrderState.PARTIALLY_FILLED)
        self.assertEqual(([first], [CREATED, FILLED]), (booked(), self.event_names))
        self.patch(CONSTANTS, "CANCEL_REQUEST_TIMEOUT", 15.0)
        self.stand_in.fill(order_id, "0.2", "98", fee="0.05")
        self.assertEqual(order_id, await self.cancel(order))
        await asyncio.sleep(0.05)  # the base class reports the end once more
        self.assertTrue(await self.read())
        self.assertEqual([first, second], booked())
        self.assertEqual((OrderState.CANCELED, Decimal("0.6")), (order.current_state, order.executed_amount_base))
        self.assertEqual([CREATED, FILLED, FILLED, CANCELLED], self.event_names)
        self.assertEqual((1, [order_id] * 2), (len(self.sent_orders(order_id)), self.cancels()))

    async def test_an_order_that_has_filled_meanwhile_gets_its_fill_and_ends_as_filled(self):
        """The exchange refuses the cancel then."""
        order = await self.place()
        self.stand_in.fill(order.client_order_id, "1", "99", fee="0.1")
        self.assertIsNone(await self.cancel(order))
        self.assertEqual((OrderState.FILLED, Decimal(1)), (order.current_state, order.executed_amount_base))
        self.assertEqual([CREATED, FILLED, "BuyOrderCompletedEvent"], self.event_names)
        self.assertEqual(1, len(self.cancels()))

    async def test_so_does_one_whose_cancel_was_accepted_before_it_filled(self):
        order = await self.place()
        order_id, send_cancel = order.client_order_id, self.connector._send_cancel
        self.stand_in.dialect.only_accepts_cancels_of.add(order_id)

        async def fill_after_the_answer(asked_for):
            is_accepted = await send_cancel(asked_for)
            self.stand_in.fill(order_id, "1", "99", fee="0.1")
            return is_accepted

        self.patch(self.connector, "_send_cancel", fill_after_the_answer)
        self.assertIsNone(await self.cancel(order))
        self.assertEqual([CREATED, FILLED, "BuyOrderCompletedEvent"], self.event_names)
        self.assertEqual((OrderState.FILLED, frozenset()), (order.current_state, self.connector.accepted_cancellations))

    async def test_a_cancel_whose_answer_is_lost_is_no_success_and_the_next_pass_decides(self):
        self.patch(CONSTANTS, "CANCEL_REQUEST_TIMEOUT", 0.5)
        for is_closed in (True, False):
            with self.subTest(is_closed=is_closed):
                order = await self.place(amount="0.5")
                order_id = order.client_order_id
                self.stand_in.lose_next_answer(CANCEL_PATH, is_closed=is_closed)
                with self.assertLogs(self.connector.logger(), level="WARNING") as logs:
                    self.assertIsNone(await self.cancel(order))
                [line] = [record.getMessage() for record in logs.records]
                self.assertIn(f"Nobody can say whether the cancel of order {order_id} has worked", line)
                self.assertEqual(PlainDialect.CANCELED, self.state_on_exchange(order))
                self.assert_open(order)
                self.assertEqual(0, self.reads_of(order_id))
                self.assertEqual(frozenset(), self.connector.accepted_cancellations)
                self.assertEqual(1, self.cancels().count(order_id))
                await self.assert_next_pass_ends(order)

    async def test_no_answer_with_an_error_is_a_success_or_gets_out(self):
        """Also if the exchange has carried out the cancel. The next pass finds out."""
        refuse, dialect = self.stand_in.refuse_next, PlainDialect
        for name, set_up, is_carried_out in (
                ("500", lambda: refuse(CANCEL_PATH, 500, "INTERNAL", is_carried_out=True), True),
                ("503", lambda: refuse(CANCEL_PATH, 503, "BUSY"), False),
                ("429", lambda: refuse(CANCEL_PATH, 429, "TOO_MANY", retry_after="60"), False),
                ("key refused", lambda: refuse(CANCEL_PATH, *dialect.BAD_SIGNATURE), False),
                ("not in the list", lambda: refuse(CANCEL_PATH, 400, "ANY"), False),
                ("good status, but no answer to a cancel", lambda: refuse(CANCEL_PATH, 200, "OK"), False),
                ("half an answer", lambda: self.stand_in.cut_next_answer(CANCEL_PATH), True),
                ("of another order", lambda: self.stand_in.change_next_answer(CANCEL_PATH, client_order_id="O"), True)):
            with self.subTest(name):
                order = await self.place(amount="0.1")
                order_id = order.client_order_id
                before = order.to_json(), self.saved_orders(), dict(self.connector._holds), list(self.events)
                set_up()
                self.assertIs(False, await self.connector._place_cancel(order_id, order))
                self.assertEqual(
                    before, (order.to_json(), self.saved_orders(), dict(self.connector._holds), self.events))
                self.assertEqual((0, frozenset()), (self.reads_of(order_id), self.connector.accepted_cancellations))
                self.assertEqual(is_carried_out, self.state_on_exchange(order) == PlainDialect.CANCELED)
                self.assertFalse(self.connector._has_to_wait)  # that is only for reads
                if is_carried_out:
                    await self.assert_next_pass_ends(order)
                else:
                    self.assertTrue(await self.read())
                    self.assert_open(order)
                    if name == "key refused":
                        self.assertEqual(order_id, await self.cancel(order))

    async def test_four_timeouts_in_a_row_leave_the_order_tracked(self):
        """The base class would call the order lost after the fourth one."""
        self.patch(CONSTANTS, "CANCEL_REQUEST_TIMEOUT", 1.0)  # each request has to arrive, or its fault hits the last cancel
        self.assertLess(self.connector._order_tracker.lost_order_count_limit, 4)
        order = await self.place()
        for _ in range(4):
            self.stand_in.drop_next_request(CANCEL_PATH)
            self.assertIsNone(await self.cancel(order))
            self.assert_open(order)
        self.assertEqual([CREATED], self.event_names)
        self.assertTrue(await self.read())
        self.assert_open(order)
        self.patch(CONSTANTS, "CANCEL_REQUEST_TIMEOUT", 15.0)
        self.assertEqual(order.client_order_id, await self.cancel(order))

    async def test_an_accepted_cancel_is_noted_and_is_no_success_as_long_as_the_exchange_shows_the_order_open(self):
        order, other = await self.place(amount="0.5"), await self.place(amount="0.5")
        order_id = order.client_order_id
        self.stand_in.dialect.only_accepts_cancels_of.add(order_id)
        for _ in range(2):
            self.assertIsNone(await self.cancel(order))
            self.assert_open(order)
            accepted = self.connector.accepted_cancellations
            self.assertIsInstance(accepted, frozenset)
            self.assertEqual({order_id}, accepted)
        self.assertNotIn(CANCELLED, self.event_names)
        self.assertTrue(await self.read())
        self.assert_open(order)
        self.stand_in.end_order(order_id, PlainDialect.CANCELED)
        await self.assert_next_pass_ends(order)
        self.assertEqual(frozenset(), self.connector.accepted_cancellations)
        self.assert_open(other)

    async def test_after_an_accepted_cancel_the_order_goes_on_until_it_can_be_read(self):
        def hide(order_id):
            self.stand_in.hide_order(order_id)

        for name, set_up in (
                ("an error", lambda _: self.stand_in.refuse_next(ORDER_PATH, 500, "INTERNAL")),
                ("too many requests", lambda _: self.stand_in.refuse_next(ORDER_PATH, 429, "TOO_MANY")),
                ("a word that is not known", lambda _: self.stand_in.change_next_answer(ORDER_PATH, state="a new word")),
                ("not shown", hide)):
            with self.subTest(name):
                order = await self.place(amount="0.1")
                order_id = order.client_order_id
                set_up(order_id)
                self.assertIsNone(await self.cancel(order))
                self.assertEqual((1, PlainDialect.CANCELED), (self.reads_of(order_id), self.state_on_exchange(order)))
                self.assert_open(order)
                self.assertEqual({order_id}, self.connector.accepted_cancellations)
                self.stand_in.hide_order(order_id, seconds=0)
                await self.assert_next_pass_ends(order)

    async def test_an_order_of_unknown_outcome_is_cancelled_by_its_client_order_id(self):
        order = await self.place_with_unknown_outcome()
        order_id = order.client_order_id
        self.stand_in.fill(order_id, "0.4", "99", fee="0.1")
        self.assertEqual(order_id, await self.cancel(order))
        self.assertEqual(
            (OrderState.CANCELED, Decimal("0.4"), self.stand_in.orders[order_id].exchange_order_id),
            (order.current_state, order.executed_amount_base, order.exchange_order_id))
        self.assertEqual([], [request for request in self.stand_in.requests
                              if UNKNOWN in request.target or UNKNOWN.encode() in request.body])

    async def test_the_cancel_of_an_order_that_never_arrived_ends_nothing(self):
        """The exchange says that it does not have the order, to the cancel and to the question. That is no end by itself."""
        self.stand_in.refuse_next(PlainDialect.PLACE_PATH, 503, "BUSY")
        order = await self.place()
        for _ in range(5):
            self.assertIsNone(await self.cancel(order))
            self.assert_open(order)
        self.assertEqual(5, len(self.cancels()))
        self.assertEqual((frozenset(), {}), (self.connector.accepted_cancellations, self.connector._misses))
        await self.connector._update_balances()
        self.assertEqual([order.client_order_id], list(self.connector._holds))

    async def test_a_cancel_before_the_placing_is_answered_waits_for_nothing(self):
        may_arrive = self.hold_the_answers()
        order_id = self.start_order()
        await self.until(lambda: self.answered)
        order = self.connector.in_flight_orders[order_id]
        self.assertIsNone(await asyncio.wait_for(self.cancel(order), timeout=5))
        self.assertEqual((OrderState.PENDING_CREATE, []), (order.current_state, self.events))
        self.assertEqual({order_id}, self.connector.accepted_cancellations)
        may_arrive.set()
        await self.outcome_of(order_id)
        await self.assert_next_pass_ends(order)
        self.assertEqual([CREATED, CANCELLED], self.event_names)

    async def test_only_the_end_of_its_own_task_gets_out_of_a_cancel(self):
        order = await self.place()
        self.stand_in.lose_next_answer(CANCEL_PATH)
        cancelling = asyncio.ensure_future(self.connector._place_cancel(order.client_order_id, order))
        await self.until(self.cancels)
        cancelling.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await cancelling
        self.assert_open(order)
        await self.assert_next_pass_ends(order)

    async def test_the_end_of_something_that_a_request_waits_for_does_not_get_out(self):
        """It ends with the same error as the task of the cancel would. But nobody has cancelled that one."""
        for name, is_accepted in (("_send_cancel", False), ("_request_order_snapshot", True)):
            with self.subTest(name):
                order = await self.place(amount="0.5")
                order_id = order.client_order_id
                with patch.object(self.connector, name, wait_for_what_is_cancelled):
                    self.assertIs(False, await self.connector._place_cancel(order_id, order))
                    self.assert_open(order)
                    self.assertEqual(
                        [CancellationResult(order_id, False, accepted=is_accepted)], await self.connector.cancel_all(10))
                self.assert_open(order)
                self.assertEqual(order_id, await self.cancel(order))

    async def test_an_order_that_a_pass_ends_first_is_a_success_without_another_question(self):
        order = await self.place()
        order_id = order.client_order_id
        async with self.connector._reconcile_lock:  # as during a pass
            cancelling = asyncio.ensure_future(self.cancel(order))
            await self.until(lambda: self.connector.accepted_cancellations)
            self.report(order_id)
            self.assertEqual(OrderState.CANCELED, order.current_state)
        self.assertEqual((order_id, 0), (await cancelling, self.reads_of(order_id)))

    async def test_a_cancel_is_sent_although_too_many_reads_were_refused(self):
        """The order was partly filled. For a while nobody may ask what has become of it, but the cancel does not wait."""
        order = await self.place()
        order_id = order.client_order_id
        self.stand_in.fill(order_id, "0.4", "99", fee="0.1")
        self.stand_in.refuse_next(ORDER_PATH, 429, "TOO_MANY", retry_after="60")
        self.assertFalse(await self.read())
        self.assertIsNone(await self.cancel(order))
        self.assertEqual(([order_id], 1), (self.cancels(), self.reads_of(order_id)))
        self.assertEqual(PlainDialect.CANCELED, self.state_on_exchange(order))
        self.assert_open(order)
        await self.assert_next_pass_ends(order)
        self.assertEqual(Decimal("0.4"), order.executed_amount_base)

    async def test_no_log_line_has_a_query_a_header_or_the_body_of_an_answer(self):
        order = await self.place()
        with self.assertLogs(level=1) as logs:
            for path in (CANCEL_PATH, CANCEL_PATH, ORDER_PATH):
                self.stand_in.refuse_next(path, 500, "INTERNAL")
                self.assertIsNone(await self.cancel(order))
            # The last cancel but one was carried out, so this one is refused. But now the order itself can be read.
            self.assertEqual(order.client_order_id, await self.cancel(order))
        text = "\n".join(logs.output)
        self.assertIn("HTTP 500, code INTERNAL", text)
        for secret in self.stand_in.secrets():
            self.assertNotIn(secret, text)

    async def test_what_the_base_class_says_about_cancels(self):
        self.assertIs(True, self.connector.is_cancel_request_in_exchange_synchronous)
        for error in (PolledRefusalError(*PlainDialect.NOT_FOUND, "made up"), TimeoutError()):
            self.assertIs(False, self.connector._is_order_not_found_during_cancelation_error(error))


class TestRefusedOrderRequests(CancellingTestCase):
    async def test_a_placing_status_blocks_sends_before_the_body_arrives_even_if_a_cancel_succeeds(self):
        existing = await self.place()
        self.stand_in.refuse_next(CANCEL_PATH, 401, "DENIED")
        self.patch(CONSTANTS, "PLACE_ORDER_TIMEOUT", 1.5)
        self.stand_in.refuse_next(PlainDialect.PLACE_PATH, 403, "DENIED", is_carried_out=True, has_body=False)
        with self.assertLogs(self.connector.logger(), level="ERROR") as logs:
            placing = self.start_order()
            await self.until(lambda: not self.connector.status_dict["account_balance"], seconds=5)
            self.assertIs(OrderState.PENDING_CREATE, self.connector.in_flight_orders[placing].current_state)
        [line] = logs.output
        for part in ("HTTP 403", "key", "permission", "No new order", "balances"):
            self.assertIn(part, line)
        for secret in self.stand_in.secrets():
            self.assertNotIn(secret, line)
        self.assertIs(OrderState.FAILED, (await self.place()).current_state)
        self.assertIsNone(await self.cancel(existing))
        self.assertEqual(existing.client_order_id, await self.cancel(existing))
        self.assertIs(OrderState.FAILED, (await self.place()).current_state)
        order = await self.outcome_of(placing)
        self.assert_open(order)
        self.assertEqual(UNKNOWN, order.exchange_order_id)
        self.assertEqual(2, len(self.sent_orders()))
        await self.connector._update_balances()
        self.assertIs(OrderState.OPEN, (await self.place()).current_state)
        self.assertTrue(await self.read())
        self.assertEqual(self.stand_in.orders[placing].exchange_order_id, order.exchange_order_id)
        self.assertEqual(1, len(self.sent_orders(placing)))

    async def test_refusal_headers_stop_placing_even_if_the_error_body_breaks_off(self):
        self.stand_in.refuse_next(PlainDialect.PLACE_PATH, 403, "DENIED", is_broken_off=True, is_carried_out=True)
        order = await self.place()
        self.assert_open(order)
        self.assertEqual(UNKNOWN, order.exchange_order_id)
        self.assertIs(OrderState.FAILED, (await self.place()).current_state)
        self.assertTrue(await self.read())
        self.stand_in.refuse_next(CANCEL_PATH, 401, "DENIED", is_broken_off=True)
        self.assertIsNone(await self.cancel(order))
        await self.connector._update_balances()
        self.assertIs(OrderState.FAILED, (await self.place()).current_state)
        self.assert_open(order)
        self.assertEqual(1, len(self.sent_orders()))
        self.assertEqual(order.client_order_id, await self.cancel(order))
        self.assertIs(OrderState.OPEN, (await self.place()).current_state)
        self.assertEqual(2, len(self.sent_orders()))

    async def test_after_a_refused_cancel_the_strategy_still_looks_after_the_other_orders(self):
        await self.connector.start_network()
        await self.one_status_pass()
        await self.until(lambda: self.connector.ready)
        first, second = await self.place(amount="0.5"), await self.place(amount="0.5")
        self.stand_in.refuse_next(CANCEL_PATH, 403, "DENIED")
        self.assertIsNone(await self.cancel(first))
        self.stand_in.fill(first.client_order_id, "0.5", "99", fee="0.1")
        await self.one_status_pass()
        await self.until(lambda: first.current_state is OrderState.FILLED and not self.connector.is_balance_settling)
        self.assert_open(second)
        refused = {name for name, is_good in self.connector.status_dict.items() if not is_good}
        self.assertEqual({"new_orders_allowed (the exchange has refused a cancel)"}, refused)
        self.assertTrue(self.connector.ready)  # otherwise no controller would cancel the second order
        self.assertIs(OrderState.FAILED, (await self.place(amount="0.1")).current_state)
        self.assertEqual(second.client_order_id, await self.cancel(second))
        self.assertTrue(all(self.connector.status_dict.values()))
        self.assertIs(OrderState.OPEN, (await self.place(amount="0.1")).current_state)

    async def test_a_cancel_refused_at_the_start_of_the_bot_is_not_forgotten_by_the_start_of_the_network(self):
        order_id = (await self.place(amount="0.5")).client_order_id
        self.restore()
        self.stand_in.refuse_next(CANCEL_PATH, 403, "DENIED")
        await self.connector.cancel_all(10)  # as TradingCore does with restored orders, before the clock runs
        await self.connector.start_network()
        await self.one_status_pass()
        await self.until(lambda: self.connector.ready)
        self.assertIn(order_id, self.connector.in_flight_orders)
        self.assertIs(OrderState.FAILED, (await self.place(amount="0.1")).current_state)
        self.assertEqual(1, len(self.sent_orders()))

    async def test_only_an_accepted_cancel_or_a_new_start_of_the_bot_allows_placing_after_a_refused_cancel(self):
        order = await self.place()
        order_id = order.client_order_id
        self.stand_in.dialect.only_accepts_cancels_of.add(order_id)
        waiting, release = self.hold_the_rate_limit()
        queued = self.start_order()
        await self.until(lambda: waiting)
        with self.assertLogs(self.connector.logger(), level="ERROR") as logs:
            for status in (401, 403):
                self.stand_in.refuse_next(CANCEL_PATH, status, "DENIED")
                self.assertIsNone(await self.cancel(order))
                self.assert_open(order)
        [line] = logs.output
        for part in ("HTTP 401", "No new order", "key", "permission", "cancel"):
            self.assertIn(part, line)
        for secret in self.stand_in.secrets():
            self.assertNotIn(secret, line)
        await self.connector._update_balances()
        self.assertTrue(await self.read())
        self.stand_in.refuse_next(CANCEL_PATH, *PlainDialect.NOT_FOUND)
        self.assertIsNone(await self.cancel(order))
        self.assert_open(order)
        release.set()
        self.assertIs(OrderState.FAILED, (await self.outcome_of(queued)).current_state)
        self.assertEqual("OrderNotSentError", self.events[-1].error_type)
        self.assertIs(OrderState.FAILED, (await self.place()).current_state)
        self.assertEqual(1, len(self.sent_orders()))
        self.assertIsNone(await self.cancel(order))
        self.assertEqual({order_id}, self.connector.accepted_cancellations)
        self.assert_open(order)
        self.assertIs(OrderState.OPEN, (await self.place()).current_state)
        self.stand_in.refuse_next(CANCEL_PATH, 403, "DENIED")
        self.assertIsNone(await self.cancel(order))
        self.assertIs(OrderState.FAILED, (await self.place()).current_state)
        await self.connector.start_network()
        self.assertIs(OrderState.FAILED, (await self.place()).current_state)
        await self.restart()
        self.assertIs(OrderState.OPEN, (await self.place()).current_state)
        self.assertEqual((3, [order_id] * 5), (len(self.sent_orders()), self.cancels()))

    async def test_a_placing_refusal_blocks_even_an_order_waiting_for_its_turn_until_a_new_balance(self):
        for status in (401, 403):
            with self.subTest(status=status):
                first_wait, allow_first = self.hold_the_rate_limit()
                self.stand_in.refuse_next(PlainDialect.PLACE_PATH, status, "DENIED", is_carried_out=True)
                first = self.start_order(amount="0.1")
                await self.until(lambda: first_wait)
                waiting, release = self.hold_the_rate_limit()
                queued = self.start_order(amount="0.1")
                await self.until(lambda: waiting)
                allow_first.set()
                order = await self.outcome_of(first)
                self.assertEqual(UNKNOWN, order.exchange_order_id)
                self.assert_open(order)
                release.set()
                self.assertIs(OrderState.FAILED, (await self.outcome_of(queued)).current_state)
                self.assertEqual("OrderNotSentError", self.events[-1].error_type)
                self.assertEqual([], self.sent_orders(queued))
                self.assertIs(OrderState.FAILED, (await self.place(amount="0.1")).current_state)
                self.assertEqual(1, len(self.sent_orders(first)))
                await self.connector._update_balances()
                self.assertIs(OrderState.OPEN, (await self.place(amount="0.1")).current_state)


class TestAnExchangeThatNeedsItsOwnId(CancellingTestCase):
    CONNECTOR = PlainExchangeThatCannotSayNotFound

    async def test_without_that_id_nothing_is_sent_and_nothing_waits_for_it(self):
        self.assertFalse(self.connector.CAN_CANCEL_BY_CLIENT_ORDER_ID)
        unknown = await self.place_with_unknown_outcome(amount="0.5")
        may_arrive = self.hold_the_answers()
        pending_id = self.start_order(amount="0.5")
        await self.until(lambda: self.answered)
        pending = self.connector.in_flight_orders[pending_id]
        for order, exchange_order_id in ((unknown, UNKNOWN), (pending, None)):
            self.assertEqual(exchange_order_id, order.exchange_order_id)
            self.assertIsNone(await asyncio.wait_for(self.cancel(order), timeout=5))
            self.assertIs(order, self.connector.in_flight_orders[order.client_order_id])
        self.assertEqual(([], 0), (self.cancels(), self.reads_of()))
        may_arrive.set()
        await self.outcome_of(pending_id)
        self.assertTrue(await self.read())
        for order in (unknown, pending):
            self.assertEqual(order.client_order_id, await self.cancel(order))
        self.assertEqual([unknown.client_order_id, pending_id], self.cancels())

    async def test_the_pass_of_cancel_all_finds_each_id_and_uses_it_in_the_same_call(self):
        first, second, ended, hidden = [await self.place_with_unknown_outcome(amount="0.5") for _ in range(4)]
        self.stand_in.fill(ended.client_order_id, "0.5", "99", fee="0.1")
        self.stand_in.hide_order(hidden.client_order_id)
        self.stand_in.dialect.only_accepts_cancels_of.add(second.client_order_id)
        waiting, release = self.hold_the_rate_limit(CANCEL_PATH)
        cancelling = asyncio.create_task(self.connector.cancel_all(10))
        await self.until(lambda: len(waiting) == 2)
        self.assertEqual(([], 4), (self.cancels(), self.reads_of()))
        for order in (first, second):
            self.assertEqual(self.stand_in.orders[order.client_order_id].exchange_order_id, order.exchange_order_id)
            self.assert_open(order)
        release.set()
        self.assertEqual([
            CancellationResult(first.client_order_id, True),
            CancellationResult(second.client_order_id, False, accepted=True),
            CancellationResult(ended.client_order_id, False),
            CancellationResult(hidden.client_order_id, False)], await cancelling)
        self.assertCountEqual([first.client_order_id, second.client_order_id], self.cancels())
        self.assertIs(OrderState.FILLED, ended.current_state)
        self.assert_open(second)
        self.assert_open(hidden)
        self.assertEqual(UNKNOWN, hidden.exchange_order_id)
        self.assertEqual(4, len(self.sent_orders()))

    async def test_a_cancel_with_the_new_id_shares_the_original_deadline(self):
        order = await self.place_with_unknown_outcome()
        waiting, release = self.hold_the_rate_limit(CANCEL_PATH)
        results = await asyncio.wait_for(self.connector.cancel_all(0.5), timeout=5)
        self.assertEqual([CancellationResult(order.client_order_id, False)], results)
        self.assertEqual([CANCEL_PATH], waiting)
        self.assertTrue(self.connector._poll_notifier.is_set())
        self.assert_open(order)
        release.set()
        self.assertEqual([CancellationResult(order.client_order_id, True)], await self.connector.cancel_all(10))
        self.assertEqual([order.client_order_id], self.cancels())


class TestCancelAll(CancellingTestCase):
    async def test_every_cancel_is_sent_first_and_then_one_pass_asks_for_the_orders(self):
        orders = [await self.place(amount="0.5") for _ in range(3)]
        order_ids = [order.client_order_id for order in orders]
        self.stand_in.fill(order_ids[1], "0.2", "99", fee="0.1")
        before = len(self.stand_in.requests)
        with self.assertNoLogs(self.connector.logger(), level="WARNING"):
            results = await self.connector.cancel_all(10)
        self.assertEqual([CancellationResult(order_id, True) for order_id in order_ids], results)
        self.assertEqual(
            [CANCEL_PATH] * 3 + [ORDER_PATH] * 3, [request.path for request in self.stand_in.requests[before:]])
        self.assertEqual((sorted(order_ids), [1] * 3), (sorted(self.cancels()), [self.reads_of(each) for each in order_ids]))
        self.assertEqual([OrderState.CANCELED] * 3, [order.current_state for order in orders])
        self.assertEqual(Decimal("0.2"), orders[1].executed_amount_base)

    async def test_no_order_is_reported_as_cancelled_that_the_exchange_does_not_call_so(self):
        cancelled, still_open, filled = [await self.place(amount="0.5") for _ in range(3)]
        self.stand_in.dialect.only_accepts_cancels_of.add(still_open.client_order_id)
        self.stand_in.fill(filled.client_order_id, "0.5", "99", fee="0.1")
        results = await self.connector.cancel_all(10)
        self.assertEqual([
            CancellationResult(cancelled.client_order_id, True),
            CancellationResult(still_open.client_order_id, False, accepted=True),
            CancellationResult(filled.client_order_id, False)], results)
        for result in results:
            self.assertEqual(result.success, self.stand_in.orders[result.order_id].state == PlainDialect.CANCELED)
        self.assertEqual(
            [OrderState.CANCELED, OrderState.OPEN, OrderState.FILLED],
            [order.current_state for order in (cancelled, still_open, filled)])
        self.assertEqual(Decimal("0.5"), filled.executed_amount_base)
        self.assert_open(still_open)

    async def test_without_an_answer_to_the_cancel_the_pass_decides(self):
        self.patch(CONSTANTS, "CANCEL_REQUEST_TIMEOUT", 0.5)
        for is_carried_out, state in ((True, OrderState.CANCELED), (False, OrderState.OPEN)):
            with self.subTest(is_carried_out=is_carried_out):
                order = await self.place(amount="0.5")
                fault = self.stand_in.lose_next_answer if is_carried_out else self.stand_in.drop_next_request
                fault(CANCEL_PATH)
                self.assertEqual(
                    [CancellationResult(order.client_order_id, is_carried_out)], await self.connector.cancel_all(10))
                self.assertEqual((state, 1), (order.current_state, self.reads_of(order.client_order_id)))

    async def test_an_order_that_the_pass_cannot_read_is_no_success_although_it_is_cancelled(self):
        order, other = await self.place(amount="0.5"), await self.place(amount="0.5")
        self.stand_in.refuse_next(ORDER_PATH, 500, "INTERNAL")
        self.assertEqual([
            CancellationResult(order.client_order_id, False, accepted=True),
            CancellationResult(other.client_order_id, True)], await self.connector.cancel_all(10))
        self.assertEqual(PlainDialect.CANCELED, self.state_on_exchange(order))
        self.assert_open(order)
        await self.assert_next_pass_ends(order)

    async def test_an_answer_from_before_the_cancel_does_not_count(self):
        """A pass is under way and has read the order as open. The one of cancel_all comes after it."""
        order, request, waiting, may_go_on = await self.place(), self.connector._request_order_snapshot, [], asyncio.Event()

        async def hold_the_first_answer(asked_for):
            snapshot = await request(asked_for)
            if not waiting:
                waiting.append(snapshot)
                await may_go_on.wait()
            return snapshot

        self.patch(self.connector, "_request_order_snapshot", hold_the_first_answer)
        passing = asyncio.ensure_future(self.connector._update_order_status())
        await self.until(lambda: waiting)
        cancelling = asyncio.ensure_future(self.connector.cancel_all(10))
        await self.until(lambda: self.connector.accepted_cancellations)
        self.assertEqual(1, self.reads_of())
        may_go_on.set()
        self.assertEqual([CancellationResult(order.client_order_id, True)], await cancelling)
        await passing
        self.assertEqual(2, self.reads_of())

    async def test_it_keeps_its_time_limit_and_then_asks_for_the_next_pass(self):
        order = await self.place()
        self.stand_in.drop_next_request(CANCEL_PATH)
        self.assertFalse(self.connector._poll_notifier.is_set())
        with self.assertLogs(self.connector.logger(), level="WARNING") as logs:
            results = await asyncio.wait_for(self.connector.cancel_all(0.3), timeout=5)
        self.assertEqual([CancellationResult(order.client_order_id, False)], results)
        self.assertIn("0.3 seconds were not enough", "\n".join(logs.output))
        self.assertTrue(self.connector._poll_notifier.is_set())
        self.assert_open(order)

    async def test_after_a_pass_that_runs_out_of_time_the_balances_are_settling_until_the_next_complete_pass(self):
        order = await self.place()
        await self.connector._status_polling_loop_fetch_updates()
        self.assertFalse(self.connector.is_balance_settling)
        self.stand_in.drop_next_request(ORDER_PATH)
        self.assertEqual(
            [CancellationResult(order.client_order_id, False, accepted=True)], await self.connector.cancel_all(1))
        self.assertTrue(self.connector.is_balance_settling)
        self.assert_open(order)
        await self.connector._status_polling_loop_fetch_updates()
        self.assertEqual((OrderState.CANCELED, False), (order.current_state, self.connector.is_balance_settling))

    async def test_one_cancel_that_fails_in_an_odd_way_stops_no_other_one(self):
        """What it waits for is cancelled. See the same test for a single cancel."""
        order, other = await self.place(amount="0.5"), await self.place(amount="0.5")
        send_cancel = self.connector._send_cancel

        async def send(asked_for):
            return await (wait_for_what_is_cancelled if asked_for is order else send_cancel)(asked_for)

        self.patch(self.connector, "_send_cancel", send)
        self.assertEqual([
            CancellationResult(order.client_order_id, False),
            CancellationResult(other.client_order_id, True)], await self.connector.cancel_all(10))
        self.assert_open(order)

    async def test_an_order_of_which_only_the_last_step_is_open_is_cancelled_too(self):
        """InFlightOrder.is_done is true of it already, because it compares with nine digits only."""
        order = await self.place()
        order_id = order.client_order_id
        self.stand_in.fill(order_id, "0.9999999999", "99", fee="0.1")
        self.assertTrue(await self.read())
        self.assertEqual((OrderState.PARTIALLY_FILLED, True), (order.current_state, order.is_done))
        self.assertEqual([CancellationResult(order_id, True)], await self.connector.cancel_all(10))
        self.assertEqual(([order_id], OrderState.CANCELED), (self.cancels(), order.current_state))

    async def test_without_an_open_order_nothing_is_asked(self):
        order = await self.place()
        await self.cancel(order)
        before = len(self.stand_in.requests)
        self.assertEqual([], await self.connector.cancel_all(10))
        self.assertEqual(before, len(self.stand_in.requests))

    async def test_after_a_restart_the_sound_orders_next_to_a_damaged_one_are_cancelled_and_that_one_is_not(self):
        """The exchange order id of one of them is not known. It is cancelled and asked for by its client order id."""
        wrong_id, good_id = [(await self.place(amount="0.5")).client_order_id for _ in range(2)]
        unknown_id = (await self.place_with_unknown_outcome(amount="0.5")).client_order_id
        saved = self.saved_orders()
        wrong = {**saved[wrong_id], "amount": "0.4"}
        await self.restart_with({**saved, wrong_id: wrong})
        self.assertEqual([wrong_id], list(self.connector._damaged_orders))
        unknown = self.connector.in_flight_orders[unknown_id]
        self.assertEqual(UNKNOWN, unknown.exchange_order_id)
        self.assertCountEqual(
            [CancellationResult(good_id, True), CancellationResult(unknown_id, True)], await self.connector.cancel_all(10))
        self.assertCountEqual([good_id, unknown_id], self.cancels())
        self.assertEqual([1, 1, 0], [self.reads_of(order_id) for order_id in (good_id, unknown_id, wrong_id)])
        self.assertEqual(
            (OrderState.CANCELED, self.stand_in.orders[unknown_id].exchange_order_id),
            (unknown.current_state, unknown.exchange_order_id))
        self.assertEqual(PlainDialect.OPEN, self.stand_in.orders[wrong_id].state)
        self.assertEqual({}, self.connector.in_flight_orders)
        self.assertTrue(self.connector._commit_tracking_states())
        self.assertEqual({wrong_id: wrong}, self.saved_orders())
