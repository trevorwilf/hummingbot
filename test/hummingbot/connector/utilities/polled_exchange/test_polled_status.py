"""The status pass: which orders it asks for, how one of unknown outcome is found, and what an answer or a failure changes."""

import asyncio
import math
import time
from dataclasses import replace
from decimal import Decimal
from test.hummingbot.connector.utilities.polled_exchange.plain_polled_exchange import (
    PlainPolledExchange,
    ReadingTestCase,
    trade_id_of,
    with_fingerprint,
)
from test.hummingbot.connector.utilities.polled_exchange.polled_stand_in import PlainDialect
from unittest.mock import patch

from hummingbot.connector.utilities.polled_exchange import polled_constants as CONSTANTS
from hummingbot.connector.utilities.polled_exchange.polled_errors import PolledAnswerIncompleteError, PolledRefusalError
from hummingbot.core.data_type.common import OrderType, TradeType
from hummingbot.core.data_type.in_flight_order import OrderState, OrderUpdate
from hummingbot.model.order import Order
from hummingbot.model.trade_fill import TradeFill

UNKNOWN = CONSTANTS.UNKNOWN_EXCHANGE_ORDER_ID
ORDER_PATH, PLACE_PATH, CHANGED_PATH = PlainDialect.ORDER_PATH, PlainDialect.PLACE_PATH, PlainDialect.CHANGED_ORDERS_PATH


class StatusTestCase(ReadingTestCase):
    async def place_without_arriving(self, **kwargs):
        """The exchange never gets the order, and the connector does not know that."""
        self.stand_in.refuse_next(PLACE_PATH, 503, "BUSY")
        order = await self.place(**kwargs)
        self.assertEqual(UNKNOWN, order.exchange_order_id)
        self.assertNotIn(order.client_order_id, self.stand_in.orders)
        return order

    def id_on_exchange(self, order):
        return self.stand_in.orders[order.client_order_id].exchange_order_id

    def register(self):
        """A copy of what the connector knows about the exchange order ids, in both directions."""
        return dict(self.connector._ids_of_orders), {
            exchange_order_id: set(owners) for exchange_order_id, owners in self.connector._owners_of_ids.items()}

    @property
    def is_initialized(self):
        return self.connector.status_dict["user_stream_initialized"]

    def hold_the_balances(self):
        """The exchange answers each request for the balances at once, but the answer arrives only after this event."""
        request_balances, may_arrive = self.connector._request_balances, asyncio.Event()

        async def request():
            balances = await request_balances()
            await may_arrive.wait()
            return balances

        self.patch(self.connector, "_request_balances", request)
        return may_arrive

    def start_a_pass(self):
        """A whole one: it asks for the balances and for the orders at the same time."""
        return asyncio.ensure_future(self.connector._status_polling_loop_fetch_updates())

    async def until_it_may_ask_again(self):
        """After HTTP 429."""
        self.assertTrue(self.connector._has_to_wait)
        await self.until(lambda: not self.connector._has_to_wait)

    async def failed_read_after_the_wait(self):
        """As if the wait after HTTP 429 was over, if there was one. That has tests of its own."""
        self.connector._no_orders_until = -math.inf
        self.assertFalse(await self.read())

    def single_orders_asked_for(self):
        """The client order id of each request about one order, in their order."""
        return [request.parameters["client_order_id"] for request in self.stand_in.requests_for(ORDER_PATH)]

    def another_id_for(self, order, exchange_order_id):
        """For a with block. Each report about this order has that exchange order id."""
        request = self.connector._request_order_snapshot

        async def mix_up(asked_for):
            snapshot = await request(asked_for)
            return replace(snapshot, exchange_order_id=exchange_order_id) if asked_for is order else snapshot

        return patch.object(self.connector, "_request_order_snapshot", mix_up)

    async def read_a_contradiction(self):
        """A pass that fails with one line about reports that contradict each other, and with no other error. Gives it."""
        with self.assertLogs(self.connector.logger(), level="ERROR") as logs:
            self.assertFalse(await self.read())
        [line] = [record.getMessage() for record in logs.records]
        self.assertIn("Reports about orders contradict each other", line)
        return line

    def assert_names(self, line, *pairs):
        """The line has each of these orders with that exchange order id, and no other one."""
        self.assertEqual(len(pairs), line.count("with the exchange order id"))
        for client_order_id, exchange_order_id in pairs:
            self.assertIn(f"{client_order_id!r} with the exchange order id {exchange_order_id!r}", line)

    def assert_recorded(self, order, last_status, *amounts):
        """The database has the order with its exchange order id and how it ended, and a fill for each of these amounts."""
        order_id = order.client_order_id
        with self.sql.get_new_session() as session:
            row = session.get(Order, order_id)
            self.assertIsNotNone(row)
            self.assertEqual((last_status, self.id_on_exchange(order)), (row.last_status, row.exchange_order_id))
            fills = session.query(TradeFill).filter(TradeFill.order_id == order_id).all()
            self.assertEqual([Decimal(amount) for amount in amounts], [fill.amount for fill in fills])
        self.assertEqual({}, self.recorder._missed_records)


class TestWhichOrdersAreRead(StatusTestCase):
    async def test_not_one_whose_placing_is_under_way(self):
        may_arrive = self.hold_the_answers()
        order_id = self.start_order()
        await self.until(lambda: self.answered)
        self.stand_in.fill(order_id, "0.5", "100", fee="0.1")
        order = self.connector.in_flight_orders[order_id]
        self.assertTrue(await self.read())
        status = await self.connector._request_order_status(order)
        self.assertEqual(OrderState.PENDING_CREATE, status.new_state)
        self.assertEqual((0, None, {}), (self.reads_of(), order.exchange_order_id, order.order_fills))
        may_arrive.set()
        await self.outcome_of(order_id)
        self.assertTrue(await self.read())
        self.assertEqual((1, Decimal("0.5")), (self.reads_of(order_id), order.executed_amount_base))

    async def test_not_one_that_was_refused_here(self):
        """5050 USD would be needed. The end of the order is reported a moment later, and it is still tracked until then."""
        order_id = self.start_order(amount="50")
        await asyncio.sleep(0)
        self.assertEqual({order_id}, self.connector._refused_orders)
        self.assertIn(order_id, self.connector.in_flight_orders)
        self.assertTrue(await self.read())
        self.assertEqual(0, self.reads_of())
        self.assertEqual(OrderState.FAILED, (await self.outcome_of(order_id)).current_state)

    async def test_each_open_order_once_per_pass_and_none_that_has_ended(self):
        ending, going_on = [(await self.place()).client_order_id for _ in range(2)]
        self.assertTrue(await self.read())
        self.assertEqual((1, 1), (self.reads_of(ending), self.reads_of(going_on)))
        self.stand_in.end_order(ending, PlainDialect.CANCELED)
        for _ in range(2):
            self.assertTrue(await self.read())
        self.assertEqual((2, 3), (self.reads_of(ending), self.reads_of(going_on)))

    async def test_two_passes_never_overlap_and_neither_does_a_question_about_one_order(self):
        order, request, under_way, most_at_once = await self.place(), self.connector._request_order_snapshot, [], []

        async def slow_request(order):
            under_way.append(order)
            most_at_once.append(len(under_way))
            await asyncio.sleep(0.02)
            snapshot = await request(order)
            under_way.pop()
            return snapshot

        self.patch(self.connector, "_request_order_snapshot", slow_request)
        self.stand_in.fill(order.client_order_id, "0.5", "100", fee="0.1")
        await asyncio.gather(
            self.connector._update_order_status(), self.connector._update_order_status(),
            self.connector._request_order_status(order), self.connector._all_trade_updates_for_order(order),
            self.connector._update_orders_fills([order]))
        self.assertEqual([1] * 5, most_at_once)
        self.assertEqual(1, self.event_names.count("OrderFilledEvent"))


