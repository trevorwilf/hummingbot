"""Grid, DCA, TWAP, XEMM and arbitrage never end as FAILED while an order of theirs can fill, or has filled.

ExecutorBase.control_loop asks every executor after every turn whether its retries are used up. FAILED says that
nothing was traded, so each test here brings an executor to that limit, or to its end, with an order or a fill that it
owns. It then asks what was placed, how the executor ended, and which fills its record has.

The executors have a real order tracker and real events, only the exchange is missing. Two retries are allowed.
"""
import asyncio
from decimal import Decimal
from test.hummingbot.strategy_v2.executors.order_executor.test_terminal_exposure import (
    MANY_POLLS,
    ExecutorOnAConnectorTestCase,
)
from test.hummingbot.strategy_v2.executors.position_executor.test_orders_and_exposure import (
    PositionOnAConnectorTestCase,
)
from unittest.mock import AsyncMock, MagicMock, patch

from hummingbot.connector.exchange_py_base import ExchangePyBase
from hummingbot.core.data_type.common import OrderType, TradeType
from hummingbot.core.data_type.in_flight_order import OrderState, TradeUpdate
from hummingbot.core.data_type.trade_fee import (
    AddedToCostTradeFee,
    DeductedFromReturnsTradeFee,
    TokenAmount,
    TradeFeeBase,
)
from hummingbot.core.event.events import BuyOrderCompletedEvent, MarketOrderFailureEvent, OrderFilledEvent
from hummingbot.core.rate_oracle.rate_oracle import RateOracle
from hummingbot.strategy_v2.executors.arbitrage_executor.arbitrage_executor import ArbitrageExecutor
from hummingbot.strategy_v2.executors.arbitrage_executor.data_types import ArbitrageExecutorConfig
from hummingbot.strategy_v2.executors.data_types import ConnectorPair
from hummingbot.strategy_v2.executors.dca_executor.data_types import DCAExecutorConfig, DCAMode
from hummingbot.strategy_v2.executors.dca_executor.dca_executor import DCAExecutor
from hummingbot.strategy_v2.executors.executor_orchestrator import PositionHold
from hummingbot.strategy_v2.executors.grid_executor.data_types import GridExecutorConfig
from hummingbot.strategy_v2.executors.grid_executor.grid_executor import GridExecutor
from hummingbot.strategy_v2.executors.position_executor.data_types import TrailingStop, TripleBarrierConfig
from hummingbot.strategy_v2.executors.twap_executor.data_types import TWAPExecutorConfig, TWAPMode
from hummingbot.strategy_v2.executors.twap_executor.twap_executor import TWAPExecutor
from hummingbot.strategy_v2.executors.xemm_executor.data_types import XEMMExecutorConfig
from hummingbot.strategy_v2.executors.xemm_executor.xemm_executor import XEMMExecutor
from hummingbot.strategy_v2.models.base import RunnableStatus
from hummingbot.strategy_v2.models.executors import CloseType


def a_grid_config(**overrides) -> GridExecutorConfig:
    """A grid of one level, which buys 1 ETH at 100 and sells it at 102."""
    fields = dict(
        id="test-grid",
        timestamp=1000.0,
        connector_name="binance",
        trading_pair="ETH-USDT",
        side=TradeType.BUY,
        start_price=Decimal("90"),
        end_price=Decimal("110"),
        limit_price=Decimal("0"),
        total_amount_quote=Decimal("100"),
        min_order_amount_quote=Decimal("50"),
        triple_barrier_config=TripleBarrierConfig(
            take_profit=Decimal("0.02"), open_order_type=OrderType.LIMIT, take_profit_order_type=OrderType.LIMIT),
    )
    fields.update(overrides)
    return GridExecutorConfig(**fields)


class OtherExecutorsTestCase(PositionOnAConnectorTestCase):
    def setUp(self):
        super().setUp()
        no_sleep = MagicMock(sleep=AsyncMock())
        self.start_patch(patch.object(GridExecutor, "_sleep", new_callable=AsyncMock))
        self.start_patch(patch("hummingbot.strategy_v2.executors.dca_executor.dca_executor.asyncio", no_sleep))
        self.start_patch(patch("hummingbot.strategy_v2.executors.twap_executor.twap_executor.asyncio", no_sleep))

    def start_patch(self, patcher):
        patcher.start()
        self.addCleanup(patcher.stop)

    @staticmethod
    def running(executor):
        executor._status = RunnableStatus.RUNNING
        executor.register_events()
        return executor

    def a_grid(self, **config) -> GridExecutor:
        return self.running(GridExecutor(self.strategy, a_grid_config(**config), update_interval=0, max_retries=2))

    def a_dca(self, amounts=("100",), prices=("100",)) -> DCAExecutor:
        return self.running(DCAExecutor(self.strategy, DCAExecutorConfig(
            id="test-dca", timestamp=1000.0, connector_name="binance", trading_pair="ETH-USDT", side=TradeType.BUY,
            amounts_quote=[Decimal(amount) for amount in amounts], prices=[Decimal(price) for price in prices],
            mode=DCAMode.MAKER), update_interval=0, max_retries=2))

    def a_twap(self, **config) -> TWAPExecutor:
        """Buys for 100 USDT now, and for 100 USDT after 100 seconds."""
        fields = dict(
            id="test-twap", timestamp=1000.0, connector_name="binance", trading_pair="ETH-USDT", side=TradeType.BUY,
            total_amount_quote=Decimal("200"), total_duration=100, order_interval=100, mode=TWAPMode.TAKER)
        fields.update(config)
        return self.running(
            TWAPExecutor(self.strategy, TWAPExecutorConfig(**fields), update_interval=0, max_retries=2))

    async def drop_it_while_a_filled_answer_waits(self, order_id, filled=None):
        """
        The exchange has called the order filled, and the connector still waits for its fills when it loses the order
        and drops it. Only after that the answer sets the state of the order that the executor has.
        """
        self.tracker.TRADE_FILLS_WAIT_TIMEOUT = 0.01
        order = await self.open(order_id)
        answer = asyncio.ensure_future(self.update(order_id, OrderState.FILLED))
        await asyncio.sleep(0)
        if filled is not None:
            self.fill(order_id, filled)
        await self.lose(order_id)
        await self.drop(order_id)
        await answer
        self.assertEqual(OrderState.FILLED, order.current_state)

    def assert_is_waiting(self, executor):
        self.assertEqual(RunnableStatus.SHUTTING_DOWN, executor.status)

    def assert_held_totals(self, executor, volume, fees):
        """The executor and the position it leaves behind report the same volume and the same fees."""
        info, position = executor.executor_info, self.position_of(executor)
        self.assertEqual((Decimal(volume), Decimal(fees)), (position.volume_traded_quote, position.cum_fees_quote))
        self.assertEqual((Decimal(volume), Decimal(fees)), (info.filled_amount_quote, info.cum_fees_quote))

    @staticmethod
    def a_rate(rate):
        """Whatever has to be converted finds this rate."""
        return patch.object(TradeFeeBase, "_get_exchange_rate", return_value=Decimal(rate))


class OneMarketTests:
    """What grid, DCA and TWAP have in common. Each of them buys 1 ETH at 100 first. The classes below run these."""

    async def an_executor_with_an_order(self):
        executor = self.create()
        await self.poll(executor)
        self.assert_placed()
        return executor

    async def test_the_limit_with_an_order_that_has_filled_partly(self):
        """It is cancelled, and the executor waits for the answer. What had filled by then is held."""
        executor = await self.an_executor_with_an_order()
        await self.open("OID-BUY-1")
        self.fill("OID-BUY-1", "0.4")
        executor._current_retries = 3

        await self.poll(executor, MANY_POLLS)

        self.assert_is_waiting(executor)
        self.assertGreater(self.strategy.cancel.call_count, 0)
        self.fill("OID-BUY-1", "0.1", trade="MORE")
        await self.update("OID-BUY-1", OrderState.CANCELED)
        await self.poll(executor)
        self.assert_placed()
        self.assert_ended(executor, CloseType.POSITION_HOLD, held=[("OID-BUY-1", "0.5")])
        position = self.position_of(executor)
        self.assertEqual(Decimal("0.5"), position.net_amount_base)
        self.assertEqual(Decimal("50"), position.volume_traded_quote)
        self.assertEqual(Decimal("0.08"), position.cum_fees_quote)
        self.assert_held_totals(executor, volume="50", fees="0.08")

    async def test_a_fee_is_converted_at_the_rate_of_its_fill(self):
        """0.04 SOL at 2 USDT. What a SOL costs later changes neither the report nor the held position."""
        executor = await self.an_executor_with_an_order()
        await self.open("OID-BUY-1")
        with self.a_rate("2"):
            ExecutorOnAConnectorTestCase.fill(self, "OID-BUY-1", Decimal("0.4"), fee_token="SOL")
        with self.a_rate("5"):
            executor.early_stop(keep_position=True)
            await self.update("OID-BUY-1", OrderState.CANCELED)
            await self.poll(executor)

            self.assert_ended(executor, CloseType.POSITION_HOLD, held=[("OID-BUY-1", "0.4")])
            self.assert_held_totals(executor, volume="40", fees="0.08")

    async def test_the_limit_with_a_filled_order(self):
        executor = await self.an_executor_with_an_order()
        await self.complete("OID-BUY-1")
        executor._current_retries = 3

        executor.evaluate_max_retries()

        self.assert_ended(executor, CloseType.POSITION_HOLD, held=[("OID-BUY-1", "1")])

    async def test_the_limit_with_an_order_that_has_not_filled(self):
        """Only once the order is known to have ended is it true that nothing was traded."""
        executor = await self.an_executor_with_an_order()
        await self.open("OID-BUY-1")
        executor._current_retries = 3

        await self.poll(executor, MANY_POLLS)

        self.assert_is_waiting(executor)
        await self.update("OID-BUY-1", OrderState.CANCELED)
        await self.poll(executor)
        self.assert_placed()
        self.assert_ended(executor, CloseType.FAILED)

    async def test_a_lost_order_is_not_replaced_until_the_connector_drops_it(self):
        executor = await self.an_executor_with_an_order()
        await self.open("OID-BUY-1")
        await self.lose("OID-BUY-1")

        await self.poll(executor, 10)

        self.assert_placed()
        self.assertEqual(RunnableStatus.RUNNING, executor.status)
        await self.drop("OID-BUY-1")
        await self.poll(executor)
        self.assert_placed(OID_BUY_2="1")

    async def test_a_dropped_order_without_a_fill_is_replaced_although_a_late_answer_calls_it_filled(self):
        executor = await self.an_executor_with_an_order()
        await self.drop_it_while_a_filled_answer_waits("OID-BUY-1")

        await self.poll(executor)

        self.assert_placed(OID_BUY_2="1")

    async def test_a_lost_order_that_fills_is_the_position(self):
        executor = await self.an_executor_with_an_order()
        await self.open("OID-BUY-1")
        await self.lose("OID-BUY-1")
        self.fill("OID-BUY-1", "1")

        executor.early_stop(keep_position=True)
        await self.poll(executor)

        self.assert_placed()
        self.assert_ended(executor, CloseType.POSITION_HOLD, held=[("OID-BUY-1", "1")])

    async def test_a_stop_that_keeps_the_position_waits_for_the_cancel(self):
        executor = await self.an_executor_with_an_order()
        await self.open("OID-BUY-1")
        self.fill("OID-BUY-1", "0.4")

        executor.early_stop(keep_position=True)
        await self.poll(executor, 3)

        self.assert_is_waiting(executor)
        await self.update("OID-BUY-1", OrderState.CANCELED)
        await self.poll(executor)
        self.assert_placed()
        self.assert_ended(executor, CloseType.POSITION_HOLD, held=[("OID-BUY-1", "0.4")])

        executor.early_stop()
        self.assert_ended(executor, CloseType.POSITION_HOLD, held=[("OID-BUY-1", "0.4")])

    async def test_a_forced_stop_finds_an_order_whose_messages_were_missed(self):
        executor = await self.an_executor_with_an_order()
        executor.unregister_events()
        await self.open("OID-BUY-1")
        self.fill("OID-BUY-1", "0.4")
        executor.register_events()
        self.assertIsNone(executor._current_orders[0].order)

        executor.force_stop_with_position_hold()

        self.assertEqual(1, self.strategy.cancel.call_count)
        self.assert_ended(executor, CloseType.POSITION_HOLD, held=[("OID-BUY-1", "0.4")])


class TestGridOnOneMarket(OneMarketTests, OtherExecutorsTestCase):
    create = OtherExecutorsTestCase.a_grid


class TestDCAOnOneMarket(OneMarketTests, OtherExecutorsTestCase):
    create = OtherExecutorsTestCase.a_dca


class TestTWAPOnOneMarket(OneMarketTests, OtherExecutorsTestCase):
    create = OtherExecutorsTestCase.a_twap


