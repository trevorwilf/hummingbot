"""The prices: one request for all pairs, the best bid and the best ask only, and no answer to a question about a volume."""

import asyncio
import json
import math
import time
from decimal import Decimal
from test.hummingbot.connector.exchange.robinhood.robinhood_dialect import RobinhoodExchangeTestCase
from types import SimpleNamespace
from unittest.mock import Mock

from hummingbot.client.tab.order_book_tab import OrderBookTab
from hummingbot.connector.exchange.robinhood import robinhood_constants as CONSTANTS
from hummingbot.connector.exchange.robinhood.robinhood_api_order_book_data_source import (
    RobinhoodAPIOrderBookDataSource,
    RobinhoodOrderBook,
)
from hummingbot.connector.exchange.robinhood.robinhood_exchange import RobinhoodExchange
from hummingbot.connector.exchange_base import ExchangeBase
from hummingbot.connector.utilities.polled_exchange import (
    polled_constants,
    polled_exchange_base,
    polled_order_book_data_source,
)
from hummingbot.connector.utilities.polled_exchange.polled_errors import (
    PolledDepthNotAvailableError,
    PolledRefusalError,
)
from hummingbot.connector.utilities.polled_exchange.polled_order_book_data_source import PolledOrderBookDataSource
from hummingbot.core.data_type.common import PriceType
from hummingbot.core.data_type.order_book import OrderBook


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

    @staticmethod
    def target(*trading_pairs):
        """Of one request for these pairs."""
        return f"{CONSTANTS.BEST_BID_ASK_PATH_URL}?{'&'.join(f'symbol={trading_pair}' for trading_pair in trading_pairs)}"

    def public_prices(self, trading_pair):
        """The best bid and the best ask, as a strategy reads them."""
        return self.connector.get_price(trading_pair, False), self.connector.get_price(trading_pair, True)

    def assert_no_public_price(self, trading_pair):
        self.assertEqual([True, True], [price.is_nan() for price in self.public_prices(trading_pair)])

    def let_time_pass(self, seconds):
        """For the age of the prices only."""
        clock = SimpleNamespace(monotonic=lambda: time.monotonic() + seconds)
        for module in (polled_exchange_base, polled_order_book_data_source):
            self.patch(module, "time", clock)

    async def start_with_prices(self):
        """No later poll and no later check of the age changes anything by itself."""
        self.patch(RobinhoodExchange, "QUOTE_POLL_INTERVAL", 60)
        self.patch(PolledOrderBookDataSource, "AGE_CHECK_INTERVAL", 60)
        await self.start_until_ready()
        await self.until(lambda: self.connector.get_price("BTC-USD", True) == 101)


class TestQuotes(PricesTestCase):
    async def test_mid_prices_without_a_last_trade(self):
        pairs = ["BTC-USD", "ETH-USD"]
        prices = await self.connector.get_fresh_mid_prices(pairs)
        self.assertEqual([self.target(*pairs)], self.targets())
        self.assertEqual({"BTC-USD": Decimal("100.5"), "ETH-USD": Decimal("5.5")},
                         {pair: mid for pair, (mid, age) in prices.items()})
        for pair in pairs:
            self.assertIsNone(self.connector._last_good_quote(pair).book.last_price)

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
            {"bid": -7, "ask": 8}, {"bid": 8.5, "ask": 8}, {"bid": True, "ask": 8}, {"bid": "sNaN", "ask": 8},
            {"bid": "1E-400", "ask": 8}, {"bid": 7, "ask": "1E+400"},  # zero and infinite for an order book, which has floats
            {"bid": "8.000000000000000001", "ask": 8},  # above the ask, and the same as the ask for a float
        ), start=1):
            with self.subTest(wrong):
                rows = [{"symbol": symbol, "bid": 1, "ask": 2} for symbol in ("NO-USD", ["BTC-USD"], {"BTC-USD": 1}, None, 5)]
                rows += [{"symbol": "BTC-USD", "bid": 200 + request, "ask": 300}, {"bid": 1, "ask": 2}]
                rows += [] if wrong is None else [{"symbol": "ETH-USD", **wrong}]
                self.stand_in.change_next_answer(CONSTANTS.BEST_BID_ASK_PATH_URL, results=rows)
                await self.connector._update_quotes(["BTC-USD", "ETH-USD"])
                self.assertIs(first, self.connector._last_good_quote("ETH-USD"))
                self.assertEqual((200 + request, 300), self.best_prices("BTC-USD"))
        self.assertIsNone(self.connector._last_good_quote("NO-USD"))

    async def test_no_pair_has_a_last_price(self):
        """Neither the source nor the connector itself takes the middle of bid and ask for one."""
        pairs = ["BTC-USD", "ETH-USD", "NO-USD"]
        for quotes in ("none", "young", "old"):
            if quotes == "young":
                await self.connector._update_quotes(["BTC-USD", "ETH-USD"])
            elif quotes == "old":
                self.let_time_pass(polled_constants.PRICE_MAX_AGE + 1)
                self.assertTrue(self.connector._last_good_quote("BTC-USD").is_old)
            asked = len(self.stand_in.requests)
            for asker in (self.source, self.connector):
                with self.subTest(quotes=quotes, asker=type(asker).__name__):
                    prices = await asker.get_last_traded_prices(trading_pairs=pairs)
                    self.assertEqual(pairs, list(prices))
                    self.assertTrue(all(math.isnan(price) for price in prices.values()), prices)
                    self.assertEqual(asked, len(self.stand_in.requests))


