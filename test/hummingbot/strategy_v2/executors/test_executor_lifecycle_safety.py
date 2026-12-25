"""Executor lifecycle safety tests (V2 strategy fixes phase 1 — findings A1, A4, B6-position, A2).

Under test:
- OrderExecutor shutdown watchdog retains ownership and listeners during delayed
  cancellation, then finishes when the connector confirms closure.
- OrderExecutor completed-event handling when the connector already evicted the
  InFlightOrder (TrackedOrder.order is None): no AttributeError, held inventory recorded.
- PositionExecutor enforces the retry ceiling in SHUTTING_DOWN, so a close order that
  can never fill terminates FAILED instead of retrying forever.
- ExecutorOrchestrator.stop(): a raising executor_info or a raising store cannot skip
  position/executor persistence.
"""
import asyncio
import unittest
from decimal import Decimal
from test.isolated_asyncio_wrapper_test_case import IsolatedAsyncioWrapperTestCase
from test.logger_mixin_for_test import LoggerMixinForTest
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

from hummingbot.connector.exchange_py_base import ExchangePyBase
from hummingbot.connector.markets_recorder import MarketsRecorder
from hummingbot.connector.trading_rule import TradingRule
from hummingbot.core.data_type.common import OrderType, TradeType
from hummingbot.core.data_type.in_flight_order import InFlightOrder, OrderState
from hummingbot.core.event.events import BuyOrderCompletedEvent, OrderCancelledEvent
from hummingbot.data_feed.market_data_provider import MarketDataProvider
from hummingbot.strategy.strategy_v2_base import StrategyV2Base
from hummingbot.strategy_v2.executors.executor_orchestrator import ExecutorOrchestrator, PositionHold
from hummingbot.strategy_v2.executors.order_executor.data_types import ExecutionStrategy, OrderExecutorConfig
from hummingbot.strategy_v2.executors.order_executor.order_executor import OrderExecutor
from hummingbot.strategy_v2.executors.position_executor.data_types import PositionExecutorConfig
from hummingbot.strategy_v2.executors.position_executor.position_executor import PositionExecutor
from hummingbot.strategy_v2.models.base import RunnableStatus
from hummingbot.strategy_v2.models.executor_actions import StoreExecutorAction
from hummingbot.strategy_v2.models.executors import CloseType, TrackedOrder
from hummingbot.strategy_v2.models.executors_info import ExecutorInfo


def create_mock_strategy():
    market = MagicMock()
    market_info = MagicMock()
    market_info.market = market

    strategy = MagicMock(spec=StrategyV2Base)
    type(strategy).market_info = PropertyMock(return_value=market_info)
    type(strategy).trading_pair = PropertyMock(return_value="ETH-USDT")
    strategy.buy.side_effect = ["OID-BUY-1", "OID-BUY-2", "OID-BUY-3"]
    strategy.sell.side_effect = ["OID-SELL-1", "OID-SELL-2", "OID-SELL-3"]
    strategy.cancel.return_value = None
    connector = MagicMock(spec=ExchangePyBase)
    type(connector).trading_rules = PropertyMock(return_value={"ETH-USDT": TradingRule(trading_pair="ETH-USDT")})
    strategy.connectors = {
        "binance": connector,
    }
    strategy.market_data_provider = MagicMock(spec=MarketDataProvider)
    strategy.market_data_provider.get_price_by_type = MagicMock(return_value=Decimal(230))
    strategy.controllers = {}
    strategy.markets = {"binance": {"ETH-USDT", "BTC-USDT"}}
    return strategy


def make_in_flight_order(order_id: str, state: OrderState) -> InFlightOrder:
    return InFlightOrder(
        client_order_id=order_id,
        trading_pair="ETH-USDT",
        order_type=OrderType.LIMIT,
        trade_type=TradeType.BUY,
        price=Decimal("100"),
        amount=Decimal("1"),
        creation_timestamp=1640001112.223,
        initial_state=state,
    )