class TestOrdersOfUnknownOutcome(StatusTestCase):
    async def test_one_is_found_by_its_client_order_id_and_holds_its_funds_until_the_next_balance(self):
        order = await self.place_with_unknown_outcome()
        order_id = order.client_order_id
        self.assertTrue(await self.read())
        self.assertEqual((self.id_on_exchange(order), OrderState.OPEN), (order.exchange_order_id, order.current_state))
        self.assertEqual(order.exchange_order_id, self.saved_orders()[order_id]["exchange_order_id"])
        self.assertEqual([order_id], list(self.connector._holds))
        await self.connector._update_balances()
        self.assertEqual({}, self.connector._holds)
        self.assertEqual(["BuyOrderCreatedEvent"], self.event_names)  # that was when it was placed
        self.assertEqual([], [request for request in self.stand_in.requests if UNKNOWN in request.target])
        self.assertEqual(1, len(self.sent_orders(order_id)))

    async def test_two_at_once_are_each_found_by_their_own_client_order_id(self):
        first = await self.place_with_unknown_outcome(amount="1")
        second = await self.place_with_unknown_outcome(amount="0.5")
        self.stand_in.fill(first.client_order_id, "0.2", "99", fee="0.1")
        self.stand_in.fill(second.client_order_id, "0.5", "98", fee="0.1")
        self.assertTrue(await self.read())
        self.assertNotEqual(first.exchange_order_id, second.exchange_order_id)
        for order, amount, state in (
                (first, "0.2", OrderState.PARTIALLY_FILLED), (second, "0.5", OrderState.FILLED)):
            self.assertEqual(
                (self.id_on_exchange(order), Decimal(amount), state),
                (order.exchange_order_id, order.executed_amount_base, order.current_state))

    async def test_one_whose_placing_answer_never_came_is_found_and_its_fill_is_booked_once(self):
        """The request arrives, its answer does not. The order fills while the connector still waits for that answer."""
        self.patch(CONSTANTS, "PLACE_ORDER_TIMEOUT", 1.0)
        self.stand_in.lose_next_answer(PLACE_PATH)
        order_id = self.start_order()
        await self.until(lambda: order_id in self.stand_in.orders)
        self.stand_in.fill(order_id, "0.5", "99", fee="0.1")
        self.assertTrue(await self.read())
        self.assertEqual(0, self.reads_of())
        order = await self.outcome_of(order_id)
        self.assertEqual((UNKNOWN, {}), (order.exchange_order_id, order.order_fills))
        for passes in (1, 2, 3):
            self.assertTrue(await self.read())
            self.assertEqual(passes, self.reads_of(order_id))
            self.assertEqual(
                (self.id_on_exchange(order), OrderState.PARTIALLY_FILLED), (order.exchange_order_id, order.current_state))
            self.assertEqual([trade_id_of(order_id, Decimal("0.5"))], list(order.order_fills))
            self.assertEqual(["BuyOrderCreatedEvent", "OrderFilledEvent"], self.event_names)
        self.assertEqual([order_id], [body["client_order_id"] for body in self.sent_orders()])

    async def test_the_exchange_order_id_of_another_order_is_not_taken(self):
        """
        Both would book the same fills. The other order can be open, or have ended a moment ago, or so long ago that the
        tracker has forgotten it.
        """
        for has_ended, is_forgotten in ((False, False), (True, False), (True, True)):
            with self.subTest(has_ended=has_ended, is_forgotten=is_forgotten):
                other = await self.place(amount="0.5")
                self.stand_in.fill(other.client_order_id, "0.5" if has_ended else "0.25", "100", fee="0.1")
                self.assertTrue(await self.read())
                self.assertEqual(has_ended, other.client_order_id not in self.connector.in_flight_orders)
                if is_forgotten:
                    self.connector._order_tracker._cached_orders.clear()
                    self.assertNotIn(other.client_order_id, self.connector._order_tracker.all_fillable_orders)
                order = await self.place_with_unknown_outcome(amount="0.5")
                self.stand_in.fill(order.client_order_id, "0.25", "100", fee="0.1")
                with self.another_id_for(order, other.exchange_order_id):
                    line = await self.read_a_contradiction()
                self.assert_names(
                    line, *((each.client_order_id, other.exchange_order_id) for each in (order, other)))
                self.assertEqual((UNKNOWN, {}), (order.exchange_order_id, order.order_fills))
                self.assertEqual((self.id_on_exchange(other), 1), (other.exchange_order_id, len(other.order_fills)))
                self.assertTrue(await self.read())
                self.assertEqual((self.id_on_exchange(order), 1), (order.exchange_order_id, len(order.order_fills)))

    async def test_after_a_restart_neither_is_that_of_an_order_that_was_not_read_since(self):
        """Nobody knows which of the two reports is the wrong one, so the other order gets its fill only from the next one."""
        order_id = (await self.place_with_unknown_outcome(amount="0.5")).client_order_id
        other_id = (await self.place(amount="0.5")).client_order_id
        self.stand_in.fill(other_id, "0.25", "100", fee="0.1")
        await self.restart()
        order, other = self.connector.in_flight_orders[order_id], self.connector.in_flight_orders[other_id]
        with self.another_id_for(order, other.exchange_order_id):
            line = await self.read_a_contradiction()
        self.assert_names(line, (order_id, other.exchange_order_id), (other_id, other.exchange_order_id))
        self.assertEqual([order_id, other_id], self.single_orders_asked_for())
        self.assertEqual((UNKNOWN, {}, {}), (order.exchange_order_id, order.order_fills, other.order_fills))
        self.assertTrue(await self.read())
        self.assertEqual((self.id_on_exchange(order), {}), (order.exchange_order_id, order.order_fills))
        self.assertEqual([trade_id_of(other_id, Decimal("0.25"))], list(other.order_fills))

    async def test_neither_is_that_of_an_order_that_was_saved_with_its_end(self):
        """Such an order does not come back with the next start. But its fills would be booked into the other order."""
        ended = await self.place(amount="0.5")
        order_id = (await self.place_with_unknown_outcome(amount="0.5")).client_order_id
        self.stand_in.hide_order(order_id)  # so nothing is saved after the end of the first order
        self.stand_in.fill(ended.client_order_id, "0.5", "100", fee="0.1")
        self.assertTrue(await self.read())
        self.assertEqual(
            [str(OrderState.FILLED.value), str(OrderState.OPEN.value)],
            [self.saved_orders()[each]["last_state"] for each in (ended.client_order_id, order_id)])
        await self.restart()
        self.assertEqual([order_id], list(self.connector.in_flight_orders))
        self.stand_in.hide_order(order_id, seconds=0)
        order = self.connector.in_flight_orders[order_id]
        with self.another_id_for(order, ended.exchange_order_id):
            line = await self.read_a_contradiction()
        self.assert_names(line, *((each, ended.exchange_order_id) for each in (order_id, ended.client_order_id)))
        self.assertEqual((UNKNOWN, OrderState.OPEN, {}), (order.exchange_order_id, order.current_state, order.order_fills))
        self.assertTrue(await self.read())
        self.assertEqual((self.id_on_exchange(order), OrderState.OPEN), (order.exchange_order_id, order.current_state))

    async def test_an_end_that_the_tracker_hears_of_tells_nobody_the_id_that_comes_with_it(self):
        """
        No order has this id yet, and it can even be the right one. But only a report can say so. Otherwise the next balance
        would end the hold of an order that nobody has found.
        """
        for state in (OrderState.CANCELED, OrderState.FILLED, OrderState.FAILED):
            with self.subTest(state):
                order = await self.place_with_unknown_outcome(amount="0.5")
                order_id, real_id = order.client_order_id, self.id_on_exchange(order)
                before = order.to_json(), self.saved_orders(), list(self.events)
                for exchange_order_id in ("E-other", real_id):
                    with self.assertLogs(self.connector.logger(), level="WARNING") as logs:
                        await self.update(order_id, state, exchange_order_id)
                    [line] = [record.getMessage() for record in logs.records]
                    self.assertIn(f"An end of order {order_id} ({state.name}) is not applied", line)
                await self.connector._update_balances()
                self.assertEqual((UNKNOWN, [order_id]), (order.exchange_order_id, list(self.connector._holds)))
                self.assertEqual(before, (order.to_json(), self.saved_orders(), self.events))
                self.assertTrue(await self.read())
                self.assertEqual((real_id, OrderState.OPEN), (order.exchange_order_id, order.current_state))
                await self.connector._update_balances()
                self.assertEqual({}, self.connector._holds)

    async def test_neither_is_one_that_another_order_got_through_the_tracker(self):
        """No report ever had it. The exchange does not show the other order."""
        for state in (OrderState.OPEN, OrderState.PARTIALLY_FILLED):
            with self.subTest(state):
                order = await self.place_with_unknown_outcome(amount="0.5")
                other = await self.place_with_unknown_outcome(amount="0.5")
                other_id, id_of_other = other.client_order_id, self.id_on_exchange(other)
                self.stand_in.hide_order(other_id)
                await self.update(other_id, state, id_of_other)
                self.assertEqual((id_of_other, state), (other.exchange_order_id, other.current_state))
                self.stand_in.fill(order.client_order_id, "0.25", "100", fee="0.1")
                with self.another_id_for(order, id_of_other):
                    line = await self.read_a_contradiction()
                self.assert_names(line, (order.client_order_id, id_of_other), (other_id, id_of_other))
                self.assertEqual((UNKNOWN, {}, OrderState.OPEN), (
                    order.exchange_order_id, order.order_fills, order.current_state))
                self.assertTrue(await self.read())
                self.assertEqual(
                    (self.id_on_exchange(order), Decimal("0.25")), (order.exchange_order_id, order.executed_amount_base))

    async def test_an_update_of_the_tracker_with_the_id_of_another_order_is_not_used(self):
        other = await self.place(amount="0.5")
        order = await self.place_with_unknown_outcome(amount="0.5")
        before = order.to_json(), other.to_json(), self.saved_orders(), list(self.events)
        for state in (OrderState.OPEN, OrderState.PARTIALLY_FILLED, OrderState.FILLED, OrderState.CANCELED,
                      OrderState.FAILED):
            with self.subTest(state):
                with self.assertLogs(self.connector.logger(), level="WARNING") as logs:
                    await self.update(order.client_order_id, state, other.exchange_order_id)
                [line] = [record.getMessage() for record in logs.records]
                if state in (OrderState.OPEN, OrderState.PARTIALLY_FILLED):
                    self.assertIn(f"An update of order {order.client_order_id} is not used", line)
                    self.assertIn("the exchange order id of another order", line)
                else:
                    self.assertIn(f"An end of order {order.client_order_id} ({state.name}) is not applied", line)
                self.assertEqual(before, (order.to_json(), other.to_json(), self.saved_orders(), self.events))
        self.assertTrue(await self.read())
        self.assertEqual(self.id_on_exchange(order), order.exchange_order_id)

    async def test_of_two_orders_that_were_saved_with_one_id_no_report_is_used(self):
        """Nothing here saves them like that. Both are sound by their fingerprints, and one of the two ids is wrong."""
        first_id, second_id = [(await self.place()).client_order_id for _ in range(2)]
        saved = self.saved_orders()
        shared_id = saved[first_id]["exchange_order_id"]
        with self.assertLogs(self.connector.logger(), level="ERROR") as logs:
            await self.restart_with({
                **saved, second_id: with_fingerprint({**saved[second_id], "exchange_order_id": shared_id})})
        [line] = [record.getMessage() for record in logs.records]
        self.assertIn(f"Order {second_id} comes with an exchange order id that cannot be right", line)
        first, second = self.connector.in_flight_orders[first_id], self.connector.in_flight_orders[second_id]
        for order in (first, second):
            self.stand_in.fill(order.client_order_id, "0.5", "100", fee="0.1")
        for _ in range(2):
            line = await self.read_a_contradiction()
            self.assert_names(
                line, (first_id, shared_id), (second_id, shared_id), (second_id, self.id_on_exchange(second)))
            self.assertEqual(({}, {}), (first.order_fills, second.order_fills))
            self.assertEqual([OrderState.OPEN] * 2, [first.current_state, second.current_state])
        # None of the two gets another id through the tracker. And an update with the id that both have can be about either,
        # also if it does not say a client order id.
        for order_id, exchange_order_id in (
                (second_id, "E-other"), (second_id, self.id_on_exchange(second)), (second_id, shared_id),
                (first_id, "E-other"), (first_id, shared_id), (None, shared_id)):
            with self.subTest(order_id=order_id, exchange_order_id=exchange_order_id):
                with self.assertLogs(self.connector.logger(), level="ERROR") as logs:
                    await self.update(order_id, OrderState.PARTIALLY_FILLED, exchange_order_id)
                [line] = [record.getMessage() for record in logs.records]
                self.assertIn(f"An update of order {order_id or first_id} is not used", line)
                for order in (first, second):
                    self.assertEqual((shared_id, OrderState.OPEN), (order.exchange_order_id, order.current_state))
        self.assertEqual({first_id, second_id}, set(self.connector.in_flight_orders))
        self.assertEqual([], self.events)

    async def test_an_update_that_says_only_the_id_of_one_order_is_about_that_order(self):
        first, second = [await self.place(amount="0.5") for _ in range(2)]
        await self.update(None, OrderState.PARTIALLY_FILLED, second.exchange_order_id)
        self.assertEqual((OrderState.OPEN, OrderState.PARTIALLY_FILLED), (first.current_state, second.current_state))

    async def test_an_answer_to_the_placing_with_the_id_of_another_order_leaves_the_outcome_unknown(self):
        """
        With that id both would book the same fills. So the order is looked up by its client order id, and gets its own one.
        The other order can still be open, or have ended so long ago that the tracker has forgotten it.
        """
        for is_forgotten in (False, True):
            with self.subTest(is_forgotten=is_forgotten):
                other = await self.place(amount="0.5")
                self.stand_in.fill(other.client_order_id, "0.5" if is_forgotten else "0.25", "100", fee="0.1")
                if is_forgotten:
                    self.assertTrue(await self.read())
                    self.connector._order_tracker._cached_orders.clear()
                self.stand_in.change_next_answer(PLACE_PATH, order_id=other.exchange_order_id)
                with self.assertLogs(self.connector.logger(), level="WARNING") as logs:
                    order = await self.place(amount="0.5")
                self.assertIn("the exchange order id of another order", "\n".join(logs.output))
                self.assertEqual((UNKNOWN, OrderState.OPEN), (order.exchange_order_id, order.current_state))
                self.assertIn(order.client_order_id, self.connector._holds)
                self.stand_in.fill(order.client_order_id, "0.25", "99", fee="0.1")
                self.assertTrue(await self.read())
                self.assertEqual(self.id_on_exchange(order), order.exchange_order_id)
                self.assertEqual(
                    ([Decimal(100)], [Decimal(99)]),
                    tuple([fill.fill_price for fill in each.order_fills.values()] for each in (other, order)))
                self.assertEqual(1, len(self.sent_orders(order.client_order_id)))

    async def test_an_answer_to_the_placing_of_an_order_that_has_left_the_tracker_enters_no_id(self):
        """Neither its own one nor that of an order that nobody has found yet. That one gets its id and its fill."""
        for is_own_id in (True, False):
            with self.subTest(is_own_id=is_own_id):
                unknown = await self.place_with_unknown_outcome(amount="0.5")
                self.stand_in.fill(unknown.client_order_id, "0.25", "100", fee="0.1")
                if not is_own_id:
                    self.stand_in.change_next_answer(PLACE_PATH, order_id=self.id_on_exchange(unknown))
                before = self.register()
                self.answered.clear()
                may_arrive = self.hold_the_answers()
                order_id = self.start_order(amount="0.5")
                await self.until(lambda: self.answered)
                self.connector.stop_tracking_order(order_id)
                may_arrive.set()
                await self.until(lambda: order_id not in self.connector._placing_in_progress)
                self.assertEqual(before, self.register())
                self.assertTrue(await self.read())
                self.assertEqual(
                    (self.id_on_exchange(unknown), Decimal("0.25")),
                    (unknown.exchange_order_id, unknown.executed_amount_base))
                self.assertNotIn(order_id, self.connector._ids_of_orders)

    async def test_a_refusal_of_the_placing_of_an_order_that_has_left_the_tracker_leaves_nothing_behind(self):
        """The order had left before its refusal arrived, so nobody reports its failure any more."""
        send_order, refused, may_arrive = self.connector._send_order, [], asyncio.Event()

        async def send(order):
            try:
                return await send_order(order)
            except PolledRefusalError:
                refused.append(order.client_order_id)
                await may_arrive.wait()
                raise

        self.patch(self.connector, "_send_order", send)
        self.stand_in.refuse_next(PLACE_PATH, 400, "NOT_ENOUGH_FUNDS")
        before, order_id = self.register(), self.start_order(amount="0.5")
        await self.until(lambda: refused)
        self.connector.stop_tracking_order(order_id)
        with self.assertNoLogs(self.connector.logger(), level="WARNING"):
            may_arrive.set()
            await self.until(lambda: order_id not in self.connector._placing_in_progress)  # the refusal is noted by then
            await self.until(lambda: not self.connector._refused_orders, seconds=5)
        self.assertEqual((before, []), (self.register(), self.events))
        self.assertNotIn(order_id, self.connector.in_flight_orders)

    async def test_neither_does_an_answer_about_one_order_that_leaves_the_tracker_while_it_is_asked_for(self):
        """The answer gives it the id of an order that is not shown yet. If it has filled there is the one line."""
        for filled in (None, "0.1"):
            with self.subTest(filled=filled):
                leaving = await self.place_with_unknown_outcome(amount="0.5")
                hidden = await self.place_with_unknown_outcome(amount="0.5")
                self.stand_in.fill(hidden.client_order_id, "0.25", "100", fee="0.1")
                self.stand_in.hide_order(hidden.client_order_id)
                if filled is not None:
                    self.stand_in.fill(leaving.client_order_id, filled, "100", fee="0.1")
                before = self.register()
                with self.another_id_for(leaving, self.id_on_exchange(hidden)):
                    request = self.connector._request_order_snapshot

                    async def request_while_it_leaves(order):
                        if order is leaving:
                            self.connector.stop_tracking_order(leaving.client_order_id)
                        return await request(order)

                    with patch.object(self.connector, "_request_order_snapshot", request_while_it_leaves):
                        # The other order is not shown, which is a warning.
                        with self.assertLogs(self.connector.logger(), level="WARNING") as logs:
                            self.assertTrue(await self.read())
                errors = [record.getMessage() for record in logs.records if record.levelname == "ERROR"]
                self.assertEqual(int(filled is not None), len(errors))
                for line in errors:
                    self.assertIn(
                        f"Order {leaving.client_order_id} has ended with a filled amount of 0, but now the exchange says "
                        f"{filled}", line)
                self.assertEqual((before, {}), (self.register(), leaving.order_fills))
                self.stand_in.hide_order(hidden.client_order_id, seconds=0)
                self.assertTrue(await self.read())
                self.assertEqual(
                    (self.id_on_exchange(hidden), Decimal("0.25")), (hidden.exchange_order_id, hidden.executed_amount_base))

    async def test_one_that_the_exchange_does_not_show_is_kept_and_named_once_per_interval(self):
        never_arrived, hidden = await self.place_without_arriving(), await self.place()
        self.stand_in.hide_order(hidden.client_order_id)
        with self.assertLogs(self.connector.logger(), level="WARNING") as logs:
            self.assertTrue(await self.read())
        self.assertEqual(2, len(logs.records))
        for order, record in zip((never_arrived, hidden), logs.records):
            self.assertIn(f"does not show order {order.client_order_id}", record.getMessage())
        with self.assertNoLogs(self.connector.logger(), level="WARNING"):
            for _ in range(3):
                self.assertTrue(await self.read())
        await self.connector._update_balances()
        self.assertEqual([never_arrived.client_order_id], list(self.connector._holds))
        for order in (never_arrived, hidden):
            self.assertEqual(OrderState.OPEN, order.current_state)
            self.assertIn(order.client_order_id, self.connector.in_flight_orders)
            self.assertIn(order.client_order_id, self.saved_orders())
            self.assertEqual(1, len(self.sent_orders(order.client_order_id)))
        self.assertEqual([], self.failed.event_log)
        self.patch(CONSTANTS, "MISSING_ORDER_WARNING_INTERVAL", 0.0)
        with self.assertLogs(self.connector.logger(), level="WARNING") as logs:
            self.assertTrue(await self.read())
        self.assertEqual(2, len(logs.records))

    async def test_one_that_is_shown_only_later_gets_what_has_happened_meanwhile(self):
        order = await self.place_with_unknown_outcome()
        self.stand_in.hide_order(order.client_order_id)
        self.stand_in.fill(order.client_order_id, "1", "99", fee="0.1")
        self.assertTrue(await self.read())
        self.assertEqual((UNKNOWN, OrderState.OPEN), (order.exchange_order_id, order.current_state))
        self.stand_in.hide_order(order.client_order_id, seconds=0)
        self.assertTrue(await self.read())
        self.assertEqual((self.id_on_exchange(order), OrderState.FILLED), (order.exchange_order_id, order.current_state))
        self.assertEqual(["BuyOrderCreatedEvent", "OrderFilledEvent", "BuyOrderCompletedEvent"], self.event_names)

    async def test_the_creation_of_one_whose_placing_was_never_answered_is_reported_first(self):
        """The bot was stopped before the answer. Without its creation the recorder would have no row for the order."""
        created, stopped = "BuyOrderCreatedEvent", []
        for filled, end, later, state in (
                (None, None, [], OrderState.OPEN),
                ("0.5", None, ["OrderFilledEvent"], OrderState.PARTIALLY_FILLED),
                ("1", None, ["OrderFilledEvent", "BuyOrderCompletedEvent"], OrderState.FILLED),
                (None, PlainDialect.CANCELED, ["OrderCancelledEvent"], OrderState.CANCELED),
                (None, PlainDialect.FAILED, ["MarketOrderFailureEvent"], OrderState.FAILED)):
            with self.subTest(filled=filled, end=end):
                self.answered.clear()
                may_arrive = self.hold_the_answers()
                order_id = self.start_order()
                await self.until(lambda: self.answered)
                stopped.append((self.connector, order_id, may_arrive))
                await self.restart()
                order = self.connector.in_flight_orders[order_id]
                self.assertEqual((OrderState.PENDING_CREATE, None), (order.current_state, order.exchange_order_id))
                if filled is not None:
                    self.stand_in.fill(order_id, filled, "100", fee="0.1")
                if end is not None:
                    self.stand_in.end_order(order_id, end)
                self.assertTrue(await self.read())
                self.assertEqual(
                    [created, *later], [type(event).__name__ for event in self.events if event.order_id == order_id])
                self.assertEqual((state, self.id_on_exchange(order)), (order.current_state, order.exchange_order_id))
                with self.sql.get_new_session() as session:
                    self.assertEqual(order.exchange_order_id, session.get(Order, order_id).exchange_order_id)
        for connector, order_id, may_arrive in stopped:
            may_arrive.set()
            await self.until(lambda: not connector.in_flight_orders[order_id].is_pending_create)

    async def test_an_id_that_became_known_but_could_not_be_saved_is_saved_by_the_next_pass(self):
        order = await self.place_with_unknown_outcome()
        order_id = order.client_order_id
        with self.without_saves(), self.assertLogs(self.connector.logger(), level="WARNING") as logs:
            self.assertTrue(await self.read())
        self.assertIn("The orders could not be saved (OperationalError)", "\n".join(logs.output))
        self.assertEqual(self.id_on_exchange(order), order.exchange_order_id)
        self.assertEqual(UNKNOWN, self.saved_orders()[order_id]["exchange_order_id"])
        self.assertTrue(await self.read())
        self.assertEqual(self.id_on_exchange(order), self.saved_orders()[order_id]["exchange_order_id"])

    async def test_an_end_that_could_not_be_saved_is_saved_by_the_next_pass_although_no_order_is_left(self):
        """The exchange has refused the order, so nobody asks for it. A restart must not bring it back as an open one."""
        self.stand_in.refuse_next(PLACE_PATH, 400, "NOT_ENOUGH_FUNDS")
        waiting, may_go_on = self.hold_the_rate_limit()
        order_id = self.start_order()
        await self.until(lambda: waiting)
        with self.without_saves():
            may_go_on.set()
            self.assertEqual(OrderState.FAILED, (await self.outcome_of(order_id)).current_state)
        self.assertEqual({}, self.connector._order_tracker.all_updatable_orders)
        self.assertEqual([order_id], list(self.saved_orders()))
        self.assertTrue(await self.read())
        self.assertEqual(({}, 0), (self.saved_orders(), self.reads_of()))

    async def test_an_answer_that_does_not_fit_the_order_changes_nothing(self):
        order = await self.place_with_unknown_outcome()
        before = order.to_json(), self.saved_orders(), dict(self.connector._holds)
        for text, changes in (
                ("another client order id", {"client_order_id": "another"}),
                ("another client order id", {"client_order_id": None}),
                ("does not say the exchange order id", {"order_id": None}),
                ("does not say the exchange order id", {"order_id": " "}),
                ("does not say the exchange order id", {"order_id": UNKNOWN}),
                ("another pair", {"pair": self.OTHER_PAIR}),
                ("another side", {"side": "sell"}),
                ("another side", {"side": "a new word"}),
                ("a word for the state", {"state": "a new word"})):
            with self.subTest(**changes):
                self.stand_in.change_next_answer(
                    ORDER_PATH, **{"state": "canceled", "filled_amount": "0.5", "filled_value": "50", **changes})
                with self.assertLogs(self.connector.logger(), level="ERROR") as logs:
                    self.assertFalse(await self.read())
                [line] = [record.getMessage() for record in logs.records]
                self.assertIn(order.client_order_id, line)
                self.assertIn(text, line)
                self.assertEqual(before, (order.to_json(), self.saved_orders(), dict(self.connector._holds)))
        self.assertTrue(await self.read())
        self.assertEqual(self.id_on_exchange(order), order.exchange_order_id)

    async def test_an_id_with_blanks_is_none_in_the_answer_to_the_placing_and_in_a_report_so_the_order_is_looked_up(self):
        for text in (" ", "   ", " E-1", "E-1 ", "\tE-1", "E-1\n"):
            with self.subTest(repr(text)):
                self.stand_in.change_next_answer(PLACE_PATH, order_id=text)
                order = await self.place(amount="0.1")
                self.assertEqual((UNKNOWN, OrderState.OPEN), (order.exchange_order_id, order.current_state))
                self.stand_in.change_next_answer(ORDER_PATH, order_id=text)
                with self.assertLogs(self.connector.logger(), level="ERROR") as logs:
                    self.assertFalse(await self.read())
                self.assertIn("does not say the exchange order id", "\n".join(logs.output))
                self.assertEqual(UNKNOWN, order.exchange_order_id)
                self.assertTrue(await self.read())
                self.assertEqual(self.id_on_exchange(order), order.exchange_order_id)
                self.assertEqual(1, len(self.sent_orders(order.client_order_id)))
                self.stand_in.end_order(order.client_order_id, PlainDialect.CANCELED)  # or it would be asked for first
                self.assertTrue(await self.read())


