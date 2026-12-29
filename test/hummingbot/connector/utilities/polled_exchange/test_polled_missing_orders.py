"""An order that the exchange does not show: what counts as a miss, what starts the count over, and when the order ends."""

import asyncio
import math
import time
from decimal import Decimal
from test.hummingbot.connector.utilities.polled_exchange.plain_polled_exchange import (
    PlainExchangeThatCannotSayNotFound,
    ReadingTestCase,
    trade_id_of,
    with_fingerprint,
)
from test.hummingbot.connector.utilities.polled_exchange.polled_stand_in import PlainDialect
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from hummingbot.connector.utilities.polled_exchange import polled_constants as CONSTANTS, polled_exchange_base
from hummingbot.connector.utilities.polled_exchange.polled_errors import PolledAuthError, PolledRefusalError
from hummingbot.connector.utilities.polled_exchange.polled_exchange_base import PolledOrderTracker
from hummingbot.core.data_type.in_flight_order import OrderState

UNKNOWN = CONSTANTS.UNKNOWN_EXCHANGE_ORDER_ID
ORDER_PATH, PLACE_PATH = PlainDialect.ORDER_PATH, PlainDialect.PLACE_PATH
OPEN_PATH, PAST_PATH = PlainDialect.OPEN_ORDERS_PATH, PlainDialect.PAST_ORDERS_PATH


class MissingOrdersTestCase(ReadingTestCase):
    """
    Only a test moves the clock of the connector. So the waits are those of the specification, and nobody waits for them. The
    clock shows whole seconds at first, so that no difference is rounded.
    """

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.clock = float(math.ceil(time.monotonic()))
        self.sent_at = self.clock  # of the order that a test looks at
        self.patch(polled_exchange_base, "time", SimpleNamespace(monotonic=lambda: self.clock))
        self.process_not_found = self.patch(PolledOrderTracker, "process_order_not_found", AsyncMock())

    async def asyncTearDown(self):
        self.process_not_found.assert_not_awaited()
        self.assertEqual({}, self.connector._order_tracker.lost_orders)
        await super().asyncTearDown()

    async def place_without_arriving(self):
        """The stand-in drops the request, and the connector does not know that."""
        self.stand_in.drop_next_request(PLACE_PATH, is_closed=True)
        order = await self.place(amount="0.1")
        self.assertEqual((UNKNOWN, OrderState.OPEN), (order.exchange_order_id, order.current_state))
        self.assertNotIn(order.client_order_id, self.stand_in.orders)
        self.sent_at = self.clock
        return order

    async def place_hidden(self):
        """The exchange has the order and has said so once, but no read shows it."""
        order = await self.place(amount="0.1")
        self.assertEqual(self.stand_in.orders[order.client_order_id].exchange_order_id, order.exchange_order_id)
        self.stand_in.hide_order(order.client_order_id)
        self.sent_at = self.clock
        return order

    async def place_others(self):
        """One order that has ended and one that is open. A direct question has found the first one. So each list has a row."""
        past = await self.place(amount="0.1")
        self.stand_in.end_order(past.client_order_id, PlainDialect.CANCELED)
        self.assertTrue(await self.read())
        self.assertEqual(OrderState.CANCELED, past.current_state)
        return await self.place(amount="0.1")

    def times_looked_in_lists(self):
        """Each time counts once, however many pages there are."""
        return len([request for request in self.stand_in.requests_for(OPEN_PATH) if request.parameters["start"] == "0"])

    def assert_open(self, order, state=OrderState.OPEN):
        """Also not about to end: the tracker reports an end a moment after the pass."""
        self.assertEqual((state, set()), (order.current_state, self.connector._refused_orders))
        self.assertIs(order, self.connector.in_flight_orders.get(order.client_order_id))
        self.assertIn(order.client_order_id, self.connector.tracking_states)

    async def passes_at(self, order, *seconds, state=OrderState.OPEN):
        """
        One pass at each of these times after the sending. The order stays open each time. Gives how often the lists were asked
        for meanwhile.
        """
        before = self.times_looked_in_lists()
        for each in seconds:
            self.clock = self.sent_at + each
            self.assertTrue(await self.read())
            self.assert_open(order, state)
        return self.times_looked_in_lists() - before

    async def assert_ends_at(self, order, seconds):
        """By the pass at this time after the sending, with one error line. Gives that line."""
        self.clock = self.sent_at + seconds
        with self.assertLogs(self.connector.logger(), level="ERROR") as logs:
            self.assertTrue(await self.read())
        await self.until(lambda: not order.is_open, seconds=5)
        self.assertEqual(OrderState.FAILED, order.current_state)
        self.assertNotIn(order.client_order_id, self.connector.in_flight_orders)
        [line] = [record.getMessage() for record in logs.records]
        self.assertIn(order.client_order_id, line)
        return line

    async def assert_count_has_started_over(self, order):
        """Two misses before the last pass do not count any more: from now on it takes three new ones, over 300 seconds."""
        first = self.clock - self.sent_at + 10
        self.assertEqual(2, await self.passes_at(order, first, first + 150, first + 299.5))
        await self.assert_ends_at(order, first + 300)

    def before_asking_for(self, order, set_up):
        """For a with block. This is done right before each direct question about the order, and not for another one."""
        request = self.connector._request_order_snapshot

        async def ask(asked_for):
            if asked_for is order:
                set_up()
            return await request(asked_for)

        return patch.object(self.connector, "_request_order_snapshot", ask)


