"""HB-4.2: every way to stop the bot takes the same steps, and the record of the stop says how it went."""
import asyncio
import importlib
import importlib.util
import logging
import sys
from decimal import Decimal
from pathlib import Path
from test.isolated_asyncio_wrapper_test_case import IsolatedAsyncioWrapperTestCase
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from hummingbot.client.command.exit_command import ExitCommand
from hummingbot.client.command.stop_command import StopCommand
from hummingbot.client.config.client_config_map import ClientConfigMap
from hummingbot.connector.client_order_tracker import ClientOrderTracker
from hummingbot.core.data_type.cancellation_result import CancellationResult
from hummingbot.core.data_type.common import OrderType, TradeType
from hummingbot.core.data_type.in_flight_order import InFlightOrder, OrderState, OrderUpdate, TradeUpdate
from hummingbot.core.data_type.trade_fee import AddedToCostTradeFee
from hummingbot.core.trading_core import StrategyType, TradingCore
from hummingbot.strategy.strategy_v2_base import StrategyV2Base

TRADING_PAIR = "COINALPHA-HBOT"


class StandInConnector:
    """Keeps its orders in the tracker of the real connectors. ``on_cancel`` is what the exchange does."""

    def __init__(self, name, step, order_ids):
        self.name = name
        self.ready = True
        self.trading_pairs = [TRADING_PAIR]
        self.current_timestamp = 1000.0
        self.on_cancel = self.confirm
        self.on_removal = Mock()
        self._step = step
        self._order_tracker = self.tracker = ClientOrderTracker(connector=self)
        for order_id in order_ids:
            self.tracker.start_tracking_order(self.order(order_id))

    @staticmethod
    def order(order_id):
        return InFlightOrder(
            client_order_id=order_id, exchange_order_id=f"E-{order_id}", trading_pair=TRADING_PAIR,
            order_type=OrderType.LIMIT, trade_type=TradeType.BUY, amount=Decimal("2"), price=Decimal("10"),
            creation_timestamp=1000.0, initial_state=OrderState.OPEN)

    @property
    def in_flight_orders(self):
        return self.tracker.active_orders

    @property
    def limit_orders(self):
        return [order.to_limit_order() for order in self.tracker.active_orders.values()]

    def trigger_event(self, event_tag, event):
        self._step(type(event).__name__)

    async def cancel_all(self, timeout_seconds):
        self._step(f"cancel {self.name}")
        return await self.on_cancel(list(self.tracker.active_orders))

    def stop(self, clock):
        self._step(f"remove {self.name}")
        self.on_removal()

    def update(self, order_id, new_state):
        """The exchange reports a new state of the order."""
        return self.tracker.process_order_update(OrderUpdate(
            trading_pair=TRADING_PAIR, update_timestamp=1001.0, new_state=new_state, client_order_id=order_id))

    def fill(self, order_id):
        """The exchange reports the trade that fills the order."""
        self.tracker.process_trade_update(TradeUpdate(
            trade_id=f"T-{order_id}", client_order_id=order_id, exchange_order_id=f"E-{order_id}",
            trading_pair=TRADING_PAIR, fill_timestamp=1001.0, fill_price=Decimal("10"), fill_base_amount=Decimal("2"),
            fill_quote_amount=Decimal("20"), fee=AddedToCostTradeFee()))

    async def confirm(self, order_ids):
        for order_id in order_ids:
            await self.update(order_id, OrderState.CANCELED)
        return await self.accept(order_ids)

    @staticmethod
    async def accept(order_ids):
        return [CancellationResult(order_id, True) for order_id in order_ids]

    @staticmethod
    async def refuse(order_ids):
        return [CancellationResult(order_id, False) for order_id in order_ids]

    @staticmethod
    async def hang(order_ids):
        await asyncio.sleep(60)

    @staticmethod
    async def fail(order_ids):
        raise OSError("no connection")


class StandInPaperConnector(StandInConnector):
    """A paper trade exchange has a list of its open orders, and nothing else."""

    def __init__(self, *args):
        super().__init__(*args)
        del self._order_tracker

    @property
    def in_flight_orders(self):
        raise NotImplementedError


class StandInApp(StopCommand, ExitCommand):
    def __init__(self, trading_core):
        self.trading_core = trading_core
        self.notify = Mock()
        self.app = Mock()
        self.mqtt_stop = Mock()

    @staticmethod
    def logger():
        return logging.getLogger(__name__)


