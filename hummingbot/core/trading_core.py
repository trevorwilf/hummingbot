import asyncio
import importlib
import inspect
import logging
import sys
import time
import uuid
from concurrent.futures import Future
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from decimal import Decimal
from enum import Enum
from pathlib import Path
from typing import Any, AsyncIterator, Callable, Dict, FrozenSet, Iterator, List, Optional, Set, Tuple, Type, Union

from sqlalchemy.orm import Query, Session

from hummingbot.client.config.client_config_map import ClientConfigMap
from hummingbot.client.config.config_data_types import BaseClientModel
from hummingbot.client.config.config_helpers import ClientConfigAdapter, get_strategy_starter_file
from hummingbot.client.config.strategy_config_data_types import BaseStrategyConfigMap
from hummingbot.client.performance import PerformanceMetrics
from hummingbot.client.settings import SCRIPT_STRATEGIES_MODULE, STRATEGIES
from hummingbot.connector.connector_metrics_collector import DummyMetricsCollector, MetricsCollector
from hummingbot.connector.exchange_base import ExchangeBase
from hummingbot.connector.markets_recorder import MarketsRecorder
from hummingbot.core.clock import Clock, ClockMode
from hummingbot.core.connector_manager import ConnectorManager
from hummingbot.core.gateway.gateway_http_client import GatewayHttpClient
from hummingbot.core.rate_oracle.rate_oracle import RateOracle
from hummingbot.core.utils.async_utils import safe_ensure_future
from hummingbot.core.utils.kill_switch import KillSwitch
from hummingbot.core.web_assistant.ws_assistant import WSAssistant
from hummingbot.exceptions import InvalidScriptModule
from hummingbot.logger import HummingbotLogger
from hummingbot.model.sql_connection_manager import SQLConnectionManager
from hummingbot.model.trade_fill import TradeFill
from hummingbot.notifier.notifier_base import NotifierBase
from hummingbot.strategy.market_trading_pair_tuple import MarketTradingPairTuple
from hummingbot.strategy.strategy_base import StrategyBase
from hummingbot.strategy.strategy_v2_base import StrategyV2Base, StrategyV2ConfigBase

# Constants
s_decimal_0 = Decimal("0")


class StrategyType(Enum):
    V2 = "v2"
    REGULAR = "regular"


@dataclass
class StopRecord:
    """
    How far a stop has come, and what it has left behind. ``TradingCore`` makes it when a stop begins. A second stop
    goes on with the same record, and a new start clears it.

    The status reply is made in another thread. So every list and dictionary in here is replaced and never changed,
    and ``stop_complete`` is written last and read first.
    """
    bot_run_id: Optional[str] = None
    stop_complete: bool = False
    # An order is named by its connector and its client order ID. A failure also has a reason: "failed", or
    # "not confirmed" if the exchange has accepted the cancellation and the order did not end.
    cancel_failures: List[Dict[str, str]] = field(default_factory=list)
    in_flight_orders: List[Dict[str, str]] = field(default_factory=list)
    # The connectors that did not say which orders they track when they were asked last, so there can be more orders
    unread_connectors: FrozenSet[str] = frozenset()
    # How each controller has booked its last fills, by controller ID. The result is "booked", "nothing_to_book", or
    # "failed" with a reason. unresolved_orders are those that could still be open when it booked last, which is again
    # after each of the later steps in which an order has filled or ended, until the connectors are gone. What they fill
    # after that is not in the books yet. unavailable_fees, if there are any, names the executors with an estimated fee.
    bookings: Dict[str, Any] = field(default_factory=dict)
    # What went wrong, by the step in which it did
    errors: Dict[str, str] = field(default_factory=dict)
    # The steps without which the stop is not complete, and that have raised an error
    failed_steps: FrozenSet[str] = frozenset()

    def note(self, step: str, error: Optional[str] = None, is_required: bool = False):
        """Keep the error of a step. Without an error the step has gone well, and an earlier error is forgotten."""
        errors = {name: text for name, text in self.errors.items() if name != step}
        failed_steps = self.failed_steps - {step}
        if error is not None:
            errors[step] = error
            if is_required:
                failed_steps |= {step}
        self.errors, self.failed_steps = errors, failed_steps

    @property
    def error_texts(self) -> List[str]:
        return [f"{step}: {error}"[:200] for step, error in self.errors.items()]

    def to_dict(self) -> Dict[str, Any]:
        """The fields that the status reply gains."""
        return {
            "stop_complete": self.stop_complete,
            "bot_run_id": self.bot_run_id,
            "cancel_failures": self.cancel_failures,
            "in_flight_orders": self.in_flight_orders,
            "errors": self.error_texts,
            "bookings": self.bookings,
        }

    def what_is_left(self) -> str:
        """What the user has to know after the stop, one line each. Empty if there is nothing."""
        # Most orders are in both lists, but one can be in one of them only.
        orders = dict.fromkeys(
            (order["connector"], order["order_id"]) for order in self.in_flight_orders + self.cancel_failures)
        return "\n".join([f"Order {order_id} on {connector} may still be open." for connector, order_id in orders]
                         + self.error_texts)


@dataclass
class ConnectorShutdown:
    """A connector that a stop removes, until it has closed its connections and has looked at its last messages."""
    connector: ExchangeBase
    # The task that checks its network, and stops and starts it when the connection is lost and is back
    network_monitor: Optional[asyncio.Task]
    # False until the connector was told to stop. If that raises an error, the next stop tells it again.
    is_stopped: bool = False
    # The tasks that it had before, and those that it has started to close its connections
    tasks: Set[asyncio.Task] = field(default_factory=set)
    # The websockets of its order books. The task that reads one also closes it, but the connector does not wait for
    # that. If the closing fails, the connector has already let go of the websocket.
    order_book_streams: Set[WSAssistant] = field(default_factory=set)
    # Waits for these tasks, and sees to it that everything is closed
    end: Optional[asyncio.Task] = None


s_logger = None


