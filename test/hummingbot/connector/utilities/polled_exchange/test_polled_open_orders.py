"""The question for all open orders of a pair: each page is read once, and pages that do not fit together are an error."""

import asyncio
import time
from dataclasses import replace
from test.hummingbot.connector.utilities.polled_exchange.plain_polled_exchange import PlainPolledExchange, ReadingTestCase
from test.hummingbot.connector.utilities.polled_exchange.polled_stand_in import PlainDialect
from unittest.mock import AsyncMock, patch

from hummingbot.connector.utilities.polled_exchange import polled_constants as CONSTANTS
from hummingbot.connector.utilities.polled_exchange.polled_errors import PolledAnswerIncompleteError
from hummingbot.connector.utilities.polled_exchange.polled_exchange_base import PolledExchangeBase
from hummingbot.core.data_type.in_flight_order import OrderState

UNKNOWN, MARKER = CONSTANTS.UNKNOWN_EXCHANGE_ORDER_ID, CONSTANTS.NO_CLIENT_ID_MARKER
OPEN_PATH, ORDER_PATH = PlainDialect.OPEN_ORDERS_PATH, PlainDialect.ORDER_PATH


class OpenOrdersTestCase(ReadingTestCase):
    def put(self, key, pair=ReadingTestCase.PAIR, **changes):
        """An order that somebody else has placed. The key is its client order id, unless the changes have another one."""
        order = self.stand_in.place_order(key, pair, "buy", "limit", "99", "0.1")
        for name, value in changes.items():
            setattr(order, name, value)
        return order

    def put_five(self):
        """They are on three pages. Gives their client order ids."""
        return [self.put(f"foreign-{number}").client_order_id for number in range(5)]

    async def ask(self, trading_pair=ReadingTestCase.PAIR):
        return await self.connector.open_order_ids_on_exchange(trading_pair)

    async def assert_no_list(self, trading_pair=ReadingTestCase.PAIR):
        """There is an error instead, and nothing in it is a secret. Gives its text."""
        with self.assertRaises(PolledAnswerIncompleteError) as raised:
            await self.ask(trading_pair)
        self.assertTrue(raised.exception.__suppress_context__)
        text = str(raised.exception)
        self.assertIn(f"The open orders of {trading_pair} could not be read completely", text)
        for secret in self.stand_in.secrets():
            self.assertNotIn(secret, text)
        return text

    def before_page(self, number, set_up):
        """For a with block. This is done right before the connector asks for that page of a list, the first one is 0."""
        ask, pages = self.connector._ask_for_account, []

        async def count_and_ask(path_url, params=None):
            if path_url == OPEN_PATH:
                pages.append(path_url)
                if len(pages) == number + 1:
                    set_up()
            return await ask(path_url, params=params)

        return patch.object(self.connector, "_ask_for_account", count_and_ask)

    def with_changed_rows(self, **changes):
        """For a with block. Each row about an order has these fields."""
        whole_row = self.stand_in.dialect._order_row
        return patch.object(self.stand_in.dialect, "_order_row", lambda order: {**whole_row(order), **changes})

    def with_pages(self, *pages):
        """For a with block. The class has read these pages, whatever was asked for. Each is some orders, and a total or None."""
        answer = [
            ([self.connector._snapshot_of(self.stand_in.dialect._order_row(order)) for order in orders], total)
            for orders, total in pages]
        return patch.object(self.connector, "_request_open_orders", AsyncMock(return_value=answer))

    def pages_asked_for(self):
        """Where each page began that the connector has asked for."""
        return [request.parameters["start"] for request in self.stand_in.requests_for(OPEN_PATH)]