def import_engine():
    """The engine runs only on Linux. On Windows the modules for users and groups are missing, and it does not need them."""
    missing = [name for name in ("grp", "pwd") if importlib.util.find_spec(name) is None]
    sys.modules.update({name: Mock() for name in missing})
    try:
        return importlib.import_module("hummingbot.cli.engine")
    finally:
        for name in missing:
            del sys.modules[name]


def on_nonkyc(*order_ids, **more):
    return [{"connector": "nonkyc", "order_id": order_id, **more} for order_id in order_ids]


def fields(**changes):
    """The fields of a stop that has left nothing behind, and what is different."""
    return {"stop_complete": True, "bot_run_id": "run 1", "cancel_failures": [], "in_flight_orders": [], "errors": [],
            "bookings": {}, **changes}


class TradingCoreStopTests(IsolatedAsyncioWrapperTestCase):
    ALL_STEPS = ["hook", "cancel nonkyc", "OrderCancelledEvent", "OrderCancelledEvent", "remove nonkyc", "clock",
                 "recorder"]

    def setUp(self):
        super().setUp()
        for target in ("hummingbot.core.trading_core.RateOracle", "hummingbot.core.connector_manager.RateOracle"):
            patcher = patch(target)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.start_bot()

    def start_bot(self, connector_class=StandInConnector, order_ids=("OID1", "OID2")):
        """A bot that runs, with two open orders. Its steps are noted, each with the fields at that moment."""
        self.steps = []
        self.fields_at = {}
        with patch("hummingbot.core.gateway.gateway_http_client.GatewayHttpClient.start_monitor"):
            self.core = TradingCore(ClientConfigMap(), Path("no_scripts"))
        self.core._gateway_monitor = None
        self.core.KILL_TIMEOUT = 0.1
        self.core.CANCEL_CONFIRMATION_TIMEOUT = 0.1

        self.strategy = self.core.strategy = Mock(spec=StrategyV2Base)
        self.strategy.on_stop = AsyncMock(side_effect=lambda: self.step("hook"))
        self.core._strategy_running = True
        self.connector = connector_class("nonkyc", self.step, order_ids)
        self.core.connector_manager.connectors["nonkyc"] = self.connector
        self.recorder = self.core.markets_recorder = Mock()
        self.recorder.stop.side_effect = lambda: self.step("recorder")
        self.core._bot_run_id = "run 1"

        self.core.clock = Mock()
        self.core._clock_task = None
        self.core._is_running = True
        stop_clock = self.core.stop_clock

        async def noted_stop_clock():
            self.step("clock")
            return await stop_clock()

        self.core.stop_clock = noted_stop_clock
        self.app = StandInApp(self.core)

    def step(self, name):
        self.steps.append(name)
        record = self.core.stop_record
        self.fields_at[name] = record.to_dict() if record else None

    async def wait_for_step(self, name):
        async with asyncio.timeout(5):
            while name not in self.steps:
                await asyncio.sleep(0.01)

    async def stop(self, way, skip_order_cancellation=False):
        if way == "stop":
            await self.app.stop_loop(skip_order_cancellation)
        elif way == "exit":
            await self.app.exit_loop(force=skip_order_cancellation)
        elif way == "shutdown":
            await self.core.shutdown(skip_order_cancellation)
        else:
            await self.serve_until_the_signal()

    async def serve_until_the_signal(self):
        engine = import_engine()
        loop = Mock()
        loop.add_signal_handler.side_effect = lambda sig, callback: callback() if sig == "TERM" else None
        with patch.object(engine, "signal", SimpleNamespace(SIGTERM="TERM", SIGINT="INT", SIGUSR1="USR1")), \
                patch.object(engine.asyncio, "get_event_loop", return_value=loop), \
                patch.object(engine.bot, "write_status") as write_status, \
                patch.object(engine.bot, "clear_pid"):
            await engine._serve(self.app, "a_bot")
        self.snapshots = [call.args[0] for call in write_status.call_args_list]

    def told(self):
        return "\n".join(call.args[0] for call in self.app.notify.call_args_list)

    async def test_every_way_to_stop_takes_the_same_steps(self):
        """The strategy reference is cleared before the orders are cancelled, because the API waits for that."""
        for way in ("stop", "exit", "shutdown", "engine"):
            with self.subTest(way=way):
                self.start_bot()
                strategies = []

                async def confirm(order_ids):
                    strategies.append(self.core.strategy)
                    return await self.connector.confirm(order_ids)

                self.connector.on_cancel = confirm

                await self.stop(way)

                self.assertEqual(self.ALL_STEPS, self.steps)
                self.assertEqual([None], strategies)
                self.assertEqual(fields(), self.core.stop_record.to_dict())
                self.assertEqual({}, self.core.connectors)
                self.assertIsNone(self.core.markets_recorder)

    async def test_the_engine_writes_the_record_into_its_last_snapshot(self):
        self.connector.on_cancel = self.connector.refuse

        await self.serve_until_the_signal()

        first, last = self.snapshots
        self.assertNotIn("stop", first)
        self.assertEqual(
            fields(cancel_failures=on_nonkyc("OID1", "OID2", reason="failed"),
                   in_flight_orders=on_nonkyc("OID1", "OID2")),
            last["stop"])

    async def test_the_fields_before_during_and_after_the_sweep(self):
        self.assertIsNone(self.core.stop_record)

        await self.app.stop_loop()

        before_the_sweep = fields(stop_complete=False, in_flight_orders=on_nonkyc("OID1", "OID2"))
        self.assertEqual(before_the_sweep, self.fields_at["hook"])
        self.assertEqual(before_the_sweep, self.fields_at["cancel nonkyc"])
        for step in ("remove nonkyc", "clock", "recorder"):
            self.assertEqual(fields(stop_complete=False), self.fields_at[step], step)
        self.assertEqual(fields(), self.core.stop_record.to_dict())

    async def test_a_cancellation_that_does_not_work_is_reported(self):
        """The stop is complete all the same, because the sweep has returned. The orders are what it has left behind."""
        for on_cancel, reason, errors in (
                (StandInConnector.refuse, "failed", []),
                (StandInConnector.accept, "not confirmed", []),
                (StandInConnector.hang, "failed", ["Cancelling the orders on nonkyc: TimeoutError()"]),
                (StandInConnector.fail, "failed", ["Cancelling the orders on nonkyc: OSError('no connection')"]),
        ):
            with self.subTest(on_cancel=on_cancel.__name__):
                self.start_bot()
                self.connector.on_cancel = on_cancel

                await self.app.stop_loop()

                self.assertEqual(["hook", "cancel nonkyc", "remove nonkyc", "clock", "recorder"], self.steps)
                self.assertEqual(
                    fields(cancel_failures=on_nonkyc("OID1", "OID2", reason=reason),
                           in_flight_orders=on_nonkyc("OID1", "OID2"), errors=errors),
                    self.core.stop_record.to_dict())
                self.assertIn("Order OID1 on nonkyc may still be open.", self.told())
                self.assertIn("Hummingbot stopped.", self.told())

    async def test_only_the_order_that_was_not_cancelled_is_reported(self):
        async def confirm_the_first(order_ids):
            return await self.connector.confirm(order_ids[:1]) + await self.connector.refuse(order_ids[1:])

        self.connector.on_cancel = confirm_the_first

        await self.app.stop_loop()

        self.assertEqual(
            fields(cancel_failures=on_nonkyc("OID2", reason="failed"), in_flight_orders=on_nonkyc("OID2")),
            self.core.stop_record.to_dict())

    async def test_an_error_on_one_connector_does_not_stop_the_sweep_of_the_other(self):
        other = StandInConnector("kraken", self.step, ["OID1"])
        self.core.connector_manager.connectors["kraken"] = other
        self.connector.on_cancel = self.connector.fail

        await self.app.stop_loop()

        self.assertEqual({}, other.in_flight_orders)
        self.assertEqual(on_nonkyc("OID1", "OID2"), self.core.stop_record.in_flight_orders)
        self.assertEqual(on_nonkyc("OID1", "OID2", reason="failed"), self.core.stop_record.cancel_failures)

    async def test_the_sweep_waits_for_a_confirmation_that_comes_later(self):
        self.core.CANCEL_CONFIRMATION_TIMEOUT = 5

        async def confirm_later(order_ids):
            for order_id in order_ids:
                asyncio.get_running_loop().call_later(0.1, self.connector.update, order_id, OrderState.CANCELED)
            return await self.connector.accept(order_ids)

        self.connector.on_cancel = confirm_later

        await self.app.stop_loop()

        self.assertEqual(self.ALL_STEPS, self.steps)
        self.assertEqual(fields(), self.core.stop_record.to_dict())

    async def test_an_order_that_fills_during_the_sweep_is_no_failure_and_its_fill_is_recorded(self):
        """The exchange refuses the cancellation, calls the order filled, and reports the trade a moment later."""
        self.start_bot(order_ids=["OID1"])
        self.core.CANCEL_CONFIRMATION_TIMEOUT = 5

        async def fill(order_ids):
            self.connector.update("OID1", OrderState.FILLED)
            asyncio.get_running_loop().call_later(0.1, self.connector.fill, "OID1")
            return await self.connector.refuse(order_ids)

        self.connector.on_cancel = fill

        await self.app.stop_loop()

        self.assertEqual(
            ["hook", "cancel nonkyc", "OrderFilledEvent", "BuyOrderCompletedEvent", "remove nonkyc", "clock",
             "recorder"],
            self.steps)
        self.assertEqual(fields(), self.core.stop_record.to_dict())

    async def test_a_lost_order_counts_as_still_tracked(self):
        self.start_bot(order_ids=[])
        self.connector.tracker._lost_orders["OID9"] = self.connector.order("OID9")

        self.assertFalse(await self.core.cancel_outstanding_orders())
        await self.app.stop_loop()

        self.assertEqual(fields(in_flight_orders=on_nonkyc("OID9")), self.core.stop_record.to_dict())

    async def test_a_paper_trade_exchange_is_read_by_its_open_orders(self):
        for on_cancel, expected in (
                ("confirm", fields()),
                ("refuse", fields(cancel_failures=on_nonkyc("OID1", "OID2", reason="failed"),
                                  in_flight_orders=on_nonkyc("OID1", "OID2"))),
        ):
            with self.subTest(on_cancel=on_cancel):
                self.start_bot(connector_class=StandInPaperConnector)
                self.connector.on_cancel = getattr(self.connector, on_cancel)

                await self.app.stop_loop()

                self.assertEqual(expected, self.core.stop_record.to_dict())

    async def test_a_connector_that_cannot_be_read_is_not_taken_for_one_without_orders(self):
        class UnreadableConnector(StandInConnector):
            @property
            def in_flight_orders(self):
                raise RuntimeError("no orders")

        self.start_bot(connector_class=UnreadableConnector)
        self.connector.on_cancel = self.connector.refuse

        self.assertFalse(await self.core.cancel_outstanding_orders())
        await self.app.stop_loop()

        self.assertEqual(
            fields(cancel_failures=on_nonkyc("OID1", "OID2", reason="failed"),
                   errors=["Reading the orders on nonkyc: RuntimeError('no orders')"]),
            self.core.stop_record.to_dict())

    async def test_the_skip_flag_leaves_the_orders_open_and_names_them(self):
        for way in ("stop", "exit", "shutdown"):
            with self.subTest(way=way):
                self.start_bot()

                await self.stop(way, skip_order_cancellation=True)

                self.assertEqual(["hook", "remove nonkyc", "clock", "recorder"], self.steps)
                self.assertEqual(
                    fields(in_flight_orders=on_nonkyc("OID1", "OID2")), self.core.stop_record.to_dict())

    async def test_a_second_stop_after_the_first_changes_nothing(self):
        for way in ("stop", "exit", "shutdown"):
            with self.subTest(way=way):
                self.start_bot()
                self.connector.on_cancel = self.connector.fail
                await self.app.stop_loop()
                record, first_fields, first_steps = self.core.stop_record, self.core.stop_record.to_dict(), self.steps[:]

                await self.stop(way)

                self.assertIs(record, self.core.stop_record)
                self.assertEqual(first_fields, record.to_dict())
                self.assertEqual(on_nonkyc("OID1", "OID2"), record.in_flight_orders)
                self.assertEqual(first_steps, self.steps)

    async def test_a_second_stop_during_the_first_waits_for_it(self):
        self.core.KILL_TIMEOUT = 5
        may_go_on = asyncio.Event()

        async def confirm_when_told(order_ids):
            await may_go_on.wait()
            return await self.connector.confirm(order_ids)

        self.connector.on_cancel = confirm_when_told
        first = asyncio.create_task(self.app.stop_loop())
        await self.wait_for_step("cancel nonkyc")
        record = self.core.stop_record
        second = asyncio.create_task(self.core.shutdown())
        await asyncio.sleep(0.05)

        self.assertFalse(second.done())
        self.assertEqual(["hook", "cancel nonkyc"], self.steps)
        self.assertFalse(await self.core.start_strategy("a_strategy"))  # neither may a start get in between

        may_go_on.set()
        await first
        self.assertTrue(await second)
        self.assertIs(record, self.core.stop_record)
        self.assertEqual(self.ALL_STEPS, self.steps)
        self.assertEqual(fields(), record.to_dict())

    async def test_a_second_stop_completes_one_that_was_interrupted(self):
        """This is what happens to a synchronous stop over MQTT after 30 seconds."""
        self.core.KILL_TIMEOUT = 60
        self.connector.on_cancel = self.connector.hang
        first = asyncio.create_task(self.app.stop_loop())
        await self.wait_for_step("cancel nonkyc")
        first.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await first

        self.assertEqual(
            fields(stop_complete=False, in_flight_orders=on_nonkyc("OID1", "OID2"),
                   errors=["The stop: interrupted before it had finished"]),
            self.core.stop_record.to_dict())

        self.connector.on_cancel = self.connector.confirm
        self.assertTrue(await self.core.shutdown())

        self.assertEqual(["hook", "cancel nonkyc"] + self.ALL_STEPS[1:], self.steps)
        self.assertEqual(fields(), self.core.stop_record.to_dict())

    async def test_a_stop_that_was_interrupted_in_the_hook_calls_it_again(self):
        async def hang():
            self.step("hook")
            await asyncio.sleep(60)

        self.strategy.on_stop.side_effect = hang
        first = asyncio.create_task(self.app.stop_loop())
        await self.wait_for_step("hook")
        first.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await first
        self.assertIs(self.strategy, self.core.strategy)

        self.strategy.on_stop.side_effect = lambda: self.step("hook")
        self.assertTrue(await self.core.shutdown())

        self.assertEqual(["hook"] + self.ALL_STEPS, self.steps)
        self.assertEqual(fields(), self.core.stop_record.to_dict())

    async def test_a_stop_whose_hook_raises_goes_on_but_is_never_complete(self):
        self.strategy.on_stop.side_effect = RuntimeError("no hook")

        with self.assertRaisesRegex(RuntimeError, "The stop is not complete.*no hook"):
            await self.app.stop_loop()

        expected = fields(stop_complete=False, errors=["The stop hook of the strategy: RuntimeError('no hook')"])
        self.assertEqual(self.ALL_STEPS[1:], self.steps)
        self.assertEqual(expected, self.core.stop_record.to_dict())
        self.assertNotIn("Hummingbot stopped.", self.told())

        # The strategy is gone, so another stop cannot make up for it, and must not say so.
        self.assertFalse(await self.core.shutdown())
        self.assertEqual(expected, self.core.stop_record.to_dict())

    async def test_a_second_stop_completes_one_that_could_not_close_everything(self):
        for step, failing in (("Removing the connector nonkyc", lambda: self.connector.on_removal),
                              ("Stopping the recorder", lambda: self.recorder.stop)):
            with self.subTest(step=step):
                self.start_bot()
                failing().side_effect = RuntimeError("not now")

                self.assertFalse(await self.core.shutdown())
                self.assertEqual(
                    fields(stop_complete=False, errors=[f"{step}: RuntimeError('not now')"]),
                    self.core.stop_record.to_dict())

                failing().side_effect = None
                self.assertTrue(await self.core.shutdown())
                self.assertEqual(fields(), self.core.stop_record.to_dict())
                self.assertEqual({}, self.core.connectors)
                self.assertIsNone(self.core.markets_recorder)
                self.assertEqual(1, self.steps.count("hook"))

    async def test_an_exit_that_cannot_cancel_names_the_orders_and_can_be_repeated(self):
        self.connector.on_cancel = self.connector.refuse

        await self.app.exit_loop()

        self.app.notify.assert_called_once()
        for text in ("Failed to cancel all outstanding orders", "Order OID1 on nonkyc", "Order OID2 on nonkyc",
                     "exit -f"):
            self.assertIn(text, self.told())
        self.assertEqual(["hook", "cancel nonkyc"], self.steps)
        self.assertEqual(
            fields(stop_complete=False, cancel_failures=on_nonkyc("OID1", "OID2", reason="failed"),
                   in_flight_orders=on_nonkyc("OID1", "OID2")),
            self.core.stop_record.to_dict())
        self.app.app.exit.assert_not_called()

        self.connector.on_cancel = self.connector.confirm
        await self.app.exit_loop()

        self.assertEqual(["hook", "cancel nonkyc"] + self.ALL_STEPS[1:], self.steps)
        self.assertEqual(fields(), self.core.stop_record.to_dict())
        self.app.app.exit.assert_called_once_with()

    async def test_a_new_start_clears_the_record(self):
        await self.app.stop_loop()
        self.assertIsNotNone(self.core.stop_record)

        with patch.object(self.core, "detect_strategy_type", return_value=StrategyType.V2), \
                patch.object(self.core, "_initialize_v2_strategy", new_callable=AsyncMock), \
                patch.object(self.core, "_start_strategy_execution", new_callable=AsyncMock):
            self.assertTrue(await self.core.start_strategy("a_strategy"))

        self.assertIsNone(self.core.stop_record)
