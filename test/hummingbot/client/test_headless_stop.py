import asyncio
import signal
from pathlib import Path
from test.isolated_asyncio_wrapper_test_case import IsolatedAsyncioWrapperTestCase
from unittest.mock import AsyncMock, MagicMock, patch

from hummingbot.client.hummingbot_application import HummingbotApplication


class HeadlessStopTest(IsolatedAsyncioWrapperTestCase):
    """Docker sends SIGTERM and kills the bot some seconds later. Until then its orders have to be cancelled and its
    books closed, and the process has to end by itself: the API verifies a stop only with the exit code 0."""

    def setUp(self):
        super().setUp()
        self.app = MagicMock()
        self.app.trading_core.shutdown = AsyncMock()

    async def test_sigterm_shuts_the_bot_down_and_ends_the_run(self):
        with patch.object(asyncio.get_running_loop(), "add_signal_handler") as add_signal_handler:
            running = asyncio.ensure_future(HummingbotApplication.run_headless(self.app))
            await asyncio.sleep(0.05)
        self.assertFalse(running.done())
        self.app.trading_core.shutdown.assert_not_awaited()
        (received, handler), _ = add_signal_handler.call_args
        self.assertEqual(signal.SIGTERM, received)

        handler()
        await asyncio.wait_for(running, 1)

        self.app.trading_core.shutdown.assert_awaited_once_with()

    async def test_a_bot_without_signals_runs_on(self):
        with patch.object(asyncio.get_running_loop(), "add_signal_handler", side_effect=NotImplementedError):
            running = asyncio.ensure_future(HummingbotApplication.run_headless(self.app))
            await asyncio.sleep(0.05)
        self.assertFalse(running.done())
        running.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await running

    def test_the_image_starts_the_bot_in_place_of_the_shell(self):
        dockerfile = (Path(__file__).resolve().parents[3] / "Dockerfile").read_text(encoding="utf-8")
        commands = [line for line in dockerfile.splitlines() if line.startswith("CMD ")]
        self.assertEqual(1, len(commands))
        self.assertIn("&& exec ./bin/hummingbot_quickstart.py ", commands[0])
