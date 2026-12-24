"""HB-4.2: every way to stop the bot takes the same steps, and the record of the stop says how it went."""
import asyncio
import importlib
import importlib.util
import logging
import sys
from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path
from test.isolated_asyncio_wrapper_test_case import IsolatedAsyncioWrapperTestCase
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from sqlalchemy import create_engine

from hummingbot.client.command.exit_command import ExitCommand
from hummingbot.client.command.start_command import StartCommand
from hummingbot.client.command.stop_command import StopCommand
from hummingbot.client.config.client_config_map import ClientConfigMap, MarketDataCollectionConfigMap
from hummingbot.client.config.config_helpers import ClientConfigAdapter
from hummingbot.connector.client_order_tracker import ClientOrderTracker
from hummingbot.connector.exchange_py_base import ExchangePyBase
from hummingbot.connector.markets_recorder import MarketsRecorder
from hummingbot.core.clock import Clock, ClockMode
from hummingbot.core.data_type.cancellation_result import CancellationResult
from hummingbot.core.data_type.common import OrderType, TradeType
from hummingbot.core.data_type.in_flight_order import InFlightOrder, OrderState, OrderUpdate, TradeUpdate
from hummingbot.core.data_type.order_book_tracker import OrderBookTracker
from hummingbot.core.data_type.order_book_tracker_data_source import OrderBookTrackerDataSource
from hummingbot.core.data_type.trade_fee import AddedToCostTradeFee, TokenAmount
from hummingbot.core.data_type.user_stream_tracker import UserStreamTracker
from hummingbot.core.data_type.user_stream_tracker_data_source import UserStreamTrackerDataSource
from hummingbot.core.network_iterator import NetworkIterator, NetworkStatus
from hummingbot.core.pubsub import PubSub
from hummingbot.core.trading_core import StrategyType, TradingCore
from hummingbot.core.utils.async_utils import safe_ensure_future
from hummingbot.model.sql_connection_manager import SQLConnectionManager, SQLConnectionType
from hummingbot.model.trade_fill import TradeFill
from hummingbot.strategy.strategy_v2_base import StrategyV2Base

TRADING_PAIR = "COINALPHA-HBOT"


class StandInConnector(PubSub):
    """
    Keeps its orders in the tracker of the real connectors, and hands the events on to whoever listens. ``on_cancel``
    is what the exchange does.
    """

    def __init__(self, name, step, order_ids):
        super().__init__()
        self.name = self.display_name = name
        self.ready = True
        self.trading_pairs = [TRADING_PAIR]
        self.tracking_states = {}
        self.current_timestamp = 1000.0
        self.is_open = True
        self.closing_time = 0.01
        self.on_cancel = self.confirm
        self.on_removal = Mock()
        self.add_trade_fills_from_market_recorder = Mock()
        self.add_exchange_order_ids_from_market_recorder = Mock()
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
        super().trigger_event(event_tag, event)

    async def cancel_all(self, timeout_seconds):
        self._step(f"cancel {self.name}")
        return await self.on_cancel(list(self.tracker.active_orders))

    def stop(self, clock):
        """Like ``NetworkIterator``, it returns before the connections are closed."""
        self._step(f"remove {self.name}")
        self.on_removal()
        safe_ensure_future(self.stop_network())

    async def stop_network(self):
        """Like the one of every connector, it does nothing the second time."""
        if self.is_open:
            self.is_open = False
            await asyncio.sleep(self.closing_time)
            self._step(f"closed {self.name}")

    def update(self, order_id, new_state):
        """The exchange reports a new state of the order."""
        return self.tracker.process_order_update(OrderUpdate(
            trading_pair=TRADING_PAIR, update_timestamp=1001.0, new_state=new_state, client_order_id=order_id))

    def fill(self, order_id, amount=Decimal("2")):
        """The exchange reports a trade of the order. By default it fills the order completely."""
        self.tracker.process_trade_update(TradeUpdate(
            trade_id=f"T-{order_id}", client_order_id=order_id, exchange_order_id=f"E-{order_id}",
            trading_pair=TRADING_PAIR, fill_timestamp=1001.0, fill_price=Decimal("10"), fill_base_amount=amount,
            fill_quote_amount=amount * 10,
            fee=AddedToCostTradeFee(flat_fees=[TokenAmount(token="HBOT", amount=Decimal("0.05"))])))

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


class UnreadableConnector(StandInConnector):
    is_list_readable = True

    @property
    def in_flight_orders(self):
        raise RuntimeError("no orders")

    @property
    def limit_orders(self):
        if not self.is_list_readable:
            raise RuntimeError("no list")
        return super().limit_orders


class StandInWebsocket:
    """Nobody says anything on it. ``on_closing`` can raise an error, and then it stays open."""

    def __init__(self, name, step):
        self.name = name
        self.is_open = False
        self.closing_time = 0.01
        self.on_closing = Mock()
        self._step = step

    async def ping(self):
        pass

    async def iter_messages(self):
        self.is_open = True
        await asyncio.sleep(60)
        yield

    async def disconnect(self):
        if self.is_open:
            await asyncio.sleep(self.closing_time)
            self.on_closing()
            self.is_open = False
            self._step(f"closed {self.name}")


