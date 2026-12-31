"""An order executor with single_order sends one order as it is, or none. Rule R1 of docs/range_ladder_design.md.

Most tests have a real order tracker, and say themselves what the exchange has answered, see
ExecutorOnAConnectorTestCase. The last ones have the real connectors: each of them has to refuse an order that its own
rounding would change.
"""
import asyncio
import unittest
from decimal import Decimal
from test.hummingbot.connector.exchange.crypto_com.crypto_com_dialect import CryptoComDialect, CryptoComOrdersTestCase
from test.hummingbot.connector.exchange.nonkyc.test_nonkyc_fill_recovery import PAIR as NONKYC_PAIR
from test.hummingbot.connector.exchange.nonkyc.test_nonkyc_unknown_orders import _UnknownOrdersTestCase
from test.hummingbot.connector.exchange.robinhood.robinhood_dialect import RobinhoodOrdersTestCase
from test.hummingbot.connector.exchange.webull.test_webull_orders import PLACE as WEBULL_PLACE
from test.hummingbot.connector.exchange.webull.test_webull_orders import WebullOrdersTestCase
from test.hummingbot.strategy_v2.executors.order_executor.test_terminal_exposure import (
    MANY_POLLS,
    ExecutorOnAConnectorTestCase,
    a_config,
)
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from hummingbot.connector.connector_base import ConnectorBase
from hummingbot.connector.exchange.foxbit.foxbit_exchange import FoxbitExchange
from hummingbot.connector.exchange_py_base import ExchangePyBase
from hummingbot.connector.gateway.gateway import Gateway
from hummingbot.connector.markets_recorder import MarketsRecorder
from hummingbot.connector.perpetual_derivative_py_base import PerpetualDerivativePyBase
from hummingbot.connector.utilities.polled_exchange import polled_constants
from hummingbot.connector.utilities.polled_exchange.polled_constants import UNKNOWN_EXCHANGE_ORDER_ID
from hummingbot.core.data_type.common import OrderType, PositionAction, TradeType
from hummingbot.core.data_type.in_flight_order import OrderState
from hummingbot.core.data_type.trade_fee import TokenAmount, TradeFeeBase
from hummingbot.core.event.event_forwarder import EventForwarder
from hummingbot.core.event.events import MarketEvent
from hummingbot.strategy.strategy_v2_base import StrategyV2Base
from hummingbot.strategy_v2.controllers.controller_base import ControllerBase
from hummingbot.strategy_v2.executors.executor_orchestrator import ExecutorOrchestrator, PositionHold
from hummingbot.strategy_v2.executors.order_executor.data_types import ExecutionStrategy, LimitChaserConfig
from hummingbot.strategy_v2.executors.order_executor.order_executor import OrderExecutor
from hummingbot.strategy_v2.models.base import RunnableStatus
from hummingbot.strategy_v2.models.executor_actions import CreateExecutorAction
from hummingbot.strategy_v2.models.executors import CloseType

ORDER_ID = "OID-BUY-1"


def a_single_order_config(**changes):
    return a_config(**{
        "execution_strategy": ExecutionStrategy.LIMIT, "price": Decimal("100"), "single_order": True, **changes})


class TestTheConfiguration(unittest.TestCase):
    def test_it_is_off_unless_somebody_asks_for_it(self):
        self.assertIs(False, a_config().single_order)

    def test_it_takes_a_fixed_price_on_a_spot_market(self):
        for strategy in (ExecutionStrategy.LIMIT, ExecutionStrategy.LIMIT_MAKER):
            self.assertTrue(a_single_order_config(execution_strategy=strategy).single_order)

    def test_it_takes_nothing_else(self):
        chaser = LimitChaserConfig(distance=Decimal("0.01"), refresh_threshold=Decimal("0.01"))
        for text, changes in (
                ("fixed price", {"execution_strategy": ExecutionStrategy.MARKET}),
                ("fixed price", {"execution_strategy": ExecutionStrategy.LIMIT_CHASER, "chaser_config": chaser}),
                ("spot only", {"connector_name": "binance_perpetual"}),
                ("price is required", {"price": None})):
            with self.subTest(changes=changes):
                with self.assertRaisesRegex(ValueError, text):
                    a_single_order_config(**changes)


class SingleOrderTestCase(ExecutorOnAConnectorTestCase):
    def setUp(self):
        super().setUp()
        self.controller = self.strategy.controllers["main"]
        self.controller.may_send_order.return_value = True

    def a_single_order_executor(self, **changes) -> OrderExecutor:
        """Running and listening; the test polls it in place of the control loop."""
        executor = OrderExecutor(self.strategy, a_single_order_config(**changes), update_interval=0, max_retries=2)
        executor._status = RunnableStatus.RUNNING
        executor.register_events()
        return executor

    async def with_an_open_order(self, filled=None) -> OrderExecutor:
        executor = self.a_single_order_executor()
        await self.poll(executor)
        self.track(ORDER_ID)
        await self.update(ORDER_ID, OrderState.OPEN)
        if filled is not None:
            self.fill(ORDER_ID, Decimal(filled))
        return executor

    def assert_kept(self, executor, status=RunnableStatus.RUNNING):
        """It has not ended, says so, and has asked for one order."""
        self.assertEqual((status, None), (executor.status, executor.close_type))
        info = executor.executor_info.custom_info
        self.assertEqual((ORDER_ID, None, True), (info["order_id"], info["order_end"], info["order_was_sent"]))
        self.assertEqual({ORDER_ID: Decimal("1")}, self.placed)

    async def assert_ended(self, executor, end, close_type, held=None, order_id=ORDER_ID, was_sent=True):
        """It has ended like this, with this amount held or with nothing, and no later poll changes that."""
        for _ in range(2):
            self.assertEqual((RunnableStatus.TERMINATED, close_type), (executor.status, executor.close_type))
            self.assertEqual([] if held is None else [(ORDER_ID, held)], self.held(executor))
            info = executor.executor_info.custom_info
            self.assertEqual(
                (order_id, end, was_sent), (info["order_id"], info["order_end"], info["order_was_sent"]))
            self.assertEqual([] if order_id is None else [order_id], list(self.placed))
            self.assertEqual(0, executor._current_retries)
            await self.poll(executor, 3)


