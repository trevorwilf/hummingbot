"""A fill counts once in volume, fees and profit, whoever is asked and whenever.

While the executor runs, the orchestrator counts the executor. Once it has ended holding what it
traded, the orchestrator counts the position instead, and after a restart the position it saved.
Each hand-over could count a fill twice or drop it, so these tests take one fill through all of
them: a real executor, a real orchestrator, and a real recorder on a database in memory.
"""
import ast
import asyncio
import inspect
import textwrap
from decimal import Decimal
from itertools import repeat
from test.hummingbot.strategy_v2.executors.order_executor.test_terminal_exposure import (
    ExecutorOnAConnectorTestCase,
    a_config,
)
from unittest.mock import patch

from sqlalchemy import create_engine

from hummingbot.client.config.client_config_map import ClientConfigMap, MarketDataCollectionConfigMap
from hummingbot.client.config.config_helpers import ClientConfigAdapter
from hummingbot.connector.exchange_py_base import ExchangePyBase
from hummingbot.connector.markets_recorder import MarketsRecorder
from hummingbot.core.data_type.common import OrderType, PositionAction, PositionMode, TradeType
from hummingbot.core.data_type.in_flight_order import InFlightOrder, OrderState, TradeUpdate
from hummingbot.core.data_type.trade_fee import AddedToCostTradeFee, TokenAmount, TradeFeeBase
from hummingbot.core.event.events import BuyOrderCompletedEvent, MarketEvent
from hummingbot.model.sql_connection_manager import SQLConnectionManager, SQLConnectionType
from hummingbot.strategy_v2.executors.executor_orchestrator import ExecutorOrchestrator
from hummingbot.strategy_v2.executors.order_executor.order_executor import OrderExecutor
from hummingbot.strategy_v2.models.base import RunnableStatus
from hummingbot.strategy_v2.models.executor_actions import StopExecutorAction, StoreExecutorAction
from hummingbot.strategy_v2.models.executors import CloseType


class FillAccountingTestCase(ExecutorOnAConnectorTestCase):
    def setUp(self):
        super().setUp()
        self.strategy.sell.side_effect = self._sell

        shared_instance = patch.object(MarketsRecorder, "_shared_instance", None)
        shared_instance.start()
        self.addCleanup(shared_instance.stop)
        engine = create_engine("sqlite:///:memory:")
        with patch("hummingbot.model.sql_connection_manager.create_engine", return_value=engine):
            manager = SQLConnectionManager(
                ClientConfigAdapter(ClientConfigMap()), SQLConnectionType.TRADE_FILLS, db_name="fill_accounting")
        self.addCleanup(manager.engine.dispose)
        self.recorder = MarketsRecorder(
            sql=manager,
            markets=[],
            config_file_path="fills.yml",
            strategy_name="fill_accounting",
            market_data_collection=MarketDataCollectionConfigMap(market_data_collection_enabled=False),
        )
        self.orchestrator = ExecutorOrchestrator(strategy=self.strategy)

    def _sell(self, connector_name, trading_pair, amount, order_type, price, position_action) -> str:
        order_id = f"OID-SELL-{len(self.placed) + 1}"
        self.placed[order_id] = amount
        return order_id

    def set_mid_price(self, price):
        self.strategy.market_data_provider.get_price_by_type.return_value = Decimal(price)

    def ways_to_have_no_price(self):
        """Every way a price can be missing, one after the other. Afterwards there is one again."""
        get_price = self.strategy.market_data_provider.get_price_by_type
        for outage in (ValueError("there is no order book"), Decimal("NaN"), Decimal("0")):
            get_price.side_effect = repeat(outage)
            yield repr(outage)
        get_price.side_effect = None

    def an_orchestrated_executor(self, **config) -> OrderExecutor:
        executor = OrderExecutor(self.strategy, a_config(**config), update_interval=0, max_retries=2)
        executor._status = RunnableStatus.RUNNING
        executor.register_events()
        self.orchestrator.active_executors["main"].append(executor)
        return executor

    async def a_filled_order(self, side, amount, price, quote_amount=None, fee="0.04", **config) -> OrderExecutor:
        """A running executor whose only order has filled, but is not reported as completed yet."""
        amount, price = Decimal(amount), Decimal(price)
        config.setdefault("id", f"executor-{len(self.placed) + 1}")
        executor = self.an_orchestrated_executor(side=side, amount=amount, **config)
        await self.poll(executor)
        order_id = executor._order.order_id
        self.tracker.start_tracking_order(InFlightOrder(
            client_order_id=order_id,
            trading_pair="ETH-USDT",
            order_type=OrderType.LIMIT,
            trade_type=side,
            price=price,
            amount=amount,
            creation_timestamp=1000.0,
        ))
        self.tracker.process_trade_update(TradeUpdate(
            trade_id=f"T-{order_id}",
            client_order_id=order_id,
            exchange_order_id=f"E-{order_id}",
            trading_pair="ETH-USDT",
            fill_timestamp=1000.0,
            fill_price=price,
            fill_base_amount=amount,
            fill_quote_amount=amount * price if quote_amount is None else Decimal(quote_amount),
            fee=AddedToCostTradeFee(flat_fees=[TokenAmount("USDT", Decimal(fee))]),
        ))
        return executor

    async def trade(self, side, amount, price, **kwargs) -> OrderExecutor:
        """An executor whose only order fills at once. It ends holding what it traded."""
        executor = await self.a_filled_order(side, amount, price, **kwargs)
        await self.update(executor._order.order_id, OrderState.FILLED)
        self.assertEqual(CloseType.POSITION_HOLD, executor.close_type)
        return executor

    def ask_to_store(self, executor):
        """What the strategy does on every tick, once enough newer executors have ended."""
        self.orchestrator.execute_action(StoreExecutorAction(controller_id="main", executor_id=executor.config.id))

    def store(self, executor):
        """It is carried out when no late fill is expected any more."""
        self.strategy.current_timestamp += OrderExecutor._LATE_FILL_WAIT_S
        self.ask_to_store(executor)
        self.assertNotIn(executor, self.orchestrator.active_executors["main"])

    def assert_not_stored_yet(self, executor):
        self.ask_to_store(executor)
        self.assertEqual([executor], self.orchestrator.active_executors["main"])
        self.assertEqual([], self.recorder.get_all_executors())

    def assert_saved(self, executor, *orders):
        """
        What the row of the executor says, order by order: ID, base amount, quote amount and quote fee. After a
        restart the reports take the amounts of a held executor from its position, so they do not prove this.
        """
        expected = [(order_id, *map(Decimal, amounts)) for order_id, *amounts in orders]
        base, quote, fees = (sum(column) for column in list(zip(*expected))[1:])
        row, = [info for info in self.recorder.get_all_executors() if info.id == executor.config.id]
        self.assertEqual(CloseType.POSITION_HOLD, row.close_type)
        self.assertEqual((float(quote), float(fees)), (float(row.filled_amount_quote), float(row.cum_fees_quote)))
        self.assertEqual(
            [base, quote, fees],
            [Decimal(str(row.custom_info[key]))
             for key in ("filled_amount_base", "filled_amount_quote", "cum_fees_quote")])
        self.assertEqual(
            expected,
            [(order["client_order_id"], *(Decimal(str(order[key])) for key in (
                "executed_amount_base", "executed_amount_quote", "cumulative_fee_paid_quote")))
             for order in row.custom_info["held_position_orders"]])

    @staticmethod
    def a_rate(rate):
        """Whatever has to be converted finds this rate, or None: there is none."""
        answer = dict(side_effect=ValueError("no rate")) if rate is None else dict(return_value=Decimal(rate))
        return patch.object(TradeFeeBase, "_get_exchange_rate", **answer)

    async def restart(self):
        """Stop the bot, which saves everything, and start it again on the same database."""
        executors = list(self.orchestrator.active_executors["main"])
        await self.orchestrator.stop()
        stored = {info.id: info.close_type for info in self.recorder.get_all_executors()}
        for executor in executors:  # at once, however short ago it ended: a stop awaits no late fill
            self.assertEqual(executor.close_type, stored.get(executor.config.id))
        self.orchestrator = ExecutorOrchestrator(strategy=self.strategy)

    def performance(self):
        return self.orchestrator.get_all_reports()["main"]["performance"]

    def position(self):
        position, = self.orchestrator.get_all_reports()["main"]["positions"]
        return position

    def assert_counted(self, volume, fees, profit):
        for _ in range(2):  # a report changes nothing for the next one
            report = self.performance()
            self.assertEqual(
                (Decimal(volume), Decimal(fees), Decimal(profit)),
                (report.volume_traded, report.cum_fees_quote, report.global_pnl_quote))


