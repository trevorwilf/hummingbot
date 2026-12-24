"""
hbstrat_fix Phase 8 tests — arbitrage_controller (external-price).

Covers:
- CLA-2b-002 / CLA-307 / CLA-407: gas_conversion_price gets the GEN-12 finite/>0 guard and
  creation is skipped while it is unavailable; gas-token discovery completes BEFORE rate
  sources are registered; the registered gas rate pair is the one actually queried
  (base-gas, not gas-quote).
- CLA-007: min_profitability / delay_between_executors / max_executors_imbalance validators
  (validators only — the "~2x capital" framing was rejected).

Expected values are derived from the findings/spec, never from running the implementation.
"""
import asyncio
from decimal import Decimal
from test.isolated_asyncio_wrapper_test_case import IsolatedAsyncioWrapperTestCase
from unittest.mock import AsyncMock, MagicMock, patch

from pydantic import ValidationError

from controllers.generic.arbitrage_controller import ArbitrageController, ArbitrageControllerConfig
from hummingbot.data_feed.market_data_provider import MarketDataProvider
from hummingbot.strategy_v2.executors.data_types import ConnectorPair
from hummingbot.strategy_v2.models.executor_actions import CreateExecutorAction


class ArbitrageTestBase(IsolatedAsyncioWrapperTestCase):

    CEX_PAIR = ConnectorPair(connector_name="binance", trading_pair="ETH-USDT")
    AMM_PAIR = ConnectorPair(connector_name="amm_dex", trading_pair="ETH-USDC")

    @staticmethod
    def _amm_patch():
        return patch.object(ConnectorPair, "is_amm_connector",
                            new=lambda self: self.connector_name == "amm_dex")

    def _make_controller(self, exchange_pair_2=None):
        config = ArbitrageControllerConfig(
            id="test-arb-p8",
            total_amount_quote=Decimal("100"),
            exchange_pair_1=self.CEX_PAIR,
            exchange_pair_2=exchange_pair_2 or self.AMM_PAIR,
            rate_connector="binance",
        )
        self.market_data_provider = MagicMock(spec=MarketDataProvider)
        self.market_data_provider.time = MagicMock(return_value=1000.0)
        # Construct with is_amm False so __init__ does not touch the gateway;
        # gas-token cache is seeded explicitly per test.
        with patch.object(ConnectorPair, "is_amm_connector", return_value=False):
            controller = ArbitrageController(
                config=config,
                market_data_provider=self.market_data_provider,
                actions_queue=AsyncMock(spec=asyncio.Queue),
            )
        return controller

    def _create_action(self, controller, buying, selling, rates, quantized=Decimal("1")):
        self.market_data_provider.get_rate = MagicMock(side_effect=lambda pair: rates.get(pair))
        self.market_data_provider.quantize_order_amount = MagicMock(return_value=quantized)
        with self._amm_patch():
            return controller.create_arbitrage_executor_action(buying, selling)