class TestOrderExecutorShutdownWatchdog(IsolatedAsyncioWrapperTestCase, LoggerMixinForTest):
    def setUp(self) -> None:
        super().setUp()
        self.strategy = create_mock_strategy()
        self.strategy.current_timestamp = 1000.0

    def build_executor(self) -> OrderExecutor:
        config = OrderExecutorConfig(
            id="test",
            timestamp=123,
            side=TradeType.BUY,
            connector_name="binance",
            trading_pair="ETH-USDT",
            amount=Decimal("1"),
            price=Decimal("100"),
            execution_strategy=ExecutionStrategy.LIMIT,
        )
        executor = OrderExecutor(self.strategy, config, update_interval=0.5)
        self.set_loggers(loggers=[executor.logger()])
        executor._status = RunnableStatus.SHUTTING_DOWN
        executor.get_in_flight_order = MagicMock(return_value=None)
        return executor

    @patch.object(OrderExecutor, "_sleep", new_callable=AsyncMock)
    async def test_lost_cancel_confirmation_keeps_ownership_after_timeout(self, _):
        executor = self.build_executor()
        executor._order = TrackedOrder("OID-OPEN")
        executor._order.order = make_in_flight_order("OID-OPEN", OrderState.OPEN)

        await executor.control_shutdown_process()
        # The cancel was (re-)issued and the executor keeps waiting inside the window.
        self.strategy.cancel.assert_called_once()
        self.assertEqual(RunnableStatus.SHUTTING_DOWN, executor.status)

        # The cancel confirmation never arrives; past the timeout the watchdog fires.
        self.strategy.current_timestamp = 1000.0 + OrderExecutor._SHUTDOWN_TIMEOUT_S + 1
        await executor.control_shutdown_process()
        self.assertEqual(RunnableStatus.SHUTTING_DOWN, executor.status)
        self.assertIsNone(executor.close_type)
        self.assertEqual("OID-OPEN", executor.executor_info.custom_info["order_id"])
        self.strategy.connectors["binance"].remove_listener.assert_not_called()
        self.assertTrue(self.is_partially_logged("WARNING", "may still be live on the exchange"))
        # Several watchdog windows and an exhausted placement retry counter cannot
        # release ownership or start a replacement while the cancel is unresolved.
        executor._current_retries = executor._max_retries + 1
        self.strategy.current_timestamp += 1000
        await executor.control_task()
        self.assertEqual(RunnableStatus.SHUTTING_DOWN, executor.status)
        self.assertEqual(3, self.strategy.cancel.call_count)
        self.strategy.buy.assert_not_called()

        executor.process_order_canceled_event(None, None, OrderCancelledEvent(
            timestamp=self.strategy.current_timestamp, order_id="OID-OPEN"))
        await executor.control_task()
        self.assertEqual(RunnableStatus.TERMINATED, executor.status)
        self.assertEqual(CloseType.EARLY_STOP, executor.close_type)

    @patch.object(OrderExecutor, "_sleep", new_callable=AsyncMock)
    async def test_late_cancel_with_partial_fill_holds_inventory_once_confirmed(self, _):
        executor = self.build_executor()
        order = make_in_flight_order("OID-PART", OrderState.PARTIALLY_FILLED)
        order.executed_amount_base = Decimal("0.4")
        order.executed_amount_quote = Decimal("40")
        executor._order = TrackedOrder("OID-PART")
        executor._order.order = order

        await executor.control_shutdown_process()
        self.assertEqual(RunnableStatus.SHUTTING_DOWN, executor.status)

        self.strategy.current_timestamp = 1000.0 + OrderExecutor._SHUTDOWN_TIMEOUT_S + 1
        await executor.control_shutdown_process()
        self.assertEqual(RunnableStatus.SHUTTING_DOWN, executor.status)
        self.assertEqual([], executor._held_position_orders)
        self.assertIsNone(executor.close_type)
        # Additional fills arriving while cancellation is delayed must be included.
        order.executed_amount_base = Decimal("0.6")
        order.executed_amount_quote = Decimal("60")
        event = OrderCancelledEvent(timestamp=self.strategy.current_timestamp, order_id="OID-PART")
        executor.process_order_canceled_event(None, None, event)
        executor.process_order_canceled_event(None, None, event)
        await executor.control_shutdown_process()
        await executor.control_shutdown_process()
        self.assertEqual(RunnableStatus.TERMINATED, executor.status)
        self.assertEqual(CloseType.POSITION_HOLD, executor.close_type)
        self.assertEqual(1, len(executor._held_position_orders))
        self.assertEqual("0.6", executor._held_position_orders[0]["executed_amount_base"])
        self.assertTrue(self.is_partially_logged("WARNING", "may still be live on the exchange"))

    @patch.object(OrderExecutor, "_sleep", new_callable=AsyncMock)
    async def test_missing_tracker_entry_retains_ownership_and_reattaches_after_recovery(self, _):
        executor = self.build_executor()
        executor._order = TrackedOrder("OID-PENDING")

        await executor.control_shutdown_process()
        self.assertEqual(RunnableStatus.SHUTTING_DOWN, executor.status)

        self.strategy.current_timestamp = 1000.0 + OrderExecutor._SHUTDOWN_TIMEOUT_S + 1
        await executor.control_shutdown_process()
        self.assertEqual(RunnableStatus.SHUTTING_DOWN, executor.status)
        self.assertEqual("OID-PENDING", executor.executor_info.custom_info["order_id"])
        self.strategy.connectors["binance"].remove_listener.assert_not_called()
        order = make_in_flight_order("OID-PENDING", OrderState.OPEN)
        executor.get_in_flight_order.return_value = order
        await executor.control_shutdown_process()
        self.strategy.cancel.assert_called_once()
        # Terminal state polling also completes shutdown if the cancel callback was missed.
        order.current_state = OrderState.CANCELED
        await executor.control_shutdown_process()
        self.assertEqual(RunnableStatus.TERMINATED, executor.status)
        self.assertEqual(CloseType.EARLY_STOP, executor.close_type)

    @patch.object(OrderExecutor, "_sleep", new_callable=AsyncMock)
    async def test_late_full_fill_after_timeout_is_preserved_once(self, _):
        executor = self.build_executor()
        order = make_in_flight_order("OID-FILL", OrderState.OPEN)
        executor._order = TrackedOrder(order.client_order_id)
        executor._order.order = order
        await executor.control_shutdown_process()
        self.strategy.current_timestamp += 100
        await executor.control_shutdown_process()
        order.executed_amount_base = Decimal("1")
        order.executed_amount_quote = Decimal("100")
        order.current_state = OrderState.FILLED
        # The connector has already evicted the order; keep the attached fill data.
        event = BuyOrderCompletedEvent(timestamp=1100, order_id=order.client_order_id,
                                       base_asset="ETH", quote_asset="USDT",
                                       base_asset_amount=Decimal("1"), quote_asset_amount=Decimal("100"),
                                       order_type=OrderType.LIMIT)
        executor.process_order_completed_event(None, None, event)
        executor.process_order_completed_event(None, None, event)
        await executor.control_shutdown_process()
        self.assertEqual(RunnableStatus.TERMINATED, executor.status)
        self.assertEqual(CloseType.POSITION_HOLD, executor.close_type)
        self.assertEqual(1, len(executor._held_position_orders))
        self.assertEqual("100", executor._held_position_orders[0]["executed_amount_quote"])

    @patch.object(OrderExecutor, "_sleep", new_callable=AsyncMock)
    async def test_cancel_reattaches_partial_fills_before_next_shutdown_poll(self, _):
        executor = self.build_executor()
        executor._order = TrackedOrder("OID-LATE")
        await executor.control_shutdown_process()
        self.strategy.current_timestamp += 100
        await executor.control_shutdown_process()
        order = make_in_flight_order("OID-LATE", OrderState.CANCELED)
        order.executed_amount_base = Decimal("0.4")
        order.executed_amount_quote = Decimal("40")
        executor.get_in_flight_order.return_value = order
        executor.process_order_canceled_event(None, None, OrderCancelledEvent(
            timestamp=self.strategy.current_timestamp, order_id=order.client_order_id))
        await executor.control_shutdown_process()
        self.assertEqual(CloseType.POSITION_HOLD, executor.close_type)
        self.assertEqual("0.4", executor._held_position_orders[0]["executed_amount_base"])

    @patch.object(OrderExecutor, "_sleep", new_callable=AsyncMock)
    async def test_shutdown_warning_is_throttled(self, _):
        executor = self.build_executor()
        executor._order = TrackedOrder("OID-PENDING")
        with patch.object(executor.logger(), "warning") as warning:
            for now in (1000, 1031, 1037, 1062):
                self.strategy.current_timestamp = now
                await executor.control_shutdown_process()
            self.assertEqual(2, warning.call_count)
        self.assertEqual(RunnableStatus.SHUTTING_DOWN, executor.status)

    async def test_exhausted_placement_retries_stop_before_submitting_another_order(self):
        executor = self.build_executor()
        executor._status = RunnableStatus.RUNNING
        executor._current_retries = executor._max_retries + 1
        await executor.control_task()
        self.strategy.buy.assert_not_called()
        self.assertEqual(RunnableStatus.TERMINATED, executor.status)

    @patch.object(OrderExecutor, "_sleep", new_callable=AsyncMock)
    async def test_no_force_stop_within_timeout(self, _):
        executor = self.build_executor()
        executor._order = TrackedOrder("OID-PENDING")

        await executor.control_shutdown_process()
        self.strategy.current_timestamp = 1000.0 + OrderExecutor._SHUTDOWN_TIMEOUT_S - 1
        await executor.control_shutdown_process()
        self.assertEqual(RunnableStatus.SHUTTING_DOWN, executor.status)

    @patch.object(OrderExecutor, "get_in_flight_order", MagicMock(return_value=None))
    def test_completed_event_with_evicted_order_does_not_raise(self):
        executor = self.build_executor()
        executor._status = RunnableStatus.RUNNING
        executor._order = TrackedOrder("OID-DONE")  # connector evicted the order: .order stays None
        event = BuyOrderCompletedEvent(
            timestamp=1234.0,
            order_id="OID-DONE",
            base_asset="ETH",
            quote_asset="USDT",
            base_asset_amount=Decimal("1"),
            quote_asset_amount=Decimal("100"),
            order_type=OrderType.LIMIT,
        )
        executor.process_order_completed_event("mock", MagicMock(), event)
        self.assertEqual(CloseType.POSITION_HOLD, executor.close_type)
        self.assertEqual(RunnableStatus.TERMINATED, executor.status)
        self.assertEqual(1, len(executor._held_position_orders))
        held = executor._held_position_orders[0]
        self.assertEqual("OID-DONE", held["client_order_id"])
        # The event is the only record of the fill: its amounts reach the hold and the reports.
        self.assertEqual("BUY", held["trade_type"])
        self.assertEqual(("1", "100"), (held["executed_amount_base"], held["executed_amount_quote"]))
        info = executor.get_custom_info()
        self.assertEqual(
            (Decimal("1"), Decimal("100")), (info["filled_amount_base"], info["filled_amount_quote"]))
        # It says nothing about the fee, and neither does the hold.
        self.assertNotIn("cumulative_fee_paid_quote", held)

    @patch.object(OrderExecutor, "_sleep", new_callable=AsyncMock)
    async def test_shutdown_with_evicted_partial_fills_does_not_raise(self, _):
        # _partial_filled_orders entries whose InFlightOrder was evicted must not raise
        # in the held-inventory serialization either.
        executor = self.build_executor()
        executor._order = None
        executor._partial_filled_orders = [TrackedOrder("OID-EVICTED")]

        await executor.control_shutdown_process()
        self.assertEqual(RunnableStatus.TERMINATED, executor.status)
        self.assertEqual(CloseType.POSITION_HOLD, executor.close_type)
        self.assertEqual("OID-EVICTED", executor._held_position_orders[0]["client_order_id"])