class TradingCore:
    """
    Core trading functionality with modular architecture.

    This class provides:
    - Connector management (create, add, remove connectors)
    - Market data access (order books, balances, etc.)
    - Strategy management (optional - can run without strategies)
    - Direct trading capabilities
    - Clock management for real-time operations
    """

    KILL_TIMEOUT = 20.0
    # How long a stop waits for an order to end after the exchange has answered the cancellation. The order tracker
    # itself waits 5 seconds for the trades of an order that was filled.
    CANCEL_CONFIRMATION_TIMEOUT = 6.0
    # How long a stop waits for the trades of orders that have just ended, as long as the order tracker does
    LATE_FILLS_TIMEOUT = 5.0
    # How long a stop waits until a connector has looked at every message it has received. After a message that it cannot
    # read, a connector pauses for 5 seconds.
    UNREAD_MESSAGES_TIMEOUT = 6.0
    # How long a stop waits for a connector to close its connections. A websocket alone can take 10 seconds.
    CONNECTOR_STOP_TIMEOUT = 15.0
    _INTERRUPTED_STEP = "The stop"

    @classmethod
    def logger(cls) -> HummingbotLogger:
        global s_logger
        if s_logger is None:
            s_logger = logging.getLogger(__name__)
        return s_logger

    def __init__(self,
                 client_config: Union[ClientConfigMap, ClientConfigAdapter, Dict[str, Any]],
                 scripts_path: Optional[Path] = None):
        """
        Initialize the trading core.

        Args:
            client_config: Configuration object or dictionary
            scripts_path: Optional path to script strategies directory
        """
        # Convert config to ClientConfigAdapter if needed
        if isinstance(client_config, dict):
            self.client_config_map = self._create_config_adapter_from_dict(client_config)
        elif isinstance(client_config, ClientConfigMap):
            self.client_config_map = ClientConfigAdapter(client_config)
        else:
            self.client_config_map = client_config

        # Strategy paths
        self.scripts_path = scripts_path or Path("scripts")

        # Core components
        self.connector_manager = ConnectorManager(self.client_config_map)
        self.clock: Optional[Clock] = None
        self._clock_task: Optional[asyncio.Task] = None

        # Strategy components (optional)
        self.strategy: Optional[StrategyBase] = None
        self.strategy_name: Optional[str] = None
        self.strategy_config_map: Optional[BaseStrategyConfigMap] = None
        self.strategy_task: Optional[asyncio.Task] = None
        self._strategy_file_name: Optional[str] = None

        # Supporting components
        self.notifiers: List[NotifierBase] = []
        self.kill_switch: Optional[KillSwitch] = None
        self.markets_recorder: Optional[MarketsRecorder] = None
        self.trade_fill_db: Optional[SQLConnectionManager] = None

        # Metrics collectors mapping (connector_name -> MetricsCollector)
        self._metrics_collectors: Dict[str, MetricsCollector] = {}

        # Runtime state
        self.init_time: float = time.time()
        self.start_time: Optional[float] = None
        self._is_running: bool = False
        self._strategy_running: bool = False
        self._trading_required: bool = True
        self._bot_run_id: Optional[str] = None

        # The stop that is running, or the last one. None as long as nobody has stopped the bot since its start.
        self.stop_record: Optional[StopRecord] = None
        # The strategy that this stop has ended. Its controllers still book what fills until the connectors are gone.
        self._stopped_strategy: Optional[StrategyV2Base] = None
        self._stop_lock = asyncio.Lock()
        # The stops that are running or wait for another one
        self._stop_requests: int = 0
        # The tasks of stops that were asked for and may not have begun yet
        self._announced_stops: Set[Union[asyncio.Future, Future]] = set()
        # How many stops were asked for. Whoever waits for something before start_strategy compares it with the number
        # from before, because the bot can have been stopped in the meantime, and the core does not know of that start yet.
        self.stop_count: int = 0
        # The start that is running. A stop ends it.
        self._start_task: Optional[asyncio.Task] = None
        # The connectors that a stop has begun to remove and that have not closed their connections yet, by name
        self._connector_shutdowns: Dict[str, ConnectorShutdown] = {}

        # Config storage for flexible config loading
        self._config_source: Optional[str] = None
        self._config_data: Optional[Dict[str, Any]] = None

        # Backward compatibility properties
        self.market_trading_pairs_map: Dict[str, List[str]] = {}
        self.market_trading_pair_tuples: List[MarketTradingPairTuple] = []
        self._gateway_monitor = GatewayHttpClient.get_instance(self.client_config_map.hb_config.gateway)
        self._gateway_monitor.start_monitor()

    def _create_config_adapter_from_dict(self, config_dict: Dict[str, Any]) -> ClientConfigAdapter:
        """Create a ClientConfigAdapter from a dictionary."""
        client_config = ClientConfigMap()

        # Set configuration values
        for key, value in config_dict.items():
            if hasattr(client_config, key):
                setattr(client_config, key, value)

        return ClientConfigAdapter(client_config)

    @property
    def gateway_monitor(self):
        """Get the gateway monitor instance."""
        return self._gateway_monitor

    @property
    def markets(self) -> Dict[str, ExchangeBase]:
        """Get all markets/connectors (backward compatibility)."""
        return self.connector_manager.get_all_connectors()

    @property
    def connectors(self) -> Dict[str, ExchangeBase]:
        """Get all connectors (backward compatibility)."""
        return self.connector_manager.connectors

    @property
    def strategy_file_name(self) -> Optional[str]:
        """Get the strategy file name."""
        return self._strategy_file_name

    @strategy_file_name.setter
    def strategy_file_name(self, value: Optional[str]):
        """Set the strategy file name."""
        self._strategy_file_name = value

    async def start_clock(self) -> bool:
        """
        Start the clock system without requiring a strategy.

        This allows real-time market data updates and order management
        without needing an active strategy.
        """
        if self.clock is not None:
            self.logger().warning("Clock is already running")
            return False

        try:
            tick_size = self.client_config_map.tick_size
            self.logger().info(f"Creating the clock with tick size: {tick_size}")
            self.clock = Clock(ClockMode.REALTIME, tick_size=tick_size)

            # Add all connectors to clock
            for connector in self.connector_manager.connectors.values():
                if connector is not None:
                    self.clock.add_iterator(connector)
                    # Cancel dangling orders
                    if len(connector.limit_orders) > 0:
                        self.logger().info(f"Canceling dangling limit orders on {connector.name}...")
                        await connector.cancel_all(10.0)

            # Start the clock
            self._clock_task = asyncio.create_task(self._run_clock())
            self._is_running = True
            self.start_time = time.time() * 1e3

            self.logger().info("Clock started successfully")
            return True

        except Exception as e:
            self.logger().error(f"Failed to start clock: {e}")
            return False

    async def stop_clock(self) -> bool:
        """Stop the clock system."""
        if self.clock is None:
            return True

        try:
            # Cancel clock task
            if self._clock_task and not self._clock_task.done():
                self._clock_task.cancel()
                try:
                    await self._clock_task
                except asyncio.CancelledError:
                    pass

            self.clock = None
            self._is_running = False

            self.logger().info("Clock stopped successfully")
            return True

        except Exception as e:
            self.logger().error(f"Failed to stop clock: {e}")
            return False

    async def create_connector(self,
                               connector_name: str,
                               trading_pairs: List[str],
                               trading_required: bool = True,
                               api_keys: Optional[Dict[str, str]] = None) -> ExchangeBase:
        """
        Create a connector instance.

        Args:
            connector_name: Name of the connector
            trading_pairs: List of trading pairs
            trading_required: Whether trading is required
            api_keys: Optional API keys

        Returns:
            ExchangeBase: Created connector
        """
        connector = self.connector_manager.create_connector(
            connector_name, trading_pairs, trading_required, api_keys
        )

        # Add to clock if running
        if self.clock and connector:
            self.clock.add_iterator(connector)

        # Add to markets recorder if exists
        if self.markets_recorder and connector:
            self.markets_recorder.add_market(connector)

        return connector

    def _initialize_metrics_for_connector(self, connector: ExchangeBase, connector_name: str):
        """Initialize metrics collector for a specific connector."""
        try:
            # Get the metrics collector from config
            collector = self.client_config_map.anonymized_metrics_mode.get_collector(
                connector=connector,
                rate_provider=RateOracle.get_instance(),
                instance_id=self.client_config_map.instance_id,
            )

            self.clock.add_iterator(collector)

            # Store the collector
            self._metrics_collectors[connector_name] = collector

            self.logger().debug(f"Metrics collector initialized for {connector_name}")

        except Exception as e:
            self.logger().warning(f"Failed to initialize metrics collector for {connector_name}: {e}")
            # Use dummy collector as fallback
            self._metrics_collectors[connector_name] = DummyMetricsCollector()

    def remove_connector(self, connector_name: str) -> bool:
        """
        Remove a connector.

        Args:
            connector_name: Name of the connector to remove

        Returns:
            bool: True if successfully removed
        """
        connector = self.connector_manager.get_connector(connector_name)

        if connector:
            # A stop of the bot has already stopped the connector, and has waited before it removes it
            shutdown = self._connector_shutdowns.get(connector_name)
            if shutdown is None or not shutdown.is_stopped:
                self._stop_connector(connector_name, connector)

            # Remove from markets recorder if exists
            if self.markets_recorder:
                self.markets_recorder.remove_market(connector)

        return self.connector_manager.remove_connector(connector_name)

    def _stop_connector(self, connector_name: str, connector: ExchangeBase):
        """Stop a connector and take it off the clock. The recorder still listens to it."""
        # Stop and remove metrics collector first
        if connector_name in self._metrics_collectors:
            collector = self._metrics_collectors[connector_name]

            # Remove from clock if it was added
            if self.clock:
                self.clock.remove_iterator(collector)

            # Remove from mapping
            del self._metrics_collectors[connector_name]

            self.logger().debug(f"Metrics collector stopped for {connector_name}")

        # Remove from clock if exists. A start that has failed can leave none, but a connector asks for one.
        connector.stop(self.clock or Clock(ClockMode.REALTIME))
        if self.clock:
            self.clock.remove_iterator(connector)

    def detect_strategy_type(self, strategy_name: str) -> StrategyType:
        """Detect the type of strategy."""
        if self.is_v2_strategy(strategy_name):
            return StrategyType.V2
        elif strategy_name in STRATEGIES:
            return StrategyType.REGULAR
        else:
            raise ValueError(f"Unknown strategy: {strategy_name}")

    def is_v2_strategy(self, strategy_name: str) -> bool:
        """Check if the strategy is a V2 strategy."""
        v2_file = self.scripts_path / f"{strategy_name}.py"
        return v2_file.exists()

    def initialize_markets_recorder(self, db_name: str = None):
        """
        Initialize markets recorder for trade persistence.

        Args:
            db_name: Database name (defaults to strategy file name)
        """
        if not db_name:
            # For V2 strategies with config files, use the config source as db name
            # Otherwise use strategy file name
            if self._config_source and self.is_v2_strategy(self.strategy_name or ""):
                db_name = self._config_source
            else:
                db_name = self._strategy_file_name or "trades"

        if db_name.endswith(".yml") or db_name.endswith(".py"):
            db_name = db_name.split(".")[0]

        self.trade_fill_db = SQLConnectionManager.get_trade_fills_instance(
            self.client_config_map, db_name
        )

        self._bot_run_id = str(uuid.uuid4())
        self.markets_recorder = MarketsRecorder(
            self.trade_fill_db,
            list(self.connector_manager.connectors.values()),
            self._strategy_file_name or db_name,
            self.strategy_name or db_name,
            self.client_config_map.market_data_collection,
            bot_run_id=self._bot_run_id,
        )

        self.markets_recorder.start()
        self.logger().info(f"Markets recorder initialized with database: {db_name}")

    def load_v2_class(self, strategy_name: str) -> Tuple[Type, BaseClientModel]:
        """
        Load V2 strategy class and its config.

        Every V2 strategy must have a config class (subclass of StrategyV2ConfigBase).
        Config is always loaded - either from a YAML file or with defaults.

        Args:
            strategy_name: Name of the V2 strategy

        Returns:
            Tuple of (strategy_class, config_object)
        """
        module = sys.modules.get(f"{SCRIPT_STRATEGIES_MODULE}.{strategy_name}")

        if module is not None:
            strategy_module = importlib.reload(module)
        else:
            strategy_module = importlib.import_module(f".{strategy_name}", package=SCRIPT_STRATEGIES_MODULE)

        try:
            strategy_class = next((member for member_name, member in inspect.getmembers(strategy_module)
                                   if inspect.isclass(member) and
                                   issubclass(member, StrategyV2Base) and
                                   member is not StrategyV2Base))
        except StopIteration:
            raise InvalidScriptModule(f"The module {strategy_name} does not contain any subclass of StrategyV2Base")

        # Always load config class
        try:
            config_class = next((member for member_name, member in inspect.getmembers(strategy_module)
                                 if inspect.isclass(member) and
                                 issubclass(member, BaseClientModel) and
                                 member not in [BaseClientModel, StrategyV2ConfigBase]))
        except StopIteration:
            raise InvalidScriptModule(f"The module {strategy_name} does not contain any subclass of StrategyV2ConfigBase")

        # Load config data from file or use defaults
        config_data = self._load_strategy_config()
        config = config_class(**config_data)
        strategy_class.init_markets(config)

        return strategy_class, config

    def _load_strategy_config(self) -> Dict[str, Any]:
        """
        Load strategy configuration from various sources.

        This method can be overridden by subclasses to load from different sources
        (dict, database, remote API, etc.) instead of filesystem.
        """
        if self._config_data:
            return self._config_data
        elif self._config_source:
            # Load from YAML config file
            return self._load_v2_yaml_config(self._config_source)
        else:
            return {}

    def _load_v2_yaml_config(self, config_file_path: str) -> Dict[str, Any]:
        """Load YAML configuration file for V2 strategies."""
        import yaml

        from hummingbot.client.settings import SCRIPT_STRATEGY_CONF_DIR_PATH

        try:
            # Try direct path first
            if "/" in config_file_path or "\\" in config_file_path:
                config_path = Path(config_file_path)
            else:
                # Assume it's in the V2 strategy config directory
                config_path = SCRIPT_STRATEGY_CONF_DIR_PATH / config_file_path

            with open(config_path, 'r') as file:
                return yaml.safe_load(file)
        except Exception as e:
            self.logger().warning(f"Failed to load config file {config_file_path}: {e}")
            return {}

    async def start_strategy(self,
                             strategy_name: str,
                             strategy_config: Optional[Union[BaseStrategyConfigMap, Dict[str, Any], str]] = None,
                             strategy_file_name: Optional[str] = None) -> bool:
        """
        Start a trading strategy.

        Args:
            strategy_name: Name of the strategy
            strategy_config: Strategy configuration (object, dict, or file path)
            strategy_file_name: Optional file name for the strategy

        Returns:
            bool: True if strategy started successfully
        """
        if self._strategy_running:
            self.logger().warning("Strategy is already running")
            return False
        if self._start_task is not None:
            self.logger().warning("Strategy is already starting")
            return False
        if self._stop_requests or self._announced_stops:
            # The stop would take the connectors away from the new strategy, and its record is still needed. This
            # includes a stop that waits for another one: the lock is free for a moment between the two.
            self.logger().warning("The last stop has not finished yet. Start the strategy again after it.")
            return False
        if self._has_unfinished_stop():
            # The new strategy would trade with the connectors of the last run and write under its run identifier.
            self.logger().warning(
                f"The last stop has not closed everything. Stop the bot again before you start a strategy.\n"
                f"{self.stop_record.what_is_left()}")
            return False

        self.stop_record = None
        self._stopped_strategy = None
        self._start_task = asyncio.ensure_future(
            self._run_start(strategy_name, strategy_config, strategy_file_name))
        try:
            return await self._start_task
        except asyncio.CancelledError:
            if self.stop_record is None:  # it was not a stop, but whoever waits for this start
                raise
            self.logger().warning(f"The bot was stopped before strategy {strategy_name} had started")
            return False
        finally:
            self._start_task = None

    def _has_unfinished_stop(self) -> bool:
        """True if the last stop has left something open that a new start would take over."""
        return self.stop_record is not None and not self.stop_record.stop_complete and any((
            self.connector_manager.connectors, self._connector_shutdowns, self.clock is not None,
            self.markets_recorder is not None))

    async def _run_start(self,
                         strategy_name: str,
                         strategy_config: Optional[Union[BaseStrategyConfigMap, Dict[str, Any], str]],
                         strategy_file_name: Optional[str]) -> bool:
        """What ``start_strategy`` does, in a task of its own, so that a stop can end it while it waits."""
        try:
            self.strategy_name = strategy_name
            self._strategy_file_name = strategy_file_name or strategy_name

            # Store config for later use
            if isinstance(strategy_config, str):
                # File path - will be loaded by _load_strategy_config
                self._config_source = strategy_config
            elif isinstance(strategy_config, dict):
                self._config_data = strategy_config

            # Initialize strategy based on type
            strategy_type = self.detect_strategy_type(strategy_name)

            if strategy_type == StrategyType.V2:
                await self._initialize_v2_strategy()
            else:
                await self._initialize_regular_strategy()

            # Initialize markets for backward compatibility
            self._initialize_markets_for_strategy()

            # Start the trading execution loop
            await self._start_strategy_execution()

            # Start rate oracle (required for PNL calculation). A failover-pool source is
            # told which exchanges this instance trades on so it favors their oracles first.
            rate_oracle = RateOracle.get_instance()
            rate_source = rate_oracle.source
            if self.markets and hasattr(rate_source, "set_preferred_exchanges"):
                rate_source.set_preferred_exchanges(list(self.markets.keys()))
            rate_oracle.start()

            self._strategy_running = True

            self.logger().info(f"Strategy {strategy_name} started successfully")
            return True

        except Exception as e:
            self.logger().error(f"Failed to start strategy {strategy_name}: {e}")
            return False

    async def _initialize_v2_strategy(self):
        """Initialize a V2 strategy using consolidated approach."""
        v2_strategy_class, config = self.load_v2_class(self.strategy_name)

        # Get markets from V2 class
        markets_list = [(conn, list(pairs)) for conn, pairs in v2_strategy_class.markets.items()]

        # Initialize markets using single method
        await self.initialize_markets(markets_list)

        # Create strategy instance (config is always present)
        self.strategy = v2_strategy_class(self.markets, config)

    async def _initialize_regular_strategy(self):
        """Initialize a regular strategy using starter file."""
        start_strategy_func: Callable = get_strategy_starter_file(self.strategy_name)
        if asyncio.iscoroutinefunction(start_strategy_func):
            await start_strategy_func(self)
        else:
            start_strategy_func(self)

    async def _start_strategy_execution(self):
        """
        Start the strategy execution system.
        """
        try:
            # Ensure markets recorder exists (should have been created during market initialization)
            if not self.markets_recorder:
                self.initialize_markets_recorder()

            # Ensure clock exists
            is_new_clock = self.clock is None
            if is_new_clock:
                await self.start_clock()

            # Add strategy to clock
            if self.strategy and self.clock:
                # Restore market states if markets recorder exists. The strategy gets onto the clock only after that:
                # without the orders that are open it would place them a second time.
                if self.markets_recorder:
                    try:
                        for market in self.markets.values():
                            self.markets_recorder.restore_market_states(self._strategy_file_name, market)
                    except Exception:
                        # The clock has not run yet, and must not. The next fill that a connector reports would save that
                        # it has no orders, and then the next start would not find them.
                        if is_new_clock:
                            await self.stop_clock()
                        raise

                self.clock.add_iterator(self.strategy)

                for connector_name, connector in self.connector_manager.connectors.items():
                    if connector_name not in self._metrics_collectors and "_paper_trade" not in connector_name:
                        self.logger().debug(f"Initializing metrics collector for {connector_name} (created outside normal flow)")
                        self._initialize_metrics_for_connector(connector, connector_name)

            # Initialize kill switch if enabled
            if (self._trading_required and
                    self.client_config_map.kill_switch_mode.model_config.get("title") == "kill_switch_enabled"):
                self.kill_switch = self.client_config_map.kill_switch_mode.get_kill_switch(self)
                await self._wait_till_ready(self.kill_switch.start)

            self.logger().info(f"'{self.strategy_name}' strategy execution started.")

        except Exception as e:
            self.logger().error(f"Error starting strategy execution: {e}", exc_info=True)
            raise

    async def _run_clock(self):
        """Run the clock system."""
        with self.clock as clock:
            await clock.run()

    async def _wait_till_ready(self, func: Callable, *args, **kwargs):
        """Wait until all markets are ready before executing function."""
        while True:
            all_ready = all([market.ready for market in self.markets.values()])
            if not all_ready:
                await asyncio.sleep(0.5)
            else:
                if inspect.iscoroutinefunction(func):
                    return await func(*args, **kwargs)
                return func(*args, **kwargs)

    async def stop_strategy(self) -> bool:
        """Stop the currently running strategy."""
        try:
            if not self._strategy_running:
                self.logger().warning("No strategy is currently running")
                return False

            # Remove strategy from clock FIRST to prevent further ticks
            if self.clock is not None and self.strategy is not None:
                self.clock.remove_iterator(self.strategy)

            # Stop the kill switch, also if this is a second try and the clock is gone
            if self.kill_switch is not None:
                self.kill_switch.stop()

            # Stop rate oracle
            RateOracle.get_instance().stop()

            # Clean up strategy components
            self.strategy = None
            self.strategy_task = None
            self.kill_switch = None
            self._strategy_running = False

            self.logger().info("Strategy stopped successfully")
            return True

        except Exception as e:
            self.logger().error(f"Failed to stop strategy: {e}")
            return False

    def announce_stop(self, stop: Union[asyncio.Future, Future]):
        """
        Whoever starts a stop in a task of its own calls this at once. Otherwise a start could get in between, before
        the task begins: it would clear the record of the last stop, and the stop would then end that start.

        :param stop: the task, or for a stop that another thread asks for, a future that is done when the stop is over
        """
        self.stop_count += 1
        self._announced_stops.add(stop)
        stop.add_done_callback(self._announced_stops.discard)
        self._begin_strategy_stop()

    def _begin_strategy_stop(self):
        """The strategy places no order any more from here on, although its stop hook is called later."""
        if isinstance(self.strategy, StrategyV2Base):
            try:
                self.strategy.begin_stop()
            except Exception as e:  # the hook does the same again
                self.logger().error(f"The strategy cannot be told that the stop has begun: {e}", exc_info=True)

    @asynccontextmanager
    async def stopping(self) -> AsyncIterator[StopRecord]:
        """
        Every way to stop the bot runs ``stop_trading`` and ``close_down`` inside of this. A second stop waits for the
        first one. Then it goes on with the same record: it finds nothing to do, or it does what the first one did not.
        """
        if asyncio.current_task() not in self._announced_stops:
            self.stop_count += 1
        self._stop_requests += 1
        self._begin_strategy_stop()  # not every stop is announced, and a start can have made the strategy since
        try:
            async with self._stop_lock:
                if self.stop_record is None:
                    record = StopRecord(bot_run_id=self._bot_run_id if self.markets_recorder else None)
                    self._note_orders_in_flight(record)
                    self.stop_record = record
                record = self.stop_record
                record.note(self._INTERRUPTED_STEP)
                try:
                    await self._end_start()
                    yield record
                except asyncio.CancelledError:
                    record.note(self._INTERRUPTED_STEP, "interrupted before it had finished")
                    self._note_orders_in_flight(record)
                    self._note_bookings()  # there may be no other stop after this one
                    raise
        finally:
            self._stop_requests -= 1
            self._announced_stops.discard(asyncio.current_task())  # a start is welcome again from here on

    async def _end_start(self):
        """
        End a start that still waits, for example until a connector is ready. It would go on after the stop, and call a
        bot running that has no connectors any more. The stop takes down what the start has set up so far.
        """
        start_task = self._start_task
        if start_task is not None:
            start_task.cancel()
            await asyncio.wait({start_task})

    @contextmanager
    def _required_step(self, step: str) -> Iterator[None]:
        """
        A step without which the stop is not complete. If it raises an error, the stop goes on all the same, because
        the orders still have to be cancelled and the records closed.
        """
        try:
            yield
        except Exception as e:
            self.logger().error(f"{step} has failed during the stop: {e}", exc_info=True)
            self.stop_record.note(step, repr(e), is_required=True)
        else:
            self.stop_record.note(step)

    async def stop_trading(self, skip_order_cancellation: bool = False) -> bool:
        """
        The first part of a stop: the strategy ends, and its orders are cancelled.

        :return: False if orders are left that should have been cancelled.
        """
        # Handle V2 strategy specific cleanup first
        if self.strategy and isinstance(self.strategy, StrategyV2Base):
            self._stopped_strategy = self.strategy
            with self._required_step("The stop hook of the strategy"):
                await self.strategy.on_stop()
            self._note_bookings()

        # Stop strategy if running. If its start did not finish, it can be on the clock already, so it counts as running.
        self._strategy_running = self._strategy_running or self.strategy is not None
        if self._strategy_running:
            is_stopped = await self.stop_strategy()
            self.stop_record.note(
                "Stopping the strategy", None if is_stopped else "failed, see the log", is_required=True)

        if skip_order_cancellation:
            return True
        is_nothing_left = await self.cancel_outstanding_orders()
        self._note_bookings()  # an order that it has cancelled can have filled before
        return is_nothing_left

    def _note_bookings(self):
        """
        Let the controllers book what has filled since they did it last, and put into the record how that went. One that
        failed is an error that the user has to know, but another stop could not repair it, so the stop is complete
        without it.
        """
        if self._stopped_strategy is None:
            return
        try:
            self._stopped_strategy.book_late_fills()
            error = None
        except Exception as e:
            self.logger().error(f"The last fills could not be booked: {e}", exc_info=True)
            error = repr(e)
        self.stop_record.note("Booking what filled at last", error)
        bookings = getattr(self._stopped_strategy, "controller_bookings", None) or {}
        self.stop_record.bookings = dict(bookings)
        for controller_id, booking in bookings.items():
            self.stop_record.note(
                f"Booking the last fills of {controller_id}",
                booking["reason"] if booking["result"] == "failed" else None)

    async def close_down(self):
        """
        The second part of a stop: connectors, clock and records. After it the stop is complete, unless a step without
        which it is not has failed. Another stop tries that step again.
        """
        record = self.stop_record
        # An exchange can confirm a cancellation before it reports the last trade of that order. The order tracker still
        # takes such a trade, but once the connector is removed nothing records it. Most orders are cancelled in the stop
        # hook and not in the sweep, so what counts is which orders the trackers have seen end.
        await self._wait_while(
            lambda: any(self._can_get_late_fills(connector) for connector in self.connector_manager.connectors.values()),
            self.LATE_FILLS_TIMEOUT)

        # Stop all metrics collectors first
        for connector_name, collector in list(self._metrics_collectors.items()):
            try:
                if self.clock:
                    self.clock.remove_iterator(collector)
                self.logger().debug(f"Stopped metrics collector for {connector_name}")
            except Exception as e:
                self.logger().error(f"Error stopping metrics collector for {connector_name}: {e}")

        self._metrics_collectors.clear()

        # Remove all connectors, also those that an earlier stop has begun to remove
        is_recorder_needed = False
        for name in {**self.connector_manager.connectors, **self._connector_shutdowns}:
            step = f"Removing the connector {name}"
            with self._required_step(step):
                await self._close_connector(name)
            self._note_bookings()  # it can have reported a fill until now
            # One that is still there can still report a fill
            if step in record.failed_steps and name in self.connector_manager.connectors:
                is_recorder_needed = True

        left_behind = [order for order in record.in_flight_orders
                       if order["connector"] not in self.connector_manager.connectors]
        if left_behind:
            self.logger().warning(
                f"The connectors still tracked these orders when they were removed. They can still be open or fill, and "
                f"nothing records it: {left_behind}")

        # Stop clock if running. A start that did not finish can have left one that never ran.
        if self._is_running or self.clock is not None:
            is_stopped = await self.stop_clock()
            record.note("Stopping the clock", None if is_stopped else "failed, see the log", is_required=True)

        # Stop markets recorder. If a record still cannot be written, the recorder stays and keeps it for the next stop.
        if self.markets_recorder:
            step = "Writing the missed records"
            with self._required_step(step):
                self.markets_recorder.write_missed_records()
            is_recorder_needed = is_recorder_needed or step in record.failed_steps
            with self._required_step("Stopping the recorder"):
                if is_recorder_needed:
                    # The run has ended all the same, and the process can end before there is another stop.
                    self.markets_recorder.write_end_of_run()
                else:
                    self.markets_recorder.stop()
                    self.markets_recorder = None

        # Clear strategy references
        if self._stopped_strategy is not None and not self.connector_manager.connectors:
            self._stopped_strategy.stop_awaiting_late_fills()
            self._stopped_strategy = None
        self.strategy = None
        self.strategy_name = None
        self.strategy_config_map = None
        self._strategy_file_name = None
        self._config_source = None
        self._config_data = None

        record.stop_complete = not record.failed_steps

    @staticmethod
    async def _wait_while(condition: Callable[[], bool], timeout: float):
        deadline = time.monotonic() + timeout
        while condition() and time.monotonic() < deadline:
            await asyncio.sleep(0.1)

    @staticmethod
    def _can_get_late_fills(connector: ExchangeBase) -> bool:
        """True if an order has ended a moment ago, was not rejected, and is not known to have filled completely."""
        tracker = getattr(connector, "_order_tracker", None)
        if tracker is None:
            return False
        try:
            return any(not order.is_failure and order.executed_amount_base < order.amount
                       for order in tracker.cached_orders.values())
        except Exception:  # nobody knows then, and to wait does no harm
            return True

    @staticmethod
    def _unread_messages(connector: ExchangeBase) -> int:
        """How many messages of the exchange a connector has received and not looked at yet. One can be a trade."""
        messages = getattr(getattr(connector, "_user_stream_tracker", None), "user_stream", None)
        return messages.qsize() if isinstance(messages, asyncio.Queue) else 0

    async def _read_last_messages(self, connector: ExchangeBase):
        """
        A message can come in while the connector closes its connections, or behind one after which the connector pauses.
        The connector has already cancelled the task that looks at them, so that task runs once more.
        """
        if not self._unread_messages(connector):
            return
        listener = safe_ensure_future(connector._user_stream_event_listener())
        try:
            await self._wait_while(lambda: self._unread_messages(connector) > 0, self.UNREAD_MESSAGES_TIMEOUT)
        finally:
            listener.cancel()
        await asyncio.wait({listener}, timeout=1)
        unread_messages = self._unread_messages(connector)
        if unread_messages:
            raise RuntimeError(f"{unread_messages} of its messages were not read, and one can be a trade")

    async def _close_connector(self, name: str):
        """
        Stop a connector, wait until it has closed its connections, and only then remove it. A connector that is stopped
        only starts tasks for that. Until they have ended it can still report a trade, and the recorder has to get it.
        So if this raises an error, the connector is still there, and the recorder stays with it until the next stop.
        """
        shutdown = self._connector_shutdowns.get(name)
        if shutdown is None:
            connector = self.connector_manager.connectors[name]
            shutdown = self._connector_shutdowns[name] = ConnectorShutdown(
                connector, getattr(connector, "check_network_task", None))
        connector = shutdown.connector
        if not shutdown.is_stopped:
            # A connector that is stopped soon cancels the task that looks at its messages
            await self._wait_while(lambda: self._unread_messages(connector) > 0, self.UNREAD_MESSAGES_TIMEOUT)
            self._note_tasks(shutdown)
            tasks_before = asyncio.all_tasks()
            try:
                self._stop_connector(name, connector)
            finally:  # nothing else can have started a task in between
                shutdown.tasks |= asyncio.all_tasks() - tasks_before
            shutdown.is_stopped = True

        if shutdown.end is None or shutdown.end.done():
            shutdown.end = asyncio.ensure_future(self._finish_shutdown(shutdown))
        await asyncio.wait({shutdown.end}, timeout=self.CONNECTOR_STOP_TIMEOUT)

        try:
            if not shutdown.end.done():
                raise asyncio.TimeoutError("its connections are still being closed")
            shutdown.end.result()  # raises what has gone wrong
            await self._read_last_messages(connector)
        finally:
            # Its orders can have ended since the sweep. Once it is removed, nobody sees that.
            self._note_orders_in_flight(self.stop_record)
        self.remove_connector(name)
        del self._connector_shutdowns[name]

    async def _finish_shutdown(self, shutdown: ConnectorShutdown):
        """
        The tasks of a connector log an error and end as if nothing had happened. So its network is stopped once more
        after them, and here an error counts. A connector allows that, because a clock that runs also stops it twice. It
        finds nothing to do, or it does what is left. The same goes for the websockets of the order books.
        """
        self._note_tasks(shutdown)  # a websocket can have connected at the moment in which its task was cancelled
        await self._end_network_monitor(shutdown.network_monitor)
        await self._wait_for_ended_tasks(shutdown)
        self._note_tasks(shutdown)  # the network monitor can have started the network again before it ended
        await shutdown.connector.stop_network()
        await self._wait_for_ended_tasks(shutdown)
        for order_book_stream in shutdown.order_book_streams:
            await order_book_stream.disconnect()

    @staticmethod
    async def _end_network_monitor(network_monitor: Optional[asyncio.Task]):
        """
        If the connection was just lost or is just back, this task is stopping the network itself when the connector
        cancels it. ``UserStreamTracker.stop`` takes that for the end of its own task, so the monitor goes on, and it
        would start the network again. It is cancelled until it ends. What it leaves open is closed after it.
        """
        while isinstance(network_monitor, asyncio.Task) and not network_monitor.done():
            network_monitor.cancel()
            await asyncio.wait({network_monitor}, timeout=0.1)

    async def _wait_for_ended_tasks(self, shutdown: ConnectorShutdown):
        """Wait for the tasks that the connector has cancelled, but not for one that it still has."""
        tasks = shutdown.tasks - self._tasks_of(shutdown.connector)
        if tasks:
            await asyncio.wait(tasks)

    def _note_tasks(self, shutdown: ConnectorShutdown):
        """
        Note the tasks that a connector has now, and those that its order book tracker has cancelled before and that have
        not ended. A connector whose connection is lost stops its network by itself, and one can still close a websocket.
        Note the websocket of its order books too. It can be another one than a moment ago, if they connect again.
        """
        order_book_tracker = getattr(shutdown.connector, "order_book_tracker", None)
        cancelled_tasks = getattr(order_book_tracker, "_cancelled_tasks", None)
        shutdown.tasks |= self._tasks_of(shutdown.connector)
        if isinstance(cancelled_tasks, list):
            shutdown.tasks |= set(cancelled_tasks)
        order_book_stream = getattr(getattr(order_book_tracker, "data_source", None), "_ws_assistant", None)
        if order_book_stream is not None:
            shutdown.order_book_streams.add(order_book_stream)

    @staticmethod
    def _tasks_of(connector: ExchangeBase) -> Set[asyncio.Task]:
        """The tasks that a connector and its order book tracker hold. They let go of a task when they cancel it."""
        values = [getattr(connector, "check_network_task", None)]
        for owner in (connector, getattr(connector, "order_book_tracker", None)):
            for value in getattr(owner, "__dict__", {}).values():
                values.extend(value.values() if isinstance(value, dict) else [value])
        return {value for value in values if isinstance(value, asyncio.Task)}

    async def cancel_outstanding_orders(self) -> bool:
        """
        Cancel all outstanding orders. Each connector is asked once. What is left goes into the record of the stop.

        :return: True if certainly nothing is left, also not on a connector that an earlier stop has removed.
        """
        record = self.stop_record or StopRecord()
        self._note_orders_in_flight(record)
        await asyncio.gather(*(self._cancel_orders(name, connector, record)
                               for name, connector in self.connector_manager.connectors.items()))
        self._note_orders_in_flight(record)
        return not (record.unread_connectors or record.in_flight_orders or record.cancel_failures)

    async def _cancel_orders(self, name: str, connector: ExchangeBase, record: StopRecord):
        """
        Ask one connector to cancel its orders, and give them a moment to end. Whether an order has ended is what the
        connector tracks, not the answer to the cancellation: an accepted one can still have to be confirmed, and one
        fails if the order has just been filled. The connector must stay until that fill has reached the recorder.

        The record has the orders that have not ended from the moment of the answer, because a stop can be interrupted.
        """
        step = f"Cancelling the orders on {name}"
        asked, accepted = set(), set()
        try:
            asked.update(order.client_order_id for order in connector.limit_orders)
            if asked:
                # A connector keeps the time limit by itself. The second limit is for one that does not.
                results = await asyncio.wait_for(
                    connector.cancel_all(self.KILL_TIMEOUT), self.KILL_TIMEOUT + self.CANCEL_CONFIRMATION_TIMEOUT)
                asked.update(result.order_id for result in results)
                accepted.update(result.order_id for result in results if result.success or result.accepted)
            record.note(step)
        except Exception as e:
            self.logger().error(f"{step} has failed: {e!r}", exc_info=True)
            record.note(step, repr(e))

        deadline = time.monotonic() + self.CANCEL_CONFIRMATION_TIMEOUT
        left = asked
        self._note_cancel_failures(record, name, left, accepted)
        try:
            while left:
                left = asked.intersection(self._tracked_order_ids(connector))
                accepted |= self._accepted_cancellations(connector)
                self._note_cancel_failures(record, name, left, accepted)
                if not left or time.monotonic() >= deadline:
                    break
                await asyncio.sleep(0.1)
        except Exception:  # _note_orders_in_flight reports it, and what the record says stays
            pass

        if left:
            self.logger().error(f"The cancellation of these orders on {name} failed or was not confirmed: "
                                f"{sorted(left)}")

    @staticmethod
    def _note_cancel_failures(record: StopRecord, name: str, order_ids: Set[str], accepted: Set[str]):
        """Put these orders of one connector into the record, in place of what it says about that connector so far."""
        record.cancel_failures = [failure for failure in record.cancel_failures if failure["connector"] != name] + [
            {"connector": name, "order_id": order_id, "reason": "not confirmed" if order_id in accepted else "failed"}
            for order_id in sorted(order_ids)]

    @staticmethod
    def _accepted_cancellations(connector: ExchangeBase) -> FrozenSet[str]:
        """
        The orders whose cancellation the exchange has accepted by now, for a connector that says so. The answer to an
        earlier cancellation, for example the one of the strategy, can come after the sweep has got its own answers.
        """
        accepted = getattr(connector, "accepted_cancellations", None)
        return accepted if isinstance(accepted, frozenset) else frozenset()

    @staticmethod
    def _tracked_order_ids(connector: ExchangeBase) -> List[str]:
        """The orders that a connector tracks, also those it has lost, because they can still be open."""
        try:
            order_ids = list(connector.in_flight_orders)
        except NotImplementedError:  # a paper trade exchange only has a list of its open orders
            order_ids = [order.client_order_id for order in connector.limit_orders]
        tracker = getattr(connector, "_order_tracker", None)
        if tracker is not None:
            order_ids.extend(tracker.lost_orders)
        return order_ids

    @staticmethod
    def _listed_order_ids(connector: ExchangeBase) -> List[str]:
        """The open orders by the other list of a connector, for one that does not say which orders it tracks."""
        try:
            return [order.client_order_id for order in connector.limit_orders]
        except Exception:  # the record already says that this connector cannot be read
            return []

    def _note_orders_in_flight(self, record: StopRecord):
        """
        Put the orders that the connectors track into the record, and drop the failed cancellations of orders that have
        ended since. What it already says about a connector that is gone stays. If one cannot be read, what the record
        says stays too, and the orders that the connector lists as open are added.
        """
        tracked: Dict[str, List[str]] = {}
        unread: Dict[str, List[str]] = {}
        for name, connector in self.connector_manager.connectors.items():
            step = f"Reading the orders on {name}"
            try:
                tracked[name] = self._tracked_order_ids(connector)
                record.note(step)
            except Exception as e:
                self.logger().error(f"{step} has failed: {e!r}", exc_info=True)
                record.note(step, repr(e))
                noted = [order["order_id"] for order in record.in_flight_orders if order["connector"] == name]
                unread[name] = list(dict.fromkeys(noted + self._listed_order_ids(connector)))
        in_flight = {**tracked, **unread}
        record.in_flight_orders = [
            order for order in record.in_flight_orders if order["connector"] not in in_flight
        ] + [{"connector": name, "order_id": order_id} for name, order_ids in in_flight.items() for order_id in order_ids]
        record.cancel_failures = [
            failure for failure in record.cancel_failures
            if failure["connector"] not in tracked or failure["order_id"] in tracked[failure["connector"]]]
        record.unread_connectors = (record.unread_connectors - set(tracked)) | set(unread)

    def _initialize_markets_for_strategy(self):
        """Initialize market data structures for backward compatibility."""
        # Update market trading pairs map
        self.market_trading_pairs_map.clear()
        for name, connector in self.connector_manager.connectors.items():
            self.market_trading_pairs_map[name] = connector.trading_pairs

        # Update market trading pair tuples
        self.market_trading_pair_tuples = [
            MarketTradingPairTuple(connector, trading_pair, base, quote)
            for name, connector in self.connector_manager.connectors.items()
            for trading_pair in connector.trading_pairs
            for base, quote in [trading_pair.split("-")]
        ]

    def get_status(self) -> Dict[str, Any]:
        """Get current status of the trading engine."""
        return {
            'clock_running': self._is_running,
            'strategy_running': self._strategy_running,
            'strategy_name': self.strategy_name,
            'strategy_file_name': self._strategy_file_name,
            'strategy_type': self.detect_strategy_type(self.strategy_name).value if self.strategy_name else None,
            'start_time': self.start_time,
            'uptime': (time.time() * 1e3 - self.start_time) if self.start_time else 0,
            'connectors': self.connector_manager.get_status(),
            'kill_switch_enabled': self.client_config_map.kill_switch_mode.model_config.get("title") == "kill_switch_enabled",
            'markets_recorder_active': self.markets_recorder is not None,
        }

    def add_notifier(self, notifier: NotifierBase):
        """Add a notifier to the engine."""
        self.notifiers.append(notifier)

    def notify(self, msg: str, level: str = "INFO"):
        """Send a notification."""
        self.logger().log(getattr(logging, level.upper(), logging.INFO), msg)
        for notifier in self.notifiers:
            notifier.add_message_to_queue(msg)

    async def initialize_markets(self, market_names: List[Tuple[str, List[str]]]):
        """
        Initialize markets - single method that works for all strategy types.

        This replaces all the redundant initialize_markets* methods with one consistent approach.

        Args:
            market_names: List of (exchange_name, trading_pairs) tuples
        """
        # Create connectors for each market
        for connector_name, trading_pairs in market_names:
            # Check if this is a gateway connector (chain-network format like "solana-mainnet-beta")
            if "-" in connector_name:
                from hummingbot.client.settings import GATEWAY_CHAINS
                known_chains = {c.lower() for c in GATEWAY_CHAINS} if GATEWAY_CHAINS else {"solana", "ethereum"}
                chain = connector_name.split("-", 1)[0].lower()
                if chain in known_chains:
                    await self.gateway_monitor.wait_for_online_status()
                    await self.gateway_monitor.ensure_gateway_connectors_registered()
            connector = self.connector_manager.create_connector(
                connector_name, trading_pairs, self._trading_required
            )

            # Add to clock if running
            if self.clock and connector:
                self.clock.add_iterator(connector)

        # Initialize markets recorder now that connectors exist
        if not self.markets_recorder:
            self.initialize_markets_recorder()

        # Add connectors to markets recorder
        if self.markets_recorder:
            for connector in self.connector_manager.connectors.values():
                self.markets_recorder.add_market(connector)

    def get_balance(self, connector_name: str, asset: str) -> float:
        """Get balance for an asset from a connector."""
        return self.connector_manager.get_balance(connector_name, asset)

    def get_order_book(self, connector_name: str, trading_pair: str):
        """Get order book from a connector."""
        return self.connector_manager.get_order_book(connector_name, trading_pair)

    async def get_current_balances(self, connector_name: str):
        if connector_name in self.connector_manager.connectors and self.connector_manager.connectors[connector_name].ready:
            return self.connector_manager.connectors[connector_name].get_all_balances()
        elif "Paper" in connector_name:
            paper_balances = self.client_config_map.paper_trade.paper_trade_account_balance
            if paper_balances is None:
                return {}
            return {token: Decimal(str(bal)) for token, bal in paper_balances.items()}
        else:
            await self.connector_manager.update_connector_balances(connector_name)
            return self.connector_manager.get_all_balances(connector_name)

    async def calculate_profitability(self) -> Decimal:
        """
        Determines the profitability of the trading bot.
        This function is used by the KillSwitch class.
        Must be updated if the method of performance report gets updated.
        """
        if not self.markets_recorder:
            return s_decimal_0
        if not self.trade_fill_db:
            return s_decimal_0
        if any(not market.ready for market in self.connector_manager.connectors.values()):
            return s_decimal_0

        start_time = self.init_time

        with self.trade_fill_db.get_new_session() as session:
            trades: List[TradeFill] = self._get_trades_from_session(
                int(start_time * 1e3),
                session=session,
                config_file_path=self.strategy_file_name)
            perf_metrics = await self.calculate_performance_metrics_by_connector_pair(trades)
            returns_pct = [perf.return_pct for perf in perf_metrics]
            return sum(returns_pct) / len(returns_pct) if len(returns_pct) > 0 else s_decimal_0

    async def calculate_performance_metrics_by_connector_pair(self, trades: List[TradeFill]) -> List[PerformanceMetrics]:
        """
        Calculates performance metrics by connector and trading pair using the provided trades and the PerformanceMetrics class.
        """
        market_info: Set[Tuple[str, str]] = set((t.market, t.symbol) for t in trades)
        performance_metrics: List[PerformanceMetrics] = []
        for market, symbol in market_info:
            cur_trades = [t for t in trades if t.market == market and t.symbol == symbol]
            network_timeout = float(self.client_config_map.commands_timeout.other_commands_timeout)
            try:
                cur_balances = await asyncio.wait_for(self.get_current_balances(market), network_timeout)
            except asyncio.TimeoutError:
                self.logger().warning("\nA network error prevented the balances retrieval to complete. See logs for more details.")
                raise
            perf = await PerformanceMetrics.create(symbol, cur_trades, cur_balances)
            performance_metrics.append(perf)
        return performance_metrics

    @staticmethod
    def _get_trades_from_session(start_timestamp: int,
                                 session: Session,
                                 number_of_rows: Optional[int] = None,
                                 config_file_path: str = None) -> List[TradeFill]:

        filters = [TradeFill.timestamp >= start_timestamp]
        if config_file_path is not None:
            filters.append(TradeFill.config_file_path.like(f"%{config_file_path}%"))
        query: Query = (session
                        .query(TradeFill)
                        .filter(*filters)
                        .order_by(TradeFill.timestamp.desc()))
        if number_of_rows is None:
            result: List[TradeFill] = query.all() or []
        else:
            result: List[TradeFill] = query.limit(number_of_rows).all() or []

        result.reverse()
        return result

    async def shutdown(self, skip_order_cancellation: bool = False) -> bool:
        """
        Shutdown the trading core completely.

        This stops all strategies, connectors, and the clock.

        Args:
            skip_order_cancellation: Whether to skip cancelling outstanding orders

        Returns:
            bool: True if the stop is complete. ``stop_record`` has the orders that are left.
        """
        try:
            async with self.stopping() as record:
                await self.stop_trading(skip_order_cancellation)
                await self.close_down()

            # Stop gateway monitor
            if self._gateway_monitor:
                self._gateway_monitor.stop_monitor()

            if record.stop_complete:
                self.logger().info("Trading core shutdown complete")
            else:
                self.logger().error(f"Trading core shutdown is not complete: {'; '.join(record.error_texts)}")
            return record.stop_complete

        except Exception as e:
            self.logger().error(f"Error during shutdown: {e}")
            return False
