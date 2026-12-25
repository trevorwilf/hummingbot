"""A position that was there before the bot traded, and what a bot-level stop saves.

A position can come from three places: the wallet, the configuration, or the database. It must come
from one of them only, enter at a real price, and add no volume, fee or profit that nobody traded.
Like test_fill_accounting, this uses a real orchestrator and a real recorder on a database in memory.
"""
from decimal import Decimal
from test.hummingbot.strategy_v2.executors.order_executor.test_fill_accounting import FillAccountingTestCase
from test.hummingbot.strategy_v2.executors.test_retry_limit_and_fills import TwoMarketsTestCase
from unittest.mock import AsyncMock, MagicMock, patch

from controllers.generic.arbitrage_controller import ArbitrageControllerConfig
from hummingbot.connector.markets_recorder import MarketsRecorder
from hummingbot.core.data_type.common import OrderType, PositionMode, TradeType
from hummingbot.core.data_type.in_flight_order import InFlightOrder, OrderState, TradeUpdate
from hummingbot.core.data_type.trade_fee import AddedToCostTradeFee, TokenAmount
from hummingbot.core.rate_oracle.rate_oracle import RateOracle
from hummingbot.model.position import Position
from hummingbot.strategy.strategy_v2_base import StrategyV2Base
from hummingbot.strategy_v2.controllers.market_making_controller_base import MarketMakingControllerConfigBase
from hummingbot.strategy_v2.executors.arbitrage_executor.arbitrage_executor import ArbitrageExecutor
from hummingbot.strategy_v2.executors.arbitrage_executor.data_types import ArbitrageExecutorConfig
from hummingbot.strategy_v2.executors.data_types import ConnectorPair
from hummingbot.strategy_v2.executors.executor_orchestrator import ExecutorOrchestrator, PerformanceReport
from hummingbot.strategy_v2.executors.order_executor.order_executor import OrderExecutor
from hummingbot.strategy_v2.executors.position_executor.data_types import PositionExecutorConfig
from hummingbot.strategy_v2.executors.xemm_executor.data_types import XEMMExecutorConfig
from hummingbot.strategy_v2.executors.xemm_executor.xemm_executor import XEMMExecutor
from hummingbot.strategy_v2.models.base import RunnableStatus
from hummingbot.strategy_v2.models.executors import CloseType
from hummingbot.strategy_v2.models.executors_info import ExecutorInfo
from hummingbot.strategy_v2.models.position_config import InitialPositionConfig


class SeededPositionTestCase(FillAccountingTestCase):
    def seed_from_wallet(self, amount, price, side=TradeType.BUY, controller_id="main", trading_pair="ETH-USDT"):
        self.orchestrator.add_wallet_position(
            controller_id=controller_id, connector_name="binance", trading_pair=trading_pair, side=side,
            amount=Decimal(amount), entry_price=Decimal(price))

    def start_with(self, *initial_positions):
        """Start the bot with positions in the configuration of the controller."""
        self.orchestrator = ExecutorOrchestrator(
            strategy=self.strategy, initial_positions_by_controller={"main": list(initial_positions)})

    @staticmethod
    def an_initial_position(amount, connector_name="binance", trading_pair="ETH-USDT", side=TradeType.BUY):
        return InitialPositionConfig(
            connector_name=connector_name, trading_pair=trading_pair, amount=Decimal(amount), side=side)

    def assert_position(self, side, amount, entry_price, volume, fees, profit):
        """The only position, and the report, which has nothing else to count."""
        position = self.position()
        self.assertEqual(
            (side, Decimal(amount), Decimal(entry_price), Decimal(volume), Decimal(fees), Decimal(profit)),
            (position.side, position.amount, position.breakeven_price, position.volume_traded_quote,
             position.cum_fees_quote, position.global_pnl_quote))
        self.assert_counted(volume=volume, fees=fees, profit=profit)


class TestAPositionFromTheWallet(SeededPositionTestCase):
    async def seed_and_sell(self, *amounts, **expected):
        """Seed 2 at 100, sell these amounts at 110, and restart twice."""
        self.seed_from_wallet("2", "100")
        self.assert_position(TradeType.BUY, "2", "100", volume="0", fees="0", profit="0")
        self.set_mid_price("110")
        self.assert_position(TradeType.BUY, "2", "100", volume="0", fees="0", profit="20")

        for amount in amounts:
            await self.trade(TradeType.SELL, amount, "110")

        self.assert_position(**expected)
        for _ in range(2):
            await self.restart()
            self.assert_position(**expected)

    async def test_is_saved_and_reloaded(self):
        await self.seed_and_sell(
            side=TradeType.BUY, amount="2", entry_price="100", volume="0", fees="0", profit="20")

    async def test_then_a_partial_sale(self):
        await self.seed_and_sell(
            "0.5", side=TradeType.BUY, amount="1.5", entry_price="100", volume="55", fees="0.04", profit="19.96")

    async def test_then_a_full_sale(self):
        """In two steps. Nothing is held any more, so there is no entry price either."""
        await self.seed_and_sell(
            "0.5", "1.5", side=TradeType.BUY, amount="0", entry_price="0", volume="220", fees="0.08", profit="19.92")

    async def test_then_a_reversal(self):
        """Sells the 2, and 1 more. That one enters at the price of the sale."""
        await self.seed_and_sell(
            "3", side=TradeType.SELL, amount="1", entry_price="110", volume="330", fees="0.04", profit="19.96")

    async def test_on_the_sell_side(self):
        self.seed_from_wallet("2", "100", side=TradeType.SELL)
        self.assert_position(TradeType.SELL, "2", "100", volume="0", fees="0", profit="0")
        self.set_mid_price("90")

        await self.trade(TradeType.BUY, "1", "90")

        for _ in range(2):
            self.assert_position(TradeType.SELL, "1", "100", volume="90", fees="0.04", profit="19.96")
            await self.restart()

    async def test_is_never_seeded_twice(self):
        """The wallet is read again after a restart, and it still has what the reloaded position says."""
        self.seed_from_wallet("2", "100")
        for _ in range(2):
            self.seed_from_wallet("5", "120")
            self.assert_position(TradeType.BUY, "2", "100", volume="0", fees="0", profit="0")
            await self.restart()

        # Also if the reloaded position is a flat one: its history goes on.
        await self.trade(TradeType.SELL, "2", "110")
        await self.restart()
        self.seed_from_wallet("5", "120")
        self.assert_position(TradeType.BUY, "0", "0", volume="220", fees="0.04", profit="19.96")

    def set_balance(self, available, total):
        """The two differ if a balance limit is set, or if an order has reserved a part."""
        self.strategy.market_data_provider.get_available_balance.return_value = Decimal(available)
        self.strategy.market_data_provider.get_balance.return_value = Decimal(total)

    async def test_the_same_coins_are_seeded_once(self):
        """
        Each controller reads the whole balance, so two of them were given the same coins. The test had only a total
        balance. What is shared out is the available one: of the total, a balance limit can hold back a part.
        """
        self.strategy.controllers = {controller_id: MagicMock() for controller_id in ("main", "second", "third")}
        self.strategy.markets["binance"].add("ETH-BTC")
        self.set_balance(available="10", total="20")
        self.orchestrator = ExecutorOrchestrator(strategy=self.strategy)

        for _ in range(2):  # the second time, the first two positions come from the database
            self.seed_from_wallet("7", "100")
            self.seed_from_wallet("7", "100", controller_id="second", trading_pair="ETH-BTC")
            self.seed_from_wallet("7", "100", controller_id="third")

            self.assertEqual(
                {"main": [Decimal("7")], "second": [Decimal("3")], "third": []},
                {controller_id: [position.net_amount_base for position in positions]
                 for controller_id, positions in self.orchestrator.positions_held.items()})
            await self.restart()

    async def test_leaves_the_coins_of_a_position_that_still_waits_for_its_price(self):
        """The test had only a total balance. The available one is shared out, see the test above."""
        self.set_balance(available="10", total="20")
        self.start_with(self.an_initial_position("6"))

        self.seed_from_wallet("7", "100", controller_id="second", trading_pair="ETH-BTC")

        position, = self.orchestrator.positions_held["second"]
        self.assertEqual(Decimal("4"), position.net_amount_base)

    async def test_is_seeded_by_the_strategy_once_there_is_a_price(self):
        """An outage at the start used to store an entry price of NaN, or to end the seeding for good."""
        controller = MagicMock(_wallet_balance_seeded=False)
        controller.config = MarketMakingControllerConfigBase(
            id="main", controller_name="test_mm", connector_name="binance", trading_pair="ETH-USDT",
            total_amount_quote=Decimal("400"), buy_spreads=[0.01], sell_spreads=[0.01],
            buy_amounts_pct=[Decimal(50)], sell_amounts_pct=[Decimal(50)], executor_refresh_time=300,
            cooldown_time=15, leverage=1, position_mode=PositionMode.HEDGE, use_wallet_balance=True)
        controller.compute_wallet_seed_amount.return_value = Decimal("2")
        self.strategy.controllers = {"main": controller}
        self.strategy.executor_orchestrator = self.orchestrator
        self.strategy._current_cycle_id = "cycle"

        for outage in self.ways_to_have_no_price():
            with self.subTest(outage):
                StrategyV2Base._seed_wallet_balances(self.strategy)

                self.assertFalse(self.strategy._wallet_balances_seeded)
                self.assertFalse(controller._wallet_balance_seeded)
                self.assertEqual([], self.orchestrator.positions_held["main"])

        for _ in range(2):
            StrategyV2Base._seed_wallet_balances(self.strategy)
            self.assertTrue(self.strategy._wallet_balances_seeded)
            self.assert_position(TradeType.BUY, "2", "100", volume="0", fees="0", profit="0")

        controller._wallet_balance_seeded = False  # the controller was started again
        self.set_mid_price("110")
        StrategyV2Base._seed_wallet_balances(self.strategy)
        self.assert_position(TradeType.BUY, "2", "100", volume="0", fees="0", profit="20")