class TestKnownOrders(StatusTestCase):
    async def test_a_second_exchange_order_id_is_not_taken(self):
        order = await self.place()
        first_id = order.exchange_order_id
        self.stand_in.change_next_answer(ORDER_PATH, order_id="E-other", filled_amount="0.5", filled_value="50")
        line = await self.read_a_contradiction()
        self.assert_names(line, (order.client_order_id, first_id), (order.client_order_id, "E-other"))
        self.assertEqual((first_id, {}, OrderState.OPEN), (order.exchange_order_id, order.order_fills, order.current_state))
        self.assertTrue(await self.read())
        self.assertEqual(first_id, order.exchange_order_id)

    async def test_that_goes_for_an_order_that_somebody_starts_to_track_with_its_id_too(self):
        """By the inherited method. No report and no answer has ever named the order."""
        on_exchange = self.stand_in.place_order("an-id", self.PAIR, "buy", "limit", "100", "1")
        real_id = on_exchange.exchange_order_id
        self.connector.start_tracking_order(
            order_id="an-id", exchange_order_id=real_id, trading_pair=self.PAIR, trade_type=TradeType.BUY,
            price=Decimal(100), amount=Decimal(1), order_type=OrderType.LIMIT)
        order = self.connector.in_flight_orders["an-id"]
        self.stand_in.fill("an-id", "0.5", "100", fee="0.1")
        with self.another_id_for(order, "E-other"):
            line = await self.read_a_contradiction()
        self.assert_names(line, ("an-id", real_id), ("an-id", "E-other"))
        self.assertEqual((real_id, {}, []), (order.exchange_order_id, order.order_fills, self.events))
        self.assertTrue(await self.read())
        self.assertEqual((real_id, Decimal("0.5")), (order.exchange_order_id, order.executed_amount_base))
        # And no other order gets this id.
        unknown = await self.place_with_unknown_outcome()
        with self.another_id_for(unknown, real_id):
            self.assert_names(
                await self.read_a_contradiction(), ("an-id", real_id), (unknown.client_order_id, real_id))
        self.assertEqual(UNKNOWN, unknown.exchange_order_id)

    async def test_a_report_between_the_answer_to_the_placing_and_its_update_cannot_have_another_id(self):
        """The answer has named the order, but the tracker hears of it a moment later. The id counts from the answer on."""
        tracker = self.connector._order_tracker
        process = tracker._process_order_update
        for is_right in (False, True):
            with self.subTest(is_right=is_right):
                self.events.clear()
                held, may_go_on = [], asyncio.Event()

                async def hold_the_first_one(order_update):
                    held.append(order_update)
                    if len(held) == 1:
                        await may_go_on.wait()
                    await process(order_update)

                with patch.object(tracker, "_process_order_update", hold_the_first_one):
                    order_id = self.start_order(amount="0.5")
                    await self.until(lambda: held)
                    order, real_id = self.connector.in_flight_orders[order_id], held[0].exchange_order_id
                    self.assertEqual((OrderState.PENDING_CREATE, real_id), (order.current_state, order.exchange_order_id))
                    self.stand_in.fill(order_id, "0.25", "100", fee="0.1")
                    if is_right:
                        self.assertTrue(await self.read())
                    else:
                        with self.another_id_for(order, "E-other"):
                            line = await self.read_a_contradiction()
                        self.assert_names(line, (order_id, real_id), (order_id, "E-other"))
                        self.assertEqual(
                            (OrderState.PENDING_CREATE, real_id, {}, []),
                            (order.current_state, order.exchange_order_id, order.order_fills, self.events))
                    may_go_on.set()
                    await self.outcome_of(order_id)
                self.assertEqual(real_id, order.exchange_order_id)
                self.assertTrue(await self.read())
                self.assertEqual(["BuyOrderCreatedEvent", "OrderFilledEvent"], self.event_names)
                self.assertEqual(
                    (self.id_on_exchange(order), OrderState.PARTIALLY_FILLED, Decimal("0.25")),
                    (order.exchange_order_id, order.current_state, order.executed_amount_base))

    async def test_the_exchange_order_id_is_enough_if_the_answer_has_no_client_order_id(self):
        order = await self.place()
        self.stand_in.fill(order.client_order_id, "0.5", "100", fee="0.1")
        self.stand_in.change_next_answer(ORDER_PATH, client_order_id=None)
        self.assertTrue(await self.read())
        self.assertEqual(Decimal("0.5"), order.executed_amount_base)

    async def test_an_end_is_final(self):
        order = await self.place()
        self.stand_in.end_order(order.client_order_id, PlainDialect.CANCELED)
        self.assertTrue(await self.read())
        events = list(self.events)
        self.assertEqual(["BuyOrderCreatedEvent", "OrderCancelledEvent"], self.event_names)
        for state in (PlainDialect.OPEN, PlainDialect.PARTIALLY_FILLED, PlainDialect.CANCELED, PlainDialect.FAILED):
            with self.subTest(state), self.assertNoLogs(self.connector.logger(), level="WARNING"):
                self.report(order.client_order_id, state)
                self.assertEqual(OrderState.CANCELED, order.current_state)
                self.assertEqual(events, self.events)

    async def test_a_late_report_is_only_compared_with_the_amount_that_was_booked_and_changes_nothing(self):
        """
        That is 0.2 for 20 USD each time. A report that names more gives one line and no second one, also if it could never be
        true of the order. Any other one gives none, whatever else it says.
        """
        for has_line, base, value in (
                (False, "0.1", "10"), (False, "0.2", "30"), (False, "0.2", None), (False, "-1", "10"), (False, "NaN", "30"),
                (False, "sNaN", "30"), (False, "Infinity", "30"), (False, None, "30"), (True, "0.3", "19"),
                (True, "0.3", "20"), (True, "0.3", "30"), (True, "0.3", None), (True, "0.6", "60"),
                (True, "1E+999999999", None)):
            with self.subTest(base=base, value=value):
                order = await self.place(amount="0.5")
                order_id = order.client_order_id
                self.stand_in.fill(order_id, "0.2", "100", fee="0.1")
                self.stand_in.end_order(order_id, PlainDialect.CANCELED)
                self.assertTrue(await self.read())
                late = replace(
                    self.connector._snapshot_of(self.stand_in.dialect._order_row(self.stand_in.orders[order_id])),
                    cumulative_base=None if base is None else Decimal(base),
                    cumulative_quote=None if value is None else Decimal(value), average_price=None)
                before = order.to_json(), self.saved_orders(), list(self.events), self.register()
                expect_logs = self.assertLogs if has_line else self.assertNoLogs
                with expect_logs(self.connector.logger(), level="WARNING") as logs:
                    for _ in range(2):
                        self.assertTrue(self.connector._use_reports([(None, late)]))
                if has_line:
                    [line] = [record.getMessage() for record in logs.records]
                    self.assertEqual("ERROR", logs.records[0].levelname)
                    self.assertIn(
                        f"Order {order_id} has ended with a filled amount of 0.2, but now the exchange says {base}.", line)
                self.assertEqual(before, (order.to_json(), self.saved_orders(), self.events, self.register()))

    async def test_a_lookup_that_ends_after_the_order_has_left_the_tracker_leaves_nothing_behind(self):
        """
        The exchange answers with an error, says that it does not have the order, or never answers. An end of the order was
        dropped before, so it would be asked for again after a lookup that fails.
        """
        self.patch(PlainPolledExchange, "ORDER_POLL_INTERVAL", 1.0)
        request = self.connector._request_order_snapshot

        async def request_while_it_leaves(order):
            self.connector.stop_tracking_order(order.client_order_id)
            return await request(order)

        for name, set_up, is_complete in (
                ("an error", lambda order_id: self.stand_in.refuse_next(ORDER_PATH, 500, "INTERNAL"), False),
                ("not shown", self.stand_in.hide_order, True),
                ("no answer", lambda order_id: self.stand_in.lose_next_answer(ORDER_PATH), False)):
            with self.subTest(name):
                order_id = (await self.place(amount="0.1")).client_order_id
                await self.update(order_id, OrderState.CANCELED)
                self.assertEqual({order_id}, self.connector._dropped_ends)
                set_up(order_id)
                with patch.object(self.connector, "_request_order_snapshot", request_while_it_leaves):
                    with self.assertNoLogs(self.connector.logger(), level="WARNING"):
                        self.assertEqual(is_complete, await self.read())
                self.assertEqual(1, self.reads_of(order_id))
                self.assertEqual((set(), {}, {}), (
                    self.connector._dropped_ends, self.connector._missing_warned_at, self.connector._turns))

    async def test_an_answer_with_a_second_id_after_the_order_has_left_the_tracker_is_a_late_report_like_any_other(self):
        """Nobody follows the order any more, so its id is not compared. The pass is complete, and there is no line."""
        order = await self.place(amount="0.1")
        order_id, before = order.client_order_id, self.register()
        with self.another_id_for(order, "E-other"):
            request = self.connector._request_order_snapshot

            async def request_while_it_leaves(asked_for):
                self.connector.stop_tracking_order(order_id)
                return await request(asked_for)

            with patch.object(self.connector, "_request_order_snapshot", request_while_it_leaves):
                with self.assertNoLogs(self.connector.logger(), level="WARNING"):
                    self.assertTrue(await self.read())
        self.assertTrue(await self.read())
        self.assertEqual((1, before, {}, {}), (
            self.reads_of(order_id), self.register(), self.connector._turns, self.connector._missing_warned_at))

    async def test_an_end_that_the_tracker_hears_of_is_dropped_and_the_next_pass_ends_the_order_with_its_fills(self):
        for heard, end, state in (
                (OrderState.CANCELED, PlainDialect.CANCELED, OrderState.CANCELED),
                (OrderState.FILLED, None, OrderState.FILLED),
                (OrderState.FAILED, PlainDialect.CANCELED, OrderState.CANCELED)):
            for has_client_order_id in (True, False):
                with self.subTest(heard=heard, has_client_order_id=has_client_order_id):
                    self.events.clear()
                    order = await self.place(amount="0.5")
                    order_id = order.client_order_id
                    self.stand_in.fill(order_id, "0.5" if end is None else "0.2", "100", fee="0.1")
                    if end is not None:
                        self.stand_in.end_order(order_id, end)
                    before = order.to_json(), self.saved_orders(), dict(self.connector._holds), list(self.events)
                    with self.assertLogs(self.connector.logger(), level="WARNING") as logs:
                        await self.update(order_id if has_client_order_id else None, heard, order.exchange_order_id)
                    [line] = [record.getMessage() for record in logs.records]
                    named = order_id if has_client_order_id else order.exchange_order_id
                    self.assertIn(f"An end of order {named} ({heard.name}) is not applied", line)
                    self.assertEqual(
                        before, (order.to_json(), self.saved_orders(), dict(self.connector._holds), self.events))
                    self.assertIn(order_id, self.connector.in_flight_orders)
                    self.assertTrue(await self.read())
                    self.assertEqual((state, 1), (order.current_state, len(order.order_fills)))
                    self.assertEqual(["BuyOrderCreatedEvent", "OrderFilledEvent"], self.event_names[:2])
                    self.assertEqual(3, len(self.events))
                    self.assertNotIn(order_id, self.connector.in_flight_orders)

    async def test_the_method_of_the_tracker_that_changes_a_state_ends_no_order_without_a_report_either(self):
        """Whoever calls it by itself, with nothing that proves the end. The next pass has the fills and the end."""
        tracker = self.connector._order_tracker
        for state in (OrderState.CANCELED, OrderState.FILLED, OrderState.FAILED):
            with self.subTest(state):
                self.events.clear()
                order = await self.place(amount="0.5")
                order_id = order.client_order_id
                before = order.to_json(), self.saved_orders(), list(self.events)
                with self.assertLogs(self.connector.logger(), level="WARNING") as logs:
                    tracker.apply_state(order, OrderUpdate(
                        client_order_id=order_id, exchange_order_id=order.exchange_order_id, trading_pair=self.PAIR,
                        update_timestamp=self.now, new_state=state))
                [line] = [record.getMessage() for record in logs.records]
                self.assertIn(f"An end of order {order_id} ({state.name}) is not applied", line)
                self.assertEqual(before, (order.to_json(), self.saved_orders(), self.events))
                self.assertIn(order_id, self.connector.in_flight_orders)
                self.stand_in.fill(order_id, "0.5", "100", fee="0.1")
                self.assertTrue(await self.read())
                self.assertEqual((OrderState.FILLED, 1), (order.current_state, len(order.order_fills)))
                self.assertEqual(["BuyOrderCreatedEvent", "OrderFilledEvent", "BuyOrderCompletedEvent"], self.event_names)

    async def test_a_cancel_by_the_inherited_method_ends_the_order_only_with_the_report_of_the_next_pass(self):
        """The base class sends the end to the tracker by itself. The order can have filled before the cancel arrived."""
        order = await self.place()
        order_id = order.client_order_id
        self.stand_in.fill(order_id, "0.4", "100", fee="0.1")

        async def cancel(asked_for, tracked_order):
            self.stand_in.end_order(asked_for, PlainDialect.CANCELED)
            return True

        with patch.object(self.connector, "_place_cancel", cancel):
            with self.assertLogs(self.connector.logger(), level="WARNING") as logs:
                await self.connector._execute_order_cancel(order)
                await self.until(lambda: logs.records)
        [line] = [record.getMessage() for record in logs.records]
        self.assertIn(f"An end of order {order_id} (CANCELED) is not applied", line)
        self.assertEqual((OrderState.OPEN, {}), (order.current_state, order.order_fills))
        self.assertTrue(await self.read())
        self.assertEqual((OrderState.CANCELED, Decimal("0.4")), (order.current_state, order.executed_amount_base))
        self.assertEqual(["BuyOrderCreatedEvent", "OrderFilledEvent", "OrderCancelledEvent"], self.event_names)


