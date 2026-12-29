"""Cancelling and the list of open orders. Only a list says that an order is cancelled, and no answer to a cancel does."""

import asyncio
import math
import uuid
from decimal import Decimal
from test.hummingbot.connector.exchange.robinhood.robinhood_dialect import RobinhoodDialect
from test.hummingbot.connector.exchange.robinhood.test_robinhood_unknown_outcome import (
    BUYING_POWER,
    UnknownOutcomeTestCase,
)
from typing import List, Optional
from unittest.mock import AsyncMock, patch

from hummingbot.connector.exchange.robinhood import robinhood_constants as CONSTANTS
from hummingbot.connector.exchange.robinhood.robinhood_exchange import RobinhoodExchange
from hummingbot.connector.utilities.polled_exchange import polled_constants as POLLED_CONSTANTS
from hummingbot.connector.utilities.polled_exchange.polled_errors import PolledAnswerIncompleteError
from hummingbot.connector.utilities.polled_exchange.polled_exchange_base import PolledOrderTracker
from hummingbot.core.data_type.cancellation_result import CancellationResult
from hummingbot.core.data_type.in_flight_order import InFlightOrder, OrderState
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
                self.assertEqual((asked, number), (len(self.lists()), len(self.cancelled_ids())))
                self.assertEqual(frozenset(), self.connector.accepted_cancellations)
                self.assertEqual(is_carried_out, self.word_on_exchange(order) == RobinhoodDialect.CANCELED)
                # That is only for reads: neither do they wait now, nor is the connector not ready.
                self.assertEqual((False, False), (self.connector._has_to_wait, self.connector._is_account_refused))
                if is_carried_out:
                    await self.assert_next_pass_ends(order)
                else:
                    self.assertTrue(await self.read())
                    self.assert_open(order)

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
        order = await self.new_order()
        self.fill(order, "0.4", "99", fee="0.38")
        self.stand_in.refuse_next(self.LIST, 429, "client_error", retry_after="60")
        self.assertFalse(await self.read())
        asked = len(self.lists())
        self.assertIsNone(await self.cancel(order))
        self.assertEqual(
            ([self.id_on_exchange(order)], RobinhoodDialect.CANCELED), (self.cancelled_ids(), self.word_on_exchange(order)))
        self.assertEqual(asked, len(self.lists()))
        self.assert_open(order)
        self.connector._no_orders_until = -math.inf  # the minute is over
        await self.read()
        self.assertEqual((OrderState.CANCELED, Decimal("0.4")), (order.current_state, order.executed_amount_base))
        self.assertEqual([self.CREATED, self.FILL, self.CANCELLED], self.event_names)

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

    async def test_the_usd_total_leaves_out_an_order_whose_cancel_was_accepted(self):
        """Its money can be back in the buying power before a list shows its end, and would count twice then."""
        order = await self.new_order()
        await self.connector._update_balances()
        self.assertEqual(BUYING_POWER + Decimal("100.95"), self.connector.get_balance("USD"))
        self.dialect.only_accepts_cancels_of.add(order.client_order_id)
        self.assertIsNone(await self.cancel(order))
        await self.connector._update_balances()
        self.assert_open(order)
        self.assertEqual(BUYING_POWER, self.connector.get_balance("USD"))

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
            CancellationResult(unknown.client_order_id, False)], await self.connector.cancel_all(10))
        self.assertEqual(["POST"] * 3 + ["GET"], [request.method for request in self.stand_in.requests[asked:]])
        self.assertCountEqual(
            [self.id_on_exchange(order) for order in (cancelled, still_open, filled)], self.cancelled_ids())
        self.assertEqual(
            [OrderState.CANCELED, OrderState.OPEN, OrderState.FILLED],
            [order.current_state for order in (cancelled, still_open, filled)])
        self.assertEqual(Decimal("0.5"), filled.executed_amount_base)

        self.assert_found(unknown)  # by the pass, so now it can be cancelled too
        self.assertEqual([
            CancellationResult(still_open.client_order_id, False, accepted=True),
            CancellationResult(unknown.client_order_id, True)], await self.connector.cancel_all(10))
        self.assertEqual([still_open.client_order_id], list(self.connector.in_flight_orders))