class TestAFillCountsOnce(FillAccountingTestCase):
    async def test_from_the_running_executor_to_the_second_restart(self):
        executor = self.an_orchestrated_executor()
        await self.poll(executor)
        self.track("OID-BUY-1")
        await self.update("OID-BUY-1", OrderState.OPEN)
        self.assert_counted(volume="0", fees="0", profit="0")

        self.fill("OID-BUY-1", Decimal("0.4"))
        self.assert_counted(volume="40", fees="0.04", profit="-0.04")
        self.set_mid_price("110")
        self.assert_counted(volume="40", fees="0.04", profit="3.96")
        self.set_mid_price("NaN")  # without a price only the fee is known
        self.assert_counted(volume="40", fees="0.04", profit="-0.04")
        self.set_mid_price("100")

        executor.renew_order()
        await self.update("OID-BUY-1", OrderState.CANCELED)
        await self.poll(executor)
        self.track("OID-BUY-2")
        self.assert_counted(volume="40", fees="0.04", profit="-0.04")
        self.fill("OID-BUY-2", Decimal("0.6"))
        self.assert_counted(volume="100", fees="0.08", profit="-0.08")
        self.set_mid_price("110")
        self.assert_counted(volume="100", fees="0.08", profit="9.92")
        # Controllers refresh the executors that are not trading. That a fill has a profit changes nothing.
        self.assertFalse(executor.executor_info.is_trading)

        await self.update("OID-BUY-2", OrderState.FILLED)
        self.assertEqual(CloseType.POSITION_HOLD, executor.close_type)
        self.assert_counted(volume="100", fees="0.08", profit="9.92")

        self.store(executor)
        self.assert_counted(volume="100", fees="0.08", profit="9.92")

        for _ in range(2):
            await self.restart()
            self.assert_counted(volume="100", fees="0.08", profit="9.92")
            self.assertEqual({CloseType.POSITION_HOLD: 1}, self.performance().close_type_counts)

    async def test_when_a_sale_reduces_the_position(self):
        """Before the sale ends, the position and the running executor each have a part of the profit."""
        await self.trade(TradeType.BUY, "1", "100")
        self.set_mid_price("105")
        executor = await self.a_filled_order(TradeType.SELL, "1", "110")
        self.assert_counted(volume="210", fees="0.08", profit="9.92")

        await self.update(executor._order.order_id, OrderState.FILLED)

        self.assert_counted(volume="210", fees="0.08", profit="9.92")
        await self.restart()
        self.assert_counted(volume="210", fees="0.08", profit="9.92")

    async def test_when_there_is_no_price_at_the_end(self):
        """The position was valued at a price of zero then, as if everything that was bought had been lost."""
        for outage in self.ways_to_have_no_price():
            for side in (TradeType.BUY, TradeType.SELL):
                with self.subTest(outage, side=side):
                    self.connect(ExchangePyBase)
                    self.orchestrator = ExecutorOrchestrator(strategy=self.strategy)
                    executor = await self.a_filled_order(side, "0.4", "100")
                    self.assert_counted(volume="40", fees="0.04", profit="-0.04")

                    await self.update(executor._order.order_id, OrderState.FILLED)

                    self.assertEqual(CloseType.POSITION_HOLD, executor.close_type)
                    self.assert_counted(volume="40", fees="0.04", profit="-0.04")
                    self.assertEqual(Decimal("-0.04"), self.position().global_pnl_quote)

    async def test_when_there_is_no_price_at_the_stop(self):
        """The position was not saved then, and nothing else counts the fill after the restart."""
        await self.trade(TradeType.BUY, "1", "90")
        self.assert_counted(volume="90", fees="0.04", profit="9.96")

        for outage in self.ways_to_have_no_price():
            with self.subTest(outage):
                await self.restart()
                self.assert_counted(volume="90", fees="0.04", profit="-0.04")

        self.assert_counted(volume="90", fees="0.04", profit="9.96")

    async def test_when_two_markets_use_the_same_order_id(self):
        """Some connectors number their orders by the time alone. The position of one market took both."""
        self.strategy.markets["kraken"] = {"ETH-USDT"}
        await self.trade(TradeType.BUY, "1", "100")
        binance = self.connector
        self.connect(ExchangePyBase)  # it numbers its orders from 1 again
        self.strategy.connectors = {"binance": binance, "kraken": self.connector}

        executor = await self.trade(TradeType.BUY, "1", "100", id="executor-on-kraken", connector_name="kraken")

        self.assertEqual("OID-BUY-1", executor._order.order_id)
        for _ in range(2):
            self.assert_counted(volume="200", fees="0.08", profit="-0.08")
            self.assertEqual(
                [("binance", Decimal("1")), ("kraken", Decimal("1"))],
                sorted((position.connector_name, position.amount)
                       for position in self.orchestrator.get_all_reports()["main"]["positions"]))
            await self.restart()

    async def test_when_a_stop_arrives_after_the_end(self):
        """A controller asks for it while the executor runs, and it is carried out later."""
        executor = await self.trade(TradeType.BUY, "1", "100")
        for keep_position in (False, True):
            self.assert_counted(volume="100", fees="0.04", profit="-0.04")
            self.orchestrator.execute_action(StopExecutorAction(
                controller_id="main", executor_id=executor.config.id, keep_position=keep_position))

            self.assertEqual(RunnableStatus.TERMINATED, executor.status)
            self.assertEqual(CloseType.POSITION_HOLD, executor.close_type)
        self.assert_counted(volume="100", fees="0.04", profit="-0.04")

    async def test_when_the_executor_is_stored_before_any_report(self):
        executor = await self.trade(TradeType.BUY, "1", "100")

        self.store(executor)

        self.assert_counted(volume="100", fees="0.04", profit="-0.04")
        await self.restart()
        self.assert_counted(volume="100", fees="0.04", profit="-0.04")

    async def test_an_executor_is_not_stored_while_the_positions_cannot_be_updated(self):
        executor = await self.trade(TradeType.BUY, "1", "100")
        self.strategy.current_timestamp += OrderExecutor._LATE_FILL_WAIT_S

        with patch.object(ExecutorOrchestrator, "_determine_position_side", side_effect=RuntimeError("broken")):
            self.assert_not_stored_yet(executor)

        self.assert_counted(volume="100", fees="0.04", profit="-0.04")
        self.store(executor)

    async def test_when_a_hedged_short_closes_and_a_long_opens(self):
        """Both were saved as a BUY, and the long took the row of the short with all its history."""
        self.strategy.connectors["binance_perpetual"] = self.connector
        self.strategy.markets["binance_perpetual"] = {"ETH-USDT"}
        self.connector.position_mode = PositionMode.HEDGE

        async def trade(side, amount, price, position_action):
            await self.trade(
                side, amount, price, connector_name="binance_perpetual", position_action=position_action)

        await trade(TradeType.SELL, "1", "100", PositionAction.OPEN)
        await self.restart()
        await trade(TradeType.BUY, "1", "90", PositionAction.CLOSE)
        await trade(TradeType.BUY, "2", "100", PositionAction.OPEN)
        self.assert_counted(volume="390", fees="0.12", profit="9.88")

        for _ in range(2):
            await self.restart()
            self.assert_counted(volume="390", fees="0.12", profit="9.88")
            self.assertEqual(
                [("BUY", Decimal("2")), ("SELL", Decimal("0"))],
                sorted((row.side, row.amount) for row in self.recorder.get_all_positions()))

    async def test_when_the_position_changes_sides_between_restarts(self):
        """The saved row of the old side used to stay, and was loaded next to the new one."""
        trades = (
            (TradeType.BUY, "1", "100", dict(volume="100", fees="0.04", profit="-0.04")),
            # Sells the 1 that was bought at 100, and 1 more: 10 is earned, and the short is 10 ahead.
            (TradeType.SELL, "2", "110", dict(volume="320", fees="0.08", profit="19.92")),
            # Buys the short back at 105. A position of zero keeps the side it was loaded with.
            (TradeType.BUY, "1", "105", dict(volume="425", fees="0.12", profit="14.88")),
        )
        for (side, amount, price, counted), saved in zip(trades, (("BUY", "1"), ("SELL", "1"), ("SELL", "0"))):
            await self.trade(side, amount, price)
            self.assert_counted(**counted)

            await self.restart()

            self.assert_counted(**counted)
            self.assertEqual(
                [(saved[0], Decimal(saved[1]))],
                [(row.side, row.amount) for row in self.recorder.get_all_positions()])
            self.assertEqual(1, len(self.orchestrator.positions_held["main"]))

    async def test_with_more_held_executors_than_the_orchestrator_remembers(self):
        """It remembers the last 50 it has added to a position. The position knows every order."""
        for _ in range(55):
            await self.trade(TradeType.BUY, "0.01", "100")

        self.assertEqual(55, len(self.orchestrator.active_executors["main"]))
        self.assert_counted(volume="55", fees="2.20", profit="-2.20")
        await self.restart()
        self.assert_counted(volume="55", fees="2.20", profit="-2.20")

    async def test_after_a_forced_stop_with_an_open_order(self):
        """The cancel is never confirmed, so nothing but the snapshot can save the second fill."""
        executor = self.an_orchestrated_executor()
        await self.poll(executor)
        self.track("OID-BUY-1")
        self.fill("OID-BUY-1", Decimal("0.4"))
        await self.update("OID-BUY-1", OrderState.CANCELED)
        await self.poll(executor)
        self.track("OID-BUY-2")
        await self.update("OID-BUY-2", OrderState.OPEN)
        self.fill("OID-BUY-2", Decimal("0.2"))
        self.assert_counted(volume="60", fees="0.08", profit="-0.08")

        async def one_poll(_):
            await self.poll(executor)

        with patch("hummingbot.strategy_v2.executors.executor_orchestrator.asyncio.sleep", new=one_poll):
            await self.restart()

        self.assertIn("OID-BUY-2", self.tracker.active_orders)
        self.assertEqual(CloseType.POSITION_HOLD, executor.close_type)
        self.assertEqual([("OID-BUY-1", "0.4"), ("OID-BUY-2", "0.2")], self.held(executor))
        self.assert_saved(executor, ("OID-BUY-1", "0.4", "40", "0.04"), ("OID-BUY-2", "0.2", "20", "0.04"))
        self.assert_counted(volume="60", fees="0.08", profit="-0.08")


