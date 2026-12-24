"""An executor that gives up must not report that it left nothing behind.

Every path here ends the executor, and the question each one answers is the same: is
there filled quantity sitting in the account? `CloseType.FAILED` says no. So a retry
budget exhausted after a partial fill, or a bot-level stop while an order is stuck in an
indeterminate state, has to terminate `POSITION_HOLD` carrying those fills — the base
FAILED-and-stop would drop real exposure out of the store silently.

The other half is when an executor may give up at all: never while it owns an order that
is live or whose state is unknown. It counts every failure, places nothing after the
limit, and leaves the bounded wait for an unknown order to the bot-level stop.
"""
import asyncio
import copy
from decimal import Decimal
from test.isolated_asyncio_wrapper_test_case import IsolatedAsyncioWrapperTestCase
from typing import Dict
from unittest.mock import AsyncMock, MagicMock, patch

from hummingbot.connector.client_order_tracker import ClientOrderTracker
from hummingbot.connector.exchange_py_base import ExchangePyBase
from hummingbot.connector.gateway.gateway import Gateway
from hummingbot.connector.gateway.gateway_in_flight_order import GatewayInFlightOrder
from hummingbot.connector.markets_recorder import MarketsRecorder
from hummingbot.connector.trading_rule import TradingRule
from hummingbot.core.data_type.common import OrderType, PositionAction, TradeType
from hummingbot.core.data_type.in_flight_order import InFlightOrder, OrderState, OrderUpdate, TradeUpdate
from hummingbot.core.data_type.trade_fee import AddedToCostTradeFee, TokenAmount, TradeFeeBase
from hummingbot.core.event.event_forwarder import EventForwarder
from hummingbot.core.event.events import (
    BuyOrderCompletedEvent,
    MarketEvent,
    MarketOrderFailureEvent,
    OrderFilledEvent,
)
from hummingbot.core.pubsub import PubSub
from hummingbot.data_feed.market_data_provider import MarketDataProvider
from hummingbot.strategy.strategy_v2_base import StrategyV2Base
from hummingbot.strategy_v2.executors.executor_orchestrator import ExecutorOrchestrator, PositionHold
from hummingbot.strategy_v2.executors.order_executor.data_types import ExecutionStrategy, OrderExecutorConfig
from hummingbot.strategy_v2.executors.order_executor.order_executor import OrderExecutor
from hummingbot.strategy_v2.models.base import RunnableStatus
from hummingbot.strategy_v2.models.executors import CloseType, TrackedOrder

# Upstream released an order in an unknown state after 12 polls; the owner's rule is never.
MANY_POLLS = 30


def a_config(**overrides) -> OrderExecutorConfig:
    fields = dict(
        id="test-terminal",
        timestamp=1234567890,
        connector_name="binance",
        trading_pair="ETH-USDT",
        side=TradeType.BUY,
        amount=Decimal("1"),
        execution_strategy=ExecutionStrategy.MARKET,
        position_action=PositionAction.OPEN,
    )
    fields.update(overrides)
    return OrderExecutorConfig(**fields)


def a_tracked_order(order_id="o-1", filled=Decimal("0"), is_filled=False, is_open=False):
    tracked = TrackedOrder(order_id=order_id)
    order = MagicMock()
    order.order_id = order_id
    order.client_order_id = order_id
    order.executed_amount_base = filled
    order.current_state = OrderState.FILLED if is_filled else OrderState.OPEN
    order.is_filled = is_filled
    order.is_open = is_open
    order.is_failure = False
    order.is_pending_cancel_confirmation = False
    order.to_json.return_value = {"client_order_id": order_id, "executed_amount_base": float(filled)}
    tracked.order = order
    return tracked


def an_order_without_json(order_id, filled, is_filled=False):
    order = an_in_flight_order(order_id, state=OrderState.FILLED if is_filled else OrderState.CANCELED)
    order.update_with_trade_update(TradeUpdate(
        trade_id=f"T-{order_id}",
        client_order_id=order_id,
        exchange_order_id=f"E-{order_id}",
        trading_pair="ETH-USDT",
        fill_timestamp=1000.0,
        fill_price=Decimal("100"),
        fill_base_amount=filled,
        fill_quote_amount=filled * 100,
        fee=AddedToCostTradeFee(flat_fees=[TokenAmount("USDT", filled / 10)]),
    ))
    order.to_json = MagicMock(side_effect=RuntimeError("this order cannot be serialised"))
    tracked = TrackedOrder(order_id=order_id)
    tracked.order = order
    return tracked


def an_in_flight_order(order_id, amount=Decimal("1"), state=OrderState.PENDING_CREATE) -> InFlightOrder:
    return InFlightOrder(
        client_order_id=order_id,
        trading_pair="ETH-USDT",
        order_type=OrderType.LIMIT,
        trade_type=TradeType.BUY,
        price=Decimal("100"),
        amount=amount,
        creation_timestamp=1000.0,
        initial_state=state,
    )


class ExecutorOnAConnectorTestCase(IsolatedAsyncioWrapperTestCase):
    """An executor on a connector with a real order tracker and real event listeners.

    Only the exchange is missing. A test says what became of an order by updating the
    tracker, and the executor learns of it from the events the tracker sends.
    """

    def setUp(self):
        super().setUp()
        self.strategy = MagicMock(spec=StrategyV2Base)
        self.strategy.current_timestamp = 1000.0
        self.strategy.controllers = {"main": MagicMock()}
        self.strategy.markets = {"binance": {"ETH-USDT"}}
        self.strategy.market_data_provider = MagicMock(spec=MarketDataProvider)
        self.strategy.market_data_provider.get_price_by_type.return_value = Decimal("100")
        self.strategy.buy.side_effect = self._buy
        self.connect(ExchangePyBase)

        self.on_placed = None
        self.answers = []

        no_sleep = patch.object(OrderExecutor, "_sleep", new_callable=AsyncMock)
        no_sleep.start()
        self.addCleanup(no_sleep.stop)

    def connect(self, connector_class, step=Decimal("0.0001")):
        """Give the strategy a new connector of this class, with no orders and no listeners."""
        self.events = PubSub()
        self.connector = MagicMock(spec=connector_class)
        if connector_class is not Gateway:  # a Gateway connector has no trading rules
            self.connector.trading_rules = {"ETH-USDT": TradingRule("ETH-USDT", min_base_amount_increment=step)}
        self.connector.current_timestamp = 1000.0
        self.connector.add_listener.side_effect = self.events.add_listener
        self.connector.remove_listener.side_effect = self.events.remove_listener
        self.connector.trigger_event.side_effect = self.events.trigger_event
        self.tracker = ClientOrderTracker(connector=self.connector)
        self.connector._order_tracker = self.tracker
        self.strategy.connectors = {"binance": self.connector}
        self.placed: Dict[str, Decimal] = {}  # order ID -> amount, in the order they were placed
        if connector_class is Gateway:  # the executor places a swap without the strategy
            self.connector.order_failure_reason.return_value = None
            self.connector.place_order.side_effect = lambda **order: self._buy(
                "binance", order["trading_pair"], order["amount"], OrderType.MARKET, order["price"],
                PositionAction.OPEN)

    def _buy(self, connector_name, trading_pair, amount, order_type, price, position_action) -> str:
        order_id = f"OID-BUY-{len(self.placed) + 1}"
        self.placed[order_id] = amount
        if self.on_placed is not None:
            self.on_placed(order_id)
        return order_id

    def track(self, order_id) -> InFlightOrder:
        order = an_in_flight_order(order_id, amount=self.placed[order_id])
        self.tracker.start_tracking_order(order)
        return order

    def fill(self, order_id, amount, trade="T", fee_token="USDT", flat_fees=None, percent=Decimal("0")):
        self.tracker.process_trade_update(TradeUpdate(
            trade_id=f"{trade}-{order_id}",
            client_order_id=order_id,
            exchange_order_id=f"E-{order_id}",
            trading_pair="ETH-USDT",
            fill_timestamp=1000.0,
            fill_price=Decimal("100"),
            fill_base_amount=amount,
            fill_quote_amount=amount * 100,
            fee=AddedToCostTradeFee(
                percent=percent, flat_fees=flat_fees or [TokenAmount(fee_token, Decimal("0.04"))]),
        ))

    def fill_from_history(self, order_id, amount, trade="T", price=Decimal("100")):
        """What a connector does with a trade of an order it does not find in its tracker: only the event."""
        self.connector.trigger_event(MarketEvent.OrderFilled, OrderFilledEvent(
            timestamp=1000.0,
            order_id=order_id,
            trading_pair="ETH-USDT",
            trade_type=TradeType.BUY,
            order_type=OrderType.LIMIT,
            price=price,
            amount=amount,
            trade_fee=AddedToCostTradeFee(flat_fees=[TokenAmount("USDT", Decimal("0.04"))]),
            exchange_trade_id=f"{trade}-{order_id}",
        ))

    async def update(self, order_id, state):
        await self.tracker._process_order_update(OrderUpdate(
            trading_pair="ETH-USDT",
            update_timestamp=1000.0,
            new_state=state,
            client_order_id=order_id,
            exchange_order_id=f"E-{order_id}",
        ))

    async def lose(self, order_id):
        """The exchange does not find the order, until the tracker gives up and reports a failure."""
        for _ in range(self.tracker.lost_order_count_limit + 1):
            await self.tracker.process_order_not_found(order_id)
        self.assertIn(order_id, self.tracker.lost_orders)

    def tracker_state(self):
        """
        A copy of every order of the tracker with its fills, and of how often each was not found, to see
        that nothing has changed them.
        """
        orders = [
            {order_id: (order.attributes, copy.deepcopy(order.order_fills), dict(order.fill_sources))
             for order_id, order in orders.items()}
            for orders in (self.tracker.active_orders, self.tracker.cached_orders, self.tracker.lost_orders)]
        return orders, dict(self.tracker._order_not_found_records)

    @staticmethod
    def held(executor):
        return [(o["client_order_id"], o["executed_amount_base"]) for o in executor._held_position_orders]

    def an_executor(self) -> OrderExecutor:
        return OrderExecutor(self.strategy, a_config(), update_interval=0, max_retries=2)

    def a_running_executor(self) -> OrderExecutor:
        """Running and listening; the test polls it in place of the control loop."""
        executor = self.an_executor()
        executor._status = RunnableStatus.RUNNING
        executor.register_events()
        return executor

    async def poll(self, executor, times=1):
        """What one turn of ExecutorBase.control_loop does, five seconds apart."""
        for _ in range(times):
            self.strategy.current_timestamp += 5
            await executor.control_task()
            executor.evaluate_max_retries()

    @staticmethod
    async def run_control_loop(executor, turns=100):
        """The real control loop, with both of its calls to evaluate_max_retries."""
        executor.validate_sufficient_balance = AsyncMock()
        executor.start()
        for _ in range(turns):
            await asyncio.sleep(0)


