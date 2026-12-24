import asyncio
import time
import unittest
from decimal import Decimal
from unittest.mock import MagicMock, PropertyMock, patch

from hummingbot.connector.exchange_py_base import ExchangePyBase
from hummingbot.connector.markets_recorder import MarketsRecorder
from hummingbot.connector.trading_rule import TradingRule
from hummingbot.core.data_type.common import TradeType
from hummingbot.data_feed.market_data_provider import MarketDataProvider
from hummingbot.model.position import Position
from hummingbot.strategy.strategy_v2_base import StrategyV2Base
from hummingbot.strategy_v2.executors.arbitrage_executor.arbitrage_executor import ArbitrageExecutor
from hummingbot.strategy_v2.executors.arbitrage_executor.data_types import ArbitrageExecutorConfig
from hummingbot.strategy_v2.executors.data_types import ConnectorPair
from hummingbot.strategy_v2.executors.dca_executor.data_types import DCAExecutorConfig
from hummingbot.strategy_v2.executors.dca_executor.dca_executor import DCAExecutor
from hummingbot.strategy_v2.executors.executor_orchestrator import ExecutorOrchestrator, PositionHold
from hummingbot.strategy_v2.executors.grid_executor.data_types import GridExecutorConfig
from hummingbot.strategy_v2.executors.grid_executor.grid_executor import GridExecutor
from hummingbot.strategy_v2.executors.lp_executor.data_types import LPExecutorConfig
from hummingbot.strategy_v2.executors.lp_executor.lp_executor import LPExecutor
from hummingbot.strategy_v2.executors.position_executor.data_types import PositionExecutorConfig, TripleBarrierConfig
from hummingbot.strategy_v2.executors.position_executor.position_executor import PositionExecutor
from hummingbot.strategy_v2.executors.twap_executor.data_types import TWAPExecutorConfig
from hummingbot.strategy_v2.executors.twap_executor.twap_executor import TWAPExecutor
from hummingbot.strategy_v2.models.base import RunnableStatus
from hummingbot.strategy_v2.models.executor_actions import CreateExecutorAction, StopExecutorAction, StoreExecutorAction
from hummingbot.strategy_v2.models.executors import CloseType
from hummingbot.strategy_v2.models.executors_info import ExecutorInfo, PerformanceReport