class TestGrid(OtherExecutorsTestCase):
    # One level of a million ETH. Of an order of that size, InFlightOrder.is_filled overlooks several quantity steps.
    A_MILLION = dict(total_amount_quote=Decimal("100000000"), min_order_amount_quote=Decimal("60000000"))

    async def a_filled_level(self, **config) -> GridExecutor:
        executor = self.a_grid(**config)
        await self.poll(executor)
        await self.complete("OID-BUY-1")
        return executor

    async def test_hands_over_only_what_the_exchange_has_not_kept(self):
        """It has bought 1 ETH for 100 USDT, and the exchange has kept 0.01 of it. The position got the whole ETH."""
        executor = self.a_grid(deduct_base_fees=True)
        await self.poll(executor)
        await self.open("OID-BUY-1")
        ExecutorOnAConnectorTestCase.fill(
            self, "OID-BUY-1", Decimal("1"), flat_fees=[TokenAmount("ETH", Decimal("0.01"))])
        await self.update("OID-BUY-1", OrderState.FILLED)
        await self.poll(executor)
        self.assert_placed(OID_SELL_2="0.99")
        await self.open("OID-SELL-2")
        executor.early_stop(keep_position=True)
        await self.update("OID-SELL-2", OrderState.CANCELED)
        await self.poll(executor, 3)

        summary = self.held_position(executor)
        self.assertEqual((Decimal("0.99"), Decimal("100")), (summary.amount, summary.volume_traded_quote))
        self.assertAlmostEqual(-1, self.total_profit(summary), places=9)

    async def test_a_held_position_has_lost_the_fee_of_a_sale_too(self):
        """
        It has bought 1 ETH and sold 0.4, and the exchange has taken 0.01 and 0.004 ETH for that. So 0.586 are left. All
        was at 100 USDT, so the two fees are the whole loss.
        """
        executor = self.a_grid(deduct_base_fees=True)
        await self.poll(executor)
        await self.open("OID-BUY-1")
        ExecutorOnAConnectorTestCase.fill(
            self, "OID-BUY-1", Decimal("1"), flat_fees=[TokenAmount("ETH", Decimal("0.01"))])
        await self.update("OID-BUY-1", OrderState.FILLED)
        await self.poll(executor)
        await self.open("OID-SELL-2")
        ExecutorOnAConnectorTestCase.fill(
            self, "OID-SELL-2", Decimal("0.4"), flat_fees=[TokenAmount("ETH", Decimal("0.004"))])
        executor.early_stop(keep_position=True)
        await self.update("OID-SELL-2", OrderState.CANCELED)
        await self.poll(executor, 3)

        summary = self.held_position(executor)
        self.assertEqual((Decimal("0.586"), Decimal("140")), (summary.amount, summary.volume_traded_quote))
        self.assertAlmostEqual(-1.4, self.total_profit(summary), places=9)

    async def test_a_held_position_keeps_the_rebate_of_another_fill(self):
        """The first half has cost 0.005 ETH, which are 0.5 USDT, and the second one has earned 0.1 USDT."""
        executor = self.a_grid(deduct_base_fees=True)
        await self.poll(executor)
        await self.open("OID-BUY-1")
        for trade, fee in (("TAKER", TokenAmount("ETH", Decimal("0.005"))), ("MAKER", TokenAmount("USDT", Decimal("-0.1")))):
            ExecutorOnAConnectorTestCase.fill(self, "OID-BUY-1", Decimal("0.5"), trade=trade, flat_fees=[fee])
        await self.update("OID-BUY-1", OrderState.FILLED)
        executor.early_stop(keep_position=True)
        await self.poll(executor, 3)

        summary = self.held_position(executor)
        self.assertEqual(Decimal("0.995"), summary.amount)
        self.assertAlmostEqual(-0.4, self.total_profit(summary), places=9)

    def held_position(self, executor):
        """What the position has that takes over what the executor holds, at a price of 100 USDT."""
        self.assertEqual((RunnableStatus.TERMINATED, CloseType.POSITION_HOLD), (executor.status, executor.close_type))
        position = PositionHold("binance", "ETH-USDT", TradeType.BUY)
        position.add_orders_from_executor(executor.executor_info)
        return position.get_position_summary(Decimal("100"))

    @staticmethod
    def total_profit(summary) -> float:
        return float(summary.realized_pnl_quote + summary.unrealized_pnl_quote - summary.cum_fees_quote)

    async def test_a_close_order_that_is_still_open_outlasts_the_limit(self):
        executor = await self.a_filled_level()
        executor.early_stop()
        for order_id in ("OID-SELL-2", "OID-SELL-3"):
            await self.poll(executor)
            await self.reject(order_id)
        await self.poll(executor)
        await self.open("OID-SELL-4")

        await self.poll(executor, MANY_POLLS)

        self.assertGreater(executor._current_retries, executor._max_retries)
        self.assert_is_waiting(executor)
        await self.complete("OID-SELL-4")
        await self.poll(executor)
        self.assert_placed(OID_SELL_2="1", OID_SELL_3="1", OID_SELL_4="1")
        self.assert_ended(executor, CloseType.EARLY_STOP)

    async def test_the_filled_level_is_held_when_every_close_order_was_rejected(self):
        executor = await self.a_filled_level()
        executor.early_stop()
        for order_id in ("OID-SELL-2", "OID-SELL-3", "OID-SELL-4"):
            await self.poll(executor)
            await self.reject(order_id)

        await self.poll(executor)

        self.assert_placed(OID_SELL_2="1", OID_SELL_3="1", OID_SELL_4="1")
        self.assert_ended(executor, CloseType.POSITION_HOLD, held=[("OID-BUY-1", "1")])

    async def test_the_limit_with_a_filled_level_and_its_take_profit_order(self):
        executor = await self.a_filled_level()
        executor._current_retries = 3
        await self.poll(executor)
        self.assert_is_waiting(executor)
        await self.open("OID-SELL-2")
        self.fill("OID-SELL-2", "0.3")
        await self.poll(executor)
        self.strategy.cancel.assert_called_once_with(
            connector_name="binance", trading_pair="ETH-USDT", order_id="OID-SELL-2")
        await self.update("OID-SELL-2", OrderState.CANCELED)

        await self.poll(executor)

        self.assert_placed(OID_SELL_2="1")
        self.assert_ended(
            executor, CloseType.POSITION_HOLD, held=[("OID-BUY-1", "1"), ("OID-SELL-2", "0.3")])
        self.assertEqual(Decimal("0.7"), self.position_of(executor).net_amount_base)

    async def test_the_next_take_profit_order_is_only_for_the_rest(self):
        executor = await self.a_filled_level()
        await self.poll(executor)
        await self.open("OID-SELL-2")
        self.price = Decimal("102")
        self.fill("OID-SELL-2", "0.4")
        await self.update("OID-SELL-2", OrderState.CANCELED)

        await self.poll(executor, 3)

        self.assert_placed(OID_SELL_2="1", OID_SELL_3="0.6")
        await self.complete("OID-SELL-3")
        self.price = Decimal("100")
        await self.poll(executor)
        # The level is free again, and what it has earned is 2 without the fees of three orders.
        self.assert_placed(OID_SELL_2="1", OID_SELL_3="0.6", OID_BUY_4="1")
        self.assertAlmostEqual(Decimal("1.88"), executor.realized_pnl_quote, places=9)
        self.assertEqual(Decimal("0"), executor.position_size_base)

    async def test_an_open_order_cancelled_after_a_partial_fill_is_the_position_of_its_level(self):
        executor = self.a_grid()
        await self.poll(executor)
        await self.open("OID-BUY-1")
        self.fill("OID-BUY-1", "0.4")
        await self.update("OID-BUY-1", OrderState.CANCELED)

        await self.poll(executor, 3)

        self.assert_placed(OID_SELL_2="0.4")
        await self.complete("OID-SELL-2")
        await self.poll(executor)
        self.assert_placed(OID_SELL_2="0.4", OID_BUY_3="1")

    async def test_a_late_fill_of_a_cancelled_order_is_closed_with_the_grid(self):
        executor = self.a_grid()
        await self.poll(executor)
        await self.open("OID-BUY-1")
        await self.update("OID-BUY-1", OrderState.CANCELED)
        await self.poll(executor)
        await self.open("OID-BUY-2")
        self.fill_from_history("OID-BUY-1", Decimal("0.4"))
        self.fill_from_history("OID-BUY-1", Decimal("0.4"))  # the same trade once more

        executor.early_stop()
        await self.update("OID-BUY-2", OrderState.CANCELED)
        await self.poll(executor)

        self.assert_placed(OID_BUY_2="1", OID_SELL_3="0.4")
        await self.complete("OID-SELL-3")
        await self.poll(executor)
        self.assert_ended(executor, CloseType.EARLY_STOP)
        self.assertEqual(
            ["OID-BUY-1", "OID-SELL-3"], [order["client_order_id"] for order in executor._filled_orders])

    async def test_a_held_position_has_the_completed_rounds_as_well(self):
        """The orchestrator reports the volume and the fees of a held position, and not those of its executor."""
        executor = await self.a_filled_level()
        await self.poll(executor)
        await self.complete("OID-SELL-2")
        await self.poll(executor)
        await self.complete("OID-BUY-3")

        executor.early_stop(keep_position=True)
        await self.poll(executor)

        self.assert_placed(OID_SELL_2="1", OID_BUY_3="1")
        self.assert_ended(executor, CloseType.POSITION_HOLD, held=[
            ("OID-BUY-1", "1"), ("OID-SELL-2", "1"), ("OID-BUY-3", "1")])
        position = self.position_of(executor)
        self.assertEqual(Decimal("1"), position.net_amount_base)
        self.assertEqual(Decimal("300"), position.volume_traded_quote)
        self.assertEqual(Decimal("0.12"), position.cum_fees_quote)
        self.assertEqual(Decimal("100"), executor.get_custom_info()["held_position_value"])
        self.assert_held_totals(executor, volume="300", fees="0.12")

    async def a_completed_round_with_a_partial_open_order(self) -> GridExecutor:
        """0.4 ETH were bought at 100 and sold at 102. Then the grid has placed the next open order."""
        executor = self.a_grid()
        await self.poll(executor)
        await self.open("OID-BUY-1")
        self.fill("OID-BUY-1", "0.4")
        await self.update("OID-BUY-1", OrderState.CANCELED)
        await self.poll(executor)
        await self.open("OID-SELL-2")
        self.fill("OID-SELL-2", "0.4", price=Decimal("102"))
        await self.update("OID-SELL-2", OrderState.FILLED)
        await self.poll(executor)
        self.assert_placed(OID_SELL_2="0.4", OID_BUY_3="1")
        await self.open("OID-BUY-3")
        return executor

    async def test_a_late_fill_of_a_completed_round_is_closed_with_the_grid(self):
        executor = await self.a_completed_round_with_a_partial_open_order()
        self.fill_from_history("OID-BUY-1", Decimal("0.3"), trade="LATE")
        self.fill_from_history("OID-BUY-1", Decimal("0.3"), trade="LATE")  # the same trade once more
        await self.poll(executor)
        # The round has earned 0.8 without three fees. The 0.3 ETH are worth what they have cost.
        self.assertEqual(Decimal("0.3"), executor.position_size_base)
        self.assertAlmostEqual(Decimal("0.68"), executor.net_pnl_quote, places=9)
        self.assertAlmostEqual(Decimal("110.8"), executor.filled_amount_quote, places=9)
        self.assertAlmostEqual(Decimal("0.12"), executor.cum_fees_quote, places=9)

        executor.early_stop()
        await self.update("OID-BUY-3", OrderState.CANCELED)
        await self.poll(executor)

        self.assert_placed(OID_SELL_2="0.4", OID_BUY_3="1", OID_SELL_4="0.3")
        await self.complete("OID-SELL-4")
        await self.poll(executor)
        self.assert_ended(executor, CloseType.EARLY_STOP)
        self.assertAlmostEqual(Decimal("0.64"), executor.net_pnl_quote, places=9)
        self.assertAlmostEqual(Decimal("140.8"), executor.filled_amount_quote, places=9)

    async def test_a_late_fill_of_a_completed_round_is_held(self):
        executor = await self.a_completed_round_with_a_partial_open_order()
        self.fill_from_history("OID-BUY-1", Decimal("0.3"), trade="LATE")

        executor.early_stop(keep_position=True)
        await self.update("OID-BUY-3", OrderState.CANCELED)
        await self.poll(executor)

        self.assert_placed(OID_SELL_2="0.4", OID_BUY_3="1")
        self.assert_ended(
            executor, CloseType.POSITION_HOLD, held=[("OID-BUY-1", "0.7"), ("OID-SELL-2", "0.4")])
        self.assertEqual(Decimal("0.3"), self.position_of(executor).net_amount_base)
        self.assert_held_totals(executor, volume="110.8", fees="0.12")

    async def test_what_a_round_leaves_open_below_the_minimum_is_held(self):
        """0.05 ETH more were bought while the close order was out. That is too little for another close order."""
        executor = self.a_grid()
        await self.poll(executor)
        await self.open("OID-BUY-1")
        self.fill("OID-BUY-1", "0.4")
        await self.update("OID-BUY-1", OrderState.CANCELED)
        await self.poll(executor)
        self.fill("OID-BUY-1", "0.05", trade="LATE")
        await self.complete("OID-SELL-2")
        await self.poll(executor)
        self.assert_placed(OID_SELL_2="0.4", OID_BUY_3="1")
        self.assertEqual(Decimal("0.05"), executor.position_size_base)

        await self.open("OID-BUY-3")
        executor.early_stop()
        await self.update("OID-BUY-3", OrderState.CANCELED)
        await self.poll(executor)

        self.assert_placed(OID_SELL_2="0.4", OID_BUY_3="1")
        self.assert_ended(
            executor, CloseType.POSITION_HOLD, held=[("OID-BUY-1", "0.45"), ("OID-SELL-2", "0.4")])
        self.assertEqual(Decimal("0.05"), self.position_of(executor).net_amount_base)

    async def test_a_round_that_has_closed_too_much_is_held(self):
        """The first close order was cancelled, and a fill of it is reported after the second has closed all."""
        executor = await self.a_filled_level()
        await self.poll(executor)
        await self.open("OID-SELL-2")
        await self.update("OID-SELL-2", OrderState.CANCELED)
        await self.poll(executor)
        await self.complete("OID-SELL-3")
        await self.poll(executor)
        await self.open("OID-BUY-4")
        self.fill_from_history("OID-SELL-2", Decimal("0.3"))
        await self.poll(executor)
        self.assertEqual(Decimal("-0.3"), executor.position_size_base)
        self.assertAlmostEqual(Decimal("230"), executor.filled_amount_quote, places=9)

        executor.early_stop()
        await self.update("OID-BUY-4", OrderState.CANCELED)
        await self.poll(executor)

        self.assert_placed(OID_SELL_2="1", OID_SELL_3="1", OID_BUY_4="1")
        self.assert_ended(executor, CloseType.POSITION_HOLD, held=[
            ("OID-BUY-1", "1"), ("OID-SELL-3", "1"), ("OID-SELL-2", "0.3")])
        self.assertEqual(Decimal("-0.3"), self.position_of(executor).net_amount_base)
        self.assert_held_totals(executor, volume="230", fees="0.12")

    async def test_a_fill_is_closed_while_there_is_no_price(self):
        executor = await self.a_filled_level()
        self.price = Decimal("NaN")
        executor.early_stop()
        await self.poll(executor)
        await self.open("OID-SELL-2")
        self.fill("OID-SELL-2", "1", price=Decimal("95"))
        await self.update("OID-SELL-2", OrderState.FILLED)

        await self.poll(executor)

        self.assert_placed(OID_SELL_2="1")
        self.assert_ended(executor, CloseType.EARLY_STOP)
        self.assertAlmostEqual(Decimal("-5.08"), executor.net_pnl_quote, places=9)

    async def test_a_rest_below_the_quantity_step_is_not_a_position(self):
        executor = self.a_grid()
        await self.poll(executor)
        await self.open("OID-BUY-1")
        self.fill("OID-BUY-1", "0.40005")
        await self.update("OID-BUY-1", OrderState.CANCELED)
        executor.early_stop()
        await self.poll(executor)
        self.assert_placed(OID_SELL_2="0.40005")
        self.placed["OID-SELL-2"] = Decimal("0.4")  # what the connector makes of it
        await self.complete("OID-SELL-2")

        await self.poll(executor)

        self.assert_ended(executor, CloseType.EARLY_STOP)

    async def test_a_fee_taken_from_the_bought_amount_is_not_sold(self):
        """0.04 of the ETH that was bought went to the exchange, so 0.96 is all there is to sell."""
        executor = self.a_grid(deduct_base_fees=True)
        await self.poll(executor)
        await self.open("OID-BUY-1")
        ExecutorOnAConnectorTestCase.fill(self, "OID-BUY-1", Decimal("1"), fee_token="ETH")
        await self.update("OID-BUY-1", OrderState.FILLED)
        await self.poll(executor)
        await self.open("OID-SELL-2")

        executor.early_stop()
        await self.update("OID-SELL-2", OrderState.CANCELED)
        await self.poll(executor)

        self.assert_placed(OID_SELL_2="0.96", OID_SELL_3="0.96")
        await self.complete("OID-SELL-3")
        await self.poll(executor)
        self.assert_ended(executor, CloseType.EARLY_STOP)

    async def test_a_fee_in_eth_of_one_order_is_not_subtracted_from_the_others(self):
        """The entry of the first round has cost 0.04 ETH, and the one of the second round 0.04 USDT."""
        executor = self.a_grid(deduct_base_fees=True)
        await self.poll(executor)
        await self.open("OID-BUY-1")
        ExecutorOnAConnectorTestCase.fill(self, "OID-BUY-1", Decimal("1"), fee_token="ETH")
        await self.update("OID-BUY-1", OrderState.FILLED)
        await self.poll(executor)
        await self.complete("OID-SELL-2")
        await self.poll(executor)
        await self.complete("OID-BUY-3")
        await self.poll(executor)
        await self.open("OID-SELL-4")
        self.assertEqual(Decimal("1"), executor.position_size_base)

        executor.early_stop()
        await self.update("OID-SELL-4", OrderState.CANCELED)
        await self.poll(executor)

        self.assert_placed(OID_SELL_2="0.96", OID_BUY_3="1", OID_SELL_4="1", OID_SELL_5="1")
        await self.complete("OID-SELL-5")
        await self.poll(executor)
        self.assert_ended(executor, CloseType.EARLY_STOP)
        # Every price was 100, so the fees are the whole result: 0.04 ETH and three times 0.04 USDT.
        self.assertAlmostEqual(Decimal("-4.12"), executor.net_pnl_quote, places=9)
        # Bought for 100 twice, and sold for 96 and for 100. The fee does not make the trades smaller.
        self.assertAlmostEqual(Decimal("396"), executor.filled_amount_quote, places=9)

    async def test_an_order_whose_fills_have_fees_in_different_assets(self):
        """0.04 ETH and 0.04 USDT. Only the first of them is missing from what was bought."""
        executor = self.a_grid(deduct_base_fees=True)
        await self.poll(executor)
        await self.open("OID-BUY-1")
        ExecutorOnAConnectorTestCase.fill(self, "OID-BUY-1", Decimal("0.4"), trade="FIRST", fee_token="ETH")
        ExecutorOnAConnectorTestCase.fill(self, "OID-BUY-1", Decimal("0.6"), trade="LAST")
        await self.update("OID-BUY-1", OrderState.FILLED)

        await self.poll(executor)

        self.assert_placed(OID_SELL_2="0.96")

    async def test_a_fee_in_eth_does_not_hide_that_a_round_has_closed_too_much(self):
        """Of 1 ETH that was bought, 0.04 went to the exchange, and 0.96 and then 0.03 more were sold."""
        executor = self.a_grid(deduct_base_fees=True)
        await self.poll(executor)
        await self.open("OID-BUY-1")
        ExecutorOnAConnectorTestCase.fill(self, "OID-BUY-1", Decimal("0.4"), trade="FIRST")
        ExecutorOnAConnectorTestCase.fill(self, "OID-BUY-1", Decimal("0.6"), trade="LAST", fee_token="ETH")
        await self.update("OID-BUY-1", OrderState.FILLED)
        await self.poll(executor)
        await self.open("OID-SELL-2")
        await self.update("OID-SELL-2", OrderState.CANCELED)
        await self.poll(executor)
        await self.complete("OID-SELL-3")
        await self.poll(executor)
        self.assertEqual(Decimal("0"), executor.position_size_base)
        await self.open("OID-BUY-4")
        self.fill_from_history("OID-SELL-2", Decimal("0.03"))
        await self.poll(executor)
        self.assertEqual(Decimal("-0.03"), executor.position_size_base)
        self.assertAlmostEqual(Decimal("199"), executor.filled_amount_quote, places=9)

        executor.early_stop()
        await self.update("OID-BUY-4", OrderState.CANCELED)
        await self.poll(executor)

        self.assert_placed(OID_SELL_2="0.96", OID_SELL_3="0.96", OID_BUY_4="1")
        self.assert_ended(executor, CloseType.POSITION_HOLD, held=[
            ("OID-BUY-1", "1"), ("OID-SELL-3", "0.96"), ("OID-SELL-2", "0.03")])

    async def test_a_percentage_that_is_deducted_from_the_bought_amount_is_not_sold(self):
        """0.1%, and the fee does not name its asset. On a perpetual market it is not paid with what was bought."""
        for is_perpetual, sold in ((False, "0.999"), (True, "1")):
            with self.subTest(is_perpetual=is_perpetual), self.a_rate("100"):
                connector_name = self.connect_perpetual() if is_perpetual else "binance"
                executor = self.a_grid(deduct_base_fees=True, connector_name=connector_name)
                await self.poll(executor)
                await self.open("OID-BUY-1")
                self.tracker.process_trade_update(TradeUpdate(
                    trade_id="T", client_order_id="OID-BUY-1", exchange_order_id="E-OID-BUY-1",
                    trading_pair="ETH-USDT", fill_timestamp=1000.0, fill_price=Decimal("100"),
                    fill_base_amount=Decimal("1"), fill_quote_amount=Decimal("100"),
                    fee=DeductedFromReturnsTradeFee(percent=Decimal("0.001"))))
                await self.update("OID-BUY-1", OrderState.FILLED)

                await self.poll(executor)

                self.assert_placed(OID_SELL_2=sold)
                await self.complete("OID-SELL-2")
                await self.poll(executor)
                self.assertEqual(Decimal("0"), executor.position_size_base)

    async def test_a_commission_in_eth_leaves_every_contract_of_a_perpetual_position(self):
        """It is paid from the collateral. Here the grid is stopped before it has placed a take profit order."""
        fees = {
            "an amount": AddedToCostTradeFee(flat_fees=[TokenAmount("ETH", Decimal("0.04"))]),
            "a percentage": AddedToCostTradeFee(percent=Decimal("0.04"), percent_token="ETH"),
        }
        for name, fee in fees.items():
            with self.subTest(name), self.a_rate("100"):
                executor = self.a_grid(deduct_base_fees=True, connector_name=self.connect_perpetual())
                await self.poll(executor)
                await self.open("OID-BUY-1")
                self.tracker.process_trade_update(TradeUpdate(
                    trade_id="T", client_order_id="OID-BUY-1", exchange_order_id="E-OID-BUY-1",
                    trading_pair="ETH-USDT", fill_timestamp=1000.0, fill_price=Decimal("100"),
                    fill_base_amount=Decimal("1"), fill_quote_amount=Decimal("100"), fee=fee))
                await self.update("OID-BUY-1", OrderState.FILLED)

                executor.early_stop()
                await self.poll(executor)

                self.assert_placed(OID_SELL_2="1")
                await self.complete("OID-SELL-2")
                await self.poll(executor)
                self.assert_ended(executor, CloseType.EARLY_STOP)
                # It is still a fee: 0.04 ETH for the purchase, and 0.04 USDT for the sale.
                self.assertAlmostEqual(Decimal("-4.04"), executor.net_pnl_quote, places=9)
                self.assertAlmostEqual(Decimal("200"), executor.filled_amount_quote, places=9)

    async def test_the_volume_of_a_running_grid_has_what_the_exchange_has_kept(self):
        """0.0004 ETH of the first 0.4 went to the exchange. They were traded, but cannot be sold."""
        executor = self.a_grid(deduct_base_fees=True)
        await self.poll(executor)
        await self.open("OID-BUY-1")
        ExecutorOnAConnectorTestCase.fill(
            self, "OID-BUY-1", Decimal("0.4"), flat_fees=[TokenAmount("ETH", Decimal("0.0004"))])
        await self.poll(executor)
        self.assertEqual(Decimal("0.3996"), executor.position_size_base)
        self.assertAlmostEqual(Decimal("40"), executor.filled_amount_quote, places=9)

        self.fill("OID-BUY-1", "0.6", trade="LAST", price=Decimal("90"))
        await self.update("OID-BUY-1", OrderState.FILLED)
        await self.poll(executor)
        self.assert_placed(OID_SELL_2="0.9996")
        self.assertAlmostEqual(Decimal("94"), executor.filled_amount_quote, places=9)

        await self.complete("OID-SELL-2")
        await self.poll(executor)
        self.assertEqual(Decimal("0"), executor.position_size_base)
        self.assertAlmostEqual(Decimal("193.96"), executor.filled_amount_quote, places=9)

    async def test_a_grid_that_sells_buys_back_all_that_it_has_sold(self):
        """The fee of 0.04 ETH came on top of the 1 ETH that was sold, so it does not make the position smaller."""
        executor = self.a_grid(side=TradeType.SELL, deduct_base_fees=True)
        await self.poll(executor)
        await self.open("OID-SELL-1")
        ExecutorOnAConnectorTestCase.fill(self, "OID-SELL-1", Decimal("1"), fee_token="ETH")
        await self.update("OID-SELL-1", OrderState.FILLED)

        executor.early_stop()
        await self.poll(executor)

        self.assertEqual({"OID-SELL-1": Decimal("1"), "OID-BUY-2": Decimal("1")}, self.placed)
        await self.complete("OID-BUY-2")
        await self.poll(executor)
        self.assert_ended(executor, CloseType.EARLY_STOP)
        self.assertAlmostEqual(Decimal("-4.04"), executor.net_pnl_quote, places=9)

    async def test_a_fee_in_eth_changes_nothing_unless_the_configuration_says_so(self):
        """0.1 ETH are left to sell, which is just enough for an order. A fee of 0.0004 ETH would make it too small."""
        executor = self.a_grid()
        await self.poll(executor)
        await self.open("OID-BUY-1")
        ExecutorOnAConnectorTestCase.fill(self, "OID-BUY-1", Decimal("0.4"), trade="FIRST")
        ExecutorOnAConnectorTestCase.fill(
            self, "OID-BUY-1", Decimal("0.6"), trade="LAST", flat_fees=[TokenAmount("ETH", Decimal("0.0004"))])
        await self.update("OID-BUY-1", OrderState.FILLED)
        await self.poll(executor)
        await self.open("OID-SELL-2")
        self.fill("OID-SELL-2", "0.9")
        await self.update("OID-SELL-2", OrderState.CANCELED)

        await self.poll(executor)

        self.assert_placed(OID_SELL_2="1", OID_SELL_3="0.1")

    async def test_an_entry_that_was_rounded_down_to_nothing_is_placed_again(self):
        """The connector tracks an order with its rounded amount, and rejects one that is too small."""
        executor = self.a_grid()
        await self.poll(executor)
        self.placed["OID-BUY-1"] = Decimal("0")
        await self.reject("OID-BUY-1")

        await self.poll(executor)

        self.assertEqual({"OID-BUY-1": Decimal("0"), "OID-BUY-2": Decimal("1")}, self.placed)
        self.assertEqual(["OID-BUY-1"], executor._failed_orders)

    async def test_what_a_live_entry_has_bought_is_in_the_position(self):
        """0.0005 ETH of a million are still open. The stop loss has to see the rest all the same."""
        executor = self.a_grid(**self.A_MILLION, triple_barrier_config=TripleBarrierConfig(
            stop_loss=Decimal("0.05"), take_profit=Decimal("0.02"), take_profit_order_type=OrderType.LIMIT))
        await self.poll(executor)
        await self.open("OID-BUY-1")
        self.fill("OID-BUY-1", "999999.9995")

        await self.poll(executor)

        self.assertEqual(["OID-BUY-1"], list(self.placed))
        self.assertEqual(Decimal("999999.9995"), executor.position_size_base)
        self.price = Decimal("94")
        await self.poll(executor)
        self.assertEqual(CloseType.STOP_LOSS, executor.close_type)

    async def test_the_barriers_use_the_price_at_which_a_live_entry_has_filled(self):
        """The order rests at 100, and has bought 0.4 ETH at 99. A gain of 1.3% arms the trailing stop, 1% ends it."""
        executor = self.a_grid(triple_barrier_config=TripleBarrierConfig(
            take_profit=Decimal("0.02"), take_profit_order_type=OrderType.LIMIT,
            trailing_stop=TrailingStop(activation_price=Decimal("0.01"), trailing_delta=Decimal("0.002"))))
        await self.poll(executor)
        order = await self.open("OID-BUY-1")
        self.fill("OID-BUY-1", "0.4", price=Decimal("99"))
        self.price = Decimal("100.4")

        await self.poll(executor)

        self.assertEqual(Decimal("100"), order.price)
        self.assertEqual(Decimal("99"), executor.position_break_even_price)
        self.assertAlmostEqual(Decimal("0.52"), executor.position_pnl_quote, places=9)
        self.assertEqual(RunnableStatus.RUNNING, executor.status)
        self.price = Decimal("100.05")
        await self.poll(executor)
        self.assert_placed()
        self.assertEqual(CloseType.TRAILING_STOP, executor.close_type)

    async def test_a_part_whose_fill_is_not_reported_has_the_price_of_its_order(self):
        """0.4 ETH were bought at 90. The exchange calls the order filled before it reports the other 0.6."""
        self.tracker.TRADE_FILLS_WAIT_TIMEOUT = 0.01
        executor = self.a_grid()
        await self.poll(executor)
        await self.open("OID-BUY-1")
        self.fill("OID-BUY-1", "0.4", price=Decimal("90"))
        await self.update("OID-BUY-1", OrderState.FILLED)

        await self.poll(executor)

        self.assertEqual(Decimal("1"), executor.position_size_base)
        self.assertEqual(Decimal("96"), executor.position_break_even_price)

    async def test_what_a_round_has_left_open_is_worth_what_it_has_cost(self):
        """0.4 ETH were bought at 100, and 0.3 more at 90, which is reported after the round was completed."""
        executor = await self.a_completed_round_with_a_partial_open_order()
        self.fill_from_history("OID-BUY-1", Decimal("0.3"), trade="LATE", price=Decimal("90"))

        await self.poll(executor)

        self.assertEqual(Decimal("0.3"), executor.position_size_base)
        self.assertAlmostEqual(Decimal("67") / Decimal("0.7"), executor.position_break_even_price, places=9)
        # Bought for 67, sold for 40.8, 0.3 ETH at 100 are left, and there were three fees.
        self.assertAlmostEqual(Decimal("3.68"), executor.net_pnl_quote, places=9)
        self.assertAlmostEqual(Decimal("107.8"), executor.filled_amount_quote, places=9)

    async def fill_all(self, order_id, price):
        """The exchange fills the whole order at this price."""
        await self.open(order_id)
        self.fill(order_id, self.placed[order_id], price=Decimal(price))
        await self.update(order_id, OrderState.FILLED)

    async def test_what_the_exchange_has_kept_is_lost_at_the_price_of_its_fill(self):
        """0.6 ETH were bought at 90, and 0.4 at 100, for 94 USDT. The exchange has kept 0.04 ETH of the 0.4."""
        executor = self.a_grid(deduct_base_fees=True, triple_barrier_config=TripleBarrierConfig(
            stop_loss=Decimal("0.03"), take_profit=Decimal("0.02"), take_profit_order_type=OrderType.LIMIT))
        await self.poll(executor)
        await self.open("OID-BUY-1")
        self.fill("OID-BUY-1", "0.6", price=Decimal("90"))
        ExecutorOnAConnectorTestCase.fill(self, "OID-BUY-1", Decimal("0.4"), trade="LAST", fee_token="ETH")
        await self.update("OID-BUY-1", OrderState.FILLED)
        self.price = Decimal("95.25")

        await self.poll(executor)

        # The other 0.96 are worth 91.44, and the first fill had a fee of 0.04 USDT. That is less than 3% of 94.
        self.assertEqual(Decimal("0.96"), executor.position_size_base)
        self.assertAlmostEqual(Decimal("-2.6"), executor.net_pnl_quote, places=9)
        self.assertAlmostEqual(Decimal("94"), executor.filled_amount_quote, places=9)
        self.assertEqual(RunnableStatus.RUNNING, executor.status)
        self.assert_placed(OID_SELL_2="0.96")

        await self.fill_all("OID-SELL-2", "95.25")
        await self.poll(executor)
        # A sale at the same price changes nothing, apart from its own fee.
        self.assertEqual(Decimal("0"), executor.position_size_base)
        self.assertAlmostEqual(Decimal("-2.64"), executor.net_pnl_quote, places=9)
        self.assertAlmostEqual(Decimal("185.44"), executor.filled_amount_quote, places=9)

    async def test_the_barriers_leave_out_what_a_level_has_sold(self):
        """One level has bought 1 ETH at 100 and sold 0.9 of it. The other one has bought 0.9 ETH at 90."""
        executor = self.a_grid(
            total_amount_quote=Decimal("200"), min_order_amount_quote=Decimal("80"),
            triple_barrier_config=TripleBarrierConfig(
                stop_loss=Decimal("0.05"), take_profit=Decimal("0.02"), take_profit_order_type=OrderType.LIMIT))
        await self.poll(executor)
        await self.open("OID-BUY-1")
        await self.fill_all("OID-BUY-2", "100")
        await self.poll(executor)
        self.assert_placed(OID_BUY_2="1", OID_SELL_3="1")
        await self.open("OID-SELL-3")
        self.fill("OID-SELL-3", "0.9", price=Decimal("112.2"))
        self.fill("OID-BUY-1", "0.9", price=Decimal("90"))
        self.price = Decimal("90.1")

        await self.poll(executor)

        # What is left has cost 91 USDT, and a tenth of the one fee and all of the other.
        self.assertEqual(Decimal("1"), executor.position_size_base)
        self.assertEqual(Decimal("91"), executor.position_break_even_price)
        self.assertAlmostEqual(Decimal("-0.944") / Decimal("91"), executor.position_pnl_pct, places=9)
        self.assertEqual(RunnableStatus.RUNNING, executor.status)
        self.price = Decimal("86.4")
        await self.poll(executor)
        self.assertEqual(CloseType.STOP_LOSS, executor.close_type)

    async def test_a_round_that_has_closed_too_much_and_an_entry_at_another_price(self):
        """1 ETH was bought at 90, and 1.3 were sold at 102. Then 1 ETH was bought at 100, the price of now."""
        executor = self.a_grid(triple_barrier_config=TripleBarrierConfig(
            stop_loss=Decimal("0.04"), take_profit=Decimal("0.02"), take_profit_order_type=OrderType.LIMIT))
        await self.poll(executor)
        await self.fill_all("OID-BUY-1", "90")
        await self.poll(executor)
        await self.open("OID-SELL-2")
        await self.update("OID-SELL-2", OrderState.CANCELED)
        await self.poll(executor)
        await self.fill_all("OID-SELL-3", "102")
        await self.poll(executor)
        self.fill_from_history("OID-SELL-2", Decimal("0.3"), price=Decimal("102"))
        await self.fill_all("OID-BUY-4", "100")

        await self.poll(executor)

        # Sold for 132.6 and bought for 190, 0.7 ETH are left, and there were four fees.
        self.assertEqual(Decimal("0.7"), executor.position_size_base)
        self.assertAlmostEqual(Decimal("12.44"), executor.net_pnl_quote, places=9)
        self.assertAlmostEqual(Decimal("322.6"), executor.filled_amount_quote, places=9)
        self.assertEqual(RunnableStatus.RUNNING, executor.status)  # the new entry has lost nothing

        await self.open("OID-SELL-5")
        executor.early_stop()
        await self.update("OID-SELL-5", OrderState.CANCELED)
        await self.poll(executor)
        await self.open("OID-SELL-6")
        self.fill("OID-SELL-6", "0.2")
        await self.poll(executor)
        self.assertEqual(Decimal("0.5"), executor.position_size_base)
        self.assertAlmostEqual(Decimal("12.44"), executor.net_pnl_quote, places=9)

        await self.complete("OID-SELL-6")
        await self.poll(executor)
        self.assert_placed(OID_SELL_2="1", OID_SELL_3="1", OID_BUY_4="1", OID_SELL_5="1", OID_SELL_6="0.7")
        self.assert_ended(executor, CloseType.EARLY_STOP)
        self.assertAlmostEqual(Decimal("12.36"), executor.net_pnl_quote, places=9)
        self.assertAlmostEqual(Decimal("392.6"), executor.filled_amount_quote, places=9)

    async def test_a_round_that_has_bought_back_too_much_and_an_entry_at_another_price(self):
        """The same for a grid that sells: 1 ETH at 110, 1.3 bought back at 98, and 1 more sold at 100."""
        executor = self.a_grid(side=TradeType.SELL)
        await self.poll(executor)
        await self.fill_all("OID-SELL-1", "110")
        await self.poll(executor)
        await self.open("OID-BUY-2")
        await self.update("OID-BUY-2", OrderState.CANCELED)
        await self.poll(executor)
        await self.fill_all("OID-BUY-3", "98")
        await self.poll(executor)
        self.fill_from_history("OID-BUY-2", Decimal("0.3"), price=Decimal("98"))
        await self.fill_all("OID-SELL-4", "100")
        self.price = Decimal("101")

        await self.poll(executor)

        # Sold for 210 and bought for 127.4, 0.7 ETH are still to be bought, and there were four fees.
        self.assertEqual(Decimal("0.7"), executor.position_size_base)
        self.assertAlmostEqual(Decimal("11.74"), executor.net_pnl_quote, places=9)
        self.assertAlmostEqual(Decimal("337.4"), executor.filled_amount_quote, places=9)

    async def a_take_profit_order_before_the_last_fill_is_reported(self) -> GridExecutor:
        """1 ETH was bought and is for sale. Of the purchase 0.4 ETH are reported, with a fee in USDT."""
        self.tracker.TRADE_FILLS_WAIT_TIMEOUT = 0.01
        executor = self.a_grid(deduct_base_fees=True)
        await self.poll(executor)
        await self.open("OID-BUY-1")
        self.fill("OID-BUY-1", "0.4")
        await self.update("OID-BUY-1", OrderState.FILLED)
        await self.poll(executor)
        self.assert_placed(OID_SELL_2="1")
        await self.open("OID-SELL-2")
        await self.poll(executor)
        self.strategy.cancel.assert_not_called()
        return executor

    async def test_a_take_profit_order_is_replaced_if_a_late_fee_was_taken_from_the_bought_amount(self):
        """The exchange has kept 0.04 ETH of the other 0.6, so an order for 1 ETH would sell what is not of the grid."""
        executor = await self.a_take_profit_order_before_the_last_fill_is_reported()
        ExecutorOnAConnectorTestCase.fill(self, "OID-BUY-1", Decimal("0.6"), trade="LAST", fee_token="ETH")

        await self.poll(executor, 3)

        self.strategy.cancel.assert_called_with(
            connector_name="binance", trading_pair="ETH-USDT", order_id="OID-SELL-2")
        self.assert_placed(OID_SELL_2="1")  # it can still fill, so nothing takes its place yet
        self.fill("OID-SELL-2", "0.3")
        await self.update("OID-SELL-2", OrderState.CANCELED)
        self.strategy.cancel.reset_mock()
        await self.poll(executor)
        self.assert_placed(OID_SELL_2="1", OID_SELL_3="0.66")
        await self.open("OID-SELL-3")
        await self.poll(executor)
        self.strategy.cancel.assert_not_called()

        await self.complete("OID-SELL-3")
        await self.poll(executor)
        self.assert_placed(OID_SELL_2="1", OID_SELL_3="0.66", OID_BUY_4="1")
        self.assertEqual(Decimal("0"), executor.position_size_base)
        self.assertAlmostEqual(Decimal("196"), executor.filled_amount_quote, places=9)

    async def test_a_late_fee_below_the_quantity_step_leaves_the_take_profit_order_alone(self):
        executor = await self.a_take_profit_order_before_the_last_fill_is_reported()
        ExecutorOnAConnectorTestCase.fill(
            self, "OID-BUY-1", Decimal("0.6"), trade="LAST", flat_fees=[TokenAmount("ETH", Decimal("0.00005"))])

        await self.poll(executor, 3)

        self.strategy.cancel.assert_not_called()
        self.assert_placed(OID_SELL_2="1")

    async def test_a_level_that_has_sold_too_much_before_its_round_is_complete(self):
        """A cancelled order for 1 ETH turns out to have sold 0.3 when its successor has sold 0.9."""
        executor = await self.a_filled_level()
        await self.poll(executor)
        await self.open("OID-SELL-2")
        await self.update("OID-SELL-2", OrderState.CANCELED)
        await self.poll(executor)
        await self.open("OID-SELL-3")
        self.fill("OID-SELL-3", "0.9")
        self.fill("OID-SELL-2", "0.3", trade="LATE")

        await self.poll(executor)

        self.assertEqual(Decimal("-0.2"), executor.position_size_base)
        self.assertEqual(Decimal("0"), executor.executor_info.filled_amount_quote)
        # The last 0.1 of the successor would make it worse.
        self.strategy.cancel.assert_called_once_with(
            connector_name="binance", trading_pair="ETH-USDT", order_id="OID-SELL-3")
        await self.update("OID-SELL-3", OrderState.CANCELED)
        await self.poll(executor)
        # Nothing is left to sell, so the round is complete, and the level is free again.
        self.assert_placed(OID_SELL_2="1", OID_SELL_3="1", OID_BUY_4="1")
        self.assertEqual(Decimal("-0.2"), executor.position_size_base)
        self.assertAlmostEqual(Decimal("220"), executor.filled_amount_quote, places=9)

        await self.open("OID-BUY-4")
        executor.early_stop()
        await self.update("OID-BUY-4", OrderState.CANCELED)
        await self.poll(executor)
        self.assert_ended(executor, CloseType.POSITION_HOLD, held=[
            ("OID-BUY-1", "1"), ("OID-SELL-2", "0.3"), ("OID-SELL-3", "0.9")])
        self.assert_held_totals(executor, volume="220", fees="0.12")

    async def test_a_market_close_order_that_has_sold_too_much_leaves_the_volume_above_zero(self):
        """It has sold 0.9 of 1 ETH when a fill of 0.3 of the cancelled take profit order is reported."""
        executor = await self.a_filled_level()
        await self.poll(executor)
        await self.open("OID-SELL-2")
        executor.early_stop()
        await self.update("OID-SELL-2", OrderState.CANCELED)
        await self.poll(executor)
        await self.open("OID-SELL-3")
        self.fill("OID-SELL-3", "0.9")
        self.fill("OID-SELL-2", "0.3", trade="LATE")

        await self.poll(executor)

        self.assert_is_waiting(executor)
        self.assertEqual(Decimal("-0.2"), executor.position_size_base)
        self.assertEqual(Decimal("0"), executor.executor_info.filled_amount_quote)
        await self.complete("OID-SELL-3")
        await self.poll(executor)
        self.assert_placed(OID_SELL_2="1", OID_SELL_3="1")
        self.assert_ended(executor, CloseType.POSITION_HOLD, held=[
            ("OID-BUY-1", "1"), ("OID-SELL-2", "0.3"), ("OID-SELL-3", "1")])
        self.assert_held_totals(executor, volume="230", fees="0.16")

    async def test_what_a_live_take_profit_order_has_sold_is_not_in_the_position(self):
        executor = await self.a_filled_level()
        await self.poll(executor)
        await self.open("OID-SELL-2")
        self.fill("OID-SELL-2", "0.3")

        await self.poll(executor)

        self.assert_placed(OID_SELL_2="1")
        self.assertEqual(Decimal("0.7"), executor.position_size_base)

    async def test_a_nearly_filled_close_order_that_was_lost_has_only_closed_what_had_filled(self):
        """The tracker reports such an order as completed when it loses it, and sends no failure event."""
        executor = await self.a_filled_level(**self.A_MILLION)
        executor.early_stop()
        await self.poll(executor)
        await self.drop_it_while_a_filled_answer_waits("OID-SELL-2", filled="999999.9995")

        await self.poll(executor)

        self.assert_ended(executor, CloseType.POSITION_HOLD, held=[
            ("OID-BUY-1", "1000000"), ("OID-SELL-2", "999999.9995")])

    async def test_a_dropped_open_order_is_only_what_had_filled(self):
        executor = self.a_grid()
        await self.poll(executor)
        await self.drop_it_while_a_filled_answer_waits("OID-BUY-1", filled="0.3")

        await self.poll(executor, 2)

        self.assert_placed(OID_SELL_2="0.3")
        self.assertEqual(Decimal("0.3"), executor.position_size_base)

    async def test_a_dropped_take_profit_order_has_only_closed_what_had_filled(self):
        executor = await self.a_filled_level()
        await self.poll(executor)
        await self.drop_it_while_a_filled_answer_waits("OID-SELL-2", filled="0.3")

        await self.poll(executor)

        self.assert_placed(OID_SELL_2="1", OID_SELL_3="0.7")

    async def test_what_a_nearly_filled_take_profit_order_has_not_sold_is_held(self):
        """0.0005 ETH of a million are left. That is five quantity steps, and too little for another order."""
        executor = await self.a_filled_level(
            total_amount_quote=Decimal("100000000"), min_order_amount_quote=Decimal("60000000"))
        await self.poll(executor)
        await self.open("OID-SELL-2")
        self.fill("OID-SELL-2", "999999.9995")
        await self.update("OID-SELL-2", OrderState.CANCELED)
        await self.poll(executor)
        self.assertEqual(Decimal("0.0005"), executor.position_size_base)

        executor.early_stop()
        await self.poll(executor)

        self.assertEqual({"OID-BUY-1": Decimal("1000000"), "OID-SELL-2": Decimal("1000000")}, self.placed)
        self.assert_ended(executor, CloseType.POSITION_HOLD, held=[
            ("OID-BUY-1", "1000000"), ("OID-SELL-2", "999999.9995")])
        self.assertEqual(Decimal("0.0005"), self.position_of(executor).net_amount_base)

    async def test_the_fee_of_a_level_that_is_nearly_closed_does_not_reach_the_stop_loss(self):
        """0.001 ETH, worth 0.1 USDT, are left of a level whose entry has cost 0.04 USDT for the whole ETH."""
        executor = await self.a_filled_level(triple_barrier_config=TripleBarrierConfig(
            stop_loss=Decimal("0.05"), take_profit=Decimal("0.02"), take_profit_order_type=OrderType.LIMIT))
        await self.poll(executor)
        await self.open("OID-SELL-2")
        self.fill("OID-SELL-2", "0.999")
        await self.update("OID-SELL-2", OrderState.CANCELED)

        await self.poll(executor, 2)

        self.assertEqual(Decimal("0.001"), executor.position_size_base)
        self.assertEqual(RunnableStatus.RUNNING, executor.status)
        self.price = Decimal("94")
        await self.poll(executor)
        self.assertEqual(CloseType.STOP_LOSS, executor.close_type)

    async def test_a_level_that_waits_for_the_fills_of_its_take_profit_order_is_in_the_position(self):
        """
        0.3 ETH more were bought while the take profit order was out. The exchange calls that order filled before it
        reports its fills, so the round is not stored yet.
        """
        self.tracker.TRADE_FILLS_WAIT_TIMEOUT = 0.01
        executor = self.a_grid()
        await self.poll(executor)
        await self.open("OID-BUY-1")
        self.fill("OID-BUY-1", "0.4")
        await self.update("OID-BUY-1", OrderState.CANCELED)
        await self.poll(executor)
        self.fill("OID-BUY-1", "0.3", trade="LATE")
        await self.open("OID-SELL-2")
        await self.update("OID-SELL-2", OrderState.FILLED)
        await self.poll(executor)
        self.assertEqual(Decimal("0.3"), executor.position_size_base)

        executor.early_stop()
        await self.poll(executor)

        self.assert_placed(OID_SELL_2="0.4", OID_SELL_3="0.3")
        self.fill("OID-SELL-2", "0.4", trade="LATE")
        await self.complete("OID-SELL-3")
        await self.poll(executor)
        self.assert_ended(executor, CloseType.EARLY_STOP)
        self.assertEqual(["OID-BUY-1", "OID-SELL-2", "OID-SELL-3"],
                         [order["client_order_id"] for order in executor._filled_orders])