class TestRetryExhaustion(IsolatedAsyncioWrapperTestCase):
    def setUp(self):
        super().setUp()
        self.strategy = MagicMock()
        self.strategy.current_timestamp = 1234567890

    def an_executor(self) -> OrderExecutor:
        executor = OrderExecutor(self.strategy, a_config(), update_interval=1.0)
        executor._status = RunnableStatus.RUNNING
        executor.stop = MagicMock()
        return executor

    def test_exhausting_retries_with_nothing_filled_is_a_plain_failure(self):
        executor = self.an_executor()
        executor._current_retries = executor._max_retries + 1

        executor.evaluate_max_retries()

        self.assertEqual(executor.close_type, CloseType.FAILED)
        executor.stop.assert_called_once()

    def test_exhausting_retries_after_a_partial_fill_holds_the_position(self):
        """The case the base class gets wrong: filled quantity is real exposure."""
        executor = self.an_executor()
        executor._partial_filled_orders = [a_tracked_order("partial", filled=Decimal("0.4"))]
        executor._current_retries = executor._max_retries + 1

        executor.evaluate_max_retries()

        self.assertEqual(executor.close_type, CloseType.POSITION_HOLD)
        self.assertEqual(len(executor._held_position_orders), 1)

    def test_a_filled_active_order_is_carried_into_the_hold(self):
        executor = self.an_executor()
        executor._order = a_tracked_order("filled", filled=Decimal("1"), is_filled=True)
        executor._current_retries = executor._max_retries + 1

        executor.evaluate_max_retries()

        self.assertEqual(executor.close_type, CloseType.POSITION_HOLD)
        self.assertEqual(executor._held_position_orders[0]["client_order_id"], "filled")

    def test_within_budget_nothing_terminates(self):
        executor = self.an_executor()
        executor._current_retries = 0

        executor.evaluate_max_retries()

        self.assertIsNone(executor.close_type)
        executor.stop.assert_not_called()


class TestRetryLimitInTheControlLoop(ExecutorOnAConnectorTestCase):
    """Two retries are allowed, so three orders are placed and the third failure ends it."""

    def reject(self, order_id, filled=None):
        """The exchange refuses the order after the tick that placed it, as it does live."""
        self.track(order_id)

        async def answer():
            if filled is not None:
                self.fill(order_id, filled)
            await self.update(order_id, OrderState.FAILED)

        self.answers.append(asyncio.ensure_future(answer()))

    def assert_stopped_at_the_limit(self, executor):
        self.assertEqual(["OID-BUY-1", "OID-BUY-2", "OID-BUY-3"], list(self.placed))
        self.assertEqual(3, executor._current_retries)
        self.assertIsNone(executor._order)
        self.assertEqual(RunnableStatus.TERMINATED, executor.status)

    async def test_failures_are_counted_up_to_the_limit_and_then_stop(self):
        self.on_placed = self.reject
        executor = self.an_executor()

        await self.run_control_loop(executor)

        self.assert_stopped_at_the_limit(executor)
        self.assertEqual(CloseType.FAILED, executor.close_type)
        self.assertEqual([], executor._held_position_orders)

    async def test_failures_are_counted_when_the_slippage_check_raises(self):
        self.connector.order_failure_reason = MagicMock(side_effect=RuntimeError("no reason to be had"))
        self.on_placed = self.reject
        executor = self.an_executor()

        await self.run_control_loop(executor)

        self.assertEqual(3, self.connector.order_failure_reason.call_count)
        self.assert_stopped_at_the_limit(executor)
        self.assertEqual(CloseType.FAILED, executor.close_type)
        self.assertEqual(executor.config.slippage_pct, executor._slippage_pct)

    async def test_a_partial_fill_before_the_limit_is_held_once(self):
        self.on_placed = lambda order_id: self.reject(
            order_id, filled=Decimal("0.4") if order_id == "OID-BUY-1" else None)
        executor = self.an_executor()

        await self.run_control_loop(executor)

        self.assert_stopped_at_the_limit(executor)
        self.assertEqual([Decimal("1"), Decimal("0.6"), Decimal("0.6")], list(self.placed.values()))
        self.assertEqual(CloseType.POSITION_HOLD, executor.close_type)
        self.assertEqual(
            [("OID-BUY-1", "0.4")],
            [(o["client_order_id"], o["executed_amount_base"]) for o in executor._held_position_orders])

    async def test_an_unresolved_order_outlives_the_limit(self):
        cases = {
            "missing from the tracker": None,
            "not confirmed by the exchange": (OrderState.PENDING_CREATE, "0"),
            "open": (OrderState.OPEN, "0"),
            "partly filled": (OrderState.PARTIALLY_FILLED, "0.4"),
            "waiting for its cancel": (OrderState.PENDING_CANCEL, "0"),
            "fully executed but not closed by the exchange": (OrderState.PARTIALLY_FILLED, "1"),
            # Some connectors give this state to an order whose status the exchange calls unknown.
            "fully executed in an unknown state": (OrderState.PENDING_APPROVAL, "1"),
            "almost fully executed in an unknown state": (OrderState.PENDING_APPROVAL, "0.9999999999"),
        }
        for name, known in cases.items():
            with self.subTest(name):
                self.connect(ExchangePyBase)
                executor = self.a_running_executor()
                executor._current_retries = executor._max_retries + 1
                executor._order = tracked = TrackedOrder("OID-OWNED")
                if known is not None:
                    state, executed = known
                    tracked.order = an_in_flight_order("OID-OWNED", state=state)
                    tracked.order.executed_amount_base = Decimal(executed)
                    self.tracker.start_tracking_order(tracked.order)

                # Polled directly: the control loop would log an error and carry on.
                await self.poll(executor, MANY_POLLS)

                self.assertEqual(RunnableStatus.RUNNING, executor.status)
                self.assertIsNone(executor.close_type)
                self.assertIs(tracked, executor._order)
                self.assertEqual([], executor._held_position_orders)
                self.assertEqual({}, self.placed)
                self.assertEqual(1, len(self.events.get_listeners(MarketEvent.OrderCancelled)))

    async def test_an_order_that_turns_up_after_the_limit_is_still_handled(self):
        executor = self.a_running_executor()
        await self.poll(executor)
        executor._current_retries = executor._max_retries + 1
        await self.poll(executor, MANY_POLLS)

        order = self.track("OID-BUY-1")
        await self.update("OID-BUY-1", OrderState.OPEN)
        self.assertIs(order, executor._order.order)
        self.fill("OID-BUY-1", Decimal("0.4"))
        await self.poll(executor, MANY_POLLS)
        self.assertEqual(RunnableStatus.RUNNING, executor.status)

        await self.update("OID-BUY-1", OrderState.CANCELED)
        await self.poll(executor)
        self.assertEqual(RunnableStatus.TERMINATED, executor.status)
        self.assertEqual(CloseType.POSITION_HOLD, executor.close_type)
        self.assertEqual([("OID-BUY-1", "0.4")], self.held(executor))
        self.assertEqual(["OID-BUY-1"], list(self.placed))


