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
from unittest.mock import AsyncMock

from hummingbot.connector.exchange.crypto_com import crypto_com_constants as CONSTANTS
from hummingbot.connector.exchange.crypto_com.crypto_com_api_order_book_data_source import (
    CryptoComAPIOrderBookDataSource,
)
from hummingbot.connector.exchange.crypto_com.crypto_com_exchange import CryptoComExchange
from hummingbot.connector.utilities.polled_exchange import polled_constants as POLLED_CONSTANTS
from hummingbot.connector.utilities.polled_exchange.polled_errors import PolledAnswerIncompleteError, PolledRefusalError
from hummingbot.core.network_iterator import NetworkStatus

BOOK_PATH, TICKERS_PATH = CryptoComDialect.BOOK_PATH, CryptoComDialect.TICKERS_PATH
INSTRUMENTS_PATH = CryptoComDialect.INSTRUMENTS_PATH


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

    async def test_mid_price_uses_the_best_levels_of_the_fresh_book_even_with_an_old_trade(self):
        self.dialect.results[TICKERS_PATH] = {"data": [
            {**DOCUMENTED_TICKER, "i": self.SYMBOL, "a": "75", "t": "1600000000000"}]}
        self.dialect.results[BOOK_PATH] = {
            "instrument_name": self.SYMBOL, "depth": "20",
            "data": [{"bids": [["90", "2", "1"], ["100", "1", "1"]],
                      "asks": [["105", "3", "1"], ["101", "2", "1"]]}]}
        prices = await self.connector.get_fresh_mid_prices([self.PAIR, self.PAIR])
        self.assertEqual(1, len(self.stand_in.requests_for(BOOK_PATH)))
        self.assertEqual(1, len(self.stand_in.requests_for(TICKERS_PATH)))
        self.assertEqual(Decimal(75), self.connector._last_good_quote(self.PAIR).book.last_price)
        mid, age = prices[self.PAIR]
        self.assertEqual(Decimal("100.5"), mid)
        self.assertLessEqual(0, age)
        self.assertLessEqual(age, POLLED_CONSTANTS.PRICE_MAX_AGE)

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
        self.patch(CONSTANTS, "CRYPTO_COM_QUOTE_REQUEST_TIMEOUT", 60)
        asking = asyncio.ensure_future(self.connector._request_quotes(self.pairs))
        try:
            # None of them is answered. One after another, the second one would come only when the first one has timed out.
            await self.until(lambda: len(self.stand_in.requests) == 3, seconds=2)
            self.assertFalse(asking.done())
        finally:
            asking.cancel()
            await asyncio.gather(asking, return_exceptions=True)

    async def test_a_book_request_that_never_answers_does_not_stop_the_other_pairs(self):
        # With the real times, too, the poll is over before the next one is due, and before the shared base gives up all of it.
        self.assertLess(CONSTANTS.CRYPTO_COM_QUOTE_REQUEST_TIMEOUT, CryptoComExchange.QUOTE_POLL_INTERVAL)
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

    async def test_a_pair_that_gets_another_symbol_or_price_step_keeps_nothing_of_the_old_one(self):
        """Neither the price that is known, nor the one in an answer that was asked for before the change."""
        self.stand_in.set_quote("COIN_USD_2", 50, 51, last="50.5")
        source, may_go_on = self.connector._orderbook_ds, asyncio.Event()
        request_book = source._request_book

        async def request_book_and_wait(symbol):
            sides = await request_book(symbol)
            await may_go_on.wait()
            return sides

        self.patch(source, "_request_book", request_book_and_wait)
        for changes, ask, last_price in (
            ({"symbol": "COIN_USD_2"}, Decimal(51), Decimal("50.5")),
            ({"price_tick_size": "0.05"}, Decimal(101), Decimal("100.25")),  # the prices are good with this step, too
        ):
            with self.subTest(changes=changes):
                may_go_on.set()
                self.dialect.instruments[0] = spot_instrument("COIN")
                await self.connector._update_trading_rules()
                one, other = await self.quotes()
                self.assertEqual((Decimal(101), one.request), (one.book.asks[0][0], other.request))
                may_go_on.clear()
                self.stand_in.requests.clear()
                asking = asyncio.ensure_future(self.connector._update_quotes(self.pairs))
                await self.until(lambda: len(self.stand_in.requests_for(BOOK_PATH)) == 2)
                self.dialect.instruments[0] = spot_instrument("COIN", **changes)
                await self.connector._update_trading_rules()
                self.assertIsNone(self.connector._last_good_quote(self.PAIR))
                self.assertIs(other, self.connector._last_good_quote(self.OTHER_PAIR))
                may_go_on.set()
                await asking
                self.assertIsNone(self.connector._last_good_quote(self.PAIR))
                self.assertEqual(other.request + 1, self.connector._last_good_quote(self.OTHER_PAIR).request)
                one, _ = await self.quotes()
                self.assertEqual((ask, last_price), (one.book.asks[0][0], one.book.last_price))

    async def test_a_price_that_a_change_of_the_rules_has_hidden_does_not_come_back_with_the_old_rules(self):
        """
        Only the exchange can bring it back, by a new answer. Until then nobody gets the old price, however young it is: not
        with a request that fails, and not without one.
        """
        listed = spot_instrument("COIN")
        for changes in ({"price_tick_size": "0.05"}, {"symbol": "COIN_USD_2"}, {"tradable": False}):
            for is_asked_meanwhile in (False, True):
                with self.subTest(changes=changes, is_asked_meanwhile=is_asked_meanwhile):
                    self.stand_in.set_quote(self.SYMBOL, 100, 101, last="100.25")
                    _, other = await self.quotes()
                    self.assertEqual({self.PAIR: 100.25}, await self.connector.get_last_traded_prices([self.PAIR]))
                    self.dialect.instruments[0] = spot_instrument("COIN", **changes)
                    await self.connector._update_trading_rules()
                    self.assertIsNone(self.connector._last_good_quote(self.PAIR))
                    if is_asked_meanwhile:
                        self.stand_in.refuse_next(BOOK_PATH, 500, "50001")
                        with self.assertRaises((PolledRefusalError, PolledAnswerIncompleteError)):
                            await self.connector.get_last_traded_prices([self.PAIR])
                        self.stand_in._faults.clear()  # a pair that is not tradable is not asked for
                    self.dialect.instruments[0] = listed
                    await self.connector._update_trading_rules()
                    self.assertIsNone(self.connector._last_good_quote(self.PAIR))
                    self.assertIs(other, self.connector._last_good_quote(self.OTHER_PAIR))
                    self.stand_in.requests.clear()
                    self.stand_in.refuse_next(BOOK_PATH, 500, "50001")
                    with self.assertRaises(PolledRefusalError):
                        await self.connector.get_last_traded_prices([self.PAIR])
                    self.stand_in.set_quote(self.SYMBOL, 110, 111, last="110.25")
                    self.assertEqual({self.PAIR: 110.25}, await self.connector.get_last_traded_prices([self.PAIR]))
                    self.assertEqual(2, len(self.stand_in.requests_for(BOOK_PATH)))

    async def test_neither_does_one_whose_answer_comes_while_it_is_hidden(self):
        """It was asked for with the old step, arrives while there is another one, and then the old step is back."""
        source, may_go_on = self.connector._orderbook_ds, asyncio.Event()
        request_book = source._request_book

        async def request_book_and_wait(symbol):
            sides = await request_book(symbol)
            await may_go_on.wait()
            return sides

        self.patch(source, "_request_book", request_book_and_wait)
        asking = asyncio.ensure_future(self.connector._update_quotes([self.PAIR]))
        await self.until(lambda: self.stand_in.requests_for(BOOK_PATH))
        for price_step, is_answered in (("0.05", True), ("0.01", False)):
            self.dialect.instruments[0] = spot_instrument("COIN", price_tick_size=price_step)
            await self.connector._update_trading_rules()
            if is_answered:
                may_go_on.set()
                await asking
                self.assertIn(self.PAIR, self.connector._last_quotes)  # so it has arrived
            self.assertIsNone(self.connector._last_good_quote(self.PAIR))
        one, _ = await self.quotes()
        self.assertEqual(Decimal(101), one.book.asks[0][0])

    async def test_neither_does_one_whose_poll_waits_for_another_pair_until_the_old_rules_are_back(self):
        """
        Its book and the last prices have arrived, and then its rules change and change back. The poll is over only after that,
        when the last book is there, and brings a price from before both changes. The other pair has not changed.
        """
        source, may_go_on, arrived = self.connector._orderbook_ds, asyncio.Event(), []
        request_book, request_last_prices = source._request_book, source._request_last_prices

        async def request_book_and_wait(symbol):
            sides = await request_book(symbol)
            arrived.append(symbol)
            if symbol == self.OTHER_SYMBOL:
                await may_go_on.wait()
            return sides

        async def request_last_prices_and_say_so(symbols):
            last_prices = await request_last_prices(symbols)
            arrived.append("last prices")
            return last_prices

        self.patch(source, "_request_book", request_book_and_wait)
        self.patch(source, "_request_last_prices", request_last_prices_and_say_so)
        for changes in ({"price_tick_size": "0.05"}, {"symbol": "COIN_USD_2"}, {"tradable": False}):
            with self.subTest(changes=changes):
                may_go_on.clear()
                arrived.clear()
                self.stand_in.set_quote(self.SYMBOL, 100, 101, last="100.25")
                asking = asyncio.ensure_future(self.connector._update_quotes(self.pairs))
                await self.until(lambda: len(arrived) == 3)
                for instrument in (spot_instrument("COIN", **changes), spot_instrument("COIN")):
                    self.dialect.instruments[0] = instrument
                    await self.connector._update_trading_rules()
                self.assertFalse(asking.done())
                may_go_on.set()
                await asking
                self.assertEqual(Decimal(101), self.connector._last_quotes[self.PAIR].book.asks[0][0])  # so it has arrived
                self.assertIsNone(self.connector._last_good_quote(self.PAIR))
                self.assertEqual(
                    self.connector._quote_requests, self.connector._last_good_quote(self.OTHER_PAIR).request)
                self.stand_in.set_quote(self.SYMBOL, 110, 111, last="110.25")
                self.assertEqual({self.PAIR: 110.25}, await self.connector.get_last_traded_prices([self.PAIR]))

    async def test_a_list_that_says_the_same_hides_no_price(self):
        """The rules are read every half an hour. The same step in other words is no change either."""
        quotes = await self.quotes()
        for price_step in ("0.01", "0.010"):
            self.dialect.instruments[0] = spot_instrument("COIN", price_tick_size=price_step)
            await self.connector._update_trading_rules()
            for quote, pair in zip(quotes, self.pairs):
                self.assertIs(quote, self.connector._last_good_quote(pair))

    async def test_a_price_does_not_outlive_its_price_step(self):
        """From then on get_price rounds by the new step. This one is above the price, so the result would be zero."""
        await self.connector._update_trading_rules()
        await self.quotes()
        self.dialect.instruments[0] = spot_instrument("COIN", price_tick_size="1000")
        await self.connector._update_trading_rules()
        self.assertIsNone(self.connector._last_good_quote(self.PAIR))
        self.assertEqual(1, self.connector._last_good_quote(self.OTHER_PAIR).request)
        one, other = await self.quotes()
        self.assertEqual((None, 2), (one, other.request))


