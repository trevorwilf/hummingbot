"""The question for all open orders of a pair: it gives the whole list or an error, and never a part of the list."""

import asyncio
import time
from test.hummingbot.connector.utilities.polled_exchange.plain_polled_exchange import PlainPolledExchange, ReadingTestCase
from test.hummingbot.connector.utilities.polled_exchange.polled_stand_in import PlainDialect
from unittest.mock import patch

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

    def with_answer(self, *orders):
        """For a with block. The class has read these orders of the exchange, whatever was asked for."""
        snapshots = [self.connector._snapshot_of(self.stand_in.dialect._order_row(order)) for order in orders]

        async def give_them(_):
            for snapshot in snapshots:
                yield snapshot

        return patch.object(self.connector, "_request_open_orders", give_them)

    def pages_asked_for(self):
        """Where each page began that the connector has asked for."""
        return [request.parameters["start"] for request in self.stand_in.requests_for(OPEN_PATH)]

    async def place_filled_in_part(self):
        """An order of unknown outcome. The exchange has it, with a fill, and only the list of open orders says so."""
        order = await self.place_with_unknown_outcome(amount="0.1")
        self.stand_in.fill(order.client_order_id, "0.05", "100", fee="0.05")
        return order

    async def assert_never_ends(self, order):
        """
        The exchange says from now on that it does not have this order. Another one that it has never shown ends by the same
        answers. This one stays open with its hold, and nothing of it is booked.
        """
        self.patch(CONSTANTS, "MISSING_ORDER_MIN_SECONDS", 0.0)
        self.patch(CONSTANTS, "MISSING_ORDER_CHECK_INTERVAL", 0.0)
        order_id = order.client_order_id
        self.stand_in.hide_order(order_id)
        missing = await self.place_with_unknown_outcome(amount="0.1")
        self.stand_in.hide_order(missing.client_order_id)
        await self.place(amount="0.1")  # the pass has to find one, or nothing counts as missing
        for _ in range(4):
            self.assertTrue(await self.read())
        await self.until(lambda: not missing.is_open)
        self.assertEqual(OrderState.FAILED, missing.current_state)
        for _ in range(4):
            self.assertTrue(await self.read())
        self.assertEqual((UNKNOWN, OrderState.OPEN, {}), (order.exchange_order_id, order.current_state, order.order_fills))
        self.assertIs(order, self.connector.in_flight_orders.get(order_id))
        self.assertIn(order_id, self.connector._holds)