class TestAnOrderTheConnectorHasNotConfirmed(ExecutorOnAConnectorTestCase):
    """The order was placed, and nothing has been heard of it since."""

    async def test_an_order_missing_from_the_tracker_stays_owned(self):
        executor = self.a_running_executor()

        with patch.object(executor.logger(), "warning") as warning:
            await self.poll(executor, MANY_POLLS)
        self.assertEqual(4, warning.call_count)  # 145 seconds after it was placed, one every 30
        self.assertIn("OID-BUY-1", warning.call_args.args[0])
        self.assertEqual(RunnableStatus.RUNNING, executor.status)
        self.assertEqual(["OID-BUY-1"], list(self.placed))

        executor.early_stop()
        await self.poll(executor, MANY_POLLS)
        self.assertEqual(RunnableStatus.SHUTTING_DOWN, executor.status)
        self.assertIsNone(executor.close_type)
        self.assertEqual("OID-BUY-1", executor._order.order_id)
        self.strategy.cancel.assert_not_called()

        # Still listening: the creation event attaches the order, the next poll cancels it,
        # and only the confirmed cancel ends the executor.
        order = self.track("OID-BUY-1")
        await self.update("OID-BUY-1", OrderState.OPEN)
        self.assertIs(order, executor._order.order)
        await self.poll(executor)
        self.strategy.cancel.assert_called_once_with(
            connector_name="binance", trading_pair="ETH-USDT", order_id="OID-BUY-1")
        self.assertEqual(RunnableStatus.SHUTTING_DOWN, executor.status)
        await self.update("OID-BUY-1", OrderState.CANCELED)
        await self.poll(executor)
        self.assertEqual(RunnableStatus.TERMINATED, executor.status)
        self.assertEqual(CloseType.EARLY_STOP, executor.close_type)
        self.assertEqual(["OID-BUY-1"], list(self.placed))

    async def test_a_late_creation_event_is_attached_to_the_right_order(self):
        executor = self.a_running_executor()
        await self.poll(executor)
        first = self.track("OID-BUY-1")
        await self.update("OID-BUY-1", OrderState.FAILED)
        await self.poll(executor, MANY_POLLS)
        self.assertEqual(["OID-BUY-1", "OID-BUY-2"], list(self.placed))

        # The tracker still knows the first order, but the executor has replaced it.
        self.assertIs(first, self.tracker.fetch_order("OID-BUY-1"))
        self.tracker._trigger_created_event(first)
        self.assertEqual("OID-BUY-2", executor._order.order_id)
        self.assertIsNone(executor._order.order)

        second = self.track("OID-BUY-2")
        await self.update("OID-BUY-2", OrderState.OPEN)
        self.assertIs(second, executor._order.order)

        await self.poll(executor, MANY_POLLS)
        self.assertEqual(RunnableStatus.RUNNING, executor.status)
        self.assertEqual(["OID-BUY-1", "OID-BUY-2"], list(self.placed))

    async def test_a_fill_of_an_order_the_executor_never_saw_is_counted_once(self):
        """Only the event tells of it. The order that is placed next is smaller by that fill."""
        executor = self.a_running_executor()
        await self.poll(executor)
        self.fill_from_history("OID-BUY-1", Decimal("0.4"))
        self.fill_from_history("OID-BUY-1", Decimal("0.4"))
        await self.poll(executor, MANY_POLLS)
        self.assertIsNone(executor._order.order)
        self.assertEqual(["OID-BUY-1"], list(self.placed))
        self.assertEqual(Decimal("0.4"), executor.executed_amount_base)

        self.connector.trigger_event(MarketEvent.OrderFailure, MarketOrderFailureEvent(
            timestamp=1000.0, order_id="OID-BUY-1", order_type=OrderType.LIMIT))
        await self.poll(executor)
        self.assertEqual({"OID-BUY-1": Decimal("1"), "OID-BUY-2": Decimal("0.6")}, self.placed)
        self.assertEqual(1, executor._current_retries)
        info = executor.get_custom_info()
        self.assertEqual(
            (Decimal("0.4"), Decimal("40"), Decimal("0.04")),
            (info["filled_amount_base"], info["filled_amount_quote"], info["cum_fees_quote"]))

        executor.force_stop_with_position_hold()
        self.assertEqual([("OID-BUY-1", "0.4")], self.held(executor))
        position = PositionHold("binance", "ETH-USDT", TradeType.BUY)
        position.add_orders_from_executor(executor.executor_info)
        self.assertEqual(Decimal("0.4"), position.net_amount_base)
        self.assertEqual(Decimal("40"), position.volume_traded_quote)
        self.assertEqual(Decimal("0.04"), position.cum_fees_quote)

    async def test_a_forced_stop_holds_the_fills_of_an_order_the_executor_never_saw(self):
        executor = self.a_running_executor()
        await self.poll(executor)
        self.fill_from_history("OID-BUY-1", Decimal("0.4"))

        executor.force_stop_with_position_hold()

        self.assertEqual(CloseType.POSITION_HOLD, executor.close_type)
        self.assertEqual([("OID-BUY-1", "0.4")], self.held(executor))
        self.assertEqual(0.04, executor._held_position_orders[0]["cumulative_fee_paid_quote"])

    async def test_a_forced_stop_finds_an_order_whose_messages_were_missed(self):
        """The executor has only the ID, or does not know of the last fill. The connector knows, and is only read."""
        async def still_open(miss_messages):
            miss_messages()
            self.track("OID-BUY-1")
            await self.update("OID-BUY-1", OrderState.OPEN)
            self.fill("OID-BUY-1", Decimal("0.4"))

        async def not_found_once(miss_messages):
            await still_open(miss_messages)
            await self.tracker.process_order_not_found("OID-BUY-1")

        async def cancelled(miss_messages):
            await still_open(miss_messages)
            await self.update("OID-BUY-1", OrderState.CANCELED)

        async def lost(miss_messages):
            await still_open(miss_messages)
            await self.lose("OID-BUY-1")

        async def filled_after_its_cancel(miss_messages):
            self.track("OID-BUY-1")
            await self.update("OID-BUY-1", OrderState.CANCELED)
            miss_messages()
            self.fill("OID-BUY-1", Decimal("0.4"))

        for happens in (still_open, not_found_once, cancelled, lost, filled_after_its_cancel):
            with self.subTest(happens.__name__):
                self.connect(ExchangePyBase)
                executor = self.a_running_executor()
                await self.poll(executor)

                def miss_messages():
                    executor.unregister_events()
                    executor.stop_awaiting_late_fills()

                await happens(miss_messages)
                executor.register_events()
                self.assertEqual(Decimal("0"), executor.executed_amount_base)
                before = self.tracker_state()

                executor.force_stop_with_position_hold()

                self.assertEqual(CloseType.POSITION_HOLD, executor.close_type)
                self.assertEqual([("OID-BUY-1", "0.4")], self.held(executor))
                self.assertEqual(0.04, executor._held_position_orders[0]["cumulative_fee_paid_quote"])
                self.assertEqual(before, self.tracker_state())

    async def test_a_forced_stop_finds_an_order_that_expires_while_it_looks(self):
        """The tracker forgets a closed order after 30 seconds, and here right after it was read for the first time."""
        class ReadOnce(dict):
            def items(self):
                orders = list(super().items())
                self.clear()
                return orders

        executor = self.a_running_executor()
        await self.poll(executor)
        executor.unregister_events()
        executor.stop_awaiting_late_fills()
        self.track("OID-BUY-1")
        await self.update("OID-BUY-1", OrderState.OPEN)
        self.fill("OID-BUY-1", Decimal("0.4"))
        await self.update("OID-BUY-1", OrderState.CANCELED)
        executor.register_events()
        self.assertIsNone(executor._order.order)
        self.tracker._cached_orders = ReadOnce(self.tracker.cached_orders)

        executor.force_stop_with_position_hold()

        self.assertEqual(CloseType.POSITION_HOLD, executor.close_type)
        self.assertEqual([("OID-BUY-1", "0.4")], self.held(executor))

    async def test_a_forced_stop_does_not_compare_every_closed_order_with_all_others(self):
        """A limit chaser can leave thousands of cancelled orders, and nothing else runs during the stop."""
        reads = []

        class CountedOrder(TrackedOrder):
            @property
            def order_id(self):
                reads.append(self._order_id)
                return self._order_id

        executor = self.a_running_executor()
        closed = 200
        for number in range(closed):
            tracked = CountedOrder(f"OID-{number}")
            tracked.order = an_in_flight_order(f"OID-{number}", state=OrderState.CANCELED)
            executor._canceled_orders.append(tracked)
        executor._canceled_orders.append(an_order_without_json("OID-LATE", Decimal("0.4")))

        executor.force_stop_with_position_hold()

        self.assertEqual([("OID-LATE", "0.4")], self.held(executor))
        self.assertLess(len(reads), 5 * closed)

    async def test_a_completion_includes_the_fills_of_such_an_order(self):
        """The event says how much it executed. The fee is known only when every fill is."""
        for fills, fee in ((("0.4", "0.6"), 0.08), (("0.4",), None)):
            with self.subTest(fills=fills):
                self.connect(ExchangePyBase)
                executor = self.a_running_executor()
                await self.poll(executor)
                for number, amount in enumerate(fills):
                    self.fill_from_history("OID-BUY-1", Decimal(amount), trade=f"T{number}")

                self.connector.trigger_event(MarketEvent.BuyOrderCompleted, BuyOrderCompletedEvent(
                    timestamp=1000.0, order_id="OID-BUY-1", base_asset="ETH", quote_asset="USDT",
                    base_asset_amount=Decimal("1"), quote_asset_amount=Decimal("100"), order_type=OrderType.LIMIT))

                self.assertEqual(CloseType.POSITION_HOLD, executor.close_type)
                self.assertEqual([("OID-BUY-1", "1")], self.held(executor))
                self.assertEqual(Decimal("1"), executor.executed_amount_base)
                self.assertEqual(fee, executor._held_position_orders[0].get("cumulative_fee_paid_quote"))

    async def test_the_quote_amount_of_such_a_completion_is_the_one_of_the_event(self):
        """However many of its fills are known, and whatever their price was."""
        for fills in ((), (("0.4", "100"),), (("0.4", "100"), ("0.6", "110"))):
            with self.subTest(fills=fills):
                self.connect(ExchangePyBase)
                executor = self.a_running_executor()
                await self.poll(executor)
                for number, (amount, price) in enumerate(fills):
                    self.fill_from_history("OID-BUY-1", Decimal(amount), trade=f"T{number}", price=Decimal(price))

                self.connector.trigger_event(MarketEvent.BuyOrderCompleted, BuyOrderCompletedEvent(
                    timestamp=1000.0, order_id="OID-BUY-1", base_asset="ETH", quote_asset="USDT",
                    base_asset_amount=Decimal("1"), quote_asset_amount=Decimal("106"), order_type=OrderType.LIMIT))

                self.assertEqual(CloseType.POSITION_HOLD, executor.close_type)
                self.assertEqual(Decimal("106"), executor.average_executed_price)
                info = executor.executor_info
                self.assertEqual(Decimal("106"), info.filled_amount_quote)
                self.assertEqual(Decimal("106"), info.custom_info["filled_amount_quote"])
                self.assertEqual(Decimal("106"), info.custom_info["average_executed_price"])
                position = PositionHold("binance", "ETH-USDT", TradeType.BUY)
                position.add_orders_from_executor(info)
                self.assertEqual(Decimal("106"), position.volume_traded_quote)