class TestTheOneOrder(SingleOrderTestCase):
    async def test_it_has_the_price_and_the_amount_of_the_configuration(self):
        """Also as a maker order at a price that would cross: nobody moves it, and no price is asked for."""
        for strategy, order_type in (
                (ExecutionStrategy.LIMIT, OrderType.LIMIT), (ExecutionStrategy.LIMIT_MAKER, OrderType.LIMIT_MAKER)):
            with self.subTest(strategy.name):
                self.connect(ExchangePyBase)
                self.connector.budget_checker.adjust_candidates.side_effect = lambda candidates: candidates
                self.strategy.buy.reset_mock()
                executor = self.a_single_order_executor(
                    execution_strategy=strategy, price=Decimal("120.123"), amount=Decimal("1.00001"))

                await executor.on_start()
                await self.poll(executor, MANY_POLLS)

                self.strategy.buy.assert_called_once_with(
                    "binance", "ETH-USDT", Decimal("1.00001"), order_type, Decimal("120.123"), PositionAction.OPEN)
                self.assertEqual(ORDER_ID, executor.get_custom_info()["order_id"])
                self.connector.get_price_by_type.assert_not_called()

    async def test_a_sale_has_them_too(self):
        self.strategy.sell.side_effect = self._buy
        executor = self.a_single_order_executor(
            side=TradeType.SELL, execution_strategy=ExecutionStrategy.LIMIT_MAKER, price=Decimal("80"))

        await self.poll(executor, MANY_POLLS)

        self.strategy.sell.assert_called_once_with(
            "binance", "ETH-USDT", Decimal("1"), OrderType.LIMIT_MAKER, Decimal("80"), PositionAction.OPEN)
        self.strategy.buy.assert_not_called()
        self.assert_kept(executor)

    async def test_the_attempt_is_noted_before_the_call(self):
        noted = []
        self.on_placed = lambda _: noted.append(executor.get_custom_info()["order_was_sent"])
        executor = self.a_single_order_executor()
        self.assertFalse(executor.get_custom_info()["order_was_sent"])

        await self.poll(executor)

        self.assertEqual([True], noted)

    async def test_a_strategy_that_raises_is_not_asked_again(self):
        self.strategy.buy.side_effect = ValueError("no such market")
        executor = self.a_single_order_executor()

        with patch.object(executor.logger(), "error") as error:
            await self.poll(executor, MANY_POLLS)

        error.assert_called_once_with(
            f"Executor {executor.config.id} received no order ID from the strategy (ValueError).")
        self.strategy.buy.assert_called_once()
        await self.assert_ended(executor, "refused", CloseType.FAILED, order_id=None)

    async def test_the_real_control_loop_places_no_second_one(self):
        def refuse(order_id):
            self.track(order_id)
            self.answers.append(asyncio.ensure_future(self.update(order_id, OrderState.FAILED)))

        self.on_placed = refuse
        executor = OrderExecutor(self.strategy, a_single_order_config(), update_interval=0)

        await self.run_control_loop(executor)

        await self.assert_ended(executor, "refused", CloseType.FAILED)

    async def test_without_enough_money_it_is_not_sent(self):
        self.connector.budget_checker.adjust_candidates.return_value = [SimpleNamespace(amount=Decimal("0"))]
        executor = self.a_single_order_executor()

        with patch.object(executor.logger(), "error"):
            await executor.on_start()

        await self.assert_ended(
            executor, "not_sent", CloseType.INSUFFICIENT_BALANCE, order_id=None, was_sent=False)

    async def test_a_smaller_nonzero_budget_at_start_cannot_resize_the_order(self):
        self.connector.budget_checker.adjust_candidates.return_value = [SimpleNamespace(amount=Decimal("0.5"))]
        executor = self.a_single_order_executor()

        await executor.on_start()
        await self.poll(executor)

        self.assertEqual(Decimal("1"), executor.config.amount)
        self.controller.may_send_order.assert_not_called()
        self.strategy.buy.assert_not_called()
        await self.assert_ended(
            executor, "not_sent", CloseType.INSUFFICIENT_BALANCE, order_id=None, was_sent=False)

    async def test_an_executor_that_cannot_start_sends_nothing(self):
        executor = OrderExecutor(self.strategy, a_single_order_config(), update_interval=0)
        executor.validate_sufficient_balance = AsyncMock(side_effect=RuntimeError("no fee schema"))

        with patch.object(executor.logger(), "error") as error:
            executor.start()
            for _ in range(10):
                await asyncio.sleep(0)

        error.assert_called_once_with(
            f"Executor {executor.config.id} failed to start (RuntimeError). No order was sent.")
        await self.assert_ended(executor, "not_sent", CloseType.FAILED, order_id=None, was_sent=False)

    async def test_any_other_executor_that_cannot_start_ends_as_before(self):
        executor = self.a_single_order_executor(single_order=False)
        executor.validate_sufficient_balance = AsyncMock(side_effect=RuntimeError("no fee schema"))

        with self.assertRaisesRegex(RuntimeError, "no fee schema"):  # the control loop deals with it
            await executor.on_start()

        self.assertEqual(RunnableStatus.RUNNING, executor.status)

    async def test_a_connector_that_cannot_promise_it_gets_no_order(self):
        """A swap has no fixed price, and the name of a Gateway connector does not always tell that it is one."""
        self.connect(Gateway)
        executor = self.a_single_order_executor()

        with patch.object(executor.logger(), "error") as error:
            await self.poll(executor)

        error.assert_called_once()
        self.connector.place_order.assert_not_called()
        self.controller.may_send_order.assert_not_called()
        await self.assert_ended(executor, "not_sent", CloseType.FAILED, order_id=None, was_sent=False)

    async def test_unsupported_connectors_are_refused_even_under_a_spot_name(self):
        for connector_class in (ConnectorBase, PerpetualDerivativePyBase, FoxbitExchange):
            with self.subTest(connector=connector_class.__name__):
                self.connect(connector_class)
                executor = self.a_single_order_executor()

                await self.poll(executor)

                self.controller.may_send_order.assert_not_called()
                self.strategy.buy.assert_not_called()
                self.strategy.sell.assert_not_called()
                await self.assert_ended(executor, "not_sent", CloseType.FAILED, order_id=None, was_sent=False)


