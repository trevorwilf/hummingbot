"""HB-8.2: a cancellation that ended without success is repeated after a short pause, and not after a minute.

The strategy with its order tracker, the order executor and the NonKYC connector are real, and so is the pause. The
exchange is the fake one of test_nonkyc_cancelling, and the test moves the clock by which the strategy measures the pause.
"""
import asyncio
import time
from decimal import Decimal
from test.hummingbot.connector.exchange.nonkyc.test_nonkyc_cancelling import NOT_FOUND, _CancellingTestCase
from test.hummingbot.connector.exchange.nonkyc.test_nonkyc_fill_recovery import NOW, PAIR
from test.hummingbot.strategy_v2.executors.order_executor.test_terminal_exposure import a_config
from unittest.mock import AsyncMock, MagicMock, patch

from hummingbot.core.data_type.in_flight_order import OrderState, OrderUpdate
from hummingbot.strategy.strategy_v2_base import StrategyV2Base
from hummingbot.strategy_v2.executors.arbitrage_executor.arbitrage_executor import ArbitrageExecutor
from hummingbot.strategy_v2.executors.arbitrage_executor.data_types import ArbitrageExecutorConfig
from hummingbot.strategy_v2.executors.data_types import ConnectorPair
from hummingbot.strategy_v2.executors.executor_orchestrator import ExecutorOrchestrator
from hummingbot.strategy_v2.executors.order_executor.data_types import ExecutionStrategy
from hummingbot.strategy_v2.executors.order_executor.order_executor import OrderExecutor
from hummingbot.strategy_v2.models.executors import TrackedOrder