class TestAnOrderTheConnectorLost(ExecutorOnAConnectorTestCase):
    """The tracker reports a failure when it gives up looking for an order.

    The connector then goes on cancelling and polling the order until the exchange has
    answered, and drops it without an event. Until then it can still fill, so the executor
    keeps it and places no replacement. Once it is dropped, that was one failed attempt. The
    executor only reads the tracker; it never puts the order back.
    """

    async def a_lost_order(self, executor):
        await self.poll(executor)
        order = self.track("OID-BUY-1")
        await self.update("OID-BUY-1", OrderState.OPEN)
        await self.lose("OID-BUY-1")
        return order

    def assert_kept(self, executor, order):
        self.assertEqual(RunnableStatus.RUNNING, executor.status)
        self.assertIs(order, executor._order.order)
        self.assertEqual(["OID-BUY-1"], list(self.placed))
        self.assertEqual([], executor._held_position_orders)
        self.assertEqual(0, executor._current_retries)

    def ways_to_drop_it(self):
        return {
            "not found once more": lambda: self.tracker.process_order_not_found("OID-BUY-1"),
            "cancelled": lambda: self.update("OID-BUY-1", OrderState.CANCELED),
            "filled": lambda: self.update("OID-BUY-1", OrderState.FILLED),
            "failed": lambda: self.update("OID-BUY-1", OrderState.FAILED),
        }

    async def test_it_is_kept_while_the_connector_looks_for_it(self):
        executor = self.a_running_executor()
        order = await self.a_lost_order(executor)

        await self.poll(executor, MANY_POLLS)
        self.assert_kept(executor, order)

        self.fill("OID-BUY-1", Decimal("0.4"))
        await self.poll(executor, MANY_POLLS)
        self.assert_kept(executor, order)
        self.assertEqual(Decimal("0.4"), executor.executed_amount_base)
        self.assertEqual("OID-BUY-1", executor.get_custom_info()["order_id"])

        # The tracker is as the connector left it.
        self.assertIs(order, self.tracker.lost_orders["OID-BUY-1"])
        self.assertEqual({}, self.tracker.active_orders)
        self.assertEqual(OrderState.FAILED, order.current_state)

    async def test_it_counts_as_one_failure_once_the_connector_drops_it(self):
        for name, drop in self.ways_to_drop_it().items():
            for filled, next_amount in ((None, "1"), ("0.4", "0.6")):
                with self.subTest(name, filled=filled):
                    self.connect(ExchangePyBase)
                    executor = self.a_running_executor()
                    order = await self.a_lost_order(executor)
                    if filled is not None:
                        self.fill("OID-BUY-1", Decimal(filled))
                    await self.poll(executor, MANY_POLLS)
                    self.assert_kept(executor, order)

                    await drop()
                    await self.poll(executor, MANY_POLLS)

                    self.assertEqual(1, executor._current_retries)
                    self.assertEqual({"OID-BUY-1": Decimal("1"), "OID-BUY-2": Decimal(next_amount)}, self.placed)
                    self.assertEqual("OID-BUY-2", executor._order.order_id)
                    self.assertEqual({}, self.tracker.all_fillable_orders)  # nothing was put back

    async def test_a_filled_answer_under_way_when_it_was_lost_does_not_release_it(self):
        """The tracker waits for the fills before it takes that answer, and loses the order meanwhile."""
        for filled, next_amount in ((None, "1"), ("0.4", "0.6")):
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
                self.assertIn("OID-BUY-1", self.tracker.lost_orders)
                await self.poll(executor, MANY_POLLS)
                self.assert_kept(executor, order)
                executor._current_retries = executor._max_retries + 1
                await self.poll(executor)
                self.assertEqual(RunnableStatus.RUNNING, executor.status)
                executor._current_retries = 0

                # Dropped, it counts like any other lost order.
                await self.update("OID-BUY-1", OrderState.FILLED)
                await self.poll(executor)
                self.assertEqual(1, executor._current_retries)
                self.assertEqual({"OID-BUY-1": Decimal("1"), "OID-BUY-2": Decimal(next_amount)}, self.placed)

    async def drop_it_while_a_filled_answer_waits(self, executor, filled, drop):
        """The answer "filled" waits for the fills. Before it goes on, the connector loses the order and drops it."""
        self.tracker.TRADE_FILLS_WAIT_TIMEOUT = 0.01
        completed = MagicMock()
        listener = EventForwarder(completed)
        self.events.add_listener(MarketEvent.BuyOrderCompleted, listener)
        order = self.track("OID-BUY-1")
        await self.update("OID-BUY-1", OrderState.OPEN)
        answer = asyncio.ensure_future(self.update("OID-BUY-1", OrderState.FILLED))
        await asyncio.sleep(0)  # the answer now waits
        if filled is not None:
            self.fill("OID-BUY-1", Decimal(filled))
        await self.lose("OID-BUY-1")
        await drop()
        self.assertEqual({}, self.tracker.all_fillable_orders)
        self.assertEqual(OrderState.FAILED, order.current_state)
        self.assertEqual("OID-BUY-1", executor._order.order_id)  # it has not seen the drop yet
        completed.reset_mock()

        await answer

        self.assertEqual(OrderState.FILLED, order.current_state)
        completed.assert_called_once()

    async def test_a_filled_answer_that_goes_on_after_the_drop_counts_as_the_failure(self):
        """The tracker then reports the dropped order as completed, and the executor hears that first."""
        # The tracker already reported the last one as completed when it lost it.
        amounts = ((None, "1"), ("0.4", "0.6"), ("0.9999999999", "0.0000000001"))
        for name, drop in self.ways_to_drop_it().items():
            for filled, next_amount in amounts:
                with self.subTest(name, filled=filled):
                    self.connect(ExchangePyBase, step=Decimal("0.0000000001"))
                    executor = self.a_running_executor()
                    await self.poll(executor)

                    await self.drop_it_while_a_filled_answer_waits(executor, filled, drop)
                    await self.poll(executor, MANY_POLLS)

                    self.assertEqual(RunnableStatus.RUNNING, executor.status)
                    self.assertEqual(1, executor._current_retries)
                    self.assertEqual({"OID-BUY-1": Decimal("1"), "OID-BUY-2": Decimal(next_amount)}, self.placed)
                    self.assertEqual(Decimal(filled or "0"), executor.executed_amount_base)
                    self.assertEqual([], executor._held_position_orders)

    async def test_such_an_answer_does_not_change_how_the_executor_ends(self):
        def use_up_the_retries(executor):
            executor._current_retries = executor._max_retries

        cases = (
            (use_up_the_retries, None, CloseType.FAILED),
            (use_up_the_retries, "0.4", CloseType.POSITION_HOLD),
            (OrderExecutor.early_stop, None, CloseType.EARLY_STOP),
            (OrderExecutor.early_stop, "0.4", CloseType.POSITION_HOLD),
        )
        for prepare, filled, close_type in cases:
            with self.subTest(prepare.__name__, filled=filled):
                self.connect(ExchangePyBase)
                executor = self.a_running_executor()
                await self.poll(executor)
                prepare(executor)

                await self.drop_it_while_a_filled_answer_waits(
                    executor, filled, lambda: self.tracker.process_order_not_found("OID-BUY-1"))
                await self.poll(executor)

                self.assertEqual(RunnableStatus.TERMINATED, executor.status)
                self.assertEqual(close_type, executor.close_type)
                self.assertEqual([] if filled is None else [("OID-BUY-1", filled)], self.held(executor))
                self.assertEqual(["OID-BUY-1"], list(self.placed))

    async def test_a_fill_only_an_event_reports_leaves_the_tracker_alone(self):
        """Some connectors look through their trades without the lost orders, and only send the event."""
        executor = self.a_running_executor()
        order = await self.a_lost_order(executor)
        before = order.attributes

        self.fill_from_history("OID-BUY-1", Decimal("0.4"))
        self.fill_from_history("OID-BUY-1", Decimal("0.4"))
        await self.poll(executor, MANY_POLLS)

        self.assert_kept(executor, order)
        self.assertEqual(before, order.attributes)
        self.assertEqual({}, order.order_fills)
        self.assertEqual(Decimal("0.4"), executor.executed_amount_base)
        self.assertEqual(Decimal("0.04"), executor.get_cum_fees_quote())

        # The tracker can still take the same trade, and then it counts once.
        self.fill("OID-BUY-1", Decimal("0.4"))
        self.assertEqual(Decimal("0.4"), order.executed_amount_base)
        self.assertEqual(Decimal("0.4"), executor.executed_amount_base)
        self.assertEqual(Decimal("0.04"), executor.get_cum_fees_quote())

        await self.tracker.process_order_not_found("OID-BUY-1")
        await self.poll(executor)
        self.assertEqual({"OID-BUY-1": Decimal("1"), "OID-BUY-2": Decimal("0.6")}, self.placed)

    async def test_fills_only_events_report_can_complete_it(self):
        executor = self.a_running_executor()
        order = await self.a_lost_order(executor)
        self.fill_from_history("OID-BUY-1", Decimal("0.4"))
        self.fill_from_history("OID-BUY-1", Decimal("0.6"), trade="T2")

        await self.poll(executor)

        self.assert_held_in_full(executor)
        self.assertEqual(Decimal("0"), order.executed_amount_base)
        self.assertFalse(order.completely_filled_event.is_set())  # the tracker waits on this
        self.assertIs(order, self.tracker.lost_orders["OID-BUY-1"])

    async def test_a_fill_found_after_it_was_dropped_is_counted_once(self):
        executor = self.a_running_executor()
        await self.a_lost_order(executor)
        await self.update("OID-BUY-1", OrderState.CANCELED)
        self.fill_from_history("OID-BUY-1", Decimal("0.4"))
        self.fill_from_history("OID-BUY-1", Decimal("0.4"))

        await self.poll(executor)

        self.assertEqual({"OID-BUY-1": Decimal("1"), "OID-BUY-2": Decimal("0.6")}, self.placed)
        self.assertEqual(Decimal("0.4"), executor.executed_amount_base)
        self.assertEqual(Decimal("0.04"), executor.get_cum_fees_quote())

    async def test_a_complete_one_is_held(self):
        """What is missing of the second amount is less than the quantity step, so it cannot fill."""
        for filled in ("1", "0.99995"):
            for stopping in (False, True):
                with self.subTest(filled=filled, stopping=stopping):
                    self.connect(ExchangePyBase)
                    executor = self.a_running_executor()
                    await self.a_lost_order(executor)
                    if stopping:
                        executor.early_stop()
                    self.fill("OID-BUY-1", Decimal(filled))

                    await self.poll(executor)

                    self.assertEqual(RunnableStatus.TERMINATED, executor.status)
                    self.assertEqual(CloseType.POSITION_HOLD, executor.close_type)
                    self.assertEqual([("OID-BUY-1", filled)], self.held(executor))
                    self.assertEqual(0, executor._current_retries)
                    self.assertEqual(["OID-BUY-1"], list(self.placed))

    async def a_nearly_complete_order(self, executor):
        """The tracker reports such an order as completed, whatever became of it."""
        await self.poll(executor)
        order = self.track("OID-BUY-1")
        await self.update("OID-BUY-1", OrderState.OPEN)
        self.fill("OID-BUY-1", Decimal("0.9999999999"))
        self.assertTrue(order.is_filled)
        return order

    async def test_a_nearly_complete_one_is_held_when_the_rest_cannot_fill(self):
        ways_to_end = {
            "lost": lambda: self.lose("OID-BUY-1"),
            "failed by the exchange": lambda: self.update("OID-BUY-1", OrderState.FAILED),
        }
        for name, end in ways_to_end.items():
            with self.subTest(name):
                self.connect(ExchangePyBase)
                executor = self.a_running_executor()
                await self.a_nearly_complete_order(executor)

                await end()

                self.assertEqual(RunnableStatus.TERMINATED, executor.status)
                self.assertEqual(CloseType.POSITION_HOLD, executor.close_type)
                self.assertEqual([("OID-BUY-1", "0.9999999999")], self.held(executor))
                self.assertEqual(0, executor._current_retries)

    async def test_a_nearly_complete_one_is_kept_when_the_rest_can_fill(self):
        self.connect(ExchangePyBase, step=Decimal("0.0000000001"))
        executor = self.a_running_executor()
        order = await self.a_nearly_complete_order(executor)
        completed = MagicMock()
        listener = EventForwarder(completed)
        self.events.add_listener(MarketEvent.BuyOrderCompleted, listener)

        await self.lose("OID-BUY-1")
        completed.assert_called_once()
        await self.poll(executor, MANY_POLLS)
        self.assert_kept(executor, order)

        self.fill("OID-BUY-1", Decimal("0.0000000001"), trade="T2")
        await self.poll(executor)
        self.assert_held_in_full(executor)

    async def test_a_nearly_complete_one_the_exchange_failed_is_a_failed_attempt(self):
        """The tracker reports it as completed, but one quantity step is missing and can be ordered."""
        self.connect(ExchangePyBase, step=Decimal("0.0000000001"))
        executor = self.a_running_executor()
        await self.a_nearly_complete_order(executor)

        await self.update("OID-BUY-1", OrderState.FAILED)
        await self.poll(executor)

        self.assertEqual(RunnableStatus.RUNNING, executor.status)
        self.assertEqual(1, executor._current_retries)
        self.assertEqual({"OID-BUY-1": Decimal("1"), "OID-BUY-2": Decimal("0.0000000001")}, self.placed)
        self.assertEqual(Decimal("0.9999999999"), executor.executed_amount_base)

    def assert_held_in_full(self, executor):
        self.assertEqual(RunnableStatus.TERMINATED, executor.status)
        self.assertEqual(CloseType.POSITION_HOLD, executor.close_type)
        self.assertEqual(["OID-BUY-1"], [order_id for order_id, _ in self.held(executor)])
        position = PositionHold("binance", "ETH-USDT", TradeType.BUY)
        position.add_orders_from_executor(executor.executor_info)
        self.assertEqual(Decimal("1"), position.net_amount_base)
        self.assertEqual(Decimal("0.08"), position.cum_fees_quote)
        self.assertEqual(["OID-BUY-1"], list(self.placed))

    async def test_its_fills_are_seen_when_it_was_lost_before_its_creation_event(self):
        executor = self.a_running_executor()
        await self.poll(executor)
        order = self.track("OID-BUY-1")
        await self.lose("OID-BUY-1")
        self.fill("OID-BUY-1", Decimal("0.4"))
        await self.poll(executor, MANY_POLLS)
        self.assert_kept(executor, order)

        await self.tracker.process_order_not_found("OID-BUY-1")
        await self.poll(executor)

        self.assertEqual({"OID-BUY-1": Decimal("1"), "OID-BUY-2": Decimal("0.6")}, self.placed)

    async def test_it_ends_the_executor_at_the_limit_only_once_dropped(self):
        executor = self.a_running_executor()
        await self.poll(executor)
        executor._current_retries = executor._max_retries
        self.track("OID-BUY-1")
        await self.lose("OID-BUY-1")
        await self.poll(executor, MANY_POLLS)
        self.assertEqual(RunnableStatus.RUNNING, executor.status)

        self.fill("OID-BUY-1", Decimal("0.4"))
        await self.update("OID-BUY-1", OrderState.CANCELED)
        await self.poll(executor)
        self.assertEqual(RunnableStatus.TERMINATED, executor.status)
        self.assertEqual(CloseType.POSITION_HOLD, executor.close_type)
        self.assertEqual([("OID-BUY-1", "0.4")], self.held(executor))
        self.assertEqual(["OID-BUY-1"], list(self.placed))

    async def test_an_executor_that_is_stopping_waits_for_it(self):
        for filled, close_type in ((None, CloseType.EARLY_STOP), ("0.4", CloseType.POSITION_HOLD)):
            with self.subTest(filled=filled):
                self.connect(ExchangePyBase)
                executor = self.a_running_executor()
                await self.a_lost_order(executor)
                executor.early_stop()
                if filled is not None:
                    self.fill("OID-BUY-1", Decimal(filled))

                await self.poll(executor, MANY_POLLS)
                self.assertEqual(RunnableStatus.SHUTTING_DOWN, executor.status)
                self.assertEqual("OID-BUY-1", executor._order.order_id)
                self.strategy.cancel.assert_not_called()  # the connector cancels its lost orders itself

                await self.tracker.process_order_not_found("OID-BUY-1")
                await self.poll(executor)
                self.assertEqual(RunnableStatus.TERMINATED, executor.status)
                self.assertEqual(close_type, executor.close_type)
                self.assertEqual([] if filled is None else [("OID-BUY-1", filled)], self.held(executor))
                self.assertEqual(["OID-BUY-1"], list(self.placed))

    async def test_a_lost_gateway_order_is_kept_as_well(self):
        """The rule has no exception. Gateway never looks at a lost order again, so only the
        bot-level stop ends this wait."""
        self.connect(Gateway)
        executor = self.a_running_executor()
        order = await self.a_lost_order(executor)

        await self.poll(executor, MANY_POLLS)

        self.assert_kept(executor, order)