class TestTheLastLook(SingleOrderTestCase):
    async def test_begin_stop_during_a_positive_last_look_prevents_placement(self):
        executor = self.a_single_order_executor()
        self.strategy.listen_to_executor_actions_task = None
        self.strategy.executor_orchestrator = SimpleNamespace(active_executors={"main": [executor]})

        def begin_stop(config):
            StrategyV2Base.begin_stop(self.strategy)
            return True

        self.controller.may_send_order.side_effect = begin_stop
        await self.poll(executor)

        self.assertTrue(executor.is_paused)
        self.controller.may_send_order.assert_called_once_with(executor.config)
        self.strategy.buy.assert_not_called()
        await self.assert_ended(executor, "not_sent", CloseType.EARLY_STOP, order_id=None, was_sent=False)

    async def test_a_stop_during_the_last_look_prevents_placement(self):
        executor = self.a_single_order_executor()

        def stop(config):
            executor.early_stop()
            return True

        self.controller.may_send_order.side_effect = stop
        await self.poll(executor)
        executor.place_open_order()

        self.controller.may_send_order.assert_called_once_with(executor.config)
        await self.assert_ended(executor, "stopped", CloseType.EARLY_STOP, order_id=None, was_sent=False)

    async def test_a_yes_sends_the_order(self):
        executor = self.a_single_order_executor()

        await self.poll(executor, MANY_POLLS)

        self.controller.may_send_order.assert_called_once_with(executor.config)
        self.assert_kept(executor)

    async def test_a_no_or_an_error_ends_the_executor_as_not_sent(self):
        for answer in (False, None, RuntimeError("no prices")):
            with self.subTest(answer=answer):
                self.connect(ExchangePyBase)
                self.controller.may_send_order.reset_mock()
                self.controller.may_send_order.side_effect = [answer]
                executor = self.a_single_order_executor()

                with patch.object(executor.logger(), "error") as error:
                    await self.poll(executor, MANY_POLLS)

                if isinstance(answer, Exception):
                    error.assert_called_once_with(
                        f"Executor {executor.config.id} could not confirm the order with its controller "
                        f"({type(answer).__name__}).")
                else:
                    error.assert_not_called()
                self.controller.may_send_order.assert_called_once_with(executor.config)
                await self.assert_ended(
                    executor, "not_sent", CloseType.EARLY_STOP, order_id=None, was_sent=False)
                self.assertFalse(executor.awaits_late_fills)

    async def test_only_the_controller_of_the_executor_is_asked(self):
        second = self.strategy.controllers["second"] = MagicMock()
        second.may_send_order.return_value = False
        executor = self.a_single_order_executor(controller_id="second")

        await self.poll(executor)

        self.controller.may_send_order.assert_not_called()
        second.may_send_order.assert_called_once_with(executor.config)
        await self.assert_ended(executor, "not_sent", CloseType.EARLY_STOP, order_id=None, was_sent=False)

    async def test_without_a_controller_nobody_is_asked(self):
        self.strategy.controllers = {}
        executor = self.a_single_order_executor()

        await self.poll(executor)

        self.assert_kept(executor)

    async def test_a_strategy_that_knows_no_controllers_sends_the_order(self):
        del self.strategy.controllers
        executor = self.a_single_order_executor()

        await self.poll(executor)

        self.assert_kept(executor)

    def test_a_controller_that_does_not_look_says_yes(self):
        self.assertIs(True, ControllerBase.may_send_order(MagicMock(), a_single_order_config()))


class TestEachEnd(SingleOrderTestCase):
    async def test_a_missed_creation_and_cancel_are_recovered_from_the_tracker(self):
        executor = self.a_single_order_executor()
        await self.poll(executor)
        order = self.track(ORDER_ID)
        executor.unregister_events()
        await self.update(ORDER_ID, OrderState.OPEN)
        await self.update(ORDER_ID, OrderState.CANCELED)
        self.assertIsNone(executor._order.order)
        executor.register_events()

        await self.poll(executor)

        self.assertIs(order, executor._order.order)
        await self.assert_ended(executor, "cancelled", CloseType.EARLY_STOP)

    async def test_a_fill(self):
        executor = await self.with_an_open_order(filled="1")

        await self.update(ORDER_ID, OrderState.FILLED)

        await self.assert_ended(executor, "filled", CloseType.POSITION_HOLD, held="1")
        self.assertEqual([], StrategyV2Base._orders_left_open(executor))

    async def test_a_fill_without_a_known_trade(self):
        """The exchange calls the order filled, and reports its trade only later."""
        executor = await self.with_an_open_order()

        with patch.object(self.tracker, "TRADE_FILLS_WAIT_TIMEOUT", 0.01):
            await self.update(ORDER_ID, OrderState.FILLED)
        await self.assert_ended(executor, "filled", CloseType.POSITION_HOLD, held="0")
        self.assertIsNone(executor.get_custom_info()["native_fees"])

        self.fill(ORDER_ID, Decimal("1"))
        await self.assert_ended(executor, "filled", CloseType.POSITION_HOLD, held="1")
        self.assertEqual({"USDT": "0.04"}, executor.get_custom_info()["native_fees"])

    async def test_a_cancel_and_a_refusal(self):
        for state, end, close_type in (
                (OrderState.CANCELED, "cancelled", CloseType.EARLY_STOP),
                (OrderState.FAILED, "refused", CloseType.FAILED)):
            for filled in (None, "0.4"):
                with self.subTest(end, filled=filled):
                    self.connect(ExchangePyBase)
                    executor = await self.with_an_open_order(filled=filled)

                    await self.update(ORDER_ID, state)

                    await self.assert_ended(
                        executor, end, close_type if filled is None else CloseType.POSITION_HOLD, held=filled)
                    self.assertEqual([], StrategyV2Base._orders_left_open(executor))

    async def test_a_refusal_before_the_order_was_confirmed(self):
        executor = self.a_single_order_executor()
        await self.poll(executor)
        self.track(ORDER_ID)

        await self.update(ORDER_ID, OrderState.FAILED)

        await self.assert_ended(executor, "refused", CloseType.FAILED)

    async def test_an_order_that_the_tracker_has_dropped(self):
        ways_to_drop_it = {
            "not found once more": lambda: self.tracker.process_order_not_found(ORDER_ID),
            "cancelled": lambda: self.update(ORDER_ID, OrderState.CANCELED),
            "failed": lambda: self.update(ORDER_ID, OrderState.FAILED),
        }
        for name, drop in ways_to_drop_it.items():
            for filled, close_type in ((None, CloseType.FAILED), ("0.4", CloseType.POSITION_HOLD)):
                with self.subTest(name, filled=filled):
                    self.connect(ExchangePyBase)
                    executor = await self.with_an_open_order(filled=filled)
                    await self.lose(ORDER_ID)
                    await self.poll(executor, MANY_POLLS)
                    self.assert_kept(executor)

                    await drop()
                    await self.poll(executor)

                    await self.assert_ended(executor, "dropped", close_type, held=filled)

    async def test_with_false_everything_is_as_before(self):
        """The refused order is replaced, nobody is asked, and the report has no new names."""
        executor = self.a_single_order_executor(single_order=False)
        await self.poll(executor)
        self.track(ORDER_ID)
        await self.update(ORDER_ID, OrderState.FAILED)
        await self.poll(executor)

        self.assertEqual([ORDER_ID, "OID-BUY-2"], list(self.placed))
        self.assertEqual(1, executor._current_retries)
        self.assertEqual(set(), {"order_end", "order_was_sent"} & set(executor.get_custom_info()))
        self.controller.may_send_order.assert_not_called()