class TestPassesThatFail(StatusTestCase):
    async def test_an_order_that_cannot_be_read_stops_no_other_one(self):
        first, second = await self.place(), await self.place()
        for order in (first, second):
            self.stand_in.fill(order.client_order_id, "0.5", "100", fee="0.1")
        self.stand_in.refuse_next(ORDER_PATH, 500, "INTERNAL")
        self.assertFalse(await self.read())
        self.assertEqual((Decimal(0), Decimal("0.5")), (first.executed_amount_base, second.executed_amount_base))
        self.assertTrue(await self.read())
        self.assertEqual(Decimal("0.5"), first.executed_amount_base)

    async def test_an_answer_about_another_order_is_a_second_report_of_that_one(self):
        """Asked for the first order, the exchange says that the second one is cancelled. Asked for that, it says filled."""
        first, second = await self.place(amount="0.5"), await self.place(amount="0.5")
        self.stand_in.fill(second.client_order_id, "0.5", "100", fee="0.1")
        request = self.connector._request_order_snapshot

        async def always_about_the_second(order):
            snapshot = await request(second)
            return snapshot if order is second else replace(
                snapshot, state=OrderState.CANCELED, cumulative_base=Decimal(0), cumulative_quote=Decimal(0))

        with patch.object(self.connector, "_request_order_snapshot", always_about_the_second):
            line = await self.read_a_contradiction()
        self.assert_names(line, (second.client_order_id, second.exchange_order_id))
        for order in (first, second):
            self.assertEqual((OrderState.OPEN, {}), (order.current_state, order.order_fills))
        self.assertTrue(await self.read())
        self.assertEqual((OrderState.OPEN, OrderState.FILLED), (first.current_state, second.current_state))

    async def test_such_an_answer_says_nothing_of_an_order_that_somebody_has_stopped_to_track_meanwhile(self):
        """
        Asked for the first order, the exchange answers about the second one, of which nobody knows the id yet. The second
        one gets its id and its fill all the same, and no line calls that a late fill of the first one.
        """
        request = self.connector._request_order_snapshot
        for place_the_first in (self.place, self.place_with_unknown_outcome):
            with self.subTest(place_the_first.__name__):
                first = await place_the_first(amount="0.5")
                second = await self.place_with_unknown_outcome(amount="0.5")
                self.stand_in.fill(second.client_order_id, "0.25", "100", fee="0.1")

                async def about_the_second_instead_of_the_first(order):
                    if order is not first:
                        return await request(order)
                    self.connector.stop_tracking_order(first.client_order_id)
                    return await request(second)

                with patch.object(self.connector, "_request_order_snapshot", about_the_second_instead_of_the_first):
                    with self.assertNoLogs(self.connector.logger(), level="WARNING"):
                        self.assertTrue(await self.read())
                self.assertNotIn(first.client_order_id, self.connector.in_flight_orders)
                self.assertEqual({}, first.order_fills)
                self.assertEqual(
                    (self.id_on_exchange(second), Decimal("0.25"), OrderState.PARTIALLY_FILLED),
                    (second.exchange_order_id, second.executed_amount_base, second.current_state))

    async def test_an_answer_about_an_order_that_has_ended_is_none_about_the_open_one_that_was_asked_for(self):
        """
        The open order is not read by that, so the pass is not complete, and a question about its state gets no answer. The
        order that has ended still has its one line, because the answer names more of it than was booked.
        """
        ended, order = await self.place(amount="0.5"), await self.place(amount="0.5")
        ended_id, order_id = ended.client_order_id, order.client_order_id
        self.stand_in.end_order(ended_id, PlainDialect.CANCELED)
        self.assertTrue(await self.read())
        self.assertEqual([order_id], list(self.connector.in_flight_orders))
        self.stand_in.fill(order_id, "0.25", "100", fee="0.1")
        before = order.to_json(), ended.to_json(), self.saved_orders(), list(self.events), self.register()
        with self.assertLogs(self.connector.logger(), level="WARNING") as logs:
            self.stand_in.change_next_answer(ORDER_PATH, client_order_id=ended_id)
            self.assertFalse(await self.read())
            for question in (self.connector._request_order_status, self.connector._all_trade_updates_for_order):
                self.stand_in.change_next_answer(ORDER_PATH, client_order_id=ended_id)
                with self.assertRaises(PolledAnswerIncompleteError):
                    await question(order)
        late, *not_read = [record.getMessage() for record in logs.records]
        self.assertIn(f"Order {ended_id} has ended with a filled amount of 0, but now the exchange says 0.25", late)
        self.assertEqual(3, len(not_read))
        for line in not_read:
            self.assertIn(f"Order {order_id} could not be read (The answer has another client order id", line)
        self.assertEqual(
            before, (order.to_json(), ended.to_json(), self.saved_orders(), self.events, self.register()))
        self.assertTrue(await self.read())
        self.assertEqual((OrderState.PARTIALLY_FILLED, Decimal("0.25")), (order.current_state, order.executed_amount_base))

    async def test_an_id_that_is_no_text_spoils_no_other_report(self):
        """JSON can have a list there. No order can be looked up by one."""
        first, second = [await self.place(amount="0.5") for _ in range(2)]
        for number, changes in enumerate((
                {"order_id": []}, {"order_id": {"a": []}}, {"client_order_id": []}, {"client_order_id": [], "order_id": []}),
                start=1):
            with self.subTest(**changes):
                for order in (first, second):
                    self.stand_in.fill(order.client_order_id, "0.1", "100", fee="0.1")
                self.stand_in.change_next_answer(ORDER_PATH, **changes)  # that is the one about the first order
                with self.assertLogs(self.connector.logger(), level="ERROR") as logs:
                    self.assertFalse(await self.read())
                self.assertEqual(1, len(logs.records))
                self.assertEqual((number - 1, number), (len(first.order_fills), len(second.order_fills)))
                self.assertTrue(await self.read())
                self.assertEqual((number, number), (len(first.order_fills), len(second.order_fills)))

    async def test_no_error_says_anything_about_the_order(self):
        """Of an answer with HTTP 429 nobody reads the body, which has the code."""
        order = await self.place()
        before = order.to_json()
        for status, code, known_code in (
                (400, "ANY", "ANY"), (404, "SOMETHING_ELSE", "SOMETHING_ELSE"), (429, "TOO_MANY", "not known"),
                (500, "INTERNAL", "INTERNAL"), (503, "BUSY", "BUSY")):
            with self.subTest(status=status):
                self.connector._no_orders_until = -math.inf  # the wait after HTTP 429 has a test of its own
                self.stand_in.refuse_next(ORDER_PATH, status, code)
                with self.assertLogs(self.connector.logger(), level="WARNING") as logs:
                    self.assertFalse(await self.read())
                self.assertIn(f"HTTP {status}, code {known_code}", "\n".join(logs.output))
                self.assertEqual(before, order.to_json())
        self.stand_in.cut_next_answer(ORDER_PATH)
        self.assertFalse(await self.read())
        self.stand_in.stop()
        self.assertFalse(await self.read())
        self.stand_in.start()
        self.assertEqual(before, order.to_json())
        self.assertTrue(await self.read())
        self.assertEqual([order.client_order_id], list(self.connector.in_flight_orders))

    async def test_after_too_many_requests_it_waits_and_then_goes_on_with_the_orders_that_it_has_left_out(self):
        orders = [await self.place(amount="0.1") for _ in range(3)]
        first, second, third = [order.client_order_id for order in orders]
        for order in orders:
            self.stand_in.fill(order.client_order_id, "0.05", "100", fee="0.1")
        self.patch(PlainPolledExchange, "ORDER_POLL_INTERVAL", 1.0)
        self.stand_in.refuse_next(ORDER_PATH, 429, "TOO_MANY", retry_after="1")
        for _ in range(3):  # a pass in the meantime is not complete, and asks for nothing
            self.assertFalse(await self.read())
        self.assertEqual((1, 1), (self.reads_of(), self.reads_of(first)))
        self.assertEqual([OrderState.OPEN] * 3, [order.current_state for order in orders])
        await self.until_it_may_ask_again()
        self.assertTrue(await self.read())
        asked = [(request.parameters["client_order_id"], moment) for request, moment
                 in zip(self.stand_in.requests, self.stand_in.moments) if request.path == ORDER_PATH]
        self.assertEqual([first, second, third, first], [order_id for order_id, _ in asked])
        self.assertGreater(asked[1][1] - asked[0][1], 0.9)  # what Retry-After says, less what the clock is not exact
        self.assertEqual([Decimal("0.05")] * 3, [order.executed_amount_base for order in orders])

    async def test_it_waits_as_long_as_the_exchange_says_but_at_least_half_an_interval_and_at_most_five_minutes(self):
        """A date says nothing without the clock of the exchange. Then it is half of the interval of 10 seconds too."""
        await self.place()
        for said, seconds in (
                (None, 5), ("0", 5), ("4", 5), ("30", 30), ("86400", 300), ("-30", 5), ("soon", 5),
                ("Wed, 21 Oct 2099 07:28:00 GMT", 5)):
            with self.subTest(said):
                self.stand_in.refuse_next(ORDER_PATH, 429, "TOO_MANY", retry_after=said)
                asked_at = time.monotonic()
                await self.failed_read_after_the_wait()
                waits_until = self.connector._no_orders_until
                self.assertLessEqual(asked_at + seconds, waits_until)
                self.assertLessEqual(waits_until, time.monotonic() + seconds)

    async def test_it_waits_as_long_if_only_the_head_of_that_answer_arrives(self):
        """
        It has the status and Retry-After. Then the connection ends, or nothing comes any more. The wait counts from the
        arrival of the head, and the pass does not wait for the body, which would take the 10 seconds of a request.
        """
        first, second = await self.place(), await self.place()
        for is_closed in (True, False):
            with self.subTest(is_closed=is_closed):
                reads, asked_at = self.reads_of(), time.monotonic()
                self.stand_in.refuse_next(
                    ORDER_PATH, 429, "TOO_MANY", retry_after="60", has_body=False, is_closed=is_closed)
                with self.assertLogs(self.connector.logger(), level="WARNING") as logs:
                    await self.failed_read_after_the_wait()
                self.assertLess(time.monotonic() - asked_at, 5)
                self.assertIn("HTTP 429", "\n".join(logs.output))
                self.assertLessEqual(asked_at + 60, self.connector._no_orders_until)
                self.assertLess(self.connector._no_orders_until, asked_at + 65)
                self.assertFalse(await self.read())
                for order in (first, second):
                    with self.assertRaises(PolledRefusalError):
                        await self.connector._request_order_status(order)
                self.assertEqual(reads + 1, self.reads_of())
        self.connector._no_orders_until = -math.inf
        self.assertTrue(await self.read())

    async def test_it_waits_as_long_if_the_body_of_that_answer_breaks_off(self):
        """The head announces the whole body, and the connection ends in the middle of it."""
        order = await self.place()
        self.stand_in.fill(order.client_order_id, "0.5", "100", fee="0.1")
        self.stand_in.refuse_next(ORDER_PATH, 429, "TOO_MANY", retry_after="60", is_broken_off=True)
        asked_at = time.monotonic()
        with self.assertLogs(self.connector.logger(), level="WARNING") as logs:
            self.assertFalse(await self.read())
        self.assertIn("HTTP 429", "\n".join(logs.output))
        self.assertLessEqual(asked_at + 60, self.connector._no_orders_until)
        self.assertLessEqual(self.connector._no_orders_until, time.monotonic() + 60)
        self.assertFalse(await self.read())
        self.assertEqual((1, OrderState.OPEN, {}), (self.reads_of(), order.current_state, order.order_fills))
        self.connector._no_orders_until = -math.inf
        self.assertTrue(await self.read())
        self.assertEqual(Decimal("0.5"), order.executed_amount_base)

    async def test_while_it_waits_a_question_about_one_order_asks_for_nothing_either(self):
        order = await self.place()
        self.stand_in.fill(order.client_order_id, "0.5", "100", fee="0.1")
        self.stand_in.refuse_next(ORDER_PATH, 429, "TOO_MANY")
        for question in (self.connector._request_order_status, self.connector._all_trade_updates_for_order):
            for _ in range(2):
                with self.assertRaises(PolledRefusalError) as raised:
                    await question(order)
                self.assertEqual(429, raised.exception.status)
        self.connector._has_read_failed = False
        await self.connector._update_orders_fills([order])
        self.assertTrue(self.connector._has_read_failed)
        self.assertEqual((1, OrderState.OPEN, {}), (self.reads_of(), order.current_state, order.order_fills))
        self.connector._no_orders_until = -math.inf
        self.assertEqual(OrderState.PARTIALLY_FILLED, (await self.connector._request_order_status(order)).new_state)
        self.assertEqual((2, Decimal("0.5")), (self.reads_of(), order.executed_amount_base))

    async def test_a_request_without_an_answer_does_not_hold_up_the_pass_for_ever(self):
        first, second = await self.place(), await self.place()
        self.stand_in.fill(second.client_order_id, "0.5", "100", fee="0.1")
        # Each request has this long, also the one about the second order, which a busy machine can answer late.
        self.patch(PlainPolledExchange, "ORDER_POLL_INTERVAL", 2.0)
        self.stand_in.drop_next_request(ORDER_PATH)
        self.assertFalse(await asyncio.wait_for(self.read(), timeout=5))
        self.assertEqual((OrderState.OPEN, Decimal("0.5")), (first.current_state, second.executed_amount_base))
        self.assertTrue(await self.read())

    async def test_after_a_refusal_of_the_key_no_new_order_is_accepted_until_the_account_can_be_read(self):
        order = await self.place()
        self.stand_in.refuse_next(ORDER_PATH, *PlainDialect.BAD_SIGNATURE)
        self.assertFalse(await self.read())
        self.assertEqual(OrderState.OPEN, order.current_state)
        self.assertFalse(self.connector.status_dict["account_balance"])
        self.assertEqual(OrderState.FAILED, (await self.place()).current_state)
        self.assertIn("refuses the key", self.failed.event_log[-1].error_message)
        await self.connector._update_balances()
        self.assertTrue(self.connector.status_dict["account_balance"])
        self.assertEqual(OrderState.OPEN, (await self.place()).current_state)

    async def test_balances_that_were_asked_for_before_the_key_was_refused_do_not_take_the_refusal_back(self):
        """The pass asks for both at the same time. The exchange refuses the key for the order, and then the balances arrive."""
        await self.place()
        may_arrive = self.hold_the_balances()
        self.stand_in.refuse_next(ORDER_PATH, *PlainDialect.BAD_SIGNATURE)
        passing = self.start_a_pass()
        await self.until(lambda: self.connector._is_account_refused)
        may_arrive.set()
        await passing
        self.assertTrue(self.connector._are_balances_good)
        self.assertFalse(self.connector.status_dict["account_balance"])
        refused = await self.place()
        self.assertEqual((OrderState.FAILED, []), (refused.current_state, self.sent_orders(refused.client_order_id)))
        self.assertIn("refuses the key", self.failed.event_log[-1].error_message)
        await self.connector._update_balances()
        self.assertTrue(self.connector.status_dict["account_balance"])
        self.assertEqual(OrderState.OPEN, (await self.place()).current_state)

    async def test_the_balance_is_settling_while_an_order_cannot_be_read_but_not_while_one_is_not_shown(self):
        order = await self.place()
        await self.connector._status_polling_loop_fetch_updates()
        self.assertFalse(self.connector.is_balance_settling)
        self.stand_in.refuse_next(ORDER_PATH, 500, "INTERNAL")
        await self.connector._status_polling_loop_fetch_updates()
        self.assertTrue(self.connector.is_balance_settling)
        self.stand_in.hide_order(order.client_order_id)
        await self.connector._status_polling_loop_fetch_updates()
        self.assertFalse(self.connector.is_balance_settling)

    async def test_the_balance_is_settling_as_soon_as_a_part_of_the_pass_has_failed(self):
        """The pass goes on with the other orders. And that the next one has begun does not make anything good again."""
        first, second = await self.place(), await self.place()
        await self.start_a_pass()
        self.assertFalse(self.connector.is_balance_settling)
        request, waiting, may_go_on = self.connector._request_order_snapshot, [], asyncio.Event()

        async def hold_the_second_one(order):
            if order is second:
                waiting.append(order)
                await may_go_on.wait()
            return await request(order)

        async def start_and_wait_for_the_second_one():
            waiting.clear()
            may_go_on.clear()
            passing = self.start_a_pass()
            await self.until(lambda: waiting)
            return passing

        self.patch(self.connector, "_request_order_snapshot", hold_the_second_one)
        for path in (ORDER_PATH, PlainDialect.BALANCES_PATH):
            with self.subTest(path=path):
                self.stand_in.refuse_next(path, 500, "INTERNAL")
                failing = await start_and_wait_for_the_second_one()
                await self.until(lambda: self.connector.is_balance_settling, seconds=5)
                self.assertFalse(failing.done())
                may_go_on.set()
                await failing
                self.assertTrue(self.connector.is_balance_settling)
                complete = await start_and_wait_for_the_second_one()
                self.assertTrue(self.connector.is_balance_settling)
                may_go_on.set()
                await complete
                self.assertFalse(self.connector.is_balance_settling)
        self.assertEqual([OrderState.OPEN] * 2, [first.current_state, second.current_state])

    async def test_so_it_is_if_a_request_for_the_balances_fails_that_no_pass_has_made(self):
        """It is made because a hold can end. Another one that works ends the hold, but only a pass reads the orders too."""
        await self.connector.start_network()
        await self.one_status_pass()
        self.assertFalse(self.connector.is_balance_settling)
        self.stand_in.refuse_next(PlainDialect.BALANCES_PATH, 500, "INTERNAL")
        order = await self.place()
        await self.until(lambda: not self.connector._are_balances_good, seconds=5)
        self.assertEqual(
            ([order.client_order_id], True), (list(self.connector._holds), self.connector.is_balance_settling))
        await self.connector._update_balances()
        self.assertEqual(({}, True), (self.connector._holds, self.connector.is_balance_settling))
        await self.one_status_pass()
        self.assertFalse(self.connector.is_balance_settling)