class TestOrderBooks(PricesTestCase):
    async def test_a_start_asks_for_all_pairs_with_one_request(self):
        """The first books wait for the first poll. Before that no price is missing, so the log says nothing of one."""
        self.stand_in.set_quote("DOGE-USD", "0.24", "0.25")
        self.connector = self.new_connector("BTC-USD", "ETH-USD", "DOGE-USD")
        with self.assertNoLogs(self.connector.order_book_tracker.data_source.logger(), level="INFO"):
            await self.start_with_prices()
        self.assertEqual([self.target("BTC-USD", "ETH-USD", "DOGE-USD")], self.targets())
        self.assertEqual((Decimal(5), Decimal(6)), self.public_prices("ETH-USD"))
        self.assertEqual((Decimal("0.24"), Decimal("0.25")), self.public_prices("DOGE-USD"))

    async def test_a_start_whose_first_request_fails_asks_again_with_the_next_poll_only(self):
        self.patch(RobinhoodExchange, "QUOTE_POLL_INTERVAL", 0.5)
        await self.connector.trading_pair_symbol_map()  # so that the first poll does not have to wait for it
        self.stand_in.refuse_next(CONSTANTS.BEST_BID_ASK_PATH_URL, 503, "server_error")
        await self.start_until_ready()
        await self.until(lambda: self.public_prices("ETH-USD") == (5, 6))
        self.assertEqual({self.target("BTC-USD", "ETH-USD")}, set(self.targets()))
        moments = [
            moment for moment, request in zip(self.stand_in.moments, self.stand_in.requests)
            if request.path == CONSTANTS.BEST_BID_ASK_PATH_URL]
        self.assertGreater(moments[1] - moments[0], 0.25)

    async def test_pairs_without_a_price_do_not_hold_up_the_start(self):
        """The first and the third have none. The next poll comes after a minute, and the start has to be over before that."""
        self.connector = self.new_connector("DOGE-USD", "BTC-USD", "NO-USD", "ETH-USD")
        await self.start_with_prices()
        self.assertEqual([self.target("DOGE-USD", "BTC-USD", "ETH-USD")], self.targets())
        self.assertEqual((5, 6), self.public_prices("ETH-USD"))
        self.assert_no_public_price("DOGE-USD")
        self.stand_in.set_quote("DOGE-USD", "0.24", "0.25")
        await self.connector._update_quotes(self.connector.trading_pairs)
        self.assertEqual((Decimal("0.24"), Decimal("0.25")), self.public_prices("DOGE-USD"))

    async def test_each_start_waits_for_its_own_first_poll(self):
        self.patch(RobinhoodExchange, "QUOTE_POLL_INTERVAL", 60)
        may_ask, update_quotes = asyncio.Event(), self.connector._update_quotes

        async def held_up(trading_pairs):
            await may_ask.wait()
            await update_quotes(trading_pairs)

        self.patch(self.connector, "_update_quotes", held_up)
        for start in ("first", "second"):
            with self.subTest(start):
                may_ask.clear()
                await self.connector.start_network()
                await self.one_status_pass()
                await self.until(lambda: ["order_books_initialized"] == [
                    name for name, is_ready in self.connector.status_dict.items() if not is_ready])
                may_ask.set()
                await self.until(lambda: self.connector.ready)
                self.assertEqual([(100, 101), (5, 6)], [self.public_prices(pair) for pair in ("BTC-USD", "ETH-USD")])
                await self.connector.stop_network()
                self.let_time_pass(polled_constants.PRICE_MAX_AGE + 1)  # what is known from this start is too old then

    async def test_a_pair_that_is_added_gets_its_price_with_the_others(self):
        self.patch(RobinhoodExchange, "QUOTE_POLL_INTERVAL", 0.5)
        self.stand_in.set_quote("DOGE-USD", "0.24", "0.25")
        await self.start_until_ready()
        self.assertTrue(await self.connector.add_trading_pair("DOGE-USD"))
        await self.until(lambda: self.public_prices("DOGE-USD") == (Decimal("0.24"), Decimal("0.25")))
        # It is in no poll before its first price is there, so one request asks for it alone.
        together = self.target("BTC-USD", "ETH-USD", "DOGE-USD")
        await self.until(lambda: together in self.targets())
        self.assertEqual({self.target("BTC-USD", "ETH-USD"), self.target("DOGE-USD"), together}, set(self.targets()))
        self.assertEqual(1, self.targets().count(self.target("DOGE-USD")))

    async def test_a_pair_that_stops_being_traded_takes_all_prices_until_the_list_is_read_again(self):
        """Robinhood refuses the whole request then. No price is the careful side."""
        await self.start_with_prices()
        self.assertEqual([(100, 101), (5, 6)], [self.public_prices(pair) for pair in ("BTC-USD", "ETH-USD")])
        self.dialect.pair_changes["ETH-USD"] = {"is_api_tradable": False}
        with self.assertRaises(PolledRefusalError) as caught:
            await self.connector._update_quotes(["BTC-USD", "ETH-USD"])
        self.assertEqual(400, caught.exception.status)
        # The last good prices stay for as long as they are young, and then they go for both.
        self.assertEqual([(100, 101), (5, 6)], [self.public_prices(pair) for pair in ("BTC-USD", "ETH-USD")])
        self.let_time_pass(polled_constants.PRICE_MAX_AGE + 0.001)
        self.assert_no_public_price("BTC-USD")
        self.assert_no_public_price("ETH-USD")

        await self.connector._update_trading_rules()
        await self.connector._update_quotes(["BTC-USD", "ETH-USD"])
        self.assertEqual(self.target("BTC-USD"), self.targets()[-1])
        self.assertEqual((100, 101), self.public_prices("BTC-USD"))
        self.assert_no_public_price("ETH-USD")

    async def test_a_bid_below_the_price_step_is_no_price(self):
        """The connector rounds a price down to the step of its pair. It would call this one zero."""
        self.stand_in.set_quote("DOGE-USD", "0.0099", "0.25")
        self.connector = self.new_connector("BTC-USD", "DOGE-USD")
        await self.start_with_prices()
        self.assertEqual((Decimal("0.0099"), Decimal("0.25")), self.best_prices("DOGE-USD"))
        self.assert_no_public_price("DOGE-USD")
        self.assertTrue(self.connector.get_mid_price("DOGE-USD").is_nan())

        self.stand_in.set_quote("DOGE-USD", "0.01", "0.25")
        await self.connector._update_quotes(["BTC-USD", "DOGE-USD"])
        self.assertEqual((Decimal("0.01"), Decimal("0.25")), self.public_prices("DOGE-USD"))
        # Another step counts at once, also for a price that is there already.
        self.dialect.pair_changes["DOGE-USD"] = {"quote_increment": "0.05"}
        await self.connector._update_trading_rules()
        self.assert_no_public_price("DOGE-USD")
        self.assertEqual((100, 101), self.public_prices("BTC-USD"))

    async def test_prices_that_cannot_be_rounded_to_the_price_step_are_none(self):
        """
        A step can have 18 decimal places, and a float has fewer digits. The book has 0.1 for the first bid, which is below the
        step then, and 1 for the third one, which is below the step only as it came. At a step of 0.01 it has 100 for a bid that
        is worth 99.99, so the connector would tell a bid that nobody makes. The same goes for an ask.
        """
        self.connector = self.new_connector("BTC-USD", "DOGE-USD")
        await self.start_with_prices()
        fine = "0.100000000000000001"
        for step, quotes in (
            (fine, ((fine, "0.25", None), ("0.1000000000000001", "0.25", (Decimal(fine), 2 * Decimal(fine))))),
            ("1", (("0.999999999999999999", "1.5", None), ("1", "1.5", (1, 1)))),
            ("0.01", (
                ("0.25", "1E+30", None), ("0.25", "0.26", (Decimal("0.25"), Decimal("0.26"))),
                ("99.999999999999999999", "100.02", None), ("99.5", "99.999999999999999999", None),
                # Digits that a float has not are no harm as long as the step stays the same.
                ("99.991234567890123456789", "100.02", (Decimal("99.99"), Decimal("100.02"))))),
        ):
            self.dialect.pair_changes["DOGE-USD"] = {"quote_increment": step}
            await self.connector._update_trading_rules()
            for bid, ask, prices in quotes:
                with self.subTest(step=step, bid=bid, ask=ask):
                    self.stand_in.change_next_answer(
                        CONSTANTS.BEST_BID_ASK_PATH_URL, results=[{"symbol": "DOGE-USD", "bid": bid, "ask": ask}])
                    await self.connector._update_quotes(["BTC-USD", "DOGE-USD"])
                    self.assertEqual((Decimal(bid), Decimal(ask)), self.best_prices("DOGE-USD"))  # with each digit
                    if prices is None:
                        self.assert_no_public_price("DOGE-USD")
                    else:
                        self.assertEqual(prices, self.public_prices("DOGE-USD"))

    async def test_the_connector_has_the_source_and_the_books_of_robinhood(self):
        self.assertIsInstance(self.source, RobinhoodAPIOrderBookDataSource)
        await self.start_with_prices()
        self.assertEqual({RobinhoodOrderBook}, {type(book) for book in self.connector.order_books.values()})
        self.assertEqual(Decimal(100), self.connector.get_price("BTC-USD", False))
        self.assertEqual(Decimal("5.5"), self.connector.get_mid_price("ETH-USD"))
        self.assertTrue(self.connector.get_price_by_type("BTC-USD", PriceType.LastTrade).is_nan())

    async def test_what_is_shown_or_saved_of_a_book_has_its_prices_and_no_amount(self):
        """The placeholder would look like a volume on offer. So it does not leave the book."""
        await self.start_with_prices()
        book = self.connector.get_order_book("BTC-USD")
        for rows, price in ((book.bid_entries(), 100.0), (book.ask_entries(), 101.0)):
            row, = json.loads(json.dumps(list(rows)))  # what the recorder of market data saves
            self.assertEqual([price, None], row[:2])
        for bids, asks in (book.snapshot, self.connector.order_book_tracker.snapshot["BTC-USD"]):
            for frame, price in ((bids, 100.0), (asks, 101.0)):
                self.assertEqual([price], frame["price"].tolist())
                self.assertEqual([True], frame["amount"].isna().tolist())
        output = Mock()
        await OrderBookTab.display(output, SimpleNamespace(markets={"robinhood": self.connector}), market="BTC-USD")
        header, titles, row = output.log.call_args.args[0].splitlines()
        self.assertEqual("market: robinhood BTC-USD", header)
        self.assertEqual(["bid_price", "bid_volume", "ask_price", "ask_volume"], titles.split())
        bid, bid_volume, ask, ask_volume = row.split()
        self.assertEqual((100, 101), (float(bid), float(ask)))  # the client has a number format of its own
        self.assertEqual(("NaN", "NaN"), (bid_volume, ask_volume))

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

    async def test_compiled_code_that_asks_for_a_volume_is_refused_too(self):
        """
        It calls c_get_vwap_for_volume and its like, which no Python class can replace. The methods of the two compiled classes
        do nothing else, so they are called here past those of Robinhood.
        """
        await self.start_with_prices()
        book = self.connector.get_order_book("BTC-USD")
        for row in (*book.bid_entries(), *book.ask_entries()):
            for field in ("price", "amount"):
                with self.assertRaises(PolledDepthNotAvailableError):
                    getattr(row, field)
        self.assert_compiled_code_is_refused(book)
        self.assertEqual((100, 101), self.public_prices("BTC-USD"))

        # Without a price too: that nothing is on offer is as little known as how much is.
        self.let_time_pass(polled_constants.PRICE_MAX_AGE + 1)
        self.assert_no_public_price("BTC-USD")
        self.assertIs(book, self.connector.get_order_book("BTC-USD"))
        self.assert_compiled_code_is_refused(book)
        self.assertEqual([True, True], [side.empty for side in book.snapshot])  # it can still be shown

    def assert_compiled_code_is_refused(self, book):
        for name in (
            "get_price_for_volume", "get_vwap_for_volume", "get_price_for_quote_volume", "get_quote_volume_for_base_amount",
            "get_volume_for_price", "get_quote_volume_for_price",
        ):
            for is_buy in (True, False):
                # Less and more than the placeholder, or prices below, at and above the only one that is known.
                for value in (50, 100, 101, 200) if name.endswith("for_price") else ("0", "0.5", "5000"):
                    with self.subTest(name=name, is_buy=is_buy, value=value):
                        with self.assertRaises(PolledDepthNotAvailableError):
                            getattr(ExchangeBase, name)(self.connector, "BTC-USD", is_buy, Decimal(value))
                        with self.assertRaises(PolledDepthNotAvailableError):
                            getattr(OrderBook, name)(book, is_buy, float(value))
        for entries in (self.connector.order_book_bid_entries, self.connector.order_book_ask_entries):
            with self.assertRaises(PolledDepthNotAvailableError):
                list(entries("BTC-USD"))
        for simulate in (OrderBook.simulate_buy, OrderBook.simulate_sell):
            with self.assertRaises(PolledDepthNotAvailableError):
                simulate(book, 0.5)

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