class TestZeroLimitPriceOfAGrid(OtherExecutorsTestCase):
    """0 means that the grid has no limit price, for both sides, in its configuration and in the executor."""

    def is_stopped_at(self, price, **config) -> bool:
        self.price = Decimal("100")
        executor = self.a_grid(**config)
        self.price = Decimal(price)
        self.assertTrue(executor.update_metrics())
        is_limit_reached = executor.limit_price_condition()
        self.assertEqual(is_limit_reached, executor.control_triple_barrier())
        self.assertEqual(CloseType.STOP_LOSS if is_limit_reached else None, executor.close_type)
        return is_limit_reached

    def test_zero_never_stops_the_grid(self):
        self.assertFalse(self.is_stopped_at("0.01", side=TradeType.BUY, limit_price=Decimal("0")))
        self.assertFalse(self.is_stopped_at("1000000", side=TradeType.SELL, limit_price=Decimal("0")))

    def test_any_other_limit_does(self):
        for side, limit_price, before, reached in (
                (TradeType.BUY, "80", "81", "79"), (TradeType.SELL, "120", "119", "121")):
            with self.subTest(side):
                config = dict(side=side, limit_price=Decimal(limit_price))
                self.assertFalse(self.is_stopped_at(before, **config))
                self.assertTrue(self.is_stopped_at(limit_price, **config))
                self.assertTrue(self.is_stopped_at(reached, **config))

    def test_a_limit_that_makes_no_sense_is_rejected(self):
        """Inside the range, on its winning side, below zero, or not a number."""
        for side, limit_prices in (
                (TradeType.BUY, ("95", "120", "-1", "NaN", "Infinity")),
                (TradeType.SELL, ("105", "80", "-1", "NaN", "Infinity"))):
            for limit_price in limit_prices:
                with self.subTest(side, limit_price=limit_price):
                    with self.assertRaises(ValueError):
                        a_grid_config(side=side, limit_price=Decimal(limit_price))