class TestAPositionFromTheConfiguration(SeededPositionTestCase):
    async def test_waits_for_a_price(self):
        """Its entry price used to be NaN then, and so was every later profit."""
        self.start_with(self.an_initial_position("2"))
        for outage in self.ways_to_have_no_price():
            with self.subTest(outage):
                self.orchestrator.initialize_initial_positions()

                self.assertFalse(self.orchestrator.initial_positions_created)
                self.assertEqual([], self.orchestrator.positions_held["main"])

        for _ in range(2):
            self.orchestrator.initialize_initial_positions()
            self.assertTrue(self.orchestrator.initial_positions_created)
            self.assert_position(TradeType.BUY, "2", "100", volume="0", fees="0", profit="0")

    async def test_does_not_wait_for_the_price_of_another_market(self):
        self.strategy.markets["binance"].add("BTC-USDT")
        self.start_with(self.an_initial_position("2"), self.an_initial_position("1", trading_pair="BTC-USDT"))
        prices = {"ETH-USDT": Decimal("100"), "BTC-USDT": Decimal("NaN")}
        self.strategy.market_data_provider.get_price_by_type.side_effect = (
            lambda connector_name, trading_pair, price_type: prices[trading_pair])

        for _ in range(2):
            self.orchestrator.initialize_initial_positions()
            self.assertFalse(self.orchestrator.initial_positions_created)
            self.assert_position(TradeType.BUY, "2", "100", volume="0", fees="0", profit="0")

        prices.update({"ETH-USDT": Decimal("110"), "BTC-USDT": Decimal("50000")})
        for _ in range(2):
            self.orchestrator.initialize_initial_positions()
            self.assertTrue(self.orchestrator.initial_positions_created)
            self.assertEqual(
                [("ETH-USDT", Decimal("2"), Decimal("100")), ("BTC-USDT", Decimal("1"), Decimal("50000"))],
                [(position.trading_pair, position.net_amount_base, position.avg_entry_price)
                 for position in self.orchestrator.positions_held["main"]])

    async def test_in_a_market_the_strategy_does_not_have_is_skipped(self):
        """There may never be a price for it, and the controllers would wait forever."""
        self.start_with(self.an_initial_position("2", connector_name="kraken"))

        self.orchestrator.initialize_initial_positions()

        self.assertTrue(self.orchestrator.initial_positions_created)
        self.assertEqual([], self.orchestrator.positions_held["main"])

    async def test_in_a_market_the_strategy_does_not_have_hides_no_other_position(self):
        """The controller started with nothing then, and could buy what it already had."""
        nowhere = self.an_initial_position("2", connector_name="kraken")
        self.start_with(nowhere)
        self.seed_from_wallet("7", "100")
        self.assert_position(TradeType.BUY, "7", "100", volume="0", fees="0", profit="0")
        await self.restart()

        self.start_with(nowhere)
        self.assertTrue(self.orchestrator.initial_positions_created)
        self.assert_position(TradeType.BUY, "7", "100", volume="0", fees="0", profit="0")

        # An entry that can be used still replaces the saved position.
        self.start_with(nowhere, self.an_initial_position("3"))
        self.orchestrator.initialize_initial_positions()
        self.assert_position(TradeType.BUY, "3", "100", volume="0", fees="0", profit="0")

    async def test_two_entries_for_one_market_are_one_position(self):
        """The sale reached the first of two positions, and at the stop the row of the second replaced its row."""
        self.start_with(self.an_initial_position("2"), self.an_initial_position("1"))
        self.orchestrator.initialize_initial_positions()
        self.assert_position(TradeType.BUY, "3", "100", volume="0", fees="0", profit="0")

        self.set_mid_price("110")
        await self.trade(TradeType.SELL, "0.5", "110")

        for _ in range(2):
            self.assert_position(TradeType.BUY, "2.5", "100", volume="55", fees="0.04", profit="29.96")
            await self.restart()

    async def test_two_sides_are_one_position_only_on_a_spot_market(self):
        self.strategy.markets["binance_perpetual"] = {"ETH-USDT"}
        for connector_name, amounts in (("binance", ["-1"]), ("binance_perpetual", ["2", "-3"])):
            with self.subTest(connector_name):
                self.start_with(self.an_initial_position("2", connector_name),
                                self.an_initial_position("3", connector_name, side=TradeType.SELL))
                self.orchestrator.initialize_initial_positions()

                self.assertEqual(
                    list(map(Decimal, amounts)),
                    [position.net_amount_base for position in self.orchestrator.positions_held["main"]])

    async def test_comes_before_the_wallet_and_the_database(self):
        self.seed_from_wallet("7", "100")
        await self.restart()
        self.start_with(self.an_initial_position("3"))

        # The wallet can have its price first
        self.seed_from_wallet("2", "100")
        self.assertEqual([], self.orchestrator.positions_held["main"])
        self.orchestrator.initialize_initial_positions()
        self.seed_from_wallet("2", "100")

        self.assert_position(TradeType.BUY, "3", "100", volume="0", fees="0", profit="0")