class TestNativeFees(SingleOrderTestCase):
    async def test_live_and_held_fills_keep_signed_amounts_in_their_own_tokens(self):
        executor = await self.with_an_open_order()
        self.assertIsNone(executor.get_custom_info()["native_fees"])
        with patch.object(TradeFeeBase, "_get_exchange_rate", side_effect=ValueError("no rate")):
            self.fill(ORDER_ID, Decimal("0.2"), flat_fees=[
                TokenAmount("USDT", Decimal("0")), TokenAmount("ETH", Decimal("0.003")),
                TokenAmount("SOL", Decimal("0.12"))])
            first = executor.get_custom_info()
            self.assertIsNone(first["cum_fees_quote"])
            self.assertEqual({"USDT": "0", "ETH": "0.003", "SOL": "0.12"}, first["native_fees"])
            self.fill(ORDER_ID, Decimal("0.3"), trade="second", flat_fees=[
                TokenAmount("ETH", Decimal("-0.005")), TokenAmount("SOL", Decimal("-0.04"))])
            expected = {"USDT": "0", "ETH": "-0.002", "SOL": "0.08"}
            self.assertEqual(expected, executor.get_custom_info()["native_fees"])
            await self.update(ORDER_ID, OrderState.CANCELED)
        self.assertEqual(CloseType.POSITION_HOLD, executor.close_type)
        self.assertEqual(expected, executor.executor_info.custom_info["native_fees"])
        # Only the serialized order remains. It must give the same totals without a conversion.
        executor._order.order = None
        self.assertEqual(expected, executor.get_custom_info()["native_fees"])
        self.assertEqual("0.003", first["native_fees"]["ETH"])

    async def test_a_refusal_without_fills_has_no_fee_and_a_late_fill_counts_once(self):
        executor = await self.with_an_open_order()
        await self.update(ORDER_ID, OrderState.FAILED)
        self.assertIsNone(executor.get_custom_info()["native_fees"])
        for _ in range(2):
            self.fill_from_history(ORDER_ID, Decimal("0.4"))
            self.assertEqual({"USDT": "0.04"}, executor.get_custom_info()["native_fees"])

    async def test_a_reported_zero_is_known_before_and_after_the_end(self):
        executor = await self.with_an_open_order()
        self.fill(ORDER_ID, Decimal("1"), flat_fees=[TokenAmount("USDT", Decimal("0"))])
        self.assertEqual({"USDT": "0"}, executor.get_custom_info()["native_fees"])
        await self.update(ORDER_ID, OrderState.FILLED)
        self.assertEqual({"USDT": "0"}, executor.get_custom_info()["native_fees"])


class TestLateFills(SingleOrderTestCase):
    async def test_fill_reported_after_the_tracker_drops_the_order(self):
        executor = await self.with_an_open_order(filled="0.4")
        await self.lose(ORDER_ID)
        await self.tracker.process_order_not_found(ORDER_ID)
        await self.poll(executor)
        await self.assert_ended(executor, "dropped", CloseType.POSITION_HOLD, held="0.4")

        for _ in range(2):
            self.fill_from_history(ORDER_ID, Decimal("0.2"), trade="LATE")

        await self.assert_ended(executor, "dropped", CloseType.POSITION_HOLD, held="0.6")
        self.assertEqual(Decimal("0.6"), executor.executed_amount_base)

    async def test_a_late_fill_is_held_once_after_each_end(self):
        def force_the_stop(executor):
            executor.force_stop_with_position_hold()

        for end, finish in (
                ("cancelled", lambda _: self.update(ORDER_ID, OrderState.CANCELED)),
                ("refused", lambda _: self.update(ORDER_ID, OrderState.FAILED)),
                ("stopped", force_the_stop)):
            for filled, total in ((None, "0.2"), ("0.4", "0.6")):
                with self.subTest(end, filled=filled):
                    self.connect(ExchangePyBase)
                    executor = await self.with_an_open_order(filled=filled)
                    position = PositionHold("binance", "ETH-USDT", TradeType.BUY)
                    finishing = finish(executor)
                    if finishing is not None:
                        await finishing
                    position.add_orders_from_executor(executor.executor_info)
                    self.assertTrue(executor.awaits_late_fills)

                    for _ in range(2):
                        self.fill(ORDER_ID, Decimal("0.2"), trade="LATE")

                    await self.assert_ended(executor, end, CloseType.POSITION_HOLD, held=total)
                    for _ in range(2):
                        position.add_orders_from_executor(executor.executor_info)
                    self.assertEqual(Decimal(total), position.net_amount_base)
                    self.assertEqual(Decimal(total) * 100, position.volume_traded_quote)

                    self.strategy.current_timestamp += OrderExecutor._LATE_FILL_WAIT_S
                    self.assertFalse(executor.awaits_late_fills)

    async def test_a_late_fill_that_only_an_event_reports(self):
        """The tracker has forgotten the order. The executor still knows its id."""
        executor = await self.with_an_open_order()
        await self.update(ORDER_ID, OrderState.CANCELED)
        self.tracker._cached_orders.clear()

        for _ in range(2):
            self.fill_from_history(ORDER_ID, Decimal("0.4"))

        await self.assert_ended(executor, "cancelled", CloseType.POSITION_HOLD, held="0.4")