class TestTheList(OpenOrdersTestCase):
    async def test_it_has_each_open_order_of_all_pages_once_whoever_has_placed_it(self):
        order_id = (await self.place(amount="0.1")).client_order_id
        unknown_id = (await self.place_with_unknown_outcome(amount="0.1")).client_order_id
        foreign_ids = [self.put(f"foreign-{number}").client_order_id for number in range(3)]
        self.assertCountEqual([order_id, unknown_id, *foreign_ids], await self.ask())
        self.assertEqual(
            [{"pair": self.PAIR, "start": start} for start in ("0", "2", "4")],  # each page once
            [request.parameters for request in self.stand_in.requests_for(OPEN_PATH)])

    async def test_a_list_with_one_page_is_read_once(self):
        order_ids = [self.put(f"foreign-{number}").client_order_id for number in range(2)]
        self.assertCountEqual(order_ids, await self.ask())
        self.assertEqual(["0"], self.pages_asked_for())

    async def test_an_order_without_a_client_order_id_has_the_marker_and_its_exchange_order_id(self):
        self.assertEqual("no-client-id:", MARKER)
        expected = [self.put("foreign").client_order_id]
        for number, client_order_id in enumerate((None, "", " ", 17)):
            order = self.put(f"key-{number}", client_order_id=client_order_id)
            expected.append(f"no-client-id:{order.exchange_order_id}")
        self.assertCountEqual(expected, await self.ask())

    async def test_it_has_no_order_that_has_ended_and_none_of_another_pair(self):
        self.assertEqual([], await self.ask())
        for key in ("open", "partly", "filled", "ended"):
            self.put(key)
        self.put("other", self.OTHER_PAIR)
        self.stand_in.fill("partly", "0.05", "99")
        self.stand_in.fill("filled", "0.1", "99")
        self.stand_in.end_order("ended", PlainDialect.CANCELED)
        self.assertCountEqual(["open", "partly"], await self.ask())
        self.assertEqual(["other"], await self.ask(self.OTHER_PAIR))

    async def test_rows_of_another_pair_are_left_out_if_the_exchange_gives_all_of_them(self):
        """They count for the total all the same: that is the one of the whole list."""
        with self.with_pages(([self.put("mine"), self.put("other", self.OTHER_PAIR)], 2)):
            self.assertEqual(["mine"], await self.ask())
            self.assertEqual(["other"], await self.ask(self.OTHER_PAIR))

    async def test_an_order_that_is_twice_on_one_page_is_there_once_but_two_orders_with_the_same_id_are_there_twice(self):
        first, without_id = self.put("first"), self.put("second", client_order_id=None)
        with self.with_pages(([first, without_id, first, without_id], None)):
            self.assertCountEqual(["first", f"{MARKER}{without_id.exchange_order_id}"], await self.ask())
        with self.with_pages(([first], 2), ([self.put("third", client_order_id="first")], 2)):
            self.assertEqual(["first", "first"], await self.ask())

    async def test_orders_of_two_pairs_with_the_same_client_order_id_are_two_although_no_row_has_the_other_id(self):
        """So the one of another pair does not take the place of the one that was asked for."""
        mine = self.put("both", exchange_order_id=None)
        other = replace(mine, pair=self.OTHER_PAIR)
        for pages in (([mine, other],), ([other, mine],), ([mine], [other])):
            with self.subTest(pairs=[[order.pair for order in page] for page in pages]):
                with self.with_pages(*((page, 2) for page in pages)):
                    self.assertEqual(["both"], await self.ask())
                    self.assertEqual(["both"], await self.ask(self.OTHER_PAIR))

    async def test_it_waits_for_no_status_pass(self):
        """A pass can take minutes, and it has this lock until its end."""
        self.put("foreign")
        async with self.connector._reconcile_lock:
            self.assertEqual(["foreign"], await asyncio.wait_for(self.ask(), timeout=10))


