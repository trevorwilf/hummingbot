"""Cancelling and the list of open orders. Only a list says that an order is cancelled, and no answer to a cancel does."""

import asyncio
import uuid
from decimal import Decimal
from test.hummingbot.connector.exchange.robinhood.robinhood_dialect import RobinhoodDialect
from test.hummingbot.connector.exchange.robinhood.test_robinhood_unknown_outcome import (
    BUYING_POWER,
    UnknownOutcomeTestCase,
)
from typing import List, Optional, Tuple
from unittest.mock import AsyncMock, patch

from hummingbot.connector.exchange.robinhood import robinhood_constants as CONSTANTS
from hummingbot.connector.exchange.robinhood.robinhood_exchange import RobinhoodExchange
from hummingbot.connector.utilities.polled_exchange import polled_constants as POLLED_CONSTANTS
from hummingbot.connector.utilities.polled_exchange.polled_errors import PolledAnswerIncompleteError
from hummingbot.connector.utilities.polled_exchange.polled_exchange_base import PolledOrderSnapshot, PolledOrderTracker
from hummingbot.core.data_type.cancellation_result import CancellationResult
from hummingbot.core.data_type.in_flight_order import InFlightOrder, OrderState
from hummingbot.core.data_type.trade_fee import TradeFeeSchema
from hummingbot.logger.logger import HummingbotLogger


class CancellingTestCase(UnknownOutcomeTestCase):
    """In none of these tests the connector may call an order lost."""

    CANCEL = f"POST {RobinhoodDialect.CANCEL_PATH}"

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.process_not_found = self.patch(PolledOrderTracker, "process_order_not_found", AsyncMock())

    async def asyncTearDown(self):
        self.process_not_found.assert_not_awaited()
        self.assertEqual({}, self.connector._order_tracker.lost_orders)
        await super().asyncTearDown()

    async def cancel(self, order: InFlightOrder) -> Optional[str]:
        """The whole way that a cancel of a strategy takes. Gives the client order id if it is a success, and None if not."""
        return await self.connector._execute_cancel(order.trading_pair, order.client_order_id)

    def cancelled_ids(self) -> List[str]:
        """The exchange order id in the path of each cancel that has arrived."""
        return [request.path.split("/")[-3] for request in self.stand_in.requests_for(self.CANCEL)]

    def word_on_exchange(self, order: InFlightOrder) -> str:
        return self.stand_in.orders[order.client_order_id].state

    def assert_open(self, order: InFlightOrder, state: OrderState = OrderState.OPEN):
        self.assertEqual(state, order.current_state)
        self.assertIs(order, self.connector.in_flight_orders.get(order.client_order_id))
        self.assertIn(order.client_order_id, self.connector.tracking_states)

    async def assert_next_pass_ends(self, order: InFlightOrder, state: OrderState = OrderState.CANCELED):
        self.assertTrue(await self.read())
        self.assertEqual(state, order.current_state)
        self.assertNotIn(order.client_order_id, self.connector.in_flight_orders)