class TestPositionExecutorShutdownRetries(IsolatedAsyncioWrapperTestCase, LoggerMixinForTest):
    def setUp(self) -> None:
        super().setUp()
        self.strategy = create_mock_strategy()
        self.strategy.current_timestamp = 1000.0

    def build_executor(self) -> PositionExecutor:
        config = PositionExecutorConfig(
            timestamp=1234,
            connector_name="binance",
            trading_pair="ETH-USDT",
            side=TradeType.BUY,
            entry_price=Decimal("100"),
            amount=Decimal("1"),
        )
        executor = PositionExecutor(self.strategy, config)
        self.set_loggers(loggers=[executor.logger()])
        executor._status = RunnableStatus.SHUTTING_DOWN
        executor.close_type = CloseType.STOP_LOSS
        return executor

    @patch("hummingbot.strategy_v2.executors.position_executor.position_executor.get_structured_logger")
    @patch.object(PositionExecutor, "_sleep", new_callable=AsyncMock)
    @patch.object(PositionExecutor, "control_close_order", new_callable=AsyncMock)
    @patch.object(PositionExecutor, "open_and_close_volume_match", MagicMock(return_value=False))
    @patch.object(PositionExecutor, "all_orders_completed", MagicMock(return_value=True))
    async def test_wedged_close_order_terminates_at_retry_ceiling(self, close_order_mock, _, __):
        executor = self.build_executor()
        executor._current_retries = executor._max_retries

        await executor.control_shutdown_process()
        close_order_mock.assert_not_called()
        self.assertEqual(RunnableStatus.TERMINATED, executor.status)
        self.assertEqual(CloseType.FAILED, executor.close_type)
        self.assertTrue(self.is_partially_logged("ERROR", "may remain open on the exchange"))

    @patch("hummingbot.strategy_v2.executors.position_executor.position_executor.get_structured_logger")
    @patch.object(PositionExecutor, "_sleep", new_callable=AsyncMock)
    @patch.object(PositionExecutor, "control_close_order", new_callable=AsyncMock)
    @patch.object(PositionExecutor, "open_and_close_volume_match", MagicMock(return_value=False))
    @patch.object(PositionExecutor, "all_orders_completed", MagicMock(return_value=True))
    async def test_close_keeps_retrying_below_ceiling(self, close_order_mock, _, __):
        executor = self.build_executor()
        executor._current_retries = executor._max_retries - 2

        await executor.control_shutdown_process()
        close_order_mock.assert_called_once()
        self.assertEqual(RunnableStatus.SHUTTING_DOWN, executor.status)
        self.assertEqual(executor._max_retries - 1, executor._current_retries)