class TestDCA(OtherExecutorsTestCase):
    """The first level buys 1 ETH at 100, and the second one, if there is one, 2 ETH at 90."""

    TWO_LEVELS = dict(amounts=("100", "180"), prices=("100", "90"))

    async def test_a_failed_order_is_placed_again_for_its_own_level(self):
        executor = self.a_dca(**self.TWO_LEVELS)
        await self.poll(executor, 2)
        await self.open("OID-BUY-2")
        await self.reject("OID-BUY-1")

        await self.poll(executor, 3)

        self.assert_placed(OID_BUY_2="2", OID_BUY_3="1")

    async def test_a_failed_order_that_has_filled_partly_keeps_its_level(self):
        executor = self.a_dca(**self.TWO_LEVELS)
        await self.poll(executor)
        await self.open("OID-BUY-1")
        self.fill("OID-BUY-1", "0.4")
        await self.update("OID-BUY-1", OrderState.FAILED)

        await self.poll(executor, 3)

        self.assert_placed(OID_BUY_2="2")
        self.assertEqual(Decimal("0.4"), executor.open_filled_amount)

    async def test_failures_with_nothing_filled(self):
        executor = self.a_dca()
        for order_id in ("OID-BUY-1", "OID-BUY-2"):
            await self.poll(executor)
            await self.reject(order_id)

        await self.poll(executor)

        self.assert_placed(OID_BUY_2="1")
        self.assert_ended(executor, CloseType.FAILED)

    async def test_failures_while_the_order_of_another_level_has_filled_partly(self):
        executor = self.a_dca(**self.TWO_LEVELS)
        await self.poll(executor, 2)
        await self.open("OID-BUY-2")
        self.fill("OID-BUY-2", "0.6")
        await self.reject("OID-BUY-1")
        await self.poll(executor)
        await self.reject("OID-BUY-3")

        await self.poll(executor, MANY_POLLS)

        self.assert_is_waiting(executor)
        await self.update("OID-BUY-2", OrderState.CANCELED)
        await self.poll(executor)
        self.assert_placed(OID_BUY_2="2", OID_BUY_3="1")
        self.assert_ended(executor, CloseType.POSITION_HOLD, held=[("OID-BUY-2", "0.6")])

    async def test_what_a_failed_close_order_has_closed_is_not_closed_again(self):
        executor = self.a_dca()
        await self.poll(executor)
        await self.complete("OID-BUY-1")
        executor.early_stop()
        await self.open("OID-SELL-2")
        self.fill("OID-SELL-2", "0.3")
        await self.update("OID-SELL-2", OrderState.FAILED)

        await self.poll(executor)

        self.assert_placed(OID_SELL_2="1", OID_SELL_3="0.7")
        await self.complete("OID-SELL-3")
        await self.poll(executor)
        self.assert_ended(executor, CloseType.EARLY_STOP)

    async def test_a_dropped_close_order_has_only_closed_what_had_filled(self):
        executor = self.a_dca()
        await self.poll(executor)
        await self.complete("OID-BUY-1")
        executor.early_stop()
        await self.drop_it_while_a_filled_answer_waits("OID-SELL-2", filled="0.3")

        await self.poll(executor)

        self.assert_placed(OID_SELL_2="1", OID_SELL_3="0.7")
        await self.complete("OID-SELL-3")
        await self.poll(executor)
        self.assert_ended(executor, CloseType.EARLY_STOP)

    async def test_a_nearly_filled_close_order_that_was_lost_has_only_closed_what_had_filled(self):
        """The tracker reports such an order as completed when it loses it, and sends no failure event."""
        executor = self.a_dca(amounts=("100000000",))
        await self.poll(executor)
        await self.complete("OID-BUY-1")
        executor.early_stop()
        await self.drop_it_while_a_filled_answer_waits("OID-SELL-2", filled="999999.9995")

        await self.poll(executor)

        self.assert_ended(executor, CloseType.POSITION_HOLD, held=[
            ("OID-BUY-1", "1000000"), ("OID-SELL-2", "999999.9995")])

    async def test_a_failed_order_with_a_rest_below_the_quantity_step_is_not_a_failed_attempt(self):
        """Two failed attempts would end the executor."""
        executor = self.a_dca(**self.TWO_LEVELS)
        await self.poll(executor, 2)
        for order_id, filled in (("OID-BUY-1", "0.99995"), ("OID-BUY-2", "1.99995")):
            await self.open(order_id)
            self.fill(order_id, filled)
            await self.update(order_id, OrderState.FAILED)

        await self.poll(executor)

        self.assert_placed(OID_BUY_2="2")
        self.assertEqual(0, executor._current_retries)
        self.assertEqual(RunnableStatus.RUNNING, executor.status)

    async def test_a_second_stop_places_no_second_close_order(self):
        executor = self.a_dca()
        await self.poll(executor)
        await self.complete("OID-BUY-1")
        executor.early_stop()

        executor.early_stop()
        await self.poll(executor, 3)

        self.assert_placed(OID_SELL_2="1")
        await self.complete("OID-SELL-2")
        await self.poll(executor)
        self.assert_ended(executor, CloseType.EARLY_STOP)

    async def test_a_lost_close_order_is_not_replaced_until_the_connector_drops_it(self):
        executor = self.a_dca()
        await self.poll(executor)
        await self.complete("OID-BUY-1")
        executor.early_stop()
        await self.open("OID-SELL-2")
        await self.lose("OID-SELL-2")

        await self.poll(executor, MANY_POLLS)

        self.assert_placed(OID_SELL_2="1")
        self.assert_is_waiting(executor)
        await self.drop("OID-SELL-2")
        await self.poll(executor)
        self.assert_placed(OID_SELL_2="1", OID_SELL_3="1")
        await self.complete("OID-SELL-3")
        await self.poll(executor)
        self.assert_ended(executor, CloseType.EARLY_STOP)

    async def test_a_close_order_without_a_fill_does_not_hide_the_profit(self):
        """A market order is placed without a price, so the price of the one that was cancelled is not a number."""
        executor = self.a_dca()
        await self.poll(executor)
        await self.complete("OID-BUY-1")
        executor.early_stop()
        await self.open("OID-SELL-2")
        await self.update("OID-SELL-2", OrderState.CANCELED)
        await self.poll(executor)
        self.assert_placed(OID_SELL_2="1", OID_SELL_3="1")
        self.price = Decimal("110")
        await self.complete("OID-SELL-3")

        await self.poll(executor)

        self.assert_ended(executor, CloseType.EARLY_STOP)
        info = executor.executor_info
        self.assertEqual((Decimal("210"), Decimal("9.92")), (info.filled_amount_quote, info.net_pnl_quote))

    async def test_a_held_position_has_its_volume_when_no_close_order_has_filled(self):
        executor = self.a_dca()
        await self.poll(executor)
        await self.complete("OID-BUY-1")
        executor.early_stop()
        for order_id in ("OID-SELL-2", "OID-SELL-3", "OID-SELL-4"):
            await self.open(order_id)
            await self.update(order_id, OrderState.CANCELED)
            await self.poll(executor)

        self.assert_placed(OID_SELL_2="1", OID_SELL_3="1", OID_SELL_4="1")
        self.assert_ended(executor, CloseType.POSITION_HOLD, held=[("OID-BUY-1", "1")])
        for price in ("100", "NaN"):
            with self.subTest(price=price):
                self.price = Decimal(price)
                self.assert_held_totals(executor, volume="100", fees="0.04")