class TestCancelsOfOneOrder(CancellingTestCase):
    async def test_the_order_ends_once_a_list_shows_it_as_cancelled(self):
        order = await self.new_order()
        order_id, exchange_order_id, asked = order.client_order_id, self.id_on_exchange(order), len(self.stand_in.requests)
        with self.assertNoLogs(self.connector.logger(), level="WARNING"):
            self.assertEqual(order_id, await self.cancel(order))
        cancel, read = self.stand_in.requests[asked:]
        self.assertEqual(
            ("POST", f"/api/v2/crypto/trading/orders/{exchange_order_id}/cancel/", b""),
            (cancel.method, cancel.target, cancel.body))
        self.assertTrue(self.dialect.is_signed(cancel))
        self.assertEqual(("GET", RobinhoodDialect.ORDERS_PATH), (read.method, read.path))
        self.assertEqual((OrderState.CANCELED, [self.CREATED, self.CANCELLED]), (order.current_state, self.event_names))
        self.assertEqual(({}, frozenset()), (self.connector.in_flight_orders, self.connector.accepted_cancellations))
        self.assertIsNone(await self.cancel(order))  # it has ended, so nothing is sent any more
        self.assertEqual([exchange_order_id], self.cancelled_ids())

    async def test_an_order_with_an_unknown_id_is_not_cancelled_before_its_id_is_known(self):
        """The path of the request needs the id of the exchange. So none leaves, and none has the text for an unknown id."""
        self.assertIs(False, RobinhoodExchange.CAN_CANCEL_BY_CLIENT_ORDER_ID)
        order = await self.order_of_unknown_outcome()
        asked = len(self.stand_in.requests)
        with self.assertLogs(self.connector.logger(), level="INFO") as logs:
            self.assertIsNone(await asyncio.wait_for(self.cancel(order), timeout=5))
        self.assertIn("because its exchange order id is not known yet", "\n".join(logs.output))
        self.assertEqual(asked, len(self.stand_in.requests))
        self.assert_unknown(order)
        self.assertEqual(frozenset(), self.connector.accepted_cancellations)

        self.assertTrue(await self.read())
        self.assert_found(order)
        self.assertEqual(order.client_order_id, await self.cancel(order))
        self.assertEqual([self.id_on_exchange(order)], self.cancelled_ids())
        self.assertEqual([self.CREATED, self.CANCELLED], self.event_names)
        for request in self.stand_in.requests:
            self.assertNotIn(self.UNKNOWN, request.target + request.body.decode("utf-8"))

    async def test_an_exchange_order_id_with_a_blank_at_one_of_its_ends_is_none(self):
        """Neither from the answer to the placing nor from a list. So no cancel leaves until a list has the id without it."""
        order = None
        for form in (" {}", "{} ", "\t{}", "{}\n"):
            with self.subTest(form):
                self.stand_in.change_next_answer(self.PLACE, id=form.format(uuid.uuid4()))
                order = await self.new_order(amount="0.1")
                self.assert_unknown(order)
                self.show_next(self.row(order, id=form.format(self.id_on_exchange(order))))
                self.assertFalse(await self.read())
                self.assert_unknown(order)
                self.assertIsNone(await self.cancel(order))
                self.assertEqual([], self.cancelled_ids())
                self.assertTrue(await self.read())
                self.assert_found(order)
        self.assertEqual(order.client_order_id, await self.cancel(order))
        self.assertEqual(([self.id_on_exchange(order)], 4), (self.cancelled_ids(), len(self.sent_orders())))

    async def test_a_report_with_only_the_exchange_order_id_ends_the_order_after_its_cancel(self):
        """The cancel is followed by the question for this order alone. What has filled is booked before the end."""
        order = await self.new_order()
        self.fill(order, "0.4", "99", fee="0.38")
        self.show_next(self.row(order, state=RobinhoodDialect.CANCELED, client_order_id=None))
        self.assertEqual(order.client_order_id, await self.cancel(order))
        self.assertEqual([], self.stand_in._faults)
        self.assertEqual((OrderState.CANCELED, Decimal("0.4")), (order.current_state, order.executed_amount_base))
        self.assertEqual([self.CREATED, self.FILL, self.CANCELLED], self.event_names)

    async def test_a_cancel_before_the_placing_is_answered_sends_nothing_and_waits_for_nothing(self):
        self.patch(POLLED_CONSTANTS, "PLACE_ORDER_TIMEOUT", 1.5)
        self.stand_in.lose_next_answer(self.PLACE)
        order_id = self.start_order()
        await self.until(lambda: order_id in self.stand_in.orders)
        order = self.connector.in_flight_orders[order_id]
        self.assertIsNone(await self.cancel(order))
        self.assertEqual(
            (None, OrderState.PENDING_CREATE, []), (order.exchange_order_id, order.current_state, self.cancelled_ids()))
        self.assert_unknown(await self.outcome_of(order_id))
        self.assertTrue(await self.read())
        self.assertEqual(order_id, await self.cancel(order))
        self.assertEqual([self.CREATED, self.CANCELLED], self.event_names)

    async def test_an_accepted_cancel_is_no_success_until_a_list_shows_the_order_as_cancelled(self):
        order, other = await self.new_order(amount="0.5"), await self.new_order(amount="0.5")
        order_id = order.client_order_id
        self.dialect.only_accepts_cancels_of.add(order_id)
        for _ in range(2):
            self.assertIsNone(await self.cancel(order))
            self.assert_open(order)
            self.assertEqual({order_id}, self.connector.accepted_cancellations)
        self.assertTrue(await self.read())
        self.assert_open(order)
        self.assertNotIn(self.CANCELLED, self.event_names)
        self.stand_in.end_order(order_id, RobinhoodDialect.CANCELED)
        self.assert_open(order)  # nobody has read that yet
        await self.assert_next_pass_ends(order)
        self.assertEqual([self.CREATED, self.CREATED, self.CANCELLED], self.event_names)
        self.assertEqual(frozenset(), self.connector.accepted_cancellations)
        self.assert_open(other)

    async def test_the_state_and_the_fills_in_the_answer_to_a_cancel_do_not_count(self):
        order = await self.new_order()
        self.dialect.only_accepts_cancels_of.add(order.client_order_id)
        for changes in (
            {"state": "canceled"}, {"state": "failed"}, {"state": "a new word"},
            {"state": "filled", "filled_asset_quantity": 1.0, "average_price": 100.0},
        ):
            with self.subTest(changes):
                self.stand_in.change_next_answer(self.CANCEL, **changes)
                self.assertIsNone(await self.cancel(order))
                self.assert_open(order)
                self.assertEqual([self.CREATED], self.event_names)

    async def test_the_cancel_of_an_order_that_has_filled_meanwhile_books_the_fill(self):
        """MADE UP: that Robinhood refuses the cancel with HTTP 400 then."""
        order = await self.new_order()
        self.fill(order, "1", "99", fee="0.94")
        with self.assertLogs(self.connector.logger(), level="WARNING") as logs:
            self.assertIsNone(await self.cancel(order))
        (line,) = [record.getMessage() for record in logs.records]
        self.assertIn(f"Robinhood has refused to cancel order {order.client_order_id} (HTTP 400", line)
        self.assertEqual((OrderState.FILLED, Decimal(1)), (order.current_state, order.executed_amount_base))
        self.assertEqual([self.CREATED, self.FILL, self.COMPLETED], self.event_names)
        (fill,) = self.fills_of(order)
        self.assertEqual((Decimal(99), Decimal("0.94")), (fill.fill_price, fill.fee.flat_fees[0].amount))
        self.assertEqual((1, frozenset()), (len(self.cancelled_ids()), self.connector.accepted_cancellations))

    async def test_an_order_that_fills_after_its_cancel_was_accepted_ends_as_filled(self):
        order, send_cancel = await self.new_order(), self.connector._send_cancel
        self.dialect.only_accepts_cancels_of.add(order.client_order_id)

        async def fill_after_the_answer(asked_for):
            is_accepted = await send_cancel(asked_for)
            self.fill(order, "1", "99", fee="0.94")
            return is_accepted

        self.patch(self.connector, "_send_cancel", fill_after_the_answer)
        self.assertIsNone(await self.cancel(order))
        self.assertEqual([self.CREATED, self.FILL, self.COMPLETED], self.event_names)
        self.assertEqual((OrderState.FILLED, frozenset()), (order.current_state, self.connector.accepted_cancellations))

    async def test_a_refused_cancel_of_an_order_that_is_still_open_changes_nothing(self):
        """It has the documented form. The order is asked for at once all the same, and that shows it as open."""
        order = await self.new_order()
        self.stand_in.refuse_next(self.CANCEL, 400, "validation_error")
        asked = len(self.lists())
        self.assertIsNone(await self.cancel(order))
        self.assert_open(order)
        self.assertEqual((1, frozenset()), (len(self.lists()) - asked, self.connector.accepted_cancellations))
        self.assertEqual(order.client_order_id, await self.cancel(order))

    async def test_a_partial_fill_then_a_cancel_that_times_out_and_then_one_that_works(self):
        """What was booked before the first cancel stays as it is. What fills between the two is booked before the end, once."""
        order = await self.new_order()
        self.fill(order, "0.4", "99", fee="0.38")
        self.assertTrue(await self.read())
        self.patch(POLLED_CONSTANTS, "CANCEL_REQUEST_TIMEOUT", 0.5)
        self.stand_in.drop_next_request(self.CANCEL)
        self.assertIsNone(await self.cancel(order))
        self.assert_open(order, OrderState.PARTIALLY_FILLED)
        self.assertEqual([self.CREATED, self.FILL], self.event_names)
        self.patch(POLLED_CONSTANTS, "CANCEL_REQUEST_TIMEOUT", 15.0)
        self.fill(order, "0.2", "98", fee="0.19")
        self.assertEqual(order.client_order_id, await self.cancel(order))
        self.assertTrue(await self.read())
        self.assertEqual(
            [(Decimal("0.4"), Decimal(99), Decimal("0.38")), (Decimal("0.2"), Decimal(98), Decimal("0.19"))],
            [(fill.fill_base_amount, fill.fill_price, fill.fee.flat_fees[0].amount) for fill in self.fills_of(order)])
        self.assertEqual((OrderState.CANCELED, Decimal("0.6")), (order.current_state, order.executed_amount_base))
        self.assertEqual([self.CREATED, self.FILL, self.FILL, self.CANCELLED], self.event_names)
        self.assertEqual((1, 2), (len(self.sent_orders()), len(self.cancelled_ids())))

    async def test_a_cancel_without_an_answer_is_no_success_and_the_next_pass_decides(self):
        self.patch(POLLED_CONSTANTS, "CANCEL_REQUEST_TIMEOUT", 0.5)
        lose, drop = self.stand_in.lose_next_answer, self.stand_in.drop_next_request
        for number, (fault, is_closed) in enumerate(((lose, True), (lose, False), (drop, True), (drop, False)), start=1):
            with self.subTest(fault=fault.__name__, is_closed=is_closed):
                order, asked = await self.new_order(amount="0.1"), len(self.lists())
                fault(self.CANCEL, is_closed=is_closed)
                with self.assertLogs(self.connector.logger(), level="WARNING") as logs:
                    self.assertIsNone(await self.cancel(order))
                (line,) = [record.getMessage() for record in logs.records]
                self.assertIn(f"Nobody can say whether the cancel of order {order.client_order_id} has worked", line)
                self.assert_open(order)
                self.assertEqual(
                    (0, frozenset(), number),
                    (len(self.lists()) - asked, self.connector.accepted_cancellations, len(self.cancelled_ids())))
                if fault == lose:
                    await self.assert_next_pass_ends(order)
                else:
                    self.assertTrue(await self.read())
                    self.assert_open(order)

    async def test_no_other_answer_to_a_cancel_is_a_success_or_changes_the_order(self):
        """Also if Robinhood has carried out the cancel. The next pass finds out. And none of them is sent a second time."""
        refuse, change = self.stand_in.refuse_next, self.stand_in.change_next_answer
        accepted = 0
        for number, (name, set_up, is_carried_out) in enumerate((
            ("500", lambda: refuse(self.CANCEL, 500, "server_error", is_carried_out=True), True),
            ("503", lambda: refuse(self.CANCEL, 503, "server_error"), False),
            ("429", lambda: refuse(self.CANCEL, 429, "client_error", retry_after="60"), False),
            ("401", lambda: refuse(self.CANCEL, 401, "client_error"), False),
            ("403", lambda: refuse(self.CANCEL, 403, "client_error"), False),
            ("404", lambda: refuse(self.CANCEL, 404, "client_error"), False),
            ("400 in another form", lambda: refuse(self.CANCEL, 400, "a new type"), False),
            ("half an answer", lambda: self.stand_in.cut_next_answer(self.CANCEL), True),
            ("about another order", lambda: change(self.CANCEL, id=str(uuid.uuid4())), True),
            ("about no order", lambda: change(self.CANCEL, id=None), True),
            ("307", lambda: self.stand_in.redirect_next(self.CANCEL, 307), False),
            ("308", lambda: self.stand_in.redirect_next(self.CANCEL, 308), False),
        ), start=1):
            with self.subTest(name):
                order = await self.new_order(amount="0.1")
                before = order.to_json(), dict(self.connector._holds), list(self.events)
                asked = len(self.lists())
                set_up()
                self.assertIs(False, await self.connector._place_cancel(order.client_order_id, order))
                self.assertEqual(before, (order.to_json(), self.connector._holds, self.events))
                self.assertEqual((asked, number + accepted), (len(self.lists()), len(self.cancelled_ids())))
                self.assertEqual(frozenset(), self.connector.accepted_cancellations)
                self.assertEqual(is_carried_out, self.word_on_exchange(order) == RobinhoodDialect.CANCELED)
                # Neither the pause after a read nor the refusal that a balance can clear applies here.
                self.assertEqual((False, False), (self.connector._has_to_wait, self.connector._is_account_refused))
                if is_carried_out:
                    await self.assert_next_pass_ends(order)
                else:
                    self.assertTrue(await self.read())
                    self.assert_open(order)
                    if name in ("401", "403"):
                        await self.connector._update_balances()
                        self.assertFalse(self.connector.status_dict["account_balance"])
                        self.assertEqual(order.client_order_id, await self.cancel(order))
                        self.assertTrue(self.connector.status_dict["account_balance"])
                        accepted += 1

    async def test_only_http_200_about_exactly_this_order_is_an_accepted_cancel(self):
        """Robinhood has carried out each of these cancels. Only the next pass finds that out."""
        carry_out, second_account = self.dialect._cancel, "FAKE-ACCOUNT-second"
        for status, changes in (
            (200, {"client_order_id": str(uuid.uuid4())}), (200, {"client_order_id": "FAKE"}),
            (200, {"account_number": second_account}), (200, {"account_number": None}), (200, {"symbol": "ETH-USD"}),
            (200, {"side": "sell"}), (200, {"side": None}), (201, {}), (202, {}), (206, {}),
        ):
            with self.subTest(status=status, changes=changes):
                order, asked = await self.new_order(amount="0.1"), len(self.lists())

                def answer(*args):
                    return status, {**carry_out(*args)[1], **changes}

                with patch.object(self.dialect, "_cancel", answer):
                    with self.assertLogs(self.connector.logger(), level="WARNING") as logs:
                        self.assertIs(False, await self.connector._place_cancel(order.client_order_id, order))
                (line,) = [record.getMessage() for record in logs.records]
                self.assertIn(f"Nobody can say whether the cancel of order {order.client_order_id} has worked", line)
                self.assertIn("is not about this order" if status == 200 else f"does not name HTTP {status}", line)
                self.assertNotIn(second_account, line)
                self.assertEqual((asked, frozenset()), (len(self.lists()), self.connector.accepted_cancellations))
                self.assertEqual(RobinhoodDialect.CANCELED, self.word_on_exchange(order))
                self.assert_open(order)
                await self.assert_next_pass_ends(order)
        order = await self.new_order(amount="0.1")
        self.stand_in.change_next_answer(self.CANCEL, client_order_id=None)  # the exchange order id says which one it is
        self.assertEqual(order.client_order_id, await self.cancel(order))

    async def test_after_an_accepted_cancel_the_order_goes_on_until_it_can_be_read(self):
        for name, set_up in (
            ("an error", lambda order: self.stand_in.refuse_next(self.LIST, 500, "server_error")),
            ("a word that is not known", lambda order: self.show_next(self.row(order, state="a new word"))),
            ("not shown", lambda order: self.stand_in.hide_order(order.client_order_id)),
        ):
            with self.subTest(name):
                order = await self.new_order(amount="0.1")
                set_up(order)
                self.assertIsNone(await self.cancel(order))
                self.assertEqual(RobinhoodDialect.CANCELED, self.word_on_exchange(order))
                self.assert_open(order)
                self.assertEqual({order.client_order_id}, self.connector.accepted_cancellations)
                self.stand_in.hide_order(order.client_order_id, seconds=0)
                await self.assert_next_pass_ends(order)

    async def test_a_cancel_leaves_although_robinhood_wants_no_reads_for_a_while(self):
        clock = self.control_clocks()
        order = await self.new_order()
        self.fill(order, "0.4", "99", fee="0.38")
        self.stand_in.refuse_next(self.LIST, 429, "client_error", retry_after="60")
        self.assertFalse(await self.read())
        asked = len(self.lists())
        clock.passed = 59
        self.assertFalse(await self.read())
        self.assertIsNone(await self.cancel(order))
        self.assertEqual(
            ([self.id_on_exchange(order)], RobinhoodDialect.CANCELED), (self.cancelled_ids(), self.word_on_exchange(order)))
        self.assertEqual(asked, len(self.lists()))
        self.assert_open(order)
        clock.passed = 61
        self.assertFalse(await self.read())  # it leaves out the list of the changes, and begins with the order itself
        self.assertEqual(asked + 1, len(self.lists()))
        self.assertEqual((OrderState.CANCELED, Decimal("0.4")), (order.current_state, order.executed_amount_base))
        self.assertEqual([self.CREATED, self.FILL, self.CANCELLED], self.event_names)
        self.assertEqual([order.client_order_id], [sent["client_order_id"] for sent in self.sent_orders()])
        self.assertEqual(1, len(self.cancelled_ids()))

    async def test_a_cancel_leaves_although_the_pool_of_the_reads_is_used_up(self):
        self.patch(HummingbotLogger, "notify")  # it would start the application to show that a limit is reached
        self.patch(RobinhoodExchange, "ORDER_POLL_INTERVAL", 1.0)  # so long the read after the cancel waits for the pool
        order, throttler = await self.new_order(), self.connector._throttler
        while throttler.execute_task(CONSTANTS.READ_POOL).within_capacity():
            await throttler.execute_task(CONSTANTS.READ_POOL).acquire()
        asked = len(self.lists())
        self.assertIsNone(await self.cancel(order))
        self.assertEqual((RobinhoodDialect.CANCELED, asked), (self.word_on_exchange(order), len(self.lists())))
        self.assertEqual({order.client_order_id}, self.connector.accepted_cancellations)
        self.assert_open(order)
        throttler._task_logs.clear()  # the minute is over
        await self.assert_next_pass_ends(order)

    async def test_after_a_restart_an_order_is_cancelled_by_its_saved_id(self):
        known, unknown = await self.new_order(amount="0.5"), await self.order_of_unknown_outcome(amount="0.5")
        self.restore()
        await self.prepare()
        known, unknown = [self.connector.in_flight_orders[order.client_order_id] for order in (known, unknown)]
        self.assertIsNone(await self.cancel(unknown))
        self.assertEqual(known.client_order_id, await self.cancel(known))
        self.assertEqual([self.id_on_exchange(known)], self.cancelled_ids())
        self.assert_unknown(unknown)
        self.assertTrue(await self.read())
        self.assertEqual(unknown.client_order_id, await self.cancel(unknown))
        self.assertEqual(([self.CANCELLED] * 2, {}), (self.event_names, self.connector.in_flight_orders))

    async def test_after_a_restart_a_cancel_does_not_wait_for_the_balances(self):
        """Nothing has told the account yet, so the answer cannot be compared with it. The read after it asks for that."""
        order_id = (await self.new_order()).client_order_id
        self.restore()
        self.assertIsNone(self.connector._account_number)
        order, asked = self.connector.in_flight_orders[order_id], len(self.stand_in.requests)
        self.assertEqual(order_id, await self.cancel(order))
        self.assertEqual("POST", self.stand_in.requests[asked].method)
        self.assertEqual(([self.id_on_exchange(order)], [self.CANCELLED]), (self.cancelled_ids(), self.event_names))

    async def usd(self) -> Tuple[Decimal, Decimal]:
        """The total and what can be spent, by a new balance."""
        await self.connector._update_balances()
        return self.connector.get_balance("USD"), self.available_usd

    async def test_the_usd_total_before_during_and_after_a_cancel(self):
        """
        Robinhood has carried out the cancel, and has put the money back into the buying power. Until a list shows the end the
        order counts as open, so the total has its money twice. What can be spent is right at each moment.
        """
        self.patch(POLLED_CONSTANTS, "CANCEL_REQUEST_TIMEOUT", 1.5)
        cost = Decimal("100.95")
        order = await self.new_order()
        self.assertEqual((BUYING_POWER + cost, BUYING_POWER), await self.usd())

        self.stand_in.lose_next_answer(self.CANCEL)
        cancel = asyncio.ensure_future(self.cancel(order))
        await self.until(lambda: self.word_on_exchange(order) == RobinhoodDialect.CANCELED)
        self.stand_in.set_balance("USD", 0, BUYING_POWER + cost)
        too_high = BUYING_POWER + 2 * cost, BUYING_POWER + cost
        self.assertEqual(too_high, await self.usd())
        self.assertFalse(cancel.done())  # so this balance came while the answer was still awaited
        self.assertIsNone(await cancel)
        self.assertEqual(too_high, await self.usd())
        self.assert_open(order)

        await self.assert_next_pass_ends(order)
        self.assertEqual((BUYING_POWER + cost, BUYING_POWER + cost), await self.usd())

    async def test_a_cancel_that_has_not_worked_changes_nothing_about_the_usd_total(self):
        """The order still holds its money, whether Robinhood has refused the cancel, has accepted it, or nobody knows."""
        order = await self.new_order()
        expected = BUYING_POWER + Decimal("100.95"), BUYING_POWER
        self.assertEqual(expected, await self.usd())
        for name, set_up in (
            ("nobody knows", lambda: self.stand_in.refuse_next(self.CANCEL, 503, "server_error")),
            ("refused", lambda: self.stand_in.refuse_next(self.CANCEL, 400, "validation_error")),
            ("accepted", lambda: self.dialect.only_accepts_cancels_of.add(order.client_order_id)),
        ):
            with self.subTest(name):
                set_up()
                self.assertIsNone(await self.cancel(order))
                self.assert_open(order)
                self.assertEqual(name == "accepted", order.client_order_id in self.connector.accepted_cancellations)
                self.assertEqual(expected, await self.usd())

    async def test_the_usd_total_has_what_is_left_of_a_hold_that_is_larger_than_the_cost_of_today(self):
        """The fee was 2 percent at the placing. That hold counts until a balance ends it, and from then on the fee of today."""
        higher = TradeFeeSchema(maker_percent_fee_decimal=Decimal("0.02"), taker_percent_fee_decimal=Decimal("0.02"))
        with patch.object(CONSTANTS, "DEFAULT_FEES", higher):
            order = await self.new_order()
        self.fill(order, "0.4", "100", fee="0.38")
        self.assertTrue(await self.read())
        self.assert_open(order, OrderState.PARTIALLY_FILLED)
        for open_part in ("61.2", "60.57"):  # 60 percent of 102 USD, and 60 USD with 0.95 percent
            self.assertEqual((BUYING_POWER + Decimal(open_part), BUYING_POWER), await self.usd())

    async def test_no_log_line_has_a_query_a_header_or_the_body_of_an_answer(self):
        """The stand-in puts a key and the number of the account into the text of each error."""
        order = await self.new_order()
        self.dialect.only_accepts_cancels_of.add(order.client_order_id)
        with self.assertLogs(level=1) as logs:
            for status, code in ((400, "validation_error"), (403, "client_error"), (500, "server_error")):
                self.stand_in.refuse_next(self.CANCEL, status, code)
                self.assertIsNone(await self.cancel(order))
            self.stand_in.cut_next_answer(self.CANCEL)
            self.assertIsNone(await self.cancel(order))
            self.stand_in.change_next_answer(self.CANCEL, id=self.dialect.account)
            self.assertIsNone(await self.cancel(order))
            self.stand_in.refuse_next(self.LIST, 500, "server_error")
            self.assertIsNone(await self.cancel(order))
        self.assertEqual([], self.stand_in._faults)
        log = "\n".join(logs.output)
        for part in ("HTTP 400, code validation_error", "HTTP 403", "is not about this order", "Nobody can say yet whether"):
            self.assertIn(part, log)
        for secret in self.stand_in.secrets():
            self.assertNotIn(secret, log)


