import asyncio
import signal
import subprocess
import sys
import unittest
from pathlib import Path
from test.hummingbot.core.test_trading_core_stop import StandInConnector
from test.isolated_asyncio_wrapper_test_case import IsolatedAsyncioWrapperTestCase
from unittest.mock import AsyncMock, Mock, patch

from prompt_toolkit.application import create_app_session
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.layout import Layout, Window
from prompt_toolkit.output import DummyOutput

from hummingbot.client.config.client_config_map import ClientConfigMap
from hummingbot.client.config.config_helpers import ClientConfigAdapter
from hummingbot.client.hummingbot_application import HummingbotApplication
from hummingbot.strategy.strategy_v2_base import StrategyV2Base

REPO_ROOT = Path(__file__).resolve().parents[3]


class Terminal(DummyOutput):
    """The user interface takes the whole screen. At its end it has to give it back."""

    def __init__(self):
        self.times_taken = 0
        self.is_taken = False

    def enter_alternate_screen(self):
        self.times_taken += 1
        self.is_taken = True

    def quit_alternate_screen(self):
        self.is_taken = False


class StopSignalTestCase(IsolatedAsyncioWrapperTestCase):
    """The application and its trading core are the real ones. No test sends a signal: it calls what the application has
    registered for it, because Windows has no signal handlers in its event loop."""

    def setUp(self):
        super().setUp()
        for target in ("hummingbot.core.trading_core.RateOracle",
                       "hummingbot.core.connector_manager.RateOracle",
                       "hummingbot.core.gateway.gateway_http_client.GatewayHttpClient.start_monitor",
                       "hummingbot.client.hummingbot_application.TradingPairFetcher"):
            self.start_patch(patch(target))
        self.start_patch(patch.object(HummingbotApplication, "_main_app", None))
        self.handlers = {}
        self.start_patch(patch.object(self.local_event_loop, "add_signal_handler", self.handlers.__setitem__))

    def start_patch(self, patcher):
        patcher.start()
        self.addCleanup(patcher.stop)

    def create_bot(self, headless_mode):
        self.handlers.clear()
        self.terminal = Terminal()
        self.bot = HummingbotApplication._main_app = HummingbotApplication(
            client_config_map=ClientConfigAdapter(ClientConfigMap()), headless_mode=headless_mode)
        self.core = self.bot.trading_core
        self.core._gateway_monitor = None
        self.core.LATE_FILLS_TIMEOUT = 0.1
        if headless_mode:
            self.bot.client_config_map.mqtt_bridge.mqtt_autostart = True  # not before, or it would start the bridge
        else:
            self.bot.app.did_start_ui = Mock()  # it takes the logging of the whole process over
            self.bot.app.layout = Layout(Window())

    def start_trading(self):
        """A strategy runs, with two open orders."""
        self.steps = []
        self.strategy = self.core.strategy = Mock(spec=StrategyV2Base)
        self.strategy.on_stop = AsyncMock()
        self.core._strategy_running = True
        self.connector = StandInConnector("nonkyc", self.steps.append, ["OID1", "OID2"])
        self.core.connector_manager.connectors["nonkyc"] = self.connector
        self.recorder = self.core.markets_recorder = Mock()
        self.core.clock = Mock()
        self.core._is_running = True

    async def run_bot(self):
        with create_pipe_input() as keyboard, create_app_session(input=keyboard, output=self.terminal):
            await self.bot.run()

    async def start_run(self):
        running = asyncio.ensure_future(self.run_bot())
        await self.wait_until(
            lambda: signal.SIGTERM in self.handlers and self.terminal.is_taken is not self.bot.headless_mode)
        await asyncio.sleep(0.02)
        self.assertFalse(running.done())
        return running

    def send_signal(self):
        self.handlers[signal.SIGTERM]()

    async def wait_until(self, condition):
        async def poll():
            while not condition():
                await asyncio.sleep(0.01)

        await asyncio.wait_for(poll(), 5)

    async def assert_ends(self, running):
        """The run returns without an error, so that the process ends with code 0."""
        self.assertIsNone(await asyncio.wait_for(running, 10))
        self.assertFalse(self.terminal.is_taken)
        self.assertTrue(self.core.stop_record.stop_complete)

    def assert_stopped_once(self):
        self.strategy.on_stop.assert_awaited_once_with()
        self.assertEqual(
            ["cancel nonkyc", "OrderCancelledEvent", "OrderCancelledEvent", "remove nonkyc", "closed nonkyc"],
            self.steps)
        self.recorder.stop.assert_called_once_with()
        self.assertEqual({}, self.core.connectors)
        self.assertEqual([], self.core.stop_record.in_flight_orders)