class TestTheList(OpenOrdersTestCase):
    async def test_it_has_each_open_order_of_all_pages_once_whoever_has_placed_it(self):
        order_id = (await self.place(amount="0.1")).client_order_id
        unknown_id = (await self.place_with_unknown_outcome(amount="0.1")).client_order_id
        foreign_ids = [self.put(f"foreign-{number}").client_order_id for number in range(3)]
        self.assertCountEqual([order_id, unknown_id, *foreign_ids], await self.ask())
        self.assertEqual(
            [{"pair": self.PAIR, "start": start} for start in ("0", "2", "4")] * 2,  # see _request_open_orders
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
        with self.with_answer(self.put("mine"), self.put("other", self.OTHER_PAIR)):
            self.assertEqual(["mine"], await self.ask())
            self.assertEqual(["other"], await self.ask(self.OTHER_PAIR))

    async def test_an_order_that_was_shown_twice_is_there_once_but_two_orders_with_the_same_id_are_there_twice(self):
        first, without_id = self.put("first"), self.put("second", client_order_id=None)
        with self.with_answer(first, without_id, first, without_id):
            self.assertCountEqual(["first", f"{MARKER}{without_id.exchange_order_id}"], await self.ask())
        with self.with_answer(first, self.put("third", client_order_id="first")):
            self.assertEqual(["first", "first"], await self.ask())

    async def test_it_waits_for_no_status_pass(self):
        """A pass can take minutes, and it has this lock until its end."""
        self.put("foreign")
        async with self.connector._reconcile_lock:
            self.assertEqual(["foreign"], await asyncio.wait_for(self.ask(), timeout=10))


class TestNoPartOfAList(OpenOrdersTestCase):
    PAGES = 6  # of a list with five orders: it has three, and each of them is read twice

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

    async def test_an_order_that_ends_between_two_pages_moves_the_others_and_so_it_is_an_error(self):
        """The third order would be on no page: it is the second one of the list by then, and the next page begins after it."""
        first, *others = self.put_five()
        with self.before_page(1, lambda: self.stand_in.end_order(first, PlainDialect.CANCELED)):
            await self.assert_no_list()
        self.assertCountEqual(others, await self.ask())

    async def test_so_it_is_if_another_order_is_placed_at_the_same_time_although_each_page_says_the_same_length(self):
        """
        Before the second page that puts the third order on no page, and it is open all the time. All three pages say five
        then, and five different orders are on them.
        """
        open_ids = self.put_five()
        for number in range(1, self.PAGES):
            with self.subTest(page=number):
                def replace_the_first_one():
                    self.stand_in.end_order(open_ids.pop(0), PlainDialect.CANCELED)
                    open_ids.append(self.put(f"later-{number}").client_order_id)

                with self.before_page(number, replace_the_first_one):
                    await self.assert_no_list()
                self.assertCountEqual(open_ids, await self.ask())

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

    async def test_an_order_in_the_list_never_ends_as_a_missing_one_and_nothing_else_of_it_changes(self):
        listed = await self.place_filled_in_part()
        before, events = listed.to_json(), list(self.events)
        self.assertEqual([listed.client_order_id], await self.ask())
        self.assertEqual((before, events), (listed.to_json(), self.events))
        await self.assert_never_ends(listed)

    async def test_so_it_is_with_one_that_was_read_before_the_list_has_failed(self):
        """There is no list then. But the exchange has shown the order, on a page before or in a row before."""
        for name, number, set_up in (
                ("a later page", 1, lambda: self.stand_in.refuse_next(OPEN_PATH, 500, "INTERNAL")),
                ("the last page", 5, lambda: self.stand_in.truncate_next_list(OPEN_PATH)),
                ("the same page", 0, lambda: self.stand_in.change_next_answer(OPEN_PATH, total=None))):
            with self.subTest(name):
                for earlier_id in self.stand_in.orders:
                    self.stand_in.end_order(earlier_id, PlainDialect.CANCELED)
                listed = await self.place_filled_in_part()  # so it is on the first of three pages
                for each in range(4):
                    self.put(f"{name}-{each}")
                with self.before_page(number, set_up):
                    await self.assert_no_list()
                self.assertEqual([], self.stand_in._faults)
                await self.assert_never_ends(listed)

    async def test_a_row_that_is_no_order_hides_none_of_the_others_of_its_page(self):
        listed = await self.place_filled_in_part()
        row = self.stand_in.dialect._order_row(self.stand_in.orders[listed.client_order_id])
        self.stand_in.change_next_answer(OPEN_PATH, orders=["a text", None, row], total=3)
        await self.assert_no_list()
        await self.assert_never_ends(listed)

    async def test_so_it_is_after_a_restart_until_the_exchange_shows_the_order_again(self):
        """Nothing else that is saved says that the exchange had it: neither a fill nor an exchange order id."""
        order_id = (await self.place_filled_in_part()).client_order_id
        self.assertNotIn("polled_shown", self.saved_orders()[order_id])
        self.assertEqual([order_id], await self.ask())
        saved = self.saved_orders()[order_id]
        self.assertEqual((UNKNOWN, "0", {}, True), tuple(
            saved[name] for name in ("exchange_order_id", "executed_amount_base", "order_fills", "polled_shown")))
        self.assertNotIn("polled_report", saved)
        for _ in range(2):  # what it says has to outlast more than one start
            await self.restart()
            self.assertEqual({}, self.connector._damaged_orders)
            order = self.connector.in_flight_orders[order_id]
            await self.assert_never_ends(order)
            self.assertIs(True, self.saved_orders()[order_id]["polled_shown"])
        self.stand_in.hide_order(order_id, seconds=0)
        self.assertTrue(await self.read())
        self.assertEqual((OrderState.PARTIALLY_FILLED, 1), (order.current_state, len(order.order_fills)))
        self.assertNotIn("polled_shown", self.saved_orders()[order_id])  # the exchange order id says the same

    async def test_if_it_could_not_be_saved_that_an_order_was_shown_the_next_pass_saves_it(self):
        order_id = (await self.place_filled_in_part()).client_order_id
        with self.without_saves():
            self.assertEqual([order_id], await self.ask())
        self.assertNotIn("polled_shown", self.saved_orders()[order_id])
        self.stand_in.hide_order(order_id)
        self.assertTrue(await self.read())
        self.assertIs(True, self.saved_orders()[order_id]["polled_shown"])
