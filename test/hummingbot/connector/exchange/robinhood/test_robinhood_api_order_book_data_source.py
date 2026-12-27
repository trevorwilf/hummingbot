"""The prices: one request for all pairs, the best bid and the best ask only, and no answer to a question about a volume."""

import math
from decimal import Decimal
from test.hummingbot.connector.exchange.robinhood.robinhood_dialect import RobinhoodExchangeTestCase

from hummingbot.connector.exchange.robinhood import robinhood_constants as CONSTANTS
from hummingbot.connector.exchange.robinhood.robinhood_api_order_book_data_source import (
    RobinhoodAPIOrderBookDataSource,
    RobinhoodOrderBook,
)
from hummingbot.connector.exchange.robinhood.robinhood_exchange import RobinhoodExchange
from hummingbot.connector.utilities.polled_exchange import polled_constants, polled_order_book_data_source
from hummingbot.connector.utilities.polled_exchange.polled_errors import (
    PolledDepthNotAvailableError,
    PolledRefusalError,
)
from hummingbot.connector.utilities.polled_exchange.polled_order_book_data_source import PolledOrderBookDataSource
from hummingbot.core.data_type.common import PriceType


class PricesTestCase(RobinhoodExchangeTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.source = self.connector.order_book_tracker.data_source

    def best_prices(self, trading_pair):
        """Of the last good quote."""
        quote = self.connector._last_good_quote(trading_pair)
        return None if quote is None else (quote.book.bids[0][0], quote.book.asks[0][0])

    def targets(self):
        return [request.target for request in self.stand_in.requests_for(CONSTANTS.BEST_BID_ASK_PATH_URL)]

    async def start_with_prices(self):
        """No later poll and no later check of the age changes anything by itself."""
        self.patch(RobinhoodExchange, "QUOTE_POLL_INTERVAL", 60)
        self.patch(PolledOrderBookDataSource, "AGE_CHECK_INTERVAL", 60)
        await self.start_until_ready()
        await self.until(lambda: self.connector.get_price("BTC-USD", True) == 101)


class TestQuotes(PricesTestCase):
    async def test_one_request_asks_for_all_pairs(self):
        self.stand_in.set_quote("DOGE-USD", "0.00000012", "0.25")
        self.connector = self.new_connector("BTC-USD", "ETH-USD", "DOGE-USD")
        await self.connector._update_quotes(self.connector.trading_pairs)
        self.assertEqual(
            [f"{CONSTANTS.BEST_BID_ASK_PATH_URL}?symbol=BTC-USD&symbol=ETH-USD&symbol=DOGE-USD"], self.targets())
        self.assertTrue(self.dialect.is_signed(self.stand_in.requests[-1]))
        self.assertEqual((Decimal(100), Decimal(101)), self.best_prices("BTC-USD"))
        self.assertEqual((Decimal(5), Decimal(6)), self.best_prices("ETH-USD"))
        self.assertEqual((Decimal("0.00000012"), Decimal("0.25")), self.best_prices("DOGE-USD"))

    async def test_a_book_has_one_level_on_each_side_and_neither_a_time_nor_a_last_price(self):
        books = await self.connector._request_quotes(["BTC-USD"])
        self.assertEqual(["BTC-USD"], list(books))
        placeholder = polled_constants.BEST_PRICES_LEVEL_AMOUNT
        self.assertEqual(
            ([(Decimal(100), placeholder)], [(Decimal(101), placeholder)], None, None),
            (books["BTC-USD"].bids, books["BTC-USD"].asks, books["BTC-USD"].exchange_time, books["BTC-USD"].last_price))
        message = await self.source._order_book_snapshot("BTC-USD")
        self.assertEqual([(100.0, 1.0)], [(row.price, row.amount) for row in message.bids])
        self.assertEqual([(101.0, 1.0)], [(row.price, row.amount) for row in message.asks])

    async def test_a_pair_that_robinhood_does_not_trade_is_not_asked_for_and_the_others_keep_their_price(self):
        self.dialect.pairs = ["BTC-USD", "SOL-USD", "ETH-BTC", "ETH-USD"]
        self.dialect.pair_changes["SOL-USD"] = {"is_api_tradable": False}
        await self.connector._update_quotes(["NO-USD", "BTC-USD", "SOL-USD", "ETH-BTC"])
        self.assertEqual([f"{CONSTANTS.BEST_BID_ASK_PATH_URL}?symbol=BTC-USD"], self.targets())
        self.assertEqual((100, 101), self.best_prices("BTC-USD"))
        for trading_pair in ("NO-USD", "SOL-USD", "ETH-BTC"):
            self.assertIsNone(self.best_prices(trading_pair))
        self.assertEqual({}, await self.connector._request_quotes(["NO-USD"]))
        self.assertEqual(1, len(self.targets()))  # a request without any symbol would be refused

    async def test_a_price_that_cannot_be_used_does_not_replace_the_last_one(self):
        await self.connector._update_quotes(["BTC-USD", "ETH-USD"])
        first = self.connector._last_good_quote("ETH-USD")
        for request, wrong in enumerate((
            None, {}, {"bid": 7}, {"bid": None, "ask": 8}, {"bid": "FAKE", "ask": 8}, {"bid": 0, "ask": 8},
            {"bid": -7, "ask": 8}, {"bid": 8.5, "ask": 8}, {"bid": True, "ask": 8},
        ), start=1):
            with self.subTest(wrong):
                rows = [{"symbol": "BTC-USD", "bid": 200 + request, "ask": 300}, {"symbol": "NO-USD", "bid": 1, "ask": 2}]
                rows += [] if wrong is None else [{"symbol": "ETH-USD", **wrong}]
                self.stand_in.change_next_answer(CONSTANTS.BEST_BID_ASK_PATH_URL, results=rows)
                await self.connector._update_quotes(["BTC-USD", "ETH-USD"])
                self.assertIs(first, self.connector._last_good_quote("ETH-USD"))
                self.assertEqual((200 + request, 300), self.best_prices("BTC-USD"))
        self.assertIsNone(self.connector._last_good_quote("NO-USD"))

    async def test_no_pair_has_a_last_price(self):
        pairs = ["BTC-USD", "ETH-USD", "NO-USD"]
        for has_quotes in (False, True):
            with self.subTest(has_quotes=has_quotes):
                if has_quotes:
                    await self.connector._update_quotes(["BTC-USD", "ETH-USD"])
                asked = len(self.stand_in.requests)
                prices = await self.source.get_last_traded_prices(trading_pairs=pairs, domain="")
                self.assertEqual(pairs, list(prices))
                self.assertTrue(all(math.isnan(price) for price in prices.values()))
                self.assertEqual(asked, len(self.stand_in.requests))

    async def test_a_pair_that_stops_being_traded_takes_all_prices_until_the_list_is_read_again(self):
        """Robinhood refuses the whole request then. No price is the careful side."""
        await self.connector._update_trading_rules()
        self.dialect.pair_changes["ETH-USD"] = {"is_api_tradable": False}
        with self.assertRaises(PolledRefusalError) as caught:
            await self.connector._update_quotes(["BTC-USD", "ETH-USD"])
        self.assertEqual(400, caught.exception.status)
        self.assertIsNone(self.best_prices("BTC-USD"))
        await self.connector._update_trading_rules()
        await self.connector._update_quotes(["BTC-USD", "ETH-USD"])
        self.assertEqual((100, 101), self.best_prices("BTC-USD"))
        self.assertIsNone(self.best_prices("ETH-USD"))


class TestOrderBooks(PricesTestCase):
    async def test_the_connector_has_the_source_and_the_books_of_robinhood(self):
        self.assertIsInstance(self.source, RobinhoodAPIOrderBookDataSource)
        await self.start_with_prices()
        self.assertEqual({RobinhoodOrderBook}, {type(book) for book in self.connector.order_books.values()})
        self.assertEqual(Decimal(100), self.connector.get_price("BTC-USD", False))
        self.assertEqual(Decimal("5.5"), self.connector.get_mid_price("ETH-USD"))
        self.assertTrue(self.connector.get_price_by_type("BTC-USD", PriceType.LastTrade).is_nan())
        self.assertEqual([(101.0, 1.0)], [
            (row.price, row.amount) for row in self.connector.get_order_book("BTC-USD").ask_entries()])

    async def test_a_question_about_a_volume_is_refused_by_the_connector_and_by_the_book(self):
        await self.start_with_prices()
        book, volume = self.connector.get_order_book("BTC-USD"), Decimal("0.5")  # less than the placeholder
        for name in (
            "get_price_for_volume", "get_vwap_for_volume", "get_price_for_quote_volume", "get_quote_volume_for_base_amount",
            "get_volume_for_price", "get_quote_volume_for_price",
        ):
            for is_buy in (True, False):
                with self.subTest(name=name, is_buy=is_buy):
                    with self.assertRaises(PolledDepthNotAvailableError):
                        getattr(self.connector, name)("BTC-USD", is_buy, volume)
                    with self.assertRaises(PolledDepthNotAvailableError):
                        getattr(book, name)(is_buy, float(volume))
        for simulate in (book.simulate_buy, book.simulate_sell):
            with self.assertRaises(PolledDepthNotAvailableError):
                simulate(0.5)
        for ask in (self.connector.get_quote_price, self.connector.get_order_price):
            with self.assertRaises(PolledDepthNotAvailableError):
                await ask("BTC-USD", True, volume)
        self.assertEqual(101, self.connector.get_price("BTC-USD", True))  # the price itself is known

    async def test_the_age_of_a_price_counts_here_and_an_old_one_is_gone(self):
        await self.start_with_prices()
        quote, book = self.connector._last_good_quote("BTC-USD"), self.connector.get_order_book("BTC-USD")
        self.assertIsNone(quote.book.exchange_time)
        clock = self.patch(polled_order_book_data_source, "time")
        clock.monotonic.return_value = quote.asked_at + polled_constants.PRICE_MAX_AGE - 0.001
        self.assertEqual((101, 101), (self.connector.get_price("BTC-USD", True), book.get_price(True)))
        clock.monotonic.return_value = quote.asked_at + polled_constants.PRICE_MAX_AGE + 0.001
        self.assertTrue(self.connector.get_price("BTC-USD", True).is_nan())
        with self.assertRaises(EnvironmentError):
            book.get_price(True)

    async def test_a_poll_that_fails_is_logged_once_and_without_a_secret(self):
        for status in (500, 503, 403, 429):
            self.stand_in.refuse_next(
                CONSTANTS.BEST_BID_ASK_PATH_URL, status, "client_error" if status < 500 else "server_error")
        with self.assertLogs(self.source.logger(), level="WARNING") as logs:
            for _ in range(5):
                self.assertIsNone(self.best_prices("BTC-USD"))
                await self.source._ask_for_quotes(["BTC-USD", "ETH-USD"])
            self.assertEqual((100, 101), self.best_prices("BTC-USD"))
            self.stand_in.refuse_next(CONSTANTS.BEST_BID_ASK_PATH_URL, 403, "client_error")
            await self.source._ask_for_quotes(["BTC-USD", "ETH-USD"])
        self.assertEqual(2, len(logs.output), logs.output)
        self.assertIn("HTTP 500", logs.output[0])
        self.assertIn("Robinhood refused the key or the signature (HTTP 403", logs.output[1])
        for secret in self.stand_in.secrets():
            self.assertNotIn(secret, "\n".join(logs.output))