class StandInOrderBookSource(OrderBookTrackerDataSource):
    get_last_traded_prices = subscribe_to_trading_pair = unsubscribe_from_trading_pair = None

    def __init__(self, websocket):
        super().__init__(trading_pairs=[])
        self._websocket = websocket

    async def _connected_websocket_assistant(self):
        return self._websocket

    async def _subscribe_channels(self, ws):
        pass


class StandInUserSource(UserStreamTrackerDataSource):
    def __init__(self, websocket):
        super().__init__()
        self._websocket = websocket

    async def _connected_websocket_assistant(self):
        return self._websocket

    async def _subscribe_channels(self, websocket_assistant):
        pass


class ConnectorWithRealNetwork(NetworkIterator):
    """
    A connector without orders. It starts and stops its network with the code of every exchange connector, and its two
    trackers are the real ones.
    """
    name = "nonkyc"
    in_flight_orders = {}
    limit_orders = []
    is_trading_required = True
    start_network = ExchangePyBase.start_network
    stop_network = ExchangePyBase.stop_network
    _create_user_stream_tracker_task = ExchangePyBase._create_user_stream_tracker_task

    async def _poll(self):
        await asyncio.sleep(60)

    _trading_rules_polling_loop = _trading_fees_polling_loop = _status_polling_loop = _poll
    _user_stream_event_listener = _lost_orders_update_polling_loop = _poll

    def __init__(self, step):
        super().__init__()
        self.status = NetworkStatus.CONNECTED
        self.check_network_interval = 0.05
        self.websockets = {name: StandInWebsocket(name, step) for name in ("user", "public")}
        self.order_book_tracker = OrderBookTracker(StandInOrderBookSource(self.websockets["public"]), [])
        self._user_stream_tracker = UserStreamTracker(StandInUserSource(self.websockets["user"]))
        self._status_polling_task = self._trading_rules_polling_task = self._trading_fees_polling_task = None
        self._user_stream_tracker_task = self._user_stream_event_listener_task = self._lost_orders_update_task = None

    async def check_network(self):
        return self.status


class ConnectorWithRealUserStream(ConnectorWithRealNetwork):
    """It has an open order, and it takes the messages about it from the queue of the real user stream tracker."""
    display_name = "nonkyc"
    trading_pairs = [TRADING_PAIR]
    tracking_states = {}
    in_flight_orders = StandInConnector.in_flight_orders
    limit_orders = StandInConnector.limit_orders
    update = StandInConnector.update
    fill = StandInConnector.fill
    _iter_user_event_queue = ExchangePyBase._iter_user_event_queue
    pause_after_an_error = 0.3

    def __init__(self, step):
        super().__init__(step)
        self.add_trade_fills_from_market_recorder = Mock()
        self.add_exchange_order_ids_from_market_recorder = Mock()
        self._order_tracker = self.tracker = ClientOrderTracker(connector=self)
        self.tracker.start_tracking_order(StandInConnector.order("OID1"))

    async def _user_stream_event_listener(self):
        """Like the one of NonKYC, it pauses after a message that it cannot read."""
        async for message in self._iter_user_event_queue():
            try:
                self.fill(message["order_id"], message["amount"])
                self.update(message["order_id"], message["state"])
            except KeyError:
                await asyncio.sleep(self.pause_after_an_error)


