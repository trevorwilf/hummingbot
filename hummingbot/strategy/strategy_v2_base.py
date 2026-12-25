import asyncio
import hashlib
import importlib
import inspect
import logging
import os
import time
from decimal import Decimal
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

import numpy as np
import pandas as pd
import yaml
from pydantic import BaseModel, Field, field_validator

from hummingbot.client import settings
from hummingbot.client.config.config_data_types import BaseClientModel
from hummingbot.client.ui.interface_utils import format_df_for_printout
from hummingbot.connector.client_order_tracker import ClientOrderTracker
from hummingbot.connector.connector_base import ConnectorBase
from hummingbot.connector.exchange_py_base import ExchangePyBase
from hummingbot.connector.markets_recorder import MarketsRecorder
from hummingbot.connector.utils import split_hb_trading_pair
from hummingbot.core.clock import Clock
from hummingbot.core.data_type.common import MarketDict, PositionMode, PriceType, TradeType
from hummingbot.core.data_type.limit_order import LimitOrder
from hummingbot.core.event.events import OrderType, PositionAction
from hummingbot.core.utils.async_utils import safe_ensure_future
from hummingbot.data_feed.candles_feed.data_types import CandlesConfig
from hummingbot.data_feed.market_data_provider import MarketDataProvider
from hummingbot.exceptions import InvalidController
from hummingbot.logger import HummingbotLogger
from hummingbot.remote_iface.mqtt import ETopicPublisher
from hummingbot.strategy.market_trading_pair_tuple import MarketTradingPairTuple
from hummingbot.strategy.strategy_py_base import StrategyPyBase
from hummingbot.strategy_v2.controllers.controller_base import ControllerBase, ControllerConfigBase
from hummingbot.strategy_v2.controllers.directional_trading_controller_base import (
    DirectionalTradingControllerConfigBase,
)
from hummingbot.strategy_v2.controllers.market_making_controller_base import MarketMakingControllerConfigBase
from hummingbot.strategy_v2.executors.data_types import PositionSummary
from hummingbot.strategy_v2.models.base import RunnableStatus
from hummingbot.strategy_v2.models.executor_actions import (
    CreateExecutorAction,
    ExecutorAction,
    StopExecutorAction,
    StoreExecutorAction,
)
from hummingbot.strategy_v2.models.executors_info import ExecutorInfo

lsb_logger = None
s_decimal_nan = Decimal("NaN")

# Per-file fault isolation for controller config (hot-)loading: full config path -> content
# key (sha256 of the content that failed, or an mtime fallback when unreadable). A broken
# YAML is warned about ONCE per distinct content -- not on every tick -- and a subsequent
# successful load of the same file logs recovery at INFO and clears the entry.
_controller_config_load_failures: Dict[str, str] = {}


def _controller_config_content_key(raw_content: Optional[str], full_path: str) -> str:
    if raw_content is not None:
        return hashlib.sha256(raw_content.encode("utf-8", errors="replace")).hexdigest()
    try:
        return f"mtime:{os.path.getmtime(full_path)}"
    except OSError:
        return "unreadable"


# Lazy-loaded to avoid circular import (strategy_v2_base -> executor_orchestrator -> executors -> strategy_v2_base)
ExecutorOrchestrator = None


def _get_executor_orchestrator_class():
    global ExecutorOrchestrator
    if ExecutorOrchestrator is None:
        from hummingbot.strategy_v2.executors.executor_orchestrator import ExecutorOrchestrator as _cls
        ExecutorOrchestrator = _cls
    return ExecutorOrchestrator


class StrategyV2ConfigBase(BaseClientModel):
    """
    Base class for version 2 strategy configurations.
    Every V2 script must have a config class that inherits from this.

    Fields:
    - script_file_name: The script file that this config is for (set via os.path.basename(__file__) in subclass).
    - controllers_config: Optional controller configuration file paths.
    - candles_config: Candles configurations for strategy-level data feeds. Controllers may also define their own candles.

    Markets are defined via the update_markets() method, which subclasses should override to specify their required markets.
    This ensures consistency with controller configurations and allows for programmatic market definition.

    Subclasses can define their own `candles_config` field using the
    static utility method `parse_candles_config_str()`.
    """
    script_file_name: str = ""
    controllers_config: List[str] = Field(
        default=[],
        json_schema_extra={
            "prompt": "Enter controller configurations (comma-separated file paths), leave it empty if none: ",
            "prompt_on_new": True,
        }
    )

    @field_validator("controllers_config", mode="before")
    @classmethod
    def parse_controllers_config(cls, v):
        # Parse string input into a list of file paths
        if isinstance(v, str):
            if v == "":
                return []
            return [item.strip() for item in v.split(',') if item.strip()]
        if v is None:
            return []
        return v

    def load_controller_configs(self):
        """Load all controller configs with PER-FILE fault isolation.

        A file that fails to read/parse/validate is skipped so the remaining configs still
        load: the error can never raise out of update_controllers_configs() -> on_tick() and
        freeze every controller (2026-07-11: one out-of-order sell_prices hot-edit stopped
        ALL controllers for 2m23s). The affected controller keeps its last-known-good config
        (update_controllers_configs simply receives no update for it); at startup it is
        skipped with a warning. The warning is de-duplicated by content hash -- it re-fires
        only when the broken file actually changes -- and a subsequent successful load logs
        the recovery at INFO.
        """
        loaded_configs = []
        for config_path in self.controllers_config:
            full_path = os.path.join(settings.CONTROLLERS_CONF_DIR_PATH, config_path)
            raw_content: Optional[str] = None
            try:
                with open(full_path, 'r') as file:
                    raw_content = file.read()
                config_data = yaml.safe_load(raw_content)

                controller_type = config_data.get('controller_type')
                controller_name = config_data.get('controller_name')

                if not controller_type or not controller_name:
                    raise ValueError(f"Missing controller_type or controller_name in {config_path}")

                module_path = f"{settings.CONTROLLERS_MODULE}.{controller_type}.{controller_name}"
                module = importlib.import_module(module_path)

                config_class = next((member for member_name, member in inspect.getmembers(module)
                                     if inspect.isclass(member) and member not in [ControllerConfigBase,
                                                                                   MarketMakingControllerConfigBase,
                                                                                   DirectionalTradingControllerConfigBase]
                                     and (issubclass(member, ControllerConfigBase))), None)
                if not config_class:
                    raise InvalidController(f"No configuration class found in the module {controller_name}.")

                loaded_configs.append(config_class(**config_data))
            except Exception as e:
                content_key = _controller_config_content_key(raw_content, full_path)
                if _controller_config_load_failures.get(full_path) != content_key:
                    _controller_config_load_failures[full_path] = content_key
                    logging.getLogger(__name__).warning(
                        f"Skipping controller config {config_path}: {e}. The controller keeps its "
                        f"last-known-good config (or is skipped at startup) until the file is fixed."
                    )
                continue
            if full_path in _controller_config_load_failures:
                del _controller_config_load_failures[full_path]
                logging.getLogger(__name__).info(
                    f"Controller config {config_path} reloaded successfully after a previous failure."
                )

        return loaded_configs

    @staticmethod
    def parse_markets_str(v: str) -> Dict[str, Set[str]]:
        markets_dict = {}
        if v.strip():
            exchanges = v.split(':')
            for exchange in exchanges:
                parts = exchange.split('.')
                if len(parts) != 2 or not parts[1]:
                    raise ValueError(f"Invalid market format in segment '{exchange}'. "
                                     "Expected format: 'exchange.tp1,tp2'")
                exchange_name, trading_pairs = parts
                markets_dict[exchange_name] = set(trading_pairs.split(','))
        return markets_dict

    @staticmethod
    def parse_candles_config_str(v: str) -> List[CandlesConfig]:
        configs = []
        if v.strip():
            entries = v.split(':')
            for entry in entries:
                parts = entry.split('.')
                if len(parts) != 4:
                    raise ValueError(f"Invalid candles config format in segment '{entry}'. "
                                     "Expected format: 'exchange.tradingpair.interval.maxrecords'")
                connector, trading_pair, interval, max_records_str = parts
                try:
                    max_records = int(max_records_str)
                except ValueError:
                    raise ValueError(f"Invalid max_records value '{max_records_str}' in segment '{entry}'. "
                                     "max_records should be an integer.")
                config = CandlesConfig(
                    connector=connector,
                    trading_pair=trading_pair,
                    interval=interval,
                    max_records=max_records
                )
                configs.append(config)
        return configs

    def update_markets(self, markets: MarketDict) -> MarketDict:
        """
        Update the markets dict with strategy-specific markets.
        Subclasses should override this method to add their markets.

        :param markets: Current markets dictionary
        :return: Updated markets dictionary
        """
        return markets