class _RaisingInfoExecutor:
    """
    An executor whose executor_info computation raises (e.g. a NaN path in PnL).

    Its status raises, too. It used to have none, which is the same for the stop: whatever an executor
    is asked for can raise, and it has to be told to stop all the same.
    """

    def __init__(self):
        self.is_closed = False
        self.early_stop_calls = 0
        self.config = MagicMock()
        self.config.id = "raising"

    def early_stop(self, keep_position: bool = False):
        self.early_stop_calls += 1

    @property
    def status(self):
        raise RuntimeError("boom: there is no status")

    @property
    def executor_info(self):
        raise RuntimeError("boom: executor_info computation failed")


class _BrokenExecutor(_RaisingInfoExecutor):
    """Nothing about it works, except that its control loop can be ended."""

    def __init__(self):
        self.config = MagicMock()
        self.config.id = "broken"
        self.stop = MagicMock()

    @property
    def is_closed(self):
        raise RuntimeError("boom: closed or not")

    def early_stop(self, keep_position: bool = False):
        raise RuntimeError("boom: early_stop")

    def force_stop_with_position_hold(self):
        raise RuntimeError("boom: force_stop_with_position_hold")


class _ExecutorWithoutId(_BrokenExecutor):
    """It does not even say who it is, and every line that is logged about it asks for that."""

    class _Config:
        @property
        def id(self):
            raise RuntimeError("boom: there is no ID")

    def __init__(self):
        super().__init__()
        self.config = self._Config()