class TestAnUnknownOutcome(SingleOrderTestCase):
    async def test_a_small_remainder_does_not_prove_an_end(self):
        # The tracker can issue a completion event for a nearly filled order in either state.
        for lost in (False, True):
            with self.subTest(lost=lost):
                self.connect(ExchangePyBase)
                executor = await self.with_an_open_order(filled="0.9999999999")
                if lost:
                    await self.lose(ORDER_ID)
                else:
                    await self.update(ORDER_ID, OrderState.PENDING_APPROVAL)
                await self.poll(executor, MANY_POLLS)
                self.assert_kept(executor)
                executor.early_stop()
                await self.poll(executor)
                self.assert_kept(executor, RunnableStatus.SHUTTING_DOWN)
                self.assertEqual([ORDER_ID], [o["order_id"] for o in StrategyV2Base._orders_left_open(executor)])
                if lost:
                    await self.tracker.process_order_not_found(ORDER_ID)
                    await self.poll(executor)
                    await self.assert_ended(executor, "dropped", CloseType.POSITION_HOLD, held="0.9999999999")

    async def test_it_is_no_end(self):
        async def nothing_was_heard():
            pass

        async def in_an_unknown_state():
            self.track(ORDER_ID)
            await self.update(ORDER_ID, OrderState.OPEN)
            await self.update(ORDER_ID, OrderState.PENDING_APPROVAL)

        async def lost():
            self.track(ORDER_ID)
            await self.update(ORDER_ID, OrderState.OPEN)
            await self.lose(ORDER_ID)

        for become in (nothing_was_heard, in_an_unknown_state, lost):
            with self.subTest(become.__name__):
                self.connect(ExchangePyBase)
                executor = self.a_single_order_executor()
                await self.poll(executor)
                await become()

                with patch.object(executor.logger(), "warning") as warning:
                    await self.poll(executor, MANY_POLLS)
                self.assert_kept(executor)
                self.assertIn(ORDER_ID, warning.call_args.args[0])

                # Not even for a stop.
                executor.early_stop()
                await self.poll(executor, MANY_POLLS)
                self.assert_kept(executor, RunnableStatus.SHUTTING_DOWN)

    async def test_an_order_that_turns_up_later_ends_like_any_other(self):
        executor = self.a_single_order_executor()
        await self.poll(executor, MANY_POLLS)

        self.track(ORDER_ID)
        await self.update(ORDER_ID, OrderState.OPEN)
        self.fill(ORDER_ID, Decimal("1"))
        await self.update(ORDER_ID, OrderState.FILLED)

        await self.assert_ended(executor, "filled", CloseType.POSITION_HOLD, held="1")


class TestAStopAtEachMoment(SingleOrderTestCase):
    async def test_before_the_order(self):
        executor = self.a_single_order_executor()

        executor.early_stop()
        await self.poll(executor)

        self.controller.may_send_order.assert_not_called()
        await self.assert_ended(executor, "stopped", CloseType.EARLY_STOP, order_id=None, was_sent=False)

    async def test_before_the_order_is_confirmed(self):
        executor = self.a_single_order_executor()
        await self.poll(executor)
        executor.early_stop()
        await self.poll(executor, MANY_POLLS)
        self.strategy.cancel.assert_not_called()
        self.assert_kept(executor, RunnableStatus.SHUTTING_DOWN)

        self.track(ORDER_ID)
        await self.update(ORDER_ID, OrderState.OPEN)
        await self.poll(executor)
        self.strategy.cancel.assert_called_once_with(
            connector_name="binance", trading_pair="ETH-USDT", order_id=ORDER_ID)
        self.assert_kept(executor, RunnableStatus.SHUTTING_DOWN)

        await self.update(ORDER_ID, OrderState.CANCELED)
        await self.assert_ended(executor, "cancelled", CloseType.EARLY_STOP)

    async def test_while_the_order_is_open(self):
        for filled, state, end, close_type, held in (
                (None, OrderState.CANCELED, "cancelled", CloseType.EARLY_STOP, None),
                ("0.4", OrderState.CANCELED, "cancelled", CloseType.POSITION_HOLD, "0.4"),
                (None, OrderState.FAILED, "refused", CloseType.FAILED, None),
                ("1", OrderState.FILLED, "filled", CloseType.POSITION_HOLD, "1")):
            with self.subTest(state.name, filled=filled):
                self.connect(ExchangePyBase)
                executor = await self.with_an_open_order()
                executor.early_stop()
                await self.poll(executor)
                self.assert_kept(executor, RunnableStatus.SHUTTING_DOWN)

                if filled is not None:
                    self.fill(ORDER_ID, Decimal(filled))
                await self.update(ORDER_ID, state)

                await self.assert_ended(executor, end, close_type, held=held)

    async def test_while_the_order_is_lost(self):
        executor = await self.with_an_open_order()
        await self.lose(ORDER_ID)
        executor.early_stop()
        await self.poll(executor, MANY_POLLS)
        self.assert_kept(executor, RunnableStatus.SHUTTING_DOWN)

        await self.tracker.process_order_not_found(ORDER_ID)
        await self.poll(executor)

        await self.assert_ended(executor, "dropped", CloseType.FAILED)

    async def test_after_the_end(self):
        executor = await self.with_an_open_order()
        await self.update(ORDER_ID, OrderState.FAILED)

        executor.early_stop()

        await self.assert_ended(executor, "refused", CloseType.FAILED)

    async def test_a_forced_stop_before_the_order(self):
        executor = self.a_single_order_executor()

        executor.force_stop_with_position_hold()

        await self.assert_ended(executor, "stopped", CloseType.FAILED, order_id=None, was_sent=False)

    async def test_a_forced_stop_with_an_order_that_nobody_has_confirmed(self):
        executor = self.a_single_order_executor()
        await self.poll(executor)

        executor.force_stop_with_position_hold()

        await self.assert_ended(executor, "stopped", CloseType.FAILED)
        self.assertEqual([ORDER_ID], [order["order_id"] for order in StrategyV2Base._orders_left_open(executor)])

    async def test_a_forced_stop_holds_what_has_filled(self):
        for error in (None, RuntimeError("the markets are gone")):
            with self.subTest(error=error):
                self.connect(ExchangePyBase)
                self.strategy.cancel.reset_mock()
                self.strategy.cancel.side_effect = error
                executor = await self.with_an_open_order(filled="0.4")

                with patch.object(executor.logger(), "error"):
                    executor.force_stop_with_position_hold()

                self.strategy.cancel.assert_called_once()
                await self.assert_ended(executor, "stopped", CloseType.POSITION_HOLD, held="0.4")
                self.assertEqual(
                    [ORDER_ID], [order["order_id"] for order in StrategyV2Base._orders_left_open(executor)])