class StandInApp(StartCommand, StopCommand, ExitCommand):
    def __init__(self, trading_core):
        self.trading_core = trading_core
        self.client_config_map = trading_core.client_config_map
        self.strategy_file_name = None
        self.notify = Mock()
        self.app = Mock()
        self.mqtt_stop = Mock()
        self._mqtt = None
        self._initialize_notifiers = Mock()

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
    ALL_STEPS = ["hook", "cancel nonkyc", "OrderCancelledEvent", "OrderCancelledEvent", "remove nonkyc",
                 "closed nonkyc", "clock", "recorder"]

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
        self.core.LATE_FILLS_TIMEOUT = 0.1
        self.core.CONNECTOR_STOP_TIMEOUT = 5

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

    def use_real_recorder(self):
        """It listens to the connector, and writes into a database in memory."""
        with patch("hummingbot.model.sql_connection_manager.create_engine",
                   return_value=create_engine("sqlite:///:memory:")):
            self.database = SQLConnectionManager(
                ClientConfigAdapter(ClientConfigMap()), SQLConnectionType.TRADE_FILLS, db_name="test_stop")
        shared_instance = patch.object(MarketsRecorder, "_shared_instance", None)
        shared_instance.start()
        self.addCleanup(shared_instance.stop)
        recorder = self.core.markets_recorder = MarketsRecorder(
            self.database, [self.connector], "a_config", "a_strategy",
            MarketDataCollectionConfigMap(market_data_collection_enabled=False))
        recorder.start()
        stop_recorder = recorder.stop

        def noted_stop():
            self.step("recorder")
            stop_recorder()

        recorder.stop = noted_stop

    def recorded_fills(self):
        with self.database.get_new_session() as session:
            return [(fill.order_id, fill.exchange_trade_id, fill.amount, fill.trade_fee_in_quote,
                     fill.exchange_timestamp_ms) for fill in session.query(TradeFill).all()]

    async def wait_until(self, condition):
        async def poll():
            while not condition():
                await asyncio.sleep(0.01)

        await asyncio.wait_for(poll(), 5)

    async def wait_for_step(self, name):
        await self.wait_until(lambda: name in self.steps)

    async def interrupt(self, stop):
        stop.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await stop

    @contextmanager
    def start_that(self, initialize=None, execute=None):
        """``start_strategy`` with these steps in place of the ones that need a strategy file and an exchange."""
        with patch.object(self.core, "detect_strategy_type", return_value=StrategyType.V2), \
                patch.object(self.core, "_initialize_v2_strategy", AsyncMock(side_effect=initialize)) as initialized, \
                patch.object(self.core, "_start_strategy_execution", AsyncMock(side_effect=execute)):
            yield initialized

    @contextmanager
    def engine_on(self, loop):
        engine = import_engine()
        self.snapshots = []
        with patch.object(engine, "signal", SimpleNamespace(SIGTERM="TERM", SIGINT="INT", SIGUSR1="USR1")), \
                patch.object(engine.asyncio, "get_event_loop", return_value=loop), \
                patch.object(engine.bot, "write_status", side_effect=self.snapshots.append), \
                patch.object(engine.bot, "clear_pid"):
            yield engine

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
        loop = Mock()
        loop.add_signal_handler.side_effect = lambda sig, callback: callback() if sig == "TERM" else None
        with self.engine_on(loop) as engine:
            await engine._serve(self.app, "a_bot")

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

    async def test_a_status_request_during_the_stop_does_not_replace_the_last_snapshot(self):
        """It still waits for a balance when the bot has stopped."""
        handlers = {}
        loop = Mock(create_task=asyncio.get_running_loop().create_task)
        loop.add_signal_handler.side_effect = handlers.__setitem__
        balance_is_known = asyncio.Event()

        async def slow_balances(_):
            self.step("balance")
            await balance_is_known.wait()
            return {}

        with self.engine_on(loop) as engine:
            served = asyncio.create_task(engine._serve(self.app, "a_bot"))
            await self.wait_until(lambda: self.snapshots)
            self.core.get_current_balances = slow_balances
            request_status = handlers["USR1"]
            request_status()
            await self.wait_for_step("balance")
            handlers["TERM"]()
            await served
            request_status()  # the loop can have queued it before the stop had ended
            handlers["USR1"]()  # the signal must keep a handler, and nothing is written any more
            balance_is_known.set()
            await asyncio.sleep(0.05)

        self.assertEqual([True, False], [snapshot["running"] for snapshot in self.snapshots])
        self.assertEqual(fields(), self.snapshots[-1]["stop"])

    async def test_the_fields_before_during_and_after_the_sweep(self):
        self.assertIsNone(self.core.stop_record)

        await self.app.stop_loop()

        before_the_sweep = fields(stop_complete=False, in_flight_orders=on_nonkyc("OID1", "OID2"))
        self.assertEqual(before_the_sweep, self.fields_at["hook"])
        self.assertEqual(before_the_sweep, self.fields_at["cancel nonkyc"])
        for step in ("remove nonkyc", "closed nonkyc", "clock", "recorder"):
            self.assertEqual(fields(stop_complete=False), self.fields_at[step], step)
        self.assertEqual(fields(), self.core.stop_record.to_dict())

    async def run_a_real_connector(self, connector_class=ConnectorWithRealNetwork):
        """It is on a real clock, which stops it a second time when it lets go of it."""
        self.core.strategy, self.core._strategy_running = None, False
        connector = self.connector = connector_class(self.step)
        self.core.connector_manager.connectors["nonkyc"] = connector
        self.core.clock = Clock(ClockMode.REALTIME)
        self.core.clock.add_iterator(connector)
        self.core._clock_task = asyncio.create_task(self.core._run_clock())
        await self.wait_until(lambda: all(websocket.is_open for websocket in connector.websockets.values()))
        return connector

    async def test_the_stop_waits_until_a_real_connector_has_closed_its_connections(self):
        """
        The connector itself waits only for the websocket of the user stream. A task that it had long before closes the
        one of the order books.
        """
        for slow, order in (("public", ["closed user", "closed public"]), ("user", ["closed public", "closed user"])):
            with self.subTest(slow=slow):
                self.start_bot()
                tasks_before = asyncio.all_tasks()
                connector = await self.run_a_real_connector()
                connector.websockets[slow].closing_time = 0.3

                self.assertTrue(await self.core.shutdown())

                self.assertEqual(order + ["clock", "recorder"], self.steps)
                self.assertEqual(fields(stop_complete=False), self.fields_at[order[-1]])
                self.assertEqual(fields(), self.core.stop_record.to_dict())
                self.assertEqual(set(), asyncio.all_tasks() - tasks_before)

    async def test_the_stop_waits_for_a_websocket_that_was_already_closing(self):
        """
        The connection was lost a moment before, so the connector stops its network by itself. While it waits for the
        user stream, its network monitor survives being cancelled, and would stop and start the network for ever.
        """
        for slow, fast in (("public", "user"), ("user", "public")):
            with self.subTest(slow=slow):
                self.start_bot()
                tasks_before = asyncio.all_tasks()
                connector = await self.run_a_real_connector()
                connector.websockets[slow].closing_time = 0.3
                connector.status = NetworkStatus.NOT_CONNECTED
                await self.wait_until(lambda: not connector.websockets[fast].is_open)
                self.assertTrue(connector.websockets[slow].is_open)

                self.assertTrue(await self.core.shutdown())

                self.assertFalse(connector.websockets[slow].is_open)
                self.assertEqual(fields(), self.core.stop_record.to_dict())
                self.assertEqual(set(), asyncio.all_tasks() - tasks_before)

    async def test_the_stop_waits_for_a_websocket_from_before_a_reconnect(self):
        """When a connector connects again, it stops its order books twice before it starts them."""
        tasks_before = asyncio.all_tasks()
        connector = await self.run_a_real_connector()
        connector.websockets["public"].closing_time = 0.5
        await connector.start_network()
        await self.wait_until(lambda: connector.websockets["user"].is_open)
        connector.websockets["public"].closing_time = 0.01

        self.assertTrue(await self.core.shutdown())

        self.assertEqual(fields(), self.core.stop_record.to_dict())
        self.assertEqual(set(), asyncio.all_tasks() - tasks_before)

    async def test_a_trade_that_the_connector_has_received_is_recorded_before_it_is_removed(self):
        """It waits for the connector to look at it, also behind a message after which the connector pauses."""
        unreadable = {}
        half = {"order_id": "OID1", "amount": Decimal("0.5"), "state": OrderState.PARTIALLY_FILLED}
        complete = {"order_id": "OID1", "amount": Decimal("2"), "state": OrderState.FILLED}
        for messages, order_ids_left in (([half], ["OID1"]), ([complete], []), ([unreadable, complete], [])):
            with self.subTest(messages=messages):
                self.start_bot()
                connector = await self.run_a_real_connector(ConnectorWithRealUserStream)
                self.use_real_recorder()
                for message in messages:
                    connector._user_stream_tracker.user_stream.put_nowait(message)

                self.assertTrue(await self.core.shutdown(skip_order_cancellation=True))

                self.assertEqual(
                    [("OID1", "T-OID1", messages[-1]["amount"], Decimal("0.05"), 1001000)], self.recorded_fills())
                self.assertEqual(
                    fields(in_flight_orders=on_nonkyc(*order_ids_left)), self.core.stop_record.to_dict())

    async def test_messages_that_the_connector_has_not_looked_at_are_reported(self):
        connector = await self.run_a_real_connector(ConnectorWithRealUserStream)
        self.core.UNREAD_MESSAGES_TIMEOUT = 0.1
        connector.pause_after_an_error = 60
        for message in ({}, {}):  # it takes the first one, and pauses for longer than the stop waits
            connector._user_stream_tracker.user_stream.put_nowait(message)

        self.assertTrue(await self.core.shutdown(skip_order_cancellation=True))

        self.assertEqual(
            fields(in_flight_orders=on_nonkyc("OID1"),
                   errors=["Reading the messages of nonkyc: 1 left, and one can be a trade"]),
            self.core.stop_record.to_dict())

    async def test_a_websocket_that_does_not_close_is_reported_and_the_next_stop_closes_it(self):
        """The tasks of the connector only log the error, and end as if they had closed it."""
        for name in ("user", "public"):
            with self.subTest(websocket=name):
                self.start_bot()
                websocket = (await self.run_a_real_connector()).websockets[name]
                websocket.on_closing.side_effect = OSError("not now")

                self.assertFalse(await self.core.shutdown())

                self.assertTrue(websocket.is_open)
                self.assertEqual(
                    fields(stop_complete=False, errors=["Removing the connector nonkyc: OSError('not now')"]),
                    self.core.stop_record.to_dict())
                with self.start_that() as initialized:
                    self.assertFalse(await self.core.start_strategy("a_strategy"))
                initialized.assert_not_awaited()

                websocket.on_closing.side_effect = None
                self.assertTrue(await self.core.shutdown())

                self.assertFalse(websocket.is_open)
                self.assertEqual(fields(), self.core.stop_record.to_dict())

    async def test_a_websocket_that_closes_only_the_second_time_is_closed_by_the_same_stop(self):
        for name in ("user", "public"):
            with self.subTest(websocket=name):
                self.start_bot()
                connector = await self.run_a_real_connector()
                connector.websockets[name].on_closing.side_effect = [OSError("not now"), None, None, None]

                self.assertTrue(await self.core.shutdown())

                self.assertFalse(connector.websockets[name].is_open)
                self.assertIsNone(connector._lost_orders_update_task)
                self.assertEqual(fields(), self.core.stop_record.to_dict())

    async def test_a_stop_is_not_complete_while_a_connector_still_closes_its_connections(self):
        self.core.CONNECTOR_STOP_TIMEOUT = 0.05
        self.connector.closing_time = 0.5

        self.assertFalse(await self.core.shutdown())

        self.assertEqual(
            fields(stop_complete=False, errors=[
                "Removing the connector nonkyc: TimeoutError('its connections are still being closed')"]),
            self.core.stop_record.to_dict())
        self.assertNotIn("closed nonkyc", self.steps)
        with self.start_that() as initialized:
            self.assertFalse(await self.core.start_strategy("a_strategy"))
        initialized.assert_not_awaited()

        self.core.CONNECTOR_STOP_TIMEOUT = 5
        self.assertTrue(await self.core.shutdown())
        self.assertEqual(1, self.steps.count("closed nonkyc"))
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

                self.assertEqual(
                    ["hook", "cancel nonkyc", "remove nonkyc", "closed nonkyc", "clock", "recorder"], self.steps)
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
        self.use_real_recorder()
        self.core.CANCEL_CONFIRMATION_TIMEOUT = 5

        async def fill(order_ids):
            self.connector.update("OID1", OrderState.FILLED)
            asyncio.get_running_loop().call_later(0.1, self.connector.fill, "OID1")
            return await self.connector.refuse(order_ids)

        self.connector.on_cancel = fill

        await self.app.stop_loop()

        self.assertEqual(
            ["hook", "cancel nonkyc", "OrderFilledEvent", "BuyOrderCompletedEvent", "remove nonkyc", "closed nonkyc",
             "clock", "recorder"],
            self.steps)
        self.assertEqual([("OID1", "T-OID1", Decimal("2"), Decimal("0.05"), 1001000)], self.recorded_fills())
        self.assertEqual(fields(), self.core.stop_record.to_dict())

    async def test_a_trade_that_is_reported_after_the_cancellation_is_recorded(self):
        """Whether the strategy has cancelled the order in its stop hook, as the executors do, or the sweep."""
        async def confirm_and_report_a_trade_later(order_ids):
            results = await self.connector.confirm(order_ids)
            asyncio.get_running_loop().call_later(0.2, self.connector.fill, "OID1", Decimal("0.5"))
            return results

        async def hook():
            self.step("hook")
            await confirm_and_report_a_trade_later(["OID1"])

        for canceller, first_steps in (("sweep", ["hook", "cancel nonkyc"]), ("hook", ["hook"])):
            with self.subTest(canceller=canceller):
                self.start_bot(order_ids=["OID1"])
                self.use_real_recorder()
                self.core.LATE_FILLS_TIMEOUT = 1
                self.connector.on_cancel = confirm_and_report_a_trade_later
                if canceller == "hook":
                    self.strategy.on_stop.side_effect = hook

                await self.app.stop_loop()

                self.assertEqual(
                    first_steps + ["OrderCancelledEvent", "OrderFilledEvent", "remove nonkyc", "closed nonkyc",
                                   "clock", "recorder"],
                    self.steps)
                self.assertEqual([("OID1", "T-OID1", Decimal("0.5"), Decimal("0.05"), 1001000)], self.recorded_fills())
                self.assertEqual(fields(), self.core.stop_record.to_dict())

    async def test_an_order_that_fills_while_another_connector_is_closed_is_not_left(self):
        """Its connector is still there, so the recorder gets the fill. What the record says has to follow."""
        self.start_bot(order_ids=[])
        self.connector.closing_time = 0.3
        other = StandInConnector("kraken", self.step, ["OID1", "OID2"])
        self.core.connector_manager.connectors["kraken"] = other

        def fill():
            other.update("OID1", OrderState.FILLED)
            other.fill("OID1")

        self.connector.on_removal.side_effect = lambda: asyncio.get_running_loop().call_later(0.05, fill)

        await self.app.stop_loop(skip_order_cancellation=True)

        self.assertEqual(
            ["hook", "remove nonkyc", "OrderFilledEvent", "BuyOrderCompletedEvent", "closed nonkyc", "remove kraken",
             "closed kraken", "clock", "recorder"],
            self.steps)
        self.assertEqual(
            fields(in_flight_orders=[{"connector": "kraken", "order_id": "OID2"}]), self.core.stop_record.to_dict())

    async def test_a_fill_that_is_reported_while_its_own_connector_is_closed_is_recorded(self):
        self.start_bot(order_ids=["OID1"])
        self.use_real_recorder()
        self.connector.closing_time = 0.3

        def fill():
            self.connector.update("OID1", OrderState.FILLED)
            self.connector.fill("OID1")

        self.connector.on_removal.side_effect = lambda: asyncio.get_running_loop().call_later(0.05, fill)

        await self.app.stop_loop(skip_order_cancellation=True)

        self.assertEqual([("OID1", "T-OID1", Decimal("2"), Decimal("0.05"), 1001000)], self.recorded_fills())
        self.assertEqual(fields(), self.core.stop_record.to_dict())

    async def test_a_connector_that_is_not_removed_yet_keeps_the_recorder(self):
        """It still reports fills, whether it could not be stopped or the stop was interrupted while it closed."""
        for reason in ("error", "interruption"):
            with self.subTest(reason=reason):
                self.start_bot(order_ids=["OID1"])
                self.use_real_recorder()
                self.connector.closing_time = 0.3
                if reason == "error":
                    self.connector.on_removal.side_effect = RuntimeError("not now")
                    self.assertFalse(await self.core.shutdown(skip_order_cancellation=True))
                else:
                    stop = asyncio.create_task(self.core.shutdown(skip_order_cancellation=True))
                    await self.wait_for_step("remove nonkyc")
                    await self.interrupt(stop)
                self.connector.fill("OID1", Decimal("0.5"))

                self.connector.on_removal.side_effect = None
                self.assertTrue(await self.core.shutdown(skip_order_cancellation=True))

                self.assertEqual(
                    [("OID1", "T-OID1", Decimal("0.5"), Decimal("0.05"), 1001000)], self.recorded_fills())
                self.assertEqual(fields(in_flight_orders=on_nonkyc("OID1")), self.core.stop_record.to_dict())
                self.assertEqual(1, self.steps.count("closed nonkyc"))
                self.assertIsNone(self.core.markets_recorder)

    async def test_a_fill_that_could_not_be_written_is_written_before_the_recorder_stops(self):
        """The tracker takes a trade only once, so nobody reports it again, and it has forgotten the order by then."""
        self.start_bot(order_ids=["OID1"])
        self.use_real_recorder()
        recorder = self.core.markets_recorder

        async def fill(order_ids):
            with patch.object(recorder, "save_market_states", side_effect=OSError("the disk is full")):
                self.connector.fill("OID1")
            self.assertEqual([], self.recorded_fills())
            await self.connector.update("OID1", OrderState.FILLED)
            return await self.connector.refuse(order_ids)

        self.connector.on_cancel = fill
        self.connector.on_removal.side_effect = self.connector.tracker._cached_orders.clear

        await self.app.stop_loop()

        self.assertEqual([("OID1", "T-OID1", Decimal("2"), Decimal("0.05"), 1001000)], self.recorded_fills())
        self.assertEqual(fields(), self.core.stop_record.to_dict())

    async def test_a_stop_is_not_complete_as_long_as_a_fill_cannot_be_written(self):
        self.start_bot(order_ids=["OID1"])
        self.use_real_recorder()
        recorder = self.core.markets_recorder

        with patch.object(recorder, "save_market_states", side_effect=OSError("the disk is full")):
            self.connector.fill("OID1")
            await self.connector.update("OID1", OrderState.FILLED)
            self.assertFalse(await self.core.shutdown())

        self.assertEqual([], self.recorded_fills())
        self.assertEqual(
            fields(stop_complete=False, errors=[
                "Stopping the recorder: RuntimeError('These trades are not in the database: T-OID1 of order OID1')"]),
            self.core.stop_record.to_dict())
        self.assertIs(recorder, self.core.markets_recorder)
        with self.start_that() as initialized:
            self.assertFalse(await self.core.start_strategy("a_strategy"))
        initialized.assert_not_awaited()

        self.assertTrue(await self.core.shutdown())

        self.assertEqual([("OID1", "T-OID1", Decimal("2"), Decimal("0.05"), 1001000)], self.recorded_fills())
        self.assertEqual(fields(), self.core.stop_record.to_dict())
        self.assertIsNone(self.core.markets_recorder)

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
        """Every order that it was asked to cancel counts as open, also if it has accepted the cancellation."""
        for on_cancel, reason in ((StandInConnector.refuse, "failed"), (StandInConnector.accept, "not confirmed")):
            with self.subTest(on_cancel=on_cancel.__name__):
                self.start_bot(connector_class=UnreadableConnector)
                self.connector.on_cancel = on_cancel

                self.assertFalse(await self.core.cancel_outstanding_orders())
                await self.app.exit_loop()

                self.app.app.exit.assert_not_called()
                for order_id in ("OID1", "OID2"):
                    self.assertIn(f"Order {order_id} on nonkyc may still be open.", self.told())

                await self.app.stop_loop()

                self.assertEqual(
                    fields(cancel_failures=on_nonkyc("OID1", "OID2", reason=reason),
                           in_flight_orders=on_nonkyc("OID1", "OID2"),
                           errors=["Reading the orders on nonkyc: RuntimeError('no orders')"]),
                    self.core.stop_record.to_dict())

    async def test_an_exit_does_not_take_skipped_orders_that_cannot_be_read_for_cancelled(self):
        """The connector is gone by then. It has named the orders by its other list, or has not said anything."""
        for is_list_readable, order_ids in ((True, ("OID1", "OID2")), (False, ())):
            with self.subTest(is_list_readable=is_list_readable):
                self.start_bot(connector_class=UnreadableConnector)
                self.connector.is_list_readable = is_list_readable

                await self.app.stop_loop(skip_order_cancellation=True)

                error = "Reading the orders on nonkyc: RuntimeError('no orders')"
                self.assertEqual(
                    fields(in_flight_orders=on_nonkyc(*order_ids), errors=[error]), self.core.stop_record.to_dict())
                self.assertEqual({}, self.core.connectors)
                self.app.notify.reset_mock()

                await self.app.exit_loop()

                self.app.app.exit.assert_not_called()
                for text in [error, "exit -f"] + [f"Order {order_id} on nonkyc" for order_id in order_ids]:
                    self.assertIn(text, self.told())

                await self.app.exit_loop(force=True)

                self.app.app.exit.assert_called_once_with()

    async def test_the_skip_flag_leaves_the_orders_open_and_names_them(self):
        for way in ("stop", "exit", "shutdown"):
            with self.subTest(way=way):
                self.start_bot()

                await self.stop(way, skip_order_cancellation=True)

                self.assertEqual(["hook", "remove nonkyc", "closed nonkyc", "clock", "recorder"], self.steps)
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

    async def test_a_start_right_after_a_stop_waits_for_another_stop_that_is_waiting(self):
        """That stop was asked for before the start. It would take the start for its own and end it."""
        self.core.KILL_TIMEOUT = 5
        may_go_on = asyncio.Event()

        async def confirm_when_told(order_ids):
            await may_go_on.wait()
            return await self.connector.confirm(order_ids)

        async def stop_and_start():
            await self.core.shutdown()
            return await self.core.start_strategy("a_strategy")

        self.connector.on_cancel = confirm_when_told
        with self.start_that() as initialized:
            first = asyncio.create_task(stop_and_start())
            await self.wait_for_step("cancel nonkyc")
            record = self.core.stop_record
            second = asyncio.create_task(self.core.shutdown())
            await asyncio.sleep(0.05)
            may_go_on.set()

            self.assertFalse(await first)
            self.assertTrue(await second)
            initialized.assert_not_awaited()
            self.assertIs(record, self.core.stop_record)
            self.assertEqual(self.ALL_STEPS, self.steps)
            self.assertEqual(fields(), record.to_dict())

            self.assertTrue(await self.core.start_strategy("a_strategy"))

    async def test_a_second_stop_completes_one_that_was_interrupted(self):
        """This is what happens to a synchronous stop over MQTT after 30 seconds."""
        self.core.KILL_TIMEOUT = 60
        self.connector.on_cancel = self.connector.hang
        first = asyncio.create_task(self.app.stop_loop())
        await self.wait_for_step("cancel nonkyc")
        await self.interrupt(first)

        self.assertEqual(
            fields(stop_complete=False, in_flight_orders=on_nonkyc("OID1", "OID2"),
                   errors=["The stop: interrupted before it had finished"]),
            self.core.stop_record.to_dict())
        with self.start_that() as initialized:  # it would go on with the connector and the recorder of this run
            self.assertFalse(await self.core.start_strategy("a_strategy"))
        initialized.assert_not_awaited()

        self.connector.on_cancel = self.connector.confirm
        self.assertTrue(await self.core.shutdown())

        self.assertEqual(["hook", "cancel nonkyc"] + self.ALL_STEPS[1:], self.steps)
        self.assertEqual(fields(), self.core.stop_record.to_dict())

    async def test_an_interrupted_stop_keeps_what_the_sweep_has_found_out(self):
        """The exchange has accepted both cancellations, and one of the orders has ended since."""
        self.core.CANCEL_CONFIRMATION_TIMEOUT = 60
        self.connector.on_cancel = self.connector.accept
        stop = asyncio.create_task(self.app.stop_loop())
        await self.wait_until(lambda: self.core.stop_record and self.core.stop_record.cancel_failures)
        self.assertEqual(on_nonkyc("OID1", "OID2", reason="not confirmed"), self.core.stop_record.cancel_failures)

        await self.connector.update("OID1", OrderState.CANCELED)
        await self.interrupt(stop)

        self.assertEqual(
            fields(stop_complete=False, cancel_failures=on_nonkyc("OID2", reason="not confirmed"),
                   in_flight_orders=on_nonkyc("OID2"), errors=["The stop: interrupted before it had finished"]),
            self.core.stop_record.to_dict())

    async def test_a_stop_that_was_interrupted_in_the_hook_calls_it_again(self):
        async def hang():
            self.step("hook")
            await asyncio.sleep(60)

        self.strategy.on_stop.side_effect = hang
        first = asyncio.create_task(self.app.stop_loop())
        await self.wait_for_step("hook")
        await self.interrupt(first)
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

        # Everything is closed all the same, so the bot can start again.
        with self.start_that():
            self.assertTrue(await self.core.start_strategy("a_strategy"))

    async def test_a_stop_is_not_complete_if_the_strategy_or_the_clock_did_not_stop(self):
        """Another stop makes up for it. Before that, a start is refused."""
        def refuse_the_strategy(iterator):
            if iterator is self.strategy:
                raise RuntimeError("not now")

        async def run_and_fail_at_the_end():
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                raise RuntimeError("not now")

        for step in ("Stopping the strategy", "Stopping the clock"):
            with self.subTest(step=step):
                self.start_bot()
                if step == "Stopping the strategy":
                    self.core.clock.remove_iterator.side_effect = refuse_the_strategy
                else:
                    self.core._clock_task = asyncio.create_task(run_and_fail_at_the_end())
                kill_switch = self.core.kill_switch = Mock()

                self.assertFalse(await self.core.shutdown())
                self.assertEqual(
                    fields(stop_complete=False, errors=[f"{step}: failed, see the log"]),
                    self.core.stop_record.to_dict())
                with self.start_that() as initialized:
                    self.assertFalse(await self.core.start_strategy("a_strategy"))
                initialized.assert_not_awaited()

                self.assertTrue(await self.core.shutdown())
                self.assertEqual(fields(), self.core.stop_record.to_dict())
                kill_switch.stop.assert_called_once_with()
                with self.start_that():
                    self.assertTrue(await self.core.start_strategy("a_strategy"))

    async def test_a_clock_that_never_ran_is_let_go_of_too(self):
        """A start that did not finish can leave one. The next start would take it for a clock that runs."""
        self.core._is_running = False

        self.assertTrue(await self.core.shutdown())

        self.assertIsNone(self.core.clock)
        self.assertEqual(self.ALL_STEPS, self.steps)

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

    async def test_an_exit_after_a_stop_that_has_left_orders_has_to_be_forced(self):
        """The connector is gone by then, so nobody can say what has become of the orders."""
        self.connector.on_cancel = self.connector.refuse
        await self.app.stop_loop()
        self.app.notify.reset_mock()

        await self.app.exit_loop()

        for text in ("Order OID1 on nonkyc", "Order OID2 on nonkyc", "exit -f"):
            self.assertIn(text, self.told())
        self.app.app.exit.assert_not_called()
        self.app.mqtt_stop.assert_not_called()

        await self.app.exit_loop(force=True)

        self.app.app.exit.assert_called_once_with()
        self.app.mqtt_stop.assert_called_once_with()

    async def test_an_exit_that_cannot_close_everything_can_be_repeated_or_forced(self):
        for force in (False, True):
            with self.subTest(force=force):
                self.start_bot()
                self.recorder.stop.side_effect = RuntimeError("not now")

                await self.app.exit_loop()

                for text in ("Stopping the recorder: RuntimeError('not now')", "exit -f"):
                    self.assertIn(text, self.told())
                self.assertIs(self.recorder, self.core.markets_recorder)
                self.app.app.exit.assert_not_called()
                self.app.mqtt_stop.assert_not_called()

                if not force:
                    self.recorder.stop.side_effect = None
                await self.app.exit_loop(force=force)

                self.assertIs(not force, self.core.stop_record.stop_complete)
                self.app.app.exit.assert_called_once_with()
                self.app.mqtt_stop.assert_called_once_with()

    async def test_a_new_start_clears_the_record(self):
        await self.app.stop_loop()
        self.assertIsNotNone(self.core.stop_record)

        with self.start_that():
            self.assertTrue(await self.core.start_strategy("a_strategy"))

        self.assertIsNone(self.core.stop_record)

    async def test_a_start_after_an_exit_that_was_refused_waits_for_a_stop(self):
        """It would trade with the connector of the last run, and write under its run identifier."""
        self.connector.on_cancel = self.connector.refuse
        await self.app.exit_loop()
        record = self.core.stop_record

        with self.start_that() as initialized:
            self.assertFalse(await self.core.start_strategy("a_strategy"))
            initialized.assert_not_awaited()
            self.assertIs(record, self.core.stop_record)

            await self.app.stop_loop()
            self.assertEqual({}, self.core.connectors)
            self.assertIsNone(self.core.markets_recorder)
            self.assertTrue(await self.core.start_strategy("a_strategy"))

    async def begin_a_start_that_waits(self):
        """Its strategy is on the clock, and its connector is not ready."""
        self.core.strategy, self.core._strategy_running = None, False
        self.connector.ready = False
        self.kill_switch_start = Mock()

        async def initialize():
            self.core.strategy = self.strategy

        async def execute():
            self.step("waiting")
            await self.core._wait_till_ready(self.kill_switch_start)

        steps = self.start_that(initialize, execute)
        steps.__enter__()
        self.addCleanup(steps.__exit__, None, None, None)
        start = asyncio.create_task(self.core.start_strategy("a_strategy"))
        await self.wait_for_step("waiting")
        return start

    async def test_a_stop_ends_a_start_that_still_waits(self):
        """Without connectors every connector is ready, so the start would go on and call the bot running."""
        clock = self.core.clock
        start = await self.begin_a_start_that_waits()
        self.assertFalse(await self.core.start_strategy("another_strategy"))

        await self.app.stop_loop()

        self.assertFalse(await asyncio.wait_for(start, 5))
        self.kill_switch_start.assert_not_called()
        self.assertFalse(self.core._strategy_running)
        self.assertIsNone(self.core.strategy)
        clock.remove_iterator.assert_any_call(self.strategy)
        self.assertEqual(["waiting"] + self.ALL_STEPS, self.steps)
        self.assertEqual(fields(), self.core.stop_record.to_dict())

    async def test_a_start_that_is_still_checked_does_not_go_on_after_a_stop(self):
        """It waits for Gateway, and the core does not know of it yet. Another start, after the stop, works."""
        for way in ("stop", "exit", "shutdown"):
            with self.subTest(way=way):
                self.start_bot()
                self.core.strategy, self.core._strategy_running = None, False
                self.core.strategy_name, self.app.strategy_file_name = "a_strategy", "a_config.yml"
                self.app._peek_config = Mock(return_value={"script_file_name": "a_strategy.py"})
                gateway_answers = asyncio.Event()

                async def ask_gateway():
                    self.step("asking")
                    await gateway_answers.wait()

                self.core._gateway_monitor = Mock(ensure_gateway_connectors_registered=ask_gateway)
                with self.start_that() as initialized, \
                        patch("hummingbot.client.command.start_command.init_logging"):
                    start = asyncio.create_task(self.app.start_check(v2_conf="a_config.yml", is_quickstart=True))
                    await self.wait_for_step("asking")

                    await self.stop(way)
                    self.assertFalse(start.done())
                    gateway_answers.set()
                    await start

                    initialized.assert_not_awaited()
                    self.assertFalse(self.core._strategy_running)
                    self.assertEqual(fields(), self.core.stop_record.to_dict())
                    self.assertIn("The bot was stopped before the strategy had started.", self.told())

                    await self.app.start_check(v2_conf="a_config.yml")
                    initialized.assert_awaited_once()
                    self.assertTrue(self.core._strategy_running)

    async def test_a_start_that_its_caller_gives_up_is_cancelled_and_can_be_stopped(self):
        """This is what happens to a synchronous start over MQTT after 30 seconds."""
        clock = self.core.clock
        await self.interrupt(await self.begin_a_start_that_waits())
        self.assertIsNone(self.core.stop_record)

        self.assertTrue(await self.core.shutdown())

        clock.remove_iterator.assert_any_call(self.strategy)
        self.assertEqual(["waiting"] + self.ALL_STEPS, self.steps)
        self.assertEqual(fields(), self.core.stop_record.to_dict())