class TestAnOrderInAnUnknownState(ExecutorOnAConnectorTestCase):
    """The exchange gave a status that says neither open nor finished, so the tracker drops the order."""

    async def test_it_is_kept_with_a_repeated_warning(self):
        # The tracker reports the second order as completed, although one quantity step is missing.
        for filled, step in (("0", "0.0001"), ("0.9999999999", "0.0000000001")):
            with self.subTest(filled=filled):
                self.connect(ExchangePyBase, step=Decimal(step))
                executor = self.a_running_executor()
                await self.poll(executor)
                order = self.track("OID-BUY-1")
                await self.update("OID-BUY-1", OrderState.OPEN)
                if filled != "0":
                    self.fill("OID-BUY-1", Decimal(filled))
                await self.update("OID-BUY-1", OrderState.PENDING_APPROVAL)
                self.assertEqual({}, self.tracker.all_updatable_orders)

                with patch.object(executor.logger(), "warning") as warning:
                    await self.poll(executor, MANY_POLLS)
                self.assertEqual(5, warning.call_count)  # 150 seconds, one every 30
                self.assertIn("OID-BUY-1", warning.call_args.args[0])
                # An open state changes nothing as long as the tracker does not follow the order.
                await self.update("OID-BUY-1", OrderState.OPEN)
                await self.poll(executor, MANY_POLLS)

                self.assertEqual(RunnableStatus.RUNNING, executor.status)
                self.assertIs(order, executor._order.order)
                self.assertEqual(0, executor._current_retries)
                self.assertEqual(["OID-BUY-1"], list(self.placed))
                self.assertEqual({}, self.tracker.all_updatable_orders)

                # The connector learns the end after all.
                await self.update("OID-BUY-1", OrderState.CANCELED)
                await self.poll(executor)
                self.assertEqual(
                    {"OID-BUY-1": Decimal("1"), "OID-BUY-2": Decimal("1") - Decimal(filled)}, self.placed)


