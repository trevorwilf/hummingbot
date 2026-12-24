import asyncio
from test.isolated_asyncio_wrapper_test_case import IsolatedAsyncioWrapperTestCase
from test.logger_mixin_for_test import LoggerMixinForTest
from unittest.mock import Mock

from hummingbot.strategy_v2.models.base import RunnableStatus
from hummingbot.strategy_v2.runnable_base import RunnableBase


class TestRunnableBase(IsolatedAsyncioWrapperTestCase, LoggerMixinForTest):
    def setUp(self):
        self.component = RunnableBase(update_interval=0.1)
        self.set_loggers(loggers=[self.component.logger()])

    async def test_start_and_stop_executor(self):
        self.component.start()
        self.assertEqual(RunnableStatus.RUNNING, self.component.status)
        self.component.stop()
        self.assertEqual(RunnableStatus.TERMINATED, self.component.status)

    async def test_executor_raises_exception(self):
        async def raise_exception():
            raise Exception("Test")

        self.component.control_task = raise_exception
        self.component.start()
        await asyncio.sleep(0.05)
        self.is_logged("Test", "error")

    async def test_on_stop_is_called_at_the_end_of_the_loop_unless_it_is_deferred(self):
        for is_deferred, calls in ((False, 1), (True, 0)):
            with self.subTest(is_deferred=is_deferred):
                component = RunnableBase(update_interval=0.01)
                component.on_stop = Mock()
                component.is_on_stop_deferred = is_deferred
                component.start()
                component.stop()

                await component.control_loop_task

                self.assertEqual(calls, component.on_stop.call_count)