class TestTheEndOfAMissingOrder(MissingOrdersTestCase):
    async def test_a_dropped_order_ends_after_three_misses_and_not_before_both_waits_have_passed(self):
        self.assertEqual(
            (3, 300.0, 150.0), (CONSTANTS.MISSING_ORDER_MIN_MISSES, CONSTANTS.MISSING_ORDER_MIN_SECONDS,
                                CONSTANTS.MISSING_ORDER_CHECK_INTERVAL))
        order = await self.place_without_arriving()
        order_id = order.client_order_id
        await self.place_others()
        for seconds, misses in ((10, 0), (299.5, 0), (300, 1), (310, 1), (449.5, 1), (450, 2), (599.5, 2)):
            with self.subTest(seconds=seconds):
                await self.passes_at(order, seconds)
                self.assertEqual(misses, self.times_looked_in_lists())
        self.assertIn(order_id, self.connector._holds)
        line = await self.assert_ends_at(order, 600)
        self.assertEqual(3, self.times_looked_in_lists())
        self.assertIn("The exchange does not know the order", line)
        [failure] = self.failed.event_log
        self.assertEqual((order_id, "PolledOrderMissingError"), (failure.order_id, failure.error_type))
        self.assertIn("The exchange does not know the order", failure.error_message)
        self.assertEqual(1, len(self.sent_orders(order_id)))
        # The end is saved, and the next balance ends the hold.
        self.assertNotIn(order_id, self.saved_orders())
        await self.connector._update_balances()
        self.assertNotIn(order_id, self.connector._holds)
        await self.restart()
        self.assertNotIn(order_id, self.connector.in_flight_orders)

    async def test_neither_many_misses_in_a_short_time_nor_two_over_a_long_time_are_enough(self):
        self.patch(CONSTANTS, "MISSING_ORDER_CHECK_INTERVAL", 50.0)
        many = await self.place_without_arriving()
        await self.place_others()
        self.assertEqual(6, await self.passes_at(many, 300, 350, 400, 450, 500, 550, 599.5))
        await self.assert_ends_at(many, 600)
        two = await self.place_without_arriving()
        self.assertEqual(2, await self.passes_at(two, 300, 1300))
        await self.assert_ends_at(two, 1350)

    async def test_one_whose_exchange_order_id_is_known_ends_too_and_its_time_counts_from_the_sending(self):
        """The order waits for the rate limit before that, and its answer comes long after that. Neither of them counts."""
        await self.place_others()
        waiting, may_go_on = self.hold_the_rate_limit()
        may_arrive = self.hold_the_answers()
        order_id = self.start_order(amount="0.1")
        await self.until(lambda: waiting)
        self.clock += 1000
        self.sent_at = self.clock
        may_go_on.set()
        await self.until(lambda: self.answered)
        self.stand_in.hide_order(order_id)
        self.clock += 200
        may_arrive.set()
        order = await self.outcome_of(order_id)
        self.assertEqual(self.stand_in.orders[order_id].exchange_order_id, order.exchange_order_id)
        self.assertEqual(0, await self.passes_at(order, 200, 299.5))
        self.assertEqual(2, await self.passes_at(order, 300, 450))
        await self.assert_ends_at(order, 600)

    async def test_nothing_counts_while_the_placing_is_under_way_however_long_that_takes(self):
        await self.place_others()
        may_arrive = self.hold_the_answers()
        order_id = self.start_order(amount="0.1")
        await self.until(lambda: self.answered)
        self.stand_in.hide_order(order_id)
        for _ in range(4):
            self.clock += 250
            self.assertTrue(await self.read())
        self.assertEqual((0, 0), (self.times_looked_in_lists(), self.reads_of(order_id)))
        may_arrive.set()
        order = await self.outcome_of(order_id)
        self.assertEqual(2, await self.passes_at(order, 1000, 1150))
        await self.assert_ends_at(order, 1300)

    async def test_the_time_between_two_misses_counts_from_the_answers_and_not_from_the_questions(self):
        """The first check takes 18 seconds, so its miss is proven 318 seconds after the sending."""
        order = await self.place_without_arriving()
        await self.place_others()
        find = self.connector._find_order_in_lists

        async def find_slowly(asked_for):
            snapshot = await find(asked_for)
            self.clock += 18
            return snapshot

        with patch.object(self.connector, "_find_order_in_lists", find_slowly):
            self.assertEqual(1, await self.passes_at(order, 300))
        self.assertEqual(0, await self.passes_at(order, 450, 467.5))
        self.assertEqual(1, await self.passes_at(order, 468, 600, 617.5))
        await self.assert_ends_at(order, 618)

    async def test_each_missing_order_has_its_own_count(self):
        first = await self.place_without_arriving()
        await self.place_others()
        first_sent_at = self.sent_at
        self.clock += 200
        second = await self.place_without_arriving()
        second_sent_at, self.sent_at = self.sent_at, first_sent_at
        await self.passes_at(first, 300, 450, 500)
        await self.assert_ends_at(first, 600)
        self.sent_at = second_sent_at
        await self.passes_at(second, 400, 450, 599.5)  # its first miss was 300 seconds after its own sending
        self.assertEqual([first.client_order_id], [failure.order_id for failure in self.failed.event_log])
        await self.assert_ends_at(second, 600)

    async def test_an_end_that_could_not_be_saved_is_saved_by_the_next_pass(self):
        order = await self.place_without_arriving()
        await self.place_others()
        await self.passes_at(order, 300, 450)
        with self.without_saves():
            await self.assert_ends_at(order, 600)
            self.assertIn(order.client_order_id, self.saved_orders())
        self.assertTrue(await self.read())
        self.assertNotIn(order.client_order_id, self.saved_orders())