class TestArbitrageGasGuard(ArbitrageTestBase):
    """CLA-2b-002 / CLA-307 — gas_conversion_price gets the GEN-12 guard."""

    def test_missing_gas_token_skips_creation(self):
        # Would-have-caught: with the gas token undiscovered, old code shipped
        # gas_conversion_price=None into the executor, which divides by it and wedges.
        controller = self._make_controller()
        action = self._create_action(controller, self.AMM_PAIR, self.CEX_PAIR,
                                     rates={"ETH-USDT": Decimal("100")})
        self.assertIsNone(action)

    def test_nan_gas_rate_skips_creation(self):
        controller = self._make_controller()
        controller._gas_token_cache["amm_dex"] = "SOL"
        action = self._create_action(controller, self.AMM_PAIR, self.CEX_PAIR,
                                     rates={"ETH-SOL": Decimal("NaN"),
                                            "ETH-USDT": Decimal("100")})
        self.assertIsNone(action)

    def test_zero_and_none_gas_rate_skip_creation(self):
        controller = self._make_controller()
        controller._gas_token_cache["amm_dex"] = "SOL"
        for gas_rate in (Decimal("0"), None):
            action = self._create_action(controller, self.AMM_PAIR, self.CEX_PAIR,
                                         rates={"ETH-SOL": gas_rate,
                                                "ETH-USDT": Decimal("100")})
            self.assertIsNone(action)

    def test_negative_gas_rate_skips_creation(self):
        # CDX-R01: the guard is finite-AND-POSITIVE, not merely nonzero. A finite
        # negative divisor would flip the AMM gas cost into a negative transaction
        # cost and overstate profitability, so Decimal("-1") must also skip.
        controller = self._make_controller()
        controller._gas_token_cache["amm_dex"] = "SOL"
        action = self._create_action(controller, self.AMM_PAIR, self.CEX_PAIR,
                                     rates={"ETH-SOL": Decimal("-1"),
                                            "ETH-USDT": Decimal("100")})
        self.assertIsNone(action)

    def test_infinite_gas_rate_skips_creation(self):
        # CDX-R01: positive infinity is > 0 yet non-finite — pins the full
        # finite-and-positive contract from the other side.
        controller = self._make_controller()
        controller._gas_token_cache["amm_dex"] = "SOL"
        action = self._create_action(controller, self.AMM_PAIR, self.CEX_PAIR,
                                     rates={"ETH-SOL": Decimal("Infinity"),
                                            "ETH-USDT": Decimal("100")})
        self.assertIsNone(action)

    def test_selling_side_amm_gas_rate_also_guarded(self):
        controller = self._make_controller()
        controller._gas_token_cache["amm_dex"] = "SOL"
        action = self._create_action(controller, self.CEX_PAIR, self.AMM_PAIR,
                                     rates={"ETH-SOL": Decimal("NaN"),
                                            "ETH-USDT": Decimal("100")})
        self.assertIsNone(action)

    def test_valid_gas_rate_passed_to_executor(self):
        controller = self._make_controller()
        controller._gas_token_cache["amm_dex"] = "SOL"
        action = self._create_action(controller, self.AMM_PAIR, self.CEX_PAIR,
                                     rates={"ETH-SOL": Decimal("20"),
                                            "ETH-USDT": Decimal("100")})
        self.assertIsInstance(action, CreateExecutorAction)
        self.assertEqual(Decimal("20"), action.executor_config.gas_conversion_price)

    def test_gas_token_equal_to_base_uses_unit_rate(self):
        # The executor divides a gas cost denominated in the gas token by a BASE-GAS
        # rate; when the base IS the gas token the rate is exactly 1 and must not
        # depend on the oracle answering a degenerate "SOL-SOL" query.
        amm_sol = ConnectorPair(connector_name="amm_dex", trading_pair="SOL-USDC")
        cex_sol = ConnectorPair(connector_name="binance", trading_pair="SOL-USDT")
        controller = self._make_controller(exchange_pair_2=amm_sol)
        controller.base_asset = "SOL"
        controller._gas_token_cache["amm_dex"] = "SOL"
        action = self._create_action(controller, amm_sol, cex_sol,
                                     rates={"SOL-USDT": Decimal("100")})
        self.assertIsInstance(action, CreateExecutorAction)
        self.assertEqual(Decimal("1"), action.executor_config.gas_conversion_price)

    def test_cex_only_setup_needs_no_gas_price(self):
        # Regression guard: gas_conversion_price=None stays legitimate with no AMM leg.
        cex_2 = ConnectorPair(connector_name="kraken", trading_pair="ETH-USDT")
        controller = self._make_controller(exchange_pair_2=cex_2)
        action = self._create_action(controller, self.CEX_PAIR, cex_2,
                                     rates={"ETH-USDT": Decimal("100")})
        self.assertIsInstance(action, CreateExecutorAction)
        self.assertIsNone(action.executor_config.gas_conversion_price)