class TestTheSmallestQuantityStep(ExecutorOnAConnectorTestCase):
    """A remainder below the step of the trading rules, here 0.0001, cannot fill, so it is not ordered."""

    async def an_executor_after_a_cancel(self, filled) -> OrderExecutor:
        executor = self.a_running_executor()
        await self.poll(executor)
        self.track("OID-BUY-1")
        self.fill("OID-BUY-1", Decimal(filled))
        await self.update("OID-BUY-1", OrderState.CANCELED)
        await self.poll(executor)
        return executor

    async def test_a_smaller_remainder_completes_the_executor(self):
        executor = await self.an_executor_after_a_cancel(filled="0.99995")

        self.assertEqual(["OID-BUY-1"], list(self.placed))
        self.assertEqual(RunnableStatus.TERMINATED, executor.status)
        self.assertEqual(CloseType.POSITION_HOLD, executor.close_type)
        self.assertEqual([("OID-BUY-1", "0.99995")], self.held(executor))

    async def test_a_remainder_of_one_step_is_ordered(self):
        executor = await self.an_executor_after_a_cancel(filled="0.9999")

        self.assertEqual({"OID-BUY-1": Decimal("1"), "OID-BUY-2": Decimal("0.0001")}, self.placed)
        self.assertEqual(RunnableStatus.RUNNING, executor.status)

    async def test_any_remainder_is_ordered_when_the_step_is_not_known(self):
        no_step = TradingRule("ETH-USDT", min_base_amount_increment=None)
        for name, rules in {"no rule": {}, "a rule without a step": {"ETH-USDT": no_step}}.items():
            with self.subTest(name):
                self.connect(ExchangePyBase)
                self.connector.trading_rules = rules

                await self.an_executor_after_a_cancel(filled="0.99995")

                self.assertEqual({"OID-BUY-1": Decimal("1"), "OID-BUY-2": Decimal("0.00005")}, self.placed)

    async def test_an_amount_below_the_step_is_not_complete_before_anything_filled(self):
        """The connector refuses it, and the executor reports that instead of an empty position."""
        executor = OrderExecutor(self.strategy, a_config(amount=Decimal("0.00005")), update_interval=0)
        executor._status = RunnableStatus.RUNNING

        await self.poll(executor)

        self.assertEqual({"OID-BUY-1": Decimal("0.00005")}, self.placed)
        self.assertEqual(RunnableStatus.RUNNING, executor.status)


class TestFillsReportedAfterTheOrderClosed(ExecutorOnAConnectorTestCase):
    """The tracker still accepts fills for an order that has just failed or was cancelled."""

    async def test_the_next_order_is_smaller_by_the_late_fill(self):
        for state in (OrderState.FAILED, OrderState.CANCELED):
            with self.subTest(state.name):
                self.connect(ExchangePyBase)
                executor = self.a_running_executor()
                await self.poll(executor)
                self.track("OID-BUY-1")
                await self.update("OID-BUY-1", state)
                self.fill("OID-BUY-1", Decimal("0.4"))

                await self.poll(executor)

                self.assertEqual({"OID-BUY-1": Decimal("1"), "OID-BUY-2": Decimal("0.6")}, self.placed)
                self.assertEqual(Decimal("0.4"), executor.executed_amount_base)

    async def test_a_late_fill_the_tracker_no_longer_takes_is_counted(self):
        """The tracker forgets a closed order after a while; the connector then only sends the event."""
        for state in (OrderState.FAILED, OrderState.CANCELED):
            with self.subTest(state.name):
                self.connect(ExchangePyBase)
                executor = self.a_running_executor()
                await self.poll(executor)
                self.track("OID-BUY-1")
                await self.update("OID-BUY-1", state)
                self.tracker._cached_orders.clear()
                self.fill_from_history("OID-BUY-1", Decimal("0.4"))
                self.fill_from_history("OID-BUY-1", Decimal("0.4"))

                await self.poll(executor)

                self.assertEqual({"OID-BUY-1": Decimal("1"), "OID-BUY-2": Decimal("0.6")}, self.placed)
                self.assertEqual(Decimal("0.4"), executor.executed_amount_base)

    async def test_a_late_fill_of_the_last_attempt_is_held(self):
        executor = self.a_running_executor()
        await self.poll(executor)
        executor._current_retries = executor._max_retries
        self.track("OID-BUY-1")
        await self.update("OID-BUY-1", OrderState.FAILED)
        self.fill("OID-BUY-1", Decimal("0.4"))

        await self.poll(executor)

        self.assertEqual(RunnableStatus.TERMINATED, executor.status)
        self.assertEqual(CloseType.POSITION_HOLD, executor.close_type)
        self.assertEqual([("OID-BUY-1", "0.4")], self.held(executor))
        self.assertEqual(["OID-BUY-1"], list(self.placed))

    async def test_a_fill_that_comes_after_the_replacement_is_held_once(self):
        executor = self.a_running_executor()
        await self.poll(executor)
        self.track("OID-BUY-1")
        await self.update("OID-BUY-1", OrderState.FAILED)
        await self.poll(executor)
        self.fill("OID-BUY-1", Decimal("0.4"))
        self.track("OID-BUY-2")
        self.fill("OID-BUY-2", Decimal("1"))

        await self.update("OID-BUY-2", OrderState.FILLED)

        self.assertEqual(CloseType.POSITION_HOLD, executor.close_type)
        self.assertEqual([("OID-BUY-2", "1"), ("OID-BUY-1", "0.4")], self.held(executor))


