"""Cancelling, and the list of the open orders.

The answer to a cancel confirms only that the request has arrived. Whether the order is cancelled is what the look at it says,
and as long as nobody can say it, the order is open.
"""

import asyncio
import math
import time
from decimal import Decimal
from test.hummingbot.connector.exchange.crypto_com.crypto_com_dialect import (
    CryptoComDialect,
    CryptoComOrdersTestCase,
    spot_instrument,
)
from typing import Any, Callable, List
from unittest.mock import patch

from hummingbot.connector.exchange.crypto_com import crypto_com_constants as CONSTANTS
from hummingbot.connector.utilities.polled_exchange import polled_constants
from hummingbot.connector.utilities.polled_exchange.polled_errors import (
    PolledAnswerIncompleteError,
    PolledAuthError,
    PolledRefusalError,
)
from hummingbot.core.api_throttler.data_types import RateLimit
from hummingbot.core.data_type.cancellation_result import CancellationResult
from hummingbot.core.data_type.common import OrderType, TradeType
from hummingbot.core.data_type.in_flight_order import InFlightOrder, OrderState

PLACE_PATH, ORDER_PATH = CryptoComDialect.PLACE_PATH, CryptoComDialect.ORDER_PATH
CANCEL_PATH, OPEN_ORDERS_PATH = CryptoComDialect.CANCEL_PATH, CryptoComDialect.OPEN_ORDERS_PATH
BALANCES_PATH = CryptoComDialect.BALANCES_PATH
UNKNOWN = polled_constants.UNKNOWN_EXCHANGE_ORDER_ID
CREATED, FILLED, CANCELLED = "BuyOrderCreatedEvent", "OrderFilledEvent", "OrderCancelledEvent"
COMPLETED = "BuyOrderCompletedEvent"


class CancellingTestCase(CryptoComOrdersTestCase):
    def ids_in(self, path: str) -> List[str]:
        """The client order id of each request for this method that came."""
        return [parameters["client_oid"] for parameters in self.parameters_of(path)]

    def events_of(self, order: InFlightOrder) -> List[str]:
        return [type(event).__name__ for event in self.events if event.order_id == order.client_order_id]

    def state_on_exchange(self, order: InFlightOrder) -> str:
        return self.stand_in.orders[order.client_order_id].state

    def assert_open(self, order: InFlightOrder, state: OrderState = OrderState.OPEN):
        self.assertIs(state, order.current_state)
        self.assertIs(order, self.connector.in_flight_orders.get(order.client_order_id))
        self.assertIn(order.client_order_id, self.saved_orders())
        self.assertNotIn(CANCELLED, self.events_of(order))

    async def assert_next_pass_ends(self, order: InFlightOrder, state: OrderState = OrderState.CANCELED):
        self.assertTrue(await self.read())
        self.assertIs(state, order.current_state)
        self.assertNotIn(order.client_order_id, self.connector.in_flight_orders)

    async def place_with_unknown_outcome(self, **kwargs) -> InFlightOrder:
        """The exchange has the order, and the connector gets an error."""
        self.stand_in.refuse_next(PLACE_PATH, 503, "50001", is_carried_out=True)
        order = await self.place_order(**kwargs)
        self.assertEqual((UNKNOWN, OrderState.OPEN), (order.exchange_order_id, order.current_state))
        return order