class TestFirstPoll(CryptoComExchangeTestCase):
    async def test_a_slow_list_of_the_instruments_takes_no_time_from_the_books(self):
        """The list alone takes as long as the shared base gives to a whole poll, and then a book does not come."""
        self.patch(POLLED_CONSTANTS, "QUOTE_REQUEST_TIMEOUT", 1.0)
        self.patch(CONSTANTS, "CRYPTO_COM_QUOTE_REQUEST_TIMEOUT", 0.5)
        request_list = self.connector._make_trading_rules_request

        async def request_list_slowly():
            instruments = await request_list()
            await asyncio.sleep(1.0)
            return instruments

        self.patch(self.connector, "_make_trading_rules_request", request_list_slowly)
        self.stand_in.drop_next_request(BOOK_PATH)  # whichever comes first
        pairs = [self.PAIR, self.OTHER_PAIR]
        await self.connector._update_quotes(pairs)
        self.assertEqual(1, [self.connector._last_good_quote(pair) for pair in pairs].count(None))
        self.assertEqual(1, len(self.stand_in.requests_for(INSTRUMENTS_PATH)))

    async def test_without_the_list_nothing_is_asked_for_and_the_next_poll_tries_again(self):
        self.stand_in.refuse_next(INSTRUMENTS_PATH, 500, "50001")
        with self.assertLogs(self.connector.logger(), level="ERROR") as logs:
            await self.connector._update_quotes([self.PAIR])
        self.assertEqual([], [secret for secret in self.stand_in.secrets() if secret in "\n".join(logs.output)])
        self.assertEqual([INSTRUMENTS_PATH], [request.path for request in self.stand_in.requests])
        await self.connector._update_quotes([self.PAIR])
        self.assertEqual(Decimal(101), self.connector._last_good_quote(self.PAIR).book.asks[0][0])


