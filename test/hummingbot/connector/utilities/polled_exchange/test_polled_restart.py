"""A restart: the orders come back with their holds, and no new order goes before each of them was looked up."""

import asyncio
import math
from decimal import Decimal
from test.hummingbot.connector.utilities.polled_exchange.plain_polled_exchange import (
    ReadingTestCase,
    trade_id_of,
    with_fingerprint,
)
from test.hummingbot.connector.utilities.polled_exchange.polled_stand_in import PlainDialect
from unittest.mock import AsyncMock, patch

from hummingbot.connector.utilities.polled_exchange import polled_constants as CONSTANTS
from hummingbot.connector.utilities.polled_exchange.polled_errors import OrderNotSentError
from hummingbot.core.data_type.common import TradeType
from hummingbot.core.data_type.in_flight_order import OrderState

UNKNOWN = CONSTANTS.UNKNOWN_EXCHANGE_ORDER_ID
ORDER_PATH = PlainDialect.ORDER_PATH


class RestartTestCase(ReadingTestCase):
    HOLD = ("USD", Decimal("10.1"))  # of an order for 0.1 COIN at 100 USD, with the fee of a taker

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.stopped = []  # see stop_before_sending
        self.may_end = asyncio.Event()

    async def asyncTearDown(self):
        """What was under way in a connector that was stopped ends last: its recorder writes over what a test looks at."""
        self.may_end.set()
        for connector, order_id in self.stopped:
            await self.until(lambda: order_id not in connector.in_flight_orders)
        await super().asyncTearDown()

    async def stop_before_sending(self):
        """The bot stops when the order is saved, but its request has not left. Gives the id of the order."""
        stopped, waiting = self.connector, []

        async def wait(order):
            waiting.append(order)
            await self.may_end.wait()
            raise OrderNotSentError("The bot was stopped before.")

        self.patch(stopped, "_send_order", wait)
        order_id = self.start_order(amount="0.1")
        await self.until(lambda: waiting)
        self.stopped.append((stopped, order_id))
        await self.restart()
        return order_id

    def restored(self, order_id):
        return self.connector.in_flight_orders[order_id]

    def id_on_exchange(self, order_id):
        return self.stand_in.orders[order_id].exchange_order_id

    async def assert_refused(self, **kwargs):
        """A new order fails here, and no request leaves for it. Gives the text of the failure."""
        order = await self.outcome_of(self.start_order(**{"amount": "0.1", **kwargs}))
        order_id = order.client_order_id
        self.assertEqual((OrderState.FAILED, []), (order.current_state, self.sent_orders(order_id)))
        failure = self.failed.event_log[-1]
        self.assertEqual((order_id, "OrderNotSentError"), (failure.order_id, failure.error_type))
        self.assertIn(
            "No new order is accepted before each order that came back with the start was looked up once",
            failure.error_message)
        return failure.error_message

    async def assert_accepted(self):
        """Not by self.place, which runs the first pass itself. Gives the id of the new order."""
        order = await self.outcome_of(self.start_order(amount="0.1"))
        order_id = order.client_order_id
        self.assertEqual((OrderState.OPEN, 1), (order.current_state, len(self.sent_orders(order_id))))
        return order_id