class TestCancelling(CancellingTestCase):
    async def test_a_cancel_is_one_signed_post_with_the_client_order_id_and_then_a_look_at_the_order(self):
        order = await self.place_order()
        self.stand_in.requests.clear()
        self.assertTrue(await self.cancel(order))
        self.assertEqual(
            [("POST", CANCEL_PATH), ("POST", ORDER_PATH)],
            [(request.method, request.path) for request in self.stand_in.requests])
        self.assertTrue(self.dialect.is_signed(self.stand_in.requests[0]))
        self.assertEqual([{"client_oid": order.client_order_id}], self.parameters_of(CANCEL_PATH))
        self.assertEqual((OrderState.CANCELED, [CREATED, CANCELLED]), (order.current_state, self.event_names))
        self.assertEqual(({}, frozenset()), (self.connector.in_flight_orders, self.connector.accepted_cancellations))

    async def test_what_has_filled_before_the_cancel_is_booked_before_the_end(self):
        order = await self.place_order()
        self.stand_in.fill(order.client_order_id, "0.4", 98, "0.1")
        self.assertTrue(await self.cancel(order))
        self.assertEqual((OrderState.CANCELED, [CREATED, FILLED, CANCELLED]), (order.current_state, self.event_names))
        fill, = self.fills
        self.assertEqual((Decimal("0.4"), Decimal(98)), (fill.amount, fill.price))
        self.assertEqual([("USD", Decimal("0.1"))], [(fee.token, fee.amount) for fee in fill.trade_fee.flat_fees])

    async def test_an_order_whose_exchange_order_id_is_unknown_is_cancelled_by_its_client_order_id(self):
        order = await self.place_with_unknown_outcome()
        order_id = order.client_order_id
        self.stand_in.fill(order_id, "0.4", 99, "0.1")
        self.assertTrue(await self.cancel(order))
        self.assertEqual([{"client_oid": order_id}], self.parameters_of(CANCEL_PATH))
        self.assertEqual(
            (OrderState.CANCELED, Decimal("0.4"), self.stand_in.orders[order_id].exchange_order_id),
            (order.current_state, order.executed_amount_base, order.exchange_order_id))
        self.assertEqual([], [request.path for request in self.stand_in.requests if UNKNOWN.encode() in request.body])
        self.assert_only_these_were_sent(order_id)

    async def test_a_cancel_whose_answer_is_lost_is_no_success_and_the_next_pass_decides(self):
        self.patch(polled_constants, "CANCEL_REQUEST_TIMEOUT", 0.5)
        lose, orders = self.stand_in.lose_next_answer, []
        for name, make_fault in (
            ("closed", lambda: lose(CANCEL_PATH, is_closed=True)), ("silent", lambda: lose(CANCEL_PATH)),
            ("headers only", lambda: lose(CANCEL_PATH, has_headers=True)),
            ("half of it", lambda: self.stand_in.cut_next_answer(CANCEL_PATH)),
        ):
            with self.subTest(name):
                order = await self.place_order(amount="0.1")
                orders.append(order.client_order_id)
                make_fault()
                with self.assertLogs(self.connector.logger(), level="WARNING") as logs:
                    self.assertFalse(await self.cancel(order))
                self.assertIn(
                    f"Nobody can say whether the cancel of order {order.client_order_id} has worked", "\n".join(logs.output))
                # The exchange has carried it out, but the connector does not know that.
                self.assertEqual("CANCELED", self.state_on_exchange(order))
                self.assert_open(order)
                self.assertNotIn(order.client_order_id, self.ids_in(ORDER_PATH))
                self.assertEqual(frozenset(), self.connector.accepted_cancellations)
                await self.assert_next_pass_ends(order)
                self.assertEqual([CREATED, CANCELLED], self.events_of(order))
        self.assertEqual(orders, self.ids_in(CANCEL_PATH))  # nobody has sent one of them twice
        self.assert_only_these_were_sent(*orders)

    async def test_no_error_is_a_success_whatever_it_says(self):
        for status, code in (
            (500, "50001"), (503, "50001"), (429, "42901"), (400, "42901"), (401, "40101"), (400, "40102"), (400, "212"),
            (408, "40801"), (200, "99999"),
            # These have the code or the status of an answer that says that there is nothing to cancel, but not both.
            (404, "40401"), (400, "40401"), (500, "40401"), (200, "316"), (400, "316"),
        ):
            for is_carried_out in (True, False):
                with self.subTest(status=status, code=code, is_carried_out=is_carried_out):
                    order = await self.place_order(amount="0.1")
                    if status == 401 and is_carried_out:
                        other = await self.place_order(amount="0.1")
                    before = order.to_json(), self.saved_orders()
                    self.stand_in.refuse_next(CANCEL_PATH, status, code, is_carried_out=is_carried_out)
                    self.assertFalse(await self.cancel(order))
                    self.assertEqual(before, (order.to_json(), self.saved_orders()))
                    self.assert_open(order)
                    self.assertNotIn(order.client_order_id, self.ids_in(ORDER_PATH))
                    self.assertEqual(frozenset(), self.connector.accepted_cancellations)
                    self.assertFalse(self.connector._has_to_wait)  # that is for the looks at the orders only
                    if is_carried_out:
                        await self.assert_next_pass_ends(order)
                        if status == 401:
                            self.assertTrue(await self.cancel(other))
                    else:
                        self.assertTrue(await self.read())
                        self.assert_open(order)
                        self.assertTrue(await self.cancel(order))
                    await self.connector._update_balances()  # what the order held is free for the next one

    async def test_a_confirmation_that_is_not_about_the_order_is_no_success(self):
        for result in (None, [], {}, "CANCELED", {"order_id": "7"}, {"client_oid": None}, {"client_oid": "another"}):
            with self.subTest(result=result):
                order = await self.place_order(amount="0.1")
                self.stand_in.change_next_answer(CANCEL_PATH, result=result)
                self.assertFalse(await self.cancel(order))
                self.assert_open(order)
                self.assertEqual(frozenset(), self.connector.accepted_cancellations)
                await self.assert_next_pass_ends(order)

    async def test_a_confirmation_with_another_exchange_order_id_is_not_an_accepted_cancel(self):
        """The order stays active, so only this answer could say that its cancel was accepted."""
        other = await self.place_order(amount="0.1")
        for named in (other.exchange_order_id, "7", 7, "abc", "", " 7", "7 ", True, UNKNOWN):
            with self.subTest(named=named):
                order = await self.place_order(amount="0.1")
                order_id = order.client_order_id
                self.dialect.only_accepts_cancels_of.add(order_id)
                self.stand_in.change_next_answer(CANCEL_PATH, result={"client_oid": order_id, "order_id": named})
                self.assertFalse(await self.cancel(order))
                self.assertEqual(frozenset(), self.connector.accepted_cancellations)
                self.assertNotIn(order_id, self.ids_in(ORDER_PATH))
                self.assertTrue(await self.read())
                self.assert_open(order)
        self.assertIs(OrderState.OPEN, other.current_state)

    async def test_nor_is_one_for_an_unknown_order_that_has_the_id_of_another_order_or_none_that_can_be_right(self):
        """There is no id yet to compare with. But the connector knows which ids belong to others, also to one that has ended."""
        other, ended = [await self.place_order(amount="0.1") for _ in range(2)]
        self.assertTrue(await self.cancel(ended))
        for named in (other.exchange_order_id, int(other.exchange_order_id), ended.exchange_order_id, "abc", "", " 7", True, UNKNOWN):
            with self.subTest(named=named):
                order = await self.place_with_unknown_outcome(amount="0.1")
                order_id = order.client_order_id
                self.dialect.only_accepts_cancels_of.add(order_id)
                self.stand_in.change_next_answer(CANCEL_PATH, result={"client_oid": order_id, "order_id": named})
                self.assertFalse(await self.cancel(order))
                self.assertEqual((frozenset(), UNKNOWN), (self.connector.accepted_cancellations, order.exchange_order_id))
                self.assertNotIn(order_id, self.ids_in(ORDER_PATH))
                self.assertTrue(await self.read())
                self.assert_open(order)
                self.assertEqual(self.stand_in.orders[order_id].exchange_order_id, order.exchange_order_id)
        self.assertEqual((OrderState.OPEN, OrderState.CANCELED), (other.current_state, ended.current_state))
        order = await self.place_with_unknown_outcome(amount="0.1")
        self.dialect.only_accepts_cancels_of.add(order.client_order_id)
        self.assertFalse(await self.cancel(order))  # this one gets its own id
        self.assertEqual({order.client_order_id}, self.connector.accepted_cancellations)

    async def test_a_confirmation_can_have_the_exchange_order_id_as_a_number_or_not_at_all(self):
        for change in (str, int, lambda exchange_order_id: None):
            order = await self.place_order(amount="0.1")
            order_id, named = order.client_order_id, change(order.exchange_order_id)
            with self.subTest(named=named):
                self.dialect.only_accepts_cancels_of.add(order_id)
                self.stand_in.change_next_answer(CANCEL_PATH, result={"client_oid": order_id, "order_id": named})
                self.assertFalse(await self.cancel(order))
                self.assertIn(order_id, self.connector.accepted_cancellations)
                self.assert_open(order)

    async def test_the_cancel_of_an_order_that_has_filled_meanwhile_books_the_fill(self):
        """What the exchange answers then is not documented. The first two lead to a look at once, the others to the next pass."""
        for answer, is_looked_at_once in (
            (CryptoComDialect.NO_ACTIVE_ORDER, True), (CryptoComDialect.NOT_FOUND, True), ((400, "212"), False),
            ((500, "50001"), False),
        ):
            with self.subTest(answer=answer):
                order = await self.place_order(amount="0.5")
                self.stand_in.fill(order.client_order_id, "0.5", 98, "0.1")
                self.stand_in.refuse_next(CANCEL_PATH, *answer)
                self.assertFalse(await self.cancel(order))
                if not is_looked_at_once:
                    self.assert_open(order)
                    await self.assert_next_pass_ends(order, OrderState.FILLED)
                self.assertEqual(
                    (OrderState.FILLED, [CREATED, FILLED, COMPLETED]), (order.current_state, self.events_of(order)))
                fill = self.fills[-1]
                self.assertEqual(
                    (order.client_order_id, Decimal("0.5"), Decimal(98)), (fill.order_id, fill.amount, fill.price))
                await self.connector._update_balances()

    async def test_so_does_one_that_was_confirmed_before_the_order_filled(self):
        order = await self.place_order()
        order_id, send_cancel = order.client_order_id, self.connector._send_cancel
        self.dialect.only_accepts_cancels_of.add(order_id)

        async def fill_after_the_answer(asked_for):
            is_accepted = await send_cancel(asked_for)
            self.stand_in.fill(order_id, "1", 99, "0.1")
            return is_accepted

        self.patch(self.connector, "_send_cancel", fill_after_the_answer)
        self.assertFalse(await self.cancel(order))
        self.assertEqual((OrderState.FILLED, [CREATED, FILLED, COMPLETED]), (order.current_state, self.event_names))
        self.assertEqual(frozenset(), self.connector.accepted_cancellations)

    async def test_a_confirmed_cancel_is_no_success_as_long_as_the_order_is_active(self):
        order = await self.place_order()
        order_id = order.client_order_id
        self.dialect.only_accepts_cancels_of.add(order_id)
        for _ in range(2):
            self.assertFalse(await self.cancel(order))
            self.assert_open(order)
            self.assertEqual({order_id}, self.connector.accepted_cancellations)
        self.stand_in.fill(order_id, "0.3", 99, "0.1")
        self.stand_in.end_order(order_id, CryptoComDialect.CANCELED)
        await self.assert_next_pass_ends(order)
        self.assertEqual([CREATED, FILLED, CANCELLED], self.event_names)
        self.assertEqual((Decimal("0.3"), frozenset()), (order.executed_amount_base, self.connector.accepted_cancellations))

    async def test_a_confirmed_cancel_is_no_success_as_long_as_the_order_cannot_be_read(self):
        for name, make_fault in (
            ("an error", lambda order: self.stand_in.refuse_next(ORDER_PATH, 500, "50001")),
            ("not shown", lambda order: self.stand_in.hide_order(order.client_order_id)),
            ("a word that is not known", lambda order: self.change_next_row(order, status="DONE")),
            ("no filled amount", lambda order: self.change_next_row(order, cumulative_quantity="abc")),
            ("too many requests", lambda order: self.stand_in.refuse_next(ORDER_PATH, 400, "42901")),
        ):
            with self.subTest(name):
                order = await self.place_order(amount="0.1")
                make_fault(order)
                self.assertFalse(await self.cancel(order))
                self.assertEqual("CANCELED", self.state_on_exchange(order))
                self.assert_open(order)
                self.assertEqual({order.client_order_id}, self.connector.accepted_cancellations)
                self.stand_in.hide_order(order.client_order_id, seconds=0)
                self.connector._no_orders_until = -math.inf  # as if the wait after too many requests was over
                await self.assert_next_pass_ends(order)

    async def test_a_partial_fill_then_a_cancel_that_times_out_and_then_one_that_works(self):
        order = await self.place_order()
        order_id = order.client_order_id
        self.stand_in.fill(order_id, "0.4", 99, "-0.1")
        self.assertTrue(await self.read())
        self.patch(polled_constants, "CANCEL_REQUEST_TIMEOUT", 0.5)
        self.stand_in.drop_next_request(CANCEL_PATH)
        self.assertFalse(await self.cancel(order))
        self.assert_open(order, OrderState.PARTIALLY_FILLED)
        self.stand_in.fill(order_id, "0.2", 98, "-0.05")
        self.patch(polled_constants, "CANCEL_REQUEST_TIMEOUT", 15.0)
        self.assertTrue(await self.cancel(order))
        self.assertTrue(await self.read())
        self.assertEqual([CREATED, FILLED, FILLED, CANCELLED], self.event_names)
        self.assertEqual(
            [(Decimal("0.4"), Decimal(99), Decimal("-0.1")), (Decimal("0.2"), Decimal(98), Decimal("-0.05"))],
            [(fill.amount, fill.price, fill.trade_fee.flat_fees[0].amount) for fill in self.fills])
        self.assertEqual([order_id] * 2, self.ids_in(CANCEL_PATH))
        self.assert_only_these_were_sent(order_id)

    async def test_a_cancel_is_sent_although_nobody_may_look_at_orders_for_a_while(self):
        """
        The exchange can say by the HTTP status or by the code alone that there were too many requests. The two go different
        ways in the connector. A partly filled order has to be cancelled right then.
        """
        self.patch(self.connector, "ORDER_POLL_INTERVAL", 60.0)  # so that no wait is over before the test says so
        orders = []
        for status, retry_after, shortest_wait in ((429, None, 20), (429, "200", 150), (400, None, 20)):
            with self.subTest(status=status, retry_after=retry_after):
                order = await self.place_order(amount="0.1")
                order_id = order.client_order_id
                orders.append(order_id)
                self.stand_in.fill(order_id, "0.04", 99, "0.01")
                self.stand_in.refuse_next(ORDER_PATH, status, "42901", retry_after=retry_after)
                self.assertFalse(await self.read())
                self.assertGreater(self.connector._no_orders_until - time.monotonic(), shortest_wait)
                self.assertFalse(await self.cancel(order))
                self.assertEqual("CANCELED", self.state_on_exchange(order))
                self.assert_open(order)
                self.assertEqual({order_id}, self.connector.accepted_cancellations)
                self.assertFalse(await self.read())
                self.assertEqual(1, self.ids_in(ORDER_PATH).count(order_id))
                self.assert_only_these_were_sent(*orders)
                self.connector._no_orders_until = -math.inf  # as if the wait was over
                await self.assert_next_pass_ends(order)
                self.assertEqual([CREATED, FILLED, CANCELLED], self.events_of(order))
                self.assertEqual(Decimal("0.04"), order.executed_amount_base)
                self.assertEqual(orders, self.ids_in(CANCEL_PATH))
                self.assert_only_these_were_sent(*orders)

    async def test_the_cancel_of_an_order_that_never_arrived_ends_nothing(self):
        """The exchange says that it does not have the order, to the cancel and to the look. That is no end by itself."""
        self.stand_in.drop_next_request(PLACE_PATH, is_closed=True)
        order = await self.place_order()
        for _ in range(5):
            self.assertFalse(await self.cancel(order))
            self.assert_open(order)
        order_id = order.client_order_id
        self.assertEqual(([order_id] * 5, [order_id] * 5), (self.ids_in(CANCEL_PATH), self.ids_in(ORDER_PATH)))
        self.assertEqual((frozenset(), {}), (self.connector.accepted_cancellations, self.connector._misses))
        await self.connector._update_balances()
        self.assertEqual(900 - 99 * (1 + self.TAKER_FEE), self.connector.get_available_balance("USD"))
        self.assert_only_these_were_sent(order_id)

    async def test_a_cancel_that_cannot_be_signed_is_not_sent_and_is_no_success(self):
        order = await self.place_order()
        secret_key = self.connector._auth._secret_key
        self.connector._auth._secret_key = ""
        self.assertFalse(await self.cancel(order))
        self.assertEqual([], self.parameters_of(CANCEL_PATH))
        self.assert_open(order)
        self.connector._auth._secret_key = secret_key
        self.assertTrue(await self.cancel(order))

    async def test_cancel_all_reports_only_what_the_exchange_calls_cancelled(self):
        cancelled, unknown = await self.place_order(amount="0.5"), await self.place_with_unknown_outcome(amount="0.5")
        still_active, filled = [await self.place_order(amount="0.5") for _ in range(2)]
        self.dialect.only_accepts_cancels_of.add(still_active.client_order_id)
        self.stand_in.fill(filled.client_order_id, "0.5", 99, "0.1")
        self.assertEqual([
            CancellationResult(cancelled.client_order_id, True), CancellationResult(unknown.client_order_id, True),
            CancellationResult(still_active.client_order_id, False, accepted=True),
            CancellationResult(filled.client_order_id, False),
        ], await self.connector.cancel_all(10))
        self.assertEqual(
            [OrderState.CANCELED, OrderState.CANCELED, OrderState.OPEN, OrderState.FILLED],
            [order.current_state for order in (cancelled, unknown, still_active, filled)])
        self.assertEqual(Decimal("0.5"), filled.executed_amount_base)
        self.assertEqual({still_active.client_order_id}, set(self.connector.in_flight_orders))

    async def test_no_log_line_about_a_cancel_has_a_key_an_account_or_a_signature(self):
        order = await self.place_order()
        with self.assertLogs(level="DEBUG") as logs:
            for status, code in ((500, "50001"), (401, "40101"), (400, "212"), CryptoComDialect.NO_ACTIVE_ORDER):
                self.stand_in.refuse_next(CANCEL_PATH, status, code)
                self.assertFalse(await self.cancel(order))
            self.stand_in.change_next_answer(CANCEL_PATH, result={"client_oid": self.dialect.account})
            self.assertFalse(await self.cancel(order))
        said = "\n".join([*logs.output, *map(repr, self.events)])
        self.assertIn("HTTP 500, code 50001: ERR_INTERNAL", said)
        self.assertEqual([], [secret for secret in self.stand_in.secrets() if secret in said])