class TestWhatStartsTheCountOver(MissingOrdersTestCase):
    async def test_one_read_that_finds_the_order_whether_a_pass_has_asked_or_somebody_else(self):
        await self.place_others()
        for is_pass in (True, False):
            with self.subTest(is_pass=is_pass):
                order = await self.place_hidden()
                self.assertEqual(2, await self.passes_at(order, 300, 450))
                self.clock = self.sent_at + 460
                self.stand_in.hide_order(order.client_order_id, seconds=0)
                if is_pass:
                    self.assertTrue(await self.read())
                else:
                    await self.connector._request_order_status(order)
                self.stand_in.hide_order(order.client_order_id)
                self.assert_open(order)
                await self.assert_count_has_started_over(order)

    async def test_a_direct_question_that_fails(self):
        def show_with_an_unknown_state(order_id):
            self.stand_in.hide_order(order_id, seconds=0)
            self.stand_in.change_next_answer(ORDER_PATH, state="a new word")

        def close_the_connection(_):
            for _ in range(2):  # aiohttp itself asks a second time
                self.stand_in.drop_next_request(ORDER_PATH, is_closed=True)

        await self.place_others()
        for name, set_up in (
                ("an error of the server", lambda _: self.stand_in.refuse_next(ORDER_PATH, 500, "INTERNAL")),
                ("too many requests", lambda _: self.stand_in.refuse_next(ORDER_PATH, 429, "TOO_MANY")),
                ("the key is refused", lambda _: self.stand_in.refuse_next(ORDER_PATH, *PlainDialect.BAD_SIGNATURE)),
                ("another HTTP 404", lambda _: self.stand_in.refuse_next(ORDER_PATH, 404, "SOMETHING_ELSE")),
                ("half an answer", lambda _: self.stand_in.cut_next_answer(ORDER_PATH)),
                ("no connection", close_the_connection),
                ("a report that cannot be used", show_with_an_unknown_state)):
            with self.subTest(name):
                order = await self.place_hidden()
                order_id = order.client_order_id
                self.assertEqual(2, await self.passes_at(order, 300, 450))
                self.clock = self.sent_at + 600
                looked = self.times_looked_in_lists()
                with self.before_asking_for(order, lambda: set_up(order_id)):
                    self.assertFalse(await self.read())
                self.assertEqual(looked, self.times_looked_in_lists())
                self.assert_open(order)
                self.stand_in.hide_order(order_id)
                await self.assert_count_has_started_over(order)
                await self.connector._update_balances()  # so a refusal of the key does not keep the next order from leaving

    async def test_a_page_of_a_list_that_fails(self):
        await self.place_others()
        for path in (OPEN_PATH, PAST_PATH):
            for name, set_up in (
                    ("a page is missing", self.stand_in.truncate_next_list),
                    ("half an answer", self.stand_in.cut_next_answer),
                    ("an error of the server", lambda each: self.stand_in.refuse_next(each, 500, "INTERNAL")),
                    ("too many requests", lambda each: self.stand_in.refuse_next(each, 429, "TOO_MANY")),
                    ("the key is refused", lambda each: self.stand_in.refuse_next(each, *PlainDialect.BAD_SIGNATURE))):
                with self.subTest(name, path=path):
                    order = await self.place_without_arriving()
                    self.assertEqual(2, await self.passes_at(order, 300, 450))
                    set_up(path)
                    self.clock = self.sent_at + 600
                    looked = self.times_looked_in_lists()
                    with self.assertLogs(self.connector.logger(), level="WARNING") as logs:
                        self.assertFalse(await self.read())
                    self.assertIn(f"Order {order.client_order_id} could not be read", "\n".join(logs.output))
                    self.assertEqual(looked + 1, self.times_looked_in_lists())
                    self.assert_open(order)
                    await self.assert_count_has_started_over(order)
                    await self.connector._update_balances()

    async def test_a_row_of_a_list_that_does_not_say_which_order_it_is_about(self):
        """
        It can be the missing one. If the exchange order id of that one is not known, so can every row be that has no client
        order id. Apart from its ids each row is a good one, and there are as many rows as the list says.
        """
        shown = await self.place_others()
        row = self.stand_in.dialect._order_row(self.stand_in.orders[shown.client_order_id])
        known, unknown = self.place_hidden, self.place_without_arriving
        for place, client_order_id, exchange_order_id in (
                (known, None, None), (known, 7, UNKNOWN), (known, " ", "\t"), (known, None, "\0"), (known, "\0", " E-1 "),
                (unknown, None, None), (unknown, None, "E-of-any-order"), (unknown, "\0", "E-of-any-order")):
            for path in (OPEN_PATH, PAST_PATH):
                with self.subTest(place=place.__name__, ids=(client_order_id, exchange_order_id), path=path):
                    order = await place()
                    self.assertEqual(2, await self.passes_at(order, 300, 450))
                    self.stand_in.change_next_answer(
                        path, orders=[{**row, "client_order_id": client_order_id, "order_id": exchange_order_id}])
                    self.clock = self.sent_at + 600
                    with self.assertLogs(self.connector.logger(), level="ERROR") as logs:
                        self.assertFalse(await self.read())
                    self.assertIn(
                        f"Order {order.client_order_id} could not be read (A row of the lists does not say which order",
                        "\n".join(logs.output))
                    self.assert_open(order)
                    await self.assert_count_has_started_over(order)

    async def test_rows_of_the_lists_that_contradict_each_other_about_the_order(self):
        """
        Nobody knows which of them is right. So none is used, whatever their order is. If one of them says that something has
        filled, the order does not end any more until the exchange shows it again.
        """
        await self.place_others()
        canceled = {"state": PlainDialect.CANCELED}
        filled = {"state": PlainDialect.FILLED, "filled_amount": "0.1", "filled_value": "10", "average_price": "100",
                  "fee": "0.01", "fee_token": "USD"}
        for name, lists in (
                ("canceled, then filled", {PAST_PATH: [canceled, filled]}),
                ("filled, then canceled", {PAST_PATH: [filled, canceled]}),
                ("one without its client order id", {PAST_PATH: [canceled, {**filled, "client_order_id": None}]}),
                ("open in one list, canceled in the other", {OPEN_PATH: [{}], PAST_PATH: [canceled]})):
            with self.subTest(name):
                order = await self.place_hidden()
                order_id = order.client_order_id
                self.assertEqual(2, await self.passes_at(order, 300, 450))
                row = self.stand_in.dialect._order_row(self.stand_in.orders[order_id])
                for path, rows in lists.items():
                    self.stand_in.change_next_answer(
                        path, orders=[{**row, **changes} for changes in rows], total=len(rows), next=None)
                self.clock = self.sent_at + 600
                with self.assertLogs(self.connector.logger(), level="ERROR") as logs:
                    self.assertFalse(await self.read())
                self.assertIn(
                    f"Order {order_id} could not be read (Two rows of the lists have an id in common", "\n".join(logs.output))
                self.assert_open(order)
                self.assertEqual({}, order.order_fills)
                if OPEN_PATH in lists:
                    await self.assert_count_has_started_over(order)
                    continue
                self.assertEqual(0, await self.passes_at(order, *range(610, 1811, 150)))
                self.stand_in.fill(order_id, "0.1", "100", fee="0.01")
                self.stand_in.hide_order(order_id, seconds=0)
                self.assertTrue(await self.read())
                self.assertEqual(
                    (OrderState.FILLED, [trade_id_of(order_id, Decimal("0.1"))]),
                    (order.current_state, list(order.order_fills)))

    async def test_a_row_of_another_order_with_the_same_exchange_order_id(self):
        """One of the two rows is wrong. If it is the one of our order, that one would get the fills of the other order."""
        await self.place_others()
        order = await self.place_with_unknown_outcome(amount="0.1")
        order_id, self.sent_at = order.client_order_id, self.clock
        self.stand_in.hide_order(order_id)
        self.assertEqual(2, await self.passes_at(order, 300, 450))
        row = self.stand_in.dialect._order_row(self.stand_in.orders[order_id])
        self.stand_in.change_next_answer(
            OPEN_PATH, orders=[row, {**row, "client_order_id": "of-somebody-else"}], total=2, next=None)
        self.clock = self.sent_at + 600
        with self.assertLogs(self.connector.logger(), level="ERROR") as logs:
            self.assertFalse(await self.read())
        self.assertIn("Two rows of the lists have an id in common", "\n".join(logs.output))
        self.assertEqual(UNKNOWN, order.exchange_order_id)
        self.assert_open(order)
        await self.assert_count_has_started_over(order)

    async def test_an_order_that_is_in_both_lists_in_the_same_words_is_found(self):
        await self.place_others()
        order = await self.place_hidden()
        self.assertEqual(2, await self.passes_at(order, 300, 450))
        row = self.stand_in.dialect._order_row(self.stand_in.orders[order.client_order_id])
        for path in (OPEN_PATH, PAST_PATH):
            self.stand_in.change_next_answer(path, orders=[{**row, "state": PlainDialect.CANCELED}], total=1, next=None)
        self.clock = self.sent_at + 600
        self.assertTrue(await self.read())
        self.assertEqual((OrderState.CANCELED, []), (order.current_state, self.failed.event_log))

    async def test_a_list_that_shows_the_order_and_what_it_says_is_used(self):
        """The direct question still says that there is no such order."""
        await self.place_others()
        for filled, end, state in (
                (None, None, OrderState.OPEN), ("0.05", None, OrderState.PARTIALLY_FILLED),
                ("0.1", None, OrderState.FILLED), ("0.05", PlainDialect.CANCELED, OrderState.CANCELED)):
            with self.subTest(state):
                order = await self.place_with_unknown_outcome(amount="0.1")
                order_id, self.sent_at = order.client_order_id, self.clock
                self.stand_in.hide_order(order_id)
                self.assertEqual(2, await self.passes_at(order, 300, 450))
                if filled is not None:
                    self.stand_in.fill(order_id, filled, "100", fee="0.01")
                if end is not None:
                    self.stand_in.end_order(order_id, end)
                self.stand_in.hide_order(order_id, seconds=0)
                self.clock = self.sent_at + 600
                refuse = self.stand_in.refuse_next
                with self.before_asking_for(order, lambda: refuse(ORDER_PATH, *PlainDialect.NOT_FOUND)):
                    self.assertTrue(await self.read())
                self.assertEqual(
                    (state, self.stand_in.orders[order_id].exchange_order_id),
                    (order.current_state, order.exchange_order_id))
                fills = [] if filled is None else [trade_id_of(order_id, Decimal(filled))]
                self.assertEqual(fills, list(order.order_fills))
                self.assertEqual([], [failure for failure in self.failed.event_log if failure.order_id == order_id])
                if state is OrderState.OPEN:
                    self.stand_in.hide_order(order_id)
                    await self.assert_count_has_started_over(order)
                self.failed.clear()

    async def test_a_list_that_shows_the_order_by_its_exchange_order_id_alone(self):
        """The row has no client order id, and the direct question still says that there is no such order."""
        await self.place_others()
        row_of = self.stand_in.dialect._order_row
        for filled, state in ((None, OrderState.OPEN), ("0.05", OrderState.PARTIALLY_FILLED)):
            with self.subTest(state):
                order = await self.place_hidden()
                order_id = order.client_order_id
                self.assertEqual(2, await self.passes_at(order, 300, 450))
                if filled is not None:
                    self.stand_in.fill(order_id, filled, "100", fee="0.01")
                rows = [row_of(each) for each in self.stand_in.shown_orders() if not each.is_ended]
                rows.append({**row_of(self.stand_in.orders[order_id]), "client_order_id": None})
                self.stand_in.change_next_answer(OPEN_PATH, orders=rows, total=len(rows), next=None)
                self.clock = self.sent_at + 600
                self.assertTrue(await self.read())
                self.assert_open(order, state)
                fills = [] if filled is None else [trade_id_of(order_id, Decimal(filled))]
                self.assertEqual(fills, list(order.order_fills))
                if filled is None:
                    await self.assert_count_has_started_over(order)

    async def assert_that_nothing_counts_if_the_list_changes(self, change):
        """
        The order is the third one of the open orders, so it is on the second page. The change is made right after the first
        page, and gets the client order id of the first order.
        """
        first, _ = [await self.place(amount="0.1") for _ in range(2)]
        self.assertTrue(await self.read())
        order = await self.place_with_unknown_outcome(amount="0.1")
        order_id, self.sent_at = order.client_order_id, self.clock
        self.stand_in.hide_order(order_id)
        self.assertEqual(2, await self.passes_at(order, 300, 450))
        self.stand_in.hide_order(order_id, seconds=0)
        ask, refuse = self.connector._ask_for_account, self.stand_in.refuse_next

        async def ask_and_change(path_url, params=None):
            answer = await ask(path_url, params)
            if path_url == OPEN_PATH and params["start"] == "0":
                self.assertEqual((2, 3), (len(answer["orders"]), answer["total"]))
                change(first.client_order_id)
            return answer

        self.clock = self.sent_at + 600
        with (self.before_asking_for(order, lambda: refuse(ORDER_PATH, *PlainDialect.NOT_FOUND)),
              patch.object(self.connector, "_ask_for_account", ask_and_change),
              self.assertLogs(self.connector.logger(), level="ERROR") as logs):
            self.assertFalse(await self.read())
        self.assertIn(f"Order {order_id} could not be read", "\n".join(logs.output))
        self.assertEqual(UNKNOWN, order.exchange_order_id)  # no page has shown it
        self.assert_open(order)
        self.stand_in.hide_order(order_id)
        await self.assert_count_has_started_over(order)

    async def test_an_order_that_leaves_the_list_between_two_pages(self):
        await self.assert_that_nothing_counts_if_the_list_changes(
            lambda first_id: self.stand_in.end_order(first_id, PlainDialect.CANCELED))

    async def test_an_order_that_leaves_the_list_between_two_pages_while_another_one_comes_in(self):
        """So each page says the same total, and as many rows arrive."""
        def end_and_place(first_id):
            self.stand_in.end_order(first_id, PlainDialect.CANCELED)
            self.stand_in.place_order("of-somebody-else", self.PAIR, "buy", "limit", "100", "0.1")

        await self.assert_that_nothing_counts_if_the_list_changes(end_and_place)

    async def test_a_pass_that_is_broken_off_after_it_has_read_the_order(self):
        """
        Nothing that it has read is used. But the exchange has shown the order, so the misses before that do not count. And
        if it has shown a fill, the order never ends by that, although the fill is not booked yet.
        """
        await self.place_others()
        for filled in (None, "0.05"):
            with self.subTest(filled=filled):
                order = await self.place_hidden()
                order_id = order.client_order_id
                last = await self.place(amount="0.1")
                self.assertEqual(2, await self.passes_at(order, 300, 450))
                self.clock = self.sent_at + 460
                if filled is not None:
                    self.stand_in.fill(order_id, filled, "100", fee="0.01")
                self.stand_in.hide_order(order_id, seconds=0)
                request, reads, waiting = self.connector._request_order_snapshot, self.reads_of(order_id), []

                async def never_answer_about_the_last_one(asked_for):
                    if asked_for is last:
                        waiting.append(asked_for)
                        await asyncio.Event().wait()
                    return await request(asked_for)

                with patch.object(self.connector, "_request_order_snapshot", never_answer_about_the_last_one):
                    passing = asyncio.ensure_future(self.connector._update_order_status())
                    await self.until(lambda: waiting)
                    passing.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await passing
                self.assertEqual(reads + 1, self.reads_of(order_id))
                self.stand_in.hide_order(order_id)
                self.assert_open(order)
                if filled is None:
                    await self.assert_count_has_started_over(order)
                else:
                    await self.assert_that_the_fill_keeps_it_until_it_is_booked(order)

    async def assert_that_the_fill_keeps_it_until_it_is_booked(self, order):
        """The exchange has shown a fill of 0.05 that is not booked, and hides the order. After an hour it shows it again."""
        order_id, start = order.client_order_id, math.ceil(self.clock - self.sent_at) + 10
        self.assertEqual(0, await self.passes_at(order, *range(start, start + 3601, 150)))
        self.assertEqual(({}, Decimal(0)), (order.order_fills, order.executed_amount_base))
        self.assertNotIn(order_id, [failure.order_id for failure in self.failed.event_log])
        self.stand_in.hide_order(order_id, seconds=0)
        self.assertTrue(await self.read())
        self.assertEqual(
            (OrderState.PARTIALLY_FILLED, [trade_id_of(order_id, Decimal("0.05"))]),
            (order.current_state, list(order.order_fills)))

    async def place_two_missing(self):
        """Each of them has two misses, and its next check is at 600 seconds. The first one is asked for first."""
        await self.place_others()
        first, second = await self.place_hidden(), await self.place_without_arriving()
        self.assertEqual(4, await self.passes_at(first, 300, 450))
        self.assert_open(second)
        return first, second

    async def test_a_list_in_which_another_order_is_looked_for(self):
        """The first order has its third miss already in this pass. Then the list for the second one shows it."""
        first, second = await self.place_two_missing()
        looked = self.times_looked_in_lists()
        with self.before_asking_for(second, lambda: self.stand_in.hide_order(first.client_order_id, seconds=0)):
            await self.assert_ends_at(second, 600)
        self.assertEqual(looked + 2, self.times_looked_in_lists())
        self.assert_open(first)
        self.stand_in.hide_order(first.client_order_id)
        await self.assert_count_has_started_over(first)

    async def test_such_a_list_that_cannot_be_read(self):
        """It could have shown the first order. Nobody knows, so that one does not end in this pass either."""
        first, second = await self.place_two_missing()
        with self.before_asking_for(second, lambda: self.stand_in.refuse_next(OPEN_PATH, 500, "INTERNAL")):
            self.clock = self.sent_at + 600
            self.assertFalse(await self.read())
        self.assert_open(first)
        self.assert_open(second)
        self.assertEqual(4, await self.passes_at(first, 610, 760, 909.5))
        self.assert_open(second)

    async def test_a_fill_that_only_such_a_list_has_shown(self):
        """Also if the list cannot be read to its end after that."""
        for is_read_to_its_end in (True, False):
            with self.subTest(is_read_to_its_end=is_read_to_its_end):
                first, second = await self.place_two_missing()

                def show_a_fill():
                    self.stand_in.fill(first.client_order_id, "0.05", "100", fee="0.01")
                    self.stand_in.hide_order(first.client_order_id, seconds=0)
                    if not is_read_to_its_end:
                        self.stand_in.refuse_next(PAST_PATH, 500, "INTERNAL")

                self.clock = self.sent_at + 600
                with self.before_asking_for(second, show_a_fill):
                    self.assertEqual(is_read_to_its_end, await self.read())
                self.stand_in.hide_order(first.client_order_id)
                if is_read_to_its_end:
                    await self.until(lambda: not second.is_open, seconds=5)
                else:
                    await self.assert_count_has_started_over(second)
                await self.assert_that_the_fill_keeps_it_until_it_is_booked(first)

    async def test_a_row_of_the_list_of_changed_orders_that_cannot_be_used(self):
        """It does not say what has become of the order, but it says that there is one."""
        await self.place_others()
        order = await self.place_hidden()
        self.assertEqual(2, await self.passes_at(order, 300, 450))
        row = self.stand_in.dialect._order_row(self.stand_in.orders[order.client_order_id])
        snapshot = self.connector._snapshot_of({**row, "client_order_id": None, "state": "a new word"})
        self.clock = self.sent_at + 590
        with patch.object(self.connector, "_request_changed_snapshots", AsyncMock(return_value=[snapshot])):
            self.assertFalse(await self.read())
        self.assert_open(order)
        await self.assert_count_has_started_over(order)

    async def test_a_restart(self):
        order_id = (await self.place_without_arriving()).client_order_id
        await self.place_others()
        await self.passes_at(self.connector.in_flight_orders[order_id], 300, 450)
        await self.restart()
        order, self.sent_at = self.connector.in_flight_orders[order_id], self.clock
        self.assertEqual(0, await self.passes_at(order, 10, 150, 299.5))
        self.assertEqual(2, await self.passes_at(order, 300, 450, 599.5))
        await self.assert_ends_at(order, 600)
        self.assertEqual(1, len(self.sent_orders(order_id)))