class HeadlessStopTest(StopSignalTestCase):
    """Docker sends SIGTERM and kills the bot some seconds later. Until then its orders have to be cancelled and its
    books closed, and the process has to end by itself: the API verifies a stop only with the exit code 0."""

    async def test_sigterm_shuts_the_bot_down_and_ends_the_run(self):
        self.create_bot(headless_mode=True)
        with patch.object(self.core, "shutdown", AsyncMock()) as shutdown:
            with patch.object(asyncio.get_running_loop(), "add_signal_handler") as add_signal_handler:
                running = asyncio.ensure_future(self.bot.run())
                await asyncio.sleep(0.05)
            self.assertFalse(running.done())
            shutdown.assert_not_awaited()
            (received, handler), _ = add_signal_handler.call_args
            self.assertEqual(signal.SIGTERM, received)

            handler()
            await asyncio.wait_for(running, 1)

            shutdown.assert_awaited_once_with()

    async def test_a_bot_without_signals_runs_on(self):
        def refuse(received, handler):
            if received == signal.SIGTERM:  # the user interface listens for the size of its window too
                raise NotImplementedError

        for headless_mode in (True, False):
            with self.subTest(headless_mode=headless_mode):
                self.create_bot(headless_mode)
                with patch.object(asyncio.get_running_loop(), "add_signal_handler", side_effect=refuse):
                    running = asyncio.ensure_future(self.run_bot())
                    await asyncio.sleep(0.05)
                self.assertFalse(running.done())
                running.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await running

    def test_the_image_starts_the_bot_in_place_of_the_shell(self):
        dockerfile = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
        commands = [line for line in dockerfile.splitlines() if line.startswith("CMD ")]
        self.assertEqual(1, len(commands))
        self.assertIn("&& exec ./bin/hummingbot_quickstart.py ", commands[0])


class StopSignalTest(StopSignalTestCase):
    """HB-9.1: the signal ends a bot with and without the user interface, whatever it does at that moment."""

    async def test_before_a_strategy_runs(self):
        for headless_mode in (True, False):
            with self.subTest(headless_mode=headless_mode):
                self.create_bot(headless_mode)
                running = await self.start_run()

                self.send_signal()

                await self.assert_ends(running)

    async def test_while_a_strategy_runs(self):
        for headless_mode in (True, False):
            with self.subTest(headless_mode=headless_mode):
                self.create_bot(headless_mode)
                self.start_trading()
                running = await self.start_run()

                self.send_signal()

                await self.assert_ends(running)
                self.assert_stopped_once()

    async def test_after_a_stop_that_has_finished(self):
        """The API stops a bot through MQTT first, and then it stops the container."""
        for headless_mode in (True, False):
            with self.subTest(headless_mode=headless_mode):
                self.create_bot(headless_mode)
                self.start_trading()
                running = await self.start_run()
                await self.bot.stop_loop()
                self.assertFalse(running.done())

                self.send_signal()

                await self.assert_ends(running)
                self.assert_stopped_once()

    async def test_while_a_stop_is_under_way(self):
        for headless_mode in (True, False):
            with self.subTest(headless_mode=headless_mode):
                self.create_bot(headless_mode)
                self.start_trading()
                exchange_answers = self.hold_the_cancellation()
                running = await self.start_run()
                self.bot.stop()
                await self.wait_until(lambda: self.steps)

                self.send_signal()
                await asyncio.sleep(0.05)
                self.assertFalse(running.done())
                self.assertEqual(["cancel nonkyc"], self.steps)

                exchange_answers.set()
                await self.assert_ends(running)
                self.assert_stopped_once()

    async def test_a_second_signal_changes_nothing(self):
        for headless_mode in (True, False):
            with self.subTest(headless_mode=headless_mode):
                self.create_bot(headless_mode)
                self.start_trading()
                exchange_answers = self.hold_the_cancellation()
                running = await self.start_run()
                with patch.object(self.core, "shutdown", wraps=self.core.shutdown) as shutdown:
                    self.send_signal()
                    self.send_signal()
                    await self.wait_until(lambda: self.steps)
                    self.send_signal()
                    exchange_answers.set()
                    await self.assert_ends(running)
                    self.send_signal()
                    await asyncio.sleep(0.05)
                shutdown.assert_called_once_with()
                self.assert_stopped_once()

    async def test_no_strategy_starts_after_the_signal(self):
        for headless_mode in (True, False):
            with self.subTest(headless_mode=headless_mode):
                self.create_bot(headless_mode)
                running = await self.start_run()
                with patch.object(self.core, "_run_start", AsyncMock(return_value=True)) as start:
                    self.send_signal()
                    self.assertFalse(await self.core.start_strategy("a_strategy"))
                    await self.assert_ends(running)
                    self.assertFalse(await self.core.start_strategy("a_strategy"))
                start.assert_not_called()

    async def test_the_signal_comes_before_the_run(self):
        """The strategy of a headless bot starts before the application runs."""
        for headless_mode in (True, False):
            with self.subTest(headless_mode=headless_mode):
                self.create_bot(headless_mode)
                self.start_trading()
                self.bot.listen_for_stop_signal()
                self.send_signal()

                await self.assert_ends(asyncio.ensure_future(self.run_bot()))
                self.assert_stopped_once()
                self.assertEqual(0, self.terminal.times_taken)

    async def test_exit_ends_the_user_interface_as_before(self):
        for is_signal_sent in (False, True):
            with self.subTest(is_signal_sent=is_signal_sent):
                self.create_bot(headless_mode=False)
                self.start_trading()
                running = await self.start_run()

                self.bot.exit()
                await self.wait_until(lambda: self.steps)
                if is_signal_sent:
                    self.send_signal()

                await self.assert_ends(running)
                self.assert_stopped_once()
                self.assertEqual(1, self.terminal.times_taken)

    def hold_the_cancellation(self):
        exchange_answers = asyncio.Event()

        async def confirm(order_ids):
            await exchange_answers.wait()
            return await self.connector.confirm(order_ids)

        self.connector.on_cancel = confirm
        return exchange_answers