class TestExecutorOrchestrator(unittest.TestCase):

    @patch.object(MarketsRecorder, "get_instance")
    def setUp(self, markets_recorder: MagicMock):
        markets_recorder.return_value = MagicMock(spec=MarketsRecorder)
        markets_recorder.get_all_executors = MagicMock(return_value=[])
        markets_recorder.get_all_positions = MagicMock(return_value=[])
        markets_recorder.store_or_update_executor = MagicMock(return_value=None)
        markets_recorder.update_or_store_position = MagicMock(return_value=None)
        self.mock_strategy = self.create_mock_strategy()
        self.orchestrator = ExecutorOrchestrator(strategy=self.mock_strategy)

    @staticmethod
    def create_mock_strategy():
        market = MagicMock()
        market_info = MagicMock()
        market_info.market = market

        strategy = MagicMock(spec=StrategyV2Base)
        type(strategy).market_info = PropertyMock(return_value=market_info)
        type(strategy).trading_pair = PropertyMock(return_value="ETH-USDT")
        connector = MagicMock(spec=ExchangePyBase)
        type(connector).trading_rules = PropertyMock(return_value={"ETH-USDT": TradingRule(trading_pair="ETH-USDT")})
        strategy.connectors = {
            "binance": connector,
        }
        strategy.market_data_provider = MagicMock(spec=MarketDataProvider)
        strategy.market_data_provider.get_price_by_type = MagicMock(return_value=Decimal(230))
        # Add the controllers attribute that ExecutorOrchestrator now checks for
        strategy.controllers = {}
        # Add the markets attribute that ExecutorOrchestrator now checks for
        strategy.markets = {"binance": {"ETH-USDT", "BTC-USDT"}}
        return strategy

    @patch.object(PositionExecutor, "start")
    @patch.object(DCAExecutor, "start")
    @patch.object(ArbitrageExecutor, "start")
    @patch.object(TWAPExecutor, "start")
    @patch.object(GridExecutor, "start")
    @patch.object(GridExecutor, "_generate_grid_levels")
    @patch.object(MarketsRecorder, "get_instance")
    def test_execute_actions_create_executor(self, markets_recorder_mock, grid_start_mock: MagicMock,
                                             generate_grid_levels_mock: MagicMock,
                                             arbitrage_start_mock: MagicMock, dca_start_mock: MagicMock,
                                             position_start_mock: MagicMock, twap_start_mock: MagicMock):
        markets_recorder_mock.return_value = MagicMock(spec=MarketsRecorder)
        markets_recorder_mock.store_or_update_executor = MagicMock(return_value=None)
        position_executor_config = PositionExecutorConfig(
            timestamp=1234, connector_name="binance",
            trading_pair="ETH-USDT", side=TradeType.BUY, entry_price=Decimal(100), amount=Decimal(10))
        arbitrage_executor_config = ArbitrageExecutorConfig(
            timestamp=1234, order_amount=Decimal(10), min_profitability=Decimal(0.01),
            buying_market=ConnectorPair(connector_name="binance", trading_pair="ETH-USDT"),
            selling_market=ConnectorPair(connector_name="coinbase", trading_pair="ETH-USDT"),
        )
        dca_executor_config = DCAExecutorConfig(
            timestamp=1234, connector_name="binance", trading_pair="ETH-USDT",
            side=TradeType.BUY, amounts_quote=[Decimal(10)], prices=[Decimal(100)],)
        twap_executor_config = TWAPExecutorConfig(
            timestamp=1234, connector_name="binance", trading_pair="ETH-USDT",
            side=TradeType.BUY, total_amount_quote=Decimal(100), total_duration=10, order_interval=5,
        )
        grid_executor_config = GridExecutorConfig(
            timestamp=1234, connector_name="binance", trading_pair="ETH-USDT",
            side=TradeType.BUY, total_amount_quote=Decimal(100), start_price=Decimal(100),
            end_price=Decimal(200), limit_price=Decimal(90),
            triple_barrier_config=TripleBarrierConfig(take_profit=Decimal(0.01), stop_loss=Decimal(0.2))
        )
        actions = [
            CreateExecutorAction(executor_config=position_executor_config, controller_id="test"),
            CreateExecutorAction(executor_config=arbitrage_executor_config, controller_id="test"),
            CreateExecutorAction(executor_config=dca_executor_config, controller_id="test"),
            CreateExecutorAction(executor_config=twap_executor_config, controller_id="test"),
            CreateExecutorAction(executor_config=grid_executor_config, controller_id="test"),
        ]
        self.orchestrator.execute_actions(actions)
        self.assertEqual(len(self.orchestrator.active_executors["test"]), 5)

    def test_execute_actions_store_executor_active(self):
        position_executor = MagicMock(spec=PositionExecutor)
        position_executor.is_active = True
        config_mock = MagicMock(PositionExecutorConfig)
        config_mock.id = "test"
        config_mock.controller_id = "test"
        position_executor.config = config_mock
        self.orchestrator.cached_performance["test"] = PerformanceReport()
        self.orchestrator.active_executors["test"] = [position_executor]
        actions = [StoreExecutorAction(executor_id="test", controller_id="test")]
        self.orchestrator.execute_actions(actions)
        self.assertEqual(len(self.orchestrator.active_executors["test"]), 1)

    @patch.object(MarketsRecorder, "get_instance")
    def test_execute_actions_store_executor_inactive(self, markets_recorder_mock):
        markets_recorder_mock.return_value = MagicMock(spec=MarketsRecorder)
        markets_recorder_mock.store_or_update_executor = MagicMock(return_value=None)
        position_executor = MagicMock(spec=PositionExecutor)
        position_executor.is_active = False
        config_mock = MagicMock(PositionExecutorConfig)
        config_mock.id = "test"
        config_mock.controller_id = "test"
        position_executor.config = config_mock
        self.orchestrator.active_executors["test"] = [position_executor]
        self.orchestrator.cached_performance["test"] = PerformanceReport()
        actions = [StoreExecutorAction(executor_id="test", controller_id="test")]
        self.orchestrator.execute_actions(actions)
        self.assertEqual(len(self.orchestrator.active_executors["test"]), 0)

    @patch('hummingbot.connector.markets_recorder.MarketsRecorder.get_instance')
    def test_generate_performance_report(self, mock_get_instance):
        # Create a mock for MarketsRecorder and its get_executors_by_controller method
        mock_markets_recorder = MagicMock(spec=MarketsRecorder)
        mock_markets_recorder.get_executors_by_controller.return_value = []
        mock_get_instance.return_value = mock_markets_recorder
        config_mock = PositionExecutorConfig(
            timestamp=1234, trading_pair="ETH-USDT", connector_name="binance",
            side=TradeType.BUY, amount=Decimal(10), entry_price=Decimal(100),
        )
        position_executor_non_active = MagicMock(spec=PositionExecutor)
        position_executor_non_active.executor_info = ExecutorInfo(
            id="123", timestamp=1234, type="position_executor",
            status=RunnableStatus.RUNNING, config=config_mock,
            filled_amount_quote=Decimal(0), net_pnl_quote=Decimal(0), net_pnl_pct=Decimal(0),
            cum_fees_quote=Decimal(0), is_trading=False, is_active=True, custom_info={"side": TradeType.BUY}
        )
        position_executor_active = MagicMock(spec=PositionExecutor)
        position_executor_active.executor_info = ExecutorInfo(
            id="123", timestamp=1234, type="position_executor",
            status=RunnableStatus.RUNNING, config=config_mock,
            filled_amount_quote=Decimal(100), net_pnl_quote=Decimal(10), net_pnl_pct=Decimal(10),
            cum_fees_quote=Decimal(1), is_trading=True, is_active=True, custom_info={"side": TradeType.BUY}
        )
        position_executor_failed = MagicMock(spec=PositionExecutor)
        position_executor_failed.executor_info = ExecutorInfo(
            id="123", timestamp=1234, type="position_executor",
            status=RunnableStatus.TERMINATED, config=config_mock,
            close_type=CloseType.FAILED,
            filled_amount_quote=Decimal(100), net_pnl_quote=Decimal(0), net_pnl_pct=Decimal(0),
            cum_fees_quote=Decimal(1), is_trading=True, is_active=True, custom_info={"side": TradeType.BUY}
        )
        position_executor_tp = MagicMock(spec=PositionExecutor)
        position_executor_tp.executor_info = ExecutorInfo(
            id="123", timestamp=1234, type="position_executor",
            status=RunnableStatus.TERMINATED, config=config_mock,
            close_type=CloseType.TAKE_PROFIT,
            filled_amount_quote=Decimal(100), net_pnl_quote=Decimal(10), net_pnl_pct=Decimal(10),
            cum_fees_quote=Decimal(1), is_trading=False, is_active=False, custom_info={"side": TradeType.BUY}
        )
        self.orchestrator.active_executors["test"] = [position_executor_non_active, position_executor_active,
                                                      position_executor_failed, position_executor_tp]
        report = self.orchestrator.generate_performance_report(controller_id="test")
        self.assertEqual(report.realized_pnl_quote, Decimal(10))
        self.assertEqual(report.unrealized_pnl_quote, Decimal(10))

    @patch("hummingbot.strategy_v2.executors.executor_orchestrator.MarketsRecorder.get_instance")
    def test_initialize_cached_performance(self, mock_get_instance: MagicMock):
        # Create mock markets recorder
        mock_markets_recorder = MagicMock(spec=MarketsRecorder)
        mock_get_instance.return_value = mock_markets_recorder

        # Create mock executor info
        executor_info = ExecutorInfo(
            id="123", timestamp=1234, type="position_executor",
            status=RunnableStatus.RUNNING, config=PositionExecutorConfig(
                timestamp=1234, trading_pair="ETH-USDT", connector_name="binance",
                side=TradeType.BUY, amount=Decimal(10), entry_price=Decimal(100),
            ),
            filled_amount_quote=Decimal(100), net_pnl_quote=Decimal(10), net_pnl_pct=Decimal(10),
            cum_fees_quote=Decimal(1), is_trading=True, is_active=True, custom_info={"side": TradeType.BUY},
            controller_id="test",
        )

        # Set up mock to return executor info
        mock_markets_recorder.get_all_executors.return_value = [executor_info]
        mock_markets_recorder.get_all_positions.return_value = []

        # Add the controller to the strategy's controllers dict
        self.mock_strategy.controllers = {"test": MagicMock()}

        orchestrator = ExecutorOrchestrator(strategy=self.mock_strategy)
        self.assertEqual(len(orchestrator.cached_performance), 1)

    @patch("hummingbot.strategy_v2.executors.executor_orchestrator.MarketsRecorder.get_instance")
    def test_initialize_cached_performance_with_positions(self, mock_get_instance: MagicMock):
        # Create mock markets recorder
        mock_markets_recorder = MagicMock(spec=MarketsRecorder)
        mock_get_instance.return_value = mock_markets_recorder

        # Create mock position from database
        position1 = Position(
            id="pos1",
            timestamp=1234,
            controller_id="controller1",
            connector_name="binance",
            trading_pair="ETH-USDT",
            side=TradeType.BUY.name,
            amount=Decimal("1"),
            breakeven_price=Decimal("1000"),
            unrealized_pnl_quote=Decimal("50"),
            realized_pnl_quote=Decimal("25"),
            cum_fees_quote=Decimal("5"),
            volume_traded_quote=Decimal("1000")
        )

        position2 = Position(
            id="pos2",
            timestamp=1235,
            controller_id="controller2",
            connector_name="binance",
            trading_pair="BTC-USDT",
            side=TradeType.SELL.name,
            amount=Decimal("0.1"),
            breakeven_price=Decimal("50000"),
            unrealized_pnl_quote=Decimal("-100"),
            realized_pnl_quote=Decimal("-50"),
            cum_fees_quote=Decimal("10"),
            volume_traded_quote=Decimal("5000")
        )

        # Set up mock to return executor info and positions
        mock_markets_recorder.get_all_executors.return_value = []
        mock_markets_recorder.get_all_positions.return_value = [position1, position2]

        # Add the controllers to the strategy's controllers dict
        self.mock_strategy.controllers = {"controller1": MagicMock(), "controller2": MagicMock()}

        orchestrator = ExecutorOrchestrator(strategy=self.mock_strategy)

        # Check that positions were loaded
        self.assertEqual(len(orchestrator.cached_performance), 2)
        self.assertIn("controller1", orchestrator.cached_performance)
        self.assertIn("controller2", orchestrator.cached_performance)

        # Check that positions were converted to PositionHold objects
        self.assertEqual(len(orchestrator.positions_held["controller1"]), 1)
        self.assertEqual(len(orchestrator.positions_held["controller2"]), 1)

        # Verify position data was correctly loaded
        position_hold1 = orchestrator.positions_held["controller1"][0]
        self.assertEqual(position_hold1.connector_name, "binance")
        self.assertEqual(position_hold1.trading_pair, "ETH-USDT")
        self.assertEqual(position_hold1.side, TradeType.BUY)
        self.assertEqual(position_hold1.buy_amount_base, Decimal("1"))
        self.assertEqual(position_hold1.buy_amount_quote, Decimal("1000"))
        self.assertEqual(position_hold1.volume_traded_quote, Decimal("1000"))
        self.assertEqual(position_hold1.cum_fees_quote, Decimal("5"))

        position_hold2 = orchestrator.positions_held["controller2"][0]
        self.assertEqual(position_hold2.connector_name, "binance")
        self.assertEqual(position_hold2.trading_pair, "BTC-USDT")
        self.assertEqual(position_hold2.side, TradeType.SELL)
        self.assertEqual(position_hold2.sell_amount_base, Decimal("0.1"))
        self.assertEqual(position_hold2.sell_amount_quote, Decimal("5000"))
        self.assertEqual(position_hold2.volume_traded_quote, Decimal("5000"))
        self.assertEqual(position_hold2.cum_fees_quote, Decimal("10"))

    @patch.object(MarketsRecorder, "get_instance")
    def test_store_all_positions(self, markets_recorder_mock):
        markets_recorder_mock.return_value = MagicMock(spec=MarketsRecorder)
        markets_recorder_mock.update_or_store_position = MagicMock(return_value=None)
        position_held = PositionHold("binance", "SOL-USDT", side=TradeType.BUY)
        executor_info = ExecutorInfo(
            id="123", timestamp=1234, type="position_executor",
            status=RunnableStatus.TERMINATED, config=PositionExecutorConfig(
                timestamp=1234, trading_pair="SOL-USDT", connector_name="binance",
                side=TradeType.BUY, amount=Decimal(10), entry_price=Decimal(100),
            ), net_pnl_pct=Decimal(0), net_pnl_quote=Decimal(0), cum_fees_quote=Decimal(0),
            filled_amount_quote=Decimal(100), is_active=False, is_trading=False,
            custom_info={"held_position_orders": [
                {"order_id": "123", "amount": Decimal(10), "trade_type": "BUY",
                 "executed_amount_base": Decimal("10"), "executed_amount_quote": Decimal("2300"),
                 "cumulative_fee_paid_quote": Decimal(0)}]},
            controller_id="main"
        )
        position_held.add_orders_from_executor(executor_info)
        self.orchestrator.positions_held = {
            "main": [position_held]
        }
        self.orchestrator.store_all_positions()
        self.assertEqual(len(self.orchestrator.positions_held), 0)

    @patch.object(MarketsRecorder, "get_instance")
    def test_store_all_positions_with_nan_mid_price(self, markets_recorder_mock):
        """Test store_all_positions handles NaN mid_price correctly."""
        markets_recorder_mock.return_value = MagicMock(spec=MarketsRecorder)
        markets_recorder_mock.update_or_store_position = MagicMock(return_value=None)

        # Create a NaN decimal for mid_price
        nan_decimal = Decimal("NaN")
        self.orchestrator.strategy.market_data_provider.get_price_by_type = MagicMock(
            return_value=nan_decimal
        )
        # Add SOL-USDT to the mocked markets so it passes the check
        self.orchestrator.strategy.markets = {"binance": {"ETH-USDT", "BTC-USDT", "SOL-USDT"}}

        position_held = PositionHold("binance", "SOL-USDT", side=TradeType.BUY)
        executor_info = ExecutorInfo(
            id="123", timestamp=1234, type="position_executor",
            status=RunnableStatus.TERMINATED, config=PositionExecutorConfig(
                timestamp=1234, trading_pair="SOL-USDT", connector_name="binance",
                side=TradeType.BUY, amount=Decimal(10), entry_price=Decimal(100),
            ), net_pnl_pct=Decimal(0), net_pnl_quote=Decimal(0), cum_fees_quote=Decimal(0),
            filled_amount_quote=Decimal(100), is_active=False, is_trading=False,
            custom_info={"held_position_orders": [
                {"order_id": "123", "amount": Decimal(10), "trade_type": "BUY",
                 "executed_amount_base": Decimal("10"), "executed_amount_quote": Decimal("2300"),
                 "cumulative_fee_paid_quote": Decimal(0)}]},
            controller_id="main"
        )
        position_held.add_orders_from_executor(executor_info)
        self.orchestrator.positions_held = {
            "main": [position_held]
        }
        # Without a price the unrealized profit is not known, and everything else is stored
        self.orchestrator.store_all_positions()
        self.assertEqual(len(self.orchestrator.positions_held), 0)

    def test_get_positions_report(self):
        position_held = PositionHold("binance", "SOL-USDT", side=TradeType.BUY)
        executor_info = ExecutorInfo(
            id="123", timestamp=1234, type="position_executor",
            status=RunnableStatus.TERMINATED, config=PositionExecutorConfig(
                timestamp=1234, trading_pair="SOL-USDT", connector_name="binance",
                side=TradeType.BUY, amount=Decimal(10), entry_price=Decimal(100),
            ), net_pnl_pct=Decimal(0), net_pnl_quote=Decimal(0), cum_fees_quote=Decimal(0),
            filled_amount_quote=Decimal(100), is_active=False, is_trading=False,
            custom_info={"held_position_orders": [
                {"order_id": "123", "amount": Decimal(10), "trade_type": "SELL",
                 "executed_amount_base": Decimal("10"), "executed_amount_quote": Decimal("2300"),
                 "cumulative_fee_paid_quote": Decimal(0)}]},
            controller_id="main"
        )
        position_held.add_orders_from_executor(executor_info)
        self.orchestrator.positions_held = {
            "main": [position_held]
        }
        report = self.orchestrator.get_positions_report()
        self.assertEqual(len(report), 1)
        self.assertEqual(report["main"][0].amount, Decimal(10))

    def test_get_positions_report_with_nan_mid_price_returns_finite_summary(self):
        position_held = PositionHold("binance", "SOL-USDT", side=TradeType.BUY)
        executor_info = ExecutorInfo(
            id="123", timestamp=1234, type="position_executor",
            status=RunnableStatus.TERMINATED, config=PositionExecutorConfig(
                timestamp=1234, trading_pair="SOL-USDT", connector_name="binance",
                side=TradeType.BUY, amount=Decimal(10), entry_price=Decimal(100),
            ), net_pnl_pct=Decimal(0), net_pnl_quote=Decimal(0), cum_fees_quote=Decimal(0),
            filled_amount_quote=Decimal(100), is_active=False, is_trading=False,
            custom_info={"held_position_orders": [
                {"order_id": "123", "amount": Decimal(10), "trade_type": "BUY",
                 "executed_amount_base": Decimal("10"), "executed_amount_quote": Decimal("2300"),
                 "cumulative_fee_paid_quote": Decimal(0)}]},
            controller_id="main"
        )
        position_held.add_orders_from_executor(executor_info)
        self.orchestrator.positions_held = {
            "main": [position_held]
        }
        # Empty book during a WS reconnect: the mid-price read yields NaN
        self.mock_strategy.market_data_provider.get_price_by_type = MagicMock(return_value=Decimal("NaN"))
        report = self.orchestrator.get_positions_report()
        summary = report["main"][0]
        self.assertTrue(summary.unrealized_pnl_quote.is_finite())
        self.assertTrue(summary.breakeven_price.is_finite())
        self.assertEqual(Decimal(10), summary.amount)

    @patch.object(MarketsRecorder, "get_instance")
    def test_store_all_executors(self, markets_recorder_mock):
        markets_recorder_mock.return_value = MagicMock(spec=MarketsRecorder)
        markets_recorder_mock.store_or_update_executor = MagicMock(return_value=None)
        position_executor = MagicMock(spec=PositionExecutor)
        position_executor.is_active = False
        config_mock = MagicMock(PositionExecutorConfig)
        config_mock.id = "test"
        config_mock.controller_id = "test"
        position_executor.config = config_mock
        self.orchestrator.active_executors["test"] = [position_executor]
        self.orchestrator.store_all_executors()
        self.assertEqual(self.orchestrator.active_executors, {})

    @patch.object(ExecutorOrchestrator, "store_all_positions")
    @patch.object(ExecutorOrchestrator, "store_all_executors")
    def test_stop(self, store_all_executors, store_all_positions):
        async def test_async():
            store_all_positions.return_value = None
            store_all_executors.return_value = None
            position_executor = MagicMock(spec=PositionExecutor)
            position_executor.is_closed = False
            position_executor.early_stop = MagicMock(return_value=None)
            position_executor.executor_info = MagicMock()
            position_executor.executor_info.is_done = True
            position_executor.config = MagicMock()
            self.orchestrator.active_executors["test"] = [position_executor]
            await self.orchestrator.stop()
            position_executor.early_stop.assert_called_once()

        asyncio.run(test_async())

    @staticmethod
    def _make_unfinished_executor(executor_id: str = "unfinished", status: RunnableStatus = RunnableStatus.RUNNING):
        executor = MagicMock()
        executor.is_closed = False
        executor.status = status
        executor.close_type = None
        executor.early_stop = MagicMock(return_value=None)
        executor.force_stop_with_position_hold = MagicMock(return_value=None)
        executor.executor_info = MagicMock()
        executor.executor_info.is_done = False
        executor.executor_info.custom_info = {}
        executor.config = MagicMock()
        executor.config.id = executor_id
        return executor

    @patch.object(ExecutorOrchestrator, "store_all_positions")
    @patch.object(ExecutorOrchestrator, "store_all_executors")
    def test_stop_does_not_re_early_stop_shutting_down_executors(self, store_all_executors, store_all_positions):
        """An executor already SHUTTING_DOWN keeps the close_type its controller chose.

        Re-calling early_stop would overwrite it with the type's default keep_position —
        e.g. flipping an LP mid-unwind from EARLY_STOP to POSITION_HOLD, which silently
        skips its close-out swap.
        """
        async def test_async():
            executor = self._make_unfinished_executor("mid-unwind", RunnableStatus.SHUTTING_DOWN)
            self.orchestrator.active_executors["test"] = [executor]

            await self.orchestrator.stop(max_executors_close_attempts=0)

            executor.early_stop.assert_not_called()
            executor.force_stop_with_position_hold.assert_called_once()

        asyncio.run(test_async())

    @patch.object(ExecutorOrchestrator, "store_all_positions")
    @patch.object(ExecutorOrchestrator, "store_all_executors")
    def test_stop_asks_for_the_status_when_another_read_raises(self, store_all_executors, store_all_positions):
        """The error of the first read hid the status, and the executor was stopped a second time."""
        async def test_async():
            executor = self._make_unfinished_executor("mid-unwind", RunnableStatus.SHUTTING_DOWN)
            type(executor).is_closed = PropertyMock(side_effect=RuntimeError("closed or not"))
            self.orchestrator.active_executors["test"] = [executor]

            await self.orchestrator.stop(max_executors_close_attempts=0)

            executor.early_stop.assert_not_called()
            executor.force_stop_with_position_hold.assert_called_once()

        asyncio.run(test_async())

    @patch.object(ExecutorOrchestrator, "store_all_positions")
    @patch.object(ExecutorOrchestrator, "store_all_executors")
    def test_stop_force_stops_unfinished_executors_with_position_hold(self, store_all_executors, store_all_positions):
        async def test_async():
            executor = self._make_unfinished_executor()
            self.orchestrator.active_executors["test"] = [executor]

            await self.orchestrator.stop(max_executors_close_attempts=0)

            executor.early_stop.assert_called_once()
            executor.force_stop_with_position_hold.assert_called_once()
            store_all_positions.assert_called_once()
            store_all_executors.assert_called_once()
            self.assertEqual({}, self.orchestrator.active_executors)

        asyncio.run(test_async())

    @patch.object(ExecutorOrchestrator, "store_all_positions")
    @patch.object(ExecutorOrchestrator, "store_all_executors")
    def test_stop_extends_wait_while_executor_makes_progress(self, store_all_executors, store_all_positions):
        """The stall budget resets on observable progress, so a multi-tick unwind that
        outlives the base budget still finishes without being force-stopped."""
        async def test_async():
            executor = self._make_unfinished_executor("slow-unwind", RunnableStatus.SHUTTING_DOWN)
            # Advance through one custom_info state per poll — more polls than the
            # stall budget (one attempt = 2 polls) would allow without progress.
            states = iter(["CLOSING", "CLOSING_CONFIRMING", "SWAPPING", "SWAPPING_CONFIRMING", "COMPLETE"])

            async def advance(_delay):
                state = next(states, "COMPLETE")
                executor.executor_info.custom_info = {"state": state}
                if state == "COMPLETE":
                    executor.executor_info.is_done = True

            self.orchestrator.active_executors["test"] = [executor]
            with patch("hummingbot.strategy_v2.executors.executor_orchestrator.asyncio.sleep", side_effect=advance):
                await self.orchestrator.stop(max_executors_close_attempts=1)

            executor.force_stop_with_position_hold.assert_not_called()

        asyncio.run(test_async())

    @patch.object(ExecutorOrchestrator, "store_all_positions")
    @patch.object(ExecutorOrchestrator, "store_all_executors")
    def test_stop_gives_up_on_stalled_executor(self, store_all_executors, store_all_positions):
        """No observable progress exhausts the stall budget and triggers the forced stop."""
        async def test_async():
            executor = self._make_unfinished_executor("hung", RunnableStatus.SHUTTING_DOWN)

            async def no_progress(_delay):
                pass

            self.orchestrator.active_executors["test"] = [executor]
            with patch("hummingbot.strategy_v2.executors.executor_orchestrator.asyncio.sleep", side_effect=no_progress):
                await self.orchestrator.stop(max_executors_close_attempts=1)

            executor.force_stop_with_position_hold.assert_called_once()

        asyncio.run(test_async())

    @patch.object(ExecutorOrchestrator, "store_all_positions")
    @patch.object(ExecutorOrchestrator, "store_all_executors")
    def test_stop_is_bounded_while_an_executor_makes_progress(self, store_all_executors, store_all_positions):
        """Progress earns more time, but no more than 30 seconds altogether."""
        async def test_async():
            executor = self._make_unfinished_executor("endless", RunnableStatus.SHUTTING_DOWN)
            polls = []

            async def progress(delay):
                polls.append(delay)
                executor.executor_info.custom_info = {"state": len(polls)}

            self.orchestrator.active_executors["test"] = [executor]
            with patch("hummingbot.strategy_v2.executors.executor_orchestrator.asyncio.sleep", side_effect=progress):
                await self.orchestrator.stop(max_executors_close_attempts=1)

            self.assertEqual(30, sum(polls))
            executor.force_stop_with_position_hold.assert_called_once()
            store_all_positions.assert_called_once()
            store_all_executors.assert_called_once()

        asyncio.run(test_async())

    @patch.object(ExecutorOrchestrator, "store_all_positions")
    @patch.object(ExecutorOrchestrator, "store_all_executors")
    def test_stop_is_bounded_when_the_event_loop_wakes_up_late(self, store_all_executors, store_all_positions):
        """The 30 seconds were counted in sleeps of one second, however long each of them really took."""
        async def test_async():
            executor = self._make_unfinished_executor("endless", RunnableStatus.SHUTTING_DOWN)
            clock = MagicMock()
            clock.monotonic.return_value = 500.0

            async def wake_up_late(delay):
                clock.monotonic.return_value += delay + 1
                executor.executor_info.custom_info = {"state": clock.monotonic.return_value}

            self.orchestrator.active_executors["test"] = [executor]
            with patch("hummingbot.strategy_v2.executors.executor_orchestrator.time", new=clock), \
                    patch("hummingbot.strategy_v2.executors.executor_orchestrator.asyncio.sleep",
                          side_effect=wake_up_late):
                await self.orchestrator.stop(max_executors_close_attempts=1)

            self.assertEqual(530.0, clock.monotonic.return_value)
            executor.force_stop_with_position_hold.assert_called_once()

        asyncio.run(test_async())

    @patch.object(ExecutorOrchestrator, "store_all_positions")
    @patch.object(ExecutorOrchestrator, "store_all_executors")
    def test_stop_never_sleeps_past_the_limit(self, store_all_executors, store_all_positions):
        """The last sleep took a whole second, however little the reports had left of the 30 seconds."""
        async def end_of_the_last_sleep(seconds_per_report):
            executor = self._make_unfinished_executor("endless", RunnableStatus.SHUTTING_DOWN)
            clock = MagicMock()
            clock.monotonic.return_value = 500.0
            ends = []

            def report():
                clock.monotonic.return_value += seconds_per_report
                return MagicMock(is_done=False, custom_info={"state": clock.monotonic.return_value})

            async def sleep(delay):
                clock.monotonic.return_value += delay
                ends.append(clock.monotonic.return_value)

            type(executor).executor_info = PropertyMock(side_effect=report)
            self.orchestrator.active_executors["test"] = [executor]
            with patch("hummingbot.strategy_v2.executors.executor_orchestrator.time", new=clock), \
                    patch("hummingbot.strategy_v2.executors.executor_orchestrator.asyncio.sleep", side_effect=sleep):
                await self.orchestrator.stop(max_executors_close_attempts=1)

            executor.force_stop_with_position_hold.assert_called_once()
            return ends[-1]

        # 0.625 seconds are left for the last sleep here, and it takes no more than these.
        self.assertEqual(530.0, asyncio.run(end_of_the_last_sleep(0.0625)))
        # Here the reports after the sleep that ends at 528 take until 531, so there is no other sleep.
        self.assertEqual(528.0, asyncio.run(end_of_the_last_sleep(1.5)))

    @patch.object(PositionExecutor, "start")
    def test_create_executor_adds_the_time_that_the_configuration_leaves_out(self, _):
        """Without it the executor traded all the same, but it could neither report nor be stored."""
        fields = dict(connector_name="binance", trading_pair="ETH-USDT", side=TradeType.BUY,
                      entry_price=Decimal(100), amount=Decimal(10))
        without_time, with_time = PositionExecutorConfig(**fields), PositionExecutorConfig(timestamp=1234, **fields)
        self.assertIsNone(without_time.timestamp)
        before = time.time()

        for config in (without_time, with_time):
            self.orchestrator.execute_action(CreateExecutorAction(executor_config=config, controller_id="test"))

        first, second = self.orchestrator.active_executors["test"]
        self.assertGreaterEqual(first.config.timestamp, before)
        self.assertEqual(1234, second.config.timestamp)

    @patch.object(ExecutorOrchestrator, "store_all_positions")
    @patch.object(ExecutorOrchestrator, "store_all_executors")
    def test_stop_logs_and_continues_when_force_stop_raises(self, store_all_executors, store_all_positions):
        """One executor failing to force-stop must not prevent the others from being forced."""
        async def test_async():
            broken = self._make_unfinished_executor("broken", RunnableStatus.SHUTTING_DOWN)
            broken.force_stop_with_position_hold.side_effect = RuntimeError("connector already gone")
            healthy = self._make_unfinished_executor("healthy", RunnableStatus.SHUTTING_DOWN)
            self.orchestrator.active_executors["test"] = [broken, healthy]

            await self.orchestrator.stop(max_executors_close_attempts=0)

            broken.force_stop_with_position_hold.assert_called_once()
            healthy.force_stop_with_position_hold.assert_called_once()
            store_all_executors.assert_called_once()

        asyncio.run(test_async())

    def test_stop_executor(self):
        position_executor = MagicMock(spec=PositionExecutor)
        position_executor.is_closed = False
        position_executor.early_stop = MagicMock(return_value=None)
        position_executor.config = MagicMock(PositionExecutorConfig)
        position_executor.config.id = "123"
        self.orchestrator.active_executors["test"] = [position_executor]
        self.orchestrator.stop_executor(StopExecutorAction(executor_id="123", controller_id="test"))

    @patch("hummingbot.strategy_v2.executors.executor_orchestrator.MarketsRecorder.get_instance")
    def test_generate_performance_report_with_loaded_positions(self, mock_get_instance: MagicMock):
        # Create mock markets recorder
        mock_markets_recorder = MagicMock(spec=MarketsRecorder)
        mock_get_instance.return_value = mock_markets_recorder

        # Create a position from database
        db_position = Position(
            id="pos1",
            timestamp=1234,
            controller_id="test",
            connector_name="binance",
            trading_pair="ETH-USDT",
            side=TradeType.BUY.name,
            amount=Decimal("2"),
            breakeven_price=Decimal("1000"),
            unrealized_pnl_quote=Decimal("100"),
            realized_pnl_quote=Decimal("50"),
            cum_fees_quote=Decimal("10"),
            volume_traded_quote=Decimal("2000")
        )

        # Set up mock to return position
        mock_markets_recorder.get_all_executors.return_value = []
        mock_markets_recorder.get_all_positions.return_value = [db_position]

        # Add the controller to the strategy's controllers dict
        self.mock_strategy.controllers = {"test": MagicMock()}

        # Create orchestrator which will load the position
        orchestrator = ExecutorOrchestrator(strategy=self.mock_strategy)

        # Generate performance report
        report = orchestrator.generate_performance_report(controller_id="test")

        # Verify the report includes data from the loaded position
        self.assertEqual(report.volume_traded, Decimal("2000"))
        # The unrealized PnL should be calculated fresh based on current price (230)
        # For a BUY position: (current_price - breakeven_price) * amount = (230 - 1000) * 2 = -1540
        self.assertEqual(report.unrealized_pnl_quote, Decimal("-1540"))
        # Check that the report has the position summary
        self.assertTrue(hasattr(report, "positions_summary"))
        self.assertEqual(len(report.positions_summary), 1)
        self.assertEqual(report.positions_summary[0].amount, Decimal("2"))
        self.assertEqual(report.positions_summary[0].breakeven_price, Decimal("1000"))

    @patch("hummingbot.strategy_v2.executors.executor_orchestrator.MarketsRecorder.get_instance")
    def test_loaded_position_realized_pnl_survives_restart(self, mock_get_instance):
        """Realized PnL banked before a restart must be restored into the live report.

        Regression for realized PnL resetting to ~0 after every restart: _load_position_from_db
        reconstructs only the remaining NET inventory (one side is zero), so the freshly-computed
        matched realized is 0. The banked realized must be carried over.
        Before the fix, report.realized_pnl_quote would be -10 (0 realized minus 10 fees) instead
        of 40 (50 banked gross minus 10 fees).

        It was carried in realized_pnl_offset, next to a profit that was calculated from the totals of
        both sides. Since the upgrade a position adds up its profit in realized_pnl_quote itself, and
        the saved profit is where that starts. The offset is gone, so the profit cannot count twice.
        """
        mock_markets_recorder = MagicMock(spec=MarketsRecorder)
        mock_get_instance.return_value = mock_markets_recorder
        db_position = Position(
            id="pos1", timestamp=1234, controller_id="test",
            connector_name="binance", trading_pair="ETH-USDT", side=TradeType.BUY.name,
            amount=Decimal("2"), breakeven_price=Decimal("1000"),
            unrealized_pnl_quote=Decimal("0"), realized_pnl_quote=Decimal("50"),
            cum_fees_quote=Decimal("10"), volume_traded_quote=Decimal("2000"))
        mock_markets_recorder.get_all_executors.return_value = []
        mock_markets_recorder.get_all_positions.return_value = [db_position]
        self.mock_strategy.controllers = {"test": MagicMock()}
        # Mid price == breakeven so unrealized is 0 and we isolate the realized/fee accounting.
        self.mock_strategy.market_data_provider.get_price_by_type = MagicMock(return_value=Decimal("1000"))

        orchestrator = ExecutorOrchestrator(strategy=self.mock_strategy)
        # The banked realized is where the position goes on, not lost.
        self.assertEqual(orchestrator.positions_held["test"][0].realized_pnl_quote, Decimal("50"))

        for _ in range(2):  # a report adds nothing to it
            report = orchestrator.generate_performance_report(controller_id="test")

            # Banked gross realized (50) - fees (10) = 40; unrealized 0 at breakeven.
            self.assertEqual(report.realized_pnl_quote, Decimal("40"))
            self.assertEqual(report.unrealized_pnl_quote, Decimal("0"))
            self.assertEqual(report.cum_fees_quote, Decimal("10"))
            self.assertEqual(report.global_pnl_quote, Decimal("40"))

    @patch("hummingbot.strategy_v2.executors.executor_orchestrator.MarketsRecorder.get_instance")
    def test_generate_performance_report_subtracts_held_position_fees(self, mock_get_instance):
        """Held-position fees must be netted out of global PnL.

        Regression for the dashboard overstating PnL: PositionSummary.realized_pnl_quote is the
        GROSS matched-breakeven spread (see PositionHold.get_position_summary), so
        generate_performance_report must subtract cum_fees_quote. Before the fix, global_pnl_quote
        silently ignored every fee paid on held inventory, which overstates PnL for any
        POSITION_HOLD-based strategy (e.g. market making). This test fails against the old code
        because it would report global_pnl_quote == 100 (gross) instead of 95 (net of fees).
        """
        mock_get_instance.return_value = MagicMock(spec=MarketsRecorder)
        # Fully matched round trip: buy 10 @ 100, sell 10 @ 110 -> gross realized 100, 0 net inventory.
        position_held = PositionHold("binance", "ETH-USDT", side=TradeType.BUY)
        position_held.add_orders_from_executor(ExecutorInfo(
            id="ph", timestamp=1234, type="position_executor",
            status=RunnableStatus.TERMINATED, close_type=CloseType.POSITION_HOLD,
            config=PositionExecutorConfig(
                timestamp=1234, trading_pair="ETH-USDT", connector_name="binance",
                side=TradeType.BUY, amount=Decimal(10), entry_price=Decimal(100)),
            net_pnl_pct=Decimal(0), net_pnl_quote=Decimal(0), cum_fees_quote=Decimal(0),
            filled_amount_quote=Decimal(0), is_active=False, is_trading=False,
            custom_info={"held_position_orders": [
                {"client_order_id": "b1", "trade_type": "BUY",
                 "executed_amount_base": Decimal("10"), "executed_amount_quote": Decimal("1000"),
                 "cumulative_fee_paid_quote": Decimal("2")},
                {"client_order_id": "s1", "trade_type": "SELL",
                 "executed_amount_base": Decimal("10"), "executed_amount_quote": Decimal("1100"),
                 "cumulative_fee_paid_quote": Decimal("3")},
            ]},
            controller_id="test"))
        self.orchestrator.active_executors["test"] = []
        self.orchestrator.positions_held["test"] = [position_held]

        report = self.orchestrator.generate_performance_report(controller_id="test")

        # Gross matched realized = (110 - 100) * 10 = 100; fees = 2 + 3 = 5.
        self.assertEqual(report.cum_fees_quote, Decimal("5"))
        self.assertEqual(report.realized_pnl_quote, Decimal("95"))   # 100 gross - 5 fees
        self.assertEqual(report.unrealized_pnl_quote, Decimal("0"))  # fully matched, no inventory
        self.assertEqual(report.global_pnl_quote, Decimal("95"))
        # The bug: global would have been 100 (gross) if held-position fees were dropped.
        self.assertNotEqual(report.global_pnl_quote, Decimal("100"))

    @patch("hummingbot.strategy_v2.executors.executor_orchestrator.MarketsRecorder.get_instance")
    def test_generate_performance_report_aggregates_executor_fees_without_double_subtracting(self, mock_get_instance):
        """Executor fees are already inside net_pnl_quote; the report exposes them via
        cum_fees_quote for display but must NOT subtract them from global PnL a second time."""
        mock_get_instance.return_value = MagicMock(spec=MarketsRecorder)
        config_mock = PositionExecutorConfig(
            timestamp=1234, trading_pair="ETH-USDT", connector_name="binance",
            side=TradeType.BUY, amount=Decimal(10), entry_price=Decimal(100))
        active = MagicMock(spec=PositionExecutor)
        active.executor_info = ExecutorInfo(
            id="a", timestamp=1234, type="position_executor", status=RunnableStatus.RUNNING,
            config=config_mock, filled_amount_quote=Decimal(100), net_pnl_quote=Decimal(10),
            net_pnl_pct=Decimal(10), cum_fees_quote=Decimal(1), is_trading=True, is_active=True,
            custom_info={"side": TradeType.BUY})
        tp = MagicMock(spec=PositionExecutor)
        tp.executor_info = ExecutorInfo(
            id="b", timestamp=1234, type="position_executor", status=RunnableStatus.TERMINATED,
            close_type=CloseType.TAKE_PROFIT, config=config_mock, filled_amount_quote=Decimal(100),
            net_pnl_quote=Decimal(10), net_pnl_pct=Decimal(10), cum_fees_quote=Decimal(2),
            is_trading=False, is_active=False, custom_info={"side": TradeType.BUY})
        self.orchestrator.active_executors["test"] = [active, tp]
        self.orchestrator.positions_held["test"] = []

        report = self.orchestrator.generate_performance_report(controller_id="test")

        self.assertEqual(report.unrealized_pnl_quote, Decimal(10))
        self.assertEqual(report.realized_pnl_quote, Decimal(10))
        self.assertEqual(report.cum_fees_quote, Decimal(3))     # 1 + 2, display only
        self.assertEqual(report.global_pnl_quote, Decimal(20))  # NOT reduced by fees again

    @patch("hummingbot.strategy_v2.executors.executor_orchestrator.MarketsRecorder.get_instance")
    def test_initial_positions_override(self, mock_get_instance: MagicMock):
        # Create mock markets recorder
        mock_markets_recorder = MagicMock(spec=MarketsRecorder)
        mock_get_instance.return_value = mock_markets_recorder

        # Create a database position that should be ignored due to override
        db_position = Position(
            id="db_pos1",
            timestamp=1234,
            controller_id="test_controller",
            connector_name="binance",
            trading_pair="ETH-USDT",
            side=TradeType.BUY.name,
            amount=Decimal("5"),
            breakeven_price=Decimal("2000"),
            unrealized_pnl_quote=Decimal("0"),
            realized_pnl_quote=Decimal("0"),
            cum_fees_quote=Decimal("0"),
            volume_traded_quote=Decimal("10000")
        )

        # Import the shared InitialPositionConfig
        from hummingbot.strategy_v2.models.position_config import InitialPositionConfig

        # Create initial position configs that should override the database
        initial_positions = {
            "test_controller": [
                InitialPositionConfig(
                    connector_name="binance",
                    trading_pair="ETH-USDT",
                    amount=Decimal("2"),
                    side=TradeType.BUY
                ),
                InitialPositionConfig(
                    connector_name="binance",
                    trading_pair="BTC-USDT",
                    amount=Decimal("0.1"),
                    side=TradeType.SELL
                )
            ]
        }

        # Set up mock to return both executors and positions
        mock_markets_recorder.get_all_executors.return_value = []
        mock_markets_recorder.get_all_positions.return_value = [db_position]

        # Add the controller to the strategy's controllers dict
        self.mock_strategy.controllers = {"test_controller": MagicMock()}

        # Create orchestrator with initial position overrides
        orchestrator = ExecutorOrchestrator(
            strategy=self.mock_strategy,
            initial_positions_by_controller=initial_positions
        )

        # Simulate connectors becoming ready (triggers initial position creation)
        orchestrator.initialize_initial_positions()

        # Verify that the database position was NOT loaded
        # and instead the initial positions were created
        self.assertEqual(len(orchestrator.positions_held["test_controller"]), 2)

        # Check first position (ETH-USDT BUY)
        eth_position = orchestrator.positions_held["test_controller"][0]
        self.assertEqual(eth_position.connector_name, "binance")
        self.assertEqual(eth_position.trading_pair, "ETH-USDT")
        self.assertEqual(eth_position.side, TradeType.BUY)
        self.assertEqual(eth_position.buy_amount_base, Decimal("2"))
        # Quote amount is calculated from amount * mid_price (230)
        self.assertEqual(eth_position.buy_amount_quote, Decimal("2") * Decimal("230"))
        self.assertEqual(eth_position.volume_traded_quote, Decimal("0"))  # Fresh start
        self.assertEqual(eth_position.cum_fees_quote, Decimal("0"))  # Fresh start

        # Check second position (BTC-USDT SELL)
        btc_position = orchestrator.positions_held["test_controller"][1]
        self.assertEqual(btc_position.connector_name, "binance")
        self.assertEqual(btc_position.trading_pair, "BTC-USDT")
        self.assertEqual(btc_position.side, TradeType.SELL)
        self.assertEqual(btc_position.sell_amount_base, Decimal("0.1"))
        # Quote amount is calculated from amount * mid_price (230)
        self.assertEqual(btc_position.sell_amount_quote, Decimal("0.1") * Decimal("230"))
        self.assertEqual(btc_position.volume_traded_quote, Decimal("0"))  # Fresh start
        self.assertEqual(btc_position.cum_fees_quote, Decimal("0"))  # Fresh start

        # Test position summary calculation
        eth_summary = eth_position.get_position_summary(Decimal("230"))
        self.assertEqual(eth_position.buy_amount_quote, Decimal("2") * Decimal("230"))
        self.assertEqual(eth_summary.breakeven_price, Decimal("230"))

        btc_summary = btc_position.get_position_summary(Decimal("230"))
        self.assertEqual(btc_position.sell_amount_quote, Decimal("0.1") * Decimal("230"))
        self.assertEqual(btc_summary.breakeven_price, Decimal("230"))

    def test_get_all_reports_with_done_position_hold_executors(self):
        """Test get_all_reports with executors that need position updates"""
        # This tests the high-level functionality that exercises lines 413,415,423-424,426,428-430,433,436,438-439,442,447-448

        # Create an executor that meets criteria for position hold processing
        config = PositionExecutorConfig(
            timestamp=1234, trading_pair="ETH-USDT", connector_name="binance",
            side=TradeType.BUY, amount=Decimal(10), entry_price=Decimal(100),
        )
        config.id = "test_executor_id"

        executor = MagicMock()
        executor.executor_info = ExecutorInfo(
            id="test_executor_id", timestamp=1234, type="position_executor",
            status=RunnableStatus.TERMINATED, config=config,
            filled_amount_quote=Decimal(1000), net_pnl_quote=Decimal(50), net_pnl_pct=Decimal(5),
            cum_fees_quote=Decimal(5), is_trading=False, is_active=False,
            custom_info={"held_position_orders": [
                {"client_order_id": "order_1", "executed_amount_base": Decimal("5"),
                 "executed_amount_quote": Decimal("1000"), "trade_type": "BUY",
                 "cumulative_fee_paid_quote": Decimal("5")}
            ]},
            close_type=CloseType.POSITION_HOLD,
            connector_name="binance",
            trading_pair="ETH-USDT"
        )
        # Since is_done is a computed property based on status, and we set status=TERMINATED, is_done will be True

        # Set up orchestrator with the executor
        self.orchestrator.active_executors = {"test_controller": [executor]}
        self.orchestrator.positions_held = {"test_controller": []}
        self.orchestrator.executors_ids_position_held = []
        self.orchestrator.cached_performance = {"test_controller": PerformanceReport()}

        # Call get_all_reports which should trigger position processing
        result = self.orchestrator.get_all_reports()

        # Verify that the executor was processed and position created
        self.assertIn("test_executor_id", self.orchestrator.executors_ids_position_held)
        self.assertEqual(len(self.orchestrator.positions_held["test_controller"]), 1)

        # Verify the position was created correctly
        position = self.orchestrator.positions_held["test_controller"][0]
        self.assertEqual(position.connector_name, "binance")
        self.assertEqual(position.trading_pair, "ETH-USDT")
        # Spot (and perpetual ONEWAY) markets bucket all activity into a single net
        # position, so the bucketing side is None and the net direction is derived
        # from the buy/sell amounts.
        self.assertIsNone(position.side)
        self.assertGreater(position.net_amount_base, 0)
        self.assertEqual(position.get_position_summary(Decimal(100)).side, TradeType.BUY)

        # Verify report structure
        self.assertIn("test_controller", result)
        self.assertIn("executors", result["test_controller"])
        self.assertIn("positions", result["test_controller"])
        self.assertIn("performance", result["test_controller"])

    def test_get_all_reports_with_perpetual_executors(self):
        """Test get_all_reports with perpetual market executors to exercise position side logic"""
        # This tests lines 454-456,458-460,462-465,467 through high-level functionality

        from hummingbot.core.data_type.common import PositionAction, PositionMode
        from hummingbot.strategy_v2.executors.order_executor.data_types import ExecutionStrategy, OrderExecutorConfig

        # Create config with position_action for perpetual market using OrderExecutorConfig
        config = OrderExecutorConfig(
            timestamp=1234, trading_pair="ETH-USDT", connector_name="binance_perpetual",
            side=TradeType.BUY, amount=Decimal(10), execution_strategy=ExecutionStrategy.MARKET,
            position_action=PositionAction.CLOSE
        )
        config.id = "perp_executor_id"

        executor = MagicMock()
        executor.executor_info = ExecutorInfo(
            id="perp_executor_id", timestamp=1234, type="order_executor",
            status=RunnableStatus.TERMINATED, config=config,
            filled_amount_quote=Decimal(1000), net_pnl_quote=Decimal(50), net_pnl_pct=Decimal(5),
            cum_fees_quote=Decimal(5), is_trading=False, is_active=False,
            custom_info={"held_position_orders": [
                {"client_order_id": "order_2", "executed_amount_base": Decimal("3"),
                 "executed_amount_quote": Decimal("600"), "trade_type": "SELL",
                 "cumulative_fee_paid_quote": Decimal("3")}
            ]},
            close_type=CloseType.POSITION_HOLD,
            connector_name="binance_perpetual",
            trading_pair="ETH-USDT"
        )
        # Since status=TERMINATED, is_done will be True

        # Set up perpetual market with HEDGE mode
        mock_market = MagicMock()
        mock_market.position_mode = PositionMode.HEDGE
        self.mock_strategy.connectors = {"binance_perpetual": mock_market}

        # Set up orchestrator
        self.orchestrator.active_executors = {"perp_controller": [executor]}
        self.orchestrator.positions_held = {"perp_controller": []}
        self.orchestrator.executors_ids_position_held = []
        self.orchestrator.cached_performance = {"perp_controller": PerformanceReport()}

        # Call get_all_reports
        self.orchestrator.get_all_reports()

        # Verify that the executor was processed
        self.assertIn("perp_executor_id", self.orchestrator.executors_ids_position_held)
        self.assertEqual(len(self.orchestrator.positions_held["perp_controller"]), 1)

        # Verify the position side logic was applied (CLOSE action should use opposite side)
        position = self.orchestrator.positions_held["perp_controller"][0]
        self.assertEqual(position.side, TradeType.SELL)  # Opposite of BUY due to CLOSE action

    def _build_position_hold_executor(self, executor_id, connector_name, trading_pair, side,
                                      trade_type, base, quote, position_action=None):
        """Helper to build a mock executor that ends as a POSITION_HOLD."""
        from hummingbot.strategy_v2.executors.order_executor.data_types import ExecutionStrategy, OrderExecutorConfig

        config_kwargs = dict(
            timestamp=1234, trading_pair=trading_pair, connector_name=connector_name,
            side=side, amount=base, execution_strategy=ExecutionStrategy.MARKET,
        )
        if position_action is not None:
            config_kwargs["position_action"] = position_action
        config = OrderExecutorConfig(**config_kwargs)
        config.id = executor_id

        executor = MagicMock()
        executor.executor_info = ExecutorInfo(
            id=executor_id, timestamp=1234, type="order_executor",
            status=RunnableStatus.TERMINATED, config=config,
            filled_amount_quote=quote, net_pnl_quote=Decimal(0), net_pnl_pct=Decimal(0),
            cum_fees_quote=Decimal(0), is_trading=False, is_active=False,
            custom_info={"held_position_orders": [
                {"client_order_id": f"{executor_id}_order", "executed_amount_base": base,
                 "executed_amount_quote": quote, "trade_type": trade_type,
                 "cumulative_fee_paid_quote": Decimal(0)}
            ]},
            close_type=CloseType.POSITION_HOLD,
            connector_name=connector_name,
            trading_pair=trading_pair,
        )
        return executor

    def _build_lp_volume_executor(self):
        config = LPExecutorConfig(
            id="lp_volume", timestamp=1234, connector_name="binance", trading_pair="ETH-USDT",
            lp_provider="orca/clmm", pool_address="test_pool", side=TradeType.RANGE,
            lower_price=Decimal("90"), upper_price=Decimal("110"),
            base_amount=Decimal("0.01"), quote_amount=Decimal("1"), keep_position=True,
        )
        executor = MagicMock(spec=LPExecutor)
        executor.config = config
        executor.is_active = False
        executor.executor_info = ExecutorInfo(
            id=config.id, timestamp=1234, type="lp_executor", config=config,
            status=RunnableStatus.TERMINATED, close_type=CloseType.POSITION_HOLD, controller_id="test",
            filled_amount_quote=Decimal("65"), net_pnl_quote=Decimal("7"), net_pnl_pct=Decimal("1"),
            cum_fees_quote=Decimal("0.01"), is_active=False, is_trading=False,
            custom_info={"held_position_orders": [{
                "client_order_id": "lp_net_conversion", "trade_type": "BUY",
                "executed_amount_base": Decimal("0.01"), "executed_amount_quote": Decimal("1"),
                "cumulative_fee_paid_quote": Decimal("0.01"), "lp_source": True, "lp_net_trade": True,
            }]},
        )
        return executor

    @patch.object(MarketsRecorder, "get_instance")
    def test_lp_volume_survives_position_hold_archival_and_reload(self, recorder_mock):
        """
        Upstream expected a realized profit of zero here, which leaves out the fee of 0.01. The fee is a
        cost, so the profit is -0.01: a position realizes its profit from the prices of its orders alone,
        and its summary and its database row keep the fees next to that profit. Only the report subtracts
        them, once, in the same way as PositionSummary.global_pnl_quote. The profit of an executor that is
        not held has its fees subtracted, too, so zero here would make a held position look better.

        The fee is reported once as well. The LP executor and its position both say it.

        The restarted bot finds only the executors that were written, and as they were written.
        """
        recorder = recorder_mock.return_value
        lp = self._build_lp_volume_executor()
        swap = self._build_position_hold_executor(
            "preparation", "binance", "ETH-USDT", TradeType.BUY, "BUY", Decimal("0.02"), Decimal("2"))
        swap.config = swap.executor_info.config
        swap.is_active = False
        self.mock_strategy.controllers = {"test": MagicMock()}
        self.mock_strategy.current_timestamp = 1234
        self.orchestrator.active_executors = {"test": [lp, swap]}
        self.orchestrator.positions_held = {"test": []}
        self.orchestrator.cached_performance = {"test": PerformanceReport()}

        lp.executor_info.status = RunnableStatus.RUNNING
        self.assertEqual(self.orchestrator.get_all_reports()["test"]["performance"].volume_traded, Decimal("67"))
        lp.executor_info.status = RunnableStatus.TERMINATED
        for _ in range(2):
            report = self.orchestrator.get_all_reports()["test"]["performance"]
            self.assertEqual(report.volume_traded, Decimal("67"))
            self.assertEqual(report.realized_pnl_quote, Decimal("-0.01"))
            self.assertEqual(report.cum_fees_quote, Decimal("0.01"))

        held = self.orchestrator.positions_held["test"][0]
        self.assertEqual(held.net_amount_base, Decimal("0.03"))
        self.assertEqual(held.buy_amount_quote, Decimal("3"))
        self.assertEqual(held.cum_fees_quote, Decimal("0.01"))
        self.assertEqual(held.volume_traded_quote, Decimal("2"))

        written = []
        recorder.store_or_update_executor.side_effect = (
            lambda executor: written.append(executor.executor_info.model_copy(deep=True)))
        for executor in (lp, swap):
            self.orchestrator.store_executor(StoreExecutorAction(controller_id="test", executor_id=executor.config.id))
            self.assertNotIn(executor, self.orchestrator.active_executors["test"])
            self.assertEqual(self.orchestrator.get_all_reports()["test"]["performance"].volume_traded, Decimal("67"))
        self.assertEqual(["lp_volume", "preparation"], [info.id for info in written])
        self.orchestrator.store_all_positions()
        saved_position = recorder.update_or_store_position.call_args.args[0]
        recorder.get_all_executors.return_value = written
        recorder.get_all_positions.return_value = [saved_position]

        restored = ExecutorOrchestrator(self.mock_strategy)
        for _ in range(2):
            report = restored.get_all_reports()["test"]["performance"]
            self.assertEqual(report.volume_traded, Decimal("67"))
            self.assertEqual(report.realized_pnl_quote, Decimal("-0.01"))
            self.assertEqual(report.cum_fees_quote, Decimal("0.01"))
        self.assertEqual(restored.positions_held["test"][0].net_amount_base, Decimal("0.03"))

    def test_lp_synthetic_net_trade_keeps_inventory_and_real_swap_volume(self):
        lp = self._build_lp_volume_executor()
        lp.executor_info.custom_info["held_position_orders"].append({
            "client_order_id": "real_swap", "trade_type": "BUY", "executed_amount_base": Decimal("0.02"),
            "executed_amount_quote": Decimal("2"), "cumulative_fee_paid_quote": Decimal("0.02"),
            "lp_source": True,
        })
        hold = PositionHold("binance", "ETH-USDT")
        for _ in range(2):
            hold.add_orders_from_executor(lp.executor_info)
        self.assertEqual(hold.volume_traded_quote, Decimal("2"))
        self.assertEqual(hold.net_amount_base, Decimal("0.03"))
        self.assertEqual(hold.avg_entry_price, Decimal("100"))
        self.assertEqual(hold.cum_fees_quote, Decimal("0.03"))

    def test_lp_volume_without_net_inventory_conversion(self):
        lp = self._build_lp_volume_executor()
        order = lp.executor_info.custom_info["held_position_orders"][0]
        order["executed_amount_base"] = Decimal("0")
        order["executed_amount_quote"] = Decimal("0")
        self.orchestrator.active_executors = {"test": [lp]}
        self.orchestrator.positions_held = {"test": []}
        report = self.orchestrator.get_all_reports()["test"]["performance"]
        self.assertEqual(report.volume_traded, Decimal("65"))
        self.assertEqual(self.orchestrator.positions_held["test"][0].net_amount_base, Decimal("0"))

    @patch.object(MarketsRecorder, "get_instance")
    def test_lp_non_hold_volume_and_pnl_survive_archival(self, recorder_mock):
        lp = self._build_lp_volume_executor()
        lp.executor_info.close_type = CloseType.COMPLETED
        self.orchestrator.active_executors = {"test": [lp]}
        for stage in ("completed", "archived"):
            with self.subTest(stage=stage):
                report = self.orchestrator.get_all_reports()["test"]["performance"]
                self.assertEqual(report.volume_traded, Decimal("65"))
                self.assertEqual(report.realized_pnl_quote, Decimal("7"))
            if stage == "completed":
                self.orchestrator.store_executor(StoreExecutorAction(controller_id="test", executor_id=lp.config.id))

    def test_oneway_perpetual_only_one_position_per_pair(self):
        """In ONEWAY mode, opposite-side executors must merge into a single net position."""
        from hummingbot.core.data_type.common import PositionAction, PositionMode

        mock_market = MagicMock()
        mock_market.position_mode = PositionMode.ONEWAY
        self.mock_strategy.connectors = {"binance_perpetual": mock_market}

        buy_executor = self._build_position_hold_executor(
            "oneway_buy", "binance_perpetual", "ETH-USDT", TradeType.BUY, "BUY",
            Decimal("5"), Decimal("1000"), position_action=PositionAction.OPEN)
        # A reducing SELL executor (opposite side) on the same pair
        sell_executor = self._build_position_hold_executor(
            "oneway_sell", "binance_perpetual", "ETH-USDT", TradeType.SELL, "SELL",
            Decimal("2"), Decimal("400"), position_action=PositionAction.CLOSE)

        self.orchestrator.active_executors = {"oneway_controller": [buy_executor, sell_executor]}
        self.orchestrator.positions_held = {"oneway_controller": []}
        self.orchestrator.executors_ids_position_held = []
        self.orchestrator.cached_performance = {"oneway_controller": PerformanceReport()}

        self.orchestrator.get_all_reports()

        # Both executors should collapse into a single net position
        positions = self.orchestrator.positions_held["oneway_controller"]
        self.assertEqual(len(positions), 1)
        position = positions[0]
        self.assertEqual(position.buy_amount_base, Decimal("5"))
        self.assertEqual(position.sell_amount_base, Decimal("2"))
        # Net is long 3 ETH
        summary = position.get_position_summary(Decimal("230"))
        self.assertEqual(summary.side, TradeType.BUY)
        self.assertEqual(summary.amount, Decimal("3"))

    def test_spot_only_one_position_per_pair(self):
        """In spot markets, opposite-side executors must merge into a single net position."""
        # Spot connector (no '_perpetual' suffix)
        buy_executor = self._build_position_hold_executor(
            "spot_buy", "binance", "ETH-USDT", TradeType.BUY, "BUY",
            Decimal("4"), Decimal("800"))
        sell_executor = self._build_position_hold_executor(
            "spot_sell", "binance", "ETH-USDT", TradeType.SELL, "SELL",
            Decimal("1"), Decimal("200"))

        self.orchestrator.active_executors = {"spot_controller": [buy_executor, sell_executor]}
        self.orchestrator.positions_held = {"spot_controller": []}
        self.orchestrator.executors_ids_position_held = []
        self.orchestrator.cached_performance = {"spot_controller": PerformanceReport()}

        self.orchestrator.get_all_reports()

        positions = self.orchestrator.positions_held["spot_controller"]
        self.assertEqual(len(positions), 1)
        self.assertEqual(positions[0].buy_amount_base, Decimal("4"))
        self.assertEqual(positions[0].sell_amount_base, Decimal("1"))

    def test_hedge_perpetual_allows_separate_long_and_short(self):
        """In HEDGE mode, a long and a short position can coexist for the same pair."""
        from hummingbot.core.data_type.common import PositionAction, PositionMode

        mock_market = MagicMock()
        mock_market.position_mode = PositionMode.HEDGE
        self.mock_strategy.connectors = {"binance_perpetual": mock_market}

        # Open long
        long_executor = self._build_position_hold_executor(
            "hedge_long", "binance_perpetual", "ETH-USDT", TradeType.BUY, "BUY",
            Decimal("5"), Decimal("1000"), position_action=PositionAction.OPEN)
        # Open short (independent position in hedge mode)
        short_executor = self._build_position_hold_executor(
            "hedge_short", "binance_perpetual", "ETH-USDT", TradeType.SELL, "SELL",
            Decimal("3"), Decimal("600"), position_action=PositionAction.OPEN)

        self.orchestrator.active_executors = {"hedge_controller": [long_executor, short_executor]}
        self.orchestrator.positions_held = {"hedge_controller": []}
        self.orchestrator.executors_ids_position_held = []
        self.orchestrator.cached_performance = {"hedge_controller": PerformanceReport()}

        self.orchestrator.get_all_reports()

        positions = self.orchestrator.positions_held["hedge_controller"]
        self.assertEqual(len(positions), 2)
        sides = {p.side for p in positions}
        self.assertEqual(sides, {TradeType.BUY, TradeType.SELL})

    def test_get_all_reports_with_existing_positions(self):
        """Test get_all_reports with existing positions to exercise find_existing_position logic"""
        # This tests lines 475-476,480-482,485,487 through high-level functionality

        # Create existing position
        existing_position = PositionHold("binance", "ETH-USDT", TradeType.BUY)
        existing_position.buy_amount_base = Decimal("2")
        existing_position.buy_amount_quote = Decimal("400")
        existing_position.net_amount_base = Decimal("2")
        existing_position.avg_entry_price = Decimal("200")
        existing_position.volume_traded_quote = Decimal("400")

        # Create executor that should add to existing position
        config = PositionExecutorConfig(
            timestamp=1234, trading_pair="ETH-USDT", connector_name="binance",
            side=TradeType.BUY, amount=Decimal(10), entry_price=Decimal(100),
        )
        config.id = "add_to_position_id"

        executor = MagicMock()
        executor.executor_info = ExecutorInfo(
            id="add_to_position_id", timestamp=1234, type="position_executor",
            status=RunnableStatus.TERMINATED, config=config,
            filled_amount_quote=Decimal(600), net_pnl_quote=Decimal(30), net_pnl_pct=Decimal(5),
            cum_fees_quote=Decimal(3), is_trading=False, is_active=False,
            custom_info={"held_position_orders": [
                {"client_order_id": "order_3", "executed_amount_base": Decimal("3"),
                 "executed_amount_quote": Decimal("600"), "trade_type": "BUY",
                 "cumulative_fee_paid_quote": Decimal("3")}
            ]},
            close_type=CloseType.POSITION_HOLD
        )
        # Since status=TERMINATED, is_done will be True

        # Set up orchestrator with existing position
        self.orchestrator.active_executors = {"existing_pos_controller": [executor]}
        self.orchestrator.positions_held = {"existing_pos_controller": [existing_position]}
        self.orchestrator.executors_ids_position_held = []
        self.orchestrator.cached_performance = {"existing_pos_controller": PerformanceReport()}

        # Call get_all_reports
        result = self.orchestrator.get_all_reports()

        # Verify that the executor was processed and added to existing position
        self.assertIn("add_to_position_id", self.orchestrator.executors_ids_position_held)
        self.assertEqual(len(self.orchestrator.positions_held["existing_pos_controller"]), 1)  # Still one position

        # Verify the existing position was updated
        self.assertEqual(existing_position.buy_amount_base, Decimal("5"))  # 2 + 3
        self.assertEqual(existing_position.buy_amount_quote, Decimal("1000"))  # 400 + 600
        self.assertEqual(existing_position.volume_traded_quote, Decimal("1000"))  # 400 + 600

        # Verify position appears in the report
        positions_in_report = result["existing_pos_controller"]["positions"]
        self.assertEqual(len(positions_in_report), 1)
        self.assertEqual(positions_in_report[0].amount, Decimal("5"))

    @patch("hummingbot.strategy_v2.executors.executor_orchestrator.MarketsRecorder.get_instance")
    def test_initialize_initial_positions_idempotent(self, mock_get_instance: MagicMock):
        """Test that initialize_initial_positions only creates positions once"""
        mock_markets_recorder = MagicMock(spec=MarketsRecorder)
        mock_get_instance.return_value = mock_markets_recorder
        mock_markets_recorder.get_all_executors.return_value = []
        mock_markets_recorder.get_all_positions.return_value = []

        from hummingbot.strategy_v2.models.position_config import InitialPositionConfig

        initial_positions = {
            "test_controller": [
                InitialPositionConfig(
                    connector_name="binance",
                    trading_pair="ETH-USDT",
                    amount=Decimal("2"),
                    side=TradeType.BUY
                ),
            ]
        }

        self.mock_strategy.controllers = {"test_controller": MagicMock()}

        orchestrator = ExecutorOrchestrator(
            strategy=self.mock_strategy,
            initial_positions_by_controller=initial_positions
        )

        # First call creates positions
        orchestrator.initialize_initial_positions()
        self.assertEqual(len(orchestrator.positions_held["test_controller"]), 1)

        # Second call should be a no-op (early return on line 254)
        orchestrator.initialize_initial_positions()
        self.assertEqual(len(orchestrator.positions_held["test_controller"]), 1)

    def test_position_hold_process_order_open_long(self):
        """Test _process_order opening a long position"""
        ph = PositionHold("binance", "ETH-USDT", TradeType.BUY)
        ph._process_order(is_buy=True, amount_base=Decimal("5"), amount_quote=Decimal("1000"))
        self.assertEqual(ph.net_amount_base, Decimal("5"))
        self.assertEqual(ph.avg_entry_price, Decimal("200"))

    def test_position_hold_process_order_open_short(self):
        """Test _process_order opening a short position"""
        ph = PositionHold("binance", "ETH-USDT", TradeType.SELL)
        ph._process_order(is_buy=False, amount_base=Decimal("3"), amount_quote=Decimal("600"))
        self.assertEqual(ph.net_amount_base, Decimal("-3"))
        self.assertEqual(ph.avg_entry_price, Decimal("200"))

    def test_position_hold_process_order_add_to_long(self):
        """Test _process_order adding to an existing long position"""
        ph = PositionHold("binance", "ETH-USDT", TradeType.BUY)
        ph._process_order(is_buy=True, amount_base=Decimal("2"), amount_quote=Decimal("400"))
        ph._process_order(is_buy=True, amount_base=Decimal("3"), amount_quote=Decimal("900"))
        self.assertEqual(ph.net_amount_base, Decimal("5"))
        self.assertEqual(ph.avg_entry_price, Decimal("260"))  # (400+900)/5

    def test_position_hold_process_order_partial_close_long(self):
        """Test _process_order partially closing a long position"""
        ph = PositionHold("binance", "ETH-USDT", TradeType.BUY)
        ph._process_order(is_buy=True, amount_base=Decimal("10"), amount_quote=Decimal("2000"))
        ph._process_order(is_buy=False, amount_base=Decimal("4"), amount_quote=Decimal("1000"))
        self.assertEqual(ph.net_amount_base, Decimal("6"))
        self.assertEqual(ph.avg_entry_price, Decimal("200"))
        self.assertEqual(ph.realized_pnl_quote, Decimal("200"))  # (250-200)*4

    def test_position_hold_process_order_full_close_long(self):
        """Test _process_order fully closing a long position"""
        ph = PositionHold("binance", "ETH-USDT", TradeType.BUY)
        ph._process_order(is_buy=True, amount_base=Decimal("5"), amount_quote=Decimal("1000"))
        ph._process_order(is_buy=False, amount_base=Decimal("5"), amount_quote=Decimal("1500"))
        self.assertEqual(ph.net_amount_base, Decimal("0"))
        self.assertEqual(ph.avg_entry_price, Decimal("0"))
        self.assertEqual(ph.realized_pnl_quote, Decimal("500"))

    def test_position_hold_process_order_flip_long_to_short(self):
        """Test _process_order flipping from long to short"""
        ph = PositionHold("binance", "ETH-USDT", TradeType.BUY)
        ph._process_order(is_buy=True, amount_base=Decimal("3"), amount_quote=Decimal("600"))
        ph._process_order(is_buy=False, amount_base=Decimal("5"), amount_quote=Decimal("1250"))
        self.assertEqual(ph.net_amount_base, Decimal("-2"))
        self.assertEqual(ph.avg_entry_price, Decimal("250"))
        self.assertEqual(ph.realized_pnl_quote, Decimal("150"))  # (250-200)*3

    def test_position_hold_process_order_partial_close_short(self):
        """Test _process_order partially closing a short position"""
        ph = PositionHold("binance", "ETH-USDT", TradeType.SELL)
        ph._process_order(is_buy=False, amount_base=Decimal("10"), amount_quote=Decimal("3000"))
        ph._process_order(is_buy=True, amount_base=Decimal("4"), amount_quote=Decimal("1000"))
        self.assertEqual(ph.net_amount_base, Decimal("-6"))
        self.assertEqual(ph.avg_entry_price, Decimal("300"))
        self.assertEqual(ph.realized_pnl_quote, Decimal("200"))  # (300-250)*4

    def test_position_hold_process_order_zero_amount(self):
        """Test _process_order with zero amount is a no-op"""
        ph = PositionHold("binance", "ETH-USDT", TradeType.BUY)
        ph._process_order(is_buy=True, amount_base=Decimal("0"), amount_quote=Decimal("0"))
        self.assertEqual(ph.net_amount_base, Decimal("0"))

    def test_position_hold_add_orders_no_held_position_orders(self):
        """Test add_orders_from_executor with missing held_position_orders logs warning"""
        ph = PositionHold("binance", "ETH-USDT", TradeType.BUY)
        config = PositionExecutorConfig(
            timestamp=1234, trading_pair="ETH-USDT", connector_name="binance",
            side=TradeType.BUY, amount=Decimal(10), entry_price=Decimal(100),
        )
        executor_info = ExecutorInfo(
            id="abcdefgh", timestamp=1234, type="position_executor",
            status=RunnableStatus.TERMINATED, config=config,
            filled_amount_quote=Decimal(0), net_pnl_quote=Decimal(0), net_pnl_pct=Decimal(0),
            cum_fees_quote=Decimal(0), is_trading=False, is_active=False,
            custom_info={},
            close_type=CloseType.POSITION_HOLD,
        )
        ph.add_orders_from_executor(executor_info)
        self.assertEqual(ph.net_amount_base, Decimal("0"))

    def test_position_hold_add_orders_duplicate_order_skipped(self):
        """Test add_orders_from_executor skips duplicate orders"""
        ph = PositionHold("binance", "ETH-USDT", TradeType.BUY)
        config = PositionExecutorConfig(
            timestamp=1234, trading_pair="ETH-USDT", connector_name="binance",
            side=TradeType.BUY, amount=Decimal(10), entry_price=Decimal(100),
        )
        orders = [{"client_order_id": "dup_order", "executed_amount_base": Decimal("5"),
                   "executed_amount_quote": Decimal("1000"), "trade_type": "BUY",
                   "cumulative_fee_paid_quote": Decimal("1")}]
        executor_info = ExecutorInfo(
            id="abcdefgh", timestamp=1234, type="position_executor",
            status=RunnableStatus.TERMINATED, config=config,
            filled_amount_quote=Decimal(1000), net_pnl_quote=Decimal(0), net_pnl_pct=Decimal(0),
            cum_fees_quote=Decimal(1), is_trading=False, is_active=False,
            custom_info={"held_position_orders": orders},
            close_type=CloseType.POSITION_HOLD,
        )
        ph.add_orders_from_executor(executor_info)
        self.assertEqual(ph.buy_amount_base, Decimal("5"))
        # Add same executor again - duplicate order should be skipped
        ph.add_orders_from_executor(executor_info)
        self.assertEqual(ph.buy_amount_base, Decimal("5"))  # unchanged

    def test_get_all_reports_oneway_position_mode(self):
        """Test that ONEWAY position mode returns None for position side (line 600)"""
        from hummingbot.core.data_type.common import PositionMode

        config = PositionExecutorConfig(
            timestamp=1234, trading_pair="ETH-USDT", connector_name="binance_perpetual",
            side=TradeType.BUY, amount=Decimal(10), entry_price=Decimal(100),
        )
        config.id = "oneway_executor_id"

        executor = MagicMock()
        executor.executor_info = ExecutorInfo(
            id="oneway_executor_id", timestamp=1234, type="position_executor",
            status=RunnableStatus.TERMINATED, config=config,
            filled_amount_quote=Decimal(1000), net_pnl_quote=Decimal(50), net_pnl_pct=Decimal(5),
            cum_fees_quote=Decimal(5), is_trading=False, is_active=False,
            custom_info={"held_position_orders": [
                {"client_order_id": "ow_order_1", "executed_amount_base": Decimal("5"),
                 "executed_amount_quote": Decimal("1000"), "trade_type": "BUY",
                 "cumulative_fee_paid_quote": Decimal("5")}
            ]},
            close_type=CloseType.POSITION_HOLD,
            connector_name="binance_perpetual",
            trading_pair="ETH-USDT"
        )

        mock_market = MagicMock()
        mock_market.position_mode = PositionMode.ONEWAY
        self.mock_strategy.connectors = {"binance_perpetual": mock_market}

        self.orchestrator.active_executors = {"oneway_ctrl": [executor]}
        self.orchestrator.positions_held = {"oneway_ctrl": []}
        self.orchestrator.executors_ids_position_held = []
        self.orchestrator.cached_performance = {"oneway_ctrl": PerformanceReport()}

        self.orchestrator.get_all_reports()

        # Position should be created with side=None (no side filtering in ONEWAY)
        self.assertEqual(len(self.orchestrator.positions_held["oneway_ctrl"]), 1)
        position = self.orchestrator.positions_held["oneway_ctrl"][0]
        self.assertIsNone(position.side)

    def test_get_all_reports_comprehensive_controller_aggregation(self):
        """Test get_all_reports aggregating controllers from different sources"""
        # This tests lines 545,548-549,552,557 comprehensively

        # Set up orchestrator with controllers spread across different data structures
        # Controller 1: Has active executors only
        self.orchestrator.active_executors = {"controller1": [MagicMock()]}

        # Controller 2: Has positions only
        position = PositionHold("binance", "BTC-USDT", TradeType.SELL)
        self.orchestrator.positions_held = {"controller2": [position]}

        # Controller 3: Has cached performance only
        self.orchestrator.cached_performance = {"controller3": PerformanceReport()}

        # Controller 4: Has multiple data types
        self.orchestrator.active_executors["controller4"] = [MagicMock()]
        self.orchestrator.positions_held["controller4"] = [PositionHold("binance", "ADA-USDT", TradeType.BUY)]
        self.orchestrator.cached_performance["controller4"] = PerformanceReport()

        # Call get_all_reports
        result = self.orchestrator.get_all_reports()

        # Verify all controllers are included
        expected_controllers = {"controller1", "controller2", "controller3", "controller4"}
        self.assertEqual(set(result.keys()), expected_controllers)

        # Verify each controller has the expected structure
        for controller_id in expected_controllers:
            self.assertIn("executors", result[controller_id])
            self.assertIn("positions", result[controller_id])
            self.assertIn("performance", result[controller_id])

        # Verify that controllers with no data have empty lists/reports
        self.assertEqual(len(result["controller1"]["positions"]), 0)
        self.assertEqual(len(result["controller2"]["executors"]), 0)
        self.assertEqual(len(result["controller3"]["executors"]), 0)
        self.assertEqual(len(result["controller3"]["positions"]), 0)

    # ---- Action ordering tests ----

    @patch.object(MarketsRecorder, "get_instance")
    def test_execute_actions_stop_before_create(self, markets_recorder_mock):
        """All stop actions must execute before any create actions."""
        markets_recorder_mock.return_value = MagicMock(spec=MarketsRecorder)
        call_order = []

        def mock_create(action):
            call_order.append("create")

        def mock_stop(action):
            call_order.append("stop")

        self.orchestrator.create_executor = mock_create
        self.orchestrator.stop_executor = mock_stop

        # Set up active executors so stop can find them (not needed with mock, but keep structure)
        config1 = PositionExecutorConfig(
            timestamp=1234, connector_name="binance", trading_pair="ETH-USDT",
            side=TradeType.BUY, entry_price=Decimal(100), amount=Decimal(10))
        config2 = PositionExecutorConfig(
            timestamp=1234, connector_name="binance", trading_pair="ETH-USDT",
            side=TradeType.SELL, entry_price=Decimal(100), amount=Decimal(10))

        # Mixed order: create, stop, create, stop
        actions = [
            CreateExecutorAction(executor_config=config1, controller_id="test"),
            StopExecutorAction(executor_id="ex1", controller_id="test"),
            CreateExecutorAction(executor_config=config2, controller_id="test"),
            StopExecutorAction(executor_id="ex2", controller_id="test"),
        ]
        self.orchestrator.execute_actions(actions)

        # All stops must come before all creates
        stop_indices = [i for i, v in enumerate(call_order) if v == "stop"]
        create_indices = [i for i, v in enumerate(call_order) if v == "create"]
        self.assertTrue(all(s < c for s in stop_indices for c in create_indices),
                        f"Stops must precede creates, got order: {call_order}")

    @patch.object(MarketsRecorder, "get_instance")
    def test_execute_actions_store_before_create(self, markets_recorder_mock):
        """Store actions must execute before create actions."""
        markets_recorder_mock.return_value = MagicMock(spec=MarketsRecorder)
        call_order = []

        def mock_create(action):
            call_order.append("create")

        def mock_store(action):
            call_order.append("store")

        self.orchestrator.create_executor = mock_create
        self.orchestrator.store_executor = mock_store

        config = PositionExecutorConfig(
            timestamp=1234, connector_name="binance", trading_pair="ETH-USDT",
            side=TradeType.BUY, entry_price=Decimal(100), amount=Decimal(10))

        actions = [
            CreateExecutorAction(executor_config=config, controller_id="test"),
            StoreExecutorAction(executor_id="ex1", controller_id="test"),
        ]
        self.orchestrator.execute_actions(actions)

        self.assertEqual(call_order, ["store", "create"])

    @patch.object(MarketsRecorder, "get_instance")
    def test_execute_actions_full_ordering(self, markets_recorder_mock):
        """Full ordering: stop → store → create regardless of input order."""
        markets_recorder_mock.return_value = MagicMock(spec=MarketsRecorder)
        call_order = []

        def mock_create(action):
            call_order.append("create")

        def mock_stop(action):
            call_order.append("stop")

        def mock_store(action):
            call_order.append("store")

        self.orchestrator.create_executor = mock_create
        self.orchestrator.stop_executor = mock_stop
        self.orchestrator.store_executor = mock_store

        config = PositionExecutorConfig(
            timestamp=1234, connector_name="binance", trading_pair="ETH-USDT",
            side=TradeType.BUY, entry_price=Decimal(100), amount=Decimal(10))

        # Deliberately scrambled order
        actions = [
            CreateExecutorAction(executor_config=config, controller_id="test"),
            StoreExecutorAction(executor_id="ex_store", controller_id="test"),
            StopExecutorAction(executor_id="ex_stop", controller_id="test"),
            CreateExecutorAction(executor_config=config, controller_id="test"),
        ]
        self.orchestrator.execute_actions(actions)

        self.assertEqual(call_order, ["stop", "store", "create", "create"])

    @patch.object(MarketsRecorder, "get_instance")
    def test_preflight_budget_drops_overallocated_action(self, markets_recorder_mock):
        """Budget preflight drops the second action when balance is insufficient for both."""
        markets_recorder_mock.return_value = MagicMock(spec=MarketsRecorder)

        # Set up a mock budget checker that zeros out the second candidate
        mock_budget_checker = MagicMock()
        call_count = [0]

        def mock_adjust(candidate, all_or_none=False):
            call_count[0] += 1
            if call_count[0] == 1:
                # First action survives
                return candidate
            else:
                # Second action gets zeroed out
                candidate.amount = Decimal("0")
                return candidate

        mock_budget_checker.adjust_candidate_and_lock_available_collateral = mock_adjust
        mock_budget_checker.reset_locked_collateral = MagicMock()

        mock_connector = MagicMock()
        mock_connector.budget_checker = mock_budget_checker
        self.mock_strategy.connectors = {"binance": mock_connector}

        config1 = PositionExecutorConfig(
            timestamp=1234, connector_name="binance", trading_pair="ETH-USDT",
            side=TradeType.BUY, entry_price=Decimal(100), amount=Decimal(50))
        config2 = PositionExecutorConfig(
            timestamp=1234, connector_name="binance", trading_pair="ETH-USDT",
            side=TradeType.BUY, entry_price=Decimal(100), amount=Decimal(50))

        actions = [
            CreateExecutorAction(executor_config=config1, controller_id="test"),
            CreateExecutorAction(executor_config=config2, controller_id="test"),
        ]

        with self.assertLogs(level="INFO") as log:
            result = self.orchestrator._preflight_budget_check(actions)

        self.assertEqual(len(result), 1)
        self.assertIs(result[0], actions[0])
        # Verify log message mentions dropped action
        self.assertTrue(any("dropped 1 action" in msg for msg in log.output))

    @patch.object(MarketsRecorder, "get_instance")
    def test_preflight_budget_allows_affordable_actions(self, markets_recorder_mock):
        """Both actions survive when budget is sufficient for both."""
        markets_recorder_mock.return_value = MagicMock(spec=MarketsRecorder)

        mock_budget_checker = MagicMock()
        mock_budget_checker.adjust_candidate_and_lock_available_collateral = lambda candidate, all_or_none=False: candidate
        mock_budget_checker.reset_locked_collateral = MagicMock()

        mock_connector = MagicMock()
        mock_connector.budget_checker = mock_budget_checker
        self.mock_strategy.connectors = {"binance": mock_connector}

        config1 = PositionExecutorConfig(
            timestamp=1234, connector_name="binance", trading_pair="ETH-USDT",
            side=TradeType.BUY, entry_price=Decimal(100), amount=Decimal(10))
        config2 = PositionExecutorConfig(
            timestamp=1234, connector_name="binance", trading_pair="ETH-USDT",
            side=TradeType.BUY, entry_price=Decimal(100), amount=Decimal(10))

        actions = [
            CreateExecutorAction(executor_config=config1, controller_id="test"),
            CreateExecutorAction(executor_config=config2, controller_id="test"),
        ]

        result = self.orchestrator._preflight_budget_check(actions)
        self.assertEqual(len(result), 2)

    @patch.object(MarketsRecorder, "get_instance")
    def test_preflight_budget_separate_connectors(self, markets_recorder_mock):
        """Actions on different connectors are budgeted independently."""
        markets_recorder_mock.return_value = MagicMock(spec=MarketsRecorder)

        # Set up two connectors, each with its own budget checker
        mock_budget_checker_a = MagicMock()
        mock_budget_checker_a.adjust_candidate_and_lock_available_collateral = lambda candidate, all_or_none=False: candidate
        mock_budget_checker_a.reset_locked_collateral = MagicMock()

        mock_budget_checker_b = MagicMock()
        mock_budget_checker_b.adjust_candidate_and_lock_available_collateral = lambda candidate, all_or_none=False: candidate
        mock_budget_checker_b.reset_locked_collateral = MagicMock()

        mock_connector_a = MagicMock()
        mock_connector_a.budget_checker = mock_budget_checker_a
        mock_connector_b = MagicMock()
        mock_connector_b.budget_checker = mock_budget_checker_b

        self.mock_strategy.connectors = {
            "binance": mock_connector_a,
            "coinbase": mock_connector_b,
        }

        config_a = PositionExecutorConfig(
            timestamp=1234, connector_name="binance", trading_pair="ETH-USDT",
            side=TradeType.BUY, entry_price=Decimal(100), amount=Decimal(100))
        config_b = PositionExecutorConfig(
            timestamp=1234, connector_name="coinbase", trading_pair="ETH-USDT",
            side=TradeType.BUY, entry_price=Decimal(100), amount=Decimal(100))

        actions = [
            CreateExecutorAction(executor_config=config_a, controller_id="test"),
            CreateExecutorAction(executor_config=config_b, controller_id="test"),
        ]

        result = self.orchestrator._preflight_budget_check(actions)
        self.assertEqual(len(result), 2)

    @patch.object(MarketsRecorder, "get_instance")
    def test_preflight_budget_exception_drops_action_fail_closed(self, markets_recorder_mock):
        """If budget checker raises an exception, the action is DROPPED (fail-closed)."""
        markets_recorder_mock.return_value = MagicMock(spec=MarketsRecorder)

        mock_budget_checker = MagicMock()
        mock_budget_checker.adjust_candidate_and_lock_available_collateral = MagicMock(
            side_effect=RuntimeError("budget checker error"))
        mock_budget_checker.reset_locked_collateral = MagicMock()

        mock_connector = MagicMock()
        mock_connector.budget_checker = mock_budget_checker
        self.mock_strategy.connectors = {"binance": mock_connector}

        config = PositionExecutorConfig(
            timestamp=1234, connector_name="binance", trading_pair="ETH-USDT",
            side=TradeType.BUY, entry_price=Decimal(100), amount=Decimal(10))

        actions = [CreateExecutorAction(executor_config=config, controller_id="test")]

        with self.assertLogs(level="WARNING") as log:
            result = self.orchestrator._preflight_budget_check(actions)

        self.assertEqual(len(result), 0)
        self.assertTrue(any("Budget preflight failed" in msg for msg in log.output))
        self.assertTrue(any("fail-closed" in msg for msg in log.output))

    # ---- Fix 4: Cross-cycle shutdown-in-flight awareness tests ----

    @patch.object(MarketsRecorder, "get_instance")
    def test_cross_cycle_deferral(self, markets_recorder_mock):
        """Cycle 1: stop a SELL executor. Mark it as SHUTTING_DOWN.
        Cycle 2: create for same connector/pair/side is deferred."""
        markets_recorder_mock.return_value = MagicMock(spec=MarketsRecorder)

        config_sell = PositionExecutorConfig(
            timestamp=1234, connector_name="binance", trading_pair="ETH-USDT",
            side=TradeType.SELL, entry_price=Decimal(100), amount=Decimal(10))
        config_sell_id = config_sell.id

        # Create a mock executor for the SELL side
        sell_executor = MagicMock(spec=PositionExecutor)
        sell_executor.config = config_sell
        sell_executor.is_closed = False
        sell_executor.early_stop = MagicMock()
        # After stop, executor transitions to SHUTTING_DOWN
        sell_executor.status = RunnableStatus.SHUTTING_DOWN

        self.orchestrator.active_executors["test"] = [sell_executor]
        self.orchestrator.cached_performance["test"] = PerformanceReport()

        # --- Cycle 1: Stop the sell executor ---
        stop_actions = [StopExecutorAction(executor_id=config_sell_id, controller_id="test")]
        self.orchestrator.execute_actions(stop_actions)

        # Verify the key was recorded in shutdown-in-flight
        key = ("binance", "ETH-USDT", TradeType.SELL)
        self.assertIn(key, self.orchestrator._shutdown_in_flight_keys)

        # --- Cycle 2: Try to create a new SELL executor for same connector/pair ---
        create_config = PositionExecutorConfig(
            timestamp=1235, connector_name="binance", trading_pair="ETH-USDT",
            side=TradeType.SELL, entry_price=Decimal(105), amount=Decimal(5))

        # Track whether create_executor is called
        self.orchestrator.create_executor = MagicMock()

        create_actions = [CreateExecutorAction(executor_config=create_config, controller_id="test")]
        self.orchestrator.execute_actions(create_actions)

        # The create must have been deferred (not executed)
        self.orchestrator.create_executor.assert_not_called()

    @patch.object(MarketsRecorder, "get_instance")
    def test_deferral_release(self, markets_recorder_mock):
        """After executor transitions out of SHUTTING_DOWN, creates proceed normally."""
        markets_recorder_mock.return_value = MagicMock(spec=MarketsRecorder)

        config_sell = PositionExecutorConfig(
            timestamp=1234, connector_name="binance", trading_pair="ETH-USDT",
            side=TradeType.SELL, entry_price=Decimal(100), amount=Decimal(10))

        # Create a mock executor that WAS shutting down but has now terminated
        sell_executor = MagicMock(spec=PositionExecutor)
        sell_executor.config = config_sell
        sell_executor.status = RunnableStatus.TERMINATED  # No longer shutting down

        self.orchestrator.active_executors["test"] = [sell_executor]
        self.orchestrator.cached_performance["test"] = PerformanceReport()

        # Manually seed the shutdown-in-flight key (as if Cycle 1 stop happened)
        key = ("binance", "ETH-USDT", TradeType.SELL)
        self.orchestrator._shutdown_in_flight_keys[key] = time.time()

        # Now try to create for the same key
        create_config = PositionExecutorConfig(
            timestamp=1235, connector_name="binance", trading_pair="ETH-USDT",
            side=TradeType.SELL, entry_price=Decimal(105), amount=Decimal(5))

        self.orchestrator.create_executor = MagicMock()

        create_actions = [CreateExecutorAction(executor_config=create_config, controller_id="test")]
        self.orchestrator.execute_actions(create_actions)

        # The create must proceed since executor is no longer SHUTTING_DOWN
        self.orchestrator.create_executor.assert_called_once()

        # The key should have been cleaned up from tracking
        self.assertNotIn(key, self.orchestrator._shutdown_in_flight_keys)

    @patch.object(MarketsRecorder, "get_instance")
    def test_completed_shutdown_tracking_cleanup(self, markets_recorder_mock):
        """An old key with no shutting-down executor no longer defers creates."""
        markets_recorder_mock.return_value = MagicMock(spec=MarketsRecorder)

        self.orchestrator.cached_performance["test"] = PerformanceReport()
        self.orchestrator.active_executors["test"] = []

        # Seed a stale shutdown-in-flight key (older than 30 seconds)
        key = ("binance", "ETH-USDT", TradeType.SELL)
        self.orchestrator._shutdown_in_flight_keys[key] = time.time() - 60.0  # 60s ago

        create_config = PositionExecutorConfig(
            timestamp=1235, connector_name="binance", trading_pair="ETH-USDT",
            side=TradeType.SELL, entry_price=Decimal(105), amount=Decimal(5))

        self.orchestrator.create_executor = MagicMock()

        create_actions = [CreateExecutorAction(executor_config=create_config, controller_id="test")]
        self.orchestrator.execute_actions(create_actions)

        # The stale key should have been cleaned up before create processing
        self.assertNotIn(key, self.orchestrator._shutdown_in_flight_keys)

        # The create must proceed since the key was cleaned up
        self.orchestrator.create_executor.assert_called_once()

    def test_delayed_shutdown_defers_creates_without_expiry_or_seeded_key(self):
        for connector in ("kraken", "nonkyc"):
            for seed_key in (True, False):
                with self.subTest(connector=connector, seed_key=seed_key):
                    config = PositionExecutorConfig(
                        timestamp=1234, connector_name=connector, trading_pair="ETH-USDT",
                        side=TradeType.BUY, entry_price=Decimal(100), amount=Decimal(1))
                    executor = MagicMock(spec=PositionExecutor)
                    executor.config = config
                    executor.status = RunnableStatus.SHUTTING_DOWN
                    self.orchestrator.active_executors = {"test": [executor]}
                    key = (connector, "ETH-USDT", TradeType.BUY)
                    self.orchestrator._shutdown_in_flight_keys = (
                        {key: time.time() - 1000} if seed_key else {})
                    self.orchestrator.create_executor = MagicMock()
                    action = CreateExecutorAction(executor_config=config, controller_id="test")
                    with patch.object(self.orchestrator, "_preflight_budget_check", side_effect=lambda actions: actions):
                        self.orchestrator.execute_actions([action])
                        self.orchestrator.execute_actions([action])
                        self.orchestrator.create_executor.assert_not_called()
                        self.assertIn(key, self.orchestrator._shutdown_in_flight_keys)
                        executor.status = RunnableStatus.TERMINATED
                        self.orchestrator.execute_actions([action])
                        self.orchestrator.create_executor.assert_called_once_with(action)

    @patch.object(MarketsRecorder, "get_instance")
    def test_no_false_deferral(self, markets_recorder_mock):
        """Creates for a side with no shutdown-in-flight proceed immediately."""
        markets_recorder_mock.return_value = MagicMock(spec=MarketsRecorder)

        self.orchestrator.cached_performance["test"] = PerformanceReport()
        self.orchestrator.active_executors["test"] = []

        # No shutdown-in-flight keys at all
        self.assertEqual(len(self.orchestrator._shutdown_in_flight_keys), 0)

        create_config = PositionExecutorConfig(
            timestamp=1235, connector_name="binance", trading_pair="ETH-USDT",
            side=TradeType.BUY, entry_price=Decimal(100), amount=Decimal(10))

        self.orchestrator.create_executor = MagicMock()

        create_actions = [CreateExecutorAction(executor_config=create_config, controller_id="test")]
        self.orchestrator.execute_actions(create_actions)

        # The create must proceed without deferral
        self.orchestrator.create_executor.assert_called_once()

    @patch.object(MarketsRecorder, "get_instance")
    def test_no_false_deferral_different_side(self, markets_recorder_mock):
        """Creates for BUY side are NOT deferred when only SELL side has shutdown-in-flight."""
        markets_recorder_mock.return_value = MagicMock(spec=MarketsRecorder)

        self.orchestrator.cached_performance["test"] = PerformanceReport()

        # Executor still shutting down on SELL side
        sell_executor = MagicMock(spec=PositionExecutor)
        sell_config = PositionExecutorConfig(
            timestamp=1234, connector_name="binance", trading_pair="ETH-USDT",
            side=TradeType.SELL, entry_price=Decimal(100), amount=Decimal(10))
        sell_executor.config = sell_config
        sell_executor.status = RunnableStatus.SHUTTING_DOWN
        self.orchestrator.active_executors["test"] = [sell_executor]

        # Shutdown-in-flight for SELL only
        sell_key = ("binance", "ETH-USDT", TradeType.SELL)
        self.orchestrator._shutdown_in_flight_keys[sell_key] = time.time()

        # Create for BUY side (different from the shutting-down SELL side)
        buy_config = PositionExecutorConfig(
            timestamp=1235, connector_name="binance", trading_pair="ETH-USDT",
            side=TradeType.BUY, entry_price=Decimal(100), amount=Decimal(10))

        self.orchestrator.create_executor = MagicMock()

        create_actions = [CreateExecutorAction(executor_config=buy_config, controller_id="test")]
        self.orchestrator.execute_actions(create_actions)

        # BUY create must proceed even though SELL is shutting down
        self.orchestrator.create_executor.assert_called_once()

    @patch.object(MarketsRecorder, "get_instance")
    def test_budget_preflight_exception_drops_action(self, markets_recorder_mock):
        """When budget preflight raises an exception, the action should be DROPPED (fail-closed)."""
        markets_recorder_mock.return_value = MagicMock(spec=MarketsRecorder)

        mock_budget_checker = MagicMock()
        mock_budget_checker.adjust_candidate_and_lock_available_collateral = MagicMock(
            side_effect=RuntimeError("test error"))
        mock_budget_checker.reset_locked_collateral = MagicMock()

        mock_connector = MagicMock()
        mock_connector.budget_checker = mock_budget_checker
        self.mock_strategy.connectors = {"binance": mock_connector}

        config = PositionExecutorConfig(
            timestamp=1234, connector_name="binance", trading_pair="ETH-USDT",
            side=TradeType.BUY, entry_price=Decimal("100"), amount=Decimal("1"))
        action = CreateExecutorAction(executor_config=config, controller_id="test")

        result = self.orchestrator._preflight_budget_check([action])
        # Action should be dropped, not surviving
        self.assertEqual(0, len(result))
