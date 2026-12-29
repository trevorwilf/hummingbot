"""The prices of Webull: how they are asked for, when they are too old, and what the order books do not answer."""

import asyncio
import math
import threading
import time
from decimal import Decimal
from test.hummingbot.connector.exchange.webull.test_webull_rules_and_balances import (
    BUDGETS,
    INSTRUMENTS,
    SNAPSHOTS,
    WebullConnectorTestCase,
)
from unittest.mock import patch

from hummingbot.connector.exchange.webull import webull_constants as CONSTANTS
from hummingbot.connector.exchange.webull.webull_api_order_book_data_source import (
    WebullAPIOrderBookDataSource,
    WebullOrderBook,
)
from hummingbot.connector.exchange.webull.webull_exchange import WebullExchange
from hummingbot.connector.utilities.polled_exchange import polled_constants
from hummingbot.connector.utilities.polled_exchange.polled_errors import (
    PolledAnswerIncompleteError,
    PolledAuthError,
    PolledDepthNotAvailableError,
    PolledRefusalError,
)
from hummingbot.core.api_throttler.data_types import RateLimit


class TestAskingForPrices(WebullConnectorTestCase):
    def symbols_asked_for(self) -> list:
        return [request.parameters["symbols"].split(",") for request in self.stand_in.requests_for(SNAPSHOTS)]

    def shorten_the_times(self):
        """
        For the next connector. The real budget gives one request every 2 seconds, and an answer may take 5. Here it is one
        every 0.8 seconds, and an answer may take 2.
        """
        real = next(budget for budget in BUDGETS if budget.limit_id == SNAPSHOTS)
        self.assertEqual((1, 2, 5.0), (real.limit, real.time_interval, polled_constants.QUOTE_REQUEST_TIMEOUT))
        self.patch(CONSTANTS, "RATE_LIMITS", [
            RateLimit(limit_id=SNAPSHOTS, limit=1, time_interval=0.8) if budget.limit_id == SNAPSHOTS else budget
            for budget in CONSTANTS.RATE_LIMITS])
        self.patch(polled_constants, "QUOTE_REQUEST_TIMEOUT", 2.0)

    async def test_the_book_has_the_best_prices_with_their_sizes(self):
        await self.start_until_ready()
        book = self.connector.get_order_book(self.PAIR)
        self.assertIsInstance(book, WebullOrderBook)
        self.assertEqual([(70, 3.5)], [(row.price, row.amount) for row in book.bid_entries()])
        self.assertEqual([(71, 4.25)], [(row.price, row.amount) for row in book.ask_entries()])
        self.assertEqual(70.25, book.last_trade_price)

    async def test_each_poll_is_one_request_for_all_pairs(self):
        """Each poll puts one snapshot for each pair. So six of them are three polls, whatever was requested."""
        self.patch(WebullExchange, "QUOTE_POLL_INTERVAL", 0.5)  # after the third poll there is time to look
        # A check right between an answer and its poll would put the same quotes once more.
        self.patch(WebullAPIOrderBookDataSource, "AGE_CHECK_INTERVAL", 60)
        source, output = self.connector.order_book_tracker.data_source, asyncio.Queue()
        listener = asyncio.ensure_future(source.listen_for_order_book_snapshots(asyncio.get_running_loop(), output))
        try:
            messages = [await asyncio.wait_for(output.get(), timeout=20) for _ in range(6)]
            asked = [request.parameters for request in self.stand_in.requests_for(SNAPSHOTS)]
        finally:
            listener.cancel()
            await asyncio.gather(listener, return_exceptions=True)
        self.assertEqual([self.PAIR, self.OTHER_PAIR] * 3, [message.trading_pair for message in messages])
        self.assertEqual([{"symbols": "BTCUSD,ETHUSD", "category": "US_CRYPTO"}] * 3, asked)

    async def test_one_request_is_for_20_symbols_at_most(self):
        pairs = self.list_coins(45)
        await self.connector._update_quotes(pairs)
        self.assertEqual([20, 20, 5], [len(symbols) for symbols in self.symbols_asked_for()])
        self.assertEqual(
            {trading_pair: Decimal(bid) for bid, trading_pair in enumerate(pairs, start=1)},
            {trading_pair: quote.book.bids[0][0] for trading_pair, quote in self.connector._last_quotes.items()})

    async def test_a_poll_for_70_pairs_has_the_time_that_its_requests_need(self):
        """The four requests of this poll need longer than one of them may take."""
        pairs = self.list_coins(70)
        self.shorten_the_times()
        self.connector = self.new_connector(pairs)
        await self.connector.start_network()
        await self.until(lambda: len(self.connector._last_quotes) == 70, seconds=15)
        for bid, trading_pair in enumerate(pairs, start=1):
            self.assertEqual(bid + 1, self.ask_price(trading_pair))
        self.assertEqual([20, 20, 20, 10], [len(symbols) for symbols in self.symbols_asked_for()[:4]])
        # Each quote has the age of its own request.
        self.assertEqual(4, len({quote.request for quote in self.connector._last_quotes.values()}))

    async def test_who_asks_for_one_pair_each_at_the_same_time_shares_one_request(self):
        """With one request for each pair the fourth one would not get its turn in time."""
        pairs = self.list_coins(6)
        for last, trading_pair in enumerate(pairs, start=1):
            self.stand_in.set_quote(trading_pair, last, last + 1, last=last)
        self.shorten_the_times()

        async def last_prices():
            return await self.connector.get_last_traded_prices(pairs)

        async def last_prices_one_by_one():
            """Like the market data provider."""
            prices = await asyncio.gather(*(self.connector._get_last_traded_price(trading_pair) for trading_pair in pairs))
            return dict(zip(pairs, prices))

        async def last_prices_of_new_books():
            source = self.connector.order_book_tracker.data_source
            books = await asyncio.gather(*(source.get_new_order_book(trading_pair) for trading_pair in pairs))
            return {trading_pair: book.last_trade_price for trading_pair, book in zip(pairs, books)}

        for read in (last_prices, last_prices_one_by_one, last_prices_of_new_books):
            with self.subTest(read=read.__name__):
                self.connector = self.new_connector(pairs)
                asked = self.number_of_requests(SNAPSHOTS)
                self.assertEqual({trading_pair: last for last, trading_pair in enumerate(pairs, start=1)}, await read())
                self.assertEqual([["C1USD", "C2USD", "C3USD", "C4USD", "C5USD", "C6USD"]], self.symbols_asked_for()[asked:])

    async def test_70_who_ask_for_one_pair_each_get_four_requests_that_wait_for_each_other(self):
        """All four together need longer than one of them may take. So the time of each one counts from its own turn on."""
        pairs = self.list_coins(70)
        self.shorten_the_times()
        self.connector = self.new_connector()
        await self.connector._update_trading_rules()
        await asyncio.gather(*(self.connector._update_quotes([trading_pair]) for trading_pair in pairs))
        self.assertEqual([20, 20, 20, 10], [len(symbols) for symbols in self.symbols_asked_for()])
        self.assertEqual(
            {trading_pair: Decimal(bid) for bid, trading_pair in enumerate(pairs, start=1)},
            {trading_pair: quote.book.bids[0][0] for trading_pair, quote in self.connector._last_quotes.items()})

    async def test_who_gives_up_does_not_take_the_price_of_another_one_away(self):
        await self.connector._update_trading_rules()
        for is_sent in (False, True):
            with self.subTest(is_sent=is_sent):
                self.connector._last_quotes.clear()
                asked = self.number_of_requests(SNAPSHOTS)
                first, second = (
                    asyncio.ensure_future(self.connector._get_last_traded_price(trading_pair))
                    for trading_pair in (self.PAIR, self.OTHER_PAIR))
                await asyncio.sleep(0)  # from now on both wait for the same request
                if is_sent:  # by the first one, who gets no answer
                    self.stand_in.lose_next_answer(SNAPSHOTS)
                    await self.until(lambda: self.number_of_requests(SNAPSHOTS) == asked + 1)
                first.cancel()
                self.assertEqual(5.25, await second)
                self.assertTrue(first.cancelled())
                # The last request is only for the one who still waits.
                self.assertEqual([["BTCUSD", "ETHUSD"]] * is_sent + [["ETHUSD"]], self.symbols_asked_for()[asked:])

    def ask_for_each(self, pairs: list) -> asyncio.Future:
        """Many who ask for one price each at the same time. Its result has the price or the error of each one."""
        async def ask() -> list:
            return await asyncio.gather(
                *(self.connector._get_last_traded_price(trading_pair) for trading_pair in pairs), return_exceptions=True)

        return asyncio.ensure_future(ask())

    async def test_a_request_that_nobody_waits_for_any_more_is_never_sent(self):
        """Three requests are needed. All give up while the first one is under way, with and without a stop of the network."""
        pairs = self.list_coins(45)
        for has_stopped in (True, False):
            with self.subTest(has_stopped=has_stopped):
                self.connector = self.new_connector(pairs)
                await self.connector._update_trading_rules()
                asked = self.number_of_requests(SNAPSHOTS)
                with patch.object(polled_constants, "QUOTE_REQUEST_TIMEOUT", 1.0):
                    self.stand_in.lose_next_answer(SNAPSHOTS)
                    lookup = self.ask_for_each(pairs)
                    await self.until(lambda: self.number_of_requests(SNAPSHOTS) == asked + 1)
                    lookup.cancel()
                    await asyncio.gather(lookup, return_exceptions=True)
                    self.assertTrue(lookup.cancelled())
                    if has_stopped:
                        await self.connector.stop_network()
                    await asyncio.sleep(1.5)  # long enough for the timeout of the first request and for the next one
                self.assertEqual(asked + 1, self.number_of_requests(SNAPSHOTS))
                # Nothing of it stands in the way of the next ones who ask: they get one request, for their own pairs only.
                await self.ask_for_each(pairs[:4])
                self.assertEqual([["C1USD", "C2USD", "C3USD", "C4USD"]], self.symbols_asked_for()[asked + 1:])
                self.assertEqual(pairs[:4], list(self.connector._last_quotes))

    async def make_connector(self, pairs: list, has_started: bool):
        """One that knows the trading rules, whether its network runs or not."""
        self.connector = self.new_connector(pairs)
        if has_started:
            await self.connector.start_network()
            await self.until(lambda: self.connector.order_book_tracker.ready and self.connector.trading_rules)
        else:
            await self.connector._update_trading_rules()

    async def test_after_a_stop_of_the_network_no_request_that_had_to_wait_is_sent(self):
        """
        Those who asked for these prices still wait. Each gets an error at once, also for the request under way. The market
        data provider asks connectors that were never started too.
        """
        self.patch(WebullExchange, "QUOTE_POLL_INTERVAL", 60)  # no poll in between
        self.patch(polled_constants, "QUOTE_REQUEST_TIMEOUT", 60.0)  # so nothing here ends by it
        pairs = self.list_coins(45)

        async def all_at_once() -> list:
            return await asyncio.gather(self.connector.get_last_traded_prices(pairs), return_exceptions=True)

        async def one_by_one() -> list:
            return await self.ask_for_each(pairs)

        for ask, number_of_answers, has_started in (
            (all_at_once, 1, True), (one_by_one, 45, True), (all_at_once, 1, False), (one_by_one, 45, False),
        ):
            with self.subTest(ask=ask.__name__, has_started=has_started):
                await self.make_connector(pairs[:1], has_started)
                self.connector._last_quotes.clear()
                asked = self.number_of_requests(SNAPSHOTS)
                self.stand_in.lose_next_answer(SNAPSHOTS)
                lookup = asyncio.ensure_future(ask())
                await self.until(lambda: self.number_of_requests(SNAPSHOTS) == asked + 1)
                await self.connector.stop_network()
                results = await asyncio.wait_for(lookup, timeout=20)
                self.assertEqual([ConnectionError] * number_of_answers, [type(result) for result in results])
                self.assertEqual(asked + 1, self.number_of_requests(SNAPSHOTS))

    async def test_a_request_that_waits_for_the_budget_is_not_sent_after_a_stop_of_the_network(self):
        """The first of two requests has used the budget up. So the second one has its turn, and still has to wait."""
        interval = 1.5
        self.patch(CONSTANTS, "RATE_LIMITS", [
            RateLimit(limit_id=SNAPSHOTS, limit=1, time_interval=interval) if budget.limit_id == SNAPSHOTS else budget
            for budget in CONSTANTS.RATE_LIMITS])
        self.patch(WebullExchange, "QUOTE_POLL_INTERVAL", 60)  # no poll in between
        pairs = self.list_coins(21)
        for has_started in (True, False):
            with self.subTest(has_started=has_started):
                asked = self.number_of_requests(SNAPSHOTS)
                await self.make_connector(pairs[:1], has_started)
                self.assertEqual(asked, self.number_of_requests(SNAPSHOTS))
                lookup = asyncio.ensure_future(self.connector.get_last_traded_prices(pairs))
                await self.until(lambda: len(self.connector._last_quotes) == 20)
                await self.connector.stop_network()
                with self.assertRaises(ConnectionError):
                    await lookup
                await asyncio.sleep(interval * 1.2)
                self.assertEqual(asked + 1, self.number_of_requests(SNAPSHOTS))

    async def test_who_has_a_price_does_not_wait_for_the_request_of_another_one(self):
        """
        The first request is for the first and the last one of these three. The 20 pairs of the one in between do not fit in,
        and nothing answers the request for them.
        """
        self.patch(polled_constants, "QUOTE_REQUEST_TIMEOUT", 60.0)  # so nothing here ends by it
        pairs = self.list_coins(22)
        await self.connector._update_trading_rules()
        self.stand_in.change_next_answer(SNAPSHOTS)  # the first one of the two is as it has to be
        self.stand_in.lose_next_answer(SNAPSHOTS)
        first, many, last = (
            asyncio.ensure_future(self.connector._update_quotes(asked_for))
            for asked_for in (pairs[:1], pairs[1:21], pairs[21:]))
        await asyncio.wait_for(asyncio.gather(first, last), timeout=10)
        self.assertEqual([pairs[0], pairs[21]], list(self.connector._last_quotes))
        await self.until(lambda: self.number_of_requests(SNAPSHOTS) == 2)
        self.assertFalse(many.done())
        self.assertEqual(
            [["C1USD", "C22USD"], [f"C{number}USD" for number in range(2, 22)]], self.symbols_asked_for())
        await self.connector.stop_network()
        with self.assertRaises(ConnectionError):
            await asyncio.wait_for(many, timeout=20)

    async def test_after_refused_credentials_nobody_who_waits_asks_again(self):
        """
        The first request has the pair of the first one and the last pair of the other one, whose 20 others wait. The HTTP
        status is enough, also if the text of the answer never comes.
        """
        self.patch(polled_constants, "QUOTE_REQUEST_TIMEOUT", 60.0)  # so nothing here ends by it
        pairs = self.list_coins(22)
        await self.connector._update_trading_rules()
        for has_body in (True, False):
            with self.subTest(has_body=has_body):
                self.connector._last_quotes.clear()
                asked = self.number_of_requests(SNAPSHOTS)
                self.stand_in.refuse_next(SNAPSHOTS, 401, "INVALID_TOKEN", has_body=has_body)
                results = await asyncio.wait_for(asyncio.gather(
                    self.connector._update_quotes(pairs[:1]), self.connector._update_quotes(pairs[1:]),
                    return_exceptions=True), timeout=20)
                self.assertEqual([PolledAuthError] * 2, [type(result) for result in results])
                self.assertEqual([["C1USD", "C22USD"]], self.symbols_asked_for()[asked:])
                await self.connector._update_quotes(pairs)  # the next ones who ask are not concerned
                self.assertEqual(22, len(self.connector._last_quotes))

    async def test_after_credentials_refused_for_the_symbols_nobody_who_waits_asks_again(self):
        """Nobody has read the trading rules here. So the first request for prices needs the symbols before."""
        pairs = self.list_coins(21)
        for has_body in (True, False):
            with self.subTest(has_body=has_body):
                self.connector, asked = self.new_connector(pairs), self.number_of_requests(INSTRUMENTS)
                self.stand_in.refuse_next(INSTRUMENTS, 401, "INVALID_TOKEN", has_body=has_body)
                results = await asyncio.wait_for(asyncio.gather(
                    self.connector._update_quotes(pairs), self.connector._update_quotes(pairs[:1]),
                    return_exceptions=True), timeout=20)
                self.assertEqual([PolledAuthError] * 2, [type(result) for result in results])
                self.assertEqual(asked + 1, self.number_of_requests(INSTRUMENTS))
                self.assertEqual({}, self.connector._last_quotes)
                self.stand_in.refuse_next(INSTRUMENTS, 401, "INVALID_TOKEN", has_body=has_body)
                with self.assertRaises(PolledAuthError):
                    await self.connector.all_trading_pairs()
                await self.connector._update_quotes(pairs)  # the next ones who ask are not concerned
                self.assertEqual(21, len(self.connector._last_quotes))
        self.assertEqual([20, 1] * 2, [len(symbols) for symbols in self.symbols_asked_for()])

    async def test_another_error_of_the_symbols_is_logged_and_there_are_none(self):
        """That is what the base class does."""
        self.stand_in.refuse_next(INSTRUMENTS, 500, "SYSTEM_ERROR")
        with self.assertLogs(self.connector.logger(), level="ERROR") as logs:
            self.assertEqual([], await self.connector.all_trading_pairs())
        self.assertIn("There was an error requesting exchange info.", logs.output[0])
        self.assertEqual([self.PAIR, self.OTHER_PAIR], await self.connector.all_trading_pairs())

    async def test_what_has_its_answer_is_not_asked_for_by_one_who_comes_at_that_moment(self):
        """The second one gets its turn right after the end of the request, before anybody else hears of it."""
        await self.connector._update_trading_rules()
        request, late = self.connector._request_quotes, []

        async def request_while_another_one_comes(trading_pairs):
            books = await request(trading_pairs)
            if not late:
                late.append(asyncio.ensure_future(self.connector._update_quotes([self.OTHER_PAIR])))
                await asyncio.sleep(0)  # it has begun, and goes on after the next step of this request, which is the last one
            return books

        with patch.object(self.connector, "_request_quotes", request_while_another_one_comes):
            await self.connector._update_quotes([self.PAIR])
            await late[0]
        self.assertEqual([["BTCUSD"], ["ETHUSD"]], self.symbols_asked_for())

    async def test_a_new_book_never_leads_to_a_second_request(self):
        """
        It asks because of the quote_time. While it waits the quote gets too old by its own age as well. Then the network
        stops, or the request takes too long. The base class would ask once more for a quote like that.
        """
        self.patch(WebullExchange, "QUOTE_POLL_INTERVAL", 60)  # no poll in between
        for has_started, has_stopped in ((True, True), (False, True), (True, False)):
            with self.subTest(has_started=has_started, has_stopped=has_stopped):
                self.stand_in.set_quote(self.PAIR, 70, 71, age_seconds=50)
                await self.make_connector([self.PAIR], has_started)
                await self.connector._update_quotes([self.PAIR])
                quote, asked = self.connector._last_good_quote(self.PAIR), self.number_of_requests(SNAPSHOTS)
                self.stand_in.lose_next_answer(SNAPSHOTS)
                with patch.object(CONSTANTS, "WEBULL_QUOTE_MAX_AGE", 40.0), \
                        patch.object(polled_constants, "PRICE_MAX_AGE", 1.0), \
                        patch.object(polled_constants, "QUOTE_REQUEST_TIMEOUT", 60.0 if has_stopped else 1.5):
                    source = self.connector.order_book_tracker.data_source
                    making = asyncio.ensure_future(source.get_new_order_book(self.PAIR))
                    await self.until(lambda: self.number_of_requests(SNAPSHOTS) == asked + 1)
                    self.assertFalse(quote.is_old)
                    await self.until(lambda: quote.is_old)
                    if has_stopped:
                        await self.connector.stop_network()
                    book = await asyncio.wait_for(making, timeout=20)
                    await asyncio.sleep(0.2)  # long enough for another request
                    self.assertEqual(([], []), (list(book.bid_entries()), list(book.ask_entries())))
                self.assertEqual(asked + 1, self.number_of_requests(SNAPSHOTS))
                await self.connector.stop_network()

    async def test_a_second_start_of_the_network_ends_a_request_from_before(self):
        """It begins with a stop, and here there is something to stop."""
        self.patch(WebullExchange, "QUOTE_POLL_INTERVAL", 60)  # no poll in between
        self.patch(polled_constants, "QUOTE_REQUEST_TIMEOUT", 60.0)  # so nothing here ends by it
        await self.make_connector([self.PAIR], has_started=True)
        self.connector._last_quotes.clear()
        asked = self.number_of_requests(SNAPSHOTS)
        self.stand_in.lose_next_answer(SNAPSHOTS)
        lookup = asyncio.ensure_future(self.connector._get_last_traded_price(self.PAIR))
        await self.until(lambda: self.number_of_requests(SNAPSHOTS) == asked + 1)
        await self.connector.start_network()
        with self.assertRaises(ConnectionError):
            await asyncio.wait_for(lookup, timeout=20)

    async def test_the_first_start_of_the_network_does_not_end_a_request_from_before(self):
        """It begins with a stop too, but there was nothing to stop."""
        await self.connector._update_trading_rules()
        read, may_answer = self.dialect._read, threading.Event()
        self.addCleanup(may_answer.set)

        def read_late(stand_in, path, sent):
            if path == SNAPSHOTS:
                may_answer.wait(20)
            return read(stand_in, path, sent)

        self.patch(self.dialect, "_read", read_late)
        lookup = asyncio.ensure_future(self.connector._get_last_traded_price(self.PAIR))
        await self.until(lambda: self.number_of_requests(SNAPSHOTS) == 1)
        await self.connector.start_network()
        may_answer.set()
        self.assertEqual(70.25, await lookup)

    async def test_an_error_of_a_shared_request_reaches_all_who_wait_for_it_and_not_the_next_ones(self):
        async def ask_for_both() -> list:
            return await asyncio.gather(
                *(self.connector._update_quotes([trading_pair]) for trading_pair in (self.PAIR, self.OTHER_PAIR)),
                return_exceptions=True)

        self.stand_in.refuse_next(SNAPSHOTS, 500, "SYSTEM_ERROR")
        self.assertEqual([PolledRefusalError] * 2, [type(result) for result in await ask_for_both()])
        self.assertEqual({}, self.connector._last_quotes)
        self.assertEqual([None, None], await ask_for_both())
        self.assertEqual([self.PAIR, self.OTHER_PAIR], list(self.connector._last_quotes))
        self.assertEqual([["BTCUSD", "ETHUSD"]] * 2, self.symbols_asked_for())

    async def test_an_error_of_one_request_leaves_the_prices_of_the_others(self):
        pairs = self.list_coins(45)
        self.stand_in.change_next_answer(SNAPSHOTS)  # the first one of the three is as it has to be
        self.stand_in.refuse_next(SNAPSHOTS, 500, "SYSTEM_ERROR")
        with self.assertRaises(PolledRefusalError):
            await self.connector._update_quotes(pairs)
        self.assertEqual(pairs[:20] + pairs[40:], list(self.connector._last_quotes))
        # Credentials that are refused are the same for all: nothing more is asked.
        asked = self.number_of_requests(SNAPSHOTS)
        self.stand_in.refuse_next(SNAPSHOTS, 401, "INVALID_TOKEN")
        with self.assertRaises(PolledAuthError):
            await self.connector._update_quotes(pairs)
        self.assertEqual(asked + 1, self.number_of_requests(SNAPSHOTS))

    async def test_a_pair_that_webull_does_not_list_is_not_asked_for(self):
        books = await self.connector._request_quotes([self.PAIR, "NONE-USD"])
        self.assertEqual([self.PAIR], list(books))
        self.assertEqual({}, await self.connector._request_quotes(["NONE-USD"]))
        self.assertEqual([["BTCUSD"]], self.symbols_asked_for())

    async def test_a_start_lists_the_instruments_once_and_then_asks_for_prices(self):
        await self.start_until_ready()
        self.assertEqual(1, self.number_of_requests(INSTRUMENTS))
        paths = [request.path for request in self.stand_in.requests]
        self.assertLess(paths.index(INSTRUMENTS), paths.index(SNAPSHOTS))

    async def test_the_tracker_alone_gets_prices_too(self):
        """Paper trading starts nothing else of the connector, so nobody reads the trading rules."""
        tracker = self.connector.order_book_tracker
        tracker.start()
        await self.until(lambda: tracker.ready and not tracker.order_books[self.PAIR].snapshot[1].empty)
        self.assertEqual(71, tracker.order_books[self.PAIR].get_price(True))
        self.assertEqual({}, self.connector.trading_rules)

    async def test_refused_credentials_are_logged_once_with_both_causes(self):
        for _ in range(3):
            self.stand_in.refuse_next(SNAPSHOTS, 401, "INVALID_TOKEN")
        source = self.connector.order_book_tracker.data_source
        self.assertIsInstance(source, WebullAPIOrderBookDataSource)
        with self.assertLogs(source.logger(), level="WARNING") as logs:
            await self.connector.start_network()
            await self.pass_until_ready()
            await self.until(lambda: self.ask_price() == 71 and self.ask_price(self.OTHER_PAIR) == 6)
        lines = [line for line in logs.output if "could not be read" in line]
        self.assertEqual(1, len(lines), logs.output)
        self.assertIn("The token", lines[0])
        self.assertIn("The signature", lines[0])


