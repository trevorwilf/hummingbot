from test.isolated_asyncio_wrapper_test_case import IsolatedAsyncioWrapperTestCase
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from hummingbot.client.command.exit_command import ExitCommand
from hummingbot.client.config.client_config_map import ClientConfigMap
from hummingbot.core.trading_core import TradingCore


class ExitCommandRecorderTests(IsolatedAsyncioWrapperTestCase):
    def setUp(self):
        super().setUp()
        self.recorder = Mock()
        with patch("hummingbot.core.gateway.gateway_http_client.GatewayHttpClient.start_monitor"):
            self.core = TradingCore(ClientConfigMap())
        self.core._gateway_monitor = None
        self.core._is_running = True
        self.core.markets_recorder = self.recorder
        self.core.cancel_outstanding_orders = AsyncMock(return_value=True)
        self.core.stop_clock = AsyncMock(return_value=True)
        self.app = SimpleNamespace(
            trading_core=self.core, notify=Mock(), app=Mock(), mqtt_stop=Mock(), _in_start_check=False
        )
        sleep = patch("hummingbot.client.command.exit_command.asyncio.sleep", new_callable=AsyncMock)
        sleep.start()
        self.addCleanup(sleep.stop)

    async def test_successful_exit_keeps_recorder_until_cancellation_and_clock_stop(self):
        order = []

        async def cancel():
            self.assertIs(self.recorder, self.core.markets_recorder)
            self.recorder.stop.assert_not_called()
            order.append("cancel")
            return True

        async def stop_clock():
            self.recorder.stop.assert_not_called()
            order.append("clock")
            return True

        self.core.cancel_outstanding_orders.side_effect = cancel
        self.core.stop_clock.side_effect = stop_clock
        self.recorder.stop.side_effect = lambda: order.append("recorder")
        self.app.app.exit.side_effect = lambda: order.append("exit")

        await ExitCommand.exit_loop(self.app)

        self.assertEqual(["cancel", "clock", "recorder", "exit"], order)
        self.recorder.stop.assert_called_once_with()
        self.assertIsNone(self.core.markets_recorder)
        self.app.mqtt_stop.assert_called_once_with()

    async def test_failed_cancellation_aborts_exit_without_closing_recorder(self):
        self.core.cancel_outstanding_orders.return_value = False

        await ExitCommand.exit_loop(self.app)

        self.recorder.stop.assert_not_called()
        self.assertIs(self.recorder, self.core.markets_recorder)
        self.core.stop_clock.assert_not_awaited()
        self.app.app.exit.assert_not_called()
        self.app.mqtt_stop.assert_not_called()
        self.assertIn("Failed to cancel", self.app.notify.call_args.args[0])

    async def test_forced_exit_closes_recorder_without_canceling_orders(self):
        await ExitCommand.exit_loop(self.app, force=True)

        self.core.cancel_outstanding_orders.assert_not_awaited()
        self.recorder.stop.assert_called_once_with()
        self.assertIsNone(self.core.markets_recorder)
        self.app.app.exit.assert_called_once_with()

    async def test_exit_without_recorder_still_completes(self):
        self.core.markets_recorder = None

        await ExitCommand.exit_loop(self.app)

        self.recorder.stop.assert_not_called()
        self.app.app.exit.assert_called_once_with()