class TestAFillReportedAfterTheEnd(FillAccountingTestCase):
    """The tracker takes fills of an order for a while after it closed, and the executor can be done by then."""

    async def an_ended_executor(self, filled=None) -> OrderExecutor:
        executor = self.an_orchestrated_executor()
        await self.poll(executor)
        self.track("OID-BUY-1")
        await self.update("OID-BUY-1", OrderState.OPEN)
        if filled is not None:
            self.fill("OID-BUY-1", Decimal(filled))
        executor.early_stop()
        await self.poll(executor)
        await self.update("OID-BUY-1", OrderState.CANCELED)
        await self.poll(executor)
        self.assertEqual(RunnableStatus.TERMINATED, executor.status)
        return executor

    async def assert_held(self, executor, amount, **counted):
        """The executor, the report, and the position after the executor is stored and the bot restarted."""
        self.assertEqual(CloseType.POSITION_HOLD, executor.close_type)
        self.assertEqual([("OID-BUY-1", amount)], self.held(executor))
        self.assertEqual(Decimal(amount), executor.get_custom_info()["filled_amount_base"])
        self.assert_counted(**counted)
        self.store(executor)
        self.assert_saved(executor, ("OID-BUY-1", amount, counted["volume"], counted["fees"]))
        self.assert_counted(**counted)
        await self.restart()
        self.assert_counted(**counted)
        self.assertEqual({CloseType.POSITION_HOLD: 1}, self.performance().close_type_counts)

    async def test_when_the_position_has_counted_the_order(self):
        executor = await self.an_ended_executor(filled="0.4")
        self.assert_counted(volume="40", fees="0.04", profit="-0.04")

        self.fill("OID-BUY-1", Decimal("0.2"), trade="T2")
        self.fill_from_history("OID-BUY-1", Decimal("0.2"), trade="T2")  # the same trade once more

        await self.assert_held(executor, "0.6", volume="60", fees="0.08", profit="-0.08")

    async def test_when_only_an_event_tells_of_it(self):
        executor = await self.an_ended_executor(filled="0.4")
        self.tracker._cached_orders.clear()

        self.fill_from_history("OID-BUY-1", Decimal("0.2"), trade="T2")

        await self.assert_held(executor, "0.6", volume="60", fees="0.08", profit="-0.08")

    async def test_when_nothing_had_filled(self):
        executor = await self.an_ended_executor()
        self.assertEqual(CloseType.EARLY_STOP, executor.close_type)
        self.assert_counted(volume="0", fees="0", profit="0")

        self.fill("OID-BUY-1", Decimal("0.2"))

        await self.assert_held(executor, "0.2", volume="20", fees="0.04", profit="-0.04")

    async def test_when_the_executor_was_to_be_stored_before_it(self):
        """The strategy can ask for it on the first tick after the end, when the executor is an old one."""
        executor = await self.an_ended_executor(filled="0.4")
        self.assert_not_stored_yet(executor)

        self.fill("OID-BUY-1", Decimal("0.2"), trade="T2")

        self.assert_not_stored_yet(executor)
        await self.assert_held(executor, "0.6", volume="60", fees="0.08", profit="-0.08")

    async def test_when_the_executor_was_to_be_stored_before_an_event_tells_of_it(self):
        """The tracker has forgotten the order, and the connector finds the fill when it next looks."""
        executor = await self.an_ended_executor()
        self.assert_not_stored_yet(executor)
        self.tracker._cached_orders.clear()
        self.strategy.current_timestamp += ExchangePyBase.LONG_POLL_INTERVAL
        self.assert_not_stored_yet(executor)

        self.fill_from_history("OID-BUY-1", Decimal("0.2"))

        await self.assert_held(executor, "0.2", volume="20", fees="0.04", profit="-0.04")

    async def test_the_executor_is_stored_300_seconds_after_its_end(self):
        """The operator settled this time, so it is written out here and not read from the code."""
        executor = await self.an_ended_executor(filled="0.4")

        self.strategy.current_timestamp = executor.close_timestamp + 299
        self.assert_not_stored_yet(executor)

        self.strategy.current_timestamp = executor.close_timestamp + 300
        self.ask_to_store(executor)
        self.assertEqual([], self.orchestrator.active_executors["main"])
        self.assert_saved(executor, ("OID-BUY-1", "0.4", "40", "0.04"))

    async def test_when_the_executor_is_still_in_the_reports_long_after_that(self):
        """The strategy keeps the newest executors there, however long ago they ended."""
        executor = await self.an_ended_executor(filled="0.4")
        self.assert_counted(volume="40", fees="0.04", profit="-0.04")
        self.tracker._cached_orders.clear()
        self.strategy.current_timestamp = executor.close_timestamp + 3000

        self.fill_from_history("OID-BUY-1", Decimal("0.2"), trade="T2")

        await self.assert_held(executor, "0.6", volume="60", fees="0.08", profit="-0.08")

    async def test_when_the_executor_is_stored_right_after_it(self):
        """No report is made in between, so storing it has to count the fill."""
        executor = await self.an_ended_executor(filled="0.4")
        self.assert_counted(volume="40", fees="0.04", profit="-0.04")
        self.fill("OID-BUY-1", Decimal("0.2"), trade="T2")

        self.store(executor)

        self.assert_saved(executor, ("OID-BUY-1", "0.6", "60", "0.08"))
        self.assert_counted(volume="60", fees="0.08", profit="-0.08")

    async def test_an_executor_that_is_still_stopping_is_not_stored(self):
        executor = self.an_orchestrated_executor()
        await self.poll(executor)
        self.track("OID-BUY-1")
        self.fill("OID-BUY-1", Decimal("0.4"))
        executor.early_stop()
        self.assertFalse(executor.is_active)
        self.strategy.current_timestamp += OrderExecutor._LATE_FILL_WAIT_S

        self.assert_not_stored_yet(executor)

        await self.update("OID-BUY-1", OrderState.CANCELED)
        await self.poll(executor)
        await self.assert_held(executor, "0.4", volume="40", fees="0.04", profit="-0.04")

    async def test_an_executor_without_an_order_is_stored_at_once(self):
        executor = self.an_orchestrated_executor()
        executor.early_stop()
        await self.poll(executor)
        self.assertEqual(CloseType.EARLY_STOP, executor.close_type)

        self.ask_to_store(executor)

        self.assertEqual([], self.orchestrator.active_executors["main"])
        self.assertEqual([executor.config.id], [stored.id for stored in self.recorder.get_all_executors()])

    async def test_when_the_order_was_completed_without_its_fills(self):
        """The tracker waits for them for a few seconds only."""
        self.tracker.TRADE_FILLS_WAIT_TIMEOUT = 0.01
        executor = self.an_orchestrated_executor()
        await self.poll(executor)
        self.track("OID-BUY-1")
        await self.update("OID-BUY-1", OrderState.FILLED)
        self.assertEqual(CloseType.POSITION_HOLD, executor.close_type)
        self.assert_counted(volume="0", fees="0", profit="0")

        self.fill("OID-BUY-1", Decimal("1"))

        await self.assert_held(executor, "1", volume="100", fees="0.04", profit="-0.04")

    async def test_when_the_total_was_known_and_only_the_fee_was_missing(self):
        """The completion event of an order the connector has dropped says what it executed in total."""
        executor = self.an_orchestrated_executor()
        await self.poll(executor)
        self.fill_from_history("OID-BUY-1", Decimal("0.4"))
        self.connector.trigger_event(MarketEvent.BuyOrderCompleted, BuyOrderCompletedEvent(
            timestamp=1000.0, order_id="OID-BUY-1", base_asset="ETH", quote_asset="USDT",
            base_asset_amount=Decimal("1"), quote_asset_amount=Decimal("100"), order_type=OrderType.LIMIT))
        self.assertIsNone(executor.get_custom_info()["cum_fees_quote"])
        self.assert_counted(volume="100", fees="0.04", profit="-0.04")

        self.fill_from_history("OID-BUY-1", Decimal("0.6"), trade="T2")

        self.assertEqual(Decimal("0.08"), executor.get_custom_info()["cum_fees_quote"])
        await self.assert_held(executor, "1", volume="100", fees="0.08", profit="-0.08")

    async def test_when_the_order_was_completed_with_less_than_it_executed(self):
        """The completion event has the total the tracker knew then. More fills than that are the total."""
        for total, filled_before in (("0", False), ("0", True), ("0.4", False)):
            with self.subTest(total=total, filled_before=filled_before):
                self.connect(ExchangePyBase)
                self.orchestrator = ExecutorOrchestrator(strategy=self.strategy)
                executor = self.an_orchestrated_executor()
                await self.poll(executor)
                if filled_before:
                    self.fill_from_history("OID-BUY-1", Decimal("0.4"))
                self.connector.trigger_event(MarketEvent.BuyOrderCompleted, BuyOrderCompletedEvent(
                    timestamp=1000.0, order_id="OID-BUY-1", base_asset="ETH", quote_asset="USDT",
                    base_asset_amount=Decimal(total), quote_asset_amount=Decimal(total) * 100,
                    order_type=OrderType.LIMIT))
                self.assertEqual(CloseType.POSITION_HOLD, executor.close_type)
                if not filled_before:
                    self.assert_counted(volume=Decimal(total) * 100, fees="0", profit="0")
                    self.fill_from_history("OID-BUY-1", Decimal("0.4"))
                self.assert_counted(volume="40", fees="0.04", profit="-0.04")

                self.fill_from_history("OID-BUY-1", Decimal("0.6"), trade="T2")

                self.assert_counted(volume="100", fees="0.08", profit="-0.08")
                self.assertEqual(Decimal("1"), executor.executed_amount_base)
                self.assertEqual(Decimal("1"), self.position().amount)

    async def test_when_the_order_gets_another_quote_amount_for_the_same_trade(self):
        """An event tells only quantity and price, here 13.332. The exchange rounded it to 13.33 for the order."""
        def from_history():
            self.fill_from_history("OID-BUY-1", Decimal("0.4"), price=Decimal("33.33"))

        def from_the_tracker():
            self.tracker.process_trade_update(TradeUpdate(
                trade_id="T-OID-BUY-1",
                client_order_id="OID-BUY-1",
                exchange_order_id="E-OID-BUY-1",
                trading_pair="ETH-USDT",
                fill_timestamp=1000.0,
                fill_price=Decimal("33.33"),
                fill_base_amount=Decimal("0.4"),
                fill_quote_amount=Decimal("13.33"),
                fee=AddedToCostTradeFee(flat_fees=[TokenAmount("USDT", Decimal("0.04"))]),
            ))

        # What is sold in between, at 100: nothing, a part, all of it, and more than was bought.
        sales = (
            (None, dict(volume="13.33", fees="0.04", profit="26.63")),
            ("0.2", dict(volume="33.33", fees="0.08", profit="26.59")),
            ("0.4", dict(volume="53.33", fees="0.08", profit="26.59")),
            ("0.6", dict(volume="73.33", fees="0.08", profit="26.59")),
        )
        for first, second in ((from_history, from_the_tracker), (from_the_tracker, from_history)):
            for sold, counted in sales:
                for with_reports in (False, True):
                    with self.subTest(first.__name__, sold=sold, with_reports=with_reports):
                        self.connect(ExchangePyBase)
                        self.orchestrator = ExecutorOrchestrator(strategy=self.strategy)
                        await self.an_ended_executor()
                        first()
                        if with_reports:
                            self.performance()
                        if sold is not None:
                            await self.trade(TradeType.SELL, sold, "100")
                            if with_reports:
                                self.performance()

                        second()

                        self.assert_counted(**counted)

    async def test_the_reports_made_before_do_not_change(self):
        executor = await self.an_ended_executor(filled="0.4")
        before = executor.executor_info

        self.fill("OID-BUY-1", Decimal("0.2"), trade="T2")

        self.assertEqual(
            ["0.4"], [order["executed_amount_base"] for order in before.custom_info["held_position_orders"]])
        self.assertEqual([("OID-BUY-1", "0.6")], self.held(executor))

    async def test_only_fills_are_listened_to_after_the_end(self):
        executor = await self.an_ended_executor(filled="0.4")

        for event_tag, forwarder in executor._event_pairs:
            listeners = self.events.get_listeners(event_tag)
            self.assertEqual(event_tag == MarketEvent.OrderFilled, forwarder in listeners, event_tag)

    async def test_nothing_is_listened_to_once_the_orchestrator_has_dropped_the_executor(self):
        """A listener that is left to the garbage collector can crash the bot. A later fill changes nothing."""
        async def archive(executor):
            self.store(executor)

        async def stop_the_bot(_):
            await self.restart()

        for drop in (archive, stop_the_bot):
            with self.subTest(drop.__name__):
                self.connect(ExchangePyBase)
                self.orchestrator = ExecutorOrchestrator(strategy=self.strategy)
                executor = await self.an_ended_executor(filled="0.4")
                self.assertIn(executor._fill_order_forwarder, self.events.get_listeners(MarketEvent.OrderFilled))

                await drop(executor)

                self.assertEqual([], self.events.get_listeners(MarketEvent.OrderFilled))
                self.fill("OID-BUY-1", Decimal("0.2"), trade="T2")
                self.assertEqual([("OID-BUY-1", "0.4")], self.held(executor))
                self.assert_counted(volume="40", fees="0.04", profit="-0.04")

    async def test_the_totals_do_not_depend_on_when_a_report_was_made(self):
        """The late fill follows a sale. Only how the profit is divided may depend on the reports."""
        for with_reports in (False, True):
            with self.subTest(with_reports=with_reports):
                self.connect(ExchangePyBase)
                self.orchestrator = ExecutorOrchestrator(strategy=self.strategy)
                await self.an_ended_executor(filled="0.4")
                if with_reports:
                    self.assert_counted(volume="40", fees="0.04", profit="-0.04")
                await self.trade(TradeType.SELL, "0.4", "110")
                if with_reports:
                    self.assert_counted(volume="84", fees="0.08", profit="3.92")

                self.fill_from_history("OID-BUY-1", Decimal("0.2"), trade="T2", price=Decimal("85"))

                self.assert_counted(volume="101", fees="0.12", profit="6.88")