class TestWhatIsNoMiss(MissingOrdersTestCase):
    async def test_while_no_order_was_ever_found_by_a_direct_question(self):
        """The question itself can be wrong then. As soon as it has found another order, the misses count."""
        order = await self.place_without_arriving()
        self.assertEqual(0, await self.passes_at(order, *range(150, 3601, 150)))
        await self.place(amount="0.1")
        self.assertEqual(0, await self.passes_at(order, 3610))  # it finds the other one
        self.assertEqual(2, await self.passes_at(order, 3620, 3770, 3919.5))
        await self.assert_ends_at(order, 3920)

    async def test_an_answer_that_cannot_be_used_does_not_show_that_the_question_finds_orders(self):
        """Also if it repeats the client order id that was asked for."""
        order, other = await self.place_without_arriving(), await self.place(amount="0.1")
        change = self.stand_in.change_next_answer
        for changes in ({"client_order_id": "of-somebody-else"}, {"client_order_id": None, "order_id": None},
                        {"order_id": "E-other"}, {"pair": self.OTHER_PAIR}, {"side": "sell"}, {"state": "a new word"}):
            with self.subTest(**changes), self.before_asking_for(other, lambda: change(ORDER_PATH, **changes)):
                self.clock += 300
                for _ in range(3):
                    self.clock += 150
                    self.assertFalse(await self.read())
                    self.assert_open(order)
                self.assertEqual(0, self.times_looked_in_lists())

    async def test_a_report_from_a_list_does_not_show_it_either(self):
        order, other = await self.place_without_arriving(), await self.place(amount="0.1")
        self.report(other.client_order_id, PlainDialect.CANCELED)
        self.assertEqual(OrderState.CANCELED, other.current_state)
        self.assertEqual(0, await self.passes_at(order, 300, 450, 600))

    async def test_an_answer_with_the_exchange_order_id_alone_does_show_it(self):
        """Every answer about the other order lacks the client order id, and is used all the same."""
        order, other = await self.place_without_arriving(), await self.place(amount="0.1")
        change = self.stand_in.change_next_answer
        with self.before_asking_for(other, lambda: change(ORDER_PATH, client_order_id=None)):
            self.assertEqual(0, await self.passes_at(order, 10))
            self.assertEqual(2, await self.passes_at(order, 300, 450))
            await self.assert_ends_at(order, 600)

    async def test_an_order_with_a_fill_never_ends_by_that_also_not_after_a_restart(self):
        """
        The recorder saves an order together with its fill, a moment before its state goes on. So after the restart it is OPEN
        until the exchange shows it again, but its fill is booked. The fill alone has to keep it from ending.
        """
        shown = await self.place_others()
        order_id = (await self.place(amount="0.1")).client_order_id
        self.stand_in.fill(order_id, "0.05", "100", fee="0.01")
        self.assertTrue(await self.read())
        self.stand_in.hide_order(order_id)
        for is_restarted, state in ((False, OrderState.PARTIALLY_FILLED), (True, OrderState.OPEN)):
            with self.subTest(is_restarted=is_restarted):
                if is_restarted:
                    await self.restart()
                order, self.sent_at = self.connector.in_flight_orders[order_id], self.clock
                reads = self.reads_of(order_id)
                looked = await self.passes_at(order, *range(150, 3601, 150), state=state)
                self.assertEqual((0, Decimal("0.05")), (looked, order.executed_amount_base))
                self.assertEqual(24, self.reads_of(order_id) - reads)
                self.assertTrue(self.connector._has_found_an_order)  # so only the fill is in the way
                self.assertIn(shown.client_order_id, self.connector.in_flight_orders)
                self.assertEqual([], self.failed.event_log)
        self.stand_in.hide_order(order_id, seconds=0)
        self.assertTrue(await self.read())
        self.assertEqual((OrderState.PARTIALLY_FILLED, 1), (order.current_state, len(order.order_fills)))

    async def test_neither_does_one_whose_fill_only_the_booked_report_still_knows(self):
        """It comes back without its trades and without its totals, as in test_polled_fills.py."""
        await self.place_others()
        order_id = (await self.place(amount="0.1")).client_order_id
        self.stand_in.fill(order_id, "0.05", "100", fee="0.01")
        self.assertTrue(await self.read())
        self.stand_in.hide_order(order_id)
        saved = self.saved_orders()
        await self.restart_with({**saved, order_id: with_fingerprint({
            **saved[order_id], "executed_amount_base": "0", "executed_amount_quote": "0", "order_fills": {}})})
        self.assertEqual({}, self.connector._damaged_orders)
        order, self.sent_at = self.connector.in_flight_orders[order_id], self.clock
        self.assertEqual(({}, Decimal(0)), (order.order_fills, order.executed_amount_base))
        self.assertEqual(0, await self.passes_at(order, *range(150, 3601, 150)))
        self.assertTrue(self.connector._has_found_an_order)  # so only the fill is in the way
        self.assertEqual([], self.failed.event_log)

    async def test_a_question_about_this_order_alone(self):
        """Only a pass counts. Somebody who asks often must not end an order sooner."""
        await self.place_others()
        order = await self.place_without_arriving()
        for seconds in range(300, 1501, 150):
            self.clock = self.sent_at + seconds
            self.assertEqual(OrderState.OPEN, (await self.connector._request_order_status(order)).new_state)
            self.assert_open(order)
        self.assertEqual(0, self.times_looked_in_lists())
        self.assertEqual(2, await self.passes_at(order, 1510, 1660))
        await self.assert_ends_at(order, 1810)

    async def test_an_error_that_somebody_hands_to_the_inherited_method(self):
        order = await self.place_without_arriving()
        not_found = PolledRefusalError(*PlainDialect.NOT_FOUND, "made up")
        self.assertTrue(self.connector._is_order_not_found_during_status_update_error(not_found))
        for error in (not_found, PolledRefusalError(404, "SOMETHING_ELSE", "made up"), PolledAuthError("made up"),
                      TimeoutError("a secret"), IOError("a secret")):
            with self.subTest(repr(error)):
                self.assertEqual(
                    error is not_found, self.connector._is_order_not_found_during_status_update_error(error))
                for _ in range(self.connector._order_tracker.lost_order_count_limit + 2):
                    with self.assertLogs(self.connector.logger(), level="WARNING") as logs:
                        await self.connector._handle_update_error_for_active_order(order, error)
                    [line] = [record.getMessage() for record in logs.records]
                    self.assertIn(order.client_order_id, line)
                    self.assertNotIn("a secret", line)
                    self.assert_open(order)

    async def test_an_order_that_leaves_the_tracker_while_the_lists_are_read_leaves_nothing_behind(self):
        await self.place_others()
        order = await self.place_without_arriving()
        order_id, find = order.client_order_id, self.connector._find_order_in_lists

        async def find_while_it_leaves(asked_for):
            self.connector.stop_tracking_order(asked_for.client_order_id)
            return await find(asked_for)

        await self.passes_at(order, 300)
        self.assertEqual([order_id], list(self.connector._misses))
        self.patch(self.connector, "_find_order_in_lists", find_while_it_leaves)
        self.clock = self.sent_at + 450
        self.assertTrue(await self.read())
        self.assertEqual(2, self.times_looked_in_lists())
        self.assertEqual({}, self.connector._misses)
        self.assertNotIn(order_id, self.connector._sent_at)
        self.assertEqual([], self.failed.event_log)

    async def test_each_page_of_both_lists_is_read(self):
        """A page has two rows. The order is on the second one of the open orders, and the past ones are read all the same."""
        await self.place_others()
        for _ in range(2):
            await self.place(amount="0.1")
        order = await self.place_with_unknown_outcome(amount="0.1")
        order_id, self.sent_at = order.client_order_id, self.clock
        self.stand_in.hide_order(order_id)
        await self.passes_at(order, 300)

        def pages(path):
            return [request.parameters["start"] for request in self.stand_in.requests_for(path)]

        self.assertEqual((["0", "2"], ["0"]), (pages(OPEN_PATH), pages(PAST_PATH)))
        self.stand_in.hide_order(order_id, seconds=0)
        refuse = self.stand_in.refuse_next
        with self.before_asking_for(order, lambda: refuse(ORDER_PATH, *PlainDialect.NOT_FOUND)):
            await self.passes_at(order, 450)
        self.assertEqual((["0", "2"] * 2, ["0"] * 2), (pages(OPEN_PATH), pages(PAST_PATH)))
        self.assertEqual(self.stand_in.orders[order_id].exchange_order_id, order.exchange_order_id)