class TestThePreflight(SingleOrderTestCase):
    """The purse has 100 USDT, so at a price of 100 it pays for an amount of 1."""

    def setUp(self):
        super().setUp()
        recorder = MagicMock(spec=MarketsRecorder)
        recorder.get_all_executors.return_value = []
        recorder.get_all_positions.return_value = []
        get_instance = patch.object(MarketsRecorder, "get_instance", return_value=recorder)
        get_instance.start()
        self.addCleanup(get_instance.stop)
        self.orchestrator = ExecutorOrchestrator(strategy=self.strategy)
        self.check = self.connector.budget_checker.adjust_candidate_and_lock_available_collateral
        self.check.side_effect = self.adjust

    @staticmethod
    def adjust(candidate, all_or_none):
        """What the real one does: an order that is too large gets the size that fits, or none."""
        if candidate.amount > 1:
            candidate.amount = Decimal("0") if all_or_none else Decimal("1")
        return candidate

    def preflight(self, **changes):
        action = CreateExecutorAction(
            controller_id="main", executor_config=a_single_order_config(level_id="buy_100", **changes))
        config = action.executor_config
        return config, action, self.orchestrator._preflight_budget_check([action])

    def assert_dropped(self, action, reason):
        self.controller.on_budget_preflight_result.assert_called_once()
        told = self.controller.on_budget_preflight_result.call_args.kwargs
        self.assertIs(action, told["action"])
        self.assertEqual("buy_100", told["action"].executor_config.level_id)
        self.assertEqual(("dropped", reason), (told["result"], told["reason"]))

    def test_an_action_that_fits_is_taken_as_it_is(self):
        config, action, surviving = self.preflight()

        self.assertEqual([action], surviving)
        self.assertIs(config, action.executor_config)
        self.controller.on_budget_preflight_result.assert_not_called()

    def test_an_action_that_does_not_fit_is_dropped_and_the_controller_hears_of_it(self):
        config, action, surviving = self.preflight(amount=Decimal("1.5"))

        self.assertEqual([], surviving)
        self.assert_dropped(action, "insufficient_balance")
        self.assertIs(True, self.check.call_args.kwargs["all_or_none"])
        self.assertEqual(Decimal("0"), self.controller.on_budget_preflight_result.call_args.kwargs["adjusted_amount"])
        self.assertIs(config, action.executor_config)
        self.assertEqual(Decimal("1.5"), config.amount)

    def test_an_action_is_dropped_whatever_other_amount_the_check_proposes(self):
        """A budget checker of a connector can have an idea of its own of all or none."""
        def halve(candidate, all_or_none):
            candidate.amount /= 2
            return candidate

        self.check.side_effect = halve

        config, action, surviving = self.preflight()

        self.assertEqual([], surviving)
        self.assert_dropped(action, "insufficient_balance")
        self.assertIs(config, action.executor_config)
        self.assertEqual(Decimal("1"), config.amount)

    def test_an_action_that_cannot_be_checked_is_dropped_too(self):
        self.check.side_effect = RuntimeError("no fee schema")

        _, action, surviving = self.preflight()

        self.assertEqual([], surviving)
        self.assert_dropped(action, "preflight_error")

    def test_no_connector_to_check_the_action(self):
        self.strategy.connectors.clear()
        _, action, surviving = self.preflight()
        self.assertEqual([], surviving)
        self.assert_dropped(action, "preflight_error")

    def test_any_other_action_is_resized_as_before(self):
        _, action, surviving = self.preflight(amount=Decimal("1.5"), single_order=False)

        self.assertEqual([action], surviving)
        self.assertEqual(Decimal("1"), action.executor_config.amount)
        self.assertEqual("resized", self.controller.on_budget_preflight_result.call_args.kwargs["result"])