class TestOrderFailedEvent(IsolatedAsyncioWrapperTestCase):
    def setUp(self):
        super().setUp()
        self.strategy = MagicMock()
        self.strategy.current_timestamp = 1234567890

    def an_executor(self) -> OrderExecutor:
        return OrderExecutor(self.strategy, a_config(), update_interval=1.0)

    def test_a_failure_after_a_partial_fill_keeps_the_fill(self):
        """It counts toward executed_amount_base and toward the terminal hold; treating
        it as a plain failure would drop quantity the account actually holds."""
        executor = self.an_executor()
        executor._order = a_tracked_order("o-1", filled=Decimal("0.3"))
        event = MagicMock(order_id="o-1")

        executor.process_order_failed_event("tag", MagicMock(), event)

        self.assertEqual(len(executor._partial_filled_orders), 1)
        self.assertEqual(len(executor._failed_orders), 0)
        self.assertIsNone(executor._order)

    def test_a_failure_with_no_fill_is_just_a_failed_order(self):
        executor = self.an_executor()
        executor._order = a_tracked_order("o-1", filled=Decimal("0"))
        event = MagicMock(order_id="o-1")

        executor.process_order_failed_event("tag", MagicMock(), event)

        self.assertEqual(len(executor._failed_orders), 1)
        self.assertEqual(len(executor._partial_filled_orders), 0)

    def test_a_failure_for_someone_elses_order_is_ignored(self):
        executor = self.an_executor()
        executor._order = a_tracked_order("mine", filled=Decimal("0"))

        executor.process_order_failed_event("tag", MagicMock(), MagicMock(order_id="not-mine"))

        self.assertIsNotNone(executor._order)
        self.assertEqual(len(executor._failed_orders), 0)
        self.assertEqual(0, executor._current_retries)

    def test_the_failure_is_counted_before_the_slippage_check_and_its_error_is_contained(self):
        executor = self.an_executor()
        executor._order = a_tracked_order("o-1", filled=Decimal("0"))
        counted = []

        def check(order_id):
            counted.append((order_id, executor._current_retries))
            raise RuntimeError("the check broke")

        with patch.object(executor, "_widen_slippage_if_that_was_it", side_effect=check):
            executor.process_order_failed_event("tag", MagicMock(), MagicMock(order_id="o-1"))

        self.assertEqual([("o-1", 1)], counted)
        self.assertEqual(1, executor._current_retries)
        self.assertIsNone(executor._order)
        self.assertEqual(len(executor._failed_orders), 1)


class TestSnapshotsOfHeldOrders(IsolatedAsyncioWrapperTestCase):
    """An order the connector dropped, or one that cannot be serialised, is still held."""

    def setUp(self):
        super().setUp()
        self.strategy = MagicMock()
        self.strategy.current_timestamp = 1234567890

    @staticmethod
    def held(executor):
        return [(o["client_order_id"], o["executed_amount_base"]) for o in executor._held_position_orders]

    def test_a_forced_stop_holds_every_order_once(self):
        executor = OrderExecutor(self.strategy, a_config(), update_interval=1.0)
        executor._partial_filled_orders = [TrackedOrder("dropped"), an_order_without_json("partial", Decimal("0.4"))]
        executor._order = an_order_without_json("current", Decimal("0.6"), is_filled=True)

        executor.force_stop_with_position_hold()

        self.assertEqual(CloseType.POSITION_HOLD, executor.close_type)
        self.assertEqual([("dropped", "0"), ("partial", "0.4"), ("current", "0.6")], self.held(executor))
        # The fee of an order that is gone is not known, so its record does not mention one.
        self.assertEqual(
            [None, 0.04, 0.06], [o.get("cumulative_fee_paid_quote") for o in executor._held_position_orders])
        # A second snapshot finds the same orders and adds none of them again.
        self.assertEqual(3, len(executor._collect_held_position_orders()))

    async def test_an_executor_with_nothing_left_to_place_holds_its_fills(self):
        executor = OrderExecutor(self.strategy, a_config(), update_interval=1.0)
        executor._status = RunnableStatus.RUNNING
        executor._partial_filled_orders = [an_order_without_json("partial", Decimal("1"))]

        await executor.control_task()

        self.strategy.buy.assert_not_called()
        self.assertEqual(RunnableStatus.TERMINATED, executor.status)
        self.assertEqual(CloseType.POSITION_HOLD, executor.close_type)
        self.assertEqual([("partial", "1")], self.held(executor))


class TestThePositionOfAnOrderThatCannotBeSerialised(ExecutorOnAConnectorTestCase):
    """The position reads its amounts and its fee from the snapshot, so all three must survive."""

    async def assert_position_keeps_amounts_and_fee(self, end):
        executor = self.a_running_executor()
        await self.poll(executor)
        order = self.track("OID-BUY-1")
        await self.update("OID-BUY-1", OrderState.OPEN)
        self.fill("OID-BUY-1", Decimal("0.4"))
        order.to_json = MagicMock(side_effect=RuntimeError("this order cannot be serialised"))

        await end(executor)

        self.assertEqual(RunnableStatus.TERMINATED, executor.status)
        self.assertEqual(CloseType.POSITION_HOLD, executor.close_type)
        order.to_json.assert_called()
        position = PositionHold("binance", "ETH-USDT", TradeType.BUY)
        position.add_orders_from_executor(executor.executor_info)
        self.assertEqual(Decimal("0.4"), position.net_amount_base)
        self.assertEqual(Decimal("40"), position.volume_traded_quote)
        self.assertEqual(Decimal("0.04"), position.cum_fees_quote)

    async def test_after_the_last_retry(self):
        async def exhaust_the_retries(executor):
            executor._current_retries = executor._max_retries
            await self.update("OID-BUY-1", OrderState.FAILED)
            await self.poll(executor)

        await self.assert_position_keeps_amounts_and_fee(exhaust_the_retries)

    async def test_after_a_forced_stop(self):
        async def force(executor):
            await self.update("OID-BUY-1", OrderState.CANCELED)
            executor.force_stop_with_position_hold()

        await self.assert_position_keeps_amounts_and_fee(force)

    async def test_after_the_completion_of_its_replacement(self):
        """The completed order is held together with the earlier one, broken or gone."""
        def broken(tracked):
            tracked.order.to_json = MagicMock(side_effect=RuntimeError("this order cannot be serialised"))

        def gone(tracked):
            tracked.order = None

        for damage, amount, fee in ((broken, "0.4", 0.04), (gone, "0", None)):
            with self.subTest(damage.__name__):
                self.connect(ExchangePyBase)
                self.strategy.cancel.reset_mock()
                executor = self.a_running_executor()
                await self.poll(executor)
                self.track("OID-BUY-1")
                await self.update("OID-BUY-1", OrderState.OPEN)
                self.fill("OID-BUY-1", Decimal("0.4"))
                executor.renew_order()
                self.strategy.cancel.assert_called_once()
                await self.update("OID-BUY-1", OrderState.CANCELED)
                await self.poll(executor)
                self.assertEqual({"OID-BUY-1": Decimal("1"), "OID-BUY-2": Decimal("0.6")}, self.placed)
                damage(executor._partial_filled_orders[0])

                self.track("OID-BUY-2")
                self.fill("OID-BUY-2", Decimal("0.6"))
                await self.update("OID-BUY-2", OrderState.FILLED)

                self.assertEqual(RunnableStatus.TERMINATED, executor.status)
                self.assertEqual(CloseType.POSITION_HOLD, executor.close_type)
                self.assertEqual([("OID-BUY-2", "0.6"), ("OID-BUY-1", amount)], self.held(executor))
                self.assertEqual(
                    [0.04, fee], [o.get("cumulative_fee_paid_quote") for o in executor._held_position_orders])


