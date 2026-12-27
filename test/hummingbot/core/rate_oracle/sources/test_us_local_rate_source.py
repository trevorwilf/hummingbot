"""us_local: a rate source that asks nobody. The oracle is ready at once, and every real rate comes from an order book of the bot."""
import asyncio
import contextlib
import socket
from decimal import Decimal
from test.isolated_asyncio_wrapper_test_case import IsolatedAsyncioWrapperTestCase
from unittest.mock import patch

import aiohttp

import hummingbot.core.rate_oracle.utils as rate_oracle_utils
from hummingbot.client.config.fee_overrides_config_map import fee_overrides_config_map
from hummingbot.client.settings import AllConnectorSettings
from hummingbot.connector.test_support.mock_paper_exchange import MockPaperExchange
from hummingbot.core.network_iterator import NetworkStatus
from hummingbot.core.rate_oracle.rate_oracle import RATE_ORACLE_SOURCES, RateOracle
from hummingbot.core.rate_oracle.sources.rate_source_base import RateSourceBase
from hummingbot.core.rate_oracle.sources.us_local_rate_source import UsLocalRateSource

ONLY_PRICE = {"USD-USD": Decimal("1")}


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
