"""The prices: how the connector asks for them, what it makes of an answer, and what it does without one."""

import asyncio
import math
from decimal import Decimal
from test.hummingbot.connector.exchange.crypto_com.crypto_com_dialect import (
    DOCUMENTED_BOOK,
    DOCUMENTED_TICKER,
    CryptoComDialect,
    CryptoComExchangeTestCase,
    spot_instrument,
)

from hummingbot.connector.exchange.crypto_com import crypto_com_constants as CONSTANTS
from hummingbot.connector.exchange.crypto_com.crypto_com_api_order_book_data_source import (
    CryptoComAPIOrderBookDataSource,
)
from hummingbot.connector.exchange.crypto_com.crypto_com_exchange import CryptoComExchange
from hummingbot.connector.utilities.polled_exchange import polled_constants as POLLED_CONSTANTS
from hummingbot.connector.utilities.polled_exchange.polled_errors import PolledAnswerIncompleteError, PolledRefusalError
from hummingbot.core.network_iterator import NetworkStatus

BOOK_PATH, TICKERS_PATH = CryptoComDialect.BOOK_PATH, CryptoComDialect.TICKERS_PATH


class TestRequests(CryptoComExchangeTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.connector.trading_pair_symbol_map()
        self.stand_in.requests.clear()
        self.pairs = [self.PAIR, self.OTHER_PAIR]

    async def quotes(self, pairs=None):
        """One poll, and the last good quote of each pair after it."""
        await self.connector._update_quotes(pairs or self.pairs)
        return [self.connector._last_good_quote(pair) for pair in pairs or self.pairs]

    async def test_the_documented_answers(self):
        """The examples are about a perpetual, which this connector does not trade. So a spot instrument borrows its symbol."""
        self.dialect.instruments = [spot_instrument("BTC", symbol="BTCUSD-PERP")]
        self.dialect.results.update({BOOK_PATH: DOCUMENTED_BOOK, TICKERS_PATH: {"data": [DOCUMENTED_TICKER]}})
        await self.connector._update_trading_rules()
        book = (await self.connector._request_quotes(["BTC-USD"]))["BTC-USD"]
        self.assertTrue(book.is_good)
        self.assertEqual((Decimal("50113.5"), Decimal("0.4")), book.bids[0])
        self.assertEqual((Decimal("50126"), Decimal("0.4")), book.asks[0])
        for name, side in (("bids", book.bids), ("asks", book.asks)):
            self.assertEqual(
                [(Decimal(price), Decimal(amount)) for price, amount, _ in DOCUMENTED_BOOK["data"][0][name]], side)
        self.assertEqual((Decimal("51174.5"), None), (book.last_price, book.exchange_time))

    async def test_a_poll_is_one_request_for_each_book_and_one_for_all_last_prices(self):
        one, other = await self.quotes()
        self.assertEqual(
            [{"instrument_name": self.SYMBOL, "depth": "20"}, {"instrument_name": self.OTHER_SYMBOL, "depth": "20"}],
            sorted((request.parameters for request in self.stand_in.requests_for(f"GET {BOOK_PATH}")),
                   key=lambda parameters: parameters["instrument_name"]))
        self.assertEqual([{}], [request.parameters for request in self.stand_in.requests_for(f"GET {TICKERS_PATH}")])
        self.assertEqual(3, len(self.stand_in.requests))
        self.assertEqual((20, 20), (len(one.book.bids), len(one.book.asks)))
        self.assertEqual((Decimal("100.25"), Decimal("5.25")), (one.book.last_price, other.book.last_price))

    async def test_the_requests_of_a_poll_go_out_side_by_side(self):
        for path in (BOOK_PATH, BOOK_PATH, TICKERS_PATH):
            self.stand_in.drop_next_request(path)
        asking = asyncio.ensure_future(self.connector._request_quotes(self.pairs))
        try:
            # None of them is answered. One after another, the second one would come only when the first one has timed out.
            self.assertGreater(CONSTANTS.CRYPTO_COM_QUOTE_REQUEST_TIMEOUT, 2)
            await self.until(lambda: len(self.stand_in.requests) == 3, seconds=2)
            self.assertFalse(asking.done())
        finally:
            asking.cancel()
            await asyncio.gather(asking, return_exceptions=True)

    async def test_a_book_request_that_never_answers_does_not_stop_the_other_pairs(self):
        # With the real times, too, the poll is over before the shared base gives up all of it.
        self.assertLess(CONSTANTS.CRYPTO_COM_QUOTE_REQUEST_TIMEOUT, POLLED_CONSTANTS.QUOTE_REQUEST_TIMEOUT)
        self.patch(CONSTANTS, "CRYPTO_COM_QUOTE_REQUEST_TIMEOUT", 0.5)
        self.dialect.instruments.append(spot_instrument("THIRD"))
        self.stand_in.set_quote("THIRD_USD", 7, 8)
        await self.connector._update_trading_rules()
        pairs = [*self.pairs, "THIRD-USD"]
        self.stand_in.drop_next_request(BOOK_PATH)  # whichever comes first
        self.assertEqual(1, (await self.quotes(pairs)).count(None))
        self.assertEqual(0, (await self.quotes(pairs)).count(None))

    async def test_a_pair_whose_book_is_refused_is_left_out(self):
        del self.stand_in.quotes[self.SYMBOL]
        one, other = await self.quotes()
        self.assertIsNone(one)
        self.assertEqual(Decimal(6), other.book.asks[0][0])

    async def test_a_poll_without_any_book_is_an_error(self):
        self.stand_in.quotes.clear()
        with self.assertRaises(PolledRefusalError) as caught:
            await self.quotes()
        self.assertEqual((400, "209"), (caught.exception.status, caught.exception.code))
        self.patch(CONSTANTS, "CRYPTO_COM_QUOTE_REQUEST_TIMEOUT", 0.3)
        for _ in self.pairs:
            self.stand_in.drop_next_request(BOOK_PATH)
        with self.assertRaises(asyncio.TimeoutError):
            await self.quotes()

    async def test_a_pair_that_the_exchange_does_not_have_is_not_asked_for(self):
        self.assertEqual({}, await self.connector._request_quotes(["UNKNOWN-USD"]))
        self.assertEqual([], self.stand_in.requests)
        self.assertEqual([self.PAIR], list(await self.connector._request_quotes(["UNKNOWN-USD", self.PAIR])))


class TestAnswers(CryptoComExchangeTestCase):
    def book(self, bids=(("100", "1", "1"),), asks=(("101", "1", "1"),), **changes):
        return {"depth": "20", "data": [{"bids": bids, "asks": asks}], "instrument_name": self.SYMBOL, **changes}

    async def test_a_book_that_cannot_be_read_gives_no_price(self):
        without_name = self.book()
        del without_name["instrument_name"]
        side = self.book()["data"][0]
        for result in (
            without_name, self.book(instrument_name=self.OTHER_SYMBOL), self.book(data=[]), self.book(data=[side, side]),
            self.book(data=[{"bids": side["bids"]}]), self.book(asks=None), self.book(asks={}), self.book(asks=["101"]),
            self.book(asks=[["101"]]), *(self.book(asks=[[value, "1", "1"]]) for value in (None, "", "abc", "NaN", "Infinity")),
            self.book(bids=[["100", None, "1"]]), {}, None,
        ):
            with self.subTest(result=result):
                self.dialect.results[BOOK_PATH] = result
                with self.assertRaises(PolledAnswerIncompleteError):
                    await self.connector._update_quotes([self.PAIR])
                self.assertIsNone(self.connector._last_good_quote(self.PAIR))
        # The same form with good numbers is read, so it is not the form of this test that is refused.
        self.dialect.results[BOOK_PATH] = self.book()
        await self.connector._update_quotes([self.PAIR])
        self.assertEqual([(Decimal(101), Decimal(1))], self.connector._last_good_quote(self.PAIR).book.asks)

    async def test_a_book_that_is_not_good_gives_no_price(self):
        for book in (
            self.book(asks=[]), self.book(bids=[]), self.book(asks=[["0", "1", "1"]]), self.book(asks=[["99", "1", "1"]]),
            self.book(asks=[["101", "0", "1"]]),
        ):
            with self.subTest(book=book):
                self.dialect.results[BOOK_PATH] = book
                await self.connector._update_quotes([self.PAIR])
                self.assertIsNone(self.connector._last_good_quote(self.PAIR))

    async def test_a_last_price_that_is_missing_is_not_known_and_takes_none_from_the_others(self):
        for value in (None, "", "abc", "NaN", "0", "-1", True, []):
            with self.subTest(value=value):
                self.dialect.results[TICKERS_PATH] = {"data": [
                    {}, {"i": []}, {**DOCUMENTED_TICKER, "i": self.SYMBOL, "a": value},
                    {**DOCUMENTED_TICKER, "i": self.OTHER_SYMBOL, "a": "5.25"}, DOCUMENTED_TICKER]}
                books = await self.connector._request_quotes([self.PAIR, self.OTHER_PAIR])
                self.assertIsNone(books[self.PAIR].last_price)
                self.assertEqual(Decimal("100.5"), books[self.PAIR].price)  # the middle of bid and ask
                self.assertEqual(Decimal("5.25"), books[self.OTHER_PAIR].last_price)

    async def test_the_books_go_on_without_the_last_prices_and_that_is_logged_once(self):
        self.patch(CONSTANTS, "CRYPTO_COM_QUOTE_REQUEST_TIMEOUT", 0.5)
        await self.connector.trading_pair_symbol_map()

        async def last_price():
            await self.connector._update_quotes([self.PAIR])
            quote = self.connector._last_good_quote(self.PAIR)
            self.assertLess(quote.age, 5)
            self.assertEqual(asked, quote.request)
            return quote.book.last_price

        asked = 0
        with self.assertLogs(self.connector._orderbook_ds.logger(), level="WARNING") as logs:
            for fault in ("refused", "refused", "silent", "unreadable", None, "silent"):
                with self.subTest(fault=fault):
                    self.dialect.results.clear()
                    if fault == "refused":
                        self.stand_in.refuse_next(TICKERS_PATH, 500, "50001")
                    elif fault == "silent":
                        self.stand_in.drop_next_request(TICKERS_PATH)
                    elif fault == "unreadable":
                        self.dialect.results[TICKERS_PATH] = {}
                    asked += 1
                    self.assertEqual(None if fault else Decimal("100.25"), await last_price())
        self.assertEqual(2, len(logs.output), logs.output)
        self.assertIn("HTTP 500, code 50001: ERR_INTERNAL", logs.output[0])
        self.assertIn("TimeoutError", logs.output[1])


class TestOrderBooks(CryptoComExchangeTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.patch(CryptoComExchange, "QUOTE_POLL_INTERVAL", 0.05)

    def ask_price(self, trading_pair=None):
        return self.connector.get_price(trading_pair or self.PAIR, True)

    async def start_until_there_are_prices(self):
        await self.start_until_ready()
        await self.until(lambda: self.ask_price() == 101 and self.ask_price(self.OTHER_PAIR) == 6)

    async def test_the_connector_becomes_ready_and_its_books_have_their_depth(self):
        self.assertIsInstance(self.connector._orderbook_ds, CryptoComAPIOrderBookDataSource)
        self.assertFalse(self.connector.ready)
        await self.start_until_there_are_prices()
        self.assertEqual({True}, set(self.connector.status_dict.values()))
        book = self.connector.get_order_book(self.PAIR)
        self.assertEqual([20, 20], [len(side) for side in book.snapshot])
        self.assertEqual(100.25, book.last_trade_price)
        # One coin at 101, and two at the next level, which is a thousandth above it.
        self.assertEqual(Decimal("101.101"), self.connector.get_price_for_volume(self.PAIR, True, Decimal(3)).result_price)
        self.assertEqual(
            {CryptoComDialect.INSTRUMENTS_PATH, BOOK_PATH, TICKERS_PATH, CryptoComDialect.BALANCES_PATH},
            {request.path for request in self.stand_in.requests})

    async def test_a_stale_book_is_emptied(self):
        self.patch(POLLED_CONSTANTS, "PRICE_MAX_AGE", 1.0)
        await self.start_until_there_are_prices()
        book = self.connector.get_order_book(self.PAIR)
        del self.stand_in.quotes[self.SYMBOL]  # from now on the exchange refuses to show this book
        self.assertEqual(101, self.ask_price())  # one missed poll is no reason
        await self.until(lambda: self.ask_price().is_nan(), seconds=5)
        self.assertEqual([True, True], [side.empty for side in book.snapshot])
        self.assertTrue(math.isnan(book.last_trade_price))
        with self.assertRaises(PolledRefusalError):
            await self.connector._get_last_traded_price(self.PAIR)
        self.assertEqual(6, self.ask_price(self.OTHER_PAIR))
        self.stand_in.set_quote(self.SYMBOL, 110, 111)
        await self.until(lambda: self.ask_price() == 111)

    async def test_prices_go_on_changing_after_a_request_that_never_answers(self):
        self.patch(CONSTANTS, "CRYPTO_COM_QUOTE_REQUEST_TIMEOUT", 0.5)
        await self.start_until_there_are_prices()
        self.stand_in.drop_next_request(BOOK_PATH)
        await self.until(lambda: not self.stand_in._faults)
        self.stand_in.set_quote(self.SYMBOL, 110, 111)
        self.stand_in.set_quote(self.OTHER_SYMBOL, 7, 8)
        await self.until(lambda: self.ask_price() == 111 and self.ask_price(self.OTHER_PAIR) == 8, seconds=5)

    async def test_market_data_needs_no_keys(self):
        self.connector = self.new_connector(
            [self.PAIR], crypto_com_api_key="", crypto_com_secret_key="", trading_required=False)
        await self.connector.start_network()
        await self.until(lambda: self.connector.ready and self.ask_price() == 101)
        self.assertEqual([], [request for request in self.stand_in.requests if request.method != "GET"])

    async def test_a_pair_that_nobody_polls_has_a_price_too(self):
        self.connector = self.new_connector([self.PAIR])
        self.assertEqual({self.OTHER_PAIR: 5.25}, await self.connector.get_last_traded_prices([self.OTHER_PAIR]))
        request, = self.stand_in.requests_for(BOOK_PATH)
        self.assertEqual(self.OTHER_SYMBOL, request.parameters["instrument_name"])

    async def test_the_network_check_asks_the_exchange(self):
        self.assertEqual(NetworkStatus.CONNECTED, await self.connector.check_network())
        self.stand_in.refuse_next(TICKERS_PATH, 500, "50001")
        self.assertEqual(NetworkStatus.NOT_CONNECTED, await self.connector.check_network())

    async def test_no_log_line_has_a_key_a_signature_or_a_query(self):
        for path in (CryptoComDialect.INSTRUMENTS_PATH, BOOK_PATH, TICKERS_PATH, CryptoComDialect.BALANCES_PATH):
            for _ in range(2):  # the balances are asked for three times below
                self.stand_in.refuse_next(path, 500, "50001")
        with self.assertLogs(level=1) as logs:
            await self.connector.start_network()
            for _ in range(3):
                await self.one_status_pass()
            await self.until(lambda: self.connector.ready and not self.stand_in._faults)
        text = "\n".join(logs.output)
        self.assertIn("HTTP 500, code 50001: ERR_INTERNAL", text)
        self.assertEqual([], [secret for secret in self.stand_in.secrets() if secret in text])