class TestPositionsInTheDatabase(FillAccountingTestCase):
    def save(self, position_id, side, amount, connector_name="binance"):
        self.recorder.store_position(Position(
            id=position_id, timestamp=1, controller_id="main", connector_name=connector_name,
            trading_pair="ETH-USDT", side=side, amount=Decimal(amount), breakeven_price=Decimal("100"),
            unrealized_pnl_quote=Decimal("0"), realized_pnl_quote=Decimal("5"), cum_fees_quote=Decimal("1"),
            volume_traded_quote=Decimal("200")))

    def warnings_of_a_start(self):
        with patch.object(ExecutorOrchestrator, "logger") as logger:
            self.orchestrator = ExecutorOrchestrator(strategy=self.strategy)
        return [call.args[0] for call in logger.return_value.warning.call_args_list]

    async def test_two_sides_of_a_spot_market_are_loaded_with_a_warning(self):
        """An older build saved a second row when a position changed sides. No row says which one is stale."""
        self.save("old", "BUY", "2")
        self.assertEqual([], self.warnings_of_a_start())
        self.save("new", "SELL", "1.5")

        warning, = self.warnings_of_a_start()

        for part in ("main", "ETH-USDT", "binance", "BUY 2", "SELL 1.5"):
            self.assertIn(part, warning)
        self.assertEqual(
            [Decimal("-1.5"), Decimal("2")],
            sorted(position.net_amount_base for position in self.orchestrator.positions_held["main"]))
        self.assert_counted(volume="400", fees="2", profit="8")

    async def test_two_sides_of_a_perpetual_market_are_normal(self):
        self.strategy.markets["binance_perpetual"] = {"ETH-USDT"}
        self.save("long", "BUY", "2", connector_name="binance_perpetual")
        self.save("short", "SELL", "1.5", connector_name="binance_perpetual")

        self.assertEqual([], self.warnings_of_a_start())
        self.assertEqual(2, len(self.orchestrator.positions_held["main"]))


class OtherExecutorsAccountingTestCase(TwoMarketsTestCase, FillAccountingTestCase):
    """Executors that are not order executors. Binance and KuCoin have an order tracker each."""

    def setUp(self):
        super().setUp()
        self.strategy.markets["kucoin"] = {"ETH-USDT"}
        self.start_patch(patch.object(XEMMExecutor, "update_tx_costs", new_callable=AsyncMock))
        self.at("binance")

    def orchestrated(self, executor):
        self.orchestrator.active_executors["main"].append(executor)
        return executor

    async def a_placed_arbitrage(self) -> ArbitrageExecutor:
        """Buys 1 ETH on Binance and sells it on KuCoin. The exchanges have not confirmed the orders yet."""
        executor = self.orchestrated(self.running(ArbitrageExecutor(self.strategy, ArbitrageExecutorConfig(
            id="arbitrage", timestamp=1000.0, order_amount=Decimal("1"), min_profitability=Decimal("0.01"),
            **self.pairs), update_interval=0, max_retries=2)))
        await executor.execute_arbitrage()
        return executor

    async def an_arbitrage(self) -> ArbitrageExecutor:
        """Both of its orders are open."""
        executor = await self.a_placed_arbitrage()
        for exchange, order in (("binance", executor.buy_order), ("kucoin", executor.sell_order)):
            self.at(exchange)
            await self.open(order.order_id)
        return executor

    async def an_xemm(self, maker_side=TradeType.BUY) -> XEMMExecutor:
        """Its maker order, which buys 1 ETH on Binance, is open. If it is to sell, the test has other pairs for it."""
        executor = self.orchestrated(self.running(XEMMExecutor(self.strategy, XEMMExecutorConfig(
            id="xemm", timestamp=1000.0, maker_side=maker_side, order_amount=Decimal("1"),
            min_profitability=Decimal("0.01"), target_profitability=Decimal("0.015"),
            max_profitability=Decimal("0.02"), **self.pairs), update_interval=0, max_retries=2)))
        executor._tx_cost_pct = Decimal("0.001")
        await self.poll(executor)
        self.at("binance")
        await self.open(executor.maker_order.order_id)
        return executor

    def assert_positions(self, *expected):
        """All positions, sorted by exchange: its name, the side and the amount."""
        positions = self.orchestrator.get_all_reports()["main"]["positions"]
        self.assertEqual(
            [(exchange, side, Decimal(amount)) for exchange, side, amount in expected],
            sorted(((position.connector_name, position.side, position.amount) for position in positions),
                   key=lambda position: position[0]))


class TestHeldFills(OtherExecutorsAccountingTestCase):
    def hold(self, config, orders):
        """An executor that has ended as a held position, seen from the orchestrator."""
        executor = MagicMock(config=config, executor_info=ExecutorInfo(
            id=config.id, timestamp=1000, type=config.type, status=RunnableStatus.TERMINATED, config=config,
            net_pnl_pct=Decimal("0"), net_pnl_quote=Decimal("0"), cum_fees_quote=Decimal("0"),
            filled_amount_quote=Decimal("0"), is_active=False, is_trading=False, controller_id="main",
            close_type=CloseType.POSITION_HOLD, custom_info={"held_position_orders": orders}))
        self.orchestrator.active_executors["main"].append(executor)

    def hold_a_purchase(self, executor_id):
        self.hold(
            PositionExecutorConfig(
                id=executor_id, timestamp=1000, connector_name="binance", trading_pair="ETH-USDT",
                side=TradeType.BUY, amount=Decimal("1"), entry_price=Decimal("100")),
            [{"client_order_id": f"order-of-{executor_id}", "trade_type": "BUY",
              "executed_amount_base": Decimal("1"), "executed_amount_quote": Decimal("100"),
              "cumulative_fee_paid_quote": Decimal("0.04")}])

    async def test_a_performance_report_on_its_own_counts_a_fill_that_has_just_been_held(self):
        """Neither the executor nor a position counted it until the next full report."""
        await self.trade(TradeType.BUY, "1", "90")

        for _ in range(2):
            report = self.orchestrator.generate_performance_report("main")
            self.assertEqual(
                (Decimal("90"), Decimal("0.04"), Decimal("9.96")),
                (report.volume_traded, report.cum_fees_quote, report.global_pnl_quote))

    async def test_an_error_loses_no_fill(self):
        """The executor was marked as counted before it was, and an error kept the next ones from being counted."""
        self.hold_a_purchase("first")
        self.hold_a_purchase("second")

        with patch.object(ExecutorOrchestrator, "_determine_position_side", side_effect=[RuntimeError("broken"), None]):
            with self.assertRaises(RuntimeError):
                self.orchestrator.get_all_reports()

        position, = self.orchestrator.positions_held["main"]
        self.assertEqual({"order-of-second"}, position.order_ids)
        self.assert_counted(volume="200", fees="0.08", profit="-0.08")

    async def test_an_executor_on_two_markets_does_not_stop_the_reports(self):
        """
        Its configuration names no single market, so a report that looked for one failed. The test expected an error in
        the log, and that what it had traded was counted nowhere. Now each of its markets has a position, like any
        other, so the test asks for both of them and expects no error.
        """
        executor = await self.an_arbitrage()
        self.at("binance")
        self.fill("OID-BUY-1", "1")
        self.at("kucoin")
        self.fill("OID-SELL-2", "0.4")
        executor.early_stop(keep_position=True)
        self.hold_a_purchase("one-market")

        with patch.object(ExecutorOrchestrator, "logger") as logger:
            self.assert_counted(volume="240", fees="0.12", profit="-0.12")
            self.assert_positions(("binance", TradeType.BUY, "2"), ("kucoin", TradeType.SELL, "0.4"))

        logger.return_value.error.assert_not_called()