class TestAnExchangeThatCannotSayNotFound(MissingOrdersTestCase):
    CONNECTOR = PlainExchangeThatCannotSayNotFound

    async def test_an_order_that_is_hidden_for_an_hour_is_still_tracked_with_its_hold(self):
        """It is named once per interval of 300 seconds. The other order never arrived, and that makes no difference."""
        self.assertFalse(self.connector.RECOGNIZES_NOT_FOUND_ORDERS)
        hidden = await self.place_with_unknown_outcome(amount="0.1")
        self.stand_in.hide_order(hidden.client_order_id)
        never_arrived = await self.place_without_arriving()
        await self.place_others()
        orders = {order.client_order_id: order for order in (hidden, never_arrived)}
        with self.assertLogs(self.connector.logger(), level="WARNING") as logs:
            await self.passes_at(hidden, *range(150, 3601, 150))
        lines = [record.getMessage() for record in logs.records]
        self.assertEqual(24, len(lines))
        await self.connector._update_balances()
        self.assertEqual(set(orders), set(self.connector._holds))
        for order_id, order in orders.items():
            self.assertEqual(12, len([line for line in lines if f"does not show order {order_id}" in line]))
            self.assert_open(order)
            self.assertIn(order_id, self.saved_orders())
            self.assertEqual(1, len(self.sent_orders(order_id)))
        self.assertEqual(([], [], []), (
            self.failed.event_log, self.stand_in.requests_for(OPEN_PATH), self.stand_in.requests_for(PAST_PATH)))
        self.stand_in.hide_order(hidden.client_order_id, seconds=0)
        self.assertTrue(await self.read())
        self.assertEqual(self.stand_in.orders[hidden.client_order_id].exchange_order_id, hidden.exchange_order_id)
