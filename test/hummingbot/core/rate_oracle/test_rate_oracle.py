import asyncio
from copy import deepcopy
from decimal import Decimal
from test.isolated_asyncio_wrapper_test_case import IsolatedAsyncioWrapperTestCase
from typing import Dict, Optional
from unittest.mock import AsyncMock, MagicMock, patch

import hummingbot.core.rate_oracle.utils as rate_oracle_utils
from hummingbot.client.config.client_config_map import ClientConfigMap
from hummingbot.client.config.config_helpers import ClientConfigAdapter
from hummingbot.connector.exchange_base import ExchangeBase
from hummingbot.connector.utils import combine_to_hb_trading_pair
from hummingbot.core.data_type.common import PriceType
from hummingbot.core.rate_oracle.rate_oracle import RateOracle
from hummingbot.core.rate_oracle.sources.coin_gecko_rate_source import CoinGeckoRateSource
from hummingbot.core.rate_oracle.sources.nonkyc_rate_source import NonkycRateSource
from hummingbot.core.rate_oracle.sources.rate_source_base import RateSourceBase
from hummingbot.core.rate_oracle.utils import find_rate


class DummyRateSource(RateSourceBase):
    def __init__(self, price_dict: Dict[str, Decimal]):
        self._price_dict = price_dict

    @property
    def name(self):
        return "dummy_rate_source"

    async def get_prices(self, quote_token: Optional[str] = None) -> Dict[str, Decimal]:
        return deepcopy(self._price_dict)


