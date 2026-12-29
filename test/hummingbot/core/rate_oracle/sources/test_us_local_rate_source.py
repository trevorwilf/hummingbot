"""us_local: a rate source that asks nobody. The oracle is ready at once, and every real rate comes from an order book of the bot."""
import asyncio
import contextlib
import socket
from decimal import Decimal
from test.isolated_asyncio_wrapper_test_case import IsolatedAsyncioWrapperTestCase
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp

import hummingbot.core.rate_oracle.utils as rate_oracle_utils
from hummingbot.client.config.fee_overrides_config_map import fee_overrides_config_map
from hummingbot.client.settings import AllConnectorSettings
from hummingbot.connector.gateway.gateway import Gateway
from hummingbot.connector.test_support.mock_paper_exchange import MockPaperExchange
from hummingbot.core.data_type.common import PriceType
from hummingbot.core.data_type.order_book_row import OrderBookRow
from hummingbot.core.network_iterator import NetworkStatus
from hummingbot.core.rate_oracle.rate_oracle import RATE_ORACLE_SOURCES, RateOracle
from hummingbot.core.rate_oracle.sources.coinbase_advanced_trade_rate_source import CoinbaseAdvancedTradeRateSource
from hummingbot.core.rate_oracle.sources.rate_source_base import RateSourceBase
from hummingbot.core.rate_oracle.sources.us_local_rate_source import UsLocalRateSource
from hummingbot.data_feed.market_data_provider import MarketDataProvider
from hummingbot.strategy_v2.executors.data_types import ConnectorPair

ONLY_PRICE = {"USD-USD": Decimal("1")}


class SecondPaperExchange(MockPaperExchange):
    """The oracle keeps its connectors by name and asks them in the order of their names. This one comes second."""

    @property
    def name(self) -> str:
        return "second_paper_exchange"


class CountingPaperExchange(MockPaperExchange):
    """Counts how often its order books are read."""
    reads = 0

    @property
    def order_books(self):
        self.reads += 1
        return super().order_books


class ForgetfulPaperExchange(CountingPaperExchange):
    """Names no trading pairs and gives its order books once. After that they cannot be read."""

    @property
    def order_books(self):
        order_books = super().order_books
        if self.reads > 1:
            raise NotImplementedError
        return order_books

    @property
    def trading_pairs(self):
        return []


class PaperExchangeWithoutPairs(MockPaperExchange):
    """Its trading pairs cannot be read."""

    @property
    def trading_pairs(self):
        raise NotImplementedError


class HyphenPaperExchange(MockPaperExchange):
    """Takes a pair whose base token has a hyphen in its symbol."""

    def split_trading_pair(self, trading_pair):
        return trading_pair.rsplit("-", 1)


@contextlib.contextmanager
def no_network():
    """Refuses every request, connection and name lookup, and gives the list of those that were tried."""
    tried = []

    def refuse(*args, **_):
        tried.append(args)
        raise OSError("there is no network in this test")

    with patch.object(aiohttp.ClientSession, "_request", refuse), \
            patch.object(asyncio.BaseEventLoop, "create_connection", refuse), \
            patch.object(asyncio.BaseEventLoop, "getaddrinfo", refuse), \
            patch.object(socket, "getaddrinfo", refuse), \
            patch.object(socket.socket, "connect", refuse):
        yield tried


@contextlib.asynccontextmanager
async def running_oracle(oracle=None):
    """The given oracle, or a new one with the local source, started as the bot starts it, once it is ready."""
    if oracle is None:
        oracle = RateOracle(source=UsLocalRateSource(), quote_token="USD")
    oracle.start()
    try:
        await asyncio.wait_for(oracle.get_ready(), timeout=5)
        yield oracle
    finally:
        oracle.stop()
        await oracle.stop_network()


def set_book(connector, pair, mid_price):
    """A real order book around the mid price. Neither its best bid nor its best ask is the mid price."""
    connector.set_balanced_order_book(pair, mid_price, mid_price * 0.99, mid_price * 1.01, mid_price / 1000, 1)


