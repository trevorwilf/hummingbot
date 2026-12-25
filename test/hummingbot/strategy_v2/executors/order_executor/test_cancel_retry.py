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

from hummingbot.strategy.strategy_v2_base import StrategyV2Base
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