class StepsOfTheConnector:
    """
    For a test case with a real connector and a stand-in for its exchange. The order is for 1 at a price of 99. The
    steps change after the strategy was asked for it, and before the task of the connector has begun with it.
    """

    def make_executor(self, single_order=True, side=TradeType.BUY) -> OrderExecutor:
        connector = self.connector
        self.failures = []
        self.failure_listener = EventForwarder(self.failures.append)  # the connector alone would not keep it
        connector.add_listener(MarketEvent.OrderFailure, self.failure_listener)
        # Exercise the real strategy, including the Cython buy/sell calls and order tracking. No past runs to load.
        with patch.object(ExecutorOrchestrator, "_initialize_cached_performance"):
            strategy = StrategyV2Base({connector.name: connector})
        strategy.listen_to_executor_actions_task.cancel()  # the test supplies the executor itself
        self.addCleanup(strategy.remove_markets, [connector])
        strategy._set_current_timestamp(connector.current_timestamp)
        strategy.order_tracker._set_current_timestamp(connector.current_timestamp)
        config = a_single_order_config(
            connector_name=connector.name, trading_pair=self.PAIR, side=side,
            price=Decimal("99"), single_order=single_order)
        executor = OrderExecutor(strategy, config, update_interval=0)
        executor._status = RunnableStatus.RUNNING
        executor.register_events()
        self.addCleanup(executor.stop_awaiting_late_fills)
        return executor

    async def start_executor(self, single_order=True, price_step="0.01", amount_step="0.0001",
                             side=TradeType.BUY) -> OrderExecutor:
        connector = self.connector
        executor = self.make_executor(single_order, side)
        await executor.control_task()
        [queued] = executor._strategy.get_active_orders(connector.name)
        self.assertEqual(
            (executor._order.order_id, side == TradeType.BUY, Decimal("99"), Decimal("1")),
            (queued.client_order_id, queued.is_buy, queued.price, queued.quantity))
        self.assertNotIn(executor._order.order_id, connector.in_flight_orders)
        rule = connector._trading_rules[self.PAIR]
        rule.min_price_increment, rule.min_base_amount_increment = Decimal(price_step), Decimal(amount_step)
        return executor

    def orders_at_the_exchange(self):
        return [(order.price, order.amount) for order in self.stand_in.orders.values()]

    def placing_count(self):
        return len(self.stand_in.requests_for(self.PLACE))

    async def assert_dropped_as_missing(self, executor, order_id):
        await self.until(lambda: executor.is_closed)
        await executor.control_task()
        info = executor.get_custom_info()
        self.assertEqual(
            (CloseType.FAILED, order_id, "dropped", True),
            (executor.close_type, info["order_id"], info["order_end"], info["order_was_sent"]))
        self.assertEqual([order_id], [failure.order_id for failure in self.failures])
        self.assertNotIn(order_id, self.connector.in_flight_orders)
        self.assertNotIn(order_id, self.connector._order_tracker.lost_orders)

    async def assert_refused(self, executor) -> str:
        """It ends like after any other refusal, and nothing has left. Gives the text of the failure."""
        order_id = executor._order.order_id
        await self.until(lambda: executor.is_closed)
        info = executor.get_custom_info()
        self.assertEqual(
            (CloseType.FAILED, order_id, "refused", True),
            (executor.close_type, info["order_id"], info["order_end"], info["order_was_sent"]))
        self.assertEqual([], self.orders_at_the_exchange())
        self.assertEqual(0, self.placing_count())
        self.assertNotIn(order_id, self.connector.in_flight_orders)
        [failure] = self.failures
        self.assertEqual(order_id, failure.order_id)
        return failure.error_message

    async def test_an_order_that_fits_is_sent_as_it_is(self):
        executor = await self.start_executor()

        await self.until(lambda: executor._order.order is not None)

        self.assertEqual([(Decimal("99"), Decimal("1"))], self.orders_at_the_exchange())
        self.assertEqual(1, self.placing_count())
        self.assertEqual(RunnableStatus.RUNNING, executor.status)
        self.assertEqual([], self.failures)

    async def test_changed_price_step_refuses_the_order(self):
        executor = await self.start_executor(price_step="7")
        self.assertIn("may not be rounded", await self.assert_refused(executor))

    async def test_changed_amount_step_refuses_the_order(self):
        executor = await self.start_executor(amount_step="0.3")
        self.assertIn("may not be rounded", await self.assert_refused(executor))

    async def test_changed_price_step_refuses_a_sale(self):
        executor = await self.start_executor(side=TradeType.SELL, price_step="7")
        self.assertIn("may not be rounded", await self.assert_refused(executor))

    async def test_a_strategy_failure_after_queuing_cannot_leave_an_unowned_order(self):
        executor = self.make_executor()
        queued = []
        buy = executor._strategy.buy

        def fail_tracking(*args):
            queued.append(buy(*args))
            raise RuntimeError("Could not start strategy tracking")

        executor._strategy.buy = fail_tracking
        await executor.control_task()
        await self.until(lambda: bool(self.failures))
        await executor.control_task()

        self.assertEqual([self.failures[0].order_id], queued)
        self.assertEqual(0, self.placing_count())
        self.assertEqual("refused", executor.get_custom_info()["order_end"])
        self.assertNotIn(queued[0], self.connector.in_flight_orders)

    async def test_ordinary_order_queued_next_to_an_exact_order_can_still_round(self):
        executor = await self.start_executor(price_step="7")
        other_id = self.connector.buy(self.PAIR, Decimal("1"), OrderType.LIMIT, Decimal("99"))
        await self.until(lambda: executor.is_closed and other_id in self.connector.in_flight_orders
                         and self.connector.in_flight_orders[other_id].current_state == OrderState.OPEN)

        self.assertEqual([executor.get_custom_info()["order_id"]], [event.order_id for event in self.failures])
        self.assertEqual("refused", executor.get_custom_info()["order_end"])
        self.assertEqual([(Decimal("98"), Decimal("1"))], self.orders_at_the_exchange())
        self.assertEqual(1, self.placing_count())

    async def test_an_order_without_a_trading_rule_is_refused(self):
        """Otherwise nobody would hear of its end, and the executor would wait for it for ever."""
        executor = await self.start_executor()
        self.connector._trading_rules.clear()

        await self.assert_refused(executor)

    async def test_any_other_order_is_rounded_as_before(self):
        executor = await self.start_executor(single_order=False, price_step="7")

        await self.until(lambda: executor._order.order is not None)

        self.assertEqual([(Decimal("98"), Decimal("1"))], self.orders_at_the_exchange())
        self.assertEqual([], self.failures)