class TestRepeatingACancellation(_CancellingTestCase):

    def setUp(self):
        super().setUp()
        self.seconds = 1000.0
        # Only the name in the module of the strategy: the event loop needs the real clock.
        clock = patch("hummingbot.strategy.strategy_v2_base.time",
                      MagicMock(wraps=time, monotonic=lambda: self.seconds))
        no_sleep = patch.object(OrderExecutor, "_sleep", new_callable=AsyncMock)
        for patcher in (clock, no_sleep):
            patcher.start()
            self.addCleanup(patcher.stop)

    def stop_an_executor(self):
        """An order that the exchange lists as active, and its executor, which has just been told to stop. The clock of
        the strategy stands still from here on, as it does while the bot stops."""
        self.track_with_status(1, "Active")
        with patch("hummingbot.strategy.strategy_v2_base.ExecutorOrchestrator"):
            self.strategy = StrategyV2Base({"nonkyc": self.ex})
        self.strategy._set_current_timestamp(NOW)
        self.strategy.order_tracker._set_current_timestamp(NOW)
        self.executor = OrderExecutor(self.strategy, a_config(
            connector_name="nonkyc", trading_pair=PAIR, amount=Decimal("10"), price=Decimal("10"),
            execution_strategy=ExecutionStrategy.LIMIT))
        self.executor._order = TrackedOrder("c-1")
        self.executor.early_stop()

    async def ask_again(self, after=5.0):
        """One round of the executor. While it stops, it asks for the cancellation in each of them, and there is one
        every five seconds. The orchestrator waits for 20 seconds in all."""
        self.seconds += after
        await self.executor.control_task()
        await self.finish_the_requests()

    async def finish_the_requests(self):
        for _ in range(3):
            await self.let_the_tracker_finish()

    async def test_a_refused_cancellation_is_repeated_after_a_pause(self):
        # The order is so new that the exchange cannot cancel it yet. It says that it does not find it (20002).
        self.stop_an_executor()
        self.exchange.cancel_answers["EX-1"] = NOT_FOUND
        may_answer = asyncio.Event()
        self.exchange.on_cancel = lambda _: may_answer.wait()

        for _ in range(3):
            await self.ask_again()
        self.assertEqual(["EX-1"], self.exchange.cancels)  # no second request while the first one is under way

        may_answer.set()
        await self.finish_the_requests()
        self.assert_waits()
        await self.ask_again(after=1.0)
        self.assertEqual(["EX-1"], self.exchange.cancels)  # not without the pause

        await self.ask_again(after=4.0)
        self.assertEqual(["EX-1"] * 2, self.exchange.cancels)
        self.assert_waits()

        self.set_order_status("Cancelled", "0")
        await self.ask_again()
        self.assertEqual(["EX-1"] * 3, self.exchange.cancels)
        self.assert_cancelled_once("c-1")

    async def test_a_request_that_takes_more_than_a_minute_is_not_repeated_meanwhile(self):
        # With other connectors it can wait that long for the rate limit. The order tracker forgets it after a minute.
        self.stop_an_executor()
        self.exchange.cancel_answers["EX-1"] = NOT_FOUND
        may_answer = asyncio.Event()
        self.exchange.on_cancel = lambda _: may_answer.wait()
        await self.ask_again()

        self.strategy.order_tracker._set_current_timestamp(NOW + 61)
        await self.ask_again(after=61.0)
        self.assertEqual(["EX-1"], self.exchange.cancels)

        # The cancellation of another order removes everything from the order tracker that is older than a minute
        self.assertTrue(self.strategy.order_tracker.check_and_track_cancel("c-2"))
        self.assertNotIn("c-1", self.strategy.order_tracker.in_flight_cancels)
        may_answer.set()
        await self.finish_the_requests()
        self.assert_waits()
        await self.ask_again(after=1.0)
        self.assertEqual(["EX-1"], self.exchange.cancels)  # not without the pause

        await self.ask_again(after=4.0)
        self.assertEqual(["EX-1"] * 2, self.exchange.cancels)

    async def test_a_cancellation_that_counts_as_a_miss_is_repeated_after_a_minute(self):
        # Other connectors give an order up after a few cancellations that did not find it.
        self.stop_an_executor()
        self.exchange.cancel_answers["EX-1"] = NOT_FOUND

        def count_a_miss(_):
            self.ex._order_tracker._order_not_found_records["c-1"] += 1

        self.exchange.on_cancel = count_a_miss
        for _ in range(3):
            await self.ask_again()
        self.assertEqual(["EX-1"], self.exchange.cancels)

        self.strategy.order_tracker._set_current_timestamp(NOW + 61)
        await self.ask_again()
        self.assertEqual(["EX-1"] * 2, self.exchange.cancels)

    async def test_a_connector_that_only_queues_the_request_gets_no_second_one(self):
        self.stop_an_executor()
        queue = self.ex._execute_order_cancel = AsyncMock(return_value=None)
        for _ in range(3):
            await self.ask_again()
        queue.assert_awaited_once()

    def an_order_on_two_exchanges(self):
        """Both exchanges have an open order, and both orders have the same client order ID."""
        self.track_with_status(1, "Active")
        first, first_exchange = self.ex, self.exchange
        first._api_post = first_exchange.post  # otherwise it posts to the exchange that the test has made last
        self.start_over()
        self.track_with_status(1, "Active")
        self.connectors, self.exchanges = {"nonkyc": first, "other": self.ex}, (first_exchange, self.exchange)
        with patch("hummingbot.strategy.strategy_v2_base.ExecutorOrchestrator"):
            self.strategy = StrategyV2Base(self.connectors)
        self.strategy._set_current_timestamp(NOW)
        self.strategy.order_tracker._set_current_timestamp(NOW)

    async def cancel_on_both(self, after=0.0):
        self.seconds += after
        for connector_name in self.connectors:
            self.strategy.cancel(connector_name, PAIR, "c-1")
        await self.finish_the_requests()

    def assert_requests(self, *counts):
        """How many cancellations each of the two exchanges has got."""
        self.assertEqual([["EX-1"] * count for count in counts], [exchange.cancels for exchange in self.exchanges])

    async def test_a_stop_cancels_on_both_exchanges_when_their_orders_have_one_id(self):
        # The tracker of the strategy knows only the order ID. It held the second request back.
        self.an_order_on_two_exchanges()
        executor = ArbitrageExecutor(self.strategy, ArbitrageExecutorConfig(
            id="arbitrage", timestamp=NOW, order_amount=Decimal("10"), min_profitability=Decimal("0.01"),
            buying_market=ConnectorPair(connector_name="nonkyc", trading_pair=PAIR),
            selling_market=ConnectorPair(connector_name="other", trading_pair=PAIR)))
        executor.buy_order.order_id = executor.sell_order.order_id = "c-1"
        executor.register_events()
        with patch("hummingbot.strategy_v2.executors.executor_orchestrator.MarketsRecorder"):
            orchestrator = ExecutorOrchestrator(self.strategy)
            orchestrator.active_executors["main"] = [executor]
            await orchestrator.stop()
        await self.finish_the_requests()

        self.assert_requests(1, 1)

    async def test_each_exchange_has_its_own_pause_for_one_order_id(self):
        self.an_order_on_two_exchanges()
        await self.cancel_on_both()
        await self.cancel_on_both(after=1.0)
        self.assert_requests(1, 1)

        await self.cancel_on_both(after=1.5)  # neither order has ended
        self.assert_requests(2, 2)

        # One of them waits for its answer now. That holds back only its own next request.
        may_answer = asyncio.Event()
        self.exchanges[0].on_cancel = lambda _: may_answer.wait()
        await self.cancel_on_both(after=2.5)
        await self.cancel_on_both(after=2.5)
        self.assert_requests(3, 4)
        may_answer.set()
        await self.finish_the_requests()

    async def test_two_connectors_that_only_queue_a_request_get_one_each_for_one_order_id(self):
        self.an_order_on_two_exchanges()
        queues = []
        for connector in self.connectors.values():
            connector._execute_order_cancel = AsyncMock(return_value=None)
            queues.append(connector._execute_order_cancel)
        for _ in range(3):
            await self.cancel_on_both(after=5.0)
        for queue in queues:
            queue.assert_awaited_once()

        self.strategy.order_tracker._set_current_timestamp(NOW + 61)
        await self.cancel_on_both()
        self.assertEqual([2, 2], [queue.await_count for queue in queues])

    async def test_the_end_of_one_order_does_not_repeat_the_cancellation_of_the_other(self):
        # The order tracker removes its note when an order with this ID ends, and does not ask on which exchange.
        self.an_order_on_two_exchanges()
        for connector in self.connectors.values():
            connector._execute_order_cancel = AsyncMock(return_value=None)
        await self.cancel_on_both()

        await self.connectors["nonkyc"]._order_tracker._process_order_update(OrderUpdate(
            trading_pair=PAIR, update_timestamp=NOW, new_state=OrderState.CANCELED, client_order_id="c-1",
            exchange_order_id="EX-1"))
        self.assertNotIn("c-1", self.strategy.order_tracker.in_flight_cancels)
        queue = self.connectors["other"]._execute_order_cancel
        for _ in range(3):
            self.strategy.cancel("other", PAIR, "c-1")
            await self.finish_the_requests()
        queue.assert_awaited_once()

        self.strategy.order_tracker._set_current_timestamp(NOW + 61)
        self.strategy.cancel("other", PAIR, "c-1")
        await self.finish_the_requests()
        self.assertEqual(2, queue.await_count)

    async def test_a_repeated_cancellation_that_counts_as_a_miss_has_its_own_minute(self):
        # The first exchange was asked ten seconds before the second one, so its note expires first. After that the note
        # about the first request to the second exchange came back in place of the one about the repeated request.
        self.an_order_on_two_exchanges()
        self.exchanges[1].cancel_answers["EX-1"] = NOT_FOUND

        async def cancel(connector_name, seconds):
            self.seconds += 5.0
            self.strategy.order_tracker._set_current_timestamp(NOW + seconds)
            self.strategy.cancel(connector_name, PAIR, "c-1")
            await self.finish_the_requests()

        await cancel("nonkyc", 0)
        await cancel("other", 10)
        self.assert_requests(1, 1)

        def count_a_miss(_):
            self.connectors["other"]._order_tracker._order_not_found_records["c-1"] += 1

        self.exchanges[1].on_cancel = count_a_miss
        await cancel("other", 61)
        self.assert_requests(1, 2)
        for seconds in (65, 71, 120):
            await cancel("other", seconds)
        self.assert_requests(1, 2)

        await cancel("other", 122)
        self.assert_requests(1, 3)