class StrategyV2Base(StrategyPyBase):
    """
    Unified base class for both simple script strategies and V2 strategies using smart components.

    V2 infrastructure (MarketDataProvider, ExecutorOrchestrator, actions_queue) is always initialized.
    When config is a StrategyV2ConfigBase, controllers are loaded and orchestration runs automatically.
    When config is None or a simple BaseModel, simple scripts can still use executors and market data on demand.
    """
    # Class-level markets definition used by both simple scripts and V2 strategies
    markets: Dict[str, Set[str]] = {}

    # V2-specific class attributes
    _last_config_update_ts: float = 0
    closed_executors_buffer: int = 100
    max_executors_close_attempts: int = 10
    # How many seconds a stop waits for the control loops of all controllers to end, and once more after cancelling them
    controller_stop_timeout: float = 5.0
    # How many seconds a stop waits for the trades of orders that have just ended. The order tracker waits as long.
    late_fills_timeout: float = 5.0
    # How many seconds pass between a cancellation that ended without success and the next one of the same order
    cancel_retry_pause: float = 2.0
    config_update_interval: int = 10

    @classmethod
    def logger(cls) -> HummingbotLogger:
        global lsb_logger
        if lsb_logger is None:
            lsb_logger = logging.getLogger(__name__)
        return lsb_logger

    @classmethod
    def update_markets(cls, config: "StrategyV2ConfigBase", markets: MarketDict) -> MarketDict:
        """
        Update the markets dict with strategy-specific markets.
        Subclasses should override this method to add their markets.

        :param config: Strategy configuration
        :param markets: Current markets dictionary
        :return: Updated markets dictionary
        """
        return markets

    @classmethod
    def init_markets(cls, config: BaseModel):
        """
        Initialize the markets that the strategy is going to use. This method is called when the strategy is created in
        the start command. Can be overridden to implement custom behavior.

        Merges markets from controllers and the strategy config via their respective update_markets methods.
        """
        if isinstance(config, StrategyV2ConfigBase):
            markets = MarketDict({})
            # From controllers
            controllers_configs = config.load_controller_configs()
            for controller_config in controllers_configs:
                markets = controller_config.update_markets(markets)
            # From strategy config
            markets = config.update_markets(markets)
            cls.markets = markets
        else:
            raise NotImplementedError

    def initialize_candles(self):
        """
        Initialize candles for the strategy. This method collects candles configurations
        from controllers only.
        """
        # From controllers (after they are initialized). One controller's bad candles
        # feed must not prevent the other controllers — or the process — from starting.
        for controller_id, controller in self.controllers.items():
            try:
                controller.initialize_candles()
            except Exception:
                self.logger().error(
                    f"Failed to initialize candles for controller {controller_id} — "
                    f"its feeds are skipped.", exc_info=True)

    def get_candles_df(self, connector_name: str, trading_pair: str, interval: str) -> pd.DataFrame:
        """
        Get candles data as DataFrame for the specified parameters.

        :param connector_name: Name of the connector (e.g., 'binance')
        :param trading_pair: Trading pair (e.g., 'BTC-USDT')
        :param interval: Candle interval (e.g., '1m', '5m', '1h')
        :return: DataFrame with candle data (OHLCV)
        """
        return self.market_data_provider.get_candles_df(
            connector_name=connector_name,
            trading_pair=trading_pair,
            interval=interval
        )

    def __init__(self, connectors: Dict[str, ConnectorBase], config: Optional[BaseModel] = None):
        """
        Initialize the strategy.

        :param connectors: A dictionary of connector names and their corresponding connector.
        :param config: Optional configuration. If StrategyV2ConfigBase, enables controller orchestration.
        """
        super().__init__()
        self.connectors: Dict[str, ConnectorBase] = connectors
        self.ready_to_trade: bool = False
        self.add_markets(list(connectors.values()))
        self.config = config

        # Always initialize V2 infrastructure
        self.controllers: Dict[str, ControllerBase] = {}
        self.controller_reports: Dict[str, Dict] = {}
        self.market_data_provider = MarketDataProvider(connectors)
        self._is_stop_triggered = False
        # The executors that a stop has found, by controller ID
        self._stopped_executors: Dict[str, List] = {}
        # How each controller has booked its last fills, by controller ID (see ControllerBase.finish)
        self.controller_bookings: Dict[str, Dict[str, Any]] = {}
        # What these bookings go by, by controller ID (see _read_what_to_book)
        self._booked_reports: Dict[str, Tuple[List[ExecutorInfo], List[Dict[str, Any]], List[str], Any]] = {}
        self.mqtt_enabled = False
        self._pub: Optional[ETopicPublisher] = None
        # The last cancellation of each order while it is under way, and when it ended if that was without success, by
        # connector name and order ID
        self._cancel_requests: Dict[Tuple[str, str], asyncio.Future] = {}
        self._failed_cancels: Dict[Tuple[str, str], float] = {}
        # The connector that the order tracker's note of a cancellation is about, by order ID. If orders on several
        # connectors have the same ID, also the note about each of them (see _show_tracker_the_cancel_of)
        self._cancelled_at: Dict[str, str] = {}
        self._shared_cancels: Dict[Tuple[str, str], float] = {}

        self.actions_queue = asyncio.Queue()
        self.listen_to_executor_actions_task: asyncio.Task = asyncio.create_task(self.listen_to_executor_actions())

        # Initialize controllers from config if available
        if isinstance(config, StrategyV2ConfigBase):
            self.initialize_controllers()
            # Initialize candles after controllers are set up
            self.initialize_candles()

        self.executor_orchestrator = _get_executor_orchestrator_class()(
            strategy=self,
            initial_positions_by_controller=self._collect_initial_positions()
        )
        self._wallet_balances_seeded: bool = False
        self._startup_gate = asyncio.Event()  # Controllers wait on this before emitting actions
        self._current_cycle_id: str = ""

    # -------------------------------------------------------------------------
    # Shared methods (simple + V2 modes)
    # -------------------------------------------------------------------------

    def tick(self, timestamp: float):
        """
        Clock tick entry point, is run every second (on normal tick setting).
        Checks if all connectors are ready, if so the strategy is ready to trade.

        :param timestamp: current tick timestamp
        """
        if not self.ready_to_trade:
            self.ready_to_trade = all(ex.ready for ex in self.connectors.values())
            if not self.ready_to_trade:
                for con in [c for c in self.connectors.values() if not c.ready]:
                    self.logger().warning(f"{con.name} is not ready. Please wait...")
                return
            self.executor_orchestrator.initialize_initial_positions()
        else:
            if not self.executor_orchestrator.initial_positions_created:
                # At least one market had no price yet
                self.executor_orchestrator.initialize_initial_positions()
            self.on_tick()

    def _ensure_performance_publisher(self):
        """(Re)arm the MQTT performance publisher whenever the bridge is available.

        The bridge autostart retries in the background with _mqtt set to None between
        attempts (mqtt_command.start_mqtt_async), and `mqtt restart` replaces the gateway
        object entirely. The old one-shot check at strategy start silently lost the race
        (2026-07-13: a bot whose bridge was mid-retry at startup published logs/heartbeats
        but never a performance report, showing as permanently 'stopped' in the dashboard
        while trading normally). Called from start() and every on_tick: once armed against
        the current gateway this is two attribute reads."""
        from hummingbot.client.hummingbot_application import HummingbotApplication
        app = HummingbotApplication._main_app  # never main_application(): that would CREATE one
        mqtt = getattr(app, "_mqtt", None) if app is not None else None
        if mqtt is None:
            return
        if self._pub is not None and getattr(self._pub, "_gateway", None) is mqtt:
            return  # already armed against the CURRENT bridge
        try:
            self._pub = ETopicPublisher("performance", use_bot_prefix=True)
        except Exception:
            return  # bridge went away between the check and the construct: retry next tick
        self.logger().info(
            "MQTT performance publisher armed"
            + ("" if not self.mqtt_enabled else " (re-armed onto a restarted bridge)")
            + "."
        )
        self.mqtt_enabled = True

    def on_tick(self):
        """
        An event which is called on every tick. When controllers are configured, runs executor orchestration.
        Simple scripts override this method for custom logic.
        """
        self._ensure_performance_publisher()
        if self.controllers:
            import time as _tick_time
            self._current_cycle_id = str(int(_tick_time.time() * 1000))
            self.update_executors_info()
            self.update_controllers_configs()
            if self.market_data_provider.ready and not self._is_stop_triggered:
                # One-time wallet balance seeding once connectors and market data are ready
                if not self._wallet_balances_seeded:
                    self._seed_wallet_balances()
                    # Refresh controller views so they see the newly-seeded positions
                    # BEFORE determine_executor_actions() runs. Without this,
                    # check_position_rebalance() would see empty positions_held and
                    # fire a spurious buy order on the first tick.
                    self.update_executors_info()
                # Release startup gate once seeding is done (or was not needed) and every configured initial
                # position exists. A controller that starts without its position would buy it again.
                if (self._wallet_balances_seeded and self.executor_orchestrator.initial_positions_created and
                        not self._startup_gate.is_set()):
                    self.logger().info("Startup gate: wallet seeding complete, releasing controllers for trading")
                    self._startup_gate.set()
                executor_actions: List[ExecutorAction] = self.determine_executor_actions()
                if not self._startup_gate.is_set():
                    # What the strategy itself proposes waits like the controllers do, and is proposed again on the
                    # next tick. Executors can still be stopped and stored.
                    executor_actions = [action for action in executor_actions
                                        if not isinstance(action, CreateExecutorAction)]
                if executor_actions:
                    self.executor_orchestrator.execute_actions(executor_actions)

    def is_startup_ready(self) -> bool:
        return self._startup_gate.is_set()

    def begin_stop(self):
        """
        From now on no new action is carried out, and a running executor places no order. TradingCore calls this in the
        moment in which a stop is asked for, because on_stop() begins later: in a task of its own, and after a stop that
        is still running. It can be called again.
        """
        self._is_stop_triggered = True
        if self.listen_to_executor_actions_task:
            self.listen_to_executor_actions_task.cancel()
        # An executor that has no order at this moment would place one before the orchestrator stops it
        for executors in self.executor_orchestrator.active_executors.values():
            for executor in executors:
                executor.is_paused = True

    async def on_stop(self):
        """
        Called when the strategy is stopped. Every step relies on the ones before it:

        1. From the first moment on, no new action is carried out, and a running executor places no order (begin_stop).
        2. The control loop of every controller ends.
        3. The executors stop, and their orders are cancelled.
        4. Every controller gets the final information about its executors, and books what they have filled.
        5. Only then does the market data provider stop, because the booking reads the wallet and the clock with it.

        A stop can be interrupted before it has finished. The next one calls this again, and it does what is left.
        An order can still fill after this, until its connector is gone (see book_late_fills).
        """
        self.begin_stop()
        await self._end_control_loops()

        # Executors may still need to place position-closing orders during shutdown.
        # A clock/strategy teardown racing with this coroutine can remove StrategyBase's
        # market whitelist first, so restore only missing registrations before asking
        # executors to close. ``add_markets`` also restores the strategy event listeners
        # required to track those final orders.
        active_markets = set(self.active_markets)
        missing_markets = [
            connector for connector in self.connectors.values()
            if connector not in active_markets
        ]
        if missing_markets:
            self.logger().warning(
                "Restoring market registrations required to close active executors during shutdown.")
            self.add_markets(missing_markets)

        # The orchestrator lets go of all executors at the end of its stop, and the controllers still need them.
        for controller_id, executors in self.executor_orchestrator.active_executors.items():
            stopped = self._stopped_executors.setdefault(controller_id, [])
            stopped.extend([executor for executor in executors if executor not in stopped])
        try:
            await self.executor_orchestrator.stop(self.max_executors_close_attempts)
        except Exception:  # nobody calls this again after an error, only after an interruption
            self._finish_controllers()
            raise
        self.executor_orchestrator.await_late_fills()  # at once, so that no fill gets lost in between
        try:
            await self._wait_for_late_fills()
        finally:  # an interruption may be the end, and there is nothing left to do but to book
            self._finish_controllers()
            self.book_late_fills()  # the rows of the executors are older than the wait

        self.market_data_provider.stop()
        self.executor_orchestrator.store_all_executors()
        if self.mqtt_enabled:
            self._pub({controller_id: {} for controller_id in self.controllers.keys()})
            self._pub = None

    async def _end_control_loops(self):
        """
        Stop every controller, and wait until its control loop has ended. That takes up to one update interval. A loop
        that takes too long is cancelled, so that it does nothing any more while the last fills are booked. None of them
        calls on_stop(), because _finish_controllers does.
        """
        tasks: Dict[asyncio.Future, str] = {}
        for controller_id, controller in list(self.controllers.items()):
            controller.is_on_stop_deferred = True
            try:
                stopping = controller.stop()
                if asyncio.iscoroutine(stopping):  # a controller can override it with a coroutine
                    tasks[safe_ensure_future(stopping)] = controller_id
            except Exception:
                self.logger().error(f"Error stopping controller {controller_id}.", exc_info=True)
            if isinstance(controller.control_loop_task, asyncio.Task):
                tasks[controller.control_loop_task] = controller_id
        if not tasks:
            return
        _, running = await asyncio.wait(set(tasks), timeout=self.controller_stop_timeout)
        if running:
            self.logger().warning(
                f"The control loops of these controllers did not end in time and are cancelled: "
                f"{sorted({tasks[task] for task in running})}")
            for task in running:
                task.cancel()
            _, running = await asyncio.wait(running, timeout=self.controller_stop_timeout)
        if running:
            self.logger().error(
                f"The control loops of these controllers are still running, and the stop goes on without them: "
                f"{sorted({tasks[task] for task in running})}")

    async def _wait_for_late_fills(self):
        """
        An exchange can confirm a cancellation before it reports the last trade of that order. The order tracker still
        takes such a trade, and a controller that keeps books has to see it. An executor that was stopped by force has
        only just asked for the cancellation once more.
        """
        if not any(controller.keeps_books for controller in self.controllers.values()):
            return
        deadline = time.monotonic() + self.late_fills_timeout
        while self._can_get_late_fills() and time.monotonic() < deadline:
            await asyncio.sleep(0.1)

    def _can_get_late_fills(self) -> bool:
        """True if an order is open, or has ended a moment ago, was not rejected and did not fill completely."""
        for connector in self.connectors.values():
            tracker = getattr(connector, "_order_tracker", None)
            if isinstance(tracker, ClientOrderTracker) and (tracker.active_orders or any(
                    not order.is_failure and order.executed_amount_base < order.amount
                    for order in tracker.cached_orders.values())):
                return True
        return False

    def _finish_controllers(self):
        """
        Hand the final information about its executors to every controller, and let it book what they have filled. This
        happens once for each of them. Whatever goes wrong with one does not concern the others, and is in its result.
        """
        for controller_id, controller in list(self.controllers.items()):
            if controller_id in self.controller_bookings:
                continue
            reports = self._booked_reports[controller_id] = self._read_what_to_book(controller_id, controller)
            executors_info, unresolved_orders, errors, _ = reports
            errors = list(errors) if controller.keeps_books else []
            try:
                booking = controller.finish(executors_info, unresolved_orders)
            except Exception as e:
                self.logger().error(f"The last step of controller {controller_id} has failed.", exc_info=True)
                errors.append(repr(e))
                booking = {"reason": None, "unresolved_orders": unresolved_orders}
            if errors:
                if booking["reason"]:
                    errors.append(booking["reason"])
                booking = {**booking, "result": "failed", "reason": "; ".join(errors)}
            self.controller_bookings[controller_id] = booking

    def book_late_fills(self):
        """
        An order can fill until its connector is gone: while the rest of the orders are cancelled, and while the
        connectors are closed. TradingCore calls this after each of these steps. It brings the rows of the executors and
        their positions up to date, and every controller that has finished and keeps books repeats its booking, if there
        is something new for it. Without that, this changes nothing. The rows also get what has filled of the orders that
        an earlier run has left open, because the controller has booked that when it finished.
        """
        self.executor_orchestrator.store_late_fills()
        for controller_id, controller in list(self.controllers.items()):
            earlier_reports = self._booked_reports.get(controller_id)
            if not controller.keeps_books or earlier_reports is None:
                continue
            try:
                self.executor_orchestrator.store_fills_of_earlier_orders(
                    controller_id, controller.get_earlier_orders(), controller.fee_of_earlier_fill)
            except Exception:
                self.logger().error(
                    f"What the orders of an earlier run of controller {controller_id} have filled cannot be stored.",
                    exc_info=True)
            # If an executor could not be read, nobody knows how much of it is booked. That is in the result already.
            if earlier_reports[2]:
                continue
            reports = self._read_what_to_book(controller_id, controller)
            if reports == earlier_reports:
                continue
            self._booked_reports[controller_id] = reports
            executors_info, unresolved_orders, errors, _ = reports
            earlier = booking = self.controller_bookings[controller_id]
            reasons = [earlier["reason"], *errors]
            if not errors:
                try:
                    booking = controller.book_late_fills(executors_info, unresolved_orders)
                    reasons.append(booking["reason"])
                except Exception as e:
                    self.logger().error(f"Controller {controller_id} cannot book a late fill.", exc_info=True)
                    reasons.append(repr(e))
            # What was booked before stays booked, and what has failed before was a failure
            reason = "; ".join(dict.fromkeys(reason for reason in reasons if reason)) or None
            has_booked = "booked" in (earlier["result"], booking["result"])
            self.controller_bookings[controller_id] = {
                **booking, "reason": reason,
                "result": "failed" if reason else "booked" if has_booked else booking["result"]}

    def stop_awaiting_late_fills(self):
        """Nothing can fill any more, because the connectors are gone. TradingCore calls this at the end of a stop."""
        self.executor_orchestrator.stop_awaiting_late_fills()
        for controller_id, controller in list(self.controllers.items()):
            try:
                controller.stop_awaiting_late_fills()
            except Exception:
                self.logger().error(f"Controller {controller_id} could not remove its last listener.", exc_info=True)

    def _read_what_to_book(
            self, controller_id: str, controller: ControllerBase
    ) -> Tuple[List[ExecutorInfo], List[Dict[str, Any]], List[str], Any]:
        """
        What the executors of a controller report, which of their orders can still fill, what cannot be read, and what
        the controller itself knows of the orders of an earlier run.
        """
        executors_info, unresolved_orders, errors, earlier_orders = [], [], [], None
        for executor in self._stopped_executors.get(controller_id, []):
            try:
                executor._attach_missed_orders()  # it also takes note of a fill that came after the executor ended
                unresolved_orders.extend(self._orders_left_open(executor))
                executors_info.append(self.executor_orchestrator.report_of(executor))  # the same as in its row
            except Exception as e:
                self.logger().error(
                    f"What executor {executor.config.id} of controller {controller_id} has filled cannot be read.",
                    exc_info=True)
                errors.append(f"executor {executor.config.id} cannot be read: {e!r}")
        try:
            earlier_orders = controller.read_earlier_orders()
        except Exception as e:
            self.logger().error(
                f"The orders of an earlier run of controller {controller_id} cannot be read.", exc_info=True)
            errors.append(f"the orders of an earlier run cannot be read: {e!r}")
        return executors_info, unresolved_orders, errors, earlier_orders

    @staticmethod
    def _orders_left_open(executor) -> List[Dict[str, Any]]:
        """The orders of an executor that can still fill, each with what is known to have filled of it."""
        order = getattr(executor, "_order", None)  # the one order that an order executor has at a time
        left_open = []
        for tracked in executor._current_orders if order is None else [order]:
            if not executor._is_finished(tracked):
                known = executor._with_event_fills(tracked)
                left_open.append({
                    "connector": executor.config.connector_name,
                    "order_id": tracked.order_id,
                    "executor_id": executor.config.id,
                    "filled_base": str(known.executed_amount_base),
                    "filled_quote": str(known.executed_amount_quote),
                    "trade_ids": [] if known.order is None else list(known.order.order_fills),
                })
        return left_open

    def buy(self,
            connector_name: str,
            trading_pair: str,
            amount: Decimal,
            order_type: OrderType,
            price=s_decimal_nan,
            position_action=PositionAction.OPEN) -> str:
        """
        A wrapper function to buy_with_specific_market.

        :param connector_name: The name of the connector
        :param trading_pair: The market trading pair
        :param amount: An order amount in base token value
        :param order_type: The type of the order
        :param price: An order price
        :param position_action: A position action (for perpetual market only)

        :return: The client assigned id for the new order
        """
        market_pair = self._market_trading_pair_tuple(connector_name, trading_pair)
        self.logger().debug(f"Creating {trading_pair} buy order: price: {price} amount: {amount}.")
        return self.buy_with_specific_market(market_pair, amount, order_type, price, position_action=position_action)

    def sell(self,
             connector_name: str,
             trading_pair: str,
             amount: Decimal,
             order_type: OrderType,
             price=s_decimal_nan,
             position_action=PositionAction.OPEN) -> str:
        """
        A wrapper function to sell_with_specific_market.

        :param connector_name: The name of the connector
        :param trading_pair: The market trading pair
        :param amount: An order amount in base token value
        :param order_type: The type of the order
        :param price: An order price
        :param position_action: A position action (for perpetual market only)

        :return: The client assigned id for the new order
        """
        market_pair = self._market_trading_pair_tuple(connector_name, trading_pair)
        self.logger().debug(f"Creating {trading_pair} sell order: price: {price} amount: {amount}.")
        return self.sell_with_specific_market(market_pair, amount, order_type, price, position_action=position_action)

    def cancel(self,
               connector_name: str,
               trading_pair: str,
               order_id: str):
        """
        Cancels an order. While a cancellation of it is under way, no second one is sent.

        The order tracker lets the next one through only after a minute, because cancel_order does not learn how the
        last one ended. Here it is known for every connector that cancels like ExchangePyBase, so an executor that
        asks again gets through after a short pause if the last one ended without success and the order is still open.
        For the others, which for example only queue the request, everything goes through cancel_order.

        Two exchanges can use the same order ID. The cancellation on one of them does not hold back that on the other.

        :param connector_name: The name of the connector
        :param trading_pair: The market trading pair
        :param order_id: The identifier assigned by the client of the order to be cancelled
        """
        market_pair = self._market_trading_pair_tuple(connector_name, trading_pair)
        connector = market_pair.market
        self._show_tracker_the_cancel_of(connector_name, order_id)
        if any(getattr(getattr(connector, name, None), "__func__", None) is not getattr(ExchangePyBase, name)
               for name in ("cancel", "_execute_cancel", "_execute_order_cancel")):
            self.cancel_order(market_trading_pair_tuple=market_pair, order_id=order_id)
            self._keep_the_cancel_of(connector_name, order_id)
            return

        order_key = (connector_name, order_id)
        if order_key in self._cancel_requests:  # also after the minute in which the order tracker knows of it
            return
        tracked_cancels = self.order_tracker.in_flight_cancels  # without the orders that have ended
        # Not the time of the clock: at a stop the clock no longer runs for the strategy
        now = time.monotonic()
        self._failed_cancels = {key: ended for key, ended in self._failed_cancels.items()
                                if key[1] in tracked_cancels or key in self._shared_cancels
                                or now - ended < self.cancel_retry_pause}
        if order_key in self._failed_cancels:
            if now - self._failed_cancels[order_key] < self.cancel_retry_pause:
                return
            del self._failed_cancels[order_key]
            if order_id in connector.in_flight_orders:
                del tracked_cancels[order_id]
        # From here on the same as cancel_order and ExchangePyBase.cancel, except that the request is kept
        if self.order_tracker.check_and_track_cancel(order_id):
            self._keep_the_cancel_of(connector_name, order_id)
            self.log_with_clock(logging.INFO, f"({trading_pair}) Canceling the limit order {order_id}.")
            misses = self._not_found_count(connector, order_id)
            request = safe_ensure_future(connector._execute_cancel(trading_pair, order_id))
            self._cancel_requests[order_key] = request
            request.add_done_callback(lambda ended: self._did_end_cancel(connector, order_key, ended, misses))

    def _show_tracker_the_cancel_of(self, connector_name: str, order_id: str):
        """
        The order tracker knows a cancellation only by the order ID. Before it is asked about an order, take its note
        about an order with the same ID on another exchange away, and give back the one about this order. As long as
        an ID is used on one exchange only, this changes nothing.

        The end of either order removes the note, whichever of them it is about, so there is a copy of each.
        """
        tracked_cancels = self.order_tracker.in_flight_cancels
        expired_before = self.order_tracker.current_timestamp - self.order_tracker.CANCEL_EXPIRY_DURATION
        self._shared_cancels = {
            key: noted_at for key, noted_at in self._shared_cancels.items() if not noted_at < expired_before}
        self._cancelled_at = {key: name for key, name in self._cancelled_at.items() if key in tracked_cancels}
        noted_for = self._cancelled_at.get(order_id, connector_name)
        if noted_for != connector_name:
            self._shared_cancels[(noted_for, order_id)] = tracked_cancels.pop(order_id)
        if (connector_name, order_id) in self._shared_cancels:
            tracked_cancels[order_id] = self._shared_cancels[(connector_name, order_id)]
        self._cancelled_at[order_id] = connector_name

    def _keep_the_cancel_of(self, connector_name: str, order_id: str):
        """Copy the order tracker's note about an order, if there are copies for its ID, so if two exchanges use it."""
        noted_at = self.order_tracker.in_flight_cancels.get(order_id)
        if noted_at is not None and any(key == order_id for _, key in self._shared_cancels):
            self._shared_cancels[(connector_name, order_id)] = noted_at

    def _did_end_cancel(
            self, connector: ExchangePyBase, order_key: Tuple[str, str], request: asyncio.Future, misses: int):
        """
        Takes note of a cancellation that ended without success. One that found no such order on the exchange does not
        count: the connector gives the order up after a few of these, so they stay a minute apart.
        """
        del self._cancel_requests[order_key]
        if (not request.cancelled() and request.exception() is None and request.result() is None
                and self._not_found_count(connector, order_key[1]) <= misses):
            self._failed_cancels[order_key] = time.monotonic()

    @staticmethod
    def _not_found_count(connector: ExchangePyBase, order_id: str) -> int:
        return connector._order_tracker._order_not_found_records.get(order_id, 0)

    def get_active_orders(self, connector_name: str) -> List[LimitOrder]:
        """
        Returns a list of active orders for a connector.
        :param connector_name: The name of the connector.
        :return: A list of active orders
        """
        orders = self.order_tracker.active_limit_orders
        connector = self.connectors[connector_name]
        return [o[1] for o in orders if o[0] == connector]

    def get_assets(self, connector_name: str) -> List[str]:
        """
        Returns a unique list of unique of token names sorted alphabetically

        :param connector_name: The name of the connector

        :return: A list of token names
        """
        result: Set = set()
        for trading_pair in self.markets[connector_name]:
            result.update(split_hb_trading_pair(trading_pair))
        return sorted(result)

    def get_market_trading_pair_tuples(self) -> List[MarketTradingPairTuple]:
        """
        Returns a list of MarketTradingPairTuple for all connectors and trading pairs combination.
        """
        result: List[MarketTradingPairTuple] = []
        for name, connector in self.connectors.items():
            for trading_pair in self.markets[name]:
                result.append(self._market_trading_pair_tuple(name, trading_pair))
        return result

    def get_balance_df(self) -> pd.DataFrame:
        """
        Returns a data frame for all asset balances for displaying purpose.
        """
        columns: List[str] = ["Exchange", "Asset", "Total Balance", "Available Balance"]
        data: List[Any] = []
        for connector_name, connector in self.connectors.items():
            for asset in self.get_assets(connector_name):
                data.append([connector_name,
                             asset,
                             float(connector.get_balance(asset)),
                             float(connector.get_available_balance(asset))])
        df = pd.DataFrame(data=data, columns=columns).replace(np.nan, '', regex=True)
        df.sort_values(by=["Exchange", "Asset"], inplace=True)
        return df

    def active_orders_df(self) -> pd.DataFrame:
        """
        Return a data frame of all active orders for displaying purpose.
        """
        columns = ["Exchange", "Market", "Side", "Price", "Amount", "Age"]
        data = []
        for connector_name, connector in self.connectors.items():
            for order in self.get_active_orders(connector_name):
                age_txt = "n/a" if order.age() <= 0. else pd.Timestamp(order.age(), unit='s').strftime('%H:%M:%S')
                data.append([
                    connector_name,
                    order.trading_pair,
                    "buy" if order.is_buy else "sell",
                    float(order.price),
                    float(order.quantity),
                    age_txt
                ])
        if not data:
            raise ValueError
        df = pd.DataFrame(data=data, columns=columns)
        df.sort_values(by=["Exchange", "Market", "Side"], inplace=True)
        return df

    def format_status(self) -> str:
        """
        Returns status of the current strategy on user balances and current active orders.
        In V2 mode, also shows controller reports and performance summary.
        """
        if not self.ready_to_trade:
            return "Market connectors are not ready."
        lines = []
        warning_lines = []
        warning_lines.extend(self.network_warning(self.get_market_trading_pair_tuples()))

        balance_df = self.get_balance_df()
        lines.extend(["", "  Balances:"] + ["    " + line for line in balance_df.to_string(index=False).split("\n")])

        try:
            df = self.active_orders_df()
            lines.extend(["", "  Orders:"] + ["    " + line for line in df.to_string(index=False).split("\n")])
        except ValueError:
            lines.extend(["", "  No active maker orders."])

        if self.controllers:
            # Controller sections
            performance_data = []

            for controller_id, controller in self.controllers.items():
                lines.append(f"\n{'=' * 60}")
                lines.append(f"Controller: {controller_id}")
                lines.append(f"{'=' * 60}")

                # Controller status
                lines.extend(controller.to_format_status())

                # Last 6 executors table
                executors_list = self.get_executors_by_controller(controller_id)
                if executors_list:
                    lines.append("\n  Recent Executors (Last 3):")
                    # Sort by timestamp and take last 6
                    recent_executors = sorted(executors_list, key=lambda x: x.timestamp, reverse=True)[:3]
                    executors_df = self.executors_info_to_df(recent_executors)
                    if not executors_df.empty:
                        executors_df["age"] = self.current_timestamp - executors_df["timestamp"]
                        executor_columns = ["type", "side", "status", "net_pnl_pct", "net_pnl_quote",
                                            "filled_amount_quote", "is_trading", "close_type", "age"]
                        available_columns = [col for col in executor_columns if col in executors_df.columns]
                        lines.append(format_df_for_printout(executors_df[available_columns],
                                                            table_format="psql", index=False))
                else:
                    lines.append("  No executors found.")

                # Positions table
                positions = self.get_positions_by_controller(controller_id)
                if positions:
                    lines.append("\n  Positions Held:")
                    positions_data = []
                    for pos in positions:
                        positions_data.append({
                            "Connector": pos.connector_name,
                            "Trading Pair": pos.trading_pair,
                            "Side": pos.side.name,
                            "Amount": f"{pos.amount:.4f}",
                            "Value (Quote)": f"{pos.amount * pos.breakeven_price:.2f}",
                            "Breakeven Price": f"{pos.breakeven_price:.6f}",
                            "Unrealized PnL": f"{pos.unrealized_pnl_quote:+.2f}",
                            "Realized PnL": f"{pos.realized_pnl_quote:+.2f}",
                            "Fees": f"{pos.cum_fees_quote:.2f}"
                        })
                    positions_df = pd.DataFrame(positions_data)
                    lines.append(format_df_for_printout(positions_df, table_format="psql", index=False))
                else:
                    lines.append("  No positions held.")

                # Collect performance data for summary table
                performance_report = self.get_performance_report(controller_id)
                if performance_report:
                    performance_data.append({
                        "Controller": controller_id,
                        "Realized PnL": f"{performance_report.realized_pnl_quote:.2f}",
                        "Unrealized PnL": f"{performance_report.unrealized_pnl_quote:.2f}",
                        "Global PnL": f"{performance_report.global_pnl_quote:.2f}",
                        "Global PnL %": f"{performance_report.global_pnl_pct:.2f}%",
                        "Fees": f"${performance_report.cum_fees_quote:.2f}",
                        "Volume Traded": f"{performance_report.volume_traded:.2f}"
                    })

            # Performance summary table
            if performance_data:
                lines.append(f"\n{'=' * 80}")
                lines.append("PERFORMANCE SUMMARY")
                lines.append(f"{'=' * 80}")

                # Calculate global totals
                global_realized = sum(Decimal(p["Realized PnL"]) for p in performance_data)
                global_unrealized = sum(Decimal(p["Unrealized PnL"]) for p in performance_data)
                global_total = global_realized + global_unrealized
                global_fees = sum(Decimal(p["Fees"].replace("$", "")) for p in performance_data)
                global_volume = sum(Decimal(p["Volume Traded"]) for p in performance_data)
                global_pnl_pct = (global_total / global_volume) * 100 if global_volume > 0 else Decimal(0)

                # Add global row
                performance_data.append({
                    "Controller": "GLOBAL TOTAL",
                    "Realized PnL": f"{global_realized:.2f}",
                    "Unrealized PnL": f"{global_unrealized:.2f}",
                    "Global PnL": f"{global_total:.2f}",
                    "Global PnL %": f"{global_pnl_pct:.2f}%",
                    "Fees": f"${global_fees:.2f}",
                    "Volume Traded": f"{global_volume:.2f}"
                })

                performance_df = pd.DataFrame(performance_data)
                lines.append(format_df_for_printout(performance_df, table_format="psql", index=False))
        else:
            # Simple mode: just warnings
            warning_lines.extend(self.balance_warning(self.get_market_trading_pair_tuples()))
            if len(warning_lines) > 0:
                lines.extend(["", "*** WARNINGS ***"] + warning_lines)
            return "\n".join(lines)

        warning_lines.extend(self.balance_warning(self.get_market_trading_pair_tuples()))
        if len(warning_lines) > 0:
            lines.extend(["", "*** WARNINGS ***"] + warning_lines)
        return "\n".join(lines)

    def _market_trading_pair_tuple(self,
                                   connector_name: str,
                                   trading_pair: str) -> MarketTradingPairTuple:
        """
        Creates and returns a new MarketTradingPairTuple

        :param connector_name: The name of the connector
        :param trading_pair: The trading pair
        :return: A new MarketTradingPairTuple object.
        """
        base, quote = split_hb_trading_pair(trading_pair)
        return MarketTradingPairTuple(self.connectors[connector_name], trading_pair, base, quote)

    # -------------------------------------------------------------------------
    # V2-specific methods
    # -------------------------------------------------------------------------

    def start(self, clock: Clock, timestamp: float) -> None:
        """
        Start the strategy.
        :param clock: Clock to use.
        :param timestamp: Current time.
        """
        self._last_timestamp = timestamp
        self.apply_initial_setting()
        # Arm the MQTT performance publisher if the bridge is already up; if not, every
        # tick retries via the same helper (see _ensure_performance_publisher).
        self._ensure_performance_publisher()

        # Start controllers
        for controller in self.controllers.values():
            controller.set_startup_gate(self._startup_gate)
            controller.start()

        self.logger().info(
            f"=== STRATEGY STARTED === controllers={list(self.controllers.keys())} "
            f"connectors={list(self.connectors.keys())} "
            f"wallet_seeded={self._wallet_balances_seeded}"
        )

    def _log_event(self, event_name: str, **kwargs):
        import json, time
        event = {"timestamp": time.time(), "event_name": event_name, "cycle_id": getattr(self, '_current_cycle_id', '')}
        event.update(kwargs)
        self.logger().info(f"[EVENT] {json.dumps(event, default=str)}")

    def apply_initial_setting(self):
        """
        Apply initial settings for the strategy, such as setting position mode and leverage for all connectors.
        """
        pass

    def _collect_initial_positions(self) -> Dict[str, List]:
        """
        Collect initial positions from all controller configurations.
        Returns a dictionary mapping controller_id -> list of InitialPositionConfig.
        """
        if not self.config:
            return {}

        initial_positions_by_controller = {}
        try:
            controllers_configs = self.config.load_controller_configs()
            for controller_config in controllers_configs:
                if hasattr(controller_config, 'initial_positions') and controller_config.initial_positions:
                    initial_positions_by_controller[controller_config.id] = controller_config.initial_positions
        except Exception as e:
            self.logger().error(f"Error collecting initial positions: {e}", exc_info=True)

        return initial_positions_by_controller

    def _seed_wallet_balances(self):
        """
        One-time wallet balance seeding for controllers with use_wallet_balance=True.
        Called from on_tick() once market_data_provider is ready, so connectors have
        fetched balances and prices are available.

        For each market-making controller with the flag enabled, queries the exchange
        for the available base asset balance, computes how much the sell side needs,
        and injects min(available, required) as a PositionHold in the orchestrator.
        The position enters at the current price. Without one it is tried again on the next tick.
        """
        self._wallet_balances_seeded = True  # Set first to avoid re-entry

        self.logger().info(
            f"[cycle={self._current_cycle_id}] Wallet seed pass starting"
        )

        for controller_id, controller in self.controllers.items():
            config = controller.config
            # Only applies to market making controllers with the flag
            if not isinstance(config, MarketMakingControllerConfigBase):
                continue
            if not getattr(config, 'use_wallet_balance', False):
                continue
            # Skip if controller already marked as seeded (e.g., was restarted)
            if getattr(controller, '_wallet_balance_seeded', False):
                continue
            # Skip perpetual connectors (no wallet inventory concept)
            if "_perpetual" in config.connector_name:
                self.logger().info(
                    f"Wallet seed skipped for {controller_id}: perpetual connector"
                )
                controller._wallet_balance_seeded = True
                continue

            try:
                # Get reference price
                reference_price = self.market_data_provider.get_price_by_type(
                    config.connector_name, config.trading_pair, PriceType.MidPrice
                )
                has_price = (reference_price is not None and reference_price.is_finite() and
                             reference_price > Decimal("0"))
            except Exception:  # there is no order book yet, or it is empty
                has_price = False
            if not has_price:
                self.logger().warning(
                    f"Wallet seed deferred for {controller_id}: "
                    f"no valid price for {config.trading_pair}"
                )
                self._wallet_balances_seeded = False  # Retry next tick
                continue

            try:
                seed_amount = controller.compute_wallet_seed_amount(reference_price)
                if seed_amount > Decimal("0"):
                    self.executor_orchestrator.add_wallet_position(
                        controller_id=controller_id,
                        connector_name=config.connector_name,
                        trading_pair=config.trading_pair,
                        side=TradeType.BUY,  # Held base asset = BUY position
                        amount=seed_amount,
                        entry_price=reference_price,
                    )
                controller._wallet_balance_seeded = True
            except Exception as e:
                self.logger().error(
                    f"Wallet seed failed for {controller_id}: {e}", exc_info=True
                )
                controller._wallet_balance_seeded = True  # Don't retry on error

        # Emit startup summary for each controller
        for controller_id, controller in self.controllers.items():
            config = controller.config
            self.logger().info(
                f"[STARTUP SUMMARY] Controller {controller_id}: "
                f"pair={getattr(config, 'trading_pair', 'N/A')}, "
                f"connector={getattr(config, 'connector_name', 'N/A')}, "
                f"use_wallet_balance={getattr(config, 'use_wallet_balance', False)}, "
                f"skip_rebalance={getattr(config, 'skip_rebalance', False)}, "
                f"total_amount_quote={getattr(config, 'total_amount_quote', 'N/A')}"
            )

    def initialize_controllers(self):
        """
        Initialize the controllers based on the provided configuration.
        """
        controllers_configs = self.config.load_controller_configs()
        for controller_config in controllers_configs:
            self.add_controller(controller_config)
            MarketsRecorder.get_instance().store_controller_config(controller_config)

    def add_controller(self, config: ControllerConfigBase):
        try:
            # Generate unique ID if not set to avoid race conditions
            if not config.id or config.id.strip() == "":
                from hummingbot.strategy_v2.utils.common import generate_unique_id
                config.id = generate_unique_id()
            controller = config.get_controller_class()(config, self.market_data_provider, self.actions_queue)
            self.controllers[config.id] = controller
        except Exception as e:
            self.logger().error(f"Error adding controller: {e}", exc_info=True)

    def update_controllers_configs(self):
        """
        Update the controllers configurations based on the provided configuration.
        """
        if not isinstance(self.config, StrategyV2ConfigBase):
            return
        if self._last_config_update_ts + self.config_update_interval < self.current_timestamp:
            self._last_config_update_ts = self.current_timestamp
            controllers_configs = self.config.load_controller_configs()
            for controller_config in controllers_configs:
                if controller_config.id in self.controllers:
                    self.controllers[controller_config.id].update_config(controller_config)
                else:
                    self.add_controller(controller_config)

    async def listen_to_executor_actions(self):
        """
        Asynchronously listen to actions from the controllers and execute them.
        """
        while True:
            try:
                actions = await self.actions_queue.get()
                self.executor_orchestrator.execute_actions(actions)
                self.update_executors_info()
                controller_id = actions[0].controller_id
                controller = self.controllers.get(controller_id)
                controller.executors_info = self.get_executors_by_controller(controller_id)
                controller.executors_update_event.set()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self.logger().error(f"Error executing action: {e}", exc_info=True)

    def update_executors_info(self):
        """
        Update the unified controller reports and publish the updates to the active controllers.
        """
        try:
            # Get all reports in a single call and store them
            self.controller_reports = self.executor_orchestrator.get_all_reports()

            # Update each controller with its specific data
            for controller_id, controller in self.controllers.items():
                controller_report = self.controller_reports.get(controller_id, {})
                controller.executors_info = controller_report.get("executors", [])
                controller.positions_held = controller_report.get("positions", [])
                controller.performance_report = controller_report.get("performance", [])
                controller.executors_update_event.set()
        except Exception as e:
            self.logger().error(f"Error updating controller reports: {e}", exc_info=True)

    @staticmethod
    def is_perpetual(connector: str) -> bool:
        return "perpetual" in connector

    def determine_executor_actions(self) -> List[ExecutorAction]:
        """
        Determine actions based on the provided executor handler report.
        Order: stop → store → create, so outgoing executors release collateral
        before new ones attempt budget validation.
        """
        actions = []
        actions.extend(self.stop_actions_proposal())
        actions.extend(self.store_actions_proposal())
        actions.extend(self.create_actions_proposal())
        return actions

    def create_actions_proposal(self) -> List[CreateExecutorAction]:
        """
        Create actions proposal based on the current state of the executors.
        """
        raise NotImplementedError

    def stop_actions_proposal(self) -> List[StopExecutorAction]:
        """
        Create a list of actions to stop the executors based on order refresh and early stop conditions.
        """
        raise NotImplementedError

    def store_actions_proposal(self) -> List[StoreExecutorAction]:
        """
        Create a list of actions to store the executors that have been stopped. One that its controller still has to book
        waits: once it is stored, no report has it any more.
        """
        potential_executors_to_store = self.filter_executors(
            executors=self.get_all_executors(),
            filter_func=lambda x: x.is_done)
        sorted_executors = sorted(potential_executors_to_store, key=lambda x: x.timestamp, reverse=True)
        if len(sorted_executors) > self.closed_executors_buffer:
            return [StoreExecutorAction(executor_id=executor.id, controller_id=executor.controller_id) for executor in
                    sorted_executors[self.closed_executors_buffer:] if self._is_booked(executor)]
        return []

    def _is_booked(self, executor: ExecutorInfo) -> bool:
        """False if the controller keeps books and they lack something of this executor, or if it cannot say so."""
        controller = self.controllers.get(executor.controller_id)
        if controller is None or not controller.keeps_books:
            return True
        try:
            return bool(controller.has_booked(executor))
        except Exception:
            self.logger().error(
                f"Controller {executor.controller_id} cannot say whether it has booked executor {executor.id}. The "
                f"executor stays in the reports.", exc_info=True)
            return False

    def get_executors_by_controller(self, controller_id: str) -> List[ExecutorInfo]:
        """Get executors for a specific controller from the unified reports."""
        return self.controller_reports.get(controller_id, {}).get("executors", [])

    def get_all_executors(self) -> List[ExecutorInfo]:
        """Get all executors from all controllers."""
        return [executor for executors_list in [report.get("executors", []) for report in self.controller_reports.values()] for executor in executors_list]

    def get_positions_by_controller(self, controller_id: str) -> List[PositionSummary]:
        """Get positions for a specific controller from the unified reports."""
        return self.controller_reports.get(controller_id, {}).get("positions", [])

    def get_performance_report(self, controller_id: str):
        """Get performance report for a specific controller."""
        return self.controller_reports.get(controller_id, {}).get("performance")

    def set_leverage(self, connector: str, trading_pair: str, leverage: int):
        self.connectors[connector].set_leverage(trading_pair, leverage)

    def set_position_mode(self, connector: str, position_mode: PositionMode):
        self.connectors[connector].set_position_mode(position_mode)

    def filter_executors(self, executors: List[ExecutorInfo], filter_func: Callable[[ExecutorInfo], bool]) -> List[ExecutorInfo]:
        return [executor for executor in executors if filter_func(executor)]

    @staticmethod
    def executors_info_to_df(executors_info: List[ExecutorInfo]) -> pd.DataFrame:
        """
        Convert a list of executor handler info to a dataframe.
        """
        df = pd.DataFrame([ei.to_dict() for ei in executors_info])
        # Convert the enum values to integers
        df['status'] = df['status'].apply(lambda x: x.value)

        # Sort the DataFrame
        df.sort_values(by='status', ascending=True, inplace=True)

        # Convert back to enums for display
        df['status'] = df['status'].apply(RunnableStatus)
        return df