class TestOpenOrders(CancellingTestCase):
    async def test_it_reads_all_orders_of_the_pair_and_keeps_those_that_are_open(self):
        """Also those of somebody else. The filter for the state would leave out the ones that are partly filled."""
        own = await self.new_order(amount="0.1")
        words = {}
        for word in RobinhoodDialect.STATES:
            words[word] = (await self.place())["client_order_id"]
            self.stand_in.orders[words[word]].state = word
        other_pair = (await self.place(symbol="ETH-USD"))["client_order_id"]
        self.dialect.PAGE_SIZE = 2
        asked = len(self.lists())
        found = await self.connector._request_open_orders("BTC-USD")
        self.assertEqual({
            own.client_order_id: OrderState.OPEN, words["pending"]: OrderState.OPEN, words["open"]: OrderState.OPEN,
            words["partially_filled"]: OrderState.PARTIALLY_FILLED},
            {snapshot.client_order_id: snapshot.state for snapshot in found})
        self.assertEqual(4, len(found))
        queries = self.lists()[asked:]
        self.assertEqual([None, "2", "4", "6"], [query.pop("cursor", None) for query in queries])
        self.assertEqual([{"account_number": self.dialect.account, "symbol": "BTC-USD"}] * 4, queries)
        self.assertEqual(
            [other_pair], [snapshot.client_order_id for snapshot in await self.connector._request_open_orders("ETH-USD")])

    async def test_an_answer_with_a_missing_page_is_not_used(self):
        """
        Robinhood tells no total. A page that ends the list too early is seen because an order is missing that Robinhood has
        named before.
        """
        orders = [await self.new_order(amount="0.1") for _ in range(5)]
        before = [order.to_json() for order in orders]
        self.dialect.PAGE_SIZE = 2
        change, base_url = self.stand_in.change_next_answer, self.stand_in.base_url
        faults = [
            (page, name, fault) for page in range(3) for name, fault in (
                ("no word about the next page", lambda: change(self.LIST, next="")),
                ("False for the next page", lambda: change(self.LIST, next=False)),
                ("a next page without a cursor", lambda: change(self.LIST, next=f"{base_url}/?page=2")),
                ("an empty page that calls itself the last one", lambda: self.stand_in.truncate_next_list(self.LIST)))]
        faults.append((1, "the same page once more", lambda: change(self.LIST, next=f"{base_url}/?cursor=2")))
        faults.append((0, "the first page calls itself the last one", lambda: change(self.LIST, next=None)))
        for page, name, fault in faults:
            with self.subTest(page=page, fault=name):
                self.connector._throttler._task_logs.clear()  # without the real limits, which would make this test wait
                for _ in range(page):
                    change(self.LIST)  # a good page
                fault()
                with self.assertRaises(PolledAnswerIncompleteError):
                    await self.connector._request_open_orders("BTC-USD")
                self.assertEqual([], self.stand_in._faults)

        make_page = self.dialect._page

        def make_page_without_next(*args):
            status, answer = make_page(*args)
            del answer["next"]
            return status, answer

        with patch.object(self.dialect, "_page", make_page_without_next):
            with self.assertRaises(PolledAnswerIncompleteError):
                await self.connector._request_open_orders("BTC-USD")
        self.assertEqual((before, [self.CREATED] * 5), ([order.to_json() for order in orders], self.event_names))
        self.assertEqual(5, len(await self.connector._request_open_orders("BTC-USD")))

    async def test_an_order_in_a_state_that_is_not_known_can_be_open(self):
        """So the answer is not used, also if the order is one of somebody else. The word itself is not repeated."""
        await self.new_order(amount="0.1")
        order_id = (await self.place())["client_order_id"]
        for word in ("expired", self.dialect.account, None):
            with self.subTest(word):
                self.stand_in.orders[order_id].state = word
                with self.assertRaises(PolledAnswerIncompleteError) as caught:
                    await self.connector._request_open_orders("BTC-USD")
                self.assertNotIn(str(word), str(caught.exception))