class TestWhichPricesCount(WebullConnectorTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.connector._update_trading_rules()

    async def quote_after(self, **change):
        """What is known of the pair after one request whose answer has this change."""
        self.connector._last_quotes.clear()
        self.stand_in.change_next_answer(SNAPSHOTS, **change)
        await self.connector._update_quotes([self.PAIR])
        return self.connector._last_good_quote(self.PAIR)

    async def test_prices_that_cannot_be_read_are_none(self):
        for change in (
            {"bid": None}, {"bid": "0"}, {"bid": 70.0}, {"bid": "72"}, {"ask": "much"}, {"ask": "NaN"}, {"ask": True},
            {"bid_size": "0"}, {"bid_size": None}, {"ask_size": ""}, {"quote_time": None}, {"quote_time": "now"},
            {"quote_time": "0"}, {"quote_time": "1E400"}, {"symbol": "ETHUSD"}, {"symbol": None}, {"symbol": ["BTCUSD"]},
        ):
            with self.subTest(change=change):
                self.assertIsNone(await self.quote_after(**change))
        self.assertIsNotNone(await self.quote_after())
        self.assertIsNotNone(await self.quote_after(quote_time=int(time.time() * 1000)))  # a number is as good as a text

    async def test_a_row_that_cannot_be_read_does_not_take_the_other_prices_away(self):
        snapshot = self.dialect.snapshot

        def snapshot_with_a_fault(symbol, quote):
            return {**snapshot(symbol, quote), **({"bid": None} if symbol == "BTCUSD" else {})}

        self.patch(self.dialect, "snapshot", snapshot_with_a_fault)
        await self.connector._update_quotes([self.PAIR, self.OTHER_PAIR])
        self.assertEqual([self.OTHER_PAIR], list(self.connector._last_quotes))

    async def test_an_answer_that_is_no_list_is_an_error(self):
        self.patch(self.dialect, "_read", lambda *_: (200, {"data": []}))
        with self.assertRaises(PolledAnswerIncompleteError):
            await self.connector._update_quotes([self.PAIR])

    async def test_the_quote_time_may_be_60_seconds_away_and_not_more(self):
        self.assertEqual(60.0, CONSTANTS.WEBULL_QUOTE_MAX_AGE)
        # A time that is far ahead means that one of the clocks is wrong. Then nobody knows how old the prices are.
        for age_seconds, is_good in ((0, True), (50, True), (61, False), (3600, False), (-50, True), (-70, False)):
            with self.subTest(age_seconds=age_seconds):
                self.stand_in.set_quote(self.PAIR, 70, 71, age_seconds=age_seconds)
                self.assertEqual(is_good, await self.quote_after() is not None)

    async def test_the_last_traded_price_is_the_field_price(self):
        self.stand_in.set_quote(self.OTHER_PAIR, 5, 6)  # without a last trade
        pairs = [self.PAIR, self.OTHER_PAIR]
        for place in (self.connector, self.connector.order_book_tracker.data_source):
            with self.subTest(place=type(place).__name__):
                prices = await place.get_last_traded_prices(pairs)
                self.assertEqual(pairs, list(prices))
                self.assertEqual(70.25, prices[self.PAIR])
                self.assertTrue(math.isnan(prices[self.OTHER_PAIR]))  # the middle of bid and ask is no trade
        for price in ("0", "-1", "", None, 70.25):
            with self.subTest(price=price):
                self.assertIsNone((await self.quote_after(price=price)).book.last_price)
                self.assertTrue(math.isnan(await self.connector._get_last_traded_price(self.PAIR)))


class TestOldPrices(WebullConnectorTestCase):
    def assert_there_is_no_price(self, book: WebullOrderBook):
        self.assertTrue(self.ask_price().is_nan())
        self.assertEqual(([], []), (list(book.bid_entries()), list(book.ask_entries())))
        self.assertTrue(math.isnan(book.last_trade_price))
        with self.assertRaises(EnvironmentError):
            book.get_price(True)

    async def test_answers_with_an_old_quote_time_empty_the_book(self):
        self.patch(polled_constants, "PRICE_MAX_AGE", 1.0)
        await self.start_until_ready()
        book = self.connector.get_order_book(self.PAIR)
        self.stand_in.set_quote(self.PAIR, 80, 81, last="80.5", age_seconds=61)
        await self.until(lambda: self.ask_price().is_nan(), seconds=5)
        self.assert_there_is_no_price(book)
        with self.assertRaises(PolledAnswerIncompleteError):
            await self.connector._get_last_traded_price(self.PAIR)
        self.assertEqual(6, self.ask_price(self.OTHER_PAIR))
        self.stand_in.set_quote(self.PAIR, 80, 81, last="80.5")
        await self.until(lambda: self.ask_price() == 81)

    async def test_a_quote_time_that_gets_too_old_while_it_is_shown_empties_the_book(self):
        await self.start_until_ready()
        book = self.connector.get_order_book(self.PAIR)
        self.patch(WebullExchange, "QUOTE_POLL_INTERVAL", 60)
        self.patch(CONSTANTS, "WEBULL_QUOTE_MAX_AGE", 1.0)
        await self.until(lambda: self.ask_price().is_nan(), seconds=5)
        self.assert_there_is_no_price(book)
        # By the time that has passed since the request it would still be good.
        self.assertFalse(self.connector._last_good_quote(self.PAIR).is_old)

    async def test_a_book_that_somebody_holds_gives_no_price_with_an_old_quote_time(self):
        """Nothing asks for prices or looks at the books here."""
        book = await self.connector.order_book_tracker.data_source.get_new_order_book(self.PAIR)
        self.assertEqual(71, book.get_price(True))
        self.patch(CONSTANTS, "WEBULL_QUOTE_MAX_AGE", -1.0)
        with self.assertRaises(EnvironmentError):
            book.get_price(True)
        self.assertEqual([], list(book.bid_entries()))
        self.assertTrue(math.isnan(book.last_trade_price))

    async def test_who_asks_for_a_price_with_an_old_quote_time_gets_a_new_one_at_once(self):
        """Nothing polls here. By the time that has passed since its request the quote is good for many seconds more."""
        async def last_price():
            return await self.connector._get_last_traded_price(self.PAIR)

        async def last_price_of_a_new_book():
            source = self.connector.order_book_tracker.data_source
            return (await source.get_new_order_book(self.PAIR)).last_trade_price

        for read in (last_price, last_price_of_a_new_book):
            with self.subTest(read=read.__name__):
                self.connector._last_quotes.clear()
                self.stand_in.set_quote(self.PAIR, 70, 71, last="70.25", age_seconds=50)
                self.assertEqual(70.25, await read())
                asked = self.number_of_requests(SNAPSHOTS)
                self.stand_in.set_quote(self.PAIR, 80, 81, last="80.5")
                self.assertEqual(70.25, await read())
                self.assertEqual(asked, self.number_of_requests(SNAPSHOTS))
                with patch.object(CONSTANTS, "WEBULL_QUOTE_MAX_AGE", 40.0):
                    self.assertFalse(self.connector._last_good_quote(self.PAIR).is_old)
                    self.assertEqual(80.5, await read())
                self.assertEqual(asked + 1, self.number_of_requests(SNAPSHOTS))

    async def test_a_price_that_gets_too_old_while_others_are_asked_for_is_not_given(self):
        """45 pairs need three requests. After the last answer the prices of the first one are too old."""
        pairs = self.list_coins(45)
        for last, trading_pair in enumerate(pairs, start=1):
            self.stand_in.set_quote(trading_pair, last, last + 1, last=last)
        self.connector = self.new_connector(pairs)
        await self.connector._update_trading_rules()
        self.patch(polled_constants, "PRICE_MAX_AGE", 2.0)
        read = self.dialect._read

        def read_slowly(*args):
            time.sleep(0.8)
            return read(*args)

        with patch.object(self.dialect, "_read", read_slowly):
            with self.assertRaises(PolledAnswerIncompleteError):
                await self.connector.get_last_traded_prices(pairs)
            self.assertEqual(3, self.number_of_requests(SNAPSHOTS))
            # They all had an answer. As many as one request can have are no problem.
            self.assertEqual(45, len(self.connector._last_quotes))
            self.assertEqual({pairs[0]: 1, pairs[19]: 20}, await self.connector.get_last_traded_prices([pairs[0], pairs[19]]))

    async def test_who_asks_for_a_missing_price_gets_new_ones_for_the_others_too(self):
        """The ones that are still good could be too old when the answer is there."""
        await self.connector._update_quotes([self.PAIR])
        self.stand_in.set_quote(self.PAIR, 80, 81, last="80.5")
        self.assertEqual({self.PAIR: 70.25}, await self.connector.get_last_traded_prices([self.PAIR]))
        self.assertEqual(
            {self.PAIR: 80.5, self.OTHER_PAIR: 5.25},
            await self.connector.get_last_traded_prices([self.PAIR, self.OTHER_PAIR]))
        self.assertEqual(
            ["BTCUSD", "BTCUSD,ETHUSD"],
            [request.parameters["symbols"] for request in self.stand_in.requests_for(SNAPSHOTS)])

    async def test_a_new_answer_with_an_old_quote_time_too_gives_no_price_after_one_request(self):
        self.stand_in.set_quote(self.PAIR, 70, 71, last="70.25", age_seconds=50)
        await self.connector._update_quotes([self.PAIR])
        asked = self.number_of_requests(SNAPSHOTS)
        self.patch(CONSTANTS, "WEBULL_QUOTE_MAX_AGE", 40.0)
        with self.assertRaises(PolledAnswerIncompleteError):
            await self.connector._get_last_traded_price(self.PAIR)
        self.assertEqual(asked + 1, self.number_of_requests(SNAPSHOTS))
        book = await self.connector.order_book_tracker.data_source.get_new_order_book(self.PAIR)
        self.assertEqual(([], []), (list(book.bid_entries()), list(book.ask_entries())))
        self.assertEqual(asked + 2, self.number_of_requests(SNAPSHOTS))

    async def test_an_old_answer_empties_the_book(self):
        self.patch(polled_constants, "PRICE_MAX_AGE", 1.0)
        await self.start_until_ready()
        book = self.connector.get_order_book(self.PAIR)
        self.stand_in.stop()
        await self.until(lambda: self.ask_price().is_nan(), seconds=10)
        self.assert_there_is_no_price(book)

    async def test_an_error_leaves_the_last_prices_for_as_long_as_they_are_good(self):
        await self.connector._update_trading_rules()
        await self.connector._update_quotes([self.PAIR])
        quote = self.connector._last_good_quote(self.PAIR)
        self.stand_in.refuse_next(SNAPSHOTS, 429, "TOO_MANY")
        with self.assertRaises(PolledRefusalError):
            await self.connector._update_quotes([self.PAIR])
        self.assertIs(quote, self.connector._last_good_quote(self.PAIR))


class TestQuestionsAboutAVolume(WebullConnectorTestCase):
    async def test_a_volume_question_raises_an_error(self):
        await self.start_until_ready()
        connector, book, one = self.connector, self.connector.get_order_book(self.PAIR), Decimal(1)
        for name in (
            "get_vwap_for_volume", "get_price_for_volume", "get_price_for_quote_volume", "get_quote_volume_for_base_amount",
            "get_volume_for_price", "get_quote_volume_for_price",
        ):
            with self.subTest(name):
                with self.assertRaises(PolledDepthNotAvailableError):
                    getattr(connector, name)(self.PAIR, True, one)
                with self.assertRaises(PolledDepthNotAvailableError):
                    getattr(book, name)(True, 1.0)
        for name in ("get_quote_price", "get_order_price"):
            with self.subTest(name), self.assertRaises(PolledDepthNotAvailableError):
                await getattr(connector, name)(self.PAIR, True, one)
        for name in ("simulate_buy", "simulate_sell"):
            with self.subTest(name), self.assertRaises(PolledDepthNotAvailableError):
                getattr(book, name)(1.0)
        # The best prices are no question about a volume.
        self.assertEqual(Decimal(71), connector.get_price(self.PAIR, True))
        self.assertEqual(Decimal(70), connector.get_price(self.PAIR, False))
        self.assertEqual(Decimal("70.5"), connector.get_mid_price(self.PAIR))
