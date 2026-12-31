"""The contract between the order executor and the range inventory ladder.

The executor reports amounts and native fees together, both while the tracker has
the order and after it ends. Exercise that report with a real order tracker and
check the ladder's sampling and repeated booking of the same fill.
"""
import sys
import tempfile
from decimal import Decimal
from pathlib import Path
from test.hummingbot.strategy_v2.executors.order_executor.test_terminal_exposure import (
    ExecutorOnAConnectorTestCase,
    a_config,
)
from unittest.mock import MagicMock, PropertyMock, patch

_CTRL_DIR = Path(__file__).resolve().parents[4] / "controllers" / "market_making"
if str(_CTRL_DIR) not in sys.path:
    sys.path.insert(0, str(_CTRL_DIR))

from hummingbot.core.data_type.in_flight_order import OrderState  # noqa: E402
from hummingbot.core.data_type.trade_fee import TradeFeeBase  # noqa: E402
from hummingbot.strategy_v2.executors.order_executor.data_types import ExecutionStrategy  # noqa: E402
from hummingbot.strategy_v2.executors.order_executor.order_executor import OrderExecutor  # noqa: E402
from hummingbot.strategy_v2.models.base import RunnableStatus  # noqa: E402
from hummingbot.strategy_v2.models.executors import CloseType  # noqa: E402

from range_inventory_ladder import RangeInventoryLadderConfig, RangeInventoryLadderController  # noqa: E402