class TestTWAP(OtherExecutorsTestCase):
    MAKER = dict(mode=TWAPMode.MAKER, limit_order_buffer=Decimal("0"), order_resubmission_time=20)

    async def a_resting_order(self) -> TWAPExecutor:
        """The first order has rested for more than 20 seconds, and the executor has just asked to cancel it."""
        executor = self.a_twap(**self.MAKER)
        await self.poll(executor)
        await self.open("OID-BUY-1")
        await self.poll(executor, 4)
        self.strategy.cancel.assert_called_once_with("binance", "ETH-USDT", "OID-BUY-1")
        self.assert_placed()
        return executor

    async def test_an_order_that_rests_too_long_is_only_replaced_once_it_is_cancelled(self):
        executor = await self.a_resting_order()
        self.fill("OID-BUY-1", "0.3")
        await self.poll(executor, 5)
        self.assert_placed()
        self.assertEqual(2, self.strategy.cancel.call_count)  # the first request got no answer for 20 seconds
        await self.update("OID-BUY-1", OrderState.PENDING_CANCEL)
        await self.poll(executor, 5)
        self.assert_placed()
        self.assertEqual(2, self.strategy.cancel.call_count)

        await self.update("OID-BUY-1", OrderState.CANCELED)
        await self.poll(executor)

        self.assert_placed(OID_BUY_2="0.85")  # 170 USDT are left for two orders
        self.assertEqual(Decimal("30"), executor.filled_amount_quote)

    async def test_ends_when_the_total_amount_is_used_up_before_the_last_slot_is(self):
        """The rest of a cancelled order is smaller than what can be placed. The plan waited for its order for good."""
        executor = self.a_twap(**{**self.MAKER, "total_duration": 1, "order_interval": 1})
        self.strategy.current_timestamp = 1100.0
        await self.poll(executor)
        self.assertEqual({"OID-BUY-1": Decimal("1"), "OID-BUY-2": Decimal("1")}, self.placed)
        await self.complete("OID-BUY-1")
        await self.open("OID-BUY-2")
        self.fill("OID-BUY-2", "0.4", price=Decimal("100"))
        self.fill("OID-BUY-2", "0.59", trade="BETTER", price=Decimal("101.694"))
        executor._refresh_requests["OID-BUY-2"] = 1100.0
        await self.update("OID-BUY-2", OrderState.CANCELED)

        await self.poll(executor, 4)

        self.assertEqual(["OID-BUY-1", "OID-BUY-2"], list(self.placed))
        self.assertEqual((RunnableStatus.TERMINATED, CloseType.COMPLETED), (executor.status, executor.close_type))

    async def test_does_not_end_when_an_open_order_gives_back_its_part(self):
        """
        The first order has used up its share before its cancel, so nothing is left as long as the other two are open.
        Then the second one is cancelled without a fill, and the third one fills before the next turn. It ended there,
        with 200 of 300 USDT.
        """
        executor = self.a_twap(**{
            **self.MAKER, "total_amount_quote": Decimal("300"), "total_duration": 2, "order_interval": 1})
        self.strategy.current_timestamp = 1100.0
        await self.poll(executor)
        self.assertEqual({f"OID-BUY-{number}": Decimal("1") for number in (1, 2, 3)}, self.placed)
        for number in (1, 2, 3):
            await self.open(f"OID-BUY-{number}")
        self.fill("OID-BUY-1", "0.99", price=Decimal("101.0101"))
        executor._refresh_requests.update({"OID-BUY-1": 1100.0, "OID-BUY-2": 1100.0})
        await self.update("OID-BUY-1", OrderState.CANCELED)
        await self.poll(executor)
        self.assertTrue(executor._is_budget_spent)

        await self.update("OID-BUY-2", OrderState.CANCELED)
        await self.complete("OID-BUY-3")
        self.assertEqual(RunnableStatus.RUNNING, executor.status)
        await self.poll(executor)

        self.assertEqual(["OID-BUY-4", "OID-BUY-5"], list(self.placed)[3:])
        self.assertAlmostEqual(1, float(self.placed["OID-BUY-4"] + self.placed["OID-BUY-5"]), places=3)

    def test_a_purchase_needs_a_price_above_zero(self):
        """With a buffer of 1 the price was zero, and the executor divided by it in every turn."""
        for buffer in ("1", "1.5"):
            with self.assertRaisesRegex(ValueError, "limit_order_buffer"):
                self.a_twap(**{**self.MAKER, "limit_order_buffer": Decimal(buffer)})
            self.a_twap(**{**self.MAKER, "limit_order_buffer": Decimal(buffer), "side": TradeType.SELL})

    async def test_a_maker_slice_is_sized_at_its_own_price(self):
        """It sells for 105, so 100 USDT are 0.952 ETH. It asked for 1 ETH, which is more than its share."""
        executor = self.a_twap(**{**self.MAKER, "limit_order_buffer": Decimal("0.05"), "side": TradeType.SELL})
        await self.poll(executor)

        self.assertAlmostEqual(100 / 105, float(self.placed["OID-SELL-1"]), places=9)

    async def test_an_order_that_fills_before_its_cancel_is_not_replaced(self):
        executor = await self.a_resting_order()
        await self.complete("OID-BUY-1")

        await self.poll(executor, 3)

        self.assert_placed()
        self.assertEqual(Decimal("100"), executor.filled_amount_quote)

    async def test_a_rest_below_the_quantity_step_is_not_placed_again(self):
        executor = await self.a_resting_order()
        self.fill("OID-BUY-1", "0.99995")
        await self.update("OID-BUY-1", OrderState.CANCELED)
        await self.poll(executor, 3)
        self.assert_placed()

        self.strategy.current_timestamp = 1100.0
        await self.poll(executor)
        await self.complete("OID-BUY-2")
        await self.poll(executor, 2)

        self.assertEqual(["OID-BUY-1", "OID-BUY-2"], list(self.placed))
        self.assert_ended(executor, CloseType.COMPLETED)

    async def test_a_part_that_is_not_reported_yet_is_not_bought_again(self):
        """The exchange calls the first order filled, and 60 of its 100 USDT are reported after the second order."""
        self.tracker.TRADE_FILLS_WAIT_TIMEOUT = 0.01
        executor = self.a_twap()
        await self.poll(executor)
        await self.open("OID-BUY-1")
        self.fill("OID-BUY-1", "0.4")
        await self.update("OID-BUY-1", OrderState.FILLED)
        self.strategy.current_timestamp = 1100.0

        await self.poll(executor)

        self.assert_placed(OID_BUY_2="1")
        self.fill("OID-BUY-1", "0.6", trade="LATE")
        self.assertEqual(Decimal("100"), executor.filled_amount_quote)

    async def test_an_order_that_was_completed_counts_in_full_after_it_has_left_the_tracker(self):
        """The tracker does not have a dropped order either. Only the loss tells the two apart."""
        self.tracker.TRADE_FILLS_WAIT_TIMEOUT = 0.01
        executor = self.a_twap()
        await self.poll(executor)
        await self.open("OID-BUY-1")
        self.fill("OID-BUY-1", "0.4")
        await self.update("OID-BUY-1", OrderState.FILLED)
        self.tracker._cached_orders.clear()
        self.assertNotIn("OID-BUY-1", self.tracker.all_fillable_orders)
        self.strategy.current_timestamp = 1100.0

        await self.poll(executor)

        self.assert_placed(OID_BUY_2="1")
        self.assertEqual(0, executor._current_retries)

    async def test_a_dropped_order_counts_with_what_had_filled(self):
        """170 USDT are left for two orders."""
        executor = self.a_twap()
        await self.poll(executor)
        await self.drop_it_while_a_filled_answer_waits("OID-BUY-1", filled="0.3")

        await self.poll(executor, 2)

        self.assert_placed(OID_BUY_2="0.85")
        self.assertEqual(1, executor._current_retries)
        self.assertEqual(Decimal("30"), executor.filled_amount_quote)

    async def test_a_nearly_filled_order_that_has_failed_is_placed_again_for_the_rest(self):
        """0.0005 ETH of a million were not bought. That is five quantity steps."""
        executor = self.a_twap(total_amount_quote=Decimal("200000000"))
        await self.poll(executor)
        await self.open("OID-BUY-1")
        self.fill("OID-BUY-1", "999999.9995")
        await self.update("OID-BUY-1", OrderState.FAILED)

        await self.poll(executor)

        self.assertEqual({"OID-BUY-1": Decimal("1000000"), "OID-BUY-2": Decimal("500000.00025")}, self.placed)

    async def test_an_order_that_is_not_confirmed_yet_is_not_placed_twice(self):
        """The first order was cancelled, and the second slice is due just after another one has taken its place."""
        executor = await self.a_resting_order()
        await self.update("OID-BUY-1", OrderState.CANCELED)
        self.strategy.current_timestamp = 1090.0
        await self.poll(executor)
        self.assert_placed(OID_BUY_2="1")
        self.track("OID-BUY-2")
        self.assertEqual(OrderState.PENDING_CREATE, self.tracker.fetch_order("OID-BUY-2").current_state)

        await self.poll(executor)

        self.assert_placed(OID_BUY_2="1", OID_BUY_3="1")
        await self.complete("OID-BUY-2")
        await self.complete("OID-BUY-3")
        await self.poll(executor)
        self.assert_ended(executor, CloseType.COMPLETED)
        self.assertEqual(Decimal("200"), executor.filled_amount_quote)

    async def test_a_failed_order_with_a_rest_below_the_quantity_step_is_not_placed_again(self):
        executor = self.a_twap()
        await self.poll(executor)
        await self.complete("OID-BUY-1")
        self.strategy.current_timestamp = 1100.0
        await self.poll(executor)
        await self.open("OID-BUY-2")
        self.fill("OID-BUY-2", "0.99995")
        await self.update("OID-BUY-2", OrderState.FAILED)

        await self.poll(executor, 2)

        self.assert_placed(OID_BUY_2="1")
        self.assertEqual(0, executor._current_retries)
        self.assert_ended(executor, CloseType.COMPLETED)

    async def test_what_has_filled_counts_at_its_price_and_the_rest_at_the_price_of_the_order(self):
        """0.4 ETH were bought at 90, and 0.6 rest at 100. That is 96 of 200 USDT."""
        executor = self.a_twap()
        await self.poll(executor)
        await self.open("OID-BUY-1")
        self.fill("OID-BUY-1", "0.4", price=Decimal("90"))
        self.strategy.current_timestamp = 1100.0

        await self.poll(executor)

        self.assert_placed(OID_BUY_2="1.04")

    async def test_an_order_that_is_not_confirmed_yet_counts_at_the_price_it_was_submitted_at(self):
        """1 ETH was submitted at 100. The market is at 80 when the next slice is due, for the other 100 USDT."""
        executor = await self.a_resting_order()
        await self.update("OID-BUY-1", OrderState.CANCELED)
        self.strategy.current_timestamp = 1090.0
        await self.poll(executor)
        self.assert_placed(OID_BUY_2="1")
        self.track("OID-BUY-2")
        self.price = Decimal("80")

        await self.poll(executor)

        self.assert_placed(OID_BUY_2="1", OID_BUY_3="1.25")

    async def test_two_orders_that_are_due_together_share_what_is_left(self):
        executor = self.a_twap()
        self.strategy.current_timestamp = 1100.0

        await self.poll(executor)

        self.assert_placed(OID_BUY_2="1")

    async def test_an_open_order_that_has_filled_partly_counts_once(self):
        executor = self.a_twap()
        await self.poll(executor)
        await self.open("OID-BUY-1")
        self.fill("OID-BUY-1", "0.4")
        self.strategy.current_timestamp = 1100.0

        await self.poll(executor)

        self.assert_placed(OID_BUY_2="1")

    async def test_the_last_order_has_to_fill_before_the_executor_is_complete(self):
        """An order that was only just placed is not in the connector yet. It used to count as filled."""
        executor = self.a_twap()
        await self.poll(executor)
        await self.complete("OID-BUY-1")
        self.strategy.current_timestamp = 1100.0
        await self.poll(executor)
        self.assert_placed(OID_BUY_2="1")
        self.assertEqual(RunnableStatus.RUNNING, executor.status)

        await self.complete("OID-BUY-2")
        await self.poll(executor)

        self.assert_ended(executor, CloseType.COMPLETED)
        self.assertEqual(Decimal("200"), executor.filled_amount_quote)
        self.assertEqual(Decimal("0.08"), executor.cum_fees_quote)

    async def test_what_a_failed_order_has_filled_is_not_bought_again(self):
        """160 USDT are left for two orders."""
        executor = self.a_twap()
        await self.poll(executor)
        await self.open("OID-BUY-1")
        self.fill("OID-BUY-1", "0.4")
        await self.update("OID-BUY-1", OrderState.FAILED)

        await self.poll(executor)

        self.assert_placed(OID_BUY_2="0.8")
        self.assertEqual(Decimal("40"), executor.filled_amount_quote)

    async def test_failures_with_nothing_filled(self):
        executor = self.a_twap()
        for order_id in ("OID-BUY-1", "OID-BUY-2", "OID-BUY-3"):
            await self.poll(executor)
            await self.reject(order_id)

        await self.poll(executor)

        self.assert_placed(OID_BUY_2="1", OID_BUY_3="1")
        self.assert_ended(executor, CloseType.FAILED)

    async def test_failures_while_an_earlier_order_has_filled_partly(self):
        executor = self.a_twap()
        await self.poll(executor)
        await self.open("OID-BUY-1")
        self.fill("OID-BUY-1", "0.4")
        self.strategy.current_timestamp = 1100.0
        for order_id in ("OID-BUY-2", "OID-BUY-3", "OID-BUY-4"):
            await self.poll(executor)
            await self.reject(order_id)

        await self.poll(executor, MANY_POLLS)

        self.assert_is_waiting(executor)
        await self.update("OID-BUY-1", OrderState.CANCELED)
        await self.poll(executor)
        self.assertEqual(["OID-BUY-1", "OID-BUY-2", "OID-BUY-3", "OID-BUY-4"], list(self.placed))
        self.assert_ended(executor, CloseType.POSITION_HOLD, held=[("OID-BUY-1", "0.4")])


