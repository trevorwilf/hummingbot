"""The prices of Webull: how they are asked for, when they are too old, and what the order books do not answer."""

import math
import time
from decimal import Decimal
from test.hummingbot.connector.exchange.webull.test_webull_rules_and_balances import (
    INSTRUMENTS,
    SNAPSHOTS,
    WebullConnectorTestCase,
)

from hummingbot.connector.exchange.webull import webull_constants as CONSTANTS
from hummingbot.connector.exchange.webull.webull_api_order_book_data_source import (
    WebullAPIOrderBookDataSource,
    WebullOrderBook,
)
from hummingbot.connector.exchange.webull.webull_exchange import WebullExchange
from hummingbot.connector.utilities.polled_exchange import polled_constants
from hummingbot.connector.utilities.polled_exchange.polled_errors import (
    PolledAnswerIncompleteError,
    PolledDepthNotAvailableError,
    PolledRefusalError,
)


class TestAskingForPrices(WebullConnectorTestCase):
    def symbols_asked_for(self) -> list:
        return [request.parameters["symbols"].split(",") for request in self.stand_in.requests_for(SNAPSHOTS)]

    async def test_the_book_has_the_best_prices_with_their_sizes(self):
        await self.start_until_ready()
        book = self.connector.get_order_book(self.PAIR)
        self.assertIsInstance(book, WebullOrderBook)
        self.assertEqual([(70, 3.5)], [(row.price, row.amount) for row in book.bid_entries()])
        self.assertEqual([(71, 4.25)], [(row.price, row.amount) for row in book.ask_entries()])
        self.assertEqual(70.25, book.last_trade_price)

    async def test_each_poll_is_one_request_for_all_pairs(self):
        await self.start_until_ready()
        asked = self.number_of_requests(SNAPSHOTS)
        await self.until(lambda: self.number_of_requests(SNAPSHOTS) > asked + 3)
        for request in self.stand_in.requests_for(SNAPSHOTS)[asked + 1:]:
            self.assertEqual({"symbols": "BTCUSD,ETHUSD", "category": "US_CRYPTO"}, request.parameters)

    async def test_one_request_is_for_20_symbols_at_most(self):
        names = [f"C{number}" for number in range(45)]
        self.dialect.instruments = [self.dialect.instrument(f"{name}USD") for name in names]
        for number, name in enumerate(names, start=1):
            self.stand_in.set_quote(f"{name}-USD", number, number + 1)
        books = await self.connector._request_quotes([f"{name}-USD" for name in names])
        self.assertEqual([20, 20, 5], [len(symbols) for symbols in self.symbols_asked_for()])
        self.assertEqual(
            {f"{name}-USD": Decimal(number) for number, name in enumerate(names, start=1)},
            {trading_pair: book.bids[0][0] for trading_pair, book in books.items()})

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
            await self.start_until_ready()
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
        self.assertEqual({self.PAIR: 70.25, self.OTHER_PAIR: 5.5}, await self.connector.get_last_traded_prices(pairs))
        source = self.connector.order_book_tracker.data_source
        prices = await source.get_last_traded_prices(pairs)
        self.assertEqual(70.25, prices[self.PAIR])
        self.assertTrue(math.isnan(prices[self.OTHER_PAIR]))  # the middle of bid and ask is no trade
        for price in ("0", "-1", "", None, 70.25):
            with self.subTest(price=price):
                self.assertIsNone((await self.quote_after(price=price)).book.last_price)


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