class TestLastTradedPrices(CryptoComExchangeTestCase):
    """The method that others call for a few pairs, polled or not."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.connector = self.new_connector([])
        self.pairs = [self.PAIR, self.OTHER_PAIR]

    def asked(self):
        """The symbols whose books were asked for, and how often the last prices were."""
        books = [request.parameters["instrument_name"] for request in self.stand_in.requests_for(BOOK_PATH)]
        return sorted(books), len(self.stand_in.requests_for(TICKERS_PATH))

    async def test_all_pairs_without_a_fresh_price_are_asked_for_together(self):
        both = {self.PAIR: 100.25, self.OTHER_PAIR: 5.25}
        self.assertEqual(both, await self.connector.get_last_traded_prices(self.pairs))
        self.assertEqual(([self.SYMBOL, self.OTHER_SYMBOL], 1), self.asked())
        self.assertEqual(both, await self.connector.get_last_traded_prices(self.pairs))  # these are fresh
        self.assertEqual(([self.SYMBOL, self.OTHER_SYMBOL], 1), self.asked())
        self.patch(POLLED_CONSTANTS, "PRICE_MAX_AGE", -1)  # and now they are not. Nor is any other one
        with self.assertRaises(PolledAnswerIncompleteError):
            await self.connector.get_last_traded_prices(self.pairs)
        self.assertEqual((sorted([self.SYMBOL, self.OTHER_SYMBOL] * 2), 2), self.asked())
        self.assertEqual({}, await self.connector.get_last_traded_prices([]))

    async def test_a_pair_without_a_price_takes_none_from_the_others(self):
        quote = self.stand_in.quotes.pop(self.SYMBOL)
        for _ in range(2):  # the second time the other price is fresh, and all that is asked for fails
            self.assertEqual({self.OTHER_PAIR: 5.25}, await self.connector.get_last_traded_prices(self.pairs))
        self.assertEqual(([self.SYMBOL, self.SYMBOL, self.OTHER_SYMBOL], 2), self.asked())
        with self.assertRaises(PolledRefusalError):
            await self.connector.get_last_traded_prices([self.PAIR])
        self.stand_in.quotes[self.SYMBOL] = quote
        self.assertEqual(
            {self.PAIR: 100.25, self.OTHER_PAIR: 5.25}, await self.connector.get_last_traded_prices(self.pairs))

    async def test_a_fresh_price_of_a_pair_that_nobody_polls_shows_that_the_exchange_answers(self):
        await self.connector.get_last_traded_prices([self.PAIR])
        self.stand_in.requests.clear()
        self.stand_in.refuse_next(INSTRUMENTS_PATH, 500, "50001")
        self.assertEqual(NetworkStatus.CONNECTED, await self.connector.check_network())
        self.assertEqual([], self.stand_in.requests)
        self.patch(POLLED_CONSTANTS, "PRICE_MAX_AGE", -1)  # now it is too old, so the check asks and gets the error
        self.assertEqual(NetworkStatus.NOT_CONNECTED, await self.connector.check_network())
        self.assertEqual([INSTRUMENTS_PATH], [request.path for request in self.stand_in.requests])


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
            # Good numbers, but zero or infinite as the floats that the order books of the bot are made of.
            *(self.book(bids=[[price, amount, "1"]]) for price, amount in (("1e-400", "1"), ("100", "1e-400"), ("100", "1e400"))),
            self.book(asks=[["1e400", "1", "1"]]),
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

    async def test_a_best_price_that_the_bot_would_show_wrongly_gives_no_price(self):
        """The order book of the bot has it as a float, and get_price rounds that down to the price step."""
        step = "1.00000000000000001"  # more digits than a float has
        for price_step, bid, ask, wrong, shown in (
            (step, step, "9", step, "0"),
            (step, "2.00000000000000002", "9", "2.00000000000000002", step),
            (step, "5", "6.00000000000000006", "6.00000000000000006", "5.00000000000000005"),
            ("0.5", "0.4", "9", "0.4", "0"),
        ):
            with self.subTest(price_step=price_step, wrong=wrong):
                self.dialect.instruments = [spot_instrument("COIN", price_tick_size=price_step)]
                await self.connector._update_trading_rules()
                self.assertEqual(
                    Decimal(shown), self.connector.quantize_order_price(self.PAIR, Decimal(str(float(wrong)))))
                self.dialect.results[BOOK_PATH] = self.book(bids=[[bid, "1", "1"]], asks=[[ask, "1", "1"]])
                await self.connector._update_quotes([self.PAIR])
                self.assertIsNone(self.connector._last_good_quote(self.PAIR))
        # With the last step, 0.5. The first price has more steps than a Decimal can count. The other two are fine.
        for price, is_shown in (("1e40", False), ("0.5", True), ("0.7", True)):
            with self.subTest(price=price):
                self.dialect.results[BOOK_PATH] = self.book(bids=[[price, "1", "1"]], asks=[[price, "1", "1"]])
                await self.connector._update_quotes([self.PAIR])
                self.assertIs(is_shown, self.connector._last_good_quote(self.PAIR) is not None)

    async def test_a_last_price_that_is_missing_is_not_known_and_takes_none_from_the_others(self):
        await self.connector.trading_pair_symbol_map()
        for value in (None, "", "abc", "NaN", "0", "-1", True, [], "1e-400", "1e400"):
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

    async def test_the_log_has_the_code_of_a_refusal_with_http_401_or_403(self):
        """No key goes with this request. So the line must not say that one is refused, but what the exchange says."""
        await self.connector.trading_pair_symbol_map()
        for status in (401, 403):
            with self.subTest(status=status):
                self.stand_in.refuse_next(TICKERS_PATH, status, "40103")
                with self.assertLogs(self.connector._orderbook_ds.logger(), level="WARNING") as logs:
                    for last_price in (None, Decimal("100.25")):  # after one that works the next error is logged again
                        await self.connector._update_quotes([self.PAIR])
                        self.assertEqual(last_price, self.connector._last_good_quote(self.PAIR).book.last_price)
                line, = logs.output
                self.assertIn(f"(HTTP {status}, code 40103: IP_ILLEGAL)", line)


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
        self.patch(POLLED_CONSTANTS, "PRICE_MAX_AGE", 2.0)
        await self.start_until_there_are_prices()
        book = self.connector.get_order_book(self.PAIR)
        del self.stand_in.quotes[self.SYMBOL]  # from now on the exchange refuses to show this book
        # The other book still comes with each poll. So a later request of that one shows that these polls are over.
        polls = self.connector._quote_requests
        await self.until(lambda: self.connector._last_good_quote(self.OTHER_PAIR).request > polls + 1)
        quote = self.connector._last_good_quote(self.PAIR)
        self.assertLessEqual(quote.request, polls)
        # A missed poll is no reason to empty the book. It shows the last good quote, with the age that this has.
        self.assertEqual(101, self.ask_price())
        self.assertIs(quote, book.quote)
        await self.until(lambda: self.ask_price().is_nan(), seconds=5)
        self.assertGreater(quote.age, 2.0)
        self.assertIs(quote, self.connector._last_good_quote(self.PAIR))  # so it was its age that ended it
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
        self.stand_in.refuse_next(INSTRUMENTS_PATH, 500, "50001")
        self.assertEqual(NetworkStatus.NOT_CONNECTED, await self.connector.check_network())
        self.assertEqual([INSTRUMENTS_PATH] * 2, [request.path for request in self.stand_in.requests])

    async def test_one_method_that_fails_does_not_stop_the_books(self):
        """With the loop that starts and stops the network by itself."""
        self.patch(POLLED_CONSTANTS, "PRICE_MAX_AGE", 2.0)
        start_network = self.patch(self.connector, "start_network", AsyncMock(wraps=self.connector.start_network))
        stop_network = self.patch(self.connector, "stop_network", AsyncMock(wraps=self.connector.stop_network))
        self.connector.check_network_interval = 0.05
        self.connector.check_network_timeout = 20.0
        make_network_check_request = self.patch(
            self.connector, "_make_network_check_request", AsyncMock(wraps=self.connector._make_network_check_request))
        for _ in range(500):  # more than this test asks for: the last prices are missing from the start to the end
            self.stand_in.refuse_next(TICKERS_PATH, 500, "50001")
        checks = asyncio.ensure_future(self.connector._check_network_loop())
        try:
            await self.until(lambda: self.PAIR in self.connector.order_books and self.ask_price() == 101)
            # A check that began before there was a price asks the exchange, and so do the trading rules. Neither may get the
            # error below. A check counts when it begins, and they run one after another: with the second one from here on,
            # the first one is over, and that one began when there was a price.
            begun = make_network_check_request.await_count
            await self.until(lambda: self.connector.trading_rules and make_network_check_request.await_count > begun + 1)
            book = self.connector.get_order_book(self.PAIR)
            stops, checked = stop_network.await_count, make_network_check_request.await_count
            self.stand_in.refuse_next(INSTRUMENTS_PATH, 500, "50001")
            await self.until(lambda: make_network_check_request.await_count > checked + 5)
            self.stand_in.set_quote(self.SYMBOL, 110, 111)
            await self.until(lambda: self.ask_price() == 111)
            self.assertEqual((1, stops), (start_network.await_count, stop_network.await_count))
            # Without a fresh book the check asks the exchange, and gets the error that was waiting for it.
            self.stand_in.quotes.clear()
            await self.until(lambda: stop_network.await_count > stops)
            self.assertTrue(book.snapshot[1].empty)
        finally:
            checks.cancel()
            await asyncio.gather(checks, return_exceptions=True)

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