class TestTheOrdersThatComeBack(RestartTestCase):
    async def test_one_of_unknown_outcome_has_its_hold_and_is_found_by_its_client_order_id(self):
        order_id = (await self.place_with_unknown_outcome(amount="0.1")).client_order_id
        await self.restart()
        order = self.restored(order_id)
        self.assertEqual((UNKNOWN, OrderState.OPEN), (order.exchange_order_id, order.current_state))
        self.assertEqual({order_id: self.HOLD}, self.connector._holds)
        self.assertEqual(Decimal("889.9"), self.connector.get_available_balance("USD"))
        self.assertEqual(0, self.reads_of())
        self.assertTrue(await self.read())
        self.assertEqual((self.id_on_exchange(order_id), 1), (order.exchange_order_id, self.reads_of(order_id)))
        self.assertEqual({order_id: self.HOLD}, self.connector._holds)  # until there is a balance that knows the order
        await self.connector._update_balances()
        self.assertEqual({}, self.connector._holds)
        self.assertEqual([], [request for request in self.stand_in.requests if UNKNOWN in request.target])
        self.assertEqual(1, len(self.sent_orders(order_id)))

    async def test_one_that_was_saved_and_never_sent_is_unknown_and_stays_so_over_the_next_restart(self):
        order_id = await self.stop_before_sending()
        self.assertEqual({order_id: self.HOLD}, self.connector._holds)
        self.assertTrue(await self.read())
        self.assertEqual(UNKNOWN, self.restored(order_id).exchange_order_id)
        await self.assert_accepted()  # all orders are saved with that
        await self.restart()
        self.assertEqual((UNKNOWN, self.HOLD), (self.restored(order_id).exchange_order_id, self.connector._holds[order_id]))
        for _ in range(3):
            self.assertTrue(await self.read())
        self.assertTrue(self.restored(order_id).is_open)
        self.assertEqual(self.HOLD, self.connector._holds[order_id])
        self.assertEqual(([], []), (
            self.sent_orders(order_id), [event for event in self.events if event.order_id == order_id]))

    async def test_one_that_was_never_sent_is_unknown_too_if_somebody_asks_for_it_before_the_first_pass(self):
        """
        The exchange says that it does not have the order, after a cancel or to the question about its state. That looks up
        this order only, so new ones still wait for the other one that has come back.
        """
        await self.place(amount="0.1")
        for is_cancel in (True, False):
            with self.subTest(is_cancel=is_cancel):
                order_id = await self.stop_before_sending()
                order = self.restored(order_id)
                self.assertEqual((OrderState.PENDING_CREATE, None), (order.current_state, order.exchange_order_id))
                if is_cancel:
                    self.assertIs(False, await self.connector._place_cancel(order_id, order))
                else:
                    self.assertEqual(
                        OrderState.PENDING_CREATE, (await self.connector._request_order_status(order)).new_state)
                self.assertEqual((UNKNOWN, 1), (order.exchange_order_id, self.reads_of(order_id)))
                await self.assert_refused()
                self.assertTrue(await self.read())
                self.assertEqual((UNKNOWN, True), (order.exchange_order_id, order.is_open))
                self.assertEqual(self.HOLD, self.connector._holds[order_id])
                await self.assert_accepted()  # all orders are saved with that
                self.assertEqual(UNKNOWN, self.saved_orders()[order_id]["exchange_order_id"])
                self.assertEqual([], self.sent_orders(order_id))

    async def test_one_that_was_never_sent_ends_by_the_rule_for_missing_orders_and_only_by_that(self):
        """The rule counts only after a question of the same kind has found another order. The waits have tests of their own."""
        self.patch(CONSTANTS, "MISSING_ORDER_MIN_SECONDS", 0.0)
        self.patch(CONSTANTS, "MISSING_ORDER_CHECK_INTERVAL", 0.0)
        order_id = await self.stop_before_sending()
        order = self.restored(order_id)
        for _ in range(5):
            self.assertTrue(await self.read())
            self.assertTrue(order.is_open)
        await self.assert_accepted()
        for _ in range(3):  # the first of them finds the other order, and then two misses are not enough
            self.assertTrue(await self.read())
            self.assertTrue(order.is_open)
        self.assertTrue(await self.read())
        await self.until(lambda: not order.is_open)
        self.assertEqual((OrderState.FAILED, UNKNOWN), (order.current_state, order.exchange_order_id))
        self.assertEqual("PolledOrderMissingError", self.failed.event_log[-1].error_type)
        self.assertNotIn(order_id, self.saved_orders())
        self.assertEqual([], self.sent_orders(order_id))

    async def test_a_report_that_was_not_used_before_the_restart_is_not_saved_and_does_not_count_after_it(self):
        """In the process that has got it the order never ends by absence. After the restart it is one that was never shown."""
        self.patch(CONSTANTS, "MISSING_ORDER_MIN_SECONDS", 0.0)
        self.patch(CONSTANTS, "MISSING_ORDER_CHECK_INTERVAL", 0.0)
        order_id = (await self.place_with_unknown_outcome(amount="0.1")).client_order_id
        names = set(self.saved_orders()[order_id])
        self.stand_in.change_next_answer(ORDER_PATH, state="a new word")
        self.assertFalse(await self.read())
        self.stand_in.hide_order(order_id)
        await self.assert_accepted()  # all orders are saved with that
        for _ in range(6):
            self.assertTrue(await self.read())
            self.assertTrue(self.restored(order_id).is_open)
        self.assertEqual(names, set(self.saved_orders()[order_id]))
        await self.restart()
        order = self.restored(order_id)
        for _ in range(3):
            self.assertTrue(await self.read())
            self.assertTrue(order.is_open)
        self.assertTrue(await self.read())
        await self.until(lambda: not order.is_open)
        self.assertEqual((OrderState.FAILED, UNKNOWN), (order.current_state, order.exchange_order_id))
        self.assertEqual("PolledOrderMissingError", self.failed.event_log[-1].error_type)

    async def test_one_whose_placing_was_not_answered_is_unknown_until_the_exchange_shows_it(self):
        may_arrive, stopped = self.hold_the_answers(), self.connector
        order_id = self.start_order(amount="0.1")
        await self.until(lambda: self.answered)
        self.stand_in.hide_order(order_id)
        await self.restart()
        order = self.restored(order_id)
        self.assertTrue(await self.read())
        self.assertEqual((UNKNOWN, []), (order.exchange_order_id, self.event_names))
        self.stand_in.hide_order(order_id, seconds=0)
        for _ in range(2):
            self.assertTrue(await self.read())
            self.assertEqual(
                (self.id_on_exchange(order_id), OrderState.OPEN), (order.exchange_order_id, order.current_state))
            self.assertEqual(["BuyOrderCreatedEvent"], self.event_names)
        may_arrive.set()
        await self.until(lambda: not stopped.in_flight_orders[order_id].is_pending_create)

    async def test_whatever_stands_for_no_exchange_order_id_in_the_saved_order_becomes_unknown(self):
        order_id = (await self.place_with_unknown_outcome(amount="0.1")).client_order_id
        saved = self.saved_orders()[order_id]
        self.stand_in.hide_order(order_id)
        for saved_id in (None, "", UNKNOWN):
            with self.subTest(saved_id=saved_id):
                await self.restart_with({order_id: with_fingerprint({**saved, "exchange_order_id": saved_id})})
                self.assertTrue(await self.read())
                self.assertEqual(UNKNOWN, self.restored(order_id).exchange_order_id)
                self.assertEqual({order_id: self.HOLD}, self.connector._holds)

    async def test_what_has_filled_while_the_bot_was_stopped_is_booked_once_and_nothing_is_sent_again(self):
        known_id = (await self.place(amount="0.1")).client_order_id
        unknown_id = (await self.place_with_unknown_outcome(amount="0.1")).client_order_id
        self.stand_in.fill(known_id, "0.1", "100", fee="0.1")
        self.stand_in.fill(unknown_id, "0.05", "100", fee="0.05")
        await self.restart()
        known, unknown = self.restored(known_id), self.restored(unknown_id)
        for _ in range(2):
            self.assertTrue(await self.read())
            self.assertEqual(
                (OrderState.FILLED, [trade_id_of(known_id, Decimal("0.1"))]),
                (known.current_state, list(known.order_fills)))
            self.assertEqual(
                (OrderState.PARTIALLY_FILLED, [trade_id_of(unknown_id, Decimal("0.05"))]),
                (unknown.current_state, list(unknown.order_fills)))
            self.assertEqual(2, self.event_names.count("OrderFilledEvent"))
        self.assertEqual([known_id, unknown_id], [body["client_order_id"] for body in self.sent_orders()])