class UsLocalRateSourceTest(IsolatedAsyncioWrapperTestCase):
    def setUp(self) -> None:
        super().setUp()
        # A MockPaperExchange enters itself into the settings of the whole process.
        for kept in (patch.dict(AllConnectorSettings.get_connector_settings()), patch.dict(fee_overrides_config_map),
                     patch.object(rate_oracle_utils, "USD_EQUIVALENT_TOKENS", ["USD"])):
            kept.start()
            self.addCleanup(kept.stop)

    def test_the_source_is_registered_under_its_name(self):
        self.assertIs(UsLocalRateSource, RATE_ORACLE_SOURCES["us_local"])
        self.assertTrue(issubclass(UsLocalRateSource, RateSourceBase))
        self.assertEqual("us_local", UsLocalRateSource().name)

    async def test_the_only_price_is_the_quote_token_against_itself(self):
        for quote_token in ("USD", "EUR", "USDT"):
            with self.subTest(quote_token=quote_token):
                prices = await UsLocalRateSource().get_prices(quote_token=quote_token)
                self.assertEqual({f"{quote_token}-{quote_token}": Decimal("1")}, prices)
                self.assertIsInstance(prices[f"{quote_token}-{quote_token}"], Decimal)

    async def test_without_a_quote_token_there_is_no_price(self):
        self.assertEqual({}, await UsLocalRateSource().get_prices())
        self.assertEqual({}, await UsLocalRateSource().get_prices(quote_token=""))

    async def test_the_oracle_is_ready_without_any_request(self):
        with no_network() as tried:
            async with running_oracle() as oracle:
                self.assertEqual(NetworkStatus.CONNECTED, oracle.network_status)
                self.assertEqual(ONLY_PRICE, oracle.prices)
        self.assertEqual([], tried)

    async def test_the_guard_of_the_test_above_notices_a_request(self):
        with no_network() as tried:
            async with aiohttp.ClientSession() as session:
                with self.assertRaises(OSError):
                    await session.get("http://127.0.0.1:9/")
            with self.assertRaises(OSError):
                await asyncio.get_running_loop().create_connection(asyncio.Protocol, "127.0.0.1", 9)
            with self.assertRaises(OSError):
                socket.getaddrinfo("127.0.0.1", 9)
            with socket.socket() as plain, self.assertRaises(OSError):
                plain.connect(("127.0.0.1", 9))
        self.assertEqual(4, len(tried))

    async def test_a_rate_is_the_mid_price_of_a_registered_connector(self):
        connector = MockPaperExchange()
        set_book(connector, "BTC-USD", 60000)
        async with running_oracle() as oracle:
            self.assertIsNone(oracle.get_pair_rate("BTC-USD"))
            oracle.register_connector(connector)
            self.assertLess(connector.get_price("BTC-USD", False), Decimal("60000"))
            self.assertGreater(connector.get_price("BTC-USD", True), Decimal("60000"))
            self.assertEqual(Decimal("60000"), oracle.get_pair_rate("BTC-USD"))
            self.assertEqual(Decimal("1") / Decimal("60000"), oracle.get_pair_rate("USD-BTC"))
            self.assertEqual(Decimal("60000"), await oracle.stored_or_live_rate("BTC-USD"))

    async def test_a_rate_follows_the_order_book_and_ends_with_the_connector(self):
        connector = MockPaperExchange()
        set_book(connector, "BTC-USD", 60000)
        async with running_oracle() as oracle:
            oracle.register_connector(connector)
            self.assertEqual(Decimal("60000"), oracle.get_pair_rate("BTC-USD"))
            set_book(connector, "BTC-USD", 50000)
            self.assertEqual(Decimal("50000"), oracle.get_pair_rate("BTC-USD"))
            self.assertEqual(ONLY_PRICE, oracle.prices)     # no rate of a book is kept, so none can grow old
            oracle.unregister_connector(connector.name)
            self.assertIsNone(oracle.get_pair_rate("BTC-USD"))

    async def test_a_pair_without_any_book_has_no_rate(self):
        connector = MockPaperExchange()
        set_book(connector, "BTC-USD", 60000)
        async with running_oracle() as oracle:
            for registered in (False, True):
                if registered:
                    oracle.register_connector(connector)
                for pair in ("ETH-USD", "USD-ETH", "ETH-BTC", "BTC-EUR", "BTC-USDC", "BTC-USDT"):
                    with self.subTest(pair=pair, registered=registered):
                        self.assertIsNone(oracle.get_pair_rate(pair))
                        self.assertIsNone(await oracle.stored_or_live_rate(pair))

    async def test_an_empty_book_has_no_rate(self):
        connector = MockPaperExchange()
        connector.new_empty_order_book("BTC-USD")
        async with running_oracle() as oracle:
            oracle.register_connector(connector)
            self.assertIn("BTC-USD", connector.order_books)
            self.assertIsNone(oracle.get_pair_rate("BTC-USD"))
            self.assertIsNone(oracle.get_pair_rate("USD-BTC"))
            set_book(connector, "BTC-USD", 60000)
            self.assertEqual(Decimal("60000"), oracle.get_pair_rate("BTC-USD"))

    async def test_a_lookup_that_asks_only_the_source_finds_no_rate_and_invents_none(self):
        # These two do not ask the order books, whatever the source is.
        connector = MockPaperExchange()
        set_book(connector, "BTC-USD", 60000)
        async with running_oracle() as oracle:
            oracle.register_connector(connector)
            self.assertIsNone(await oracle.get_rate("BTC"))
            self.assertIsNone(await oracle.rate_async("BTC-USD"))
            self.assertEqual(Decimal("1"), await oracle.get_rate("USD"))

    async def test_a_real_book_of_a_dollar_token_comes_before_its_stand_in(self):
        connector = MockPaperExchange()
        set_book(connector, "USDT-USD", 0.8)
        async with running_oracle() as oracle:
            # Not from the source: the setting usd_equivalent_tokens takes USD for USDT, and an empty list ends that.
            self.assertEqual(Decimal("1"), oracle.get_pair_rate("USDT-USD"))
            with patch.object(rate_oracle_utils, "USD_EQUIVALENT_TOKENS", []):
                self.assertIsNone(oracle.get_pair_rate("USDT-USD"))
            oracle.register_connector(connector)
            self.assertAlmostEqual(Decimal("0.8"), oracle.get_pair_rate("USDT-USD"), 10)

    def test_only_this_source_asks_the_order_books_first(self):
        self.assertIs(False, RateSourceBase.ORDER_BOOKS_FIRST)
        self.assertEqual(["us_local"], [name for name, source in RATE_ORACLE_SOURCES.items() if source.ORDER_BOOKS_FIRST])

    async def test_a_stored_price_does_not_win_over_the_order_book(self):
        connector = MockPaperExchange()
        set_book(connector, "BTC-USD", 60000)
        async with running_oracle() as oracle:
            oracle.set_price("BTC-USD", Decimal("61000"))
            oracle.set_price("USD-BTC", Decimal("0.5"))
            oracle.register_connector(connector)
            self.assertEqual(Decimal("60000"), oracle.get_pair_rate("BTC-USD"))
            self.assertEqual(Decimal("1") / Decimal("60000"), oracle.get_pair_rate("USD-BTC"))
            self.assertEqual(Decimal("60000"), await oracle.stored_or_live_rate("BTC-USD"))
            self.assertEqual(Decimal("61000"), oracle.prices["BTC-USD"])    # still stored, only not used

    async def test_a_stored_price_does_not_win_over_the_order_book_of_the_reverse_pair(self):
        connector = MockPaperExchange()
        set_book(connector, "USD-DOGE", 5)
        async with running_oracle() as oracle:
            oracle.set_price("DOGE-USD", Decimal("0.3"))
            oracle.register_connector(connector)
            self.assertAlmostEqual(Decimal("0.2"), oracle.get_pair_rate("DOGE-USD"), 10)
            self.assertAlmostEqual(Decimal("5"), oracle.get_pair_rate("USD-DOGE"), 10)

    async def test_a_price_stored_by_the_rate_task_does_not_win_over_the_order_book(self):
        connector = MockPaperExchange()
        set_book(connector, "BTC-USD", 60000)
        asked_by_the_task = MagicMock()
        asked_by_the_task._get_last_traded_price = AsyncMock(return_value=61000)
        provider = MarketDataProvider({})
        provider._non_trading_connectors = {"kraken": asked_by_the_task}
        pair = ConnectorPair(connector_name="kraken", trading_pair="BTC-USD")

        async def wait_until_the_task_has_stored_its_price(oracle):
            while "BTC-USD" not in oracle.prices:
                await asyncio.sleep(0.01)

        async with running_oracle() as oracle:
            with patch.object(RateOracle, "_shared_instance", oracle):
                provider.initialize_rate_sources([pair])
                try:
                    await asyncio.wait_for(wait_until_the_task_has_stored_its_price(oracle), timeout=5)
                    self.assertEqual(Decimal("61000"), provider.get_rate("BTC-USD"))
                    oracle.register_connector(connector)
                    self.assertEqual(Decimal("60000"), provider.get_rate("BTC-USD"))
                    self.assertEqual(Decimal("61000"), oracle.prices["BTC-USD"])
                finally:
                    provider.remove_rate_sources([pair])    # ends the task

    async def test_a_book_without_a_price_gives_no_rate_although_a_price_is_stored(self):
        for carried in ("BTC-USD", "USD-BTC"):
            connector = MockPaperExchange()
            connector.new_empty_order_book(carried)
            async with running_oracle() as oracle:
                oracle.set_price("BTC-USD", Decimal("61000"))
                oracle.set_price("BTC-USDT", Decimal("61000"))  # could stand in for the price in USD
                self.assertEqual(Decimal("61000"), oracle.get_pair_rate("BTC-USD"))
                oracle.register_connector(connector)
                for pair in ("BTC-USD", "USD-BTC"):
                    with self.subTest(carried=carried, pair=pair):
                        self.assertIsNone(oracle.get_pair_rate(pair))
                        self.assertIsNone(await oracle.stored_or_live_rate(pair))

    async def test_a_book_with_one_side_only_gives_no_rate_although_a_price_is_stored(self):
        for side in ("bids", "asks"):
            with self.subTest(side=side):
                connector = MockPaperExchange()
                connector.new_empty_order_book("BTC-USD")
                rows = {"bids": [], "asks": [], side: [OrderBookRow(60000, 1, 1)]}
                connector.order_books["BTC-USD"].apply_snapshot(rows["bids"], rows["asks"], 1)
                async with running_oracle() as oracle:
                    oracle.set_price("BTC-USD", Decimal("61000"))
                    oracle.register_connector(connector)
                    self.assertEqual(Decimal("60000"), connector.get_price("BTC-USD", side == "asks"))
                    self.assertIsNone(oracle.get_pair_rate("BTC-USD"))
                    self.assertIsNone(oracle.get_pair_rate("USD-BTC"))

    async def test_a_connector_that_has_no_book_of_its_pair_yet_gives_no_rate_although_a_price_is_stored(self):
        # A connector that starts knows its trading pairs before it has their books, and a first snapshot can fail.
        connector = MockPaperExchange()
        connector.new_empty_order_book("BTC-USD")
        del connector.order_books["BTC-USD"]
        self.assertEqual((["BTC-USD"], {}), (connector.trading_pairs, connector.order_books))
        async with running_oracle() as oracle:
            oracle.set_price("BTC-USD", Decimal("61000"))
            oracle.register_connector(connector)
            self.assertIsNone(oracle.get_pair_rate("BTC-USD"))
            self.assertIsNone(oracle.get_pair_rate("USD-BTC"))
            set_book(connector, "BTC-USD", 60000)
            self.assertEqual(Decimal("60000"), oracle.get_pair_rate("BTC-USD"))

    async def test_the_trading_pairs_count_wherever_the_connector_keeps_its_order_books(self):
        # The class of this connector says nothing about order books. Only the object has them.
        for carried in ("BTC-USD", "USD-BTC"):
            with self.subTest(carried=carried):
                async with running_oracle() as oracle:
                    oracle.set_price("BTC-USD", Decimal("61000"))
                    oracle.register_connector(SimpleNamespace(name="starting", order_books={}, trading_pairs=None))
                    self.assertEqual(Decimal("61000"), oracle.get_pair_rate("BTC-USD"))
                    oracle.register_connector(SimpleNamespace(name="starting", order_books={}, trading_pairs=[carried]))
                    self.assertIsNone(oracle.get_pair_rate("BTC-USD"))
                    self.assertIsNone(oracle.get_pair_rate("USD-BTC"))

    async def test_a_book_that_was_seen_without_a_price_counts_although_it_cannot_be_read_again(self):
        for carried in ("BTC-USD", "USD-BTC"):
            with self.subTest(carried=carried):
                connector = ForgetfulPaperExchange()
                connector.new_empty_order_book(carried)
                async with running_oracle() as oracle:
                    oracle.set_price("BTC-USD", Decimal("61000"))
                    oracle.register_connector(connector)
                    connector.reads = 0
                    self.assertIsNone(oracle.get_pair_rate("BTC-USD"))
                    self.assertEqual(1, connector.reads)

    async def test_trading_pairs_that_cannot_be_read_do_not_end_the_search(self):
        connector = PaperExchangeWithoutPairs()
        connector.new_empty_order_book("BTC-USD")
        async with running_oracle() as oracle:
            oracle.register_connector(connector)
            oracle.set_price("BTC-USD", Decimal("61000"))
            oracle.set_price("ETH-USD", Decimal("3000"))
            self.assertIsNone(oracle.get_pair_rate("BTC-USD"))
            self.assertEqual(Decimal("3000"), oracle.get_pair_rate("ETH-USD"))

    async def test_the_book_of_a_token_with_a_hyphen_comes_before_its_stored_price(self):
        connector = HyphenPaperExchange()
        async with running_oracle() as oracle:
            oracle.set_price("HBOT-X-USDT", Decimal("7"))
            oracle.register_connector(connector)
            self.assertEqual(Decimal("7"), oracle.get_pair_rate("HBOT-X-USDT"))     # no connector carries it yet
            set_book(connector, "HBOT-X-USDT", 8)
            self.assertAlmostEqual(Decimal("8"), oracle.get_pair_rate("HBOT-X-USDT"), 10)
            connector.new_empty_order_book("HBOT-X-USDT")
            self.assertIsNone(oracle.get_pair_rate("HBOT-X-USDT"))

    async def test_with_another_source_a_token_with_a_hyphen_still_has_only_its_stored_price(self):
        connector = HyphenPaperExchange()
        set_book(connector, "HBOT-X-USDT", 8)
        oracle = RateOracle(source=CoinbaseAdvancedTradeRateSource(), quote_token="USD")
        oracle.register_connector(connector)
        self.assertIsNone(oracle.get_pair_rate("HBOT-X-USDT"))
        oracle.set_price("HBOT-X-USDT", Decimal("7"))
        self.assertEqual(Decimal("7"), oracle.get_pair_rate("HBOT-X-USDT"))

    async def test_a_second_connector_with_a_price_answers_for_a_book_without_one(self):
        empty, second = MockPaperExchange(), SecondPaperExchange()
        empty.new_empty_order_book("BTC-USD")
        set_book(second, "BTC-USD", 60000)
        async with running_oracle() as oracle:
            oracle.set_price("BTC-USD", Decimal("61000"))
            oracle.register_connector(empty)
            oracle.register_connector(second)
            self.assertEqual(Decimal("60000"), oracle.get_pair_rate("BTC-USD"))
            oracle.unregister_connector(second.name)
            self.assertIsNone(oracle.get_pair_rate("BTC-USD"))

    async def test_a_pair_that_no_registered_connector_carries_still_uses_the_stored_prices(self):
        connector = MockPaperExchange()
        set_book(connector, "BTC-USD", 60000)
        stored = {"ETH-USD": "3000", "SOL-USDT": "70", "HBOT-USDT": "100", "USDT-GBP": "0.75"}
        expected = {
            "ETH-USD": Decimal("3000"),
            "USD-ETH": Decimal("1") / Decimal("3000"),
            "SOL-USD": Decimal("70"),   # USDT stands in for USD
            "HBOT-GBP": Decimal("75"),  # over USDT
            "GBP-HBOT": Decimal("1") / Decimal("75"),   # only over the routes of the reverse pair
            "ADA-USD": None,
        }
        async with running_oracle() as oracle:
            oracle.register_connector(connector)
            for pair, price in stored.items():
                oracle.set_price(pair, Decimal(price))
            for pair, rate in expected.items():
                with self.subTest(pair=pair):
                    self.assertEqual(rate, oracle.get_pair_rate(pair))

    async def test_without_the_connector_the_stored_prices_answer_again(self):
        connector = MockPaperExchange()
        async with running_oracle() as oracle:
            oracle.set_price("BTC-USD", Decimal("61000"))
            for has_a_price in (True, False):
                with self.subTest(has_a_price=has_a_price):
                    if has_a_price:
                        set_book(connector, "BTC-USD", 60000)
                    else:
                        connector.new_empty_order_book("BTC-USD")
                    oracle.register_connector(connector)
                    self.assertEqual(Decimal("60000") if has_a_price else None, oracle.get_pair_rate("BTC-USD"))
                    oracle.unregister_connector(connector.name)
                    self.assertEqual(Decimal("61000"), oracle.get_pair_rate("BTC-USD"))
                    self.assertEqual(Decimal("1") / Decimal("61000"), oracle.get_pair_rate("USD-BTC"))

    async def test_the_pairs_of_a_connector_without_order_books_get_no_stored_price(self):
        # Gateway has no order books and asks the oracle for its prices. The rate task stores them, without an age.
        gateway = Gateway("solana-mainnet-beta", chain="solana", network="mainnet-beta", trading_pairs=["SOL-USD"])
        async with running_oracle() as oracle:
            with patch.object(RateOracle, "_shared_instance", oracle), \
                    patch.object(gateway, "get_quote_price", AsyncMock(return_value=Decimal("71"))):
                oracle.set_price("SOL-USD", Decimal("70"))
                oracle.set_price("ETH-USD", Decimal("3000"))
                oracle.register_connector(gateway)
                self.assertIsNone(oracle.get_pair_rate("SOL-USD"))
                self.assertIsNone(oracle.get_pair_rate("USD-SOL"))
                self.assertTrue(gateway.get_price_by_type("SOL-USD", PriceType.MidPrice).is_nan())
                self.assertEqual(71.0, await gateway._get_last_traded_price("SOL-USD"))     # a new quote, not the 70
                self.assertEqual(Decimal("3000"), oracle.get_pair_rate("ETH-USD"))  # not a pair of this connector
                oracle.unregister_connector(gateway.name)
                self.assertEqual(Decimal("70"), oracle.get_pair_rate("SOL-USD"))

    async def test_with_another_source_a_stored_price_still_wins_over_the_order_book(self):
        # This oracle is not started, so its source asks nobody.
        oracle = RateOracle(source=CoinbaseAdvancedTradeRateSource(), quote_token="USD")
        oracle.set_price("BTC-USD", Decimal("61000"))
        connector = MockPaperExchange()
        oracle.register_connector(connector)
        for has_a_price in (True, False):
            with self.subTest(has_a_price=has_a_price):
                if has_a_price:
                    set_book(connector, "BTC-USD", 60000)
                    set_book(connector, "ETH-USD", 3000)
                else:
                    connector.new_empty_order_book("BTC-USD")
                    connector.new_empty_order_book("ETH-USD")
                self.assertEqual(Decimal("61000"), oracle.get_pair_rate("BTC-USD"))
                self.assertEqual(Decimal("1") / Decimal("61000"), oracle.get_pair_rate("USD-BTC"))
                # Without a stored price in USD the book comes before the USDT market, which stands in for an empty book.
                oracle.set_price("ETH-USDT", Decimal("3100"))
                self.assertEqual(Decimal("3000" if has_a_price else "3100"), oracle.get_pair_rate("ETH-USD"))

    async def test_with_another_source_no_order_book_is_read_when_a_price_is_stored(self):
        oracle = RateOracle(source=CoinbaseAdvancedTradeRateSource(), quote_token="USD")
        oracle.set_price("BTC-USD", Decimal("61000"))
        connector = CountingPaperExchange()
        set_book(connector, "BTC-USD", 60000)
        set_book(connector, "ETH-USD", 3000)
        oracle.register_connector(connector)
        connector.reads = 0
        self.assertEqual(Decimal("61000"), oracle.get_pair_rate("BTC-USD"))
        self.assertEqual(Decimal("1") / Decimal("61000"), oracle.get_pair_rate("USD-BTC"))
        self.assertEqual(0, connector.reads)
        self.assertEqual(Decimal("3000"), oracle.get_pair_rate("ETH-USD"))  # nothing stored, so the book is read
        self.assertEqual(1, connector.reads)