class _ExecutorWithoutStatus(OrderExecutor):
    @property
    def status(self):
        raise RuntimeError("there is no status")


class TestABotLevelStop(FillAccountingTestCase):
    async def stop_and_get_errors(self):
        with patch.object(ExecutorOrchestrator, "logger") as logger, \
                patch("hummingbot.strategy_v2.executors.executor_orchestrator.asyncio.sleep", new=AsyncMock()):
            await self.orchestrator.stop()
        calls = logger.return_value.error.call_args_list + logger.return_value.exception.call_args_list
        return [call.args[0] for call in calls]

    async def test_saves_what_an_executor_that_raises_has_traded(self):
        """Its report cannot be calculated, so it cannot be stored. What it traded is in the position."""
        broken = await self.a_filled_order(TradeType.BUY, "1", "100", id="broken")
        healthy = await self.a_filled_order(TradeType.BUY, "2", "100", id="healthy")
        broken.get_net_pnl_quote = MagicMock(side_effect=RuntimeError("no value"))

        errors = await self.stop_and_get_errors()

        self.assertEqual([CloseType.POSITION_HOLD] * 2, [broken.close_type, healthy.close_type])
        self.assertEqual(["healthy"], [info.id for info in self.recorder.get_all_executors()])
        self.assertEqual(1, sum("Failed to store executor broken " in error for error in errors))
        self.orchestrator = ExecutorOrchestrator(strategy=self.strategy)
        self.assertEqual(Decimal("3"), self.position().amount)
        self.assert_counted(volume="300", fees="0.08", profit="-0.08")

    async def test_saves_what_a_held_executor_without_a_status_has_traded(self):
        """The status made its report raise, and the way around that report asked for the status again."""
        executor = await self.trade(TradeType.BUY, "1", "100")
        executor.__class__ = _ExecutorWithoutStatus

        await self.stop_and_get_errors()

        self.orchestrator = ExecutorOrchestrator(strategy=self.strategy)
        self.assertEqual(Decimal("1"), self.position().amount)
        self.assert_counted(volume="100", fees="0.04", profit="-0.04")

    async def test_saves_what_a_held_executor_without_a_timestamp_has_traded(self):
        """A configuration can leave it out. No report could be made then, and neither could the one instead of it."""
        executor = await self.trade(TradeType.BUY, "1", "100")
        executor.config.timestamp = None

        errors = await self.stop_and_get_errors()

        self.assertEqual([], [error for error in errors if "missing from the stored positions" in error])
        self.orchestrator = ExecutorOrchestrator(strategy=self.strategy)
        self.assertEqual(Decimal("1"), self.position().amount)
        self.assert_counted(volume="100", fees="0.04", profit="-0.04")

    async def an_open_order(self) -> OrderExecutor:
        executor = self.an_orchestrated_executor()
        await self.poll(executor)
        self.track("OID-BUY-1")
        await self.update("OID-BUY-1", OrderState.OPEN)
        return executor

    async def test_saves_the_fills_of_an_executor_whose_forced_stop_raises(self):
        """It was only stopped then, and nothing had what it had filled."""
        executor = await self.an_open_order()
        self.fill("OID-BUY-1", Decimal("0.4"))
        executor.force_stop_with_position_hold = MagicMock(side_effect=RuntimeError("broken"))

        await self.stop_and_get_errors()

        self.assertEqual(
            (RunnableStatus.TERMINATED, CloseType.POSITION_HOLD), (executor.status, executor.close_type))
        self.assert_saved(executor, ("OID-BUY-1", "0.4", "40", "0.04"))
        self.orchestrator = ExecutorOrchestrator(strategy=self.strategy)
        self.assertEqual(Decimal("0.4"), self.position().amount)
        self.assert_counted(volume="40", fees="0.04", profit="-0.04")

    async def test_waits_as_long_as_an_order_fills(self):
        """The cancel is not confirmed yet, and nothing but the filled amount changes for ten seconds."""
        executor = await self.an_open_order()
        polls = []

        async def one_poll(_):
            await self.poll(executor)
            polls.append(executor.status)
            if len(polls) <= 10:
                self.fill("OID-BUY-1", Decimal("0.05"), trade=f"T{len(polls)}")
            elif len(polls) == 11:
                await self.update("OID-BUY-1", OrderState.CANCELED)

        with patch("hummingbot.strategy_v2.executors.executor_orchestrator.asyncio.sleep", new=one_poll):
            await self.orchestrator.stop()  # without progress it waits for six seconds

        self.orchestrator = ExecutorOrchestrator(strategy=self.strategy)
        self.assertEqual(Decimal("0.5"), self.position().amount)
        self.assert_counted(volume="50", fees="0.4", profit="-0.4")

    async def test_names_what_it_could_not_store(self):
        """There is no second try, so the log is the only place that says it."""
        await self.trade(TradeType.BUY, "1", "100", id="unwritten")

        with patch.object(MarketsRecorder, "store_or_update_executor", side_effect=RuntimeError("disk full")), \
                patch.object(MarketsRecorder, "update_or_store_position", side_effect=RuntimeError("disk full")):
            of_position, of_executor = await self.stop_and_get_errors()

        for part in ("binance.ETH-USDT", "main", "net amount 1 at 100", "volume 100", "fees 0.04"):
            self.assertIn(part, of_position)
        for part in ("unwritten", "main", "no second try"):
            self.assertIn(part, of_executor)

    async def test_an_executor_that_could_not_be_written_is_counted_until_it_is(self):
        executor = await self.trade(TradeType.BUY, "1", "100")
        self.strategy.current_timestamp += OrderExecutor._LATE_FILL_WAIT_S
        with patch.object(MarketsRecorder, "store_or_update_executor", side_effect=RuntimeError("disk full")):
            for _ in range(2):
                self.assert_not_stored_yet(executor)
                self.assert_counted(volume="100", fees="0.04", profit="-0.04")
                self.assertEqual({CloseType.POSITION_HOLD: 1}, self.performance().close_type_counts)

        self.store(executor)

        for _ in range(2):
            self.assert_counted(volume="100", fees="0.04", profit="-0.04")
            self.assertEqual({CloseType.POSITION_HOLD: 1}, self.performance().close_type_counts)
            await self.restart()

    async def test_a_closed_executor_that_could_not_be_written_is_counted_until_it_is(self):
        """No position has its amounts. The reports have them from the executor, and later from its record."""
        config = PositionExecutorConfig(
            id="closed", timestamp=1000, connector_name="binance", trading_pair="ETH-USDT",
            side=TradeType.BUY, amount=Decimal("1"), entry_price=Decimal("100"))
        executor = MagicMock(config=config, is_active=False, executor_info=ExecutorInfo(
            id=config.id, timestamp=1000, type=config.type, status=RunnableStatus.TERMINATED, config=config,
            net_pnl_pct=Decimal("0.055"), net_pnl_quote=Decimal("5.5"), cum_fees_quote=Decimal("0.25"),
            filled_amount_quote=Decimal("205.75"), is_active=False, is_trading=False, controller_id="main",
            close_type=CloseType.TAKE_PROFIT, custom_info={}))
        self.orchestrator.active_executors["main"].append(executor)

        def assert_counted_once():
            self.assert_counted(volume="205.75", fees="0.25", profit="5.5")
            self.assertEqual(Decimal("5.5"), self.performance().realized_pnl_quote)
            self.assertEqual({CloseType.TAKE_PROFIT: 1}, self.performance().close_type_counts)

        assert_counted_once()
        with patch.object(MarketsRecorder, "store_or_update_executor", side_effect=RuntimeError("disk full")):
            for _ in range(2):
                self.assert_not_stored_yet(executor)
                assert_counted_once()

        self.ask_to_store(executor)

        self.assertEqual([], self.orchestrator.active_executors["main"])
        for _ in range(3):
            assert_counted_once()
            await self.restart()