class RateOracleTest(IsolatedAsyncioWrapperTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.target_token = "COINALPHA"
        cls.global_token = "HBOT"
        cls.trading_pair = combine_to_hb_trading_pair(base=cls.target_token, quote=cls.global_token)

    def setUp(self) -> None:
        super().setUp()
        if RateOracle._shared_instance is not None:
            RateOracle._shared_instance.stop()
        RateOracle._shared_instance = None

    async def asyncSetUp(self):
        await super().asyncSetUp()

    def tearDown(self) -> None:
        RateOracle._shared_instance = None

    def test_find_rate_from_source(self):
        expected_rate = Decimal("10")
        rate_oracle = RateOracle(source=DummyRateSource(price_dict={self.trading_pair: expected_rate}))

        rate = self.run_async_with_timeout(rate_oracle.rate_async(self.trading_pair))
        self.assertEqual(expected_rate, rate)

    def test_rate_oracle_network(self):
        expected_rate = Decimal("10")
        rate_oracle = RateOracle(source=DummyRateSource(price_dict={self.trading_pair: expected_rate}))

        rate_oracle.start()
        self.run_async_with_timeout(rate_oracle.get_ready())
        self.assertGreater(len(rate_oracle.prices), 0)
        rate = rate_oracle.get_pair_rate(self.trading_pair)
        self.assertEqual(expected_rate, rate)

        self.run_async_with_timeout(rate_oracle.stop_network())

        self.assertIsNone(rate_oracle._fetch_price_task)

    def test_find_rate(self):
        prices = {"HBOT-USDT": Decimal("100"), "AAVE-USDT": Decimal("50"), "USDT-GBP": Decimal("0.75")}
        rate = find_rate(prices, "HBOT-USDT")
        self.assertEqual(rate, Decimal("100"))
        rate = find_rate(prices, "ZBOT-USDT")
        self.assertEqual(rate, None)
        rate = find_rate(prices, "USDT-HBOT")
        self.assertEqual(rate, Decimal("0.01"))
        rate = find_rate(prices, "HBOT-AAVE")
        self.assertEqual(rate, Decimal("2"))
        rate = find_rate(prices, "AAVE-HBOT")
        self.assertEqual(rate, Decimal("0.5"))
        rate = find_rate(prices, "HBOT-GBP")
        self.assertEqual(rate, Decimal("75"))

    def test_find_rate_unwraps_usd_quote_to_usdt(self):
        # A USD-quoted lookup should resolve against the USDT market, including for
        # tokens that only have a single USDT pair (e.g. HYPE) with no bridge route.
        prices = {"HYPE-USDT": Decimal("60"), "SOL-USDT": Decimal("70")}
        self.assertEqual(find_rate(prices, "HYPE-USD"), Decimal("60"))
        self.assertEqual(find_rate(prices, "SOL-USD"), Decimal("70"))
        # USD and USDT are interchangeable, so converting between them is 1:1.
        self.assertEqual(find_rate(prices, "USD-USDT"), Decimal("1"))
        self.assertEqual(find_rate(prices, "USDT-USD"), Decimal("1"))

    def test_find_rate_usd_equivalence_is_a_fallback_not_an_override(self):
        # A real USD-quoted market is matched directly (before normalizing), so the
        # USDT-equivalence never collapses an actual USDT/USD price to 1:1 — the real
        # de-peg is preserved with or without USD configured as equivalent.
        self.assertEqual(find_rate({"USDT-USD": Decimal("0.999")}, "USDT-USD"), Decimal("0.999"))
        with patch.object(rate_oracle_utils, "USD_EQUIVALENT_TOKENS", []):
            self.assertEqual(find_rate({"USDT-USD": Decimal("0.999")}, "USDT-USD"), Decimal("0.999"))

        # The equivalence only provides a fallback when no USD market exists, and it is
        # gated by the configured list: removing USD leaves USD lookups with no route.
        prices = {"HYPE-USDT": Decimal("60")}
        with patch.object(rate_oracle_utils, "USD_EQUIVALENT_TOKENS", []):
            self.assertIsNone(find_rate(prices, "HYPE-USD"))
            self.assertIsNone(find_rate(prices, "USD-USDT"))
            self.assertIsNone(find_rate(prices, "USDT-USD"))

    def test_find_rate_skips_zero_prices(self):
        """Test that find_rate doesn't cause DivisionByZero when prices contain zero values."""
        # Test case 1: reverse pair has zero price - should skip division and return None
        prices_with_zero_reverse = {"SOL-FARTCOIN": Decimal("0")}
        rate = find_rate(prices_with_zero_reverse, "FARTCOIN-SOL")
        self.assertIsNone(rate)

        # Test case 2: common denominator pair has zero price - should skip that path
        prices_with_zero_common = {
            "HBOT-USDT": Decimal("100"),
            "GBP-USDT": Decimal("0")  # Zero price in common denominator
        }
        rate = find_rate(prices_with_zero_common, "HBOT-GBP")
        # Should return None since the only route involves dividing by zero
        self.assertIsNone(rate)

        # Test case 3: direct pair has zero price - a zero is not a rate, so there is none
        prices_with_zero_direct = {"FARTCOIN-SOL": Decimal("0")}
        rate = find_rate(prices_with_zero_direct, "FARTCOIN-SOL")
        self.assertIsNone(rate)

    def test_rate_oracle_single_instance_rate_source_reset_after_configuration_change(self):
        config_map = ClientConfigAdapter(ClientConfigMap())
        config_map.rate_oracle_source = "binance"
        rate_oracle = RateOracle.get_instance()
        config_map.rate_oracle_source = "coin_gecko"
        self.assertEqual(type(rate_oracle.source), CoinGeckoRateSource)

    def test_rate_oracle_single_instance_prices_reset_after_global_token_change(self):
        config_map = ClientConfigAdapter(ClientConfigMap())

        rate_oracle = RateOracle.get_instance()

        self.assertEqual(0, len(rate_oracle.prices))

        rate_oracle._prices = {"BTC-USD": Decimal("20000")}

        config_map.global_token.global_token_name = "EUR"

        self.assertEqual(0, len(rate_oracle.prices))

    @staticmethod
    def _make_connector(name: str, order_books: Dict[str, Decimal]) -> MagicMock:
        connector = MagicMock()
        connector.name = name
        connector.order_books = {pair: MagicMock() for pair in order_books}
        connector.get_price_by_type.side_effect = (
            lambda pair, price_type: order_books.get(pair) if price_type == PriceType.MidPrice else None
        )
        return connector

    def test_register_and_unregister_connector(self):
        rate_oracle = RateOracle(source=DummyRateSource(price_dict={}))
        connector = self._make_connector("binance", {"HBOT-USDT": Decimal("2")})

        rate_oracle.register_connector(connector)
        self.assertIn("binance", rate_oracle._connectors)

        rate_oracle.unregister_connector("binance")
        self.assertNotIn("binance", rate_oracle._connectors)

    def test_get_pair_rate_falls_back_to_connector_order_book(self):
        rate_oracle = RateOracle(source=DummyRateSource(price_dict={}))
        connector = self._make_connector("binance", {"HBOT-USDT": Decimal("10.5")})
        rate_oracle.register_connector(connector)

        self.assertEqual(Decimal("10.5"), rate_oracle.get_pair_rate("HBOT-USDT"))

    def test_get_pair_rate_connector_reverse_pair(self):
        rate_oracle = RateOracle(source=DummyRateSource(price_dict={}))
        connector = self._make_connector("binance", {"USDT-HBOT": Decimal("0.1")})
        rate_oracle.register_connector(connector)

        self.assertEqual(Decimal("1") / Decimal("0.1"), rate_oracle.get_pair_rate("HBOT-USDT"))

    def test_get_pair_rate_prefers_configured_source_over_connector(self):
        rate_oracle = RateOracle(source=DummyRateSource(price_dict={}))
        rate_oracle._prices = {"HBOT-USDT": Decimal("100")}
        connector = self._make_connector("binance", {"HBOT-USDT": Decimal("10")})
        rate_oracle.register_connector(connector)

        self.assertEqual(Decimal("100"), rate_oracle.get_pair_rate("HBOT-USDT"))

    def test_get_pair_rate_reverse_on_source_after_connector_miss(self):
        rate_oracle = RateOracle(source=DummyRateSource(price_dict={}))
        rate_oracle._prices = {"USDT-HBOT": Decimal("0.5")}
        connector = self._make_connector("binance", {"FOO-BAR": Decimal("1")})
        rate_oracle.register_connector(connector)

        self.assertEqual(Decimal("2"), rate_oracle.get_pair_rate("HBOT-USDT"))

    def test_get_pair_rate_returns_none_when_no_route(self):
        rate_oracle = RateOracle(source=DummyRateSource(price_dict={}))
        self.assertIsNone(rate_oracle.get_pair_rate("HBOT-USDT"))

    def test_get_pair_rate_connector_iteration_is_deterministic(self):
        rate_oracle = RateOracle(source=DummyRateSource(price_dict={}))
        connector_b = self._make_connector("b_connector", {"HBOT-USDT": Decimal("2")})
        connector_a = self._make_connector("a_connector", {"HBOT-USDT": Decimal("1")})
        rate_oracle.register_connector(connector_b)
        rate_oracle.register_connector(connector_a)

        self.assertEqual(Decimal("1"), rate_oracle.get_pair_rate("HBOT-USDT"))

    def test_get_pair_rate_uses_the_order_book_when_the_stored_price_is_unusable(self):
        for stored_price in ("0", "-1", "NaN", "Infinity"):
            with self.subTest(stored_price=stored_price):
                rate_oracle = RateOracle(source=DummyRateSource(price_dict={}))
                rate_oracle.set_price("HBOT-USDT", Decimal(stored_price))
                self.assertIsNone(rate_oracle.get_pair_rate("HBOT-USDT"))
                self.assertIsNone(rate_oracle.get_pair_rate("USDT-HBOT"))

                rate_oracle.register_connector(self._make_connector("binance", {"HBOT-USDT": Decimal("10.5")}))
                self.assertEqual(Decimal("10.5"), rate_oracle.get_pair_rate("HBOT-USDT"))

    def test_get_pair_rate_skips_an_order_book_without_a_usable_mid_price(self):
        # The mid price of an empty order book is NaN.
        for mid_price in ("NaN", "0", "Infinity"):
            with self.subTest(mid_price=mid_price):
                rate_oracle = RateOracle(source=DummyRateSource(price_dict={}))
                rate_oracle.register_connector(self._make_connector("a_connector", {"HBOT-USDT": Decimal(mid_price)}))
                self.assertIsNone(rate_oracle.get_pair_rate("HBOT-USDT"))
                self.assertIsNone(rate_oracle.get_pair_rate("USDT-HBOT"))

                rate_oracle.register_connector(self._make_connector("b_connector", {"HBOT-USDT": Decimal("2")}))
                self.assertEqual(Decimal("2"), rate_oracle.get_pair_rate("HBOT-USDT"))
                self.assertEqual(Decimal("0.5"), rate_oracle.get_pair_rate("USDT-HBOT"))

                rate_oracle.register_connector(self._make_connector(
                    "a_connector", {"HBOT-USDT": Decimal(mid_price), "USDT-HBOT": Decimal("0.1")}))
                self.assertEqual(Decimal("10"), rate_oracle.get_pair_rate("HBOT-USDT"))

    def test_get_pair_rate_goes_on_after_a_mid_price_that_cannot_be_read(self):
        # The mid price is rounded by the trading rule of the pair, and a connector can have the book without the rule.
        rate_oracle = RateOracle(source=DummyRateSource(price_dict={}))
        failing = self._make_connector("a_connector", {"HBOT-USDT": Decimal("1"), "USDT-HBOT": Decimal("1")})
        failing.get_price_by_type.side_effect = KeyError("HBOT-USDT")
        rate_oracle.register_connector(failing)
        self.assertIsNone(rate_oracle.get_pair_rate("HBOT-USDT"))

        rate_oracle.register_connector(self._make_connector("b_connector", {"HBOT-USDT": Decimal("2")}))
        self.assertEqual(Decimal("2"), rate_oracle.get_pair_rate("HBOT-USDT"))

        # The reverse book of the first connector can be read and comes before the second connector.
        failing.get_price_by_type.side_effect = lambda pair, price_type: {"USDT-HBOT": Decimal("0.1")}[pair]
        self.assertEqual(Decimal("10"), rate_oracle.get_pair_rate("HBOT-USDT"))

    def test_get_pair_rate_does_not_answer_with_an_inverted_rate_that_is_zero_or_too_large(self):
        for reverse_price in ("1E+1100000", "1E-1100000"):
            with self.subTest(reverse_price=reverse_price):
                rate_oracle = RateOracle(source=DummyRateSource(price_dict={}))
                rate_oracle.set_price("USDT-HBOT", Decimal(reverse_price))
                self.assertIsNone(rate_oracle.get_pair_rate("HBOT-USDT"))

                rate_oracle.register_connector(
                    self._make_connector("a_connector", {"USDT-HBOT": Decimal(reverse_price)}))
                self.assertIsNone(rate_oracle.get_pair_rate("HBOT-USDT"))

                rate_oracle.register_connector(self._make_connector("b_connector", {"HBOT-USDT": Decimal("2")}))
                self.assertEqual(Decimal("2"), rate_oracle.get_pair_rate("HBOT-USDT"))

    def test_get_pair_rate_goes_on_after_order_books_that_cannot_be_read(self):
        # The order_books property of the exchange base class raises NotImplementedError.
        rate_oracle = RateOracle(source=DummyRateSource(price_dict={}))
        rate_oracle.register_connector(ExchangeBase())
        self.assertIsNone(rate_oracle.get_pair_rate("HBOT-USDT"))

        rate_oracle.register_connector(self._make_connector("b_connector", {"HBOT-USDT": Decimal("2")}))
        self.assertEqual(["ExchangeBase", "b_connector"], sorted(rate_oracle._connectors))
        self.assertEqual(Decimal("2"), rate_oracle.get_pair_rate("HBOT-USDT"))

    def test_get_pair_rate_goes_on_after_a_reverse_bridge_that_cannot_be_inverted(self):
        # The reverse rate over BTC is 1E-1000000. That is a usable price, but its inverse is too large.
        tiny = Decimal("1E-500000")
        rate_oracle = RateOracle(source=DummyRateSource(price_dict={}))
        rate_oracle._prices = {"USDT-BTC": tiny, "BTC-HBOT": tiny}
        self.assertEqual(Decimal("1E-1000000"), find_rate(rate_oracle.prices, "USDT-HBOT"))
        self.assertIsNone(rate_oracle.get_pair_rate("HBOT-USDT"))

        rate_oracle._prices.update({"USDT-ETH": Decimal("2"), "ETH-HBOT": Decimal("4")})
        self.assertEqual(Decimal("0.125"), rate_oracle.get_pair_rate("HBOT-USDT"))

    def test_get_pair_rate_keeps_a_depeg_when_only_the_reverse_market_is_usable(self):
        for stored_price in ("0", "-1", "NaN", "Infinity"):
            with self.subTest(stored_price=stored_price):
                rate_oracle = RateOracle(source=DummyRateSource(price_dict={}))
                rate_oracle._prices = {"USDT-USD": Decimal(stored_price), "USD-USDT": Decimal("1.25")}
                self.assertEqual(Decimal("0.8"), rate_oracle.get_pair_rate("USDT-USD"))

    def test_get_pair_rate_asks_the_order_books_before_it_takes_usd_for_usdt(self):
        live_books = {
            "direct": {"USDT-USD": Decimal("0.8"), "HYPE-USD": Decimal("48")},
            "reverse": {"USD-USDT": Decimal("1.25"), "USD-HYPE": Decimal("1") / Decimal("48")},
        }
        for stored_price in (None, "0", "-1", "NaN", "Infinity"):
            for side, order_books in live_books.items():
                with self.subTest(stored_price=stored_price, side=side):
                    rate_oracle = RateOracle(source=DummyRateSource(price_dict={}))
                    rate_oracle.set_price("HYPE-USDT", Decimal("60"))
                    if stored_price is not None:
                        for pair in ("USDT-USD", "USD-USDT", "HYPE-USD", "USD-HYPE"):
                            rate_oracle.set_price(pair, Decimal(stored_price))
                    # Without a real USD price, the USDT market stands in for it.
                    self.assertEqual(Decimal("1"), rate_oracle.get_pair_rate("USDT-USD"))
                    self.assertEqual(Decimal("1"), rate_oracle.get_pair_rate("USD-USDT"))
                    self.assertEqual(Decimal("60"), rate_oracle.get_pair_rate("HYPE-USD"))

                    # An order book without a usable price changes nothing.
                    rate_oracle.register_connector(
                        self._make_connector("a_connector", {pair: Decimal("NaN") for pair in order_books}))
                    self.assertEqual(Decimal("1"), rate_oracle.get_pair_rate("USDT-USD"))
                    self.assertEqual(Decimal("60"), rate_oracle.get_pair_rate("HYPE-USD"))

                    rate_oracle.register_connector(self._make_connector("b_connector", order_books))
                    self.assertEqual(Decimal("0.8"), rate_oracle.get_pair_rate("USDT-USD"))
                    self.assertEqual(Decimal("1.25"), rate_oracle.get_pair_rate("USD-USDT"))
                    self.assertAlmostEqual(Decimal("48"), rate_oracle.get_pair_rate("HYPE-USD"), 20)

    def test_get_pair_rate_prefers_every_real_stored_route_over_the_order_books(self):
        stored_routes = {
            "direct USD market": ({"USDT-USD": Decimal("0.9")}, "USDT-USD", Decimal("0.9")),
            "reverse USD market": ({"USD-USDT": Decimal("1.25")}, "USDT-USD", Decimal("0.8")),
            "bridge": ({"HBOT-USDT": Decimal("100"), "USDT-GBP": Decimal("0.75")}, "HBOT-GBP", Decimal("75")),
        }
        for route, (prices, pair, expected_rate) in stored_routes.items():
            with self.subTest(route=route):
                rate_oracle = RateOracle(source=DummyRateSource(price_dict={}))
                rate_oracle._prices = prices
                rate_oracle.register_connector(self._make_connector("binance", {pair: Decimal("7")}))
                self.assertEqual(expected_rate, rate_oracle.get_pair_rate(pair))

    async def test_a_token_with_a_hyphen_and_no_stored_price_has_no_rate(self):
        # The balance command asks for the rate of every token in the wallet, whatever its symbol looks like.
        rate_oracle = RateOracle(
            source=DummyRateSource(price_dict={"HBOT-USDT": Decimal("10")}), quote_token="USDT")
        rate_oracle.register_connector(self._make_connector("binance", {"HBOT-USDT": Decimal("10.5")}))
        self.assertIsNone(await rate_oracle.get_rate("HBOT-X"))
        self.assertIsNone(await rate_oracle.rate_async("HBOT-X-USDT"))
        self.assertIsNone(await rate_oracle.stored_or_live_rate("HBOT-X-USDT"))
        self.assertIsNone(rate_oracle.get_pair_rate("HBOT-X-USDT"))

        rate_oracle.set_price("HBOT-X-USDT", Decimal("7"))
        self.assertEqual(Decimal("7"), rate_oracle.get_pair_rate("HBOT-X-USDT"))

    async def test_the_async_lookups_answer_none_for_an_unusable_price(self):
        for price in ("0", "-1", "NaN", "Infinity"):
            with self.subTest(price=price):
                rate_oracle = RateOracle(
                    source=DummyRateSource(price_dict={"HBOT-USDT": Decimal(price)}), quote_token="USDT")
                self.assertIsNone(await rate_oracle.rate_async("HBOT-USDT"))
                self.assertIsNone(await rate_oracle.get_rate("HBOT"))
                # Without stored prices the source is asked, with them it is not.
                self.assertIsNone(await rate_oracle.stored_or_live_rate("HBOT-USDT"))
                rate_oracle.set_price("HBOT-USDT", Decimal(price))
                self.assertIsNone(await rate_oracle.stored_or_live_rate("HBOT-USDT"))

    async def test_a_failed_fetch_keeps_the_stored_prices_and_invents_none(self):
        source = DummyRateSource(price_dict={})
        source.get_prices = AsyncMock(side_effect=IOError("the source is down"))
        rate_oracle = RateOracle(source=source)
        rate_oracle.set_price("HBOT-USDT", Decimal("10"))

        with patch.object(RateOracle, "logger") as logger_mock, \
                patch("hummingbot.core.rate_oracle.rate_oracle.asyncio.sleep", side_effect=asyncio.CancelledError):
            with self.assertRaises(asyncio.CancelledError):
                await rate_oracle._fetch_price_loop()

        source.get_prices.assert_awaited_once()
        logger_mock.return_value.network.assert_called_once()
        self.assertEqual({"HBOT-USDT": Decimal("10")}, rate_oracle.prices)
        self.assertEqual(Decimal("10"), rate_oracle.get_pair_rate("HBOT-USDT"))
        self.assertIsNone(rate_oracle.get_pair_rate("AAVE-USDT"))

    async def test_the_async_lookups_answer_none_when_the_source_raises(self):
        source = DummyRateSource(price_dict={})
        source.get_prices = AsyncMock(side_effect=IOError("the source is down"))
        rate_oracle = RateOracle(source=source, quote_token="USDT")
        lookups = {
            "rate_async": lambda: rate_oracle.rate_async("HBOT-USDT"),
            "get_rate": lambda: rate_oracle.get_rate("HBOT"),
            "stored_or_live_rate": lambda: rate_oracle.stored_or_live_rate("HBOT-USDT"),
        }
        for name, lookup in lookups.items():
            with self.subTest(lookup=name):
                source.get_prices.side_effect = IOError("the source is down")
                with self.assertLogs(RateOracle.logger(), level="WARNING") as logs:
                    self.assertIsNone(await lookup())
                self.assertIn("the source is down", logs.output[0])

                source.get_prices.side_effect = asyncio.CancelledError
                with self.assertRaises(asyncio.CancelledError):
                    await lookup()

    async def test_a_failed_nonkyc_fetch_gives_no_rate(self):
        # The NonKYC source logs the error and delivers no prices.
        NonkycRateSource.get_prices.cache_clear()
        self.addCleanup(NonkycRateSource.get_prices.cache_clear)
        source = NonkycRateSource()
        source._exchange = MagicMock()
        source._exchange.get_all_pairs_prices = AsyncMock(side_effect=IOError("the exchange is down"))
        rate_oracle = RateOracle(source=source, quote_token="USDT")

        with patch.object(NonkycRateSource, "logger") as logger_mock:
            self.assertIsNone(await rate_oracle.rate_async("SAL-USDT"))
            self.assertIsNone(await rate_oracle.get_rate("SAL"))
            self.assertIsNone(await rate_oracle.stored_or_live_rate("SAL-USDT"))

        logger_mock.return_value.exception.assert_called_once()