class TestNoPartOfAList(OpenOrdersTestCase):
    PAGES = 3  # of a list with five orders

    async def test_a_missing_page_is_an_error_whichever_it_is(self):
        order_ids = self.put_five()
        for number in range(self.PAGES):
            with self.subTest(page=number):
                with self.before_page(number, lambda: self.stand_in.truncate_next_list(OPEN_PATH)):
                    await self.assert_no_list()
                self.assertCountEqual(order_ids, await self.ask())

    async def test_a_page_that_cannot_be_read_is_an_error_whichever_it_is(self):
        order_ids = self.put_five()
        stand_in = self.stand_in

        def close_the_connection():
            for _ in range(2):  # aiohttp itself asks a second time
                stand_in.drop_next_request(OPEN_PATH, is_closed=True)

        for name, set_up in (
                ("HTTP 500", lambda: stand_in.refuse_next(OPEN_PATH, 500, "INTERNAL")),
                ("HTTP 503", lambda: stand_in.refuse_next(OPEN_PATH, 503, "BUSY")),
                ("HTTP 404, code ORDER_NOT_FOUND", lambda: stand_in.refuse_next(OPEN_PATH, *PlainDialect.NOT_FOUND)),
                ("HTTP 307", lambda: stand_in.redirect_next(OPEN_PATH, 307)),
                ("refused the key", lambda: stand_in.refuse_next(OPEN_PATH, *PlainDialect.BAD_SIGNATURE)),
                ("", close_the_connection),
                ("", lambda: stand_in.cut_next_answer(OPEN_PATH)),
                ("", lambda: stand_in.change_next_answer(OPEN_PATH, orders=None)),
                ("", lambda: stand_in.change_next_answer(OPEN_PATH, orders=["a text"])),
                ("", lambda: stand_in.change_next_answer(OPEN_PATH, total=None))):
            for number in range(self.PAGES):
                with self.subTest(name, page=number):
                    with self.before_page(number, set_up):
                        self.assertIn(name, await self.assert_no_list())
                    self.assertEqual([], stand_in._faults)
                    self.assertCountEqual(order_ids, await self.ask())

    async def test_a_total_that_is_not_the_number_of_rows_is_an_error_whichever_page_names_it(self):
        """The rows of all pages count, also those of another pair. An exchange that names no total is taken at its rows."""
        first, second = self.put("first"), self.put("second", self.OTHER_PAIR)
        for totals in ((3, 3), (3, 2), (2, 3), (1, 1), (None, 1), (0, None)):
            with self.subTest(totals=totals), self.with_pages(([first], totals[0]), ([second], totals[1])):
                self.assertIn("another number of orders than its pages have", await self.assert_no_list())
        for totals in ((2, 2), (None, 2), (None, None)):
            with self.subTest(totals=totals), self.with_pages(([first], totals[0]), ([second], totals[1])):
                self.assertEqual(["first"], await self.ask())

    async def test_an_order_that_ends_between_two_pages_moves_the_others_and_so_it_is_an_error(self):
        """The third order would be on no page: it is the second one of the list by then, and the next page begins after it."""
        first, *others = self.put_five()
        with self.before_page(1, lambda: self.stand_in.end_order(first, PlainDialect.CANCELED)):
            await self.assert_no_list()
        self.assertCountEqual(others, await self.ask())

    async def test_an_order_that_comes_twice_on_different_pages_is_an_error_although_the_numbers_fit(self):
        """A new order at the front moves the second one onto the next page, and the third one ends. Both pages say three."""
        for key in ("first", "second", "third"):
            self.put(key)

        def move_the_second_one():
            self.stand_in.end_order("third", PlainDialect.CANCELED)
            new = self.put("new")
            self.stand_in.orders = {"new": new, **self.stand_in.orders}

        with self.before_page(1, move_the_second_one):
            self.assertIn("An order is on two pages", await self.assert_no_list())
        self.assertCountEqual(["new", "first", "second"], await self.ask())

    async def test_so_it_is_if_the_exchange_names_no_total_whatever_order_that_is(self):
        orders = self.put("own"), self.put("key", client_order_id=None), self.put("other", self.OTHER_PAIR)
        for number, twice in enumerate(orders):
            with self.subTest(number=number), self.with_pages((orders, None), ([twice], None)):
                self.assertIn("An order is on two pages", await self.assert_no_list())

    async def test_so_it_is_if_one_of_the_two_rows_lacks_an_id(self):
        """The total fits each time. By the other id both rows are about the same order."""
        whole = self.put("own")
        without, empty = replace(whole, client_order_id=None), replace(whole, client_order_id="")
        without_exchange_id = replace(whole, exchange_order_id=None)
        for first, second in (
                (whole, without), (without, whole), (whole, empty), (without, empty), (empty, without),
                (whole, without_exchange_id), (without_exchange_id, whole)):
            with self.subTest(ids=[(order.client_order_id, order.exchange_order_id) for order in (first, second)]):
                with self.with_pages(([first], 2), ([second], 2)):
                    self.assertIn("An order is on two pages", await self.assert_no_list())

    async def test_rows_that_are_no_list_are_no_page_without_orders(self):
        """There is no order, so the total fits to them."""
        for orders in ({}, "", None, 0, False):
            with self.subTest(orders=orders):
                self.stand_in.change_next_answer(OPEN_PATH, orders=orders)
                self.assertIn("has no list of them", await self.assert_no_list())
        self.assertEqual([], await self.ask())

    async def test_a_next_page_that_is_not_after_this_one_is_an_error_and_is_not_asked_for(self):
        """Without any order the first page once more would even look like a good answer."""
        async def assert_error(number, following):
            asked = len(self.pages_asked_for())
            with self.before_page(number, lambda: self.stand_in.change_next_answer(OPEN_PATH, next=following)):
                self.assertIn("names a next one that is not after it", await self.assert_no_list())
            self.assertEqual(["0", "2"][:number + 1], self.pages_asked_for()[asked:])

        await assert_error(0, 0)
        order_ids = self.put_five()
        for number, following in ((0, 0), (0, -2), (0, "2"), (0, 2.0), (0, True), (1, 2), (1, 0)):
            with self.subTest(page=number, following=following):
                await assert_error(number, following)
        self.assertEqual(order_ids, await self.ask())

    async def test_nothing_is_read_a_second_time_so_a_change_that_keeps_the_numbers_is_not_found(self):
        """
        That is a known limit, see open_order_ids_on_exchange. Before the second page the first order ends, and another one is
        placed. The third order moves up to a place that was read already, so it is on no page.
        """
        first, second, _, *others = self.put_five()

        def replace_the_first_one():
            self.stand_in.end_order(first, PlainDialect.CANCELED)
            self.put("later")

        with self.before_page(1, replace_the_first_one):
            self.assertEqual([first, second, *others, "later"], await self.ask())
        self.assertEqual(["0", "2", "4"], self.pages_asked_for())

    async def test_a_row_that_does_not_say_which_order_or_which_pair_it_is_about_is_an_error(self):
        """A pair that is only written badly is not another pair. Without its order the list would be empty here."""
        self.put("foreign")
        for changes in (
                {"client_order_id": None, "order_id": None}, {"client_order_id": "", "order_id": " "},
                {"client_order_id": [], "order_id": 5}, {"pair": None}, {"pair": ""}, {"pair": ["COIN-USD"]},
                {"pair": "COIN-USD "}, {"pair": " COIN-USD"}, {"pair": "COIN-USD\n"}, {"pair": "COIN -USD"},
                {"pair": "COIN\u00a0-USD"}, {"pair": "COIN\u200b-USD"}, {"pair": "coin-usd"}, {"pair": "COINUSD"},
                {"pair": "COIN_USD"}, {"pair": "COIN/USD"}, {"pair": "COIN-"}, {"pair": "-USD"}, {"pair": "COIN-USD-"}):
            with self.subTest(**changes):
                with self.with_changed_rows(**changes):
                    await self.assert_no_list()
        self.assertEqual(["foreign"], await self.ask())

    async def test_a_page_that_never_comes_is_an_error_after_the_time_of_one_question(self):
        order_ids = self.put_five()
        with patch.object(PlainPolledExchange, "ORDER_POLL_INTERVAL", 1.0):
            with self.before_page(2, lambda: self.stand_in.drop_next_request(OPEN_PATH)):
                self.assertIn("TimeoutError", await asyncio.wait_for(self.assert_no_list(), timeout=10))
        self.assertCountEqual(order_ids, await self.ask())

    async def test_a_pair_that_the_exchange_does_not_have_is_an_error_and_no_empty_list(self):
        await self.assert_no_list("NO-PAIR")
        self.assertEqual([], self.stand_in.requests_for(OPEN_PATH))

    async def test_a_class_that_cannot_ask_this_question_gives_the_same_error(self):
        with patch.object(PlainPolledExchange, "_request_open_orders", PolledExchangeBase._request_open_orders):
            self.assertIn("NotImplementedError", await self.assert_no_list())