class TwoMarketsTestCase(OtherExecutorsTestCase):
    """Buys on Binance and sells on KuCoin. An executor of this kind cannot hand over what it holds."""

    def setUp(self):
        super().setUp()
        self.start_patch(patch.object(RateOracle, "_shared_instance", MagicMock()))
        self.markets = {}
        for name in ("binance", "kucoin"):
            self.connect(ExchangePyBase)
            self.connector.supported_order_types = MagicMock(return_value=[OrderType.LIMIT, OrderType.MARKET])
            self.connector.get_quote_price = AsyncMock(return_value=Decimal("100"))
            self.markets[name] = (self.connector, self.tracker, self.events)
        self.strategy.connectors = {name: connector for name, (connector, _, _) in self.markets.items()}
        self.pairs = dict(
            buying_market=ConnectorPair(connector_name="binance", trading_pair="ETH-USDT"),
            selling_market=ConnectorPair(connector_name="kucoin", trading_pair="ETH-USDT"),
        )

    def at(self, name):
        """What the test says from now on happens to an order at this exchange."""
        self.connector, self.tracker, self.events = self.markets[name]

    @staticmethod
    def a_failure_of(order_id) -> MarketOrderFailureEvent:
        return MarketOrderFailureEvent(timestamp=1000.0, order_id=order_id, order_type=OrderType.MARKET)