class TestReadiness(StatusTestCase):
    async def test_a_second_pass_does_not_hide_that_the_first_one_has_failed(self):
        """The first order cannot be read. While the pass still waits for the second one, somebody starts another pass."""
        for _ in range(2):
            await self.place()
        await self.restart()
        request, asked, may_arrive = self.connector._request_order_snapshot, [], asyncio.Event()

        async def hold_the_second_one(order):
            asked.append(order)
            if len(asked) == 2:
                await may_arrive.wait()
            return await request(order)

        self.patch(self.connector, "_request_order_snapshot", hold_the_second_one)
        self.stand_in.refuse_next(ORDER_PATH, 500, "INTERNAL")
        first = self.start_a_pass()
        await self.until(lambda: len(asked) == 2)
        second = self.start_a_pass()
        await asyncio.sleep(0.05)
        may_arrive.set()
        await first
        self.assertEqual((True, False), (self.connector.is_balance_settling, self.is_initialized))
        await second
        self.assertEqual((False, True), (self.connector.is_balance_settling, self.is_initialized))
        self.assertEqual(4, len(asked))

    async def test_after_a_restart_it_takes_one_complete_pass_of_balances_and_orders(self):
        await self.place()
        await self.restart()
        self.assertTrue(self.connector._has_read_balances)
        self.assertFalse(self.is_initialized)
        await self.connector.start_network()
        for path in (ORDER_PATH, PlainDialect.BALANCES_PATH):
            self.stand_in.refuse_next(path, 500, "INTERNAL")
            await self.one_status_pass()
            self.assertFalse(self.is_initialized)
            self.assertFalse(self.connector.ready)
        await self.one_status_pass()
        self.assertTrue(self.is_initialized)
        await self.until(lambda: self.connector.ready)
        # A later failure does not take it back.
        self.stand_in.refuse_next(ORDER_PATH, 500, "INTERNAL")
        await self.one_status_pass()
        self.assertTrue(self.is_initialized)

    async def test_an_order_that_the_exchange_does_not_show_does_not_keep_the_connector_from_being_ready(self):
        order_id = (await self.place_without_arriving()).client_order_id
        await self.restart()
        self.assertFalse(self.is_initialized)
        await self.start_until_ready()
        self.assertEqual([order_id], list(self.connector.in_flight_orders))
        self.assertEqual([order_id], list(self.connector._holds))