class TestTheForcedStopSnapshot(ExecutorOnAConnectorTestCase):
    """Whatever the exchange has said about the current order, its fills are held, and once."""

    async def stopped_executor(self, state, filled) -> OrderExecutor:
        self.connect(ExchangePyBase)
        executor = self.a_running_executor()
        await self.poll(executor)
        self.track("OID-BUY-1")
        if filled is not None:
            self.fill("OID-BUY-1", Decimal(filled))
        await self.update("OID-BUY-1", state)
        executor.early_stop()
        await self.poll(executor)
        self.assertEqual("OID-BUY-1", executor._order.order_id)

        executor.force_stop_with_position_hold()

        self.assertEqual(executor._held_position_orders, executor._collect_held_position_orders())
        return executor

    async def test_an_order_that_is_still_open(self):
        for state in (OrderState.OPEN, OrderState.PARTIALLY_FILLED, OrderState.PENDING_CANCEL):
            with self.subTest(state.name):
                executor = await self.stopped_executor(state, filled="0.4")
                self.assertEqual(CloseType.POSITION_HOLD, executor.close_type)
                self.assertEqual([("OID-BUY-1", "0.4")], self.held(executor))

                executor = await self.stopped_executor(state, filled=None)
                self.assertEqual(CloseType.FAILED, executor.close_type)
                self.assertEqual([], self.held(executor))

    async def test_an_order_that_is_called_filled_without_a_fill(self):
        """The answer "filled" waited for the fills, and the tracker lost the order meanwhile."""
        for filled, close_type in ((None, CloseType.FAILED), ("0.4", CloseType.POSITION_HOLD)):
            with self.subTest(filled=filled):
                self.connect(ExchangePyBase)
                self.tracker.TRADE_FILLS_WAIT_TIMEOUT = 0.01
                executor = self.a_running_executor()
                await self.poll(executor)
                order = self.track("OID-BUY-1")
                await self.update("OID-BUY-1", OrderState.OPEN)
                if filled is not None:
                    self.fill("OID-BUY-1", Decimal(filled))
                answer = asyncio.ensure_future(self.update("OID-BUY-1", OrderState.FILLED))
                await asyncio.sleep(0)  # the answer now waits for the fills
                await self.lose("OID-BUY-1")
                await answer
                self.assertEqual(OrderState.FILLED, order.current_state)
                self.assertIs(order, executor._order.order)

                executor.force_stop_with_position_hold()

                self.assertEqual(close_type, executor.close_type)
                self.assertEqual([] if filled is None else [("OID-BUY-1", filled)], self.held(executor))