class TestCancelAll(CancellingTestCase):
    async def test_all_cancels_leave_first_and_then_one_pass_tells_what_has_become_of_the_orders(self):
        cancelled, still_open, filled = [await self.new_order(amount="0.5") for _ in range(3)]
        unknown = await self.order_of_unknown_outcome(amount="0.5")
        self.dialect.only_accepts_cancels_of.add(still_open.client_order_id)
        self.fill(filled, "0.5", "99", fee="0.47")
        asked = len(self.stand_in.requests)
        self.assertEqual([
            CancellationResult(cancelled.client_order_id, True),
            CancellationResult(still_open.client_order_id, False, accepted=True),
            CancellationResult(filled.client_order_id, False),
            CancellationResult(unknown.client_order_id, True)], await self.connector.cancel_all(10))
        self.assertEqual(
            ["POST"] * 3 + ["GET", "POST", "GET"], [request.method for request in self.stand_in.requests[asked:]])
        self.assertCountEqual(
            [self.id_on_exchange(order) for order in (cancelled, still_open, filled, unknown)], self.cancelled_ids())
        self.assertEqual(
            [OrderState.CANCELED, OrderState.OPEN, OrderState.FILLED],
            [order.current_state for order in (cancelled, still_open, filled)])
        self.assertEqual(Decimal("0.5"), filled.executed_amount_base)

        self.assertEqual(self.id_on_exchange(unknown), self.cancelled_ids()[-1])
        self.assertEqual((self.id_on_exchange(unknown), OrderState.CANCELED),
                         (unknown.exchange_order_id, unknown.current_state))
        self.assertEqual([CancellationResult(still_open.client_order_id, False, accepted=True)],
                         await self.connector.cancel_all(10))
        self.assertEqual([still_open.client_order_id], list(self.connector.in_flight_orders))