class TestQuestionsAboutOneOrder(StatusTestCase):
    async def test_the_status_of_an_order_comes_after_its_fills(self):
        order = await self.place_with_unknown_outcome()
        self.stand_in.fill(order.client_order_id, "0.5", "100", fee="0.1")
        status = await self.connector._request_order_status(order)
        self.assertEqual(
            (order.client_order_id, self.id_on_exchange(order), self.PAIR, OrderState.PARTIALLY_FILLED),
            (status.client_order_id, status.exchange_order_id, status.trading_pair, status.new_state))
        self.assertEqual(Decimal("0.5"), order.executed_amount_base)

    async def test_a_status_from_before_the_placing_was_answered_does_not_take_the_order_back(self):
        """Who has asked for it can hand it on much later. The next pass would report the order as created once more."""
        may_arrive = self.hold_the_answers()
        order_id = self.start_order()
        await self.until(lambda: self.answered)
        order = self.connector.in_flight_orders[order_id]
        status = await self.connector._request_order_status(order)
        self.assertEqual(OrderState.PENDING_CREATE, status.new_state)
        may_arrive.set()
        await self.outcome_of(order_id)
        for filled, state in ((None, OrderState.OPEN), ("0.5", OrderState.PARTIALLY_FILLED)):
            with self.subTest(state):
                if filled is not None:
                    self.stand_in.fill(order_id, filled, "100", fee="0.1")
                    self.assertTrue(await self.read())
                await self.connector._order_tracker.process_order_update(status)
                self.assertEqual(state, order.current_state)
                self.assertTrue(await self.read())
                self.assertEqual(state, order.current_state)
        self.assertEqual(["BuyOrderCreatedEvent", "OrderFilledEvent"], self.event_names)

    async def test_the_status_of_an_order_that_is_not_shown_is_the_one_it_has(self):
        order = await self.place()
        self.stand_in.fill(order.client_order_id, "0.5", "100", fee="0.1")
        for state in (OrderState.OPEN, OrderState.PARTIALLY_FILLED):
            self.stand_in.hide_order(order.client_order_id)
            self.assertEqual(state, (await self.connector._request_order_status(order)).new_state)
            self.stand_in.hide_order(order.client_order_id, seconds=0)
            self.assertTrue(await self.read())
        self.stand_in.refuse_next(ORDER_PATH, 500, "INTERNAL")
        with self.assertRaises(PolledRefusalError):  # this says nothing, so it is no status
            await self.connector._request_order_status(order)

    async def test_an_answer_with_the_id_of_another_order_is_an_error_and_no_status(self):
        other = await self.place(amount="0.5")
        order = await self.place_with_unknown_outcome(amount="0.5")
        self.stand_in.fill(order.client_order_id, "0.25", "100", fee="0.1")
        for question in (self.connector._request_order_status, self.connector._all_trade_updates_for_order):
            with self.another_id_for(order, other.exchange_order_id):
                with self.assertRaises(PolledAnswerIncompleteError):
                    await question(order)
            self.assertEqual((UNKNOWN, {}), (order.exchange_order_id, order.order_fills))
        self.assertEqual(OrderState.PARTIALLY_FILLED, (await self.connector._request_order_status(order)).new_state)
        self.assertEqual(self.id_on_exchange(order), order.exchange_order_id)

    async def test_the_fills_of_an_order_are_booked_when_they_are_given_back(self):
        order = await self.place(TradeType.SELL)
        self.stand_in.fill(order.client_order_id, "0.5", "100", fee="0.1")
        [fill] = await self.connector._all_trade_updates_for_order(order)
        self.assertEqual(Decimal("0.5"), order.executed_amount_base)
        self.connector._order_tracker.process_trade_update(fill)
        self.assertEqual((Decimal("0.5"), 1), (order.executed_amount_base, self.event_names.count("OrderFilledEvent")))
        self.stand_in.fill(order.client_order_id, "0.5", "101", fee="0.1")
        await self.connector._update_orders_fills([order])
        self.assertEqual((Decimal(1), OrderState.FILLED), (order.executed_amount_base, order.current_state))

    async def test_the_answers_about_several_orders_are_compared_before_a_fill_is_booked(self):
        """Both answers have the same exchange order id. The first one alone would look right."""
        first, second = [await self.place_with_unknown_outcome(amount="0.5") for _ in range(2)]
        for order in (first, second):
            self.stand_in.fill(order.client_order_id, "0.25", "100", fee="0.1")
        shared_id = self.id_on_exchange(second)
        with self.another_id_for(first, shared_id):
            with self.assertLogs(self.connector.logger(), level="ERROR") as logs:
                await self.connector._update_orders_fills([first, second])
        [line] = [record.getMessage() for record in logs.records]
        self.assert_names(line, (first.client_order_id, shared_id), (second.client_order_id, shared_id))
        for order in (first, second):
            self.assertEqual((UNKNOWN, {}), (order.exchange_order_id, order.order_fills))
        await self.connector._update_orders_fills([first, second])
        for order in (first, second):
            self.assertEqual(
                (self.id_on_exchange(order), Decimal("0.25")), (order.exchange_order_id, order.executed_amount_base))

    async def test_an_order_that_is_called_not_found_is_read_like_any_other_one(self):
        """The bot was stopped before the placing was answered. The recorder has the order with its fill and its end."""
        may_arrive, stopped = self.hold_the_answers(), self.connector
        order_id = self.start_order()
        await self.until(lambda: self.answered)
        await self.restart()
        tracker = self.connector._order_tracker
        for _ in range(tracker.lost_order_count_limit + 1):
            await tracker.process_order_not_found(order_id)
        await self.connector._update_lost_orders_status()
        self.assertEqual(([], 0), (self.events, self.reads_of()))
        order = self.connector.in_flight_orders[order_id]
        self.stand_in.fill(order_id, "0.5", "100", fee="0.1")
        self.stand_in.end_order(order_id, PlainDialect.CANCELED)
        for _ in range(2):
            self.assertTrue(await self.read())
            self.assertEqual(["BuyOrderCreatedEvent", "OrderFilledEvent", "OrderCancelledEvent"], self.event_names)
            self.assert_recorded(order, "OrderCancelled", "0.5")
        may_arrive.set()
        await self.until(lambda: not stopped.in_flight_orders[order_id].is_pending_create)


class PlainExchangeWithAList(PlainPolledExchange):
    """It can ask for all orders that have changed since a time, in one request."""

    async def _request_changed_snapshots(self, since):
        answer = await self._ask_for_account(CHANGED_PATH, params={"since": repr(since)})
        if len(answer["orders"]) != answer["total"]:
            raise PolledAnswerIncompleteError("The list lacks some of the orders that have changed.")
        return [self._snapshot_of(row) for row in answer["orders"]]