class TestOneRuleForTheAmounts(FillAccountingTestCase):
    """The executor, custom_info, the position and the saved row report the same amounts."""

    async def test_the_quote_amount_is_the_one_the_exchange_reported(self):
        """Some exchanges round it, so it is not always the quantity times the price."""
        executor = await self.trade(TradeType.BUY, "0.3", "33.33", quote_amount="10")

        info = executor.executor_info
        self.assertEqual(Decimal("10"), info.filled_amount_quote)
        self.assertEqual(Decimal("10"), info.custom_info["filled_amount_quote"])
        self.assertEqual(Decimal("0.3"), info.custom_info["filled_amount_base"])
        self.assertEqual((Decimal("0.04"),) * 2, (info.cum_fees_quote, info.custom_info["cum_fees_quote"]))
        self.assert_counted(volume="10", fees="0.04", profit="19.96")
        await self.restart()
        # The entry price is 33.33 without an end, and the database keeps six decimals of it.
        report = self.performance()
        self.assertEqual((Decimal("10"), Decimal("0.04")), (report.volume_traded, report.cum_fees_quote))
        self.assertAlmostEqual(Decimal("19.96"), report.global_pnl_quote, places=5)

    async def test_a_fee_without_a_rate_is_unavailable_and_not_zero(self):
        executor = self.an_orchestrated_executor()
        await self.poll(executor)
        self.track("OID-BUY-1")
        self.fill("OID-BUY-1", Decimal("0.4"))
        await self.update("OID-BUY-1", OrderState.CANCELED)
        await self.poll(executor)
        self.track("OID-BUY-2")
        self.assertEqual(Decimal("0.04"), executor.get_custom_info()["cum_fees_quote"])

        with patch.object(TradeFeeBase, "_get_exchange_rate", side_effect=ValueError("no rate")):
            self.fill("OID-BUY-2", Decimal("0.6"), fee_token="SOL")
            self.assertIsNone(executor.get_custom_info()["cum_fees_quote"])
            self.assertEqual({"USDT": "0.04", "SOL": "0.04"}, executor.get_custom_info()["native_fees"])
            await self.update("OID-BUY-2", OrderState.FILLED)
            info = executor.get_custom_info()

        self.assertIsNone(info["cum_fees_quote"])
        self.assertEqual({"USDT": "0.04", "SOL": "0.04"}, info["native_fees"])
        self.assertEqual(Decimal("100"), info["filled_amount_quote"])
        without_a_rate, with_a_rate = info["held_position_orders"]
        self.assertEqual("OID-BUY-2", without_a_rate["client_order_id"])
        self.assertNotIn("cumulative_fee_paid_base", without_a_rate)
        self.assertNotIn("cumulative_fee_paid_quote", without_a_rate)
        self.assertEqual(0.04, with_a_rate["cumulative_fee_paid_quote"])

    async def test_the_known_fees_of_an_order_are_counted_without_the_unavailable_one(self):
        """Whichever came first, and whoever counts them. That a fee is missing is said, too."""
        for tokens in (("USDT", "SOL"), ("SOL", "USDT")):
            await self.assert_the_known_fee_is_counted("-".join(tokens), *[
                dict(amount=Decimal(amount), trade=f"T-{token}", fee_token=token)
                for token, amount in zip(tokens, ("0.4", "0.6"))])

    async def test_the_known_part_of_the_fee_of_one_fill_is_counted(self):
        """One fill can be charged in two assets, and only one of them has a rate."""
        known, unavailable = TokenAmount("USDT", Decimal("0.04")), TokenAmount("SOL", Decimal("0.5"))
        for name, fee in (
            ("known first", dict(flat_fees=[known, unavailable])),
            ("known last", dict(flat_fees=[unavailable, known])),
            ("a percentage", dict(flat_fees=[unavailable], percent=Decimal("0.0004"))),
        ):
            await self.assert_the_known_fee_is_counted(name, dict(amount=Decimal("1"), **fee))

    async def assert_the_known_fee_is_counted(self, name, *fills):
        """0.04 USDT is known of the fees of this order. The rest has no rate."""
        with self.subTest(name):
            self.connect(ExchangePyBase)
            before = self.performance()
            executor = self.an_orchestrated_executor(id=name)
            await self.poll(executor)
            self.track("OID-BUY-1")

            with self.a_rate(None):
                for fill in fills:
                    self.fill("OID-BUY-1", **fill)
                self.assert_one_more_known_fee(before)
                await self.update("OID-BUY-1", OrderState.FILLED)
                self.assert_one_more_known_fee(before)

            self.assertIsNone(executor.get_custom_info()["cum_fees_quote"])
            self.assertEqual(Decimal("0.04"), executor.executor_info.cum_fees_quote)
            held_order = executor.get_custom_info()["held_position_orders"][0]
            self.assertNotIn("cumulative_fee_paid_quote", held_order)
            self.assertEqual(0.04, held_order["known_fee_paid_quote"])
            await self.restart()
            self.assert_one_more_known_fee(before)

    async def test_a_fee_is_converted_at_the_rate_of_its_fill(self):
        """The recorder does so too. It makes no difference whether a report was made before the end."""
        for rate_at_the_fill, fee in (("1", Decimal("0.04")), (None, None)):
            for with_a_report in (False, True):
                name = f"rate {rate_at_the_fill}, report {with_a_report}"
                with self.subTest(name):
                    self.connect(ExchangePyBase)
                    executor = self.an_orchestrated_executor(id=name)
                    await self.poll(executor)
                    self.track("OID-BUY-1")
                    with self.a_rate(rate_at_the_fill):
                        self.fill("OID-BUY-1", Decimal("1"), fee_token="SOL")
                    with self.a_rate("5"):
                        if with_a_report:
                            self.performance()
                    with self.a_rate("1"):
                        await self.update("OID-BUY-1", OrderState.FILLED)
                        info = executor.executor_info

                    self.assertEqual(fee, info.custom_info["cum_fees_quote"])
                    self.assertEqual(fee or Decimal("0"), info.cum_fees_quote)
                    held_order = info.custom_info["held_position_orders"][0]
                    for asset in ("base", "quote"):
                        self.assertEqual(
                            None if fee is None else float(fee), held_order.get(f"cumulative_fee_paid_{asset}"))
                    await self.restart()

    def assert_one_more_known_fee(self, before):
        self.assert_counted(
            volume=before.volume_traded + 100,
            fees=before.cum_fees_quote + Decimal("0.04"),
            profit=before.global_pnl_quote - Decimal("0.04"))

    async def test_a_charge_of_zero_needs_no_rate(self):
        """The recorder stores the fee of such a fill as known, and so does the executor."""
        executor = self.an_orchestrated_executor()
        await self.poll(executor)
        self.track("OID-BUY-1")
        with patch.object(TradeFeeBase, "_get_exchange_rate", side_effect=ValueError("no rate")):
            self.fill("OID-BUY-1", Decimal("1"), flat_fees=[
                TokenAmount("USDT", Decimal("0.04")), TokenAmount("SOL", Decimal("0"))])
            self.assertEqual(Decimal("0.04"), executor.get_custom_info()["cum_fees_quote"])
            await self.update("OID-BUY-1", OrderState.FILLED)

            self.assertEqual(Decimal("0.04"), executor.get_custom_info()["cum_fees_quote"])
        self.assertEqual(0.04, executor._held_position_orders[0]["cumulative_fee_paid_quote"])

    async def test_a_rate_of_zero_is_no_rate(self):
        """The recorder stores the fee of such a fill as unavailable, and so does the executor."""
        executor = self.an_orchestrated_executor()
        await self.poll(executor)
        self.track("OID-BUY-1")
        with patch("hummingbot.connector.markets_recorder.RateOracle.get_instance") as rate_oracle:
            rate_oracle.return_value.get_pair_rate.return_value = Decimal("0")
            self.fill("OID-BUY-1", Decimal("1"), fee_token="SOL")

            self.assertIsNone(executor.get_custom_info()["cum_fees_quote"])

    def test_custom_info_names_each_key_once(self):
        """Python keeps the last of two equal keys and says nothing, so this reads the source."""
        source = ast.parse(textwrap.dedent(inspect.getsource(OrderExecutor.get_custom_info)))
        keys = [key.value for node in ast.walk(source) if isinstance(node, ast.Dict) for key in node.keys]

        self.assertIn("side", keys)
        self.assertEqual(sorted(set(keys)), sorted(keys))