class TestNewOrdersWait(RestartTestCase):
    async def test_none_is_accepted_before_the_first_pass(self):
        await self.place(amount="0.1")
        await self.restart()
        for kwargs in ({}, {"trade_type": TradeType.SELL}, {"trading_pair": self.OTHER_PAIR, "price": "5", "amount": "1"}):
            with self.subTest(**kwargs):
                text = await self.assert_refused(**kwargs)
                # The position executor gives up for good by these.
                for words in ("not in the list of supported order types", "lower than minimum"):
                    self.assertNotIn(words, text)
        self.assertEqual(0, self.reads_of())
        self.assertTrue(await self.read())
        await self.assert_accepted()

    async def test_none_is_accepted_as_long_as_one_order_could_not_be_looked_up(self):
        for name, spoil_the_next_answer in (
                ("an error", lambda: self.stand_in.refuse_next(ORDER_PATH, 500, "INTERNAL")),
                ("too many requests", lambda: self.stand_in.refuse_next(ORDER_PATH, 429, "TOO_MANY")),
                ("half an answer", lambda: self.stand_in.cut_next_answer(ORDER_PATH)),
                ("a report that cannot be used",
                 lambda: self.stand_in.change_next_answer(ORDER_PATH, state="a new word"))):
            with self.subTest(name):
                for _ in range(2):
                    await self.place(amount="0.1")
                await self.restart()
                spoil_the_next_answer()
                self.assertFalse(await self.read())
                await self.assert_refused()
                self.connector._no_orders_until = -math.inf  # the wait after HTTP 429 has tests of its own
                self.assertTrue(await self.read())
                await self.assert_accepted()

    async def test_it_is_enough_that_each_order_was_looked_up_in_some_pass_although_no_pass_was_complete(self):
        """The first pass cannot read the first order, and the second pass cannot read the second one."""
        order_ids = [(await self.place(amount="0.1")).client_order_id for _ in range(2)]
        await self.restart()
        request = self.connector._request_order_snapshot
        for spoiled_id in order_ids:
            async def ask(order):
                if order.client_order_id == spoiled_id:
                    self.stand_in.refuse_next(ORDER_PATH, 500, "INTERNAL")
                return await request(order)

            await self.assert_refused()
            with patch.object(self.connector, "_request_order_snapshot", ask):
                self.assertFalse(await self.read())
        self.assertEqual([2, 2], [self.reads_of(order_id) for order_id in order_ids])
        await self.assert_accepted()

    async def test_the_failure_says_for_how_many_orders_the_look_up_is_still_to_come(self):
        for _ in range(3):
            await self.place(amount="0.1")
        await self.restart()
        self.assertIn("still to come for 3 of them", await self.assert_refused())
        self.stand_in.refuse_next(ORDER_PATH, 500, "INTERNAL")
        self.assertFalse(await self.read())
        self.assertIn("still to come for 1 of them", await self.assert_refused())

    async def test_an_order_that_the_exchange_does_not_show_was_looked_up_too(self):
        """It keeps its hold, but it can stay unknown for ever. New orders do not wait for that."""
        order_id = (await self.place_with_unknown_outcome(amount="0.1")).client_order_id
        self.stand_in.hide_order(order_id)
        await self.restart()
        await self.assert_refused()
        self.assertTrue(await self.read())
        await self.assert_accepted()
        self.assertEqual((UNKNOWN, self.HOLD), (self.restored(order_id).exchange_order_id, self.connector._holds[order_id]))

    async def test_what_an_order_holds_that_has_come_back_cannot_be_spent_after_the_first_pass(self):
        """
        900 USD are there. Each of the two orders can cost 505, so each of them alone could be paid. The exchange does not
        show the first one, and no balance ends its hold as long as that is so.
        """
        order_id = (await self.place_with_unknown_outcome(amount="5")).client_order_id
        self.stand_in.hide_order(order_id)
        await self.restart()
        await self.assert_refused(amount="5")
        self.assertTrue(await self.read())
        for _ in range(2):
            order = await self.outcome_of(self.start_order(amount="5"))
            self.assertEqual((OrderState.FAILED, []), (order.current_state, self.sent_orders(order.client_order_id)))
            failure = self.failed.event_log[-1]
            self.assertEqual((order.client_order_id, "OrderNotSentError"), (failure.order_id, failure.error_type))
            self.assertIn("The available balance of USD is lower", failure.error_message)
            self.assertEqual({order_id: ("USD", Decimal(505))}, self.connector._holds)
            await self.connector._update_balances()
        await self.assert_accepted()  # one that fits next to the first one
        self.assertEqual(2, len(self.sent_orders()))

    async def test_nothing_waits_if_no_open_order_has_come_back(self):
        await self.restart()
        order_id = await self.assert_accepted()
        ended = with_fingerprint({**self.saved_orders()[order_id], "last_state": str(OrderState.CANCELED.value)})
        await self.restart_with({order_id: ended})
        self.assertEqual(({}, {}), (self.connector.in_flight_orders, self.connector._damaged_orders))
        await self.assert_accepted()
        self.assertEqual(0, self.reads_of())

    async def test_an_order_that_was_cancelled_before_the_first_pass_was_looked_up_with_that(self):
        order_id = (await self.place(amount="0.1")).client_order_id
        await self.restart()
        order = self.restored(order_id)
        await self.assert_refused()
        await self.connector._execute_cancel(self.PAIR, order_id)
        self.assertEqual(OrderState.CANCELED, order.current_state)
        await self.assert_accepted()

    async def test_the_question_for_all_open_orders_is_no_look_up(self):
        """It books nothing. So the balance and the orders need not fit together yet."""
        order_id = (await self.place(amount="0.1")).client_order_id
        self.stand_in.fill(order_id, "0.05", "100", fee="0.05")
        await self.restart()
        self.assertEqual([order_id], await self.connector.open_order_ids_on_exchange(self.PAIR))
        self.assertEqual({}, self.restored(order_id).order_fills)
        await self.assert_refused()

    async def test_after_a_list_of_the_changed_orders_the_first_pass_asks_for_each_one_that_is_not_in_it(self):
        """Later it asks for one further order per pass, see test_polled_status.py."""
        order_ids = [(await self.place(amount="0.1")).client_order_id for _ in range(3)]
        await self.restart()
        with patch.object(self.connector, "_request_changed_snapshots", AsyncMock(return_value=[])):
            self.assertTrue(await self.read())
            self.assertEqual([1, 1, 1], [self.reads_of(order_id) for order_id in order_ids])
            await self.assert_accepted()
            self.assertTrue(await self.read())
            self.assertEqual(4, self.reads_of())

    async def test_an_order_in_the_list_of_the_changed_ones_was_looked_up_with_that(self):
        order_id = (await self.place(amount="0.1")).client_order_id
        await self.restart()
        row = self.stand_in.dialect._order_row(self.stand_in.orders[order_id])
        listed = AsyncMock(return_value=[self.connector._snapshot_of(row)])
        with patch.object(self.connector, "_request_changed_snapshots", listed):
            self.assertTrue(await self.read())
        self.assertEqual(0, self.reads_of())
        await self.assert_accepted()

    async def test_a_connector_that_runs_accepts_new_orders_after_its_first_pass(self):
        order_id = (await self.place(amount="0.1")).client_order_id
        await self.restart()
        await self.connector.start_network()
        await self.assert_refused()
        await self.one_status_pass()
        self.assertEqual(1, self.reads_of(order_id))
        await self.assert_accepted()