class TestArbitrageGasRegistration(ArbitrageTestBase):
    """CLA-407 / CLA-307 — register the queried pair, after discovery completes."""

    def test_registered_gas_pair_matches_queried_pair(self):
        # Would-have-caught: old code registered gas-quote ("SOL-USDC") while the
        # create path queries base-gas ("ETH-SOL") — the queried pair was never fed.
        controller = self._make_controller()
        controller._gas_token_cache["amm_dex"] = "SOL"
        self.market_data_provider.initialize_rate_sources.reset_mock()
        with self._amm_patch():
            controller.initialize_rate_sources()
        registered = self.market_data_provider.initialize_rate_sources.call_args[0][0]
        registered_pairs = [cp.trading_pair for cp in registered]
        self.assertIn("ETH-SOL", registered_pairs)
        self.assertNotIn("SOL-USDC", registered_pairs)

    def test_gas_pair_not_registered_when_gas_token_is_base(self):
        amm_sol = ConnectorPair(connector_name="amm_dex", trading_pair="SOL-USDC")
        controller = self._make_controller(exchange_pair_2=amm_sol)
        controller._gas_token_cache["amm_dex"] = "SOL"
        self.market_data_provider.initialize_rate_sources.reset_mock()
        with self._amm_patch():
            controller.initialize_rate_sources()
        registered = self.market_data_provider.initialize_rate_sources.call_args[0][0]
        self.assertNotIn("SOL-SOL", [cp.trading_pair for cp in registered])

    async def test_rate_sources_registered_after_gas_discovery(self):
        # Would-have-caught CLA-307: with a running loop, old __init__ fired the gas
        # fetch as a task and called initialize_rate_sources() immediately — the cache
        # was still empty, so the gas rate pair was silently never registered.
        config = ArbitrageControllerConfig(
            id="test-arb-race",
            total_amount_quote=Decimal("100"),
            exchange_pair_1=self.CEX_PAIR,
            exchange_pair_2=self.AMM_PAIR,
            rate_connector="binance",
        )
        market_data_provider = MagicMock(spec=MarketDataProvider)
        market_data_provider.time = MagicMock(return_value=1000.0)
        gateway = MagicMock()
        gateway.get_connector_chain_network = AsyncMock(
            return_value=("solana", "mainnet-beta", None))
        gateway.get_native_currency_symbol = AsyncMock(return_value="SOL")
        with self._amm_patch(), \
                patch("controllers.generic.arbitrage_controller.GatewayHttpClient") as gw_cls:
            gw_cls.get_instance.return_value = gateway
            controller = ArbitrageController(
                config=config,
                market_data_provider=market_data_provider,
                actions_queue=AsyncMock(spec=asyncio.Queue),
            )
            for _ in range(10):
                await asyncio.sleep(0)
        market_data_provider.initialize_rate_sources.assert_called()
        registered = market_data_provider.initialize_rate_sources.call_args[0][0]
        self.assertIn("ETH-SOL", [cp.trading_pair for cp in registered])
        self.assertEqual("SOL", controller.get_gas_token("amm_dex"))


class TestArbitrageConfigValidation(IsolatedAsyncioWrapperTestCase):
    """CLA-007 — validators only (the "~2x capital" framing was rejected)."""

    def _config_kwargs(self, **overrides):
        kwargs = dict(
            id="test-arb-cfg",
            total_amount_quote=Decimal("100"),
            exchange_pair_1=ConnectorPair(connector_name="binance", trading_pair="ETH-USDT"),
            exchange_pair_2=ConnectorPair(connector_name="kraken", trading_pair="ETH-USDT"),
        )
        kwargs.update(overrides)
        return kwargs

    def test_defaults_accepted(self):
        config = ArbitrageControllerConfig(**self._config_kwargs())
        self.assertEqual(Decimal("0.01"), config.min_profitability)
        self.assertEqual(1, config.max_executors_imbalance)

    def test_negative_min_profitability_rejected(self):
        # A negative floor authorizes guaranteed-loss round-trips.
        with self.assertRaises(ValidationError):
            ArbitrageControllerConfig(**self._config_kwargs(min_profitability=Decimal("-0.01")))

    def test_nan_min_profitability_rejected(self):
        with self.assertRaises(ValidationError):
            ArbitrageControllerConfig(**self._config_kwargs(min_profitability=Decimal("NaN")))

    def test_zero_min_profitability_allowed(self):
        # Boundary pin: zero (break-even floor) is permissive but not loss-authorizing.
        config = ArbitrageControllerConfig(**self._config_kwargs(min_profitability=Decimal("0")))
        self.assertEqual(Decimal("0"), config.min_profitability)

    def test_zero_max_executors_imbalance_rejected(self):
        # abs(imbalance) >= 0 is always true — 0 blocks all trading forever.
        with self.assertRaises(ValidationError):
            ArbitrageControllerConfig(**self._config_kwargs(max_executors_imbalance=0))

    def test_negative_delay_rejected(self):
        with self.assertRaises(ValidationError):
            ArbitrageControllerConfig(**self._config_kwargs(delay_between_executors=-1))