# It runs in a Python of its own, because what counts is how that ends. The modules for users and groups are missing on
# Windows, and nothing here needs them.
PROGRAM = """
import asyncio
import importlib.util
import signal
import sys
import threading
from types import SimpleNamespace
from unittest.mock import Mock

sys.modules.update({name: Mock() for name in ("grp", "pwd") if importlib.util.find_spec(name) is None})
sys.path.insert(0, "bin")

import hummingbot_quickstart

case = sys.argv[1]


def block_a_thread():
    asyncio.get_running_loop().run_in_executor(None, threading.Event().wait)


async def end_with_a_blocked_thread(args, secrets_manager):
    block_a_thread()


async def fail_with_a_blocked_thread(args, secrets_manager):
    block_a_thread()
    raise SystemExit(1)


async def receive_a_signal_at_once(args, secrets_manager):
    signal.raise_signal(signal.SIGTERM)
    await asyncio.sleep(60)


async def bootstrap(*args, **kwargs):
    return SimpleNamespace(listen_for_stop_signal=Mock(), stop_requested=asyncio.Event())


async def start_until_the_signal(hb, **kwargs):
    hb.stop_requested.set()
    return False


async def wait_for_a_gateway(hb):
    await asyncio.sleep(60)


async def run_application(hb, args, client_config_map):
    print("the application runs", flush=True)


hummingbot_quickstart.load_client_config_map_from_file = Mock()
hummingbot_quickstart.PROCESS_END_TIMEOUT = 0.5
if case == "a signal during the start":
    hummingbot_quickstart.bootstrap_application = bootstrap
    hummingbot_quickstart.load_and_start_strategy = start_until_the_signal
    hummingbot_quickstart.wait_for_gateway_ready = wait_for_a_gateway
    hummingbot_quickstart.run_application = run_application
else:
    hummingbot_quickstart.quick_start = {
        "a blocked thread": end_with_a_blocked_thread,
        "a failed start": fail_with_a_blocked_thread,
        "a signal at once": receive_a_signal_at_once,
    }[case]
sys.argv = ["hummingbot_quickstart.py", "--config-password", "throwaway", "--v2", "a_config.yml", "--headless"]
hummingbot_quickstart.main()
"""


class EndOfTheProcessTest(unittest.TestCase):
    """Docker kills a process that does not end in time, and its exit code is not 0 then."""

    def run_quickstart(self, case):
        result = subprocess.run(
            [sys.executable, "-c", PROGRAM, case],
            cwd=REPO_ROOT, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=110)
        self.assertNotIn("Traceback", result.stderr)
        return result.returncode, result.stdout

    def test_a_thread_that_never_ends_does_not_keep_the_process(self):
        self.assertEqual(0, self.run_quickstart("a blocked thread")[0])

    def test_a_start_that_failed_keeps_its_exit_code(self):
        self.assertEqual(1, self.run_quickstart("a failed start")[0])

    def test_a_signal_before_the_application_listens_ends_the_process(self):
        self.assertEqual(0, self.run_quickstart("a signal at once")[0])

    def test_a_start_that_the_signal_has_ended_is_no_failure(self):
        """And the bot does not wait for the gateway any more. The application waits for the shutdown."""
        exit_code, output = self.run_quickstart("a signal during the start")
        self.assertEqual(0, exit_code)
        self.assertIn("the application runs", output)