class TestTheFeeOfAHeldGatewayOrder(ExecutorOnAConnectorTestCase):
    """GatewayInFlightOrder.to_json does not mention the fee, and the position takes that for zero."""

    async def a_held_record(self, fee_token):
        self.connect(Gateway)
        executor = self.a_running_executor()
        await self.poll(executor)
        order = GatewayInFlightOrder(
            client_order_id="OID-BUY-1",
            trading_pair="ETH-USDT",
            order_type=OrderType.AMM_SWAP,
            trade_type=TradeType.BUY,
            creation_timestamp=1000.0,
            price=Decimal("100"),
            amount=Decimal("1"),
        )
        self.assertNotIn("cumulative_fee_paid_quote", order.to_json())
        self.tracker.start_tracking_order(order)
        await self.update("OID-BUY-1", OrderState.OPEN)
        self.fill("OID-BUY-1", Decimal("1"), fee_token=fee_token)
        await self.update("OID-BUY-1", OrderState.FILLED)
        self.assertEqual(CloseType.POSITION_HOLD, executor.close_type)
        self.assertEqual([("OID-BUY-1", "1")], self.held(executor))
        return executor._held_position_orders[0]

    async def test_a_known_fee_is_recorded(self):
        self.assertEqual(0.04, (await self.a_held_record("USDT"))["cumulative_fee_paid_quote"])

    async def test_a_fee_without_a_rate_is_not_recorded_as_zero(self):
        with patch.object(TradeFeeBase, "_get_exchange_rate", side_effect=ValueError("no rate")):
            self.assertNotIn("cumulative_fee_paid_quote", await self.a_held_record("SOL"))


class TestShutdownWithAnIndeterminateOrder(ExecutorOnAConnectorTestCase):
    """Neither open nor filled — usually a created event that never arrived.

    Owner decision D2: the executor keeps such an order, and no number of polls releases
    it. Only a bot-level stop (`ExecutorOrchestrator.stop`) waits a bounded time, then
    stops the executor and records every fill that is known.
    """

    def setUp(self):
        super().setUp()
        self.recorder = MagicMock(spec=MarketsRecorder)
        self.recorder.get_all_executors.return_value = []
        self.recorder.get_all_positions.return_value = []
        get_instance = patch.object(MarketsRecorder, "get_instance", return_value=self.recorder)
        get_instance.start()
        self.addCleanup(get_instance.stop)

    async def stop_the_bot(self, executor):
        """Stop the orchestrator; each second it waits, the executor is polled once."""
        orchestrator = ExecutorOrchestrator(strategy=self.strategy)
        orchestrator.active_executors["main"].append(executor)
        statuses = []

        async def one_poll(_):
            await self.poll(executor)
            statuses.append(executor.status)

        with patch("hummingbot.strategy_v2.executors.executor_orchestrator.asyncio.sleep", new=one_poll):
            await orchestrator.stop()

        # It waited, the executor held on to the order all the while, and the wait was bounded.
        self.assertEqual({RunnableStatus.SHUTTING_DOWN}, set(statuses))
        self.assertLessEqual(len(statuses), 30)
        self.assertEqual(RunnableStatus.TERMINATED, executor.status)

    async def test_it_waits_before_forcing(self):
        """The executor never forces: it still waits long after upstream's twelve polls."""
        executor = self.a_running_executor()
        await self.poll(executor)
        executor.early_stop()

        await self.poll(executor, MANY_POLLS)

        self.assertEqual(RunnableStatus.SHUTTING_DOWN, executor.status)
        self.assertIsNone(executor.close_type)
        self.assertEqual("OID-BUY-1", executor._order.order_id)
        self.assertEqual(["OID-BUY-1"], list(self.placed))
        self.assertEqual(1, len(self.events.get_listeners(MarketEvent.BuyOrderCreated)))

    async def test_it_force_stops_once_the_bound_is_reached(self):
        """The bound is the bot-level stop's, and the stored record still names the order."""
        executor = self.a_running_executor()
        await self.poll(executor)

        await self.stop_the_bot(executor)

        self.assertEqual(CloseType.FAILED, executor.close_type)
        self.assertEqual("OID-BUY-1", executor.executor_info.custom_info["order_id"])
        self.recorder.store_or_update_executor.assert_called_once_with(executor)
        self.recorder.update_or_store_position.assert_not_called()

    async def test_forcing_still_carries_any_known_fills(self):
        executor = self.a_running_executor()
        await self.poll(executor)
        self.track("OID-BUY-1")
        self.fill("OID-BUY-1", Decimal("0.2"))
        await self.update("OID-BUY-1", OrderState.CANCELED)
        await self.poll(executor)
        self.assertEqual({"OID-BUY-1": Decimal("1"), "OID-BUY-2": Decimal("0.8")}, self.placed)

        await self.stop_the_bot(executor)

        self.assertEqual(CloseType.POSITION_HOLD, executor.close_type)
        self.assertEqual(["OID-BUY-1"], [order["client_order_id"] for order in executor._held_position_orders])
        self.recorder.store_or_update_executor.assert_called_once_with(executor)
        self.recorder.update_or_store_position.assert_called_once()
        position = self.recorder.update_or_store_position.call_args.args[0]
        self.assertEqual(("main", "BUY"), (position.controller_id, position.side))
        self.assertEqual(Decimal("0.2"), position.amount)
        self.assertEqual(Decimal("20"), position.volume_traded_quote)
        self.assertEqual(Decimal("0.04"), position.cum_fees_quote)

    async def test_forcing_carries_the_fills_of_an_order_without_an_answer(self):
        cases = {
            "lost": lambda: self.lose("OID-BUY-1"),
            "in an unknown state": lambda: self.update("OID-BUY-1", OrderState.PENDING_APPROVAL),
        }
        for name, become in cases.items():
            with self.subTest(name):
                self.connect(ExchangePyBase)
                self.recorder.reset_mock()
                executor = self.a_running_executor()
                await self.poll(executor)
                self.track("OID-BUY-1")
                await self.update("OID-BUY-1", OrderState.OPEN)
                self.fill("OID-BUY-1", Decimal("0.2"))
                await become()

                await self.stop_the_bot(executor)

                self.assertEqual(CloseType.POSITION_HOLD, executor.close_type)
                self.assertEqual([("OID-BUY-1", "0.2")], self.held(executor))
                self.recorder.update_or_store_position.assert_called_once()
                position = self.recorder.update_or_store_position.call_args.args[0]
                self.assertEqual(Decimal("0.2"), position.amount)
                self.assertEqual(Decimal("0.04"), position.cum_fees_quote)

    async def test_an_order_in_an_unknown_state_is_kept_after_the_tracker_forgot_it(self):
        """The tracker keeps such an order for 30 seconds. After that no update can reach it."""
        executor = self.a_running_executor()
        await self.poll(executor)
        order = self.track("OID-BUY-1")
        await self.update("OID-BUY-1", OrderState.OPEN)
        self.fill("OID-BUY-1", Decimal("0.4"))
        await self.update("OID-BUY-1", OrderState.PENDING_APPROVAL)
        self.tracker._cached_orders.clear()
        self.assertIsNone(self.tracker.fetch_order("OID-BUY-1"))

        with patch.object(executor.logger(), "warning") as warning:
            await self.poll(executor, MANY_POLLS)
        self.assertEqual(5, warning.call_count)  # 150 seconds, one every 30
        self.assertEqual(RunnableStatus.RUNNING, executor.status)
        self.assertIs(order, executor._order.order)
        self.assertEqual(Decimal("0.4"), executor.executed_amount_base)
        self.assertEqual(0, executor._current_retries)
        self.assertEqual(["OID-BUY-1"], list(self.placed))

        await self.stop_the_bot(executor)

        self.assertEqual(CloseType.POSITION_HOLD, executor.close_type)
        self.assertEqual([("OID-BUY-1", "0.4")], self.held(executor))
        self.recorder.update_or_store_position.assert_called_once()
        position = self.recorder.update_or_store_position.call_args.args[0]
        self.assertEqual(Decimal("0.4"), position.amount)
        self.assertEqual(Decimal("0.04"), position.cum_fees_quote)


class TestEarlyStop(IsolatedAsyncioWrapperTestCase):
    def setUp(self):
        super().setUp()
        self.strategy = MagicMock()
        self.strategy.current_timestamp = 1234567890

    def test_keep_position_false_warns_because_it_cannot_unwind(self):
        """OrderExecutor does not unwind fills — that is a position executor's job — so
        asking it to is a request it cannot honour, and it says so rather than quietly
        dropping the quantity."""
        executor = OrderExecutor(self.strategy, a_config(), update_interval=1.0)

        with patch.object(OrderExecutor, "logger") as logger:
            executor.early_stop(keep_position=False)

            self.assertTrue(logger.return_value.warning.called)