class TestTheListOfChangedOrders(StatusTestCase):
    CONNECTOR = PlainExchangeWithAList

    async def orders_asked_for(self):
        """One pass that works. Gives the orders that were asked for one by one, in this order."""
        before = self.reads_of()
        self.assertTrue(await self.read())
        return self.single_orders_asked_for()[before:]

    def times_asked_since(self):
        return [float(request.parameters["since"]) for request in self.stand_in.requests_for(CHANGED_PATH)]

    async def test_then_only_the_orders_of_unknown_outcome_and_one_further_in_turn_are_asked_for(self):
        first, second, third = [(await self.place(amount="0.1")).client_order_id for _ in range(3)]
        missing = (await self.place_without_arriving(amount="0.1")).client_order_id
        await asyncio.sleep(0.05)  # so the next list begins after the last change
        self.assertEqual([missing], await self.orders_asked_for())  # the first list has the other three
        for further in (first, second, third, first):  # the missing one was asked for last each time
            self.assertEqual([further, missing], await self.orders_asked_for())
        self.assertEqual(5, len(self.times_asked_since()))

    async def test_an_order_of_unknown_outcome_does_not_take_the_turn_of_the_further_one(self):
        """Each pass gets no further than its first order: the exchange has too many requests then."""
        known = (await self.place(amount="0.1")).client_order_id
        missing = (await self.place_without_arriving(amount="0.1")).client_order_id
        await asyncio.sleep(0.05)  # so the next list begins after the last change
        self.assertEqual([missing], await self.orders_asked_for())
        for _ in range(4):
            self.stand_in.refuse_next(ORDER_PATH, 429, "TOO_MANY")
            await self.failed_read_after_the_wait()
        self.assertEqual([missing, known, missing, known, missing], self.single_orders_asked_for())

    async def test_an_order_whose_end_was_dropped_is_asked_for_in_the_next_pass_whoever_has_the_turn(self):
        """Also if the tracker has heard only its exchange order id. If it cannot be read then, the pass after that asks."""
        orders = [await self.place(amount="0.1") for _ in range(3)]
        first, second, third = [order.client_order_id for order in orders]
        await asyncio.sleep(0.05)  # so the next list begins after the last change
        self.assertEqual([], await self.orders_asked_for())  # the first list has all three
        await self.update(third, OrderState.CANCELED)
        await self.update(None, OrderState.FILLED, orders[1].exchange_order_id)
        self.assertEqual([first, second, third], await self.orders_asked_for())
        self.assertEqual([first], await self.orders_asked_for())  # each of the others was asked for once
        await self.update(third, OrderState.FAILED)
        self.stand_in.refuse_next(ORDER_PATH, 500, "INTERNAL")
        self.stand_in.refuse_next(ORDER_PATH, 500, "INTERNAL")
        self.assertFalse(await self.read())
        self.assertEqual([second, third], self.single_orders_asked_for()[-2:])
        self.assertEqual([first, third], await self.orders_asked_for())
        self.assertEqual([second], await self.orders_asked_for())
        self.assertEqual([OrderState.OPEN] * 3, [order.current_state for order in orders])

    async def test_each_order_has_its_turn_although_a_new_one_comes_with_each_pass(self):
        """The list has each new order in the pass after its placing, and from the next pass on it waits for its turn."""
        orders, asked = [], []
        for _ in range(5):
            orders.append((await self.place(amount="0.1")).client_order_id)
            await asyncio.sleep(0.05)  # so the list after the next one begins after this placing
            asked += await self.orders_asked_for()
        self.assertEqual([orders[0], orders[1], orders[0], orders[2]], asked)

    async def test_a_list_that_lacks_orders_is_not_used_and_the_next_one_has_what_was_left_out(self):
        in_turn, left_out = await self.place(), await self.place()
        await asyncio.sleep(0.05)  # so the next lists begin after both placings
        self.assertEqual([], await self.orders_asked_for())
        self.stand_in.fill(left_out.client_order_id, "0.5", "100", fee="0.1")
        self.stand_in.truncate_next_list(CHANGED_PATH)
        with self.assertLogs(self.connector.logger(), level="ERROR") as logs:
            self.assertFalse(await self.read())
        self.assertIn("The list of the changed orders could not be read", "\n".join(logs.output))
        self.assertEqual((1, 0), (self.reads_of(in_turn.client_order_id), self.reads_of(left_out.client_order_id)))
        self.assertEqual({}, left_out.order_fills)
        self.assertEqual([in_turn.client_order_id], await self.orders_asked_for())
        self.assertEqual((Decimal("0.5"), 1), (left_out.executed_amount_base, len(left_out.order_fills)))
        _, truncated, complete = self.times_asked_since()
        self.assertEqual(truncated, complete)

    async def test_of_a_list_that_mixes_up_the_ids_of_two_orders_no_report_about_them_is_used(self):
        """
        Either both orders have the exchange order id of the second one, or the first order has both ids. By the wrong row
        the first order would get the fill of the second one, and end. It does not matter which row comes first. The next
        list goes back as far, and has what is true.
        """
        request = self.connector._request_changed_snapshots
        for is_id_shared, is_wrong_first in ((True, True), (True, False), (False, True), (False, False)):
            with self.subTest(is_id_shared=is_id_shared, is_wrong_first=is_wrong_first):
                first = await self.place_with_unknown_outcome(amount="0.5")
                second = await self.place_with_unknown_outcome(amount="0.5")
                self.stand_in.fill(second.client_order_id, "0.5", "100", fee="0.1")

                async def mix_up(since):
                    rows = {snapshot.client_order_id: snapshot for snapshot in await request(since)}
                    of_first, of_second = rows[first.client_order_id], rows[second.client_order_id]
                    wrong = replace(of_second, client_order_id=first.client_order_id)
                    right = of_second if is_id_shared else of_first
                    return [wrong, right] if is_wrong_first else [right, wrong]

                with patch.object(self.connector, "_request_changed_snapshots", mix_up):
                    line = await self.read_a_contradiction()
                # If the list does not show the second order, that is asked for, and says its id too.
                id_of_first, id_of_second = self.id_on_exchange(first), self.id_on_exchange(second)
                self.assert_names(
                    line, (first.client_order_id, id_of_second), (second.client_order_id, id_of_second),
                    *(() if is_id_shared else ((first.client_order_id, id_of_first),)))
                for order in (first, second):
                    self.assertEqual(
                        (UNKNOWN, OrderState.OPEN, {}), (order.exchange_order_id, order.current_state, order.order_fills))
                self.assertTrue(await self.read())
                self.assertEqual(
                    (id_of_first, OrderState.OPEN, {}), (first.exchange_order_id, first.current_state, first.order_fills))
                self.assertEqual(
                    (id_of_second, OrderState.FILLED, 1),
                    (second.exchange_order_id, second.current_state, len(second.order_fills)))
                mixed_up, right = self.times_asked_since()[-2:]
                self.assertEqual(mixed_up, right)

    async def test_an_order_that_is_reported_as_cancelled_and_as_filled_in_one_pass_stays_as_it_is(self):
        """
        Whichever row comes first, and also if the two rows differ in nothing but the state. The other order in that list is
        not involved.
        """
        request = self.connector._request_changed_snapshots
        less = {"cumulative_base": Decimal("0.25"), "cumulative_quote": Decimal(25)}
        for is_cancelled_first, others in ((True, less), (False, less), (True, {}), (False, {})):
            with self.subTest(is_cancelled_first=is_cancelled_first, others=others):
                self.events.clear()
                order, other = await self.place(amount="0.5"), await self.place(amount="0.5")
                for each in (order, other):
                    self.stand_in.fill(each.client_order_id, "0.5", "100", fee="0.1")

                async def say_both(since):
                    rows = {snapshot.client_order_id: snapshot for snapshot in await request(since)}
                    filled = rows[order.client_order_id]
                    cancelled = replace(filled, state=OrderState.CANCELED, **others)
                    both = [cancelled, filled] if is_cancelled_first else [filled, cancelled]
                    return [*both, rows[other.client_order_id]]

                with patch.object(self.connector, "_request_changed_snapshots", say_both):
                    line = await self.read_a_contradiction()
                self.assert_names(line, (order.client_order_id, order.exchange_order_id))
                self.assertEqual((OrderState.OPEN, {}), (order.current_state, order.order_fills))
                self.assertIn(order.client_order_id, self.connector.in_flight_orders)
                self.assertEqual((OrderState.FILLED, 1), (other.current_state, len(other.order_fills)))
                self.assertTrue(await self.read())
                self.assertEqual((OrderState.FILLED, Decimal("0.5")), (order.current_state, order.executed_amount_base))
                self.assertEqual(
                    ["BuyOrderCreatedEvent", "OrderFilledEvent", "BuyOrderCompletedEvent"],
                    [type(event).__name__ for event in self.events if event.order_id == order.client_order_id])

    async def test_two_equal_reports_of_one_order_in_one_list_are_used_once(self):
        """Also if both have a fee that is no number. Decimal calls no NaN equal to another one, and one kind is an error."""
        order, request = await self.place(), self.connector._request_changed_snapshots
        for number, fee in enumerate(("0.1", "NaN", "sNaN", "Infinity"), start=1):
            with self.subTest(fee=fee):
                self.stand_in.fill(order.client_order_id, "0.1", "100", fee="0.1")

                async def say_it_twice(since):
                    rows = await request(since) + await request(since)
                    return [replace(row, cumulative_fee=Decimal(fee)) for row in rows]

                with patch.object(self.connector, "_request_changed_snapshots", say_it_twice):
                    self.assertTrue(await self.read())
                self.assertEqual(
                    (Decimal("0.1") * number, number), (order.executed_amount_base, len(order.order_fills)))
                self.assertEqual(["BuyOrderCreatedEvent"] + ["OrderFilledEvent"] * number, self.event_names)

    async def test_a_row_without_a_client_order_id_is_about_the_order_that_another_row_gives_its_id_to(self):
        """The order is of unknown outcome, so only the list says whose id that is. It can say the same twice, or not."""
        request = self.connector._request_changed_snapshots
        for state, is_nameless_first in (
                (OrderState.CANCELED, True), (OrderState.CANCELED, False), (OrderState.FILLED, True),
                (OrderState.FILLED, False)):
            with self.subTest(state=state, is_nameless_first=is_nameless_first):
                order = await self.place_with_unknown_outcome(amount="0.5")
                self.stand_in.fill(order.client_order_id, "0.5", "100", fee="0.1")

                async def say_both(since):
                    [filled] = [row for row in await request(since) if row.client_order_id == order.client_order_id]
                    nameless = replace(filled, client_order_id=None, state=state)
                    return [nameless, filled] if is_nameless_first else [filled, nameless]

                with patch.object(self.connector, "_request_changed_snapshots", say_both):
                    if state is OrderState.FILLED:
                        self.assertTrue(await self.read())
                    else:
                        line = await self.read_a_contradiction()
                        self.assert_names(line, (order.client_order_id, self.id_on_exchange(order)))
                        self.assertEqual(
                            (UNKNOWN, OrderState.OPEN, {}),
                            (order.exchange_order_id, order.current_state, order.order_fills))
                self.assertTrue(await self.read())
                self.assertEqual(
                    (self.id_on_exchange(order), OrderState.FILLED, 1),
                    (order.exchange_order_id, order.current_state, len(order.order_fills)))

    async def test_rows_that_contradict_each_other_about_an_order_of_somebody_else_count_too(self):
        """If its ids are mixed up, it can be one of ours. What the list says of the other order is used all the same."""
        order, request = await self.place(), self.connector._request_changed_snapshots
        foreign = self.stand_in.place_order("of-somebody-else", self.PAIR, "buy", "limit", "100", "1")
        self.stand_in.hide_order("of-somebody-else")  # the list has it only as it is changed below
        row = self.connector._snapshot_of(self.stand_in.dialect._order_row(foreign))
        of_foreign = "of-somebody-else", foreign.exchange_order_id
        for number, (one, other, names) in enumerate((
                ({}, {"exchange_order_id": "E-2"}, (of_foreign, ("of-somebody-else", "E-2"))),
                ({}, {"client_order_id": "another"}, (of_foreign, ("another", foreign.exchange_order_id))),
                ({}, {"state": OrderState.CANCELED}, (of_foreign,)),
                ({"client_order_id": None}, {"client_order_id": None, "state": OrderState.CANCELED},
                 ((None, foreign.exchange_order_id),)),
                # A number that is none, and that Decimal does not compare. It must not stop the pass.
                ({"cumulative_quote": Decimal("sNaN")}, {}, (of_foreign,)),
                ({}, {"average_price": Decimal("sNaN")}, (of_foreign,)),
                ({"cumulative_base": Decimal("sNaN")}, {"cumulative_base": Decimal("sNaN")}, ()),
                ({"client_order_id": ""}, {"client_order_id": "", "exchange_order_id": "E-2"}, ())), start=1):
            with self.subTest(one=one, other=other):
                await asyncio.sleep(0.05)  # the clock of Windows can show the same time for some milliseconds
                self.stand_in.fill(order.client_order_id, "0.1", "100", fee="0.1")

                async def add_both(since):
                    return [replace(row, **one), *await request(since), replace(row, **other)]

                with patch.object(self.connector, "_request_changed_snapshots", add_both):
                    if names:
                        self.assert_names(await self.read_a_contradiction(), *names)
                    else:  # the same twice, or two orders that have no client order id
                        self.assertTrue(await self.read())
                self.assertEqual(number, len(order.order_fills))
                self.assertTrue(await self.read())
                before, after = self.times_asked_since()[-2:]
                self.assertEqual(bool(names), before == after)

    async def test_a_row_that_names_no_order_spoils_no_other_one_but_the_next_list_goes_back_as_far(self):
        order, request = await self.place(), self.connector._request_changed_snapshots
        for number, ids in enumerate(
                ((None, None), ([], {}), (None, UNKNOWN), (" ", None), (UNKNOWN, " ")), start=1):
            with self.subTest(ids=ids):
                self.stand_in.fill(order.client_order_id, "0.1", "100", fee="0.1")

                async def add_it(since):
                    rows = await request(since)
                    return [replace(rows[0], client_order_id=ids[0], exchange_order_id=ids[1]), *rows]

                with patch.object(self.connector, "_request_changed_snapshots", add_it):
                    with self.assertLogs(self.connector.logger(), level="ERROR") as logs:
                        self.assertFalse(await self.read())
                self.assertIn("It does not say which order it is about", "\n".join(logs.output))
                self.assertEqual(number, len(order.order_fills))
                self.assertTrue(await self.read())
                before, after = self.times_asked_since()[-2:]
                self.assertEqual(before, after)

    async def test_a_late_report_of_an_order_that_has_ended_books_nothing_and_gives_one_error_line(self):
        """
        Another order is still open, so the list is asked for. The tracker can have forgotten the order. The same report comes
        twice, and then one that names even more. If the list shows only the exchange order id, that finds no order that has
        ended: there is no line, and the first report that names the client order id still gives it.
        """
        going_on, request = await self.place(amount="0.1"), self.connector._request_changed_snapshots
        for has_client_order_id, is_forgotten in ((True, False), (False, False), (True, True)):
            with self.subTest(has_client_order_id=has_client_order_id, is_forgotten=is_forgotten):
                self.events.clear()
                order = await self.place(amount="0.5")
                order_id, on_exchange = order.client_order_id, self.stand_in.orders[order.client_order_id]
                self.stand_in.fill(order_id, "0.2", "100", fee="0.1")
                self.stand_in.end_order(order_id, PlainDialect.CANCELED)
                self.assertTrue(await self.read())
                self.assertEqual(["BuyOrderCreatedEvent", "OrderFilledEvent", "OrderCancelledEvent"], self.event_names)
                if is_forgotten:
                    self.connector._order_tracker._cached_orders.clear()
                before = order.to_json(), self.saved_orders(), list(self.events)

                async def ask_for_the_list(since):
                    rows = await request(since)
                    return rows if has_client_order_id else [replace(row, client_order_id=None) for row in rows]

                expect_logs = self.assertLogs if has_client_order_id else self.assertNoLogs
                with patch.object(self.connector, "_request_changed_snapshots", ask_for_the_list):
                    with expect_logs(self.connector.logger(), level="WARNING") as logs:
                        for later in ("0.1", None, "0.1"):
                            if later is not None:
                                on_exchange.is_ended = False  # it was called cancelled before all fills were reported
                                self.stand_in.fill(order_id, later, "98", fee="0.1")
                                self.stand_in.end_order(order_id, PlainDialect.CANCELED)
                            self.connector._changes_since = 0.0  # so each list has the order
                            self.assertTrue(await self.read())
                self.assertEqual(Decimal("0.4"), on_exchange.filled_base)
                if not has_client_order_id:
                    with self.assertLogs(self.connector.logger(), level="WARNING") as logs:
                        for _ in range(2):
                            self.connector._changes_since = 0.0
                            self.assertTrue(await self.read())
                [line] = [record.getMessage() for record in logs.records]
                self.assertEqual("ERROR", logs.records[0].levelname)
                named = "0.3" if has_client_order_id else "0.4"
                self.assertIn(
                    f"Order {order_id} has ended with a filled amount of 0.2, but now the exchange says {named}", line)
                self.assertIn("The difference is in no trade", line)
                self.assertEqual(before, (order.to_json(), self.saved_orders(), self.events))
                self.assert_recorded(order, "OrderCancelled", "0.2")
                self.assertEqual([going_on.client_order_id], list(self.connector.in_flight_orders))
                self.assertEqual(0, self.reads_of(order_id))

    async def test_so_it_is_with_an_order_that_somebody_stops_to_track(self):
        """By the inherited method. For this connector the order has ended with that, and nothing of it is left behind."""
        going_on, order = await self.place(amount="0.1"), await self.place(amount="0.5")
        order_id = order.client_order_id

        def is_remembered():
            return [order_id in each for each in (
                self.connector._turns, self.connector._missing_warned_at, self.connector._booked_reports,
                self.connector._dropped_ends)]

        self.stand_in.fill(order_id, "0.2", "100", fee="0.1")
        self.assertTrue(await self.read())
        self.stand_in.hide_order(order_id)
        await self.update(order_id, OrderState.CANCELED)
        self.assertTrue(await self.read())  # it is asked for and not shown, so there is something of each kind to forget
        await self.update(order_id, OrderState.CANCELED)
        self.assertEqual([True] * 4, is_remembered())
        for _ in range(2):
            self.connector.stop_tracking_order(order_id)  # the second time there is nothing to stop any more
        self.assertEqual([False] * 4, is_remembered())
        before = order.to_json(), list(self.events)
        self.stand_in.hide_order(order_id, seconds=0)
        with self.assertLogs(self.connector.logger(), level="WARNING") as logs:
            for later in ("0.1", None, "0.2"):
                if later is not None:
                    self.stand_in.fill(order_id, later, "98", fee="0.1")
                self.connector._changes_since = 0.0  # so each list has the order
                self.assertTrue(await self.read())
        [line] = [record.getMessage() for record in logs.records]
        self.assertIn(f"Order {order_id} has ended with a filled amount of 0.2, but now the exchange says 0.3", line)
        await self.update(order_id, OrderState.PENDING_CANCEL, order.exchange_order_id)
        self.assertEqual(before, (order.to_json(), self.events))
        self.assertEqual([going_on.client_order_id], list(self.connector.in_flight_orders))

    async def test_so_it_is_with_an_order_that_the_exchange_has_refused_and_filled_all_the_same(self):
        """
        As long as nothing of it has filled there is no line. It is never opened again. The list first says both ids of it,
        and nobody remembers the one of the exchange. So if it says only that one later, no line can name the order. If it
        says both, there is one line, also if a later report names even more.
        """
        going_on, request = await self.place(amount="0.1"), self.connector._request_changed_snapshots
        for has_client_order_id in (True, False):
            with self.subTest(has_client_order_id=has_client_order_id):
                self.stand_in.refuse_next(PLACE_PATH, 400, "NOT_ENOUGH_FUNDS", is_carried_out=True)
                order = await self.place(amount="0.5")
                order_id = order.client_order_id
                self.assertEqual((OrderState.FAILED, True), (order.current_state, order_id in self.stand_in.orders))
                before = self.register()
                with self.assertNoLogs(self.connector.logger(), level="WARNING"):
                    self.connector._changes_since = 0.0  # so the list has the order
                    self.assertTrue(await self.read())

                async def ask_for_the_list(since):
                    rows = await request(since)
                    return rows if has_client_order_id else [replace(row, client_order_id=None) for row in rows]

                expect_logs = self.assertLogs if has_client_order_id else self.assertNoLogs
                with patch.object(self.connector, "_request_changed_snapshots", ask_for_the_list):
                    with expect_logs(self.connector.logger(), level="WARNING") as logs:
                        for later in ("0.2", None, "0.1"):
                            if later is not None:
                                self.stand_in.fill(order_id, later, "100", fee="0.1")
                            self.connector._changes_since = 0.0
                            self.assertTrue(await self.read())
                if has_client_order_id:
                    [line] = [record.getMessage() for record in logs.records]
                    self.assertIn(
                        f"Order {order_id} has ended with a filled amount of 0, but now the exchange says 0.2", line)
                self.assertEqual(before, self.register())
                self.assertEqual((OrderState.FAILED, {}), (order.current_state, order.order_fills))
                self.assertEqual([going_on.client_order_id], list(self.connector.in_flight_orders))
                self.assertNotIn(order_id, self.saved_orders())

    async def test_a_late_report_takes_no_id_from_an_open_order_whether_it_fits_its_own_one_or_not(self):
        """
        The exchange has refused the first order, so nobody knows an id of it. The list gives it the id of the second one,
        which is of unknown outcome and not shown yet. Later that one is shown, with the same id, and gets its fill, although the
        same list still has the wrong row. That gives no second line.

        The first reports could all be true of the first order. The others could not. There is a line if something has filled.
        """
        request = self.connector._request_changed_snapshots
        nothing = {"cumulative_base": Decimal(0), "cumulative_quote": Decimal(0), "average_price": None}
        for has_line, changes in (
                (True, {}), (True, {"state": OrderState.CANCELED}),
                (True, {"state": OrderState.FILLED, "cumulative_base": Decimal("0.5"), "cumulative_quote": Decimal(50)}),
                (False, {"state": OrderState.OPEN, **nothing}), (False, {"state": OrderState.FAILED, **nothing}),
                (True, {"trading_pair": self.OTHER_PAIR}), (True, {"is_buy": False}), (True, {"state": None}),
                (True, {"state": OrderState.FILLED}),
                (True, {"cumulative_quote": None, "average_price": Decimal(-100)}),
                (True, {"cumulative_quote": None, "average_price": Decimal("1E+13")}),
                (False, {"cumulative_base": Decimal("-0.1")}), (False, {"cumulative_base": None}),
                (True, {"cumulative_base": Decimal("0.6"), "cumulative_quote": Decimal(60)})):
            with self.subTest(**changes):
                self.stand_in.refuse_next(PLACE_PATH, 400, "NOT_ENOUGH_FUNDS")
                refused = await self.place(amount="0.5")
                self.assertEqual(OrderState.FAILED, refused.current_state)
                hidden = await self.place_with_unknown_outcome(amount="0.5")
                on_exchange = self.stand_in.orders[hidden.client_order_id]
                self.stand_in.fill(hidden.client_order_id, "0.25", "100", fee="0.1")
                self.stand_in.hide_order(hidden.client_order_id)
                wrong = replace(
                    self.connector._snapshot_of(self.stand_in.dialect._order_row(on_exchange)),
                    client_order_id=refused.client_order_id, **changes)

                async def add_the_wrong_row(since):
                    return [*await request(since), wrong]

                before, expect_logs = self.register(), self.assertLogs if has_line else self.assertNoLogs
                with patch.object(self.connector, "_request_changed_snapshots", add_the_wrong_row):
                    with expect_logs(self.connector.logger(), level="ERROR") as logs:
                        self.assertTrue(await self.read())
                    self.assertEqual(before, self.register())
                    self.assertEqual((UNKNOWN, {}), (hidden.exchange_order_id, hidden.order_fills))
                    self.stand_in.hide_order(hidden.client_order_id, seconds=0)
                    reads, self.connector._changes_since = self.reads_of(hidden.client_order_id), 0.0
                    with self.assertNoLogs(self.connector.logger(), level="ERROR"):
                        self.assertTrue(await self.read())
                    self.assertEqual(reads, self.reads_of(hidden.client_order_id))  # so the list had both rows
                if has_line:
                    [line] = [record.getMessage() for record in logs.records]
                    self.assertIn(
                        f"Order {refused.client_order_id} has ended with a filled amount of 0, but now the exchange says "
                        f"{wrong.cumulative_base}.", line)
                self.assertEqual(
                    (on_exchange.exchange_order_id, OrderState.PARTIALLY_FILLED, Decimal("0.25")),
                    (hidden.exchange_order_id, hidden.current_state, hidden.executed_amount_base))
                self.assertEqual((OrderState.FAILED, {}), (refused.current_state, refused.order_fills))
                await self.connector._update_balances()  # so the next two orders have the funds that these two have held

    async def test_a_late_row_with_the_id_of_an_open_order_holds_up_neither_its_report_nor_its_lookup(self):
        """
        The exchange has refused the first order. Each list gives it the id of the second one, which is known. The list also has
        the right row about the second one, or it lacks that. Then the second one is asked for, because it is its turn.
        """
        request = self.connector._request_changed_snapshots
        for is_listed in (True, False):
            with self.subTest(is_listed=is_listed):
                self.stand_in.refuse_next(PLACE_PATH, 400, "NOT_ENOUGH_FUNDS")
                refused, order = await self.place(amount="0.5"), await self.place(amount="0.5")
                order_id = order.client_order_id
                self.assertEqual((OrderState.FAILED, OrderState.OPEN), (refused.current_state, order.current_state))

                async def add_the_late_row(since):
                    rows = await request(since)
                    [right] = [row for row in rows if row.client_order_id == order_id]
                    late = replace(right, client_order_id=refused.client_order_id)
                    return [late, right] if is_listed else [late]

                with patch.object(self.connector, "_request_changed_snapshots", add_the_late_row):
                    with self.assertLogs(self.connector.logger(), level="WARNING") as logs:
                        for passes in (1, 2):
                            self.stand_in.fill(order_id, "0.25", "100", fee="0.1")
                            self.connector._changes_since = 0.0  # so each list has the order
                            self.assertTrue(await self.read())
                            self.assertEqual(Decimal("0.25") * passes, order.executed_amount_base)
                            self.assertLess(0, self.connector._changes_since)
                            self.assertEqual(0 if is_listed else passes, self.reads_of(order_id))
                [line] = [record.getMessage() for record in logs.records]
                self.assertIn(
                    f"Order {refused.client_order_id} has ended with a filled amount of 0, but now the exchange says 0.25", line)
                self.assertEqual((OrderState.FILLED, {}), (order.current_state, refused.order_fills))

    async def test_so_it_is_after_a_restart_with_an_order_that_was_saved_with_its_end(self):
        """That one does not come back. The list has more of it than was booked, under the id of the order that is still open."""
        ended_id, order_id = [(await self.place(amount="0.5")).client_order_id for _ in range(2)]
        self.stand_in.fill(ended_id, "0.2", "100", fee="0.1")
        self.stand_in.end_order(ended_id, PlainDialect.CANCELED)
        self.assertTrue(await self.read())
        self.assertEqual(str(OrderState.CANCELED.value), self.saved_orders()[ended_id]["last_state"])
        await self.restart()
        self.assertEqual([order_id], list(self.connector.in_flight_orders))
        order, request = self.connector.in_flight_orders[order_id], self.connector._request_changed_snapshots
        self.stand_in.orders[ended_id].is_ended = False  # it was called cancelled before all fills were reported
        self.stand_in.fill(ended_id, "0.1", "98", fee="0.1")
        self.stand_in.fill(order_id, "0.25", "100", fee="0.1")

        async def mix_up(since):
            return [replace(row, exchange_order_id=order.exchange_order_id) for row in await request(since)]

        with patch.object(self.connector, "_request_changed_snapshots", mix_up):
            with self.assertLogs(self.connector.logger(), level="WARNING") as logs:
                for _ in range(2):
                    self.connector._changes_since = 0.0  # so each list has both orders
                    self.assertTrue(await self.read())
        [line] = [record.getMessage() for record in logs.records]
        self.assertIn(f"Order {ended_id} has ended with a filled amount of 0.2, but now the exchange says 0.3", line)
        self.assertEqual((Decimal("0.25"), ["OrderFilledEvent"]), (order.executed_amount_base, self.event_names))
        self.assertEqual([order_id], list(self.connector.in_flight_orders))

    async def test_a_state_that_could_not_be_applied_leaves_the_pass_incomplete_and_the_next_one_has_it(self):
        """What has filled is booked by then, and is not booked once more."""
        tracker, apply_state = self.connector._order_tracker, self.connector._order_tracker.apply_state

        def fail_after_the_fill(order, order_update, **kwargs):
            if order_update.new_state is not OrderState.OPEN:
                raise OverflowError("made up")
            apply_state(order, order_update, **kwargs)

        for filled, end, state in (
                (None, PlainDialect.CANCELED, OrderState.CANCELED), ("0.2", PlainDialect.CANCELED, OrderState.CANCELED),
                ("0.5", None, OrderState.FILLED), ("0.2", None, OrderState.PARTIALLY_FILLED)):
            with self.subTest(filled=filled, end=end):
                order = await self.place(amount="0.5")
                if filled is not None:
                    self.stand_in.fill(order.client_order_id, filled, "100", fee="0.1")
                if end is not None:
                    self.stand_in.end_order(order.client_order_id, end)
                with patch.object(tracker, "apply_state", fail_after_the_fill):
                    with self.assertLogs(self.connector.logger(), level="WARNING") as logs:
                        await self.start_a_pass()
                    with self.assertRaises(PolledAnswerIncompleteError):
                        await self.connector._request_order_status(order)
                self.assertIn(
                    f"Order {order.client_order_id} could not be read (OverflowError)", "\n".join(logs.output))
                self.assertEqual(
                    (OrderState.OPEN, int(filled is not None)), (order.current_state, len(order.order_fills)))
                self.assertTrue(self.connector.is_balance_settling)
                await self.start_a_pass()
                self.assertFalse(self.connector.is_balance_settling)
                self.assertEqual((state, int(filled is not None)), (order.current_state, len(order.order_fills)))
                failed, complete = self.times_asked_since()[-2:]
                self.assertEqual(failed, complete)

    async def test_after_too_many_requests_for_the_list_no_single_order_is_asked_for_either(self):
        """After the wait the orders come first, and the list only in the pass after that. It goes back as far as before."""
        order_id = (await self.place()).client_order_id
        self.patch(PlainPolledExchange, "ORDER_POLL_INTERVAL", 1.0)
        self.stand_in.refuse_next(CHANGED_PATH, 429, "TOO_MANY")
        for _ in range(2):
            self.assertFalse(await self.read())
        self.assertEqual((1, 0), (len(self.times_asked_since()), self.reads_of()))
        await self.until_it_may_ask_again()
        self.assertFalse(await self.read())  # without the list no pass is complete
        self.assertEqual((1, [order_id]), (len(self.times_asked_since()), self.single_orders_asked_for()))
        self.assertEqual([], await self.orders_asked_for())
        first, second = self.times_asked_since()
        self.assertEqual(first, second)

    async def test_a_list_that_is_refused_each_time_does_not_keep_the_orders_from_being_read(self):
        """The second time only the head of the refusal arrives."""
        never_shown = await self.place_without_arriving(amount="0.1")
        first, second = await self.place(amount="0.1"), await self.place(amount="0.1")
        unknown = await self.place_with_unknown_outcome(amount="0.1")
        for order in (first, second, unknown):
            self.stand_in.fill(order.client_order_id, "0.05", "100", fee="0.1")
        self.stand_in.end_order(second.client_order_id, PlainDialect.CANCELED)
        for passes in (1, 2):
            self.stand_in.refuse_next(CHANGED_PATH, 429, "TOO_MANY", has_body=passes == 1, is_closed=True)
            for _ in range(2):
                await self.failed_read_after_the_wait()
            self.assertEqual(passes, len(self.times_asked_since()))
        self.assertEqual(
            [order.client_order_id for order in (never_shown, first, unknown, second, never_shown)],
            self.single_orders_asked_for())
        self.assertEqual([Decimal("0.05")] * 3, [order.executed_amount_base for order in (first, second, unknown)])
        self.assertEqual(
            (OrderState.CANCELED, self.id_on_exchange(unknown)), (second.current_state, unknown.exchange_order_id))
        self.assertTrue(await self.read())  # the list works again

    async def test_a_failed_pass_whose_last_order_ends_does_not_make_the_connector_ready(self):
        """The list cannot be read, the order is asked for instead and has ended. Only then do the balances arrive."""
        order_id = (await self.place()).client_order_id
        await self.restart()
        self.stand_in.end_order(order_id, PlainDialect.CANCELED)
        self.stand_in.refuse_next(CHANGED_PATH, 500, "INTERNAL")
        may_arrive = self.hold_the_balances()
        passing = self.start_a_pass()
        await self.until(lambda: not self.connector._order_tracker.all_updatable_orders)
        may_arrive.set()
        await passing
        self.assertTrue(self.connector._are_balances_good)
        self.assertEqual((True, False), (self.connector.is_balance_settling, self.is_initialized))
        await self.start_a_pass()
        self.assertEqual((False, True), (self.connector.is_balance_settling, self.is_initialized))

    async def test_what_the_list_shows_is_applied_without_another_request(self):
        filled, unknown = await self.place(), await self.place_with_unknown_outcome()
        self.stand_in.place_order("of-somebody-else", self.PAIR, "buy", "limit", "100", "1")
        self.stand_in.fill(filled.client_order_id, "1", "99", fee="0.1")
        self.stand_in.fill(unknown.client_order_id, "0.5", "98", fee="0.1")
        self.assertEqual([], await self.orders_asked_for())
        self.assertEqual((OrderState.FILLED, Decimal(1)), (filled.current_state, filled.executed_amount_base))
        self.assertEqual(
            (OrderState.PARTIALLY_FILLED, Decimal("0.5"), self.id_on_exchange(unknown)),
            (unknown.current_state, unknown.executed_amount_base, unknown.exchange_order_id))
        self.assertEqual({unknown.client_order_id}, set(self.connector.in_flight_orders))

    async def test_after_a_list_that_could_not_be_used_as_a_whole_the_next_one_goes_back_as_far(self):
        order = await self.place()
        self.assertTrue(await self.read())
        self.stand_in.refuse_next(CHANGED_PATH, 500, "INTERNAL")
        self.assertFalse(await self.read())
        on_exchange = self.stand_in.orders[order.client_order_id]
        self.stand_in.end_order(order.client_order_id, "a new word")
        self.assertFalse(await self.read())
        on_exchange.state, on_exchange.is_ended = PlainDialect.OPEN, False
        await asyncio.sleep(0.05)  # the clock of Windows can show the same time for some milliseconds
        for _ in range(2):
            self.assertTrue(await self.read())
        first, second, third, fourth, fifth = self.times_asked_since()
        self.assertEqual(order.creation_timestamp, first)  # nobody knows what has changed before the start
        self.assertLess(first, second)
        self.assertEqual((second, second), (third, fourth))
        self.assertLess(fourth, fifth)

    async def test_an_order_in_the_list_whose_placing_is_under_way_waits_for_the_next_list(self):
        await self.place()
        self.assertTrue(await self.read())
        may_arrive = self.hold_the_answers()
        order_id = self.start_order()
        await self.until(lambda: self.answered)
        self.stand_in.fill(order_id, "0.5", "100", fee="0.1")
        order = self.connector.in_flight_orders[order_id]
        self.assertTrue(await self.read())
        self.assertEqual((OrderState.PENDING_CREATE, {}), (order.current_state, order.order_fills))
        may_arrive.set()
        await self.outcome_of(order_id)
        self.assertTrue(await self.read())
        self.assertEqual(Decimal("0.5"), order.executed_amount_base)
        self.assertEqual(0, self.reads_of(order_id))
        _, second, third = self.times_asked_since()
        self.assertEqual(second, third)