class TestTheLadderReadsARealOrderExecutor(ExecutorOnAConnectorTestCase):
    """Every fill is at a price of 100 and costs a fee of 0.04 USDT."""

    def setUp(self):
        super().setUp()
        market_data = MagicMock()
        market_data.time.return_value = 1000.0
        market_data.get_connector.side_effect = lambda _: self.connector
        self.ladder = RangeInventoryLadderController(
            RangeInventoryLadderConfig(
                id="ladder-contract",
                controller_name="range_inventory_ladder",
                controller_type="market_making",
                connector_name="binance",
                trading_pair="ETH-USDT",
                total_amount_quote=Decimal("300"),
                max_fund_value_quote=Decimal("1000"),
                buy_prices=[Decimal("100"), Decimal("95")],
                buy_amounts_pct=[Decimal("1"), Decimal("1")],
                sell_prices=[Decimal("110"), Decimal("115")],
                sell_amounts_pct=[Decimal("1"), Decimal("1")],
                min_order_quote=Decimal("5"),
                fee_rate=Decimal("0.01"),  # its estimate differs from every real fee here
            ),
            market_data_provider=market_data,
            actions_queue=MagicMock(),
        )
        self.ladder._emit_structured = MagicMock()
        state_dir = tempfile.TemporaryDirectory()
        self.addCleanup(state_dir.cleanup)
        state_path = patch.object(
            RangeInventoryLadderController, "state_path", new_callable=PropertyMock,
            return_value=Path(state_dir.name) / "state.json")
        state_path.start()
        self.addCleanup(state_path.stop)
        self.ladder._state = {
            "initialized": True,
            "owned_quote": "300",
            "owned_base": "0",
            "seed_value_quote": "300",
            "initial_managed_quote": "300",
            "initial_claimed_base_amount": "0",
            "initial_reference_price": "105",
            "reserve_quote_balance": "0",
            "reserve_base_balance": "0",
            "tracked_fill_executor_ids": [],
        }
        self.ladder._state_loaded = True
        self.ladder.positions_held = []

    def connect(self, connector_class, **kwargs):
        super().connect(connector_class, **kwargs)
        self.connector.in_flight_orders = self.tracker.active_orders  # as ExchangePyBase has it

    async def a_rung(self) -> OrderExecutor:
        """The executor of a ladder level, with its order for 1 ETH open on the exchange."""
        config = a_config(
            id="rung", execution_strategy=ExecutionStrategy.LIMIT, price=Decimal("100"), level_id="buy_0")
        executor = OrderExecutor(self.strategy, config, update_interval=0, max_retries=2)
        executor._status = RunnableStatus.RUNNING
        executor.register_events()
        await self.poll(executor)
        self.track("OID-BUY-1")
        await self.update("OID-BUY-1", OrderState.OPEN)
        return executor

    def assert_sampled(self, executor, base, quote, fees, from_live_order):
        info = executor.executor_info
        self.assertEqual(from_live_order, self.ladder._get_executor_in_flight_order(info) is not None)
        sampled = self.ladder._sample_order_execution(info, "USDT", "ETH")
        self.assertEqual((Decimal(base), Decimal(quote), Decimal(fees)), sampled[:3])

    def assert_booked(self, executor, base, quote_spent):
        """What the ladder owns after booking the executor, twice."""
        for _ in range(2):
            self.ladder.executors_info = [executor.executor_info]
            self.ladder._book_fills_from_orders()
            self.assertEqual(Decimal(base), Decimal(self.ladder._state["owned_base"]))
            self.assertEqual(Decimal("300") - Decimal(quote_spent), Decimal(self.ladder._state["owned_quote"]))

    async def test_a_partial_fill_and_then_the_completion(self):
        executor = await self.a_rung()
        self.assert_sampled(executor, "0", "0", "0", from_live_order=True)

        self.fill("OID-BUY-1", Decimal("0.4"))
        self.assert_sampled(executor, "0.4", "40", "0.04", from_live_order=True)
        self.assert_booked(executor, "0.4", quote_spent="40.04")

        self.fill("OID-BUY-1", Decimal("0.6"), trade="T2")
        self.assert_sampled(executor, "1", "100", "0.08", from_live_order=True)
        await self.update("OID-BUY-1", OrderState.FILLED)

        self.assertEqual(CloseType.POSITION_HOLD, executor.close_type)
        self.assertEqual("OID-BUY-1", executor.get_custom_info()["order_id"])
        self.assert_sampled(executor, "1", "100", "0.08", from_live_order=False)
        self.assert_booked(executor, "1", quote_spent="100.08")

    async def test_a_cancel_after_a_partial_fill(self):
        """How the ladder refreshes a level: it stops the executor, which cancels its order."""
        executor = await self.a_rung()
        self.fill("OID-BUY-1", Decimal("0.4"))
        executor.early_stop()
        await self.poll(executor)
        self.assert_sampled(executor, "0.4", "40", "0.04", from_live_order=True)
        self.assert_booked(executor, "0.4", quote_spent="40.04")

        await self.update("OID-BUY-1", OrderState.CANCELED)
        self.assertIsNone(executor.get_custom_info()["order_id"])
        self.assert_sampled(executor, "0.4", "40", "0.04", from_live_order=False)

        await self.poll(executor)
        self.assertEqual(CloseType.POSITION_HOLD, executor.close_type)
        self.assert_sampled(executor, "0.4", "40", "0.04", from_live_order=False)
        self.assert_booked(executor, "0.4", quote_spent="40.04")

    async def test_a_cancel_after_a_partial_fill_ends_the_single_order(self):
        config = a_config(id="rung", execution_strategy=ExecutionStrategy.LIMIT, price=Decimal("100"),
                          level_id="buy_100", single_order=True)
        last_look = self.strategy.controllers[config.controller_id].may_send_order
        last_look.return_value = True
        executor = OrderExecutor(self.strategy, config, update_interval=0)
        executor._status = RunnableStatus.RUNNING
        executor.register_events()
        await self.poll(executor)
        self.track("OID-BUY-1")
        await self.update("OID-BUY-1", OrderState.OPEN)
        self.fill("OID-BUY-1", Decimal("0.4"))
        self.assert_booked(executor, "0.4", quote_spent="40.04")
        await self.update("OID-BUY-1", OrderState.CANCELED)
        await executor.control_task()
        last_look.assert_called_once_with(config)
        self.assertEqual({"OID-BUY-1": Decimal("1")}, self.placed)
        self.assertEqual("OID-BUY-1", executor.get_custom_info()["order_id"])
        self.assertEqual("cancelled", executor.get_custom_info()["order_end"])
        self.assertEqual(CloseType.POSITION_HOLD, executor.close_type)
        self.assert_sampled(executor, "0.4", "40", "0.04", from_live_order=False)
        self.assert_booked(executor, "0.4", quote_spent="40.04")

    async def test_a_forced_stop_with_the_order_still_open(self):
        executor = await self.a_rung()
        self.fill("OID-BUY-1", Decimal("0.4"))

        executor.force_stop_with_position_hold()

        self.assertEqual([("OID-BUY-1", "0.4")], self.held(executor))
        self.assert_sampled(executor, "0.4", "40", "0.04", from_live_order=True)
        self.tracker.stop_tracking_order("OID-BUY-1")
        self.assert_sampled(executor, "0.4", "40", "0.04", from_live_order=False)
        self.assert_booked(executor, "0.4", quote_spent="40.04")

    async def test_a_fee_that_cannot_be_converted(self):
        """A missing conversion rate leaves the SOL charge in its own token."""
        executor = await self.a_rung()
        self.fill("OID-BUY-1", Decimal("0.4"))
        with patch.object(TradeFeeBase, "_get_exchange_rate", side_effect=ValueError("no rate")):
            self.fill("OID-BUY-1", Decimal("0.6"), trade="T2", fee_token="SOL")
            await self.update("OID-BUY-1", OrderState.FILLED)

            self.assertIsNone(executor.get_custom_info()["cum_fees_quote"])
            self.assertEqual({"USDT": "0.04", "SOL": "0.04"}, executor.get_custom_info()["native_fees"])
            self.assert_sampled(executor, "1", "100", "0.04", from_live_order=False)
            self.assert_booked(executor, "1", quote_spent="100.04")

        # The position has counted the order without that fee, so a rate that is back changes nothing.
        with patch.object(TradeFeeBase, "_get_exchange_rate", return_value=Decimal("1")):
            self.assertIsNone(executor.get_custom_info()["cum_fees_quote"])
            self.assert_sampled(executor, "1", "100", "0.04", from_live_order=False)
            self.assert_booked(executor, "1", quote_spent="100.04")

    async def test_a_rate_that_changes_after_the_completion(self):
        """The fee was converted when the order filled. The ladder never takes a higher one back."""
        executor = await self.a_rung()
        self.fill("OID-BUY-1", Decimal("0.4"))
        with patch.object(TradeFeeBase, "_get_exchange_rate", return_value=Decimal("1")):
            self.fill("OID-BUY-1", Decimal("0.6"), trade="T2", fee_token="SOL")
            await self.update("OID-BUY-1", OrderState.FILLED)
            self.assertEqual(Decimal("0.08"), executor.get_custom_info()["cum_fees_quote"])
            self.assert_sampled(executor, "1", "100", "0.04", from_live_order=False)
            self.assert_booked(executor, "1", quote_spent="100.04")

        no_rate = dict(side_effect=ValueError("no rate"))
        for rate in (no_rate, dict(return_value=Decimal("5")), no_rate, dict(return_value=Decimal("1"))):
            with self.subTest(rate), patch.object(TradeFeeBase, "_get_exchange_rate", **rate):
                self.assertEqual(Decimal("0.08"), executor.get_custom_info()["cum_fees_quote"])
                self.assert_sampled(executor, "1", "100", "0.04", from_live_order=False)
                self.assert_booked(executor, "1", quote_spent="100.04")

    async def test_a_fill_that_is_reported_after_the_executor_ended(self):
        executor = await self.a_rung()
        self.fill("OID-BUY-1", Decimal("0.4"))
        executor.early_stop()
        await self.poll(executor)
        await self.update("OID-BUY-1", OrderState.CANCELED)
        await self.poll(executor)
        self.assertEqual(RunnableStatus.TERMINATED, executor.status)
        self.assert_booked(executor, "0.4", quote_spent="40.04")

        self.fill("OID-BUY-1", Decimal("0.2"), trade="T2")

        self.assertEqual([("OID-BUY-1", "0.6")], self.held(executor))
        self.assert_sampled(executor, "0.6", "60", "0.08", from_live_order=False)
        self.assert_booked(executor, "0.6", quote_spent="60.08")
