"""The five helpers about volumes: refused for a connector whose order books have the best prices only, and for no other one."""

from decimal import Decimal
from test.isolated_asyncio_wrapper_test_case import IsolatedAsyncioWrapperTestCase
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from hummingbot.connector.exchange.kraken.kraken_exchange import KrakenExchange
from hummingbot.connector.exchange.mexc.mexc_exchange import MexcExchange
from hummingbot.connector.exchange.nonkyc.nonkyc_exchange import NonkycExchange
from hummingbot.connector.utilities.polled_exchange.polled_errors import PolledDepthNotAvailableError
from hummingbot.core.data_type.common import PriceType
from hummingbot.core.data_type.order_book import OrderBook
from hummingbot.core.data_type.order_book_row import OrderBookRow
from hummingbot.data_feed.market_data_provider import MarketDataProvider

PAIR = "COIN-USD"
# Each helper with a number for it. The method of the order book has the same name.
HELPERS = (
    ("get_price_for_volume", 3.0),
    ("get_price_for_quote_volume", 250.0),
    ("get_volume_for_price", 102.0),
    ("get_quote_volume_for_price", 102.0),
    ("get_vwap_for_volume", 3.0),
)


class TestMarketDataProviderBestPricesOnly(IsolatedAsyncioWrapperTestCase):
    def setUp(self):
        self.book = OrderBook()
        self.book.apply_snapshot(
            [OrderBookRow(100.0, 1.0, 1), OrderBookRow(99.0, 5.0, 1)],
            [OrderBookRow(101.0, 1.0, 1), OrderBookRow(102.0, 5.0, 1)], 1)
        self.connectors = {}
        self.provider = MarketDataProvider(self.connectors)

    def add_connector(self, name="an_exchange", **attributes):
        """It has only what is named here, so that a question for any other attribute is an error."""
        connector = SimpleNamespace(
            name=name, get_order_book=MagicMock(return_value=self.book),
            get_price_by_type=MagicMock(return_value=Decimal("100.5")), **attributes)
        self.connectors[name] = connector
        return connector

    @staticmethod
    def numbers_of(answer):
        """As texts: a number that is not known is a NaN, which is not equal to itself."""
        return [str(number) for number in (
            answer.query_price, answer.query_volume, answer.result_price, answer.result_volume)]

    def assert_all_refused(self, name, connector):
        for helper, number in HELPERS:
            for is_buy in (True, False):
                with self.subTest(helper, is_buy=is_buy):
                    with self.assertRaises(PolledDepthNotAvailableError) as raised:
                        getattr(self.provider, helper)(name, PAIR, number, is_buy)
                    self.assertIn(connector.name, str(raised.exception))
        connector.get_order_book.assert_not_called()

    def assert_all_answered(self, name, connector):
        """With what the order book itself says, after one look at the book of this pair."""
        for helper, number in HELPERS:
            for is_buy in (True, False):
                with self.subTest(helper, is_buy=is_buy):
                    connector.get_order_book.reset_mock()
                    answer = getattr(self.provider, helper)(name, PAIR, number, is_buy)
                    self.assertEqual(self.numbers_of(getattr(self.book, helper)(is_buy, number)), self.numbers_of(answer))
                    connector.get_order_book.assert_called_once_with(PAIR)

    def test_each_helper_raises_before_it_reads_the_book(self):
        connector = self.add_connector(ORDER_BOOK_IS_BEST_PRICES_ONLY=True)
        self.assert_all_refused("an_exchange", connector)

    def test_so_does_each_one_for_a_connector_without_keys(self):
        """The provider makes such a connector itself, if the bot does not trade there."""
        connector = self.add_connector(ORDER_BOOK_IS_BEST_PRICES_ONLY=True)
        self.connectors.clear()
        self.provider._non_trading_connectors["an_exchange"] = connector
        self.assert_all_refused("an_exchange", connector)

    def test_a_connector_that_says_nothing_about_its_books_is_answered_as_before(self):
        self.assert_all_answered("an_exchange", self.add_connector())

    def test_a_connector_that_says_that_its_books_have_depth_is_answered_as_before(self):
        self.assert_all_answered("an_exchange", self.add_connector(ORDER_BOOK_IS_BEST_PRICES_ONLY=False))

    def test_only_a_plain_true_counts(self):
        """Other tests have a mock for a connector. It has every attribute, and each of them would count as true."""
        connector = MagicMock()
        connector.get_order_book.return_value = self.book
        self.connectors["a_mock"] = connector
        self.assert_all_answered("a_mock", connector)

    def test_a_connector_of_hummingbot_is_answered_as_before(self):
        connector = self.provider.get_non_trading_connector("binance")
        with patch.object(type(connector), "get_order_book", MagicMock(return_value=self.book)):
            self.assert_all_answered("binance", connector)
        for connector_class in (NonkycExchange, MexcExchange, KrakenExchange):
            with self.subTest(connector_class.__name__):
                self.assertFalse(hasattr(connector_class, "ORDER_BOOK_IS_BEST_PRICES_ONLY"))

    def test_one_connector_does_not_change_what_another_one_is_asked(self):
        refused = self.add_connector("best_prices", ORDER_BOOK_IS_BEST_PRICES_ONLY=True)
        answered = self.add_connector("with_depth")
        self.assert_all_refused("best_prices", refused)
        self.assert_all_answered("with_depth", answered)
        self.assert_all_refused("best_prices", refused)

    def test_prices_and_the_book_itself_are_there_for_a_connector_with_the_best_prices_only(self):
        connector = self.add_connector(ORDER_BOOK_IS_BEST_PRICES_ONLY=True)
        for price_type in (PriceType.MidPrice, PriceType.BestBid, PriceType.BestAsk):
            self.assertEqual(Decimal("100.5"), self.provider.get_price_by_type("an_exchange", PAIR, price_type))
            connector.get_price_by_type.assert_called_with(PAIR, price_type)
        self.assertIs(self.book, self.provider.get_order_book("an_exchange", PAIR))
        bids, asks = self.provider.get_order_book_snapshot("an_exchange", PAIR)
        self.assertEqual((100.0, 101.0), (bids["price"][0], asks["price"][0]))

    def test_the_numbers_of_the_book_are_the_ones_that_its_levels_give(self):
        """So the other tests compare real answers: 3 COIN take the first ask with 1 COIN, and 2 of the second one."""
        self.add_connector()
        ask = self.provider.get_price_for_volume("an_exchange", PAIR, 3.0, True)
        average = self.provider.get_vwap_for_volume("an_exchange", PAIR, 3.0, True)
        self.assertEqual(102.0, ask.result_price)
        self.assertAlmostEqual((101 + 2 * 102) / 3, average.result_price)