class TestWhatElseItChanges(OpenOrdersTestCase):
    async def test_after_too_many_requests_neither_this_question_nor_a_pass_asks_for_anything(self):
        await self.place(amount="0.1")
        for path, question in ((ORDER_PATH, self.read), (OPEN_PATH, self.assert_no_list)):
            with self.subTest(path=path):
                self.connector._no_orders_until = 0.0
                self.stand_in.refuse_next(path, 429, "TOO_MANY", retry_after="60")
                await question()
                self.assertLess(time.monotonic() + 50, self.connector._no_orders_until)
                requests = len(self.stand_in.requests)
                self.assertIn("HTTP 429", await self.assert_no_list())
                self.assertFalse(await self.read())
                self.assertEqual(requests, len(self.stand_in.requests))

    async def test_a_shorter_wait_does_not_replace_a_longer_one(self):
        """The request of this question has left when a pass gets HTTP 429. Then this one gets it too, with a shorter wait."""
        until, refusal = time.monotonic() + 200, self.stand_in.dialect.refusal

        def refuse_after_the_longer_one(status, code):
            self.connector._no_orders_until = until
            return refusal(status, code)

        self.stand_in.refuse_next(OPEN_PATH, 429, "TOO_MANY", retry_after="20")
        with patch.object(self.stand_in.dialect, "refusal", refuse_after_the_longer_one):
            await self.assert_no_list()
        self.assertEqual((["0"], []), (self.pages_asked_for(), self.stand_in._faults))
        self.assertEqual(until, self.connector._no_orders_until)

    async def test_after_too_many_requests_of_a_pass_the_next_page_is_not_asked_for_but_a_cancel_leaves(self):
        """The first page is still under way when the pass gets HTTP 429."""
        order = await self.place(amount="0.1")
        self.put_five()
        ask, passes = self.connector._ask_for_account, []

        async def ask_while_a_pass_runs(path_url, params=None):
            answer = await ask(path_url, params=params)
            if path_url == OPEN_PATH and not passes:
                self.stand_in.refuse_next(ORDER_PATH, 429, "TOO_MANY", retry_after="60")
                passes.append(await asyncio.ensure_future(self.read()))
            return answer

        with patch.object(self.connector, "_ask_for_account", ask_while_a_pass_runs):
            self.assertIn("HTTP 429", await self.assert_no_list())
        self.assertEqual(([False], ["0"]), (passes, self.pages_asked_for()))
        self.assertLess(time.monotonic() + 50, self.connector._no_orders_until)
        self.assertTrue(await self.connector._ask_to_cancel(order))
        self.assertEqual(1, len(self.stand_in.requests_for(PlainDialect.CANCEL_PATH)))

    async def test_after_a_refusal_of_the_key_no_new_order_is_accepted(self):
        self.stand_in.refuse_next(OPEN_PATH, *PlainDialect.BAD_SIGNATURE)
        await self.assert_no_list()
        self.assertFalse(self.connector.status_dict["account_balance"])
        self.assertEqual(OrderState.FAILED, (await self.place(amount="0.1")).current_state)
        self.assertIn("refuses the key", self.failed.event_log[-1].error_message)

    async def test_it_changes_and_saves_nothing_of_an_order_not_even_that_the_exchange_has_shown_it(self):
        """So the rule for missing orders ends an order that only this list has shown, like any other one."""
        self.patch(CONSTANTS, "MISSING_ORDER_MIN_SECONDS", 0.0)
        self.patch(CONSTANTS, "MISSING_ORDER_CHECK_INTERVAL", 0.0)
        listed = await self.place_with_unknown_outcome(amount="0.1")
        order_id = listed.client_order_id
        before = listed.to_json(), list(self.events), self.saved_orders()
        self.assertEqual([order_id], await self.ask())
        self.assertEqual(before, (listed.to_json(), self.events, self.saved_orders()))
        self.stand_in.hide_order(order_id)
        await self.place(amount="0.1")  # the pass has to find one, or nothing counts as missing
        for _ in range(3):
            self.assertTrue(await self.read())
            self.assertTrue(listed.is_open)
        self.assertTrue(await self.read())
        await self.until(lambda: not listed.is_open)
        self.assertEqual((OrderState.FAILED, UNKNOWN), (listed.current_state, listed.exchange_order_id))
        self.assertEqual("PolledOrderMissingError", self.failed.event_log[-1].error_type)

    async def test_so_it_is_if_a_page_after_the_one_with_the_order_fails(self):
        self.patch(CONSTANTS, "MISSING_ORDER_MIN_SECONDS", 0.0)
        self.patch(CONSTANTS, "MISSING_ORDER_CHECK_INTERVAL", 0.0)
        await self.place(amount="0.1")
        self.assertTrue(await self.read())  # the question has found an order, so from now on misses count
        self.put_five()
        for name, set_up in (
                ("refused", lambda: self.stand_in.refuse_next(OPEN_PATH, 500, "INTERNAL")),
                ("missing", lambda: self.stand_in.truncate_next_list(OPEN_PATH)),
                ("unreadable", lambda: self.stand_in.change_next_answer(OPEN_PATH, orders=["a text"]))):
            with self.subTest(name):
                order = await self.place_with_unknown_outcome(amount="0.1")
                order_id = order.client_order_id
                # So it is on the first page.
                self.stand_in.orders = {order_id: self.stand_in.orders[order_id], **self.stand_in.orders}
                before = order.to_json(), list(self.events), self.saved_orders()
                asked = len(self.pages_asked_for())
                with self.before_page(1, set_up):
                    await self.assert_no_list()
                self.assertEqual("0", self.pages_asked_for()[asked])
                self.assertEqual(before, (order.to_json(), self.events, self.saved_orders()))
                self.stand_in.hide_order(order_id)
                for _ in range(2):
                    self.assertTrue(await self.read())
                    self.assertTrue(order.is_open)
                self.assertTrue(await self.read())
                await self.until(lambda: not order.is_open)
                self.assertEqual((OrderState.FAILED, UNKNOWN), (order.current_state, order.exchange_order_id))
                self.assertEqual(
                    (order_id, "PolledOrderMissingError"),
                    (self.failed.event_log[-1].order_id, self.failed.event_log[-1].error_type))