class TestXEMM(TwoMarketsTestCase):
    def an_xemm(self) -> XEMMExecutor:
        self.start_patch(patch.object(XEMMExecutor, "update_tx_costs", new_callable=AsyncMock))
        executor = XEMMExecutor(self.strategy, XEMMExecutorConfig(
            id="test-xemm", timestamp=1000.0, maker_side=TradeType.BUY, order_amount=Decimal("1"),
            min_profitability=Decimal("0.01"), target_profitability=Decimal("0.015"),
            max_profitability=Decimal("0.02"), **self.pairs), update_interval=0, max_retries=2)
        executor._tx_cost_pct = Decimal("0.001")
        return self.running(executor)

    async def an_xemm_with_a_filled_maker_order(self) -> XEMMExecutor:
        executor = self.an_xemm()
        await self.poll(executor)
        self.at("binance")
        await self.complete("OID-BUY-1")
        self.assert_placed(OID_SELL_2="1")
        self.at("kucoin")
        return executor

    async def test_maker_orders_that_are_all_rejected(self):
        executor = self.an_xemm()
        self.at("binance")
        for order_id in ("OID-BUY-1", "OID-BUY-2", "OID-BUY-3"):
            await self.poll(executor)
            await self.reject(order_id)

        await self.poll(executor)

        self.assert_placed(OID_BUY_2="1", OID_BUY_3="1")
        self.assert_ended(executor, CloseType.FAILED)

    async def test_a_filled_maker_order_whose_hedge_fails_is_not_a_failure(self):
        executor = await self.an_xemm_with_a_filled_maker_order()
        for order_id in ("OID-SELL-2", "OID-SELL-3", "OID-SELL-4"):
            await self.reject(order_id)

        await self.poll(executor, MANY_POLLS)

        self.assert_placed(OID_SELL_2="1", OID_SELL_3="1", OID_SELL_4="1")
        self.assert_is_waiting(executor)
        self.assertIsNone(executor.close_type)

    async def test_a_lost_hedge_at_the_limit_that_fills_after_all(self):
        executor = await self.an_xemm_with_a_filled_maker_order()
        await self.reject("OID-SELL-2")
        await self.reject("OID-SELL-3")
        await self.open("OID-SELL-4")
        await self.lose("OID-SELL-4")
        await self.poll(executor, 3)
        self.assert_is_waiting(executor)

        self.fill("OID-SELL-4", "1")
        await self.poll(executor)

        self.assert_placed(OID_SELL_2="1", OID_SELL_3="1", OID_SELL_4="1")
        self.assertEqual(RunnableStatus.TERMINATED, executor.status)
        self.assertIsNone(executor.close_type)
        self.assertEqual(Decimal("0.08"), executor.cum_fees_quote)

    async def test_a_lost_maker_order_that_fills_is_hedged(self):
        """No event says that a lost order is complete."""
        executor = self.an_xemm()
        await self.poll(executor)
        self.at("binance")
        await self.open("OID-BUY-1")
        await self.lose("OID-BUY-1")
        await self.poll(executor, MANY_POLLS)
        self.assert_placed()
        self.strategy.cancel.assert_not_called()
        self.assertEqual(RunnableStatus.RUNNING, executor.status)

        self.fill("OID-BUY-1", "1")
        await self.poll(executor, 3)

        self.assert_placed(OID_SELL_2="1")
        self.assert_is_waiting(executor)
        self.at("kucoin")
        await self.complete("OID-SELL-2")
        await self.poll(executor)
        self.assertEqual(RunnableStatus.TERMINATED, executor.status)
        self.assertEqual(Decimal("0.08"), executor.cum_fees_quote)

    async def test_a_lost_maker_order_is_replaced_once_the_connector_drops_it(self):
        executor = self.an_xemm()
        await self.poll(executor)
        self.at("binance")
        await self.open("OID-BUY-1")
        await self.lose("OID-BUY-1")
        await self.poll(executor)
        self.assertEqual(0, executor._current_retries)
        await self.drop("OID-BUY-1")

        await self.poll(executor)

        self.assert_placed(OID_BUY_2="1")
        self.assertEqual(1, executor._current_retries)

    async def test_a_lost_hedge_is_replaced_once_the_connector_drops_it(self):
        """The next one is for what the lost one has not sold."""
        executor = await self.an_xemm_with_a_filled_maker_order()
        await self.open("OID-SELL-2")
        await self.lose("OID-SELL-2")
        self.fill("OID-SELL-2", "0.4")
        await self.poll(executor, MANY_POLLS)
        self.assert_placed(OID_SELL_2="1")
        self.assert_is_waiting(executor)
        await self.drop("OID-SELL-2")

        await self.poll(executor)

        self.assert_placed(OID_SELL_2="1", OID_SELL_3="0.6")
        self.assert_is_waiting(executor)

    async def test_what_a_failed_hedge_has_sold_is_not_sold_again(self):
        await self.assert_only_the_rest_is_hedged_again(self.fill)

    async def test_what_only_an_event_reports_of_a_failed_hedge_is_not_sold_again(self):
        await self.assert_only_the_rest_is_hedged_again(self.fill_from_history)

    async def assert_only_the_rest_is_hedged_again(self, fill):
        executor = await self.an_xemm_with_a_filled_maker_order()
        await self.open("OID-SELL-2")
        fill("OID-SELL-2", Decimal("0.4"))
        await self.update("OID-SELL-2", OrderState.FAILED)

        self.assert_placed(OID_SELL_2="1", OID_SELL_3="0.6")
        await self.complete("OID-SELL-3")
        await self.poll(executor)

        self.assertEqual(RunnableStatus.TERMINATED, executor.status)
        self.assertEqual(Decimal("0.12"), executor.cum_fees_quote)
        self.assertEqual(Decimal("-0.12"), executor.net_pnl_quote)

    async def test_a_fill_that_is_reported_after_the_limit_completes_the_hedge(self):
        executor = await self.an_xemm_with_a_filled_maker_order()
        for order_id in ("OID-SELL-2", "OID-SELL-3", "OID-SELL-4"):
            await self.reject(order_id)
        await self.poll(executor)
        self.assert_is_waiting(executor)

        self.fill_from_history("OID-SELL-2", Decimal("1"))
        await self.poll(executor)

        self.assert_placed(OID_SELL_2="1", OID_SELL_3="1", OID_SELL_4="1")
        self.assertEqual(RunnableStatus.TERMINATED, executor.status)
        self.assertEqual(Decimal("-0.08"), executor.net_pnl_quote)

    async def test_failed_maker_orders_of_which_one_has_filled_partly(self):
        await self.assert_a_partial_fill_is_not_a_failure(self.open)

    async def test_a_partly_filled_maker_order_whose_creation_event_was_missed(self):
        await self.assert_a_partial_fill_is_not_a_failure(self.open_unannounced)

    async def assert_a_partial_fill_is_not_a_failure(self, open_order):
        executor = self.an_xemm()
        self.at("binance")
        await self.poll(executor)
        await open_order("OID-BUY-1")
        self.fill("OID-BUY-1", "0.4")
        await self.update("OID-BUY-1", OrderState.FAILED)
        for order_id in ("OID-BUY-2", "OID-BUY-3"):
            await self.poll(executor)
            await self.reject(order_id)

        await self.poll(executor, MANY_POLLS)

        self.assert_placed(OID_BUY_2="1", OID_BUY_3="1")
        self.assertEqual(RunnableStatus.RUNNING, executor.status)
        self.assertIsNone(executor.close_type)

    async def test_a_maker_order_that_fills_while_the_prices_are_read_is_kept(self):
        executor = self.an_xemm()
        await self.poll(executor)
        self.at("binance")
        await self.open("OID-BUY-1")

        async def quote_price(*_):
            await self.complete("OID-BUY-1")
            return Decimal("100")

        self.markets["kucoin"][0].get_quote_price.side_effect = quote_price
        await self.poll(executor)

        self.assert_placed(OID_SELL_2="1")
        self.assertEqual("OID-BUY-1", executor.maker_order.order_id)
        self.strategy.cancel.assert_not_called()

    async def test_both_exchanges_use_the_same_order_id(self):
        """Some connectors count their order IDs up from the time, so the ID alone does not name an order."""
        executor = self.an_xemm()
        self.strategy.buy.side_effect = ["1000"]
        self.strategy.sell.side_effect = ["1000", "1001"]
        await self.poll(executor)
        executor.process_order_completed_event(None, self.markets["binance"][0], BuyOrderCompletedEvent(
            timestamp=1000.0, order_id="1000", base_asset="ETH", quote_asset="USDT", base_asset_amount=Decimal("1"),
            quote_asset_amount=Decimal("100"), order_type=OrderType.LIMIT))
        self.assertEqual("1000", executor.taker_order.order_id)

        executor.process_order_failed_event(None, self.markets["kucoin"][0], self.a_failure_of("1000"))

        self.assertEqual("1000", executor.maker_order.order_id)
        self.assertEqual("1001", executor.taker_order.order_id)