class TestABotLevelStopOfOtherExecutors(OtherExecutorsAccountingTestCase):
    async def stop_and_start(self, during_each_wait=None):
        """Stop the bot, and start it again on the same database. No second of the wait really passes."""
        with patch("hummingbot.strategy_v2.executors.executor_orchestrator.asyncio.sleep",
                   new=during_each_wait or AsyncMock()):
            await self.orchestrator.stop()
        self.orchestrator = ExecutorOrchestrator(strategy=self.strategy)

    def close_types(self):
        return {info.id: info.close_type for info in self.recorder.get_all_executors()}

    def cancelled(self):
        """The exchange, the pair and the ID of each order that was cancelled. Asking twice changes nothing."""
        return {call.args for call in self.strategy.cancel.call_args_list}

    async def test_holds_the_filled_purchase_of_an_arbitrage_whose_sale_is_open(self):
        """It ended as FAILED, the purchase was in no position, and the sale could go on filling."""
        await self.an_arbitrage()
        self.at("binance")
        await self.complete("OID-BUY-1")
        self.at("kucoin")
        self.fill("OID-SELL-2", "0.4")

        await self.stop_and_start()

        self.assertEqual({("kucoin", "ETH-USDT", "OID-SELL-2")}, self.cancelled())
        for _ in range(2):
            self.assert_positions(("binance", TradeType.BUY, "1"), ("kucoin", TradeType.SELL, "0.4"))
            self.assert_counted(volume="140", fees="0.08", profit="-0.08")
            self.assertEqual({CloseType.POSITION_HOLD: 1}, self.performance().close_type_counts)
            await self.restart()

    async def test_holds_what_the_maker_orders_of_an_xemm_have_bought(self):
        """The one that is open, and one that has failed before it. An early stop ends this executor at once."""
        executor = await self.an_xemm()
        self.fill("OID-BUY-1", "0.4")
        await self.update("OID-BUY-1", OrderState.FAILED)
        await self.poll(executor)
        await self.open("OID-BUY-2")
        self.fill("OID-BUY-2", "0.1")

        await self.stop_and_start()

        self.assertEqual({("binance", "ETH-USDT", "OID-BUY-2")}, self.cancelled())
        self.assertEqual({"xemm": CloseType.POSITION_HOLD}, self.close_types())
        self.assert_positions(("binance", TradeType.BUY, "0.5"))
        self.assert_counted(volume="50", fees="0.08", profit="-0.08")

    async def test_holds_both_legs_when_no_order_can_be_cancelled(self):
        """An error of the first cancel must keep neither the second one nor a fill from being dealt with."""
        await self.an_arbitrage()
        self.at("binance")
        self.fill("OID-BUY-1", "0.3")
        self.at("kucoin")
        self.fill("OID-SELL-2", "0.4")
        self.strategy.cancel.side_effect = RuntimeError("no connection")

        await self.stop_and_start()

        self.assertEqual(
            {("binance", "ETH-USDT", "OID-BUY-1"), ("kucoin", "ETH-USDT", "OID-SELL-2")}, self.cancelled())
        self.assert_positions(("binance", TradeType.BUY, "0.3"), ("kucoin", TradeType.SELL, "0.4"))

    async def test_holds_what_an_order_whose_messages_were_missed_has_filled(self):
        executor = await self.a_placed_arbitrage()
        executor.unregister_events()
        await self.open("OID-BUY-1")
        self.fill("OID-BUY-1", "0.4")
        executor.register_events()
        self.assertIsNone(executor.buy_order.order)

        await self.stop_and_start()

        self.assertEqual({("binance", "ETH-USDT", "OID-BUY-1")}, self.cancelled())
        self.assert_positions(("binance", TradeType.BUY, "0.4"))

    async def test_holds_a_fill_that_only_an_event_reported(self):
        await self.an_arbitrage()
        self.fill_from_history("OID-SELL-2", Decimal("0.4"))

        await self.stop_and_start()

        self.assert_positions(("kucoin", TradeType.SELL, "0.4"))
        self.assert_counted(volume="40", fees="0.04", profit="-0.04")

    async def test_holds_nothing_if_nothing_was_traded(self):
        await self.an_arbitrage()
        await self.an_xemm()

        await self.stop_and_start()

        self.assertEqual(
            {("binance", "ETH-USDT", "OID-BUY-1"), ("kucoin", "ETH-USDT", "OID-SELL-2"),
             ("binance", "ETH-USDT", "OID-BUY-3")}, self.cancelled())
        self.assertEqual({"arbitrage": CloseType.FAILED, "xemm": CloseType.EARLY_STOP}, self.close_types())
        self.assert_positions()
        self.assert_counted(volume="0", fees="0", profit="0")

    async def test_does_not_hold_a_trade_that_completes_during_the_wait(self):
        executor = await self.an_arbitrage()

        async def complete_both_legs(_):
            for exchange, order_id in (("binance", "OID-BUY-1"), ("kucoin", "OID-SELL-2")):
                self.at(exchange)
                await self.complete(order_id)
            await self.poll(executor)

        await self.stop_and_start(complete_both_legs)

        self.assertEqual({"arbitrage": CloseType.COMPLETED}, self.close_types())
        self.assertEqual(set(), self.cancelled())
        self.assert_positions()

    async def test_waits_as_long_as_the_entry_of_a_position_executor_fills(self):
        """It will hold its position, so the filled amount it reports is zero, and its fills were no progress."""
        executor = self.orchestrated(self.a_running_executor())
        await self.poll(executor)
        await self.open("OID-BUY-1")
        executor.early_stop(keep_position=True)
        polls = []

        async def one_poll(_):
            await self.poll(executor)
            polls.append(executor.status)
            if len(polls) <= 10:
                self.fill("OID-BUY-1", "0.05", trade=f"T{len(polls)}")
            elif len(polls) == 11:
                await self.update("OID-BUY-1", OrderState.CANCELED)

        await self.stop_and_start(one_poll)  # without progress it waits for six seconds

        self.assertEqual([RunnableStatus.SHUTTING_DOWN] * 11 + [RunnableStatus.TERMINATED], polls)
        self.assertEqual(Decimal("0.5"), self.position().amount)
        self.assert_counted(volume="50", fees="0.4", profit="-0.4")

    def trade_at(self, exchange, order_id, amount, price="100", fee="0.04", fee_token="USDT", trading_pair="ETH-USDT",
                 trade_id="T", quote_amount=None):
        self.at(exchange)
        self.tracker.process_trade_update(TradeUpdate(
            trade_id=trade_id, client_order_id=order_id, exchange_order_id=f"E-{order_id}", trading_pair=trading_pair,
            fill_timestamp=1000.0, fill_price=Decimal(price), fill_base_amount=Decimal(amount),
            fill_quote_amount=Decimal(amount) * Decimal(price) if quote_amount is None else Decimal(quote_amount),
            fee=AddedToCostTradeFee(flat_fees=[TokenAmount(fee_token, Decimal(fee))])))

    async def an_arbitrage_with_one_order_id(self, sell_pair="ETH-USDT") -> ArbitrageExecutor:
        """Both exchanges call their order 1000, and both orders are open."""
        self.strategy.markets["kucoin"] = {sell_pair}
        self.pairs["selling_market"] = ConnectorPair(connector_name="kucoin", trading_pair=sell_pair)
        self.strategy.buy.side_effect, self.strategy.sell.side_effect = ["1000"], ["1000"]
        executor = await self.a_placed_arbitrage()
        # Here an event comes from the listeners of a connector, and not from the connector itself
        listeners = {name: events for name, (_, _, events) in self.markets.items()}
        executor._is_event_of = lambda market, connector_name: market is listeners[connector_name]
        for exchange, side, pair in (("binance", TradeType.BUY, "ETH-USDT"), ("kucoin", TradeType.SELL, sell_pair)):
            self.at(exchange)
            self.tracker.start_tracking_order(InFlightOrder(
                client_order_id="1000", trading_pair=pair, order_type=OrderType.MARKET, trade_type=side,
                price=Decimal("100"), amount=Decimal("1"), creation_timestamp=1000.0))
            await self.update("1000", OrderState.OPEN)
        return executor

    def assert_stored(self, executor_id, volume, fees):
        """The row of a held executor by itself. After a restart the reports take these amounts from the positions."""
        row, = [info for info in self.recorder.get_all_executors() if info.id == executor_id]
        self.assertEqual(CloseType.POSITION_HOLD, row.close_type)
        self.assertEqual((float(volume), float(fees)), (float(row.filled_amount_quote), float(row.cum_fees_quote)))
        self.assertEqual(
            (Decimal(volume), Decimal(fees)),
            tuple(Decimal(str(row.custom_info[name])) for name in ("filled_amount_quote", "cum_fees_quote")))

    def positions_by_exchange(self):
        """The volume and the fees of each position, in its own quote asset."""
        return {position.connector_name: (position.volume_traded_quote, position.cum_fees_quote)
                for position in self.orchestrator.get_all_reports()["main"]["positions"]}

    async def test_stores_what_an_executor_on_two_markets_has_traded(self):
        """Its position had the volume and the fees, and its own record said that both are zero."""
        await self.an_xemm()
        self.fill("OID-BUY-1", "0.4", trade="T1")
        self.fill("OID-BUY-1", "0.1", trade="T2")

        await self.stop_and_start()

        self.assert_stored("xemm", volume="50", fees="0.08")
        self.assert_counted(volume="50", fees="0.08", profit="-0.08")  # and nothing counts twice

    async def test_stores_the_same_when_the_controller_has_stopped_the_executor(self):
        executor = await self.an_arbitrage()
        self.trade_at("binance", "OID-BUY-1", "1")
        self.trade_at("kucoin", "OID-SELL-2", "0.4")
        executor.early_stop(keep_position=True)

        info, = self.orchestrator.get_all_reports()["main"]["executors"]
        self.assertEqual((Decimal("140"), Decimal("0.08")), (info.filled_amount_quote, info.cum_fees_quote))
        self.ask_to_store(executor)

        self.assert_stored("arbitrage", volume="140", fees="0.08")
        for _ in range(2):
            self.assert_counted(volume="140", fees="0.08", profit="-0.08")
            await self.restart()

    async def test_keeps_the_fees_of_two_orders_with_one_id_apart(self):
        """The exchanges also use the same ID for their trades. The second leg got the fee of the first."""
        await self.an_arbitrage_with_one_order_id()
        self.trade_at("binance", "1000", "0.3", fee="0.04")
        self.trade_at("kucoin", "1000", "0.4", fee="0.10")

        await self.stop_and_start()

        self.assertEqual(
            {"binance": (Decimal("30"), Decimal("0.04")), "kucoin": (Decimal("40"), Decimal("0.10"))},
            self.positions_by_exchange())
        self.assert_stored("arbitrage", volume="70", fees="0.14")
        self.assert_counted(volume="70", fees="0.14", profit="-0.14")

    async def stop_after_fees_in_sol(self, rate):
        """The purchase of an XEMM on Binance and the sale of an arbitrage on KuCoin cost 0.04 SOL each. The rate of the
        fills is this one, and later it is 5."""
        await self.an_arbitrage()
        await self.an_xemm()
        with FillAccountingTestCase.a_rate(rate):
            self.trade_at("kucoin", "OID-SELL-2", "0.4", fee_token="SOL")
            self.trade_at("binance", "OID-BUY-3", "0.5", fee_token="SOL")
        with FillAccountingTestCase.a_rate("5"):
            await self.stop_and_start()

    async def test_keeps_the_fee_at_the_rate_of_its_fill(self):
        await self.stop_after_fees_in_sol(rate="2")

        self.assertEqual(
            {"binance": (Decimal("50"), Decimal("0.08")), "kucoin": (Decimal("40"), Decimal("0.08"))},
            self.positions_by_exchange())
        self.assert_stored("xemm", volume="50", fees="0.08")
        self.assert_stored("arbitrage", volume="40", fees="0.08")
        self.assert_counted(volume="90", fees="0.16", profit="-0.16")

    async def test_a_fee_without_a_rate_at_its_fill_stays_unavailable(self):
        await self.stop_after_fees_in_sol(rate=None)

        self.assertEqual(
            {"binance": (Decimal("50"), Decimal("0")), "kucoin": (Decimal("40"), Decimal("0"))},
            self.positions_by_exchange())
        rows = self.recorder.get_all_executors()
        self.assertEqual({"xemm": None, "arbitrage": None}, {row.id: row.custom_info["cum_fees_quote"] for row in rows})
        self.assertEqual({50.0, 40.0}, {float(row.filled_amount_quote) for row in rows})

    def set_rates(self, **rates):
        """The rates that there are, for example BTC_USDT. Every other one is missing."""
        RateOracle.get_instance().get_pair_rate.side_effect = {
            pair.replace("_", "-"): Decimal(rate) for pair, rate in rates.items()}.get

    async def buy_for_usdt_and_sell_for_btc(self, sold="0.5") -> ArbitrageExecutor:
        """Buys 1 ETH for 2000 USDT and sells ETH for 0.042 BTC each. Then the price is 2100 USDT and 0.04 BTC."""
        executor = await self.an_arbitrage_with_one_order_id(sell_pair="ETH-BTC")
        self.trade_at("binance", "1000", "1", price="2000", fee="2")
        self.trade_at("kucoin", "1000", sold, price="0.042", fee="0.00002", fee_token="BTC", trading_pair="ETH-BTC")
        prices = {"ETH-USDT": Decimal("2100"), "ETH-BTC": Decimal("0.04")}
        self.strategy.market_data_provider.get_price_by_type.side_effect = (
            lambda connector_name, trading_pair, price_type: prices[trading_pair])
        return executor

    async def test_adds_two_quote_assets_only_in_one_unit(self):
        """The volume was 2000 USDT and 0.021 BTC, so 2000.021. The positions keep their own quote assets."""
        self.set_rates(BTC_USDT="50000")
        await self.buy_for_usdt_and_sell_for_btc()

        await self.stop_and_start()

        self.assert_stored("arbitrage", volume="3050", fees="3")
        for _ in range(2):
            self.assertEqual(
                {"binance": (Decimal("2000"), Decimal("2")), "kucoin": (Decimal("0.021"), Decimal("0.00002"))},
                self.positions_by_exchange())
            self.assert_counted(volume="3050", fees="3", profit="147")  # 100 USDT and 0.001 BTC, less the fees
            await self.restart()

    async def test_converts_positions_in_two_quote_assets_before_the_first_executor(self):
        """Positions from the configuration, or from an earlier run whose executors are not known, are there first."""
        self.set_rates(BTC_USDT="50000")
        await self.buy_for_usdt_and_sell_for_btc()
        await self.stop_and_start()
        self.orchestrator._controllers_on_two_markets.clear()

        self.assert_counted(volume="3050", fees="3", profit="147")

    async def test_the_totals_are_in_the_quote_asset_of_the_first_market_of_the_controller(self):
        self.set_rates(USDT_BTC="0.00002", BTC_USDT="50000")
        self.strategy.controllers["main"].config.update_markets = (
            lambda markets: markets.add_or_update("kucoin", "ETH-BTC").add_or_update("binance", "ETH-USDT"))
        await self.buy_for_usdt_and_sell_for_btc()

        await self.stop_and_start()

        self.assert_counted(volume="0.061", fees="0.00006", profit="0.00294")

    async def test_says_that_the_totals_are_incomplete_without_a_rate(self):
        """Only what is known counts, as for a fee without a rate, and a warning says so."""
        self.set_rates()
        await self.buy_for_usdt_and_sell_for_btc()
        await self.stop_and_start()

        row, = self.recorder.get_all_executors()
        self.assertEqual((2000.0, 2.0), (float(row.filled_amount_quote), float(row.cum_fees_quote)))
        self.assertEqual([None, None], [row.custom_info[name] for name in ("filled_amount_quote", "cum_fees_quote")])
        with patch.object(ExecutorOrchestrator, "logger") as logger:
            self.assert_counted(volume="2000", fees="2", profit="98")
        warning, = [call.args[0] for call in logger.return_value.warning.call_args_list]  # not in every report
        for part in ("main", "BTC-USDT", "incomplete"):
            self.assertIn(part, warning)

        self.set_rates(BTC_USDT="50000")
        self.assert_counted(volume="3050", fees="3", profit="147")

    async def test_the_profit_of_a_finished_trade_is_in_one_unit(self):
        """It was 0.042 BTC less 2000 USDT, so a loss of 1999.958 before fees."""
        self.set_rates(BTC_USDT="50000")
        executor = await self.buy_for_usdt_and_sell_for_btc(sold="1")
        for exchange in ("binance", "kucoin"):
            self.at(exchange)
            await self.update("1000", OrderState.FILLED)
        await self.poll(executor)
        self.assertEqual(CloseType.COMPLETED, executor.close_type)

        for _ in range(3):
            self.assert_counted(volume="0", fees="3", profit="97")
            await self.restart()

    async def test_a_finished_trade_without_a_rate_has_no_profit(self):
        self.set_rates()
        executor = await self.buy_for_usdt_and_sell_for_btc(sold="1")
        for exchange in ("binance", "kucoin"):
            self.at(exchange)
            await self.update("1000", OrderState.FILLED)
        await self.poll(executor)

        for _ in range(2):
            self.assert_counted(volume="0", fees="2", profit="0")
            await self.restart()

        row, = self.recorder.get_all_executors()
        self.assertEqual([None, None], [row.custom_info[name] for name in ("net_pnl_quote", "cum_fees_quote")])

    async def test_looks_up_no_rate_if_both_markets_have_one_quote_asset(self):
        self.set_rates()
        await self.an_arbitrage()
        self.trade_at("binance", "OID-BUY-1", "1")
        self.trade_at("kucoin", "OID-SELL-2", "0.4")

        for _ in range(2):
            self.assert_counted(volume="0", fees="0.08", profit="0")
        await self.stop_and_start()
        self.assert_counted(volume="140", fees="0.08", profit="-0.08")

        RateOracle.get_instance().get_pair_rate.assert_not_called()

    async def finish(self, executor):
        """Both exchanges call their order 1000 filled."""
        for exchange in ("binance", "kucoin"):
            self.at(exchange)
            await self.update("1000", OrderState.FILLED)
        await self.poll(executor)
        self.assertEqual(CloseType.COMPLETED, executor.close_type)

    async def buy_for_usdt_and_sell_for_eur(self, sale_fee="0.25", **purchase_fee) -> ArbitrageExecutor:
        """Buys 1 ETH for 100 USDT and sells it for 100.5 EUR, which are 125.625 USDT."""
        self.set_rates(EUR_USDT="1.25")
        executor = await self.an_arbitrage_with_one_order_id(sell_pair="ETH-EUR")
        self.trade_at("binance", "1000", "1", fee="0.25", **purchase_fee)
        self.trade_at("kucoin", "1000", "1", price="100.5", fee=sale_fee, fee_token="EUR", trading_pair="ETH-EUR")
        return executor

    async def test_a_trade_whose_amounts_add_up_to_zero_has_a_profit(self):
        """100.5 EUR less 100 USDT, less 0.5 in fees: the executor itself says zero, as if it had not finished."""
        executor = await self.buy_for_usdt_and_sell_for_eur()
        await self.finish(executor)
        self.assertEqual(Decimal("0"), executor.net_pnl_quote)

        for _ in range(3):
            self.assert_counted(volume="0", fees="0.5625", profit="25.0625")
            await self.restart()

    async def test_the_profit_is_made_of_the_amounts_that_the_exchange_reports(self):
        """An exchange can round, so the quote amount of a trade is not always its price times its amount."""
        self.set_rates(EUR_USDT="1.25")
        executor = await self.an_arbitrage_with_one_order_id(sell_pair="ETH-EUR")
        self.trade_at("binance", "1000", "1", fee="0.25")
        self.trade_at("kucoin", "1000", "1", price="100.5", fee="0.25", fee_token="EUR", trading_pair="ETH-EUR",
                      quote_amount="100.75")
        await self.finish(executor)

        for _ in range(2):
            self.assert_counted(volume="0", fees="0.5625", profit="25.375")
            await self.restart()

    async def test_an_xemm_that_was_stopped_early_keeps_the_fee_of_an_earlier_maker_order(self):
        """That order has filled 0.4 ETH and was cancelled. The row and the totals had neither its fee nor the loss."""
        self.set_rates(EUR_USDT="1.25")
        self.strategy.markets["kucoin"] = {"ETH-EUR"}
        self.pairs["selling_market"] = ConnectorPair(connector_name="kucoin", trading_pair="ETH-EUR")
        executor = await self.an_xemm()
        self.trade_at("binance", "OID-BUY-1", "0.4", fee="0.25")
        executor.failed_orders.append(executor.maker_order)
        executor.maker_order = None

        executor.early_stop()

        for _ in range(2):
            self.assert_counted(volume="0", fees="0.25", profit="-0.25")
            await self.restart()

    async def test_the_profit_is_what_the_exchange_reports_with_one_quote_asset_too(self):
        """It pays 100.75 USDT for a sale of 1 ETH at 100.50, because it rounds."""
        executor = await self.an_arbitrage_with_one_order_id()
        self.trade_at("binance", "1000", "1", fee="0")
        self.trade_at("kucoin", "1000", "1", price="100.5", quote_amount="100.75", fee="0")
        await self.finish(executor)

        self.assertEqual(Decimal("0.75"), executor.net_pnl_quote)

    def test_the_first_market_is_the_first_one_that_the_configuration_names(self):
        """
        Both are on one connector, so they are a set. The totals were in JPY, because that comes first in the set. The ID
        of the controller and its first positions can also name a pair, but they are not asked.
        """
        config = ArbitrageControllerConfig(
            id="ETH-JPY", exchange_pair_1=ConnectorPair(connector_name="binance", trading_pair="ETH-USD"),
            exchange_pair_2=ConnectorPair(connector_name="binance", trading_pair="ETH-JPY"),
            initial_positions=[InitialPositionConfig(
                connector_name="binance", trading_pair="ETH-JPY", amount=Decimal("1"), side=TradeType.BUY)])
        self.strategy.controllers["main"].config = config

        report = PerformanceReport()

        self.assertIs(report, self.orchestrator._report_in("USD", "main", report, {}))
        self.assertEqual("USD", self.orchestrator._total_assets["main"])

    async def test_a_finished_trade_keeps_its_fee_when_the_rate_is_gone(self):
        """0.25 SOL were 0.5 USDT at the fill. The executor asked for the rate again, and without one it said zero."""
        with FillAccountingTestCase.a_rate("2"):
            executor = await self.buy_for_usdt_and_sell_for_eur(sale_fee="0", fee_token="SOL")
        with FillAccountingTestCase.a_rate(None):
            await self.finish(executor)
            self.assertEqual(Decimal("0.5"), executor.cum_fees_quote)

            for _ in range(2):
                self.assert_counted(volume="0", fees="0.5", profit="25.125")
                await self.restart()

    async def test_the_profit_of_an_xemm_whose_maker_order_sells(self):
        """It sells 1 ETH for 102 USDT, and its hedge buys it for 80 EUR, which are 100 USDT."""
        self.set_rates(EUR_USDT="1.25")
        self.strategy.markets["kucoin"] = {"ETH-EUR"}
        self.pairs = dict(
            buying_market=ConnectorPair(connector_name="kucoin", trading_pair="ETH-EUR"),
            selling_market=ConnectorPair(connector_name="binance", trading_pair="ETH-USDT"))
        executor = await self.an_xemm(maker_side=TradeType.SELL)
        self.trade_at("binance", "OID-SELL-1", "1", price="102", fee="0.5")
        await self.update("OID-SELL-1", OrderState.FILLED)

        self.at("kucoin")
        self.tracker.start_tracking_order(InFlightOrder(
            client_order_id="OID-BUY-2", trading_pair="ETH-EUR", order_type=OrderType.MARKET, trade_type=TradeType.BUY,
            price=Decimal("80"), amount=Decimal("1"), creation_timestamp=1000.0))
        await self.update("OID-BUY-2", OrderState.OPEN)
        self.trade_at("kucoin", "OID-BUY-2", "1", price="80", fee="0", fee_token="EUR", trading_pair="ETH-EUR")
        await self.update("OID-BUY-2", OrderState.FILLED)
        await self.poll(executor)
        self.assertEqual(RunnableStatus.TERMINATED, executor.status)

        for _ in range(3):
            self.assert_counted(volume="0", fees="0.5", profit="1.5")
            await self.restart()

    async def test_a_finished_trade_is_converted_to_the_quote_asset_of_its_controller(self):
        """Its own report is in USDT, and the totals are in BTC. That holds while it is active, stored and reloaded."""
        self.set_rates(USDT_BTC="0.00002", BTC_USDT="50000")
        self.strategy.controllers["main"].config.update_markets = (
            lambda markets: markets.add_or_update("kucoin", "ETH-BTC").add_or_update("binance", "ETH-USDT"))
        executor = await self.buy_for_usdt_and_sell_for_btc(sold="1")
        await self.finish(executor)
        self.assert_counted(volume="0", fees="0.00006", profit="0.00194")

        self.ask_to_store(executor)
        self.assertEqual([], self.orchestrator.active_executors["main"])
        for _ in range(3):
            self.assert_counted(volume="0", fees="0.00006", profit="0.00194")
            await self.restart()

    async def test_says_that_the_profit_of_a_stored_trade_is_not_known(self):
        """There is a rate later, but the row of the trade has no profit. The warning ended with the trade."""
        self.set_rates()
        executor = await self.buy_for_usdt_and_sell_for_btc(sold="1")
        await self.finish(executor)
        self.ask_to_store(executor)
        self.assertEqual([], self.orchestrator.active_executors["main"])
        self.set_rates(BTC_USDT="50000")

        for _ in range(2):
            for _ in range(2):
                with patch.object(ExecutorOrchestrator, "logger") as logger:
                    self.assert_counted(volume="0", fees="2", profit="0")
                warning, = [call.args[0] for call in logger.return_value.warning.call_args_list]
                for part in ("main", "incomplete"):
                    self.assertIn(part, warning)
                self.strategy.current_timestamp += 30
            await self.restart()

    async def test_says_that_the_fees_of_a_trade_that_was_stopped_halfway_are_not_known(self):
        """It has no profit in any case, but its fees count, and those of the sale are missing without a rate."""
        self.set_rates()
        executor = await self.buy_for_usdt_and_sell_for_btc()
        executor.early_stop()
        self.ask_to_store(executor)
        self.assertEqual({"arbitrage": CloseType.EARLY_STOP}, self.close_types())
        self.set_rates(BTC_USDT="50000")

        for _ in range(2):
            with patch.object(ExecutorOrchestrator, "logger") as logger:
                self.assert_counted(volume="0", fees="2", profit="0")
            warning, = [call.args[0] for call in logger.return_value.warning.call_args_list]
            for part in ("main", "incomplete"):
                self.assertIn(part, warning)
            await self.restart()

    async def test_converts_nothing_for_a_controller_whose_executors_have_one_market(self):
        """The first market in its configuration can be one that it only looks at, as when it hedges an asset."""
        self.set_rates(USDT_USDC="0.99")
        self.strategy.controllers["main"].config.update_markets = (
            lambda markets: markets.add_or_update("kucoin", "ETH-USDC").add_or_update("binance", "ETH-USDT"))
        await self.trade(TradeType.BUY, "1", "100")

        for _ in range(2):
            self.assert_counted(volume="100", fees="0.04", profit="-0.04")
            await self.restart()

        RateOracle.get_instance().get_pair_rate.assert_not_called()

    async def test_the_controller_gets_the_same_report_as_the_database(self):
        """The last report to the controller said that a held executor had traded nothing."""
        executor = await self.an_xemm()
        self.fill("OID-BUY-1", "0.4", trade="T1")
        self.fill("OID-BUY-1", "0.1", trade="T2")
        self.strategy.executor_orchestrator = self.orchestrator
        self.strategy._stopped_executors = {"main": [executor]}

        await self.stop_and_start()
        reports, _, errors, _ = StrategyV2Base._read_what_to_book(self.strategy, "main", MagicMock())

        self.assertEqual([], errors)
        report, = reports
        self.assertEqual((Decimal("50"), Decimal("0.08")), (report.filled_amount_quote, report.cum_fees_quote))
        self.assert_stored("xemm", volume="50", fees="0.08")