class TestOpenOrders(CancellingTestCase):
    """
    Mostly on the way of the base class, which looks whether the pages make a list, gives the ids of the orders and sees to the
    wait after HTTP 429.
    """

    PENDING, OPEN = RobinhoodDialect.PENDING, RobinhoodDialect.OPEN
    ENDED = (RobinhoodDialect.FILLED, RobinhoodDialect.CANCELED, RobinhoodDialect.FAILED)
    TWO_PAGES = "An order is on two pages, so the list has moved meanwhile"

    async def ask(self, trading_pair: str = "BTC-USD") -> List[str]:
        return await self.connector.open_order_ids_on_exchange(trading_pair)

    async def rows(self) -> List[PolledOrderSnapshot]:
        """Those of all pages that the base class gets. Robinhood names no total, so no page has one."""
        pages = await self.connector._request_open_orders("BTC-USD")
        self.assertEqual({None}, {total for _, total in pages})
        return [row for page, _ in pages for row in page]

    async def assert_no_list(self, reason: str):
        """There is an error instead, for this reason, and nothing in it is a secret. Each fault of the test has come."""
        with self.assertRaises(PolledAnswerIncompleteError) as caught:
            await self.ask()
        self.assertIn(reason, str(caught.exception))
        for secret in self.stand_in.secrets():
            self.assertNotIn(secret, str(caught.exception))
        self.assertEqual([], self.stand_in._faults)

    async def place_elsewhere(self, word: str = OPEN, **changes) -> str:
        """An order of somebody else, in the state with this word. Gives its client order id."""
        order_id = (await self.place(**changes))["client_order_id"]
        self.stand_in.orders[order_id].state = word
        return order_id

    async def test_it_reads_all_pages_with_each_of_the_two_filters(self):
        """And nothing without a filter. The orders of somebody else are there too."""
        own = (await self.new_order(amount="0.1")).client_order_id
        pending = [await self.place_elsewhere(self.PENDING) for _ in range(3)]
        working = [await self.place_elsewhere() for _ in range(2)]
        for word in self.ENDED:
            await self.place_elsewhere(word)
        other_pair = await self.place_elsewhere(symbol="ETH-USD")
        self.dialect.PAGE_SIZE = 2
        asked, query = len(self.lists()), {"account_number": self.dialect.account, "symbol": "BTC-USD"}
        self.assertCountEqual([own, *pending, *working], await self.ask())
        self.assertEqual(
            [{**query, "state": state, **cursor} for state in ("pending", "open") for cursor in ({}, {"cursor": "2"})],
            self.lists()[asked:])
        self.assertEqual([other_pair], await self.ask("ETH-USD"))
        self.assertEqual([], await self.ask("DOGE-USD"))  # there is none, so two empty pages are right

    async def test_after_a_restart_the_balances_tell_first_which_account_it_is(self):
        order_id = (await self.new_order(amount="0.1")).client_order_id
        self.restore()
        self.assertIsNone(self.connector._account_number)
        self.assertEqual([order_id], await self.ask())
        self.assertEqual(self.dialect.account, self.connector._account_number)

    async def test_an_order_that_goes_from_pending_to_open_between_the_two_answers_is_in_both_and_counts_once(self):
        """If the open ones were read first, neither of the two answers would have it."""
        own, foreign = await self.new_order(amount="0.1"), await self.place_elsewhere()
        order_ids, request_page, answers = {own.client_order_id, foreign}, self.connector._request_page, []

        def set_word(word):
            for order_id in order_ids:
                self.stand_in.orders[order_id].state = word

        async def request_and_go_on(*args):
            answer = await request_page(*args)
            answers.append({row["client_order_id"] for row in answer["results"]})
            set_word(self.OPEN)
            return answer

        with patch.object(self.connector, "_request_page", request_and_go_on):
            set_word(self.PENDING)
            rows = await self.rows()
            self.assertEqual([order_ids] * 2, answers)
            self.assertCountEqual(order_ids, [row.client_order_id for row in rows])
            set_word(self.PENDING)
            self.assertCountEqual(order_ids, await self.ask())
        # Also if a row has only the exchange order id: the bot knows whose that is, so the order is not added once more.
        self.show_next()
        self.show_next(self.row(own, client_order_id=None))
        self.assertEqual([f"{POLLED_CONSTANTS.NO_CLIENT_ID_MARKER}{own.exchange_order_id}"], await self.ask())

    async def test_an_order_of_unknown_outcome_counts_once_if_only_one_of_its_two_rows_has_its_client_order_id(self):
        """The bot does not know its exchange order id yet. So only the row with both ids tells whose order it is."""
        order = await self.order_of_unknown_outcome(amount="0.1")
        whole = self.row(order)
        for lacking in (None, "FAKE"):
            without = {**whole, "client_order_id": lacking}
            for name, first, second in (("the pending one", whole, without), ("the open one", without, whole)):
                with self.subTest(lacking=lacking, has_both_ids=name):
                    self.show_next({**first, "state": self.PENDING})
                    self.show_next({**second, "state": self.OPEN})
                    self.assertEqual([order.client_order_id], await self.ask())
        self.assert_unknown(order)

    async def test_two_answers_with_two_client_order_ids_for_one_exchange_order_id_make_no_list(self):
        """One of the two is wrong, and nobody knows which. So it is no matter whether the bot follows one of them."""
        own = await self.new_order(amount="0.1")
        foreign = self.dialect._order_row(self.stand_in.orders[await self.place_elsewhere()])
        before = own.to_json()
        for name, row in (("own", self.row(own)), ("foreign", foreign)):
            other = {**row, "client_order_id": str(uuid.uuid4())}
            for first, second in ((row, other), (other, row)):
                with self.subTest(name, is_the_other_one_pending=first is other):
                    self.show_next({**first, "state": self.PENDING})
                    self.show_next({**second, "state": self.OPEN})
                    await self.assert_no_list(self.TWO_PAGES)
        self.assertCountEqual([own.client_order_id, foreign["client_order_id"]], await self.ask())
        self.assertEqual((before, [self.CREATED]), (own.to_json(), self.event_names))

    async def test_an_order_that_one_page_has_twice_counts_once_also_if_it_goes_from_pending_to_open(self):
        order_id = await self.place_elsewhere()
        whole = self.dialect._order_row(self.stand_in.orders[order_id])
        without = {**whole, "client_order_id": None}
        for name, pending, working in (
            ("only pending", [whole] * 2, []), ("only open", [], [whole] * 2),
            ("twice open", [whole], [whole] * 2), ("twice open without its id", [whole], [without] * 2),
            ("twice pending", [whole] * 2, [whole]), ("twice pending without its id", [without] * 2, [whole]),
            ("twice in both", [whole] * 2, [without] * 2),
        ):
            with self.subTest(name):
                self.show_next(*({**row, "state": self.PENDING} for row in pending))
                self.show_next(*({**row, "state": self.OPEN} for row in working))
                self.assertEqual([order_id], await self.ask())

    async def test_two_rows_of_one_page_about_one_order_count_once_only_if_they_are_equal_in_all_fields(self):
        """
        Otherwise one of them is wrong, and nobody knows which. That one order is meant is seen by either of the two ids, and it
        is no matter which answer has the page, or whether the bot follows the order. A field counts too if the connector does
        not use it, or if it means the same to the bot, as the two words for an open order.
        """
        own = await self.new_order(amount="0.5")
        foreign = self.dialect._order_row(self.stand_in.orders[await self.place_elsewhere()])
        ids = {own.client_order_id, foreign["client_order_id"]}
        for name, whole in (("own", self.row(own)), ("foreign", foreign)):
            for word in (self.PENDING, self.OPEN):
                row, config = {**whole, "state": word}, whole["limit_order_config"]
                empty_answers = [()] if word == self.OPEN else []  # the pending ones are asked for first
                for changes in (
                    {"limit_order_config": {**config, "limit_price": 99.0}},
                    {"limit_order_config": {**config, "asset_quantity": 0.25}},
                    {"state": self.OPEN if word == self.PENDING else self.PENDING}, {"created_at": "2026-01-01T00:00:00Z"},
                    {"side": "sell"}, {"filled_asset_quantity": 0.1, "average_price": 99.0}, {"fee_charged": 0.5},
                    {"updated_at": "2026-01-01T00:00:00Z"}, {"symbol": "ETH-USD"}, {"id": None}, {"client_order_id": None},
                    {"client_order_id": str(uuid.uuid4())},
                ):
                    for rows in ((row, {**row, **changes}), ({**row, **changes}, row)):
                        with self.subTest(name, word=word, changes=changes, is_the_changed_one_first=rows[1] is row):
                            self.connector._throttler._task_logs.clear()  # without the real limits, or this test would wait
                            for page in (*empty_answers, rows):
                                self.show_next(*page)
                            await self.assert_no_list("says two different things about one order")
                with self.subTest(name, word=word, are_equal=True):
                    self.connector._throttler._task_logs.clear()
                    for page in ((row, row), ()) if word == self.PENDING else ((), (row, row)):
                        self.show_next(*page)
                    # The bot follows its own order, so that one is there also if neither answer has it.
                    self.assertCountEqual({own.client_order_id, whole["client_order_id"]}, await self.ask())
        self.connector._throttler._task_logs.clear()
        self.assertCountEqual(ids, await self.ask())
        self.assertEqual([self.CREATED], self.event_names)

    async def test_two_equal_rows_give_one_report_and_another_order_with_the_same_client_order_id_gives_its_own(self):
        """The base class counts two equal reports once by itself. So this looks at what it gets, and then at the result."""
        row = self.dialect._order_row(self.stand_in.orders[await self.place_elsewhere()])
        other = {**row, "id": str(uuid.uuid4())}
        for word in (self.PENDING, self.OPEN):
            with self.subTest(word):
                page, found = [{**shown, "state": word} for shown in (row, row, other)], []
                for look in (self.rows, self.ask):
                    for shown in (page, ()) if word == self.PENDING else ((), page):
                        self.show_next(*shown)
                    found.append(await look())
                reports, order_ids = found
                self.assertEqual([row["id"], other["id"]], [report.exchange_order_id for report in reports])
                self.assertEqual([row["client_order_id"]] * 2, order_ids)

    async def test_two_open_rows_that_only_the_pending_answer_shows_to_be_about_one_order_make_no_list(self):
        """
        Each of them has another one of the two ids. The pending row has both, so by it the one with the exchange order id gets
        its client order id. Only then the two are about one order, which would be in the list twice.
        """
        foreign = self.dialect._order_row(self.stand_in.orders[await self.place_elsewhere()])
        unknown = self.row(await self.order_of_unknown_outcome(amount="0.1"))
        for name, whole in (("foreign", foreign), ("of unknown outcome", unknown)):
            by_one_id = [{**whole, "state": self.OPEN, lacking: None} for lacking in ("client_order_id", "id")]
            for rows in (by_one_id, by_one_id[::-1]):
                with self.subTest(name, is_the_one_without_its_client_order_id_first=rows is by_one_id):
                    self.show_next({**whole, "state": self.PENDING})
                    self.show_next(*rows)
                    await self.assert_no_list("says two different things about one order")
        self.assertCountEqual([foreign["client_order_id"], unknown["client_order_id"]], await self.ask())

    async def test_a_pair_that_robinhood_does_not_have_is_an_error_and_no_empty_list(self):
        await self.new_order(amount="0.1")
        asked = len(self.lists())
        for trading_pair in ("btc-usd", "BTCUSD", "NO-PAIR"):
            with self.subTest(trading_pair):
                with self.assertRaises(PolledAnswerIncompleteError):
                    await self.ask(trading_pair)
        self.assertEqual(asked, len(self.lists()))

    async def test_an_order_with_the_same_client_order_id_and_another_exchange_order_id_is_another_order(self):
        """So it does not hide the one that the bot follows, if both answers lack that."""
        order = await self.new_order(amount="0.5")
        self.fill(order, "0.2", "99", fee="0.19")
        self.assertTrue(await self.read())
        other = self.row(order, id=str(uuid.uuid4()), state=self.OPEN)
        self.show_next()
        self.show_next(other)
        self.assertCountEqual(
            [order.exchange_order_id, other["id"]], [row.exchange_order_id for row in await self.rows()])
        self.show_next()
        self.show_next(other)
        self.assertEqual([order.client_order_id] * 2, await self.ask())

    async def test_an_order_that_comes_twice_with_one_filter_makes_the_answer_unreadable(self):
        """
        Before the second page the last order ends, and a new one comes to the front. So the second one is on both pages. That
        the pending ones have moved is seen too if all of them go on to open, so that the second answer has them once more.
        """
        self.dialect.PAGE_SIZE = 2
        request_page = self.connector._request_page
        for word, goes_on in ((self.PENDING, False), (self.PENDING, True), (self.OPEN, False)):
            with self.subTest(word, goes_on=goes_on):
                last, *others = [await self.place_elsewhere(word) for _ in range(3)]  # the list has the newest one first
                pages = []

                async def request_and_move(path_url, parameters):
                    answer = await request_page(path_url, parameters)
                    if parameters["state"] == word:
                        pages.append([row["client_order_id"] for row in answer["results"]])
                        if len(pages) == 1:
                            self.stand_in.end_order(last, RobinhoodDialect.CANCELED)
                            others.append(await self.place_elsewhere(word))
                        elif goes_on:
                            for order_id in others:
                                self.stand_in.orders[order_id].state = self.OPEN
                    return answer

                with patch.object(self.connector, "_request_page", request_and_move):
                    await self.assert_no_list(self.TWO_PAGES)
                self.assertEqual([[others[1], others[0]], [others[0]]], pages)
                self.assertCountEqual(others, await self.ask())
                for order_id in others:
                    self.stand_in.end_order(order_id, RobinhoodDialect.CANCELED)

    async def test_an_order_that_the_bot_follows_as_open_is_there_although_both_answers_lack_it(self):
        """
        MADE UP: that the filter "open" leaves out what is partly filled. The documentation does not say it. An order of
        somebody else is missing then, and nothing tells that.
        """
        known = await self.new_order(amount="0.5")
        self.fill(known, "0.2", "99", fee="0.19")
        self.assertTrue(await self.read())
        self.assert_open(known, OrderState.PARTIALLY_FILLED)
        unread, unknown = await self.new_order(amount="0.5"), await self.order_of_unknown_outcome(amount="0.5")
        other_pair = await self.new_order(amount="1", price="5", trading_pair="ETH-USD")
        for order, price in ((unread, "99"), (unknown, "99"), (other_pair, "5")):  # the bot has not read these fills yet
            self.fill(order, "0.1", price, fee="0.09")
        ended = await self.new_order(amount="0.1")
        self.assertEqual(ended.client_order_id, await self.cancel(ended))
        foreign, partly_filled = await self.place_elsewhere(), await self.place_elsewhere()
        self.stand_in.fill(partly_filled, "0.2", "100")

        rows = await self.rows()
        self.assertEqual({
            foreign: OrderState.OPEN, known.client_order_id: OrderState.PARTIALLY_FILLED,
            unread.client_order_id: OrderState.OPEN, unknown.client_order_id: OrderState.OPEN},
            {row.client_order_id: row.state for row in rows})
        (partial,) = [row for row in rows if row.client_order_id == known.client_order_id]
        self.assertEqual(
            (self.id_on_exchange(known), "BTC-USD", True, Decimal("0.2"), Decimal("19.8")),
            (partial.exchange_order_id, partial.trading_pair, partial.is_buy, partial.cumulative_base,
             partial.cumulative_quote))
        followed = [order.client_order_id for order in (known, unread, unknown)]
        self.assertCountEqual([foreign, *followed], await self.ask())
        self.assertEqual([other_pair.client_order_id], await self.ask("ETH-USD"))
        # If the filter gives such orders too, their rows are taken, also that of somebody else, and each order counts once. The
        # amount tells the row from what the bot follows, because the bot has not read this fill yet.
        self.fill(known, "0.1", "99", fee="0.09")
        partial_rows = self.row(known), self.dialect._order_row(self.stand_in.orders[partly_filled])
        self.show_next()
        self.show_next(*partial_rows)
        rows = await self.rows()
        self.assertEqual(Decimal("0.2"), known.executed_amount_base)
        self.assertEqual({
            known.client_order_id: (OrderState.PARTIALLY_FILLED, Decimal("0.3")),
            partly_filled: (OrderState.PARTIALLY_FILLED, Decimal("0.2")),
            unread.client_order_id: (OrderState.OPEN, 0), unknown.client_order_id: (OrderState.OPEN, 0)},
            {row.client_order_id: (row.state, row.cumulative_base) for row in rows})
        self.show_next()
        self.show_next(*partial_rows)
        self.assertCountEqual([partly_filled, *followed], await self.ask())

    async def test_an_order_whose_placing_is_not_answered_yet_is_there_too(self):
        self.patch(POLLED_CONSTANTS, "PLACE_ORDER_TIMEOUT", 2.5)  # both questions have to be answered before that
        self.stand_in.lose_next_answer(self.PLACE)
        order_id = self.start_order(amount="0.5")
        await self.until(lambda: order_id in self.stand_in.orders)
        self.stand_in.fill(order_id, "0.1", "99")  # so no filter shows it
        self.assertEqual([order_id], await self.ask())
        # Neither has the row of somebody else an exchange order id here. That does not make the two one order.
        foreign = self.order()["client_order_id"]
        without_id = {**self.dialect._order_row(self.stand_in.orders[order_id]), "id": None, "client_order_id": foreign}
        self.show_next()
        self.show_next({**without_id, "state": self.OPEN})
        self.assertCountEqual([order_id, foreign], await self.ask())
        self.assertTrue(self.connector.in_flight_orders[order_id].is_pending_create)
        self.assert_unknown(await self.outcome_of(order_id))

    async def test_what_a_row_with_another_pair_another_state_or_without_one_of_its_ids_does_to_the_answer(self):
        """
        Whichever of the two answers has it. The base class leaves out what is of another pair, and takes the other id if one of
        them is missing or cannot be used. All else makes the answer unreadable. The text of the error repeats nothing of the row,
        and no order changes.
        """
        order = await self.new_order(amount="0.1")
        row, before = self.row(order), order.to_json()
        other = {**row, "id": str(uuid.uuid4()), "client_order_id": str(uuid.uuid4())}
        own, no_client_id = order.client_order_id, f"{POLLED_CONSTANTS.NO_CLIENT_ID_MARKER}{other['id']}"
        for changes, expected in (
            ({"symbol": "ETH-USD"}, [own]),
            *(({"symbol": pair}, "does not say its pair as it has to") for pair in ("btc-usd", None, ["BTC-USD"])),
            *(({"state": word}, "has another state") for word in (*self.ENDED, "expired", None, self.dialect.account)),
            *(({"id": wrong}, [own, other["client_order_id"]]) for wrong in (None, "", "FAKE", self.dialect.account)),
            *(({"client_order_id": wrong}, [own, no_client_id]) for wrong in (None, "FAKE", f" {other['client_order_id']}")),
            ({"id": None, "client_order_id": None}, "has none of the two ids"),
            *(({"account_number": wrong}, "is not one of this account") for wrong in (None, "FAKE-ACCOUNT-second")),
        ):
            for is_in_the_second in (False, True):
                with self.subTest(changes=changes, is_in_the_second=is_in_the_second):
                    self.connector._throttler._task_logs.clear()  # without the real limits, which would make this test wait
                    if is_in_the_second:
                        self.show_next()
                    self.show_next(row, {**other, **changes})
                    if isinstance(expected, str):
                        await self.assert_no_list(expected)
                    else:
                        self.assertCountEqual(expected, await self.ask())
        self.assertEqual((before, [self.CREATED]), (order.to_json(), self.event_names))

    async def test_an_own_order_with_a_wrong_pair_or_without_a_usable_exchange_order_id_is_not_left_out(self):
        """The bot follows it as an open one of this pair. So there is an error, and no list that lacks it or has it twice."""
        order = await self.new_order(amount="0.1")
        before, exchange_id = order.to_json(), order.exchange_order_id
        for changes in (
            {"symbol": "ETH-USD"},
            *({"id": wrong} for wrong in (None, "", "FAKE", f" {exchange_id}", f"{exchange_id} ", f"{exchange_id}\n")),
        ):
            for is_in_the_second in (False, True):
                with self.subTest(changes=changes, is_in_the_second=is_in_the_second):
                    self.connector._throttler._task_logs.clear()  # without the real limits, which would make this test wait
                    if is_in_the_second:
                        self.show_next()
                    self.show_next(self.row(order, **changes))
                    await self.assert_no_list(self.TWO_PAGES)
        self.assertEqual([order.client_order_id], await self.ask())
        self.assertEqual((before, [self.CREATED]), (order.to_json(), self.event_names))

    async def test_a_page_that_fails_is_an_error_whichever_it_is(self):
        """Robinhood tells no total. So a page that lacks its rows is only seen because another one has named it before."""
        order_ids = [await self.place_elsewhere(word) for word in (self.PENDING, self.OPEN) for _ in range(3)]
        self.dialect.PAGE_SIZE = 2
        stand_in, change = self.stand_in, self.stand_in.change_next_answer
        no_next, no_row = "does not tell where it goes on", "has a page without a row"
        faults = [(page, *fault) for page in range(4) for fault in (
            ("HTTP 500", lambda: stand_in.refuse_next(self.LIST, 500, "server_error")),
            ("refused the key or the signature", lambda: stand_in.refuse_next(self.LIST, 401, "client_error")),
            ("cannot be read", lambda: stand_in.cut_next_answer(self.LIST)),
            ("does not have the documented form", lambda: change(self.LIST, results=None)),
            (no_next, lambda: change(self.LIST, next="")), (no_next, lambda: change(self.LIST, next=False)),
            (no_next, lambda: change(self.LIST, next=f"{stand_in.base_url}/?page=2")))]
        for first_page, last_page in ((0, 1), (2, 3)):
            faults += [
                (first_page, no_row, lambda: change(self.LIST, results=[])),
                (last_page, no_row, lambda: stand_in.truncate_next_list(self.LIST)),
                (last_page, no_next, lambda: change(self.LIST, next=f"{stand_in.base_url}/?cursor=2"))]
        for page, reason, fault in faults:
            with self.subTest(page=page, reason=reason):
                self.connector._throttler._task_logs.clear()  # without the real limits, which would make this test wait
                for _ in range(page):
                    change(self.LIST)  # a good page
                fault()
                await self.assert_no_list(reason)

        make_page = self.dialect._page

        def make_page_without_next(*args):
            status, answer = make_page(*args)
            del answer["next"]
            return status, answer

        self.connector._throttler._task_logs.clear()
        with patch.object(self.dialect, "_page", make_page_without_next):
            await self.assert_no_list(no_next)
        self.assertCountEqual(order_ids, await self.ask())

    async def test_two_hundred_ended_orders_in_the_history_cost_no_request_more(self):
        order = await self.new_order(amount="0.1")
        self.dialect.PAGE_SIZE = 2

        async def cost() -> int:
            asked = len(self.stand_in.requests)
            self.assertEqual([order.client_order_id], await self.ask())
            return len(self.stand_in.requests) - asked

        self.assertEqual(2, await cost())
        for number in range(200):
            ended = self.stand_in.place_order(str(uuid.uuid4()), "BTC-USD", "buy", "limit", "100", "0.1")
            ended.exchange_order_id = str(uuid.uuid4())
            self.stand_in.end_order(ended.client_order_id, self.ENDED[number % 3])
        self.assertEqual(2, await cost())

    async def test_the_open_orders_keep_to_the_wait_that_robinhood_wants_for_each_question_about_orders(self):
        clock = self.control_clocks()
        order = await self.new_order(amount="0.1")
        self.stand_in.refuse_next(self.LIST, 429, "client_error", retry_after="60")
        self.assertFalse(await self.read())
        asked, clock.passed = len(self.lists()), 59
        await self.assert_no_list("HTTP 429")
        self.assertEqual(asked, len(self.lists()))
        clock.passed = 61
        self.assertEqual([order.client_order_id], await self.ask())

        # And the other way round: the last page of the open orders is refused, and the status pass waits.
        for _ in range(2):
            await self.place()
        self.dialect.PAGE_SIZE = 2
        for _ in range(2):
            self.stand_in.change_next_answer(self.LIST)  # the pending ones and the first page of the open ones as they are
        self.stand_in.refuse_next(self.LIST, 429, "client_error", retry_after="60")
        await self.assert_no_list("HTTP 429")
        asked, clock.passed = len(self.lists()), 61 + 59
        self.assertFalse(await self.read())
        self.assertEqual(asked, len(self.lists()))
        clock.passed = 61 + 61
        await self.read()
        self.assertGreater(len(self.lists()), asked)
        self.assert_open(order)

    async def test_after_a_429_of_a_status_pass_the_next_page_is_not_asked_for(self):
        """The first page is still under way when the pass gets it."""
        order = await self.new_order(amount="0.1")
        request_page, passes, asked = self.connector._request_page, [], len(self.lists())

        async def request_while_a_pass_runs(*args):
            answer = await request_page(*args)
            if not passes:
                self.stand_in.refuse_next(self.LIST, 429, "client_error", retry_after="60")
                passes.append(await asyncio.ensure_future(self.read()))
            return answer

        with patch.object(self.connector, "_request_page", request_while_a_pass_runs):
            await self.assert_no_list("HTTP 429")
        self.assertEqual([False], passes)
        self.assertEqual(["pending", None], [query.get("state") for query in self.lists()[asked:]])  # None: that of the pass
        self.assert_open(order)