class _ExecutorWithoutConfig(_BrokenExecutor):
    def __init__(self):
        self.stop = MagicMock()

    @property
    def config(self):
        raise RuntimeError("boom: there is no config")


class TestOrchestratorStopPersistence(unittest.TestCase):
    @patch.object(MarketsRecorder, "get_instance")
    def setUp(self, markets_recorder: MagicMock):
        markets_recorder.return_value = MagicMock(spec=MarketsRecorder)
        self.strategy = create_mock_strategy()
        self.strategy.current_timestamp = 1000.0
        self.orchestrator = ExecutorOrchestrator(strategy=self.strategy)

    @patch.object(ExecutorOrchestrator, "store_all_positions")
    @patch.object(ExecutorOrchestrator, "store_all_executors")
    def test_stop_with_raising_executor_info_still_stores(self, store_executors, store_positions):
        async def run():
            bad_executor = _RaisingInfoExecutor()
            self.orchestrator.active_executors["ctrl"] = [bad_executor]
            await self.orchestrator.stop()
            self.assertEqual(1, bad_executor.early_stop_calls)
            store_positions.assert_called_once()
            store_executors.assert_called_once()

        asyncio.run(run())

    @patch.object(MarketsRecorder, "get_instance")
    def test_a_broken_executor_keeps_no_other_one_from_being_stopped_and_stored(self, markets_recorder_mock):
        for broken_class in (_BrokenExecutor, _ExecutorWithoutId, _ExecutorWithoutConfig):
            with self.subTest(broken_class.__name__):
                recorder = markets_recorder_mock.return_value
                recorder.reset_mock()
                broken = broken_class()
                healthy = MagicMock(spec=PositionExecutor, is_closed=False, status=RunnableStatus.RUNNING)
                healthy.config = MagicMock(id="healthy")
                healthy.executor_info.is_done = False
                self.orchestrator.active_executors["ctrl"] = [broken, healthy]

                # The healthy one does not finish either, so every step of the stop has to read both.
                with patch("hummingbot.strategy_v2.executors.executor_orchestrator.asyncio.sleep", new=AsyncMock()):
                    asyncio.run(self.orchestrator.stop(max_executors_close_attempts=1))

                broken.stop.assert_called_once()
                healthy.early_stop.assert_called_once()
                healthy.force_stop_with_position_hold.assert_called_once()
                recorder.store_or_update_executor.assert_called_once_with(healthy)
                self.assertEqual({}, self.orchestrator.active_executors)

    @patch.object(ExecutorOrchestrator, "store_all_positions", MagicMock(side_effect=RuntimeError("db down")))
    @patch.object(ExecutorOrchestrator, "store_all_executors")
    def test_raising_position_store_does_not_skip_executor_store(self, store_executors):
        async def run():
            await self.orchestrator.stop()
            store_executors.assert_called_once()

        asyncio.run(run())

    @patch.object(MarketsRecorder, "get_instance")
    def test_store_all_positions_per_item_guard(self, markets_recorder_mock):
        recorder = MagicMock(spec=MarketsRecorder)
        markets_recorder_mock.return_value = recorder

        def make_position(trading_pair: str) -> PositionHold:
            position = PositionHold("binance", trading_pair, side=TradeType.BUY)
            executor_info = ExecutorInfo(
                id=f"id-{trading_pair}", timestamp=1234, type="position_executor",
                status=RunnableStatus.TERMINATED, config=PositionExecutorConfig(
                    timestamp=1234, trading_pair=trading_pair, connector_name="binance",
                    side=TradeType.BUY, amount=Decimal(10), entry_price=Decimal(100),
                ), net_pnl_pct=Decimal(0), net_pnl_quote=Decimal(0), cum_fees_quote=Decimal(0),
                filled_amount_quote=Decimal(100), is_active=False, is_trading=False,
                custom_info={"held_position_orders": [
                    {"order_id": "123", "amount": Decimal(10), "trade_type": "BUY",
                     "executed_amount_base": Decimal("10"), "executed_amount_quote": Decimal("2300"),
                     "cumulative_fee_paid_quote": Decimal(0)}]},
                controller_id="main",
            )
            position.add_orders_from_executor(executor_info)
            return position

        # First position's mid-price read raises (empty book at shutdown), second stores fine. The first used to
        # be skipped, and its fills were lost at the restart. What it holds is known without a price, so it is
        # stored as well.
        self.strategy.market_data_provider.get_price_by_type.side_effect = [
            EnvironmentError("Order book is empty"), Decimal(230)]
        self.orchestrator.positions_held = {"main": [make_position("ETH-USDT"), make_position("BTC-USDT")]}
        self.orchestrator.store_all_positions()
        stored = [call.args[0] for call in recorder.update_or_store_position.call_args_list]
        self.assertEqual(
            [("ETH-USDT", Decimal(10), Decimal(230), Decimal(2300)),
             ("BTC-USDT", Decimal(10), Decimal(230), Decimal(2300))],
            [(row.trading_pair, row.amount, row.breakeven_price, row.volume_traded_quote) for row in stored])

        # A row that cannot be written does not keep the next position from being stored.
        recorder.update_or_store_position.reset_mock()
        recorder.update_or_store_position.side_effect = [RuntimeError("db error"), None]
        self.strategy.market_data_provider.get_price_by_type.side_effect = [Decimal(230), Decimal(230)]
        self.orchestrator.positions_held = {"main": [make_position("ETH-USDT"), make_position("BTC-USDT")]}
        self.orchestrator.store_all_positions()
        self.assertEqual(
            ["ETH-USDT", "BTC-USDT"],
            [call.args[0].trading_pair for call in recorder.update_or_store_position.call_args_list])

    @patch.object(MarketsRecorder, "get_instance")
    def test_store_all_executors_per_item_guard(self, markets_recorder_mock):
        recorder = MagicMock(spec=MarketsRecorder)
        recorder.store_or_update_executor.side_effect = [RuntimeError("db error"), None]
        markets_recorder_mock.return_value = recorder

        def make_executor(executor_id: str) -> MagicMock:
            executor = MagicMock(spec=PositionExecutor)
            executor.config = MagicMock()
            executor.config.id = executor_id
            executor.config.controller_id = "ctrl"
            return executor

        self.orchestrator.active_executors["ctrl"] = [make_executor("a"), make_executor("b")]
        self.orchestrator.store_all_executors()
        self.assertEqual(2, recorder.store_or_update_executor.call_count)
        self.assertEqual({}, self.orchestrator.active_executors)

    @patch.object(MarketsRecorder, "get_instance")
    def test_an_executor_of_any_type_that_cannot_be_written_is_tried_again(self, markets_recorder_mock):
        """It was dropped from the reports then, and nothing counted it any more, not even after a restart."""
        write = markets_recorder_mock.return_value.store_or_update_executor
        write.side_effect = RuntimeError("db error")
        executors = []
        for executor_class in ExecutorOrchestrator._executor_mapping.values():
            executor = MagicMock(spec=executor_class, is_active=False, awaits_late_fills=False)
            executor.config = MagicMock(id=executor_class.__name__)
            if executor_class in ExecutorOrchestrator._EXECUTORS_ON_TWO_MARKETS:
                # Its row is made from its orders on each market. A mock of the class does not have them.
                executor._legs = (([], "binance"), ([], "binance"))
                executor.buying_market = executor.selling_market = MagicMock(
                    connector_name="binance", trading_pair="ETH-USDT")
                executor.maker_connector = executor.taker_connector = "binance"
                executor.maker_trading_pair = executor.taker_trading_pair = "ETH-USDT"
                executor.failed_orders = executor._failed_taker_orders = []
                executor._maker_orders = executor._taker_orders = []
            executors.append(executor)
        self.orchestrator.active_executors["ctrl"] = list(executors)

        def store_all():
            for executor in executors:
                self.orchestrator.execute_action(
                    StoreExecutorAction(controller_id="ctrl", executor_id=executor.config.id))

        with patch.object(ExecutorOrchestrator, "logger") as logger:
            # Each executor is logged at once, and then no more often than every five minutes.
            for seconds, times_logged in ((0, 1), (1, 1), (298, 1), (1, 2), (299, 2), (1, 3)):
                self.strategy.current_timestamp += seconds
                store_all()
                self.assertEqual(executors, self.orchestrator.active_executors["ctrl"])
                logged = [call.args[0] for call in logger.return_value.error.call_args_list]
                for executor in executors:
                    self.assertEqual(
                        times_logged, sum(f"Executor ID {executor.config.id} " in message for message in logged))

        write.side_effect = None
        store_all()
        self.assertEqual([], self.orchestrator.active_executors["ctrl"])


if __name__ == "__main__":
    unittest.main()