class PolledConnectorOrders(StepsOfTheConnector):
    async def test_a_sale_that_fits_reaches_the_exchange_once(self):
        executor = await self.start_executor(side=TradeType.SELL)
        await self.until(lambda: executor._order.order is not None)

        [order] = self.stand_in.orders.values()
        self.assertEqual(
            (executor.get_custom_info()["order_id"], "SELL", Decimal("99"), Decimal("1")),
            (order.client_order_id, order.side.upper(), order.price, order.amount))
        self.assertEqual(1, self.placing_count())
        self.assertEqual([], self.failures)

    async def test_lost_placing_answer_then_a_fill_before_the_first_read(self):
        self.stand_in.lose_next_answer(self.PLACE, is_closed=True)
        executor = await self.start_executor()
        order_id = executor.get_custom_info()["order_id"]
        await self.until(lambda: executor._order.order is not None)
        self.assertEqual(UNKNOWN_EXCHANGE_ORDER_ID, executor._order.order.exchange_order_id)
        for _ in range(MANY_POLLS):
            await executor.control_task()
        self.assertIsNone(executor.get_custom_info()["order_end"])
        self.assertEqual(RunnableStatus.RUNNING, executor.status)
        self.assertIn(order_id, self.connector.in_flight_orders)

        self.stand_in.fill(order_id, "1", "99", fee="0.1")
        await self.read()
        await self.until(lambda: executor.is_closed)
        info = executor.get_custom_info()
        self.assertEqual((order_id, "filled", True), (info["order_id"], info["order_end"], info["order_was_sent"]))
        self.assertEqual(CloseType.POSITION_HOLD, executor.close_type)
        [held] = info["held_position_orders"]
        self.assertEqual((order_id, Decimal("1")), (held["client_order_id"], Decimal(held["executed_amount_base"])))
        self.assertEqual(1, self.placing_count())


class TestTheStepsOfRobinhood(PolledConnectorOrders, RobinhoodOrdersTestCase):
    PAIR = "BTC-USD"


class PolledOrdersWithMissingRule(PolledConnectorOrders):
    async def test_three_misses_after_a_dropped_request_end_the_order_as_dropped(self):
        # Prove that a direct lookup works before asking about an order that never arrived.
        known_id = self.connector.buy(self.PAIR, Decimal("0.1"), OrderType.LIMIT, Decimal("99"))
        await self.outcome_of(known_id)
        self.assertTrue(await self.read())
        self.assertTrue(self.connector._has_found_an_order)
        self.patch(polled_constants, "MISSING_ORDER_MIN_SECONDS", 0.0)
        self.patch(polled_constants, "MISSING_ORDER_CHECK_INTERVAL", 0.0)
        self.stand_in.drop_next_request(self.PLACE, is_closed=True)
        executor = await self.start_executor()
        order_id = executor.get_custom_info()["order_id"]
        order = await self.outcome_of(order_id)
        self.assertEqual(UNKNOWN_EXCHANGE_ORDER_ID, order.exchange_order_id)

        for _ in range(2):
            self.assertTrue(await self.read())
            await executor.control_task()
            self.assertEqual(RunnableStatus.RUNNING, executor.status)
            self.assertIsNone(executor.get_custom_info()["order_end"])
            self.assertIn(order_id, self.connector.in_flight_orders)
        self.assertTrue(await self.read())

        await self.assert_dropped_as_missing(executor, order_id)
        self.assertEqual([known_id], list(self.stand_in.orders))
        self.assertEqual(2, self.placing_count())  # one request for each order


class TestTheStepsOfWebull(PolledOrdersWithMissingRule, WebullOrdersTestCase):
    PLACE = WEBULL_PLACE


class TestTheStepsOfCryptoCom(PolledOrdersWithMissingRule, CryptoComOrdersTestCase):
    PLACE = CryptoComDialect.PLACE_PATH


class TestTheStepsOfNonkyc(StepsOfTheConnector, _UnknownOrdersTestCase):
    PAIR = NONKYC_PAIR

    def setUp(self):
        super().setUp()
        self.connector = self.ex
        self.exchange.creation_answers.append({"id": "EX-1", "createdAt": 1})

    async def until(self, condition):
        await self.let_the_tracker_finish()
        self.assertTrue(condition())

    def orders_at_the_exchange(self):
        return [(Decimal(order["price"]), Decimal(order["quantity"])) for order in self.exchange.creations]

    def placing_count(self):
        return len(self.exchange.creations)

    async def test_a_rejection_after_creation_is_still_a_refusal(self):
        executor = await self.start_executor()
        order_id = executor.get_custom_info()["order_id"]
        await self.let_the_tracker_finish()
        self.set_order_status("Rejected", "0", client_id=order_id, amount="1")
        self.exchange.orders[order_id]["price"] = "99"
        await self.look()

        self.assert_failed_once(order_id)
        self.assertEqual(CloseType.FAILED, executor.close_type)
        self.assertEqual("refused", executor.get_custom_info()["order_end"])
        self.assertEqual(1, self.placing_count())

    async def test_an_order_whose_answer_was_lost_keeps_the_executor(self):
        """It has left, and nobody knows whether the exchange has it. That is no end, and there is no second one."""
        self.exchange.creation_answers.clear()
        self.exchange.creation_answers.append(asyncio.TimeoutError())
        executor = await self.start_executor()
        order_id = executor._order.order_id
        await self.let_the_tracker_finish()

        for _ in range(3):
            await executor.control_task()

        self.assertEqual((RunnableStatus.RUNNING, None), (executor.status, executor.close_type))
        info = executor.get_custom_info()
        self.assertEqual((order_id, None, True), (info["order_id"], info["order_end"], info["order_was_sent"]))
        self.assertEqual([(Decimal("99"), Decimal("1"))], self.orders_at_the_exchange())
        self.assertIn(order_id, self.connector.in_flight_orders)
        self.assertEqual([], self.failures)

        for after in (300, 150):
            await self.look(after=after)
            await executor.control_task()
            self.assert_kept(order_id)
            self.assertIsNone(executor.get_custom_info()["order_end"])
        await self.look(after=150)

        await self.assert_dropped_as_missing(executor, order_id)
        self.assertEqual(1, self.placing_count())


if __name__ == "__main__":
    unittest.main()