class TestArbitrage(TwoMarketsTestCase):
    def an_arbitrage_executor(self, amount="10") -> ArbitrageExecutor:
        return self.running(ArbitrageExecutor(self.strategy, ArbitrageExecutorConfig(
            id="test-arbitrage", timestamp=1000.0, order_amount=Decimal(amount), min_profitability=Decimal("0.01"),
            **self.pairs), update_interval=0, max_retries=2))

    async def an_arbitrage(self, **config) -> ArbitrageExecutor:
        """Both legs, of 10 ETH each if the test does not say otherwise, are placed."""
        executor = self.an_arbitrage_executor(**config)
        await executor.execute_arbitrage()
        self.assert_orders("OID-BUY-1", "OID-SELL-2")
        return executor

    def assert_orders(self, *order_ids):
        self.assertEqual(list(order_ids), list(self.placed))

    async def reject_every_buy_order(self):
        self.at("binance")
        for order_id in ("OID-BUY-1", "OID-BUY-3", "OID-BUY-4"):
            await self.reject(order_id)

    async def test_one_leg_that_has_filled_is_not_a_failure(self):
        executor = await self.an_arbitrage()
        self.at("kucoin")
        await self.complete("OID-SELL-2")
        await self.reject_every_buy_order()

        await self.poll(executor, MANY_POLLS)

        self.assert_orders("OID-BUY-1", "OID-SELL-2", "OID-BUY-3", "OID-BUY-4")
        self.assert_is_waiting(executor)
        self.assertIsNone(executor.close_type)

    async def test_one_leg_that_can_still_fill_is_not_a_failure_until_it_has_ended(self):
        executor = await self.an_arbitrage()
        self.at("kucoin")
        await self.open("OID-SELL-2")
        await self.reject_every_buy_order()
        await self.poll(executor, MANY_POLLS)
        self.assert_is_waiting(executor)

        self.at("kucoin")
        await self.update("OID-SELL-2", OrderState.CANCELED)
        await self.poll(executor)

        self.assert_orders("OID-BUY-1", "OID-SELL-2", "OID-BUY-3", "OID-BUY-4")
        self.assert_ended(executor, CloseType.FAILED)

    async def test_what_a_failed_order_has_filled_is_not_bought_again(self):
        executor = await self.an_arbitrage()
        self.at("kucoin")
        await self.complete("OID-SELL-2")
        self.at("binance")
        await self.open("OID-BUY-1")
        self.fill("OID-BUY-1", "4")
        await self.update("OID-BUY-1", OrderState.FAILED)

        self.assertEqual(Decimal("6"), self.placed["OID-BUY-3"])
        await self.complete("OID-BUY-3")
        await self.poll(executor)

        self.assert_orders("OID-BUY-1", "OID-SELL-2", "OID-BUY-3")
        self.assert_ended(executor, CloseType.COMPLETED)
        self.assertEqual(Decimal("0.12"), executor.cum_fees_quote)
        self.assertEqual(Decimal("-0.12"), executor.net_pnl_quote)

    async def test_a_lost_leg_is_kept_and_can_still_complete_the_trade(self):
        executor = await self.an_arbitrage()
        self.at("kucoin")
        await self.complete("OID-SELL-2")
        self.at("binance")
        await self.open("OID-BUY-1")
        await self.lose("OID-BUY-1")
        await self.poll(executor, MANY_POLLS)
        self.assert_is_waiting(executor)

        self.fill("OID-BUY-1", "10")
        await self.poll(executor)

        self.assert_orders("OID-BUY-1", "OID-SELL-2")
        self.assert_ended(executor, CloseType.COMPLETED)

    async def test_a_lost_leg_is_replaced_once_the_connector_drops_it(self):
        executor = await self.an_arbitrage()
        self.at("binance")
        await self.open("OID-BUY-1")
        await self.lose("OID-BUY-1")
        await self.drop("OID-BUY-1")

        await self.poll(executor, 3)

        self.assert_orders("OID-BUY-1", "OID-SELL-2", "OID-BUY-3")

    async def test_a_leg_whose_creation_event_was_missed_completes_the_trade(self):
        executor = await self.an_arbitrage()
        self.at("binance")
        await self.open_unannounced("OID-BUY-1")
        await self.complete("OID-BUY-1")
        self.assertIsNone(executor.buy_order.order)
        self.at("kucoin")
        await self.complete("OID-SELL-2")

        await self.poll(executor)

        self.assert_ended(executor, CloseType.COMPLETED)

    async def test_a_fill_that_only_an_event_reports_is_not_bought_again(self):
        """Before the order has failed, and after the next one has been placed."""
        executor = await self.an_arbitrage()
        self.at("kucoin")
        await self.complete("OID-SELL-2")
        self.at("binance")
        await self.open("OID-BUY-1")
        self.fill_from_history("OID-BUY-1", Decimal("4"))
        await self.update("OID-BUY-1", OrderState.FAILED)
        self.assertEqual(Decimal("6"), self.placed["OID-BUY-3"])
        self.fill_from_history("OID-BUY-1", Decimal("1"), trade="LATE")
        await self.reject("OID-BUY-3")
        self.assertEqual(Decimal("5"), self.placed["OID-BUY-4"])

        await self.complete("OID-BUY-4")
        await self.poll(executor)

        self.assert_orders("OID-BUY-1", "OID-SELL-2", "OID-BUY-3", "OID-BUY-4")
        self.assert_ended(executor, CloseType.COMPLETED)
        self.assertEqual(Decimal("0.16"), executor.cum_fees_quote)
        self.assertEqual(Decimal("-0.16"), executor.net_pnl_quote)

    async def test_a_leg_that_is_nearly_filled_is_not_complete_while_it_is_live(self):
        """0.0005 ETH is five quantity steps, and InFlightOrder.is_filled overlooks it in an order of this size."""
        executor = await self.an_arbitrage(amount="1000000")
        self.at("kucoin")
        await self.complete("OID-SELL-2")
        self.at("binance")
        await self.open("OID-BUY-1")
        self.fill("OID-BUY-1", "999999.9995")
        await self.poll(executor, 3)
        self.assert_is_waiting(executor)

        self.fill("OID-BUY-1", "0.0005", trade="LAST")
        await self.poll(executor)

        self.assert_orders("OID-BUY-1", "OID-SELL-2")
        self.assert_ended(executor, CloseType.COMPLETED)
        self.assertEqual(Decimal("0.12"), executor.cum_fees_quote)

    async def test_a_nearly_filled_leg_that_has_failed_is_not_complete(self):
        """Another order is placed for the five quantity steps that were not bought."""
        executor = await self.an_arbitrage(amount="1000000")
        self.at("kucoin")
        await self.complete("OID-SELL-2")
        self.at("binance")
        await self.open("OID-BUY-1")
        self.fill("OID-BUY-1", "999999.9995")
        await self.update("OID-BUY-1", OrderState.FAILED)

        await self.poll(executor)

        self.assert_orders("OID-BUY-1", "OID-SELL-2", "OID-BUY-3")
        self.assertEqual(Decimal("0.0005"), self.placed["OID-BUY-3"])
        self.assert_is_waiting(executor)

    async def test_a_dropped_leg_is_not_complete_although_a_late_answer_calls_it_filled(self):
        """3 of 10 ETH were bought, and all 10 were sold."""
        executor = await self.an_arbitrage()
        self.at("kucoin")
        await self.complete("OID-SELL-2")
        self.at("binance")
        await self.drop_it_while_a_filled_answer_waits("OID-BUY-1", filled="3")

        await self.poll(executor, 3)

        self.assert_is_waiting(executor)
        self.assertIsNone(executor.close_type)

    async def test_a_nearly_filled_leg_that_was_lost_is_not_complete(self):
        """The tracker reports such an order as completed when it loses it, and sends no failure event."""
        executor = await self.an_arbitrage(amount="1000000")
        self.at("kucoin")
        await self.complete("OID-SELL-2")
        self.at("binance")
        await self.drop_it_while_a_filled_answer_waits("OID-BUY-1", filled="999999.9995")

        await self.poll(executor, 3)

        self.assert_is_waiting(executor)
        self.assertIsNone(executor.close_type)

    async def test_a_rest_below_the_quantity_step_completes_the_leg(self):
        executor = await self.an_arbitrage()
        self.at("kucoin")
        await self.complete("OID-SELL-2")
        self.at("binance")
        await self.open("OID-BUY-1")
        self.fill("OID-BUY-1", "9.99995")
        await self.update("OID-BUY-1", OrderState.FAILED)

        await self.poll(executor)

        self.assert_orders("OID-BUY-1", "OID-SELL-2")
        self.assert_ended(executor, CloseType.COMPLETED)

    async def test_both_exchanges_use_the_same_order_id(self):
        """Some connectors count their order IDs up from the time, so the ID alone does not name an order."""
        executor = self.an_arbitrage_executor()
        self.strategy.buy.side_effect = ["1000", "1001"]
        self.strategy.sell.side_effect = ["1000", "1002"]
        await executor.execute_arbitrage()
        binance, kucoin = (self.markets[name][0] for name in ("binance", "kucoin"))
        executor.process_order_filled_event(None, binance, OrderFilledEvent(
            timestamp=1000.0, order_id="1000", trading_pair="ETH-USDT", trade_type=TradeType.BUY,
            order_type=OrderType.MARKET, price=Decimal("100"), amount=Decimal("4"),
            trade_fee=AddedToCostTradeFee(), exchange_trade_id="T"))

        executor.process_order_failed_event(None, kucoin, self.a_failure_of("1000"))
        self.assertEqual(("1000", "1002"), (executor.buy_order.order_id, executor.sell_order.order_id))
        self.assertEqual(Decimal("10"), self.strategy.sell.call_args.args[2])

        executor.process_order_failed_event(None, binance, self.a_failure_of("1000"))
        self.assertEqual(("1001", "1002"), (executor.buy_order.order_id, executor.sell_order.order_id))
        self.assertEqual(Decimal("6"), self.strategy.buy.call_args.args[2])
