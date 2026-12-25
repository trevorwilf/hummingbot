"""Arbitrage keeps an order that the exchange calls filled until it knows the trades of it.

An exchange can confirm that an order has filled before it reports the trades. The tracker waits a few seconds for them
and then goes on without them. The order had filled nothing then, as far as the executor could see: it could end as
FAILED with a purchase nobody recorded, or as COMPLETED without the amounts and the fees.

The executor has two real order trackers and real events, only the exchanges are missing. Each fill costs 0.04 USDT.
"""
from decimal import Decimal
from test.hummingbot.strategy_v2.executors.order_executor.test_terminal_exposure import MANY_POLLS
from test.hummingbot.strategy_v2.executors.test_retry_limit_and_fills import TwoMarketsTestCase
from test.hummingbot.strategy_v2.executors.test_seeded_and_stored_positions import OtherExecutorsAccountingTestCase
from unittest.mock import AsyncMock, patch

from hummingbot.connector.gateway.gateway_base import GatewayBase
from hummingbot.core.data_type.common import TradeType
from hummingbot.core.data_type.in_flight_order import OrderState
from hummingbot.strategy_v2.executors.arbitrage_executor.arbitrage_executor import ArbitrageExecutor
from hummingbot.strategy_v2.executors.arbitrage_executor.data_types import ArbitrageExecutorConfig
from hummingbot.strategy_v2.executors.executor_orchestrator import ExecutorOrchestrator
from hummingbot.strategy_v2.models.executors import CloseType


class TestConfirmedFills(TwoMarketsTestCase):
    """Buys 1 ETH on Binance and sells it on KuCoin. Two retries are allowed."""

    async def an_arbitrage(self) -> ArbitrageExecutor:
        for _, tracker, _ in self.markets.values():
            tracker.TRADE_FILLS_WAIT_TIMEOUT = 0.01
        executor = self.running(ArbitrageExecutor(self.strategy, ArbitrageExecutorConfig(
            id="test-arbitrage", timestamp=1000.0, order_amount=Decimal("1"), min_profitability=Decimal("0.01"),
            **self.pairs), update_interval=0, max_retries=2))
        await executor.execute_arbitrage()
        self.assertEqual(["OID-BUY-1", "OID-SELL-2"], list(self.placed))
        return executor

    async def confirm(self, exchange, order_id):
        """The exchange calls the order filled, and reports no trade."""
        self.at(exchange)
        await self.open(order_id)
        await self.update(order_id, OrderState.FILLED)

    async def a_purchase_without_a_sale(self) -> ArbitrageExecutor:
        """The purchase is confirmed, and every sale is rejected."""
        executor = await self.an_arbitrage()
        await self.confirm("binance", "OID-BUY-1")
        self.at("kucoin")
        for order_id in ("OID-SELL-2", "OID-SELL-3", "OID-SELL-4"):
            await self.reject(order_id)
        await self.poll(executor, MANY_POLLS)
        self.assertEqual(["OID-BUY-1", "OID-SELL-2", "OID-SELL-3", "OID-SELL-4"], list(self.placed))
        self.assert_is_waiting(executor)
        self.assertIsNone(executor.close_type)
        self.at("binance")
        return executor

    async def assert_has_the_purchase(self, executor):
        await self.poll(executor, 3)
        self.assert_is_waiting(executor)
        self.assertEqual(Decimal("1"), executor._executed_amount(*executor._legs[0]))
        self.assertEqual(Decimal("0.04"), executor.cum_fees_quote)

    async def test_a_confirmed_purchase_is_not_a_failure(self):
        executor = await self.a_purchase_without_a_sale()
        self.fill("OID-BUY-1", "1")
        await self.assert_has_the_purchase(executor)

    async def test_a_confirmed_purchase_whose_trade_only_an_event_reports(self):
        """The tracker does not have the order any more by then."""
        executor = await self.a_purchase_without_a_sale()
        self.tracker._cached_orders.clear()
        await self.poll(executor, 3)
        self.assert_is_waiting(executor)
        self.fill_from_history("OID-BUY-1", Decimal("1"))
        await self.assert_has_the_purchase(executor)

    async def test_the_final_record_has_the_trades_of_both_legs(self):
        executor = await self.an_arbitrage()
        await self.confirm("binance", "OID-BUY-1")
        await self.confirm("kucoin", "OID-SELL-2")
        await self.poll(executor, 3)
        self.assert_is_waiting(executor)
        self.fill("OID-SELL-2", "0.4")
        self.at("binance")
        self.fill("OID-BUY-1", "1")
        await self.poll(executor, 3)
        self.assert_is_waiting(executor)

        self.at("kucoin")
        self.fill("OID-SELL-2", "0.6", trade="LATE")
        await self.poll(executor)

        self.assert_ended(executor, CloseType.COMPLETED)
        self.assertEqual((Decimal("0.12"), Decimal("-0.12")), (executor.cum_fees_quote, executor.net_pnl_quote))

    async def test_a_swap_that_moves_a_little_less_completes_its_leg(self):
        """A swap through Gateway is one trade, so nothing more of it will be reported."""
        self.connect(GatewayBase)
        self.connector.trading_rules = {}
        self.markets["kucoin"] = (self.connector, self.tracker, self.events)
        self.strategy.connectors = {name: connector for name, (connector, _, _) in self.markets.items()}
        executor = await self.an_arbitrage()
        self.at("binance")
        await self.complete("OID-BUY-1")
        await self.confirm("kucoin", "OID-SELL-2")
        await self.poll(executor, 3)
        self.assert_is_waiting(executor)

        self.fill("OID-SELL-2", "0.998")
        await self.poll(executor)

        self.assert_ended(executor, CloseType.COMPLETED)
        self.assertEqual(Decimal("0.08"), executor.cum_fees_quote)


class TestPositionOfAConfirmedPurchase(OtherExecutorsAccountingTestCase):
    async def test_is_saved_when_the_bot_stops(self):
        """The executor had ended as FAILED before the trade was reported, so no position had it."""
        executor = await self.an_arbitrage()
        self.at("binance")
        self.tracker.TRADE_FILLS_WAIT_TIMEOUT = 0.01
        await self.update("OID-BUY-1", OrderState.FILLED)
        self.at("kucoin")
        await self.update("OID-SELL-2", OrderState.FAILED)
        for order_id in ("OID-SELL-3", "OID-SELL-4"):
            await self.reject(order_id)
        await self.poll(executor, 3)
        self.at("binance")
        self.fill("OID-BUY-1", "1")

        with patch("hummingbot.strategy_v2.executors.executor_orchestrator.asyncio.sleep", new=AsyncMock()):
            await self.orchestrator.stop()
        self.orchestrator = ExecutorOrchestrator(strategy=self.strategy)

        self.assert_positions(("binance", TradeType.BUY, "1"))
        self.assert_counted(volume="100", fees="0.04", profit="-0.04")