class TestRefusedCredentials(CancellingTestCase):
    """HTTP 401 and 403 say by themselves that the exchange refuses the key, for each of the five signed methods."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.order = await self.place_order(amount="0.1")
        self.sent = [self.order.client_order_id]

    async def ask_for_the_balances(self):
        with self.assertRaises(PolledAuthError):
            await self.connector._update_balances()

    async def look_at_the_orders(self):
        self.assertFalse(await self.read())

    async def ask_for_the_open_orders(self):
        with self.assertRaises(PolledAnswerIncompleteError) as caught:
            await self.connector.open_order_ids_on_exchange(self.PAIR)
        self.assertIn("The exchange does not let this key read the account", str(caught.exception))

    async def cancel_the_order(self):
        self.assertFalse(await self.cancel(self.order))
        self.assertEqual(frozenset(), self.connector.accepted_cancellations)

    @property
    def may_orders_leave(self) -> bool:
        """A refused cancel has a place of its own in the status, because it must not keep the strategy waiting."""
        return self.connector.status_dict["account_balance"] and not self.connector._is_cancel_refused

    async def restore_cancel_permission(self):
        self.assertTrue(self.connector._is_cancel_refused)
        self.assertTrue(await self.cancel(self.order))
        self.assertFalse(self.connector._is_cancel_refused)
        self.order = await self.place_order(amount="0.1")
        self.sent.append(self.order.client_order_id)

    async def place_another_order(self):
        """That the key is refused says nothing about the order. So it is kept like each one of unknown outcome."""
        order = await self.place_order(amount="0.1")
        self.sent.append(order.client_order_id)
        self.assertEqual(UNKNOWN, order.exchange_order_id)
        self.assert_open(order)

    async def assert_stops_new_orders(self, status: int, code: str = "40101", **fault):
        for path, ask_for_it in (
            (BALANCES_PATH, self.ask_for_the_balances), (ORDER_PATH, self.look_at_the_orders),
            (OPEN_ORDERS_PATH, self.ask_for_the_open_orders), (CANCEL_PATH, self.cancel_the_order),
            (PLACE_PATH, self.place_another_order),
        ):
            with self.subTest(path=path, status=status, code=code, **fault):
                self.assertTrue(self.may_orders_leave)
                self.stand_in.refuse_next(path, status, code, **fault)
                await asyncio.wait_for(ask_for_it(), timeout=10)
                self.assertFalse(self.may_orders_leave)
                self.assert_open(self.order)
                refused = await self.place_order(amount="0.1")
                self.assertIs(OrderState.FAILED, refused.current_state)
                self.assertIn("The exchange refuses the key", self.events[-1].error_message)
                self.assert_only_these_were_sent(*self.sent)
                await self.connector._update_balances()
                if path == CANCEL_PATH:
                    await self.restore_cancel_permission()
        self.assertTrue(self.may_orders_leave)

    async def test_the_status_says_it_whatever_else_the_answer_has(self):
        """Made up: next to it a result, and a code that would end an order with another status, or that means success."""
        self.dialect.more_in_refusals = {"result": {}}
        for status in (401, 403):
            for code in ("40401", "213", "0"):
                await self.assert_stops_new_orders(status, code)

    async def test_the_status_says_it_if_the_body_breaks_off_or_never_comes(self):
        for status in (401, 403):
            for fault in (
                {"is_broken_off": True}, {"is_cut": True}, {"has_body": False}, {"has_body": False, "is_closed": True},
            ):
                await self.assert_stops_new_orders(status, **fault)

    async def test_no_other_status_and_no_public_method_says_it(self):
        """With another status only the code can say it, and a body that breaks off has none. A public method has no key."""
        for status, code in ((400, "40101"), (500, "40101")):
            with self.subTest(status=status):
                self.stand_in.refuse_next(OPEN_ORDERS_PATH, status, code, is_broken_off=True)
                with self.assertRaises(PolledAnswerIncompleteError) as caught:
                    await self.connector.open_order_ids_on_exchange(self.PAIR)
                self.assertIn("(ConnectionError)", str(caught.exception))
                self.assertTrue(self.connector.status_dict["account_balance"])
        for status in (401, 403):
            for code, name in (("40101", "UNAUTHORIZED"), ("40103", "IP_ILLEGAL")):
                with self.subTest(status=status, code=code):
                    self.stand_in.refuse_next(CryptoComDialect.INSTRUMENTS_PATH, status, code)
                    with self.assertRaises(PolledRefusalError) as caught:
                        await self.connector._update_trading_rules()
                    self.assertEqual(f"HTTP {status}, code {code}: {name}", str(caught.exception))
                    self.assertTrue(self.connector.status_dict["account_balance"])

    async def balances_that_arrive_after(self, ask_for_it):
        """The exchange answers the request for the balances at once, and well. That arrives only when ask_for_it is over."""
        request_balances, has_answered, may_arrive = self.connector._request_balances, asyncio.Event(), asyncio.Event()

        async def request_balances_and_wait():
            balances = await request_balances()
            has_answered.set()
            await may_arrive.wait()
            return balances

        with patch.object(self.connector, "_request_balances", request_balances_and_wait):
            asking = asyncio.ensure_future(self.connector._update_balances())
            try:
                await asyncio.wait_for(has_answered.wait(), timeout=10)
                await ask_for_it()
                self.assertEqual((False, False), (asking.done(), self.may_orders_leave))
            finally:  # otherwise nobody else could ask for the balances any more
                may_arrive.set()
                await asking

    async def test_balances_from_before_the_refusal_of_a_cancel_or_a_placing_do_not_take_it_back(self):
        """They are good, but say nothing about the key from then on. Only a request that is made after the refusal does."""
        self.patch(self.connector, "ORDER_POLL_INTERVAL", 60.0)  # the balances have half of it, however slow this computer is
        for path, ask_for_it in ((CANCEL_PATH, self.cancel_the_order), (PLACE_PATH, self.place_another_order)):
            for status in (401, 403):
                with self.subTest(path=path, status=status):
                    self.assertTrue(self.may_orders_leave)
                    self.stand_in.refuse_next(path, status, "40101")
                    await self.balances_that_arrive_after(ask_for_it)
                    self.assertTrue(self.connector._are_balances_good)
                    self.assertFalse(self.may_orders_leave)
                    self.assert_open(self.order)
                    refused = await self.place_order(amount="0.1")
                    self.assertIs(OrderState.FAILED, refused.current_state)
                    self.assertIn("The exchange refuses the key", self.events[-1].error_message)
                    self.assert_only_these_were_sent(*self.sent)
                    await self.connector._update_balances()
                    if path == CANCEL_PATH:
                        await self.restore_cancel_permission()
                    self.assertTrue(self.may_orders_leave)
                    self.sent.append((await self.place_order(amount="0.1")).client_order_id)
                    self.assert_only_these_were_sent(*self.sent)


class TestOpenOrders(CancellingTestCase):
    """The connector asks for the list and reads its rows. The shared base checks them, so the tests ask as a user of it does."""

    # Why there is no list. An error that nobody has thought of gives only its type there, so a test looks for one of these.
    LACKS_DATA = "(The answer of the exchange lacks the list of its data.)"
    LACKS_IDS = "(An order in the list has none of the two ids.)"
    LACKS_PAIR = "(An order in the list does not say its pair as it has to.)"

    async def refuse_and_ask(self, make_fault: Callable[[], Any], trading_pair: str = CancellingTestCase.PAIR) -> str:
        """The text of the one error that there is for a list that cannot be had. It says why."""
        make_fault()
        with self.assertRaises(PolledAnswerIncompleteError) as caught:
            await self.connector.open_order_ids_on_exchange(trading_pair)
        text = str(caught.exception)
        self.assertIn(f"The open orders of {trading_pair} could not be read completely (", text)
        self.assertEqual([], [secret for secret in self.stand_in.secrets() if secret in text])
        return text

    async def test_the_open_orders_of_a_pair_are_all_of_the_account_and_none_of_another_pair(self):
        order = await self.place_order()
        self.stand_in.fill(order.client_order_id, "0.4", 99, "0.1")
        unknown = await self.place_with_unknown_outcome(amount="0.5")
        ended = await self.place_order(amount="0.1")
        self.stand_in.end_order(ended.client_order_id, CryptoComDialect.CANCELED)
        other = await self.place_order(TradeType.BUY, "1", "4", OrderType.LIMIT, self.OTHER_PAIR)
        foreign = self.stand_in.place_order("of-somebody-else", self.SYMBOL, "SELL", "LIMIT", "105", "0.3")
        self.stand_in.requests.clear()
        for pair, expected in (
            (self.PAIR, [(order.client_order_id, True, Decimal("0.4")), (unknown.client_order_id, True, Decimal(0)),
                         (foreign.client_order_id, False, Decimal(0))]),
            (self.OTHER_PAIR, [(other.client_order_id, True, Decimal(0))]),
        ):
            with self.subTest(pair=pair):
                self.assertEqual(
                    [order_id for order_id, _, _ in expected], await self.connector.open_order_ids_on_exchange(pair))
                (snapshots, total), = await self.connector._request_open_orders(pair)
                self.assertIsNone(total)  # the exchange names none
                self.assertEqual(expected, [
                    (snapshot.client_order_id, snapshot.is_buy, snapshot.cumulative_base) for snapshot in snapshots])
                for snapshot in snapshots:
                    self.assertEqual((pair, OrderState.OPEN), (snapshot.trading_pair, snapshot.state))
                    self.assertEqual(
                        self.stand_in.orders[snapshot.client_order_id].exchange_order_id, snapshot.exchange_order_id)
        self.assertEqual(
            [("POST", OPEN_ORDERS_PATH)] * 4, [(request.method, request.path) for request in self.stand_in.requests])
        self.assertTrue(all(map(self.dialect.is_signed, self.stand_in.requests)))
        self.assertEqual(
            [{"instrument_name": self.SYMBOL}] * 2 + [{"instrument_name": self.OTHER_SYMBOL}] * 2,
            self.parameters_of(OPEN_ORDERS_PATH))
        # It only reads. What becomes of an order is a matter of the look at that order.
        self.assertEqual((Decimal(0), UNKNOWN), (order.executed_amount_base, unknown.exchange_order_id))

    async def test_a_list_without_an_order_is_empty_and_an_error_is_no_empty_list(self):
        self.assertEqual([], await self.connector.open_order_ids_on_exchange(self.PAIR))
        refuse = self.stand_in.refuse_next
        for status, code in (CryptoComDialect.NOT_FOUND, CryptoComDialect.NO_ACTIVE_ORDER, (500, "50001")):
            with self.subTest(status=status, code=code):
                self.assertIn(
                    f"(HTTP {status}, code {code}: ",
                    await self.refuse_and_ask(lambda: refuse(OPEN_ORDERS_PATH, status, code)))
        self.assertIn(  # without the code: with HTTP 401 the status says it all, and nobody reads the body
            "The exchange does not let this key read the account (HTTP 401, code not known: The exchange refuses the key, ",
            await self.refuse_and_ask(lambda: refuse(OPEN_ORDERS_PATH, *CryptoComDialect.BAD_SIGNATURE)))
        self.assertIn(
            "(ConnectionError)",
            await self.refuse_and_ask(lambda: self.stand_in.lose_next_answer(OPEN_ORDERS_PATH, is_closed=True)))

    async def test_after_too_many_requests_nobody_asks_for_the_list_or_an_order_for_a_while(self):
        """
        The exchange can say it by the HTTP status or by the code alone. With the status nobody reads the body, so the code is
        not known then. A cancel does not wait.
        """
        self.patch(self.connector, "ORDER_POLL_INTERVAL", 60.0)  # so that no wait is over before the test says so

        def requests_about_orders():
            about_orders = (OPEN_ORDERS_PATH, ORDER_PATH, CANCEL_PATH)
            return [request.path for request in self.stand_in.requests if request.path in about_orders]

        for status, said in (
            (429, "(HTTP 429, code not known: There were too many requests.)"),
            (400, "(HTTP 429, code 42901: TOO_MANY_REQUESTS)"),
        ):
            with self.subTest(status=status):
                order = await self.place_order(amount="0.1")
                self.assertIn(
                    said, await self.refuse_and_ask(lambda: self.stand_in.refuse_next(OPEN_ORDERS_PATH, status, "42901")))
                self.assertGreater(self.connector._no_orders_until - time.monotonic(), 20)
                asked = requests_about_orders()
                self.assertIn(
                    "There were too many requests, so nothing is asked about orders for a while.",
                    await self.refuse_and_ask(lambda: None))
                self.assertFalse(await self.read())
                self.assertEqual(asked, requests_about_orders())
                self.assertFalse(await self.cancel(order))  # nobody may look at the order yet
                self.assertEqual([*asked, CANCEL_PATH], requests_about_orders())
                self.assertEqual("CANCELED", self.state_on_exchange(order))
                self.assert_open(order)
                self.connector._no_orders_until = -math.inf  # as if the wait was over
                self.assertEqual([], await self.connector.open_order_ids_on_exchange(self.PAIR))
                await self.assert_next_pass_ends(order)

    async def test_a_list_that_cannot_be_read_as_a_whole_is_an_error(self):
        """Also if only one row does not say which order it is, or is about another instrument than the one that was asked for."""
        order = await self.place_order()
        row = self.dialect.order_row(self.stand_in.orders[order.client_order_id])
        other_row = {**row, "client_oid": "of-somebody-else", "order_id": "7"}
        cases = [(self.LACKS_DATA, result) for result in (None, [], {}, {"data": None}, {"data": {}}, {"data": ["a row"]})]
        for said, changes in (
            *((self.LACKS_PAIR, {"instrument_name": symbol}) for symbol in (self.OTHER_SYMBOL, None, "")),
            *((self.LACKS_IDS, {"client_oid": client_order_id, "order_id": exchange_order_id})
              for client_order_id in (None, "", 7, " a", "a ") for exchange_order_id in (None, "", "another", 0, " 7", "7 ")),
        ):
            cases += [(said, {"data": [row, {**other_row, **changes}]}), (said, {"data": [{**row, **changes}]})]
        for said, result in cases:
            with self.subTest(result=result):
                self.assertIn(said, await self.refuse_and_ask(
                    lambda: self.stand_in.change_next_answer(OPEN_ORDERS_PATH, result=result)))
        self.assertIn(
            self.LACKS_DATA, await self.refuse_and_ask(lambda: self.stand_in.truncate_next_list(OPEN_ORDERS_PATH)))
        self.assertIn(
            "(The answer of the exchange has no code that can be read.)",
            await self.refuse_and_ask(lambda: self.stand_in.cut_next_answer(OPEN_ORDERS_PATH)))
        self.assertEqual([order.client_order_id], await self.connector.open_order_ids_on_exchange(self.PAIR))

    async def test_a_row_counts_by_its_ids_whatever_else_it_says(self):
        """
        The list says only which orders there are. A row whose state, side or amounts are wrong still shows that the exchange has
        this order, and it is in the list. Nothing of it is entered or booked: that needs a look at the order.
        """
        order = await self.place_order()
        order_id, marker = order.client_order_id, polled_constants.NO_CLIENT_ID_MARKER
        row = self.dialect.order_row(self.stand_in.orders[order_id])
        other_row = {**row, "client_oid": "of-somebody-else", "order_id": "7"}
        filled = {"cumulative_quantity": "0.4", "cumulative_value": "39.6", "avg_price": "99"}
        too_much = {"quantity": "1", "cumulative_quantity": "1.1", "cumulative_value": "108.9", "avg_price": "99"}
        not_said = {"cumulative_value": None, "avg_price": None}
        cases = []
        for changes in (
            {}, *({"status": word} for word in ("FILLED", "CANCELED", "REJECTED", "DONE", None)),
            {"side": "buy"}, {"side": None}, *({"cumulative_quantity": value} for value in (None, "abc", True, "NaN", "-0.1")),
            *({name: value} for name in ("cumulative_value", "avg_price") for value in ("", "abc", True, "NaN", "-1")),
            *({"quantity": value} for value in (None, "", "abc", True, "NaN", "0", "-1")),
            {"cumulative_value": "1"}, {"avg_price": "99"},  # nothing has filled
            not_said, filled, {**filled, **not_said}, too_much, {**too_much, "quantity": "2"}, {**filled, "quantity": "0.3"},
            {"cumulative_quantity": "1", "cumulative_value": "99", "avg_price": "99"},
            {**filled, "quantity": None},
            *({**filled, name: value} for name in ("cumulative_value", "avg_price") for value in ("abc", "NaN", "0", "-1")),
            *({"order_id": value} for value in (None, "", "another", 0, " 7")),
        ):
            cases.append(([row, {**other_row, **changes}], [order_id, "of-somebody-else"]))
        # What the row says of an order of this connector is not what is known of it: side, amount, or one of the two ids.
        for changes, name in (
            ({"side": "SELL"}, order_id), ({**too_much, "quantity": "2"}, order_id), ({"order_id": "7"}, order_id),
            ({"client_oid": "of-somebody-else"}, "of-somebody-else"), ({"client_oid": 7}, f"{marker}{order.exchange_order_id}"),
        ):
            cases.append(([{**row, **changes}], [name]))
        cases += [([row, {**other_row, "client_oid": value}], [order_id, f"{marker}7"]) for value in (None, "", 7, " a", "a ")]
        # One order that comes twice in the same answer is one, and two orders with the same client order id are two.
        cases += [([row, row], [order_id]), ([row, {**other_row, "client_oid": order_id}], [order_id] * 2)]
        before = order.to_json(), self.saved_orders(), set(self.connector._shown_orders), len(self.events)
        for rows, expected in cases:
            with self.subTest(rows=rows):
                self.stand_in.change_next_answer(OPEN_ORDERS_PATH, result={"data": rows})
                self.assertEqual(expected, await self.connector.open_order_ids_on_exchange(self.PAIR))
                self.assertEqual(before, (
                    order.to_json(), self.saved_orders(), self.connector._shown_orders, len(self.events)))

    async def test_a_list_with_an_entry_that_is_no_object_is_refused_as_a_whole_and_changes_nothing(self):
        orders = [await self.place_order(amount="0.1"), await self.place_with_unknown_outcome(amount="0.1")]
        for order in orders:
            self.stand_in.fill(order.client_order_id, "0.04", 99, "0.01")
        rows = [self.dialect.order_row(self.stand_in.orders[order.client_order_id]) for order in orders]

        def all_that_is_known():
            return (
                [order.to_json() for order in orders], self.saved_orders(), dict(self.connector._holds), len(self.events),
                set(self.connector._shown_orders), self.connector.status_dict)

        before = all_that_is_known()
        for entry in (None, "a row", 7, True, [], rows):
            for position in range(len(rows) + 1):
                with self.subTest(entry=entry, position=position):
                    self.assertIn(self.LACKS_DATA, await self.refuse_and_ask(lambda: self.stand_in.change_next_answer(
                        OPEN_ORDERS_PATH, result={"data": [*rows[:position], entry, *rows[position:]]})))
                    self.assertEqual(before, all_that_is_known())
        # Without such an entry the same list can be read, and the look at each order still books what has filled.
        self.assertEqual(
            [order.client_order_id for order in orders], await self.connector.open_order_ids_on_exchange(self.PAIR))
        self.assertEqual(before, all_that_is_known())
        self.assertTrue(await self.read())
        self.assertEqual([Decimal("0.04")] * 2, [order.executed_amount_base for order in orders])

    async def test_a_list_right_after_a_restart_is_no_look_up_of_the_orders_that_it_shows(self):
        """
        New orders wait until each order that came back was looked up, and until then each of them keeps what it holds. The list
        shows both orders, and a new balance comes after it. Neither changes that.
        """
        known, unknown = await self.place_order(amount="0.1"), await self.place_with_unknown_outcome(amount="0.1")
        order_ids = [known.client_order_id, unknown.client_order_id]
        await self.restart()
        holds, hold = dict(self.connector._holds), 99 * Decimal("0.1") * (1 + self.TAKER_FEE)
        self.assertEqual(dict.fromkeys(order_ids, ("USD", hold)), holds)
        for _ in range(2):
            self.assertEqual(order_ids, await self.connector.open_order_ids_on_exchange(self.PAIR))
            await self.connector._update_balances()
            self.assertEqual(holds, self.connector._holds)
            self.assertEqual(900 - 2 * hold, self.connector.get_available_balance("USD"))
            refused = await self.place_order(amount="0.1")
            self.assertIs(OrderState.FAILED, refused.current_state)
            self.assertIn("That is still to come for 2 of them", self.events[-1].error_message)
            self.assert_only_these_were_sent(*order_ids)
        self.assertTrue(await self.read())
        await self.connector._update_balances()
        self.assertEqual(({}, Decimal(900)), (self.connector._holds, self.connector.get_available_balance("USD")))
        new = await self.place_order(amount="0.1")
        self.assertIs(OrderState.OPEN, new.current_state)
        self.assert_only_these_were_sent(*order_ids, new.client_order_id)

    async def test_a_list_that_waits_for_its_budget_does_not_leave_after_a_pass_has_had_too_many_requests(self):
        """The list has begun to wait before the exchange says so. A cancel leaves all the same."""
        self.patch(CONSTANTS, "RATE_LIMITS", [
            RateLimit(
                limit_id=limit.limit_id, limit=1 if limit.limit_id == CONSTANTS.OPEN_ORDERS_METHOD else 1000, time_interval=60)
            for limit in CONSTANTS.RATE_LIMITS])
        await self.restart()  # the new connector has these budgets
        self.patch(self.connector, "ORDER_POLL_INTERVAL", 60.0)  # so that nothing is over before the test says so
        order = await self.place_order(amount="0.1")
        self.assertEqual([order.client_order_id], await self.connector.open_order_ids_on_exchange(self.PAIR))
        read_account, is_waiting = self.connector._read_account, asyncio.Event()

        def requests_about_orders():
            return [len(self.stand_in.requests_for(path)) for path in (OPEN_ORDERS_PATH, ORDER_PATH, CANCEL_PATH)]

        async def read_account_and_say_so(method, parameters):
            if method == CONSTANTS.OPEN_ORDERS_METHOD:
                is_waiting.set()  # from here on only the budget holds it back, and that is used up
            return await read_account(method, parameters)

        self.patch(self.connector, "_read_account", read_account_and_say_so)
        asking = asyncio.ensure_future(self.refuse_and_ask(lambda: None))
        await asyncio.wait_for(is_waiting.wait(), timeout=10)
        self.assertFalse(self.connector._has_to_wait)
        self.stand_in.refuse_next(ORDER_PATH, 429, "42901")
        self.assertFalse(await self.read())
        self.assertEqual((True, False, [1, 1, 0]), (self.connector._has_to_wait, asking.done(), requests_about_orders()))
        self.connector._throttler._task_logs.clear()  # as if the minute was over
        self.assertIn(
            "There were too many requests, so nothing is asked about orders for a while.",
            await asyncio.wait_for(asking, timeout=10))
        self.assertEqual([1, 1, 0], requests_about_orders())
        self.assertFalse(await self.cancel(order))  # nobody may look at the order yet
        self.assertEqual([1, 1, 1], requests_about_orders())
        self.assertEqual("CANCELED", self.state_on_exchange(order))
        self.assert_open(order)
        self.connector._no_orders_until = -math.inf  # as if the wait was over, and with it the next minute of the budget
        self.connector._throttler._task_logs.clear()
        self.assertEqual([], await self.connector.open_order_ids_on_exchange(self.PAIR))
        await self.assert_next_pass_ends(order)

    async def test_a_refusal_of_the_key_stops_new_orders_until_the_balances_can_be_read_again(self):
        sent = []
        for status, code in ((401, "40101"), (400, "40102"), (401, "40103"), (401, "99999")):
            with self.subTest(status=status, code=code):
                self.assertTrue(self.connector.status_dict["account_balance"])
                self.assertIn(
                    "The exchange does not let this key read the account",
                    await self.refuse_and_ask(lambda: self.stand_in.refuse_next(OPEN_ORDERS_PATH, status, code)))
                # One that works does not say that all is well again.
                self.assertEqual(sent, await self.connector.open_order_ids_on_exchange(self.PAIR))
                self.assertFalse(self.connector.status_dict["account_balance"])
                refused = await self.place_order(amount="0.1")
                self.assertIs(OrderState.FAILED, refused.current_state)
                self.assertIn("The exchange refuses the key", self.events[-1].error_message)
                self.assert_only_these_were_sent(*sent)
                await self.connector._update_balances()
                self.assertTrue(self.connector.status_dict["account_balance"])
                sent.append((await self.place_order(amount="0.1")).client_order_id)
                self.assert_only_these_were_sent(*sent)

    async def test_a_pair_whose_symbol_has_changed_has_no_list_as_long_as_an_order_is_open_for_the_old_one(self):
        order_id = (await self.place_order(amount="0.1")).client_order_id
        self.dialect.instruments[0] = spot_instrument("COIN", symbol="COIN_USD_2")
        self.stand_in.set_quote("COIN_USD_2", 100, 101)
        await self.connector._update_trading_rules()
        for has_restart in (False, True):
            with self.subTest(has_restart=has_restart):
                if has_restart:
                    await self.restart()
                self.assertIn("The symbol of COIN-USD has changed", await self.refuse_and_ask(lambda: None))
                self.assertEqual([], await self.connector.open_order_ids_on_exchange(self.OTHER_PAIR))
        self.stand_in.end_order(order_id, CryptoComDialect.CANCELED)
        self.assertTrue(await self.read())
        self.assertEqual({}, self.connector.in_flight_orders)
        self.assertEqual([], await self.connector.open_order_ids_on_exchange(self.PAIR))
        new = await self.place_order(amount="0.1")
        self.assertEqual([new.client_order_id], await self.connector.open_order_ids_on_exchange(self.PAIR))

    async def test_a_list_is_of_no_use_if_the_symbol_changes_while_it_is_asked_for(self):
        read_account = self.connector._read_account
        for changes, is_good in (
            ({"symbol": "COIN_USD_2"}, False), ({"tradable": False}, False), ({"price_tick_size": "0.05"}, True),
        ):
            async def read_account_and_change_the_rules(*args, changes=changes):
                answer = await read_account(*args)
                self.dialect.instruments[0] = spot_instrument("COIN", **changes)
                await self.connector._update_trading_rules()
                return answer

            with self.subTest(changes=changes):
                self.dialect.instruments[0] = spot_instrument("COIN")
                await self.connector._update_trading_rules()
                with patch.object(self.connector, "_read_account", read_account_and_change_the_rules):
                    if is_good:
                        self.assertEqual([], await self.connector.open_order_ids_on_exchange(self.PAIR))
                    else:
                        self.assertIn("The symbol of COIN-USD has changed", await self.refuse_and_ask(lambda: None))

    async def test_a_pair_whose_symbol_is_not_known_is_an_error_and_is_not_asked_for(self):
        self.stand_in.requests.clear()
        self.assertIn("The symbol of FAR-USD is not known", await self.refuse_and_ask(lambda: None, "FAR-USD"))
        self.assertEqual([], self.stand_in.requests)
        # Before the first look at the rules the connector knows no symbol at all, so it asks for them.
        self.connector = self.new_connector([self.PAIR])
        self.assertEqual([], await self.connector.open_order_ids_on_exchange(self.PAIR))
        self.assertEqual(
            [CryptoComDialect.INSTRUMENTS_PATH, OPEN_ORDERS_PATH], [request.path for request in self.stand_in.requests])
