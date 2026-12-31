import asyncio
import logging
import math
import time
import uuid
from collections import deque
from decimal import Decimal
from types import SimpleNamespace
from typing import TYPE_CHECKING, Callable, Dict, List, Optional, Set, Tuple

from hummingbot.connector.markets_recorder import MarketsRecorder
from hummingbot.core.data_type.common import MarketDict, PositionAction, PositionMode, PriceType, TradeType
from hummingbot.core.data_type.in_flight_order import InFlightOrder, TradeUpdate
from hummingbot.core.rate_oracle.rate_oracle import RateOracle
from hummingbot.logger.structured_event_logger import get_structured_logger
from hummingbot.logger import HummingbotLogger
from hummingbot.model.position import Position

if TYPE_CHECKING:
    from hummingbot.strategy.strategy_v2_base import StrategyV2Base

from hummingbot.strategy_v2.executors.arbitrage_executor.arbitrage_executor import ArbitrageExecutor
from hummingbot.strategy_v2.executors.arbitrage_executor.data_types import ArbitrageExecutorConfig
from hummingbot.strategy_v2.executors.data_types import PositionSummary
from hummingbot.strategy_v2.executors.dca_executor.dca_executor import DCAExecutor
from hummingbot.strategy_v2.executors.grid_executor.grid_executor import GridExecutor
from hummingbot.strategy_v2.executors.lp_executor.lp_executor import LPExecutor
from hummingbot.strategy_v2.executors.order_executor.order_executor import OrderExecutor
from hummingbot.strategy_v2.executors.position_executor.position_executor import PositionExecutor
from hummingbot.strategy_v2.executors.twap_executor.twap_executor import TWAPExecutor
from hummingbot.strategy_v2.executors.xemm_executor.data_types import XEMMExecutorConfig
from hummingbot.strategy_v2.executors.xemm_executor.xemm_executor import XEMMExecutor
from hummingbot.strategy_v2.models.base import RunnableStatus
from hummingbot.strategy_v2.models.executor_actions import (
    CreateExecutorAction,
    ExecutorAction,
    StopExecutorAction,
    StoreExecutorAction,
)
from hummingbot.strategy_v2.models.executors import CloseType, TrackedOrder
from hummingbot.strategy_v2.models.executors_info import ExecutorInfo, PerformanceReport
from hummingbot.strategy_v2.models.position_config import InitialPositionConfig


class PositionHold:
    def __init__(self, connector_name: str, trading_pair: str, side: TradeType = None):
        self.connector_name = connector_name
        self.trading_pair = trading_pair
        self.side = side
        # The database row this position was loaded from. It goes back into the same row, also
        # when its net amount has changed sides since: a second row would count its fills twice.
        self.stored_id: Optional[str] = None
        # Store only client order IDs
        self.order_ids = set()
        # What has been counted of each of these orders: base amount, quote amount and quote fee
        self._counted_amounts: Dict[str, Tuple[Decimal, Decimal, Decimal]] = {}

        # Net position tracking (positive = long, negative = short)
        self.net_amount_base = Decimal("0")
        self.avg_entry_price = Decimal("0")

        # Accumulated metrics
        self.realized_pnl_quote = Decimal("0")
        self.volume_traded_quote = Decimal("0")
        self.cum_fees_quote = Decimal("0")

        # Separate tracking for buys and sells (for logging/diagnostics)
        self.buy_amount_base = Decimal("0")
        self.buy_amount_quote = Decimal("0")
        self.sell_amount_base = Decimal("0")
        self.sell_amount_quote = Decimal("0")

    def _process_order(self, is_buy: bool, amount_base: Decimal, amount_quote: Decimal):
        """
        Process an order incrementally: realize PnL when reducing position,
        update avg_entry_price when adding to position.
        """
        if amount_base == 0:
            return

        order_price = amount_quote / amount_base
        is_reducing = (self.net_amount_base > 0 and not is_buy) or (self.net_amount_base < 0 and is_buy)

        if is_reducing:
            abs_net = abs(self.net_amount_base)
            matched = min(amount_base, abs_net)

            # Realize PnL on matched portion
            if self.net_amount_base > 0:
                self.realized_pnl_quote += (order_price - self.avg_entry_price) * matched
            else:
                self.realized_pnl_quote += (self.avg_entry_price - order_price) * matched

            excess = amount_base - matched
            if excess > 0:
                # Position flipped to opposite side
                self.net_amount_base = excess if is_buy else -excess
                self.avg_entry_price = order_price
            elif matched == abs_net:
                # Position fully closed
                self.net_amount_base = Decimal("0")
                self.avg_entry_price = Decimal("0")
            else:
                # Position partially reduced, avg_entry_price stays the same
                if self.net_amount_base > 0:
                    self.net_amount_base -= matched
                else:
                    self.net_amount_base += matched
        else:
            # Adding to position or first order
            if self.net_amount_base == 0:
                self.net_amount_base = amount_base if is_buy else -amount_base
                self.avg_entry_price = order_price
            else:
                abs_net = abs(self.net_amount_base)
                total_cost = self.avg_entry_price * abs_net + amount_quote
                new_abs = abs_net + amount_base
                self.avg_entry_price = total_cost / new_abs
                self.net_amount_base = new_abs if is_buy else -new_abs

    def _correct_quote_amount(self, is_buy: bool, amount_quote: Decimal):
        """
        Take a new quote amount for an order whose base amount has not changed. An event tells only the
        quantity and the price of a fill, and some exchanges round what the order gets for it later.

        It changes what the open position has cost, or, if nothing of that side is open any more, what
        has been earned. The total profit is the same as if the amount had been known at once.
        """
        if amount_quote == 0:
            return
        if self.net_amount_base != 0 and (self.net_amount_base > 0) == is_buy:
            self.avg_entry_price += amount_quote / abs(self.net_amount_base)
        else:
            self.realized_pnl_quote += -amount_quote if is_buy else amount_quote

    def add_orders_from_executor(self, executor: ExecutorInfo):
        custom_info = executor.custom_info
        if "held_position_orders" not in custom_info or len(custom_info["held_position_orders"]) == 0:
            logging.getLogger(__name__).warning(
                f"PositionHold.add_orders: executor {executor.id[:8]} has no held_position_orders. "
                f"close_type={executor.close_type} side={executor.config.side} "
                f"level_id={custom_info.get('level_id', 'N/A')}"
            )
            return

        for order in custom_info["held_position_orders"]:
            order_id = order.get("client_order_id")
            executed_amount_base = Decimal(str(order.get("executed_amount_base", 0)))
            executed_amount_quote = Decimal(str(order.get("executed_amount_quote", 0)))
            # An order executor names the known part of a fee when the whole of it is not available
            fee_quote = Decimal(str(order.get("cumulative_fee_paid_quote", order.get("known_fee_paid_quote", 0))))
            amounts = (executed_amount_base, executed_amount_quote, fee_quote)

            # Skip if we've already processed this order
            counted = self._counted_amounts.get(order_id)
            if order_id in self.order_ids and (executor.type != "order_executor" or counted == amounts):
                logging.getLogger(__name__).debug(
                    f"PositionHold.add_orders: skipping duplicate order {order_id}"
                )
                continue

            # Add the order ID to our set
            self.order_ids.add(order_id)
            self._counted_amounts[order_id] = amounts

            # Update metrics incrementally
            if counted is not None:
                # An order executor holds a fill that is reported after it ended, too. Count only that.
                executed_amount_base -= counted[0]
                executed_amount_quote -= counted[1]
                fee_quote -= counted[2]

            is_buy = order.get("trade_type") == "BUY"
            order_type_label = order.get("order_type", "N/A")
            position_action = order.get("position", "N/A")

            # Snapshot before
            prev_net = self.net_amount_base

            # LP net trades summarize inventory conversion, not additional swaps.
            # The LP executor reports its accumulated swap volume separately.
            if not order.get("lp_net_trade", False):
                self.volume_traded_quote += executed_amount_quote

            # Update buy/sell totals (for logging/diagnostics)
            if is_buy:
                self.buy_amount_base += executed_amount_base
                self.buy_amount_quote += executed_amount_quote
            else:
                self.sell_amount_base += executed_amount_base
                self.sell_amount_quote += executed_amount_quote

            # Update fees (tx fees paid)
            self.cum_fees_quote += fee_quote

            # Process order for incremental PnL calculation
            if counted is not None and executed_amount_base == 0:
                self._correct_quote_amount(is_buy, executed_amount_quote)
            else:
                self._process_order(is_buy, executed_amount_base, executed_amount_quote)

            logging.getLogger(__name__).debug(
                f"PositionHold.add_orders: {self.trading_pair} | "
                f"order={order_id[:12] if order_id else 'N/A'} | "
                f"trade_type={'BUY' if is_buy else 'SELL'} | "
                f"order_type={order_type_label} | position_action={position_action} | "
                f"amount_base={executed_amount_base} amount_quote={executed_amount_quote:.2f} | "
                f"executor_side={executor.config.side} level={custom_info.get('level_id', 'N/A')} | "
                f"net_before={prev_net} -> net_after={self.net_amount_base} | "
                f"avg_entry={self.avg_entry_price:.4f} realized_pnl={self.realized_pnl_quote:.4f} | "
                f"buy_total={self.buy_amount_base} sell_total={self.sell_amount_base}"
            )

    def get_position_summary(self, mid_price: Optional[Decimal]):
        abs_amount = abs(self.net_amount_base)
        is_net_long = self.net_amount_base >= 0

        # Calculate unrealized PnL for remaining open position. Without a price it is not known, and a price
        # of zero would report the whole position as lost. A running order executor does the same.
        unrealized_pnl_quote = Decimal("0")
        if abs_amount > 0 and mid_price is not None:
            if is_net_long:
                unrealized_pnl_quote = (mid_price - self.avg_entry_price) * abs_amount
            else:
                unrealized_pnl_quote = (self.avg_entry_price - mid_price) * abs_amount

        summary = PositionSummary(
            connector_name=self.connector_name,
            trading_pair=self.trading_pair,
            volume_traded_quote=self.volume_traded_quote,
            amount=abs_amount,
            side=TradeType.BUY if is_net_long else TradeType.SELL,
            breakeven_price=self.avg_entry_price,
            unrealized_pnl_quote=unrealized_pnl_quote,
            realized_pnl_quote=self.realized_pnl_quote,
            cum_fees_quote=self.cum_fees_quote)

        logging.getLogger(__name__).debug(
            f"PositionHold.summary: {self.trading_pair} | "
            f"net={'LONG' if is_net_long else 'SHORT'} {abs_amount} @ entry={self.avg_entry_price:.4f} | "
            f"unrealized_pnl={unrealized_pnl_quote:.4f} realized_pnl={self.realized_pnl_quote:.4f} | "
            f"mid_price={mid_price} orders={len(self.order_ids)}"
        )
        return summary


class ExecutorOrchestrator:
    """
    Orchestrator for various executors.
    """
    _logger = None
    _executor_mapping = {
        "position_executor": PositionExecutor,
        "grid_executor": GridExecutor,
        "dca_executor": DCAExecutor,
        "arbitrage_executor": ArbitrageExecutor,
        "twap_executor": TWAPExecutor,
        "xemm_executor": XEMMExecutor,
        "order_executor": OrderExecutor,
        "lp_executor": LPExecutor,
    }
    # Their configuration names two markets, and a held position has one.
    _EXECUTORS_ON_TWO_MARKETS = (ArbitrageExecutor, XEMMExecutor)
    _CONFIGS_ON_TWO_MARKETS = (ArbitrageExecutorConfig, XEMMExecutorConfig)
    # An executor that cannot be stored is tried again on every tick, but logged no more often than this.
    _NOT_STORED_LOG_INTERVAL_S = 300.0
    # The reports are made on every tick. That a rate is missing for them is logged no more often than this.
    _MISSING_RATE_LOG_INTERVAL_S = 30.0

    @classmethod
    def logger(cls) -> HummingbotLogger:
        if cls._logger is None:
            cls._logger = logging.getLogger(__name__)
        return cls._logger

    def _log_event(self, event_name: str, **kwargs):
        import json, time
        event = {"timestamp": time.time(), "event_name": event_name}
        event.update(kwargs)
        self.logger().info(f"[EVENT] {json.dumps(event, default=str)}")

    def __init__(self,
                 strategy: "StrategyV2Base",
                 executors_update_interval: float = 1.0,
                 executors_max_retries: int = 10,
                 initial_positions_by_controller: Optional[dict] = None):
        self.strategy = strategy
        self.executors_update_interval = executors_update_interval
        self.executors_max_retries = executors_max_retries
        self.active_executors = {}
        self.positions_held = {}
        self.executors_ids_position_held = deque(maxlen=50)
        self.cached_performance = {}
        self.initial_positions_by_controller = self._prepare_initial_positions(initial_positions_by_controller or {})
        # Track (connector, pair, side) keys with executors currently shutting down.
        # Used to defer creates across cycles, not just within one batch.
        self._shutdown_in_flight_keys: Dict[tuple, float] = {}
        # Rate limit for the preflight price-unavailable warning: an empty book during a
        # WS reconnect drops actions every tick, which must not flood the log.
        self._price_unavailable_warning_ts: float = 0.0
        # The configured initial positions that do not exist yet. Each waits until its market has a price.
        self._pending_initial_positions = [
            (controller_id, position_config)
            for controller_id, position_configs in self.initial_positions_by_controller.items()
            for position_config in position_configs]
        self._pending_positions_warning_ts: float = 0.0
        # When it was last logged that an executor could not be stored, by executor ID
        self._not_stored_log_ts: Dict[str, float] = {}
        # What stop() has ended and stored, by controller ID, for store_late_fills(): the order executors and the
        # positions, and by executor ID the orders that its row and its position have counted
        self._stopped_executors: Dict[str, List[OrderExecutor]] = {}
        self._stored_positions: Dict[str, List[PositionHold]] = {}
        self._stored_orders: Dict[str, List[Dict]] = {}
        # For store_fills_of_earlier_orders(): the rows of the executors of an earlier run as this run has found them, by
        # executor ID, and by order ID the trades that are in both the row and the position by now
        self._earlier_executors: Dict[str, ExecutorInfo] = {}
        self._stored_trades: Dict[str, Set[str]] = {}
        # The quote asset of the totals of each controller, and what belongs to its cached performance in another one,
        # by controller ID and quote asset (see _report_in)
        self._total_assets: Dict[str, str] = {}
        self._cached_in_other_assets: Dict[str, Dict[str, PerformanceReport]] = {}
        # The controllers that have or had an executor on two markets, and those of them with a stored trade whose
        # profit is not known, because there was no rate between its two quote assets
        self._controllers_on_two_markets: Set[str] = set()
        self._controllers_with_unknown_profit: Set[str] = set()
        # When it was last logged that the totals of a controller are incomplete, by controller ID and pair
        self._missing_rate_log_ts: Dict[Tuple[Optional[str], str], float] = {}
        self._initialize_cached_performance()

    def _initialize_cached_performance(self):
        """
        Initialize cached performance by querying the database for stored executors and positions.
        If initial positions are provided for a controller, skip loading database positions for that controller.
        """
        for controller_id in self.strategy.controllers.keys():
            self._register_controller(controller_id)
        db_executors = MarketsRecorder.get_instance().get_all_executors()
        for executor in db_executors:
            controller_id = executor.controller_id
            if controller_id not in self.strategy.controllers:
                continue
            self._update_cached_performance(controller_id, executor)

        # Load positions from database only for controllers without initial position overrides
        db_positions = MarketsRecorder.get_instance().get_all_positions()
        spot_positions: Dict[Tuple[str, str, str], List[Position]] = {}
        for position in db_positions:
            controller_id = position.controller_id
            # Skip if this controller has initial position overrides
            if controller_id in self.initial_positions_by_controller or controller_id not in self.strategy.controllers:
                continue
            # Skip if the connector/trading pair is not in the current strategy markets
            if (position.connector_name not in self.strategy.markets or
                    position.trading_pair not in self.strategy.markets.get(position.connector_name, set())):
                self.logger().warning(f"Skipping position for {position.connector_name}.{position.trading_pair} - "
                                      f"not available in current strategy markets")
                continue
            self._load_position_from_db(controller_id, position)
            if "_perpetual" not in position.connector_name:
                key = (controller_id, position.connector_name, position.trading_pair)
                spot_positions.setdefault(key, []).append(position)

        # Older builds saved a second row when a position changed sides. The rows do not say which one is stale.
        for (controller_id, connector_name, trading_pair), positions in spot_positions.items():
            if len({position.side for position in positions}) > 1:
                amounts = " and ".join(f"{position.side} {position.amount}" for position in positions)
                self.logger().warning(
                    f"Controller {controller_id} has more than one saved position for {trading_pair} on "
                    f"{connector_name}: {amounts}. A spot market can have only one. All of them are loaded, so "
                    f"amount, volume, fees and profit can count twice. Check which one is right.")

    def _register_controller(self, controller_id: str):
        """Make room for a controller. What it already has stays."""
        self.cached_performance.setdefault(controller_id, PerformanceReport())
        self.active_executors.setdefault(controller_id, [])
        self.positions_held.setdefault(controller_id, [])

    def _update_cached_performance(self, controller_id: str, executor_info: ExecutorInfo):
        """
        Update the cached performance for a specific controller with an executor's information.
        """
        if controller_id not in self.cached_performance:
            self.cached_performance[controller_id] = PerformanceReport()
        report = self.cached_performance[controller_id]
        if isinstance(executor_info.config, self._CONFIGS_ON_TWO_MARKETS):
            self._controllers_on_two_markets.add(controller_id)
            if executor_info.custom_info.get("net_pnl_quote", Decimal("0")) is None:  # see report_of
                self._controllers_with_unknown_profit.add(controller_id)
        amounts = self._report_in(self._quote_asset_of(executor_info), controller_id, report,
                                  self._cached_in_other_assets.setdefault(controller_id, {}))
        # Only add to realized PnL if not a position hold (consistent with generate_performance_report).
        # net_pnl_quote is already net of fees; cum_fees_quote is tracked separately for display only
        # and must NOT be subtracted again from realized/global.
        # The position of a held executor carries its fees, also those of an LP executor.
        if executor_info.close_type != CloseType.POSITION_HOLD:
            amounts.realized_pnl_quote += executor_info.net_pnl_quote
            amounts.cum_fees_quote += executor_info.cum_fees_quote
        # Held LP inventory does not carry the executor's accumulated swap volume.
        if executor_info.close_type != CloseType.POSITION_HOLD or executor_info.type == "lp_executor":
            amounts.volume_traded += executor_info.filled_amount_quote
        if executor_info.close_type:
            report.close_type_counts[executor_info.close_type] = report.close_type_counts.get(executor_info.close_type,
                                                                                              0) + 1

    @staticmethod
    def _quote_asset_of(report) -> Optional[str]:
        """
        The quote asset of the amounts in the report of an executor or a position, or None if it does not name one. For
        an executor on two markets it is that of its first market (see report_of).
        """
        market = getattr(report, "config", report)
        if isinstance(market, ArbitrageExecutorConfig):
            market = market.buying_market
        elif isinstance(market, XEMMExecutorConfig):
            market = market.buying_market if market.maker_side == TradeType.BUY else market.selling_market
        trading_pair = getattr(market, "trading_pair", None)
        return trading_pair.split("-")[-1] if isinstance(trading_pair, str) else None

    def _report_in(self, quote_asset: Optional[str], controller_id: str, report: PerformanceReport,
                   in_other_assets: Dict[str, PerformanceReport]) -> PerformanceReport:
        """
        Where an amount in this quote asset is added up: in the report of the controller if its totals are in the same
        asset, and otherwise in a report for the other one, until _add_other_assets brings the two together.

        The totals are in the quote asset of the first market in the configuration of the controller. If that names
        none, it is the asset that comes first. It stays the same for the whole run.
        """
        if quote_asset is None:
            return report
        if controller_id not in self._total_assets:
            trading_pairs = []
            try:
                config = self.strategy.controllers[controller_id].config
                markets = config.update_markets(MarketDict())
                trading_pairs = [self._first_pair(config, pairs) for pairs in markets.values() if pairs]
            except Exception:
                self.logger().debug(f"Controller {controller_id} does not name its markets.", exc_info=True)
            self._total_assets[controller_id] = trading_pairs[0].split("-")[-1] if trading_pairs else quote_asset
        if quote_asset == self._total_assets[controller_id]:
            return report
        return in_other_assets.setdefault(quote_asset, PerformanceReport())

    @staticmethod
    def _first_pair(config, pairs: Set[str]) -> str:
        """
        The markets of one connector are a set, so the order of several pairs is that of the fields of the configuration
        that are for a pair. The ID of the controller and its first positions can have the name of one as well.
        """
        def first_in(values) -> Optional[str]:
            for value in values:
                if isinstance(value, str) and value in pairs:
                    return value
                if isinstance(value, (dict, list, tuple)):
                    found = first_in(value.values() if isinstance(value, dict) else value)
                    if found is not None:
                        return found
            return None

        if len(pairs) == 1:
            return min(pairs)
        return first_in([value for name, value in config.model_dump().items() if "pair" in name]) or min(pairs)

    def _add_other_assets(self, controller_id: str, report: PerformanceReport,
                          in_other_assets: Dict[str, PerformanceReport]):
        """
        Add what a controller has in other quote assets to its report, at the rate of now. What has no rate is left out,
        and the log says so, as for a position without a price.

        This is for controllers with executors on two markets, or with positions in several quote assets. If neither is
        so, its amounts are added as they are: the first market in its configuration can be one that it only looks at.
        """
        for quote_asset, other in in_other_assets.items():
            amounts = {name: getattr(other, name) for name in (
                "realized_pnl_quote", "unrealized_pnl_quote", "volume_traded", "cum_fees_quote")}
            if not any(amounts.values()):
                continue
            rate = Decimal("1")
            if controller_id in self._controllers_on_two_markets:
                rate = self._get_rate(quote_asset, self._total_assets[controller_id], controller_id)
            if rate is not None:
                for name, amount in amounts.items():
                    setattr(report, name, getattr(report, name) + amount * rate)

    def _get_rate(self, quote_asset: str, total_asset: str, controller_id: Optional[str]) -> Optional[Decimal]:
        """The rate between two quote assets, or None if there is none, which is logged."""
        if quote_asset == total_asset:
            return Decimal("1")
        pair = f"{quote_asset}-{total_asset}"
        rate = RateOracle.get_instance().get_pair_rate(pair)
        if rate is None:
            self._warn_about_totals(
                controller_id, pair,
                f"There is no rate for {pair}. The volume, fees and profit of controller {controller_id} are "
                f"incomplete: what it has traded for {quote_asset} is left out of its totals in {total_asset}.")
        return rate

    def _warn_about_totals(self, controller_id: Optional[str], subject: str, message: str):
        """Log that the totals of a controller are incomplete, but not with every report."""
        now = self.strategy.current_timestamp
        logged_at = self._missing_rate_log_ts.get((controller_id, subject), float("-inf"))
        if not now - logged_at < self._MISSING_RATE_LOG_INTERVAL_S:
            self._missing_rate_log_ts[(controller_id, subject)] = now
            self.logger().warning(message)

    @staticmethod
    def _has_completed_trade(executor) -> bool:
        """
        Whether an executor on two markets has a profit to report, by the rule of its own get_net_pnl_quote. The number
        does not say so: amounts in two quote assets can add up to zero.
        """
        if isinstance(executor, ArbitrageExecutor):
            return executor.close_type == CloseType.COMPLETED
        return bool(executor.is_closed and executor.maker_order and executor.taker_order
                    and executor._is_done(executor.maker_order, executor.maker_connector)
                    and executor._is_done(executor.taker_order, executor.taker_connector))

    def report_of(self, executor) -> ExecutorInfo:
        """
        The report of an executor, as it is stored and counted, and as its controller gets it at the stop.

        One on two markets adds the quote amounts of both as they are, and does not say what it has traded. Here its
        report is in the quote asset of its first market (see _orders_by_market), and that of a held one says what its
        positions have. A total that is not wholly known has only its known part, and is None in the custom info, as the
        fees of an order executor are.
        """
        report = executor.executor_info
        if not isinstance(executor, self._EXECUTORS_ON_TWO_MARKETS):
            return report
        is_held = report.is_done and report.close_type == CloseType.POSITION_HOLD
        markets = self._orders_by_market(executor)
        total_asset, other_asset = (trading_pair.split("-")[-1] for _, trading_pair, _ in markets)
        if total_asset == other_asset and not is_held:
            return report
        amounts = []
        for is_first, (connector_name, _, orders) in zip((True, False), markets):
            filled = [order for order in (executor._with_event_fills(order, connector_name) for order in orders)
                      if order.executed_amount_base > Decimal("0")]
            known_fees = [executor._known_fee(order.order, True, connector_name) for order in filled]
            if isinstance(executor, XEMMExecutor) and not is_held:
                # As in its own report: an earlier maker order was not hedged, so it is no part of the trade. It has
                # cost its fee all the same.
                traded = {order.order_id for order in (executor._maker_orders if is_first else executor._taker_orders)}
                filled = [order for order in filled if order.order_id in traded]
            amounts.append((sum((order.executed_amount_quote for order in filled), Decimal("0")),
                            sum((fee for fee, _ in known_fees), Decimal("0")),
                            all(is_whole_fee for _, is_whole_fee in known_fees)))
        (volume, fees, is_whole), (other_volume, other_fees, is_other_whole) = amounts
        rate = self._get_rate(other_asset, total_asset, report.controller_id) if other_volume else Decimal("1")
        known_rate = Decimal("0") if rate is None else rate
        other_volume, other_fees = other_volume * known_rate, other_fees * known_rate
        fees += other_fees

        totals = {}
        if is_held:
            totals["filled_amount_quote"] = volume + other_volume
        if report.is_done or isinstance(executor, ArbitrageExecutor):  # XEMM reports its fees only once it has ended
            totals["cum_fees_quote"] = fees
        custom_info = {name: amount if rate is not None else None for name, amount in totals.items()}
        if "cum_fees_quote" in custom_info and not (is_whole and is_other_whole):
            custom_info["cum_fees_quote"] = None
        if total_asset != other_asset:
            # The executor has added the amounts of both as they are, so its own profit has no unit. That of a held one
            # is in its positions. Without a rate the profit is not known, and the fees of the other market are missing,
            # also if the trade was stopped halfway.
            profit = Decimal("0")
            if rate is None and not is_held:
                custom_info["net_pnl_quote"] = None
            elif not is_held and self._has_completed_trade(executor):
                # The first market is the purchase, except for an XEMM executor whose maker order sells
                sells_first = isinstance(executor, XEMMExecutor) and executor.maker_order_side == TradeType.SELL
                profit = (volume - other_volume if sells_first else other_volume - volume) - fees
            elif not is_held and report.is_done and isinstance(executor, XEMMExecutor):
                profit = -fees  # stopped without a complete trade, as in its own report
            totals["net_pnl_quote"] = profit
            totals["net_pnl_pct"] = profit / executor.config.order_amount
        return report.model_copy(update={**totals, "custom_info": {**report.custom_info, **custom_info}})

    def _store_report(self, executor, report: ExecutorInfo):
        """Write the row of an executor. The recorder reads the report from it, so one on two markets gets this one."""
        if isinstance(executor, self._EXECUTORS_ON_TWO_MARKETS):
            executor = SimpleNamespace(config=executor.config, executor_info=report)
        MarketsRecorder.get_instance().store_or_update_executor(executor)

    def _load_position_from_db(self, controller_id: str, db_position: Position):
        """
        Load a position from the database and recreate it as a PositionHold object.
        Since the database only stores net position data, we reconstruct the PositionHold
        with the assumption that it represents the remaining net position.
        """
        # Convert the database position back to a PositionHold object
        side = TradeType.BUY if db_position.side == "BUY" else TradeType.SELL
        position_hold = PositionHold(db_position.connector_name, db_position.trading_pair, side)
        position_hold.stored_id = db_position.id

        # Set the aggregated values from the database
        position_hold.volume_traded_quote = db_position.volume_traded_quote
        position_hold.cum_fees_quote = db_position.cum_fees_quote

        # Restore net position and avg entry price from database
        amount = db_position.amount
        breakeven_price = db_position.breakeven_price
        if db_position.side == "BUY":
            position_hold.net_amount_base = amount
            position_hold.buy_amount_base = amount
            position_hold.buy_amount_quote = amount * breakeven_price
        else:
            position_hold.net_amount_base = -amount
            position_hold.sell_amount_base = amount
            position_hold.sell_amount_quote = amount * breakeven_price
        position_hold.avg_entry_price = breakeven_price
        # Restore realized PnL
        position_hold.realized_pnl_quote = db_position.realized_pnl_quote

        # Add to positions held
        self.positions_held[controller_id].append(position_hold)

    def _prepare_initial_positions(
            self, position_configs_by_controller: Dict[str, List[InitialPositionConfig]]
    ) -> Dict[str, List[InitialPositionConfig]]:
        """
        The configured initial positions that can exist, by controller.

        An entry in a market that the strategy does not have is left out: neither the performance report nor the
        store counts such a position, and its price may never come. A controller without any other entry is not in
        the answer, so it keeps its saved positions, or gets those from the wallet.

        Several entries for one position are added up. A spot market has one position, and a perpetual market one
        for each side. Of two, only the first would get the fills, and at the stop the row of the second would
        replace its row.
        """
        prepared = {}
        for controller_id, position_configs in position_configs_by_controller.items():
            by_position: Dict[tuple, InitialPositionConfig] = {}
            for position_config in position_configs:
                connector_name, trading_pair = position_config.connector_name, position_config.trading_pair
                if trading_pair not in self.strategy.markets.get(connector_name, set()):
                    self.logger().warning(
                        f"Skipping initial position for {connector_name}.{trading_pair} of controller "
                        f"{controller_id} - not available in current strategy markets")
                    continue
                key = (connector_name, trading_pair, position_config.side if "_perpetual" in connector_name else None)
                if key in by_position:
                    net_amount = sum(entry.amount if entry.side == TradeType.BUY else -entry.amount
                                     for entry in (by_position[key], position_config))
                    position_config = position_config.model_copy(update={
                        "amount": abs(net_amount), "side": TradeType.BUY if net_amount >= 0 else TradeType.SELL})
                    self.logger().warning(
                        f"Controller {controller_id} has more than one initial position for {trading_pair} on "
                        f"{connector_name}. Together they are {position_config.side.name} {position_config.amount}.")
                by_position[key] = position_config
            if by_position:
                prepared[controller_id] = list(by_position.values())
        return prepared

    @property
    def initial_positions_created(self) -> bool:
        """Whether no configured initial position is still waiting for a price."""
        return not self._pending_initial_positions

    def initialize_initial_positions(self):
        """
        Create the configured initial positions, each of them once. Must be called after connectors are
        ready (order books available), and again as long as initial_positions_created is False: a position
        whose market has no price yet is not created, because it would have no entry price.
        """
        for pending in list(self._pending_initial_positions):
            if self._create_initial_position(*pending):
                self._pending_initial_positions.remove(pending)
        if self._pending_initial_positions:
            now = self.strategy.current_timestamp
            if now - self._pending_positions_warning_ts >= 30.0:
                self._pending_positions_warning_ts = now
                waiting = ", ".join(
                    f"{controller_id}: {position_config.trading_pair} on {position_config.connector_name}"
                    for controller_id, position_config in self._pending_initial_positions)
                self.logger().warning(
                    f"Initial positions deferred, because there is no valid price: {waiting}. The controllers wait.")

    def _create_initial_position(self, controller_id: str, position_config: InitialPositionConfig) -> bool:
        """
        Create one configured initial position at the current mid price.

        :return: False if there is no price yet, so that it has to be tried again.
        """
        connector_name, trading_pair = position_config.connector_name, position_config.trading_pair
        mid_price = self._get_market_price(connector_name, trading_pair)
        if mid_price is None:
            return False
        self._seed_position(
            controller_id, connector_name, trading_pair, position_config.side, position_config.amount, mid_price)
        self.logger().info(f"Created initial position for controller {controller_id}: {position_config.amount} "
                           f"{position_config.side.name} {trading_pair} on {connector_name}")
        return True

    def _seed_position(self, controller_id: str, connector_name: str, trading_pair: str,
                       side: TradeType, amount: Decimal, price: Decimal):
        """
        Hold an amount that was there before the bot traded. It enters at the price of this moment. Nothing
        was traded, so its volume, fees and profit start at zero.
        """
        position_hold = PositionHold(connector_name, trading_pair, side)
        if side == TradeType.BUY:
            position_hold.net_amount_base = amount
            position_hold.buy_amount_base = amount
            position_hold.buy_amount_quote = amount * price
        else:
            position_hold.net_amount_base = -amount
            position_hold.sell_amount_base = amount
            position_hold.sell_amount_quote = amount * price
        position_hold.avg_entry_price = price
        self._register_controller(controller_id)
        self.positions_held[controller_id].append(position_hold)

    def add_wallet_position(self, controller_id: str, connector_name: str,
                            trading_pair: str, side: TradeType, amount: Decimal, entry_price: Decimal):
        """
        Add a position hold seeded from an existing wallet balance.
        Called after connectors are ready, to inject pre-existing asset holdings
        as controller inventory without placing any orders.

        The wallet is only the last resort. A controller with configured initial positions keeps those, and
        one that already has a position in this market, usually reloaded from the database, keeps that one:
        the balance includes what it says. The balance also includes what other positions hold of the same
        asset, so only the rest of it can be seeded. It is the available balance that is shared out, as in
        compute_wallet_seed_amount: it can be less than the total, because of a balance limit or an open order.

        :param controller_id: Controller ID to attach the position to
        :param connector_name: Exchange connector name
        :param trading_pair: Trading pair (e.g., "ARRR-USDT")
        :param side: TradeType.BUY (representing held base asset)
        :param amount: Base asset amount to seed
        :param entry_price: The current price. Raises a ValueError if it is not a price.
        """
        if amount <= Decimal("0"):
            return
        if not self._is_price(entry_price):
            raise ValueError(f"A wallet position in {trading_pair} cannot enter at a price of {entry_price}.")
        if self.initial_positions_by_controller.get(controller_id):
            self.logger().info(
                f"Wallet seed skipped for controller {controller_id}: it has configured initial positions.")
            return
        held = next((position for position in self.positions_held.get(controller_id, [])
                     if position.connector_name == connector_name and position.trading_pair == trading_pair), None)
        if held is not None:
            self.logger().info(
                f"Wallet seed skipped for controller {controller_id}: it already has a position of "
                f"{held.net_amount_base} in {trading_pair} on {connector_name}.")
            return
        base_asset = trading_pair.split("-")[0]
        held_already = self._held_base_amount(connector_name, base_asset)
        if side == TradeType.BUY and held_already > Decimal("0"):
            available = self.strategy.market_data_provider.get_available_balance(connector_name, base_asset)
            amount = min(amount, available - held_already)
            if amount <= Decimal("0"):
                self.logger().info(
                    f"Wallet seed skipped for controller {controller_id}: of the {available} {base_asset} that are "
                    f"available on {connector_name}, other positions hold {held_already}.")
                return

        self._seed_position(controller_id, connector_name, trading_pair, side, amount, entry_price)
        self.logger().info(
            f"Wallet seed position added for controller {controller_id}: "
            f"{amount} {side.name} {trading_pair} on {connector_name} at {entry_price}"
        )

    def _held_base_amount(self, connector_name: str, base_asset: str) -> Decimal:
        """
        What the positions of all controllers have of an asset on one exchange. A configured position that still
        waits for its price counts as well.
        """
        amounts = [(position.connector_name, position.trading_pair, position.net_amount_base)
                   for positions in self.positions_held.values() for position in positions]
        amounts.extend((position_config.connector_name, position_config.trading_pair, position_config.amount)
                       for _, position_config in self._pending_initial_positions
                       if position_config.side == TradeType.BUY)
        return sum((amount for connector, trading_pair, amount in amounts
                    if connector == connector_name and trading_pair.split("-")[0] == base_asset and amount > 0),
                   Decimal("0"))

    @staticmethod
    def _executor_id(executor) -> str:
        """The ID for a log line. Most of these lines are about an executor that raises, so this must not."""
        try:
            return executor.config.id
        except Exception:
            return "unknown"

    def _read(self, executor, name: str):
        """What the executor says, or None if it raises. The error is logged."""
        try:
            return getattr(executor, name)
        except Exception:
            self.logger().exception(f"Error reading {name} of executor {self._executor_id(executor)}.")
            return None

    @staticmethod
    def _orders_by_market(executor) -> List[Tuple[str, str, List[TrackedOrder]]]:
        """
        Every order of an executor on two markets, also those that have failed: the connector and the trading pair of
        each leg, and the orders placed there.
        """
        if isinstance(executor, ArbitrageExecutor):
            (buy_orders, _), (sell_orders, _) = executor._legs
            return [(executor.buying_market.connector_name, executor.buying_market.trading_pair, buy_orders),
                    (executor.selling_market.connector_name, executor.selling_market.trading_pair, sell_orders)]
        failed_maker_orders = [order for order in executor.failed_orders if order not in executor._failed_taker_orders]
        return [
            (executor.maker_connector, executor.maker_trading_pair, failed_maker_orders + executor._maker_orders),
            (executor.taker_connector, executor.taker_trading_pair, executor._taker_orders)]

    def _executed_amount(self, executor) -> Decimal:
        """
        What the orders of an executor have filled so far, in the base asset. filled_amount_quote does not say it for
        every executor: it is zero for one on two markets, and for a position executor that will hold its position.
        """
        if isinstance(executor, self._EXECUTORS_ON_TWO_MARKETS):
            amounts = [executor._executed_base(order, connector_name)
                       for connector_name, _, orders in self._orders_by_market(executor) for order in orders]
        else:
            amounts = [order.executed_amount_base for order in executor._orders_with_fills]
        return sum(amounts, Decimal("0"))

    @staticmethod
    def _is_unfinished(executor) -> bool:
        """Whether a stop still has to end this executor. One that cannot say so is ended as well."""
        try:
            return not executor.executor_info.is_done
        except Exception:
            pass
        try:
            return not executor.is_closed
        except Exception:
            return True

    def _executors_shutdown_signature(self) -> tuple:
        """
        Observable shutdown progress across all executors. Any change — a status or
        close_type transition, an executor finishing, another fill, or an internal state
        advance the executor reports through custom_info["state"] (e.g. an LP unwind moving
        from CLOSING to SWAPPING) — counts as progress and earns the shutdown wait more time.
        An executor that raises makes no progress; _all_executors_done logs it.
        """
        signature = []
        for executors_list in self.active_executors.values():
            for executor in executors_list:
                try:
                    info = executor.executor_info
                    signature.append((
                        executor.config.id,
                        executor.status,
                        info.is_done,
                        executor.close_type,
                        self._executed_amount(executor),
                        str(info.custom_info.get("state")),
                    ))
                except Exception:
                    signature.append((self._executor_id(executor), None))
        return tuple(signature)

    async def stop(self, max_executors_close_attempts: int = 3):
        """
        Stop the orchestrator task and all active executors.

        Executors that are already SHUTTING_DOWN keep the close_type their controller
        chose; the wait extends while executors make observable progress (an on-chain
        unwind takes several ticks); and any executor still unfinished at the deadline
        is force-stopped synchronously, converting whatever it executed into a
        position hold so no exposure goes untracked.

        An executor can raise whenever it is asked for something. That is logged, and
        all the others are stopped and stored all the same.
        """
        ended_by_this_stop = []
        for controller_id, executors_list in self.active_executors.items():
            for executor in executors_list:
                # Each of these is asked on its own: one that raises must not hide what the next one says.
                if self._read(executor, "is_closed"):
                    continue
                if self._read(executor, "status") == RunnableStatus.SHUTTING_DOWN:
                    # A SHUTTING_DOWN executor already had its close_type chosen (by a
                    # StopExecutorAction or its own logic). Calling early_stop again
                    # would overwrite it with this type's default keep_position — e.g.
                    # flipping an LP mid-unwind from EARLY_STOP to POSITION_HOLD, which
                    # silently skips its close-out swap.
                    continue
                # One that does not say that it is stopping already is told to.
                ended_by_this_stop.append(executor)
                try:
                    executor.early_stop()
                except Exception:
                    # Still running, it is force-stopped below.
                    self.logger().exception(
                        f"Error stopping executor {self._executor_id(executor)} for controller {controller_id}.")

        # Wait for executors to finish, extending the deadline while any of them makes
        # observable progress. max_executors_close_attempts keeps its historical
        # meaning as a budget of ~2s units, but the budget now bounds *stall* time
        # rather than total time: a draining grid or a mid-swap LP keeps earning time,
        # while a hung executor still hits the deadline.
        # The stall budget counts the sleeps, because an executor can only make progress
        # during them. The hard cap counts the time that has really passed: a busy event
        # loop wakes up late, and reading the executors takes time as well. Progress never
        # moves it, and no sleep goes beyond it.
        poll_interval = 1.0
        stall_budget = max_executors_close_attempts * 2.0
        hard_cap = max(30.0, stall_budget)
        started_at = time.monotonic()
        slept = stalled = 0.0
        last_signature = None
        while not self._all_executors_done() and stalled < stall_budget:
            if last_signature is None:
                last_signature = self._executors_shutdown_signature()
            # The clock is read last, after everything that takes time.
            remaining = hard_cap - max(slept, time.monotonic() - started_at)
            if remaining <= 0:
                break
            pause = min(poll_interval, remaining)
            await asyncio.sleep(pause)
            slept += pause
            signature = self._executors_shutdown_signature()
            if signature != last_signature:
                stalled = 0.0
                last_signature = signature
            else:
                stalled += pause

        unfinished_executors = [
            (controller_id, executor)
            for controller_id, executors_list in self.active_executors.items()
            for executor in executors_list
            if self._is_unfinished(executor)
        ]
        if unfinished_executors:
            executor_ids = [self._executor_id(executor) for _, executor in unfinished_executors]
            self.logger().error(
                f"Executors {executor_ids} did not finish closing before shutdown. "
                f"Force-stopping them and converting executed exposure into position holds.")
            for controller_id, executor in unfinished_executors:
                try:
                    executor.force_stop_with_position_hold()
                except Exception:
                    self.logger().exception(
                        f"Error forcing executor {self._executor_id(executor)} for controller {controller_id} to stop.")
                    self._end_with_known_fills(executor)
                ended_by_this_stop.append(executor)

        for executor in ended_by_this_stop:
            if isinstance(executor, self._EXECUTORS_ON_TWO_MARKETS):
                try:
                    self._hold_fills_of_both_markets(executor)
                except Exception:
                    self.logger().exception(
                        f"What executor {self._executor_id(executor)} traded can be missing from the stored "
                        f"positions. Check both of its markets.")

        # Convert executors that ended holding exposure into persisted position records
        # while connector prices and strategy market registrations are still available.
        for executor_id, error in self._add_done_executors_to_positions():
            self.logger().error(
                f"What executor {executor_id} traded is missing from the stored positions.", exc_info=error)
        self._keep_for_late_fills()
        # Store all positions and executors. Each store is independently guarded so one
        # failure cannot skip the other — held inventory must survive the restart.
        try:
            self.store_all_positions()
        except Exception:
            self.logger().error("Failed to store positions during shutdown.", exc_info=True)
        try:
            self.store_all_executors()
        except Exception:
            self.logger().error("Failed to store executors during shutdown.", exc_info=True)
        # Clear executors and trigger garbage collection
        self.active_executors.clear()

    def _keep_for_late_fills(self):
        """Note what stop() is about to store, because it lets go of it then. A second stop() finds nothing to add."""
        for controller_id, executors_list in self.active_executors.items():
            for executor in executors_list:
                if isinstance(executor, OrderExecutor):  # no other executor takes a fill after its end
                    self._stopped_executors.setdefault(controller_id, []).append(executor)
                    self._stored_orders[self._executor_id(executor)] = getattr(executor, "_held_position_orders", [])
        self._stored_positions.update(
            {controller_id: positions for controller_id, positions in self.positions_held.items() if positions})

    def await_late_fills(self):
        """
        Let the order executors that stop() has ended listen for fills again. An exchange can report the last fill of an
        order until its connector is gone. Whoever calls this also calls store_late_fills(), and
        stop_awaiting_late_fills() in the end.
        """
        for executors_list in self._stopped_executors.values():
            for executor in executors_list:
                executor.await_late_fills()

    def stop_awaiting_late_fills(self):
        """The connectors are gone, so nothing can fill any more."""
        for executors_list in self._stopped_executors.values():
            for executor in executors_list:
                self._remove_last_listener(executor)

    def store_late_fills(self):
        """
        Store an executor that stop() has stored, and its position, once more if it has got a fill since. The rows would
        say less than the trades otherwise, and less than the controller has booked. Without such a fill this does
        nothing.
        """
        late_executors = {}
        for controller_id, executors_list in self._stopped_executors.items():
            # An executor makes a new list for a late fill
            late = [executor for executor in executors_list
                    if executor._held_position_orders is not self._stored_orders[self._executor_id(executor)]]
            if late:
                late_executors[controller_id] = late
        if not late_executors:
            return
        self.active_executors, self.positions_held = late_executors, dict(self._stored_positions)
        try:
            for executor_id, error in self._add_done_executors_to_positions():
                self.logger().error(
                    f"What executor {executor_id} traded at last is missing from the stored positions.", exc_info=error)
            self._stored_positions = dict(self.positions_held)
            not_stored = self.store_all_positions()
            for controller_id, executors_list in late_executors.items():
                for executor in executors_list:
                    try:
                        MarketsRecorder.get_instance().store_or_update_executor(executor)
                        if controller_id not in not_stored:  # the next call tries both again
                            self._stored_orders[self._executor_id(executor)] = executor._held_position_orders
                    except Exception:
                        self.logger().error(
                            f"Failed to store what executor {self._executor_id(executor)} for controller "
                            f"{controller_id} traded at last.", exc_info=True)
        finally:
            self.active_executors, self.positions_held = {}, {}

    def store_fills_of_earlier_orders(
            self, controller_id: str, earlier_orders: List[Tuple[str, InFlightOrder]],
            fee_of: Callable[[InFlightOrder, TradeUpdate, bool], Tuple[Decimal, bool]]):
        """
        A connector takes over the orders that an earlier run has left open, but no executor has them any more. Add what
        such an order has filled since to the row of the executor that it had then, and to its position. The row names
        the trades that it has, so each one counts once, however often this is called and in whichever run.

        :param earlier_orders: The orders as the connector has them, each with the ID of that executor.
        :param fee_of: What is known of the fee of a fill of an order, in its quote asset (True) or its base asset
            (False), and whether that is all of it.
        """
        if self.active_executors:
            return  # stop() has not come to its end, and the positions are still in use
        updates = []
        for executor_id, order in earlier_orders:
            trade_ids = set(order.order_fills)
            if trade_ids == self._stored_trades.get(order.client_order_id):
                continue
            try:
                reports = self._add_to_earlier_executor(executor_id, order, fee_of)
            except Exception:
                self.logger().error(
                    f"What order {order.client_order_id} of executor {executor_id} has filled since an earlier run is "
                    f"missing from the row of the executor and from its position. The order has filled "
                    f"{order.executed_amount_base} for {order.executed_amount_quote} in total.", exc_info=True)
                continue
            if reports is None:
                self._stored_trades[order.client_order_id] = trade_ids
            else:
                updates.append((order.client_order_id, trade_ids, *reports))
        if not updates:
            return
        self.positions_held = {controller_id: list(self._stored_positions.get(controller_id, []))}
        try:
            for _, _, new_fills, _ in updates:  # a position counts only what it does not have of an order
                self._add_executor_to_positions(controller_id, new_fills)
            self._stored_positions[controller_id] = self.positions_held[controller_id]
            is_position_stored = controller_id not in self.store_all_positions()
        finally:
            self.positions_held = {}
        for order_id, trade_ids, _, executor_info in updates:
            try:
                MarketsRecorder.get_instance().store_or_update_executor(
                    SimpleNamespace(config=executor_info.config, executor_info=executor_info))
                if is_position_stored:  # the next call tries both again
                    self._stored_trades[order_id] = trade_ids
            except Exception:
                self.logger().error(
                    f"Failed to store what order {order_id} of executor {executor_info.id} has filled since an earlier "
                    f"run.", exc_info=True)

    def _add_to_earlier_executor(
            self, executor_id: str, order: InFlightOrder,
            fee_of: Callable[[InFlightOrder, TradeUpdate, bool], Tuple[Decimal, bool]]
    ) -> Optional[Tuple[ExecutorInfo, ExecutorInfo]]:
        """
        Compare an order with the row of the executor that it had in an earlier run.

        :return: A report of only those fills that the row does not have, for the position, and the complete report for
            the row. None if the row has all of them.
        """
        if executor_id not in self._earlier_executors:
            rows = MarketsRecorder.get_instance().get_executors_by_ids([executor_id])
            executor_infos = MarketsRecorder._to_executor_infos(rows)
            if not executor_infos:
                raise ValueError(f"There is no row of executor {executor_id} that can be read.")
            self._earlier_executors[executor_id] = executor_infos[0]
        executor_info = self._earlier_executors[executor_id]
        custom_info = executor_info.custom_info
        held_orders = custom_info.get("held_position_orders") or []
        held = next((record for record in held_orders if record.get("client_order_id") == order.client_order_id), {})
        if "order_fills" not in held and self._number(held.get("executed_amount_base")) > 0:
            raise ValueError("The row does not say which trades of the order it has.")
        fills = [fill for trade_id, fill in order.order_fills.items() if trade_id not in held.get("order_fills", {})]
        if not fills:
            return None

        new_record = self._record_of_order(order, fills, fee_of, {})
        fee, is_whole_fee = self._recorded_fee(new_record, "quote")
        base = self._number(custom_info.get("filled_amount_base")) + sum(fill.fill_base_amount for fill in fills)
        new_quote = sum(fill.fill_quote_amount for fill in fills)
        quote = self._number(custom_info.get("filled_amount_quote")) + new_quote
        earlier_fee = custom_info.get("cum_fees_quote", 0)
        complete_info = executor_info.model_copy(update={
            "close_type": CloseType.POSITION_HOLD,  # it can have ended without a fill
            "filled_amount_quote": self._number(executor_info.filled_amount_quote) + new_quote,
            "cum_fees_quote": self._number(executor_info.cum_fees_quote) + fee,
            "custom_info": {
                **custom_info,
                "held_position_orders": [
                    *(record for record in held_orders if record is not held),
                    self._record_of_order(order, fills, fee_of, held)],
                "filled_amount_base": base,
                "executed_amount_base": base,
                "filled_amount_quote": quote,
                "average_executed_price": quote / base,
                "cum_fees_quote": self._number(earlier_fee) + fee if is_whole_fee and earlier_fee is not None else None,
            },
        })
        return executor_info.model_copy(update={"custom_info": {"held_position_orders": [new_record]}}), complete_info

    def _record_of_order(
            self, order: InFlightOrder, fills: List[TradeUpdate],
            fee_of: Callable[[InFlightOrder, TradeUpdate, bool], Tuple[Decimal, bool]], held: Dict) -> Dict:
        """The order as an executor holds it: with these fills, and with what its record from before says."""
        record = {
            **order.to_json(),
            "executed_amount_base": str(sum(
                (fill.fill_base_amount for fill in fills), self._number(held.get("executed_amount_base")))),
            "executed_amount_quote": str(sum(
                (fill.fill_quote_amount for fill in fills), self._number(held.get("executed_amount_quote")))),
            "order_fills": {**held.get("order_fills", {}), **{fill.trade_id: fill.to_json() for fill in fills}},
        }
        for asset in ("base", "quote"):
            known, is_complete = self._recorded_fee(held, asset)
            for fill in fills:
                fee, is_whole_fee = fee_of(order, fill, asset == "quote")
                known += fee
                is_complete = is_complete and is_whole_fee
            record.pop(f"cumulative_fee_paid_{asset}", None)  # the order converts all of its fees at the rate of now
            record[f"cumulative_fee_paid_{asset}" if is_complete else f"known_fee_paid_{asset}"] = float(known)
        return record

    def _recorded_fee(self, record: Dict, asset: str) -> Tuple[Decimal, bool]:
        """What is known of the fee in the record of a held order, and whether that is all of it."""
        if f"known_fee_paid_{asset}" in record:
            return self._number(record[f"known_fee_paid_{asset}"]), False
        return self._number(record.get(f"cumulative_fee_paid_{asset}")), True

    @staticmethod
    def _number(value) -> Decimal:
        """A number from a row, which can be a string, a float, or a decimal that was made from a float."""
        return Decimal(str(float(value) if isinstance(value, Decimal) else value or 0))

    def _end_with_known_fills(self, executor):
        """
        End an executor whose forced stop has raised. What it has traded is held if it can still say so, and its
        control loop ends in any case: nothing has the executor after the stop, so it must not place another order.
        """
        try:
            held_orders = executor._collect_held_position_orders()
            executor._held_position_orders = held_orders
            executor.close_type = CloseType.POSITION_HOLD if held_orders else CloseType.FAILED
        except Exception:
            self.logger().exception(
                f"What executor {self._executor_id(executor)} traded can be missing from the stored positions.")
        try:
            executor.stop()
        except Exception:
            self.logger().exception(f"Executor {self._executor_id(executor)} is still running.")

    def _hold_fills_of_both_markets(self, executor):
        """
        Finish what ending an executor on two markets leaves undone: neither its early stop nor its forced stop cancels
        every order or looks at what has filled. If anything has, the executor ends as a held position, and
        _split_by_market gives each market its part. One that completed its trade during the wait does not come here.
        """
        for connector_name, trading_pair, orders in self._orders_by_market(executor):
            for tracked in orders:
                try:
                    executor._attach_order(tracked, is_last_chance=True, connector_name=connector_name)
                    if tracked.is_open:
                        self.strategy.cancel(connector_name, trading_pair, tracked.order_id)
                except Exception:
                    # What is known of it is held all the same.
                    self.logger().exception(
                        f"Error cancelling order {tracked.order_id} of executor {self._executor_id(executor)}.")
        if self._executed_amount(executor) > Decimal("0"):
            executor.close_type = CloseType.POSITION_HOLD

    def _all_executors_done(self) -> bool:
        """
        True when every active executor reports itself done. An executor whose
        executor_info raises counts as done: it cannot report status, and the shutdown
        wait (and the persistence that follows) must not be held hostage by it.
        """
        all_done = True
        for executors_list in self.active_executors.values():
            for executor in executors_list:
                try:
                    if not executor.executor_info.is_done:
                        all_done = False
                except Exception:
                    self.logger().error(
                        f"Error reading executor_info for executor "
                        f"{self._executor_id(executor)} during stop().", exc_info=True)
        return all_done

    @staticmethod
    def _is_price(value: Optional[Decimal]) -> bool:
        return value is not None and math.isfinite(value) and value > 0

    def _get_market_price(self, connector_name: str, trading_pair: str) -> Optional[Decimal]:
        """The mid price of a market, or None if there is none. An order executor asks the same way."""
        try:
            mid_price = self.strategy.market_data_provider.get_price_by_type(
                connector_name, trading_pair, PriceType.MidPrice)
            return mid_price if self._is_price(mid_price) else None
        except Exception:  # no order book, or an empty one
            return None

    def _get_mid_price(self, position: PositionHold) -> Optional[Decimal]:
        """The price a position is valued at, or None if there is none."""
        return self._get_market_price(position.connector_name, position.trading_pair)

    def store_all_positions(self) -> Set[str]:
        """
        Store or update all positions in the database. At a stop there is no second try, unless a late fill
        brings one, so the log names what a position that cannot be written says.

        :return: The IDs of the controllers with such a position.
        """
        not_stored = set()
        now = self.strategy.current_timestamp
        if not math.isfinite(now):
            now = time.time()  # the clock has let go of the strategy already, and a fill came after that
        for controller_id, positions_list in self.positions_held.items():
            if controller_id is None:
                self.logger().warning(f"Skipping {len(positions_list)} position(s) with no controller_id")
                continue
            for position in positions_list:
                # Skip if the connector/trading pair is not in the current strategy markets
                if (position.connector_name not in self.strategy.markets or
                        position.trading_pair not in self.strategy.markets.get(position.connector_name, set())):
                    self.logger().warning(f"Skipping position storage for {position.connector_name}.{position.trading_pair} - "
                                          f"not available in current strategy markets")
                    continue
                try:
                    # What was traded is known without a price, and must be saved: after the restart only this
                    # row counts it.
                    mid_price = self._get_mid_price(position)
                    if mid_price is None:
                        self.logger().warning(
                            f"There is no price for {position.connector_name}.{position.trading_pair}. Its position "
                            f"is stored without an unrealized profit.")
                    position_summary = position.get_position_summary(mid_price)

                    # A flat position has no side of its own, and is summarized as a BUY. It keeps the side
                    # it is held under: saved as a BUY, the closed short of a hedge would share its row with
                    # a new long, and one of the two would be lost.
                    side = position_summary.side
                    if position_summary.amount == 0 and position.side is not None:
                        side = position.side
                    # Create a Position record (a new id will only be used for new positions)
                    row_id = position.stored_id or str(uuid.uuid4())
                    position_record = Position(
                        id=row_id,
                        controller_id=controller_id,
                        connector_name=position_summary.connector_name,
                        trading_pair=position_summary.trading_pair,
                        side=side.name,
                        timestamp=int(now * 1e3),
                        volume_traded_quote=position_summary.volume_traded_quote,
                        amount=position_summary.amount,
                        breakeven_price=position_summary.breakeven_price,
                        unrealized_pnl_quote=position_summary.unrealized_pnl_quote,
                        realized_pnl_quote=position_summary.realized_pnl_quote,
                        cum_fees_quote=position_summary.cum_fees_quote,
                    )
                    # Store or update the position in the database. With a late fill it goes into the same row again.
                    stored_id = MarketsRecorder.get_instance().update_or_store_position(position_record)
                    position.stored_id = stored_id or row_id
                except Exception:
                    not_stored.add(controller_id)
                    self.logger().error(
                        f"Failed to store position {position.connector_name}.{position.trading_pair} "
                        f"for controller {controller_id}. Not stored: net amount {position.net_amount_base} at "
                        f"{position.avg_entry_price}, volume {position.volume_traded_quote}, fees "
                        f"{position.cum_fees_quote}, realized profit before fees {position.realized_pnl_quote}.",
                        exc_info=True)

        # Clear all positions after storing (avoid modifying list while iterating)
        self.positions_held.clear()
        return not_stored

    def store_all_executors(self):
        """Store every executor and drop it. There is no second try, so the log names each one that is not stored."""
        for controller_id, executors_list in self.active_executors.items():
            for executor in executors_list:
                try:
                    # Store the executor in the database
                    executor_info = self.report_of(executor)
                    self._store_report(executor, executor_info)
                    self._update_cached_performance(controller_id, executor_info)
                except Exception:
                    self.logger().error(
                        f"Failed to store executor {self._executor_id(executor)} "
                        f"for controller {controller_id}. It is not stored, and there is no second try.",
                        exc_info=True)
        # Only now that every executor is stored, so that nothing here can keep one from it
        for executors_list in self.active_executors.values():
            for executor in executors_list:
                if isinstance(executor, OrderExecutor):
                    self._remove_last_listener(executor)
        # Remove the executors from the list
        self.active_executors = {}

    def _remove_last_listener(self, executor: OrderExecutor):
        try:
            executor.stop_awaiting_late_fills()
        except Exception:
            self.logger().exception(f"Executor {self._executor_id(executor)} could not remove its last listener.")

    def execute_action(self, action: ExecutorAction):
        """
        Execute the action and handle executors based on action type.
        """
        controller_id = action.controller_id
        if controller_id is None:
            self.logger().error(f"Received action with controller_id=None: {action}. "
                                "Check that the controller config has a valid 'id' field.")
            return
        if controller_id not in self.cached_performance:
            self._register_controller(controller_id)

        if isinstance(action, CreateExecutorAction):
            self.create_executor(action)
        elif isinstance(action, StopExecutorAction):
            self.stop_executor(action)
        elif isinstance(action, StoreExecutorAction):
            self.store_executor(action)

    def execute_actions(self, actions: List[ExecutorAction]):
        """
        Execute a list of actions in the correct order:
        1. StopExecutorAction — initiate executor shutdown (NOTE: this is async —
           it sets SHUTTING_DOWN but does NOT synchronously cancel orders or
           release collateral on the exchange)
        2. StoreExecutorAction — persist completed executors
        3. CreateExecutorAction — create new executors, but DEFER any that
           conflict with same-cycle stops to avoid collateral contention
        """
        stop_actions = [a for a in actions if isinstance(a, StopExecutorAction)]
        store_actions = [a for a in actions if isinstance(a, StoreExecutorAction)]
        create_actions = [a for a in actions if isinstance(a, CreateExecutorAction)]

        # Build set of (connector, pair, side) tuples being stopped this cycle
        stopped_keys = set()
        for action in stop_actions:
            controller_id = action.controller_id
            executor = next(
                (e for e in self.active_executors.get(controller_id, [])
                 if e.config.id == action.executor_id),
                None
            )
            if executor is not None:
                try:
                    key = (
                        executor.config.connector_name,
                        executor.config.trading_pair,
                        executor.config.side
                    )
                    stopped_keys.add(key)
                except AttributeError:
                    pass

        for action in stop_actions:
            self.execute_action(action)
        for action in store_actions:
            self.execute_action(action)

        # Derive deferral from executor state, including shutdowns initiated outside
        # this batch. Elapsed time does not prove exchange collateral was released.
        shutting_down_keys = set()
        for executors in self.active_executors.values():
            for executor in executors:
                if executor.status == RunnableStatus.SHUTTING_DOWN:
                    try:
                        shutting_down_keys.add((executor.config.connector_name,
                                                executor.config.trading_pair,
                                                executor.config.side))
                    except AttributeError:
                        continue
        self._shutdown_in_flight_keys = {
            key: self._shutdown_in_flight_keys.get(key, time.time())
            for key in stopped_keys | shutting_down_keys
        }

        # Separate creates into immediate vs deferred
        immediate_creates = []
        deferred_creates = []
        for action in create_actions:
            try:
                key = (
                    action.executor_config.connector_name,
                    action.executor_config.trading_pair,
                    action.executor_config.side
                )
                # Same-cycle stop conflict
                if key in stopped_keys:
                    deferred_creates.append(action)
                    continue

                # Cross-cycle: check if any executor for this key is still SHUTTING_DOWN
                if key in shutting_down_keys:
                    deferred_creates.append(action)
                    continue

                immediate_creates.append(action)
            except AttributeError:
                immediate_creates.append(action)

        if deferred_creates:
            self.logger().info(
                f"Deferred {len(deferred_creates)} create action(s) due to "
                f"stop/shutdown conflict on same connector/pair/side "
                f"(will re-propose next cycle)"
            )

        # Only run budget preflight on non-deferred creates
        surviving_creates = self._preflight_budget_check(immediate_creates)
        for action in surviving_creates:
            self.execute_action(action)

    def _preflight_budget_check(self, create_actions: List[CreateExecutorAction]) -> List[CreateExecutorAction]:
        """
        Run a batch budget preflight across all create-actions for the cycle.
        Returns only the actions that survive the budget check.
        Actions are checked in order; earlier actions have priority for collateral.
        """
        if not create_actions:
            return create_actions

        from hummingbot.core.data_type.common import OrderType, PriceType
        from hummingbot.core.data_type.order_candidate import OrderCandidate, PerpetualOrderCandidate

        # Group by connector
        connector_groups = {}
        ungrouped_actions = []
        for action in create_actions:
            connector_name = getattr(action.executor_config, 'connector_name', None)
            if connector_name is None:
                # Configs like ArbitrageExecutorConfig don't have a single connector_name
                ungrouped_actions.append(action)
                continue
            if connector_name not in connector_groups:
                connector_groups[connector_name] = []
            connector_groups[connector_name].append(action)

        surviving_actions = list(ungrouped_actions)
        dropped_actions = []
        resized_actions = []  # (action, original_amount, adjusted_amount) for the summary line

        for connector_name, group_actions in connector_groups.items():
            connector = self.strategy.connectors.get(connector_name)
            if connector is None:
                for action in group_actions:
                    config = action.executor_config
                    if getattr(config, "single_order", False) is True:
                        dropped_actions.append(action)
                        self._notify_controller_preflight(action, "dropped", config.amount, None, "preflight_error")
                    else:
                        surviving_actions.append(action)
                continue

            budget_checker = connector.budget_checker
            budget_checker.reset_locked_collateral()

            for action in group_actions:
                config = action.executor_config
                # Skip budget check for config types that don't have a simple amount
                # (e.g., DCA, TWAP, Grid — they manage their own budgets internally)
                if not hasattr(config, 'amount'):
                    surviving_actions.append(action)
                    continue
                is_single_order = getattr(config, "single_order", False) is True
                # Build an order candidate from the executor config
                try:
                    # Determine price for validation
                    price = getattr(config, 'entry_price', None) or getattr(config, 'price', None)
                    if price is None or (hasattr(price, 'is_nan') and price.is_nan()):
                        # For market orders, use current market price. An empty book during
                        # a WS reconnect raises (spot connectors) or yields NaN — that is a
                        # transient price outage, not a budget shortfall: drop fail-closed
                        # with its own reason so controllers can tell the two apart.
                        try:
                            price = self.strategy.market_data_provider.get_price_by_type(
                                connector_name, config.trading_pair,
                                PriceType.BestAsk if config.side == TradeType.BUY else PriceType.BestBid)
                        except Exception:
                            price = None
                    if price is None or (hasattr(price, 'is_nan') and price.is_nan()):
                        dropped_actions.append(action)
                        self._warn_price_unavailable(connector_name, config)
                        try:
                            get_structured_logger().emit(
                                "budget_preflight_dropped",
                                controller_id=action.controller_id,
                                trading_pair=config.trading_pair, side=config.side.name,
                                proposed_amount=str(config.amount), proposed_price=str(price),
                                adjusted_amount=None,
                                reason="price_unavailable",
                                connector=connector_name)
                        except Exception:
                            pass
                        self._notify_controller_preflight(
                            action, "dropped", config.amount, None, "price_unavailable")
                        continue

                    is_maker = True  # Conservative default
                    if hasattr(config, 'execution_strategy'):
                        from hummingbot.strategy_v2.executors.order_executor.data_types import ExecutionStrategy
                        is_maker = config.execution_strategy not in [ExecutionStrategy.MARKET]
                    elif hasattr(config, 'triple_barrier_config'):
                        is_maker = config.triple_barrier_config.open_order_type.is_limit_type()

                    is_perpetual = "perpetual" in connector_name

                    if is_perpetual:
                        candidate = PerpetualOrderCandidate(
                            trading_pair=config.trading_pair,
                            is_maker=is_maker,
                            order_type=OrderType.LIMIT if is_maker else OrderType.MARKET,
                            order_side=config.side,
                            amount=config.amount,
                            price=price,
                            leverage=Decimal(getattr(config, 'leverage', 1)),
                        )
                    else:
                        candidate = OrderCandidate(
                            trading_pair=config.trading_pair,
                            is_maker=is_maker,
                            order_type=OrderType.LIMIT if is_maker else OrderType.MARKET,
                            order_side=config.side,
                            amount=config.amount,
                            price=price,
                        )

                    # A single order must fit in full before the checker locks collateral.
                    use_all_or_none = is_perpetual or is_single_order
                    adjusted = budget_checker.adjust_candidate_and_lock_available_collateral(
                        candidate, all_or_none=use_all_or_none)
                    # Dust-resize rule: an action may declare a minimum fill ratio; a resize
                    # below it becomes a DROP so a dust-sized order never burns the level
                    # (the controller retries at full size once balances settle).
                    min_fill_ratio = getattr(action, "min_fill_ratio", None)
                    dust_resize = (
                        min_fill_ratio is not None
                        and Decimal("0") < adjusted.amount < config.amount * min_fill_ratio
                    )
                    if (adjusted.amount == Decimal("0") or dust_resize
                            or (is_single_order and adjusted.amount != config.amount)):
                        dropped_actions.append(action)
                        reason = "resize_below_min_fill_ratio" if dust_resize else "insufficient_balance"
                        # Per-level detail at DEBUG only; a single summary WARNING per preflight
                        # pass is emitted below (the 2026-07-08 tick-rate retries otherwise
                        # flooded hundreds of WARNING lines and truncated the main log).
                        self.logger().debug(
                            f"BUDGET PREFLIGHT DROP: controller={action.controller_id} "
                            f"pair={config.trading_pair} side={config.side.name} "
                            f"amount={config.amount} price={price} on {connector_name} — "
                            + (f"resize to {adjusted.amount} is below min_fill_ratio "
                               f"{min_fill_ratio}, order dropped for full-size retry"
                               if dust_resize else "insufficient balance, order dropped entirely")
                        )
                        try:
                            get_structured_logger().emit("budget_preflight_dropped",
                                controller_id=action.controller_id,
                                trading_pair=config.trading_pair, side=config.side.name,
                                proposed_amount=str(config.amount), proposed_price=str(price),
                                adjusted_amount=str(adjusted.amount),
                                reason=reason,
                                connector=connector_name)
                        except Exception:
                            pass
                        self._notify_controller_preflight(
                            action, "dropped", config.amount, adjusted.amount, reason)
                    elif adjusted.amount != config.amount:
                        _original_amount = config.amount
                        # Per-level detail at DEBUG; folded into the summary WARNING below.
                        self.logger().debug(
                            f"BUDGET PREFLIGHT RESIZE: controller={action.controller_id} "
                            f"pair={config.trading_pair} side={config.side.name} "
                            f"amount {config.amount} -> {adjusted.amount} on {connector_name} — "
                            f"resized due to insufficient balance"
                        )
                        resized_actions.append((action, _original_amount, adjusted.amount))
                        # Resize on a copy: mutating the controller's own config object in
                        # place would make any deferred/re-proposed action carry the
                        # shrunken amount instead of the controller's original intent.
                        action.executor_config = config.model_copy(update={"amount": adjusted.amount})
                        surviving_actions.append(action)
                        try:
                            get_structured_logger().emit("budget_preflight_resized",
                                controller_id=action.controller_id,
                                trading_pair=config.trading_pair, side=config.side.name,
                                original_amount=str(_original_amount),
                                adjusted_amount=str(adjusted.amount),
                                connector=connector_name)
                        except Exception:
                            pass
                        self._notify_controller_preflight(
                            action, "resized", _original_amount, adjusted.amount, "insufficient_balance")
                    else:
                        surviving_actions.append(action)
                except Exception as e:
                    detail = type(e).__name__ if is_single_order else e
                    self.logger().warning(
                        f"Budget preflight failed for action on {config.trading_pair}: {detail}. "
                        f"Dropping action (fail-closed).")
                    dropped_actions.append(action)
                    self._notify_controller_preflight(
                        action, "dropped", getattr(config, "amount", None), None, "preflight_error")

            budget_checker.reset_locked_collateral()

        # One summary WARNING per preflight pass (bug 6): the per-level lines above are DEBUG,
        # so a spinning controller no longer floods the log. Dropped and resized levels are
        # listed inline with their amounts; per-level structured events keep full granularity.
        if dropped_actions or resized_actions:
            parts = []
            if dropped_actions:
                dropped_summary = ", ".join(
                    f"{a.controller_id}:{a.executor_config.trading_pair} "
                    f"{a.executor_config.side.name} {a.executor_config.amount}"
                    for a in dropped_actions
                )
                parts.append(f"dropped {len(dropped_actions)} action(s): [{dropped_summary}]")
            if resized_actions:
                resized_summary = ", ".join(
                    f"{a.controller_id}:{a.executor_config.trading_pair} "
                    f"{a.executor_config.side.name} {orig}->{adj}"
                    for (a, orig, adj) in resized_actions
                )
                parts.append(f"resized {len(resized_actions)}: [{resized_summary}]")
            self.logger().warning(f"Budget preflight adjustments — {'; '.join(parts)}")

        return surviving_actions

    def _warn_price_unavailable(self, connector_name: str, config):
        """Warn (rate-limited, not per-action) that preflight validation prices are
        unavailable — typically an empty order book during a WS reconnect."""
        now = self.strategy.current_timestamp
        if now - self._price_unavailable_warning_ts >= 30.0:
            self._price_unavailable_warning_ts = now
            self.logger().warning(
                f"Budget preflight: validation price unavailable for "
                f"{connector_name}:{config.trading_pair} (empty order book?) — dropping "
                f"market-order create action(s) until prices return. Rate-limited to one "
                f"warning per 30s; per-action detail in structured events.")
        else:
            self.logger().debug(
                f"Budget preflight: price unavailable, dropped action on "
                f"{connector_name}:{config.trading_pair}")

    def _notify_controller_preflight(self, action, result: str, original_amount, adjusted_amount, reason: str):
        """Inform the originating controller that the budget preflight dropped or resized one
        of its create actions, so it can retry instead of inferring failure from executor
        absence. Best-effort and opt-in: controllers expose on_budget_preflight_result();
        anything missing or raising is swallowed so the action pipeline is never affected."""
        try:
            controllers = getattr(self.strategy, "controllers", None) or {}
            controller = controllers.get(action.controller_id)
            handler = getattr(controller, "on_budget_preflight_result", None)
            if handler is None:
                return
            handler(
                action=action,
                result=result,
                original_amount=original_amount,
                adjusted_amount=adjusted_amount,
                reason=reason,
            )
        except Exception as e:
            self.logger().debug(f"Preflight controller notification failed: {e}")

    def _log_balance_snapshot(self, connector_name: str, trading_pair: str, context: str):
        """Log a complete balance snapshot for the given connector and trading pair."""
        try:
            connector = self.strategy.connectors.get(connector_name)
            if connector is None:
                return
            base_asset, quote_asset = trading_pair.split("-")
            avail_base = connector.available_balances.get(base_asset, Decimal("0"))
            total_base = connector.get_balance(base_asset) if hasattr(connector, 'get_balance') else avail_base
            avail_quote = connector.available_balances.get(quote_asset, Decimal("0"))
            total_quote = connector.get_balance(quote_asset) if hasattr(connector, 'get_balance') else avail_quote
            self.logger().info(
                f"[BALANCE {context}] {connector_name} {trading_pair}: "
                f"{base_asset} avail={avail_base:.8f} total={total_base:.8f} | "
                f"{quote_asset} avail={avail_quote:.8f} total={total_quote:.8f}"
            )
        except Exception as e:
            self.logger().debug(f"[BALANCE {context}] Failed to log: {e}")

    def create_executor(self, action: CreateExecutorAction):
        """
        Create an executor based on the configuration in the action.
        """
        controller_id = action.controller_id
        executor_config = action.executor_config
        executor_config.controller_id = controller_id
        if getattr(executor_config, "timestamp", None) is None:
            # The configuration fills in the time if it is given as None, but not if it is left out. Without it the
            # executor trades all the same, but it can neither report nor be stored.
            executor_config.timestamp = time.time()

        # Log balance BEFORE order placement
        connector_name = getattr(executor_config, 'connector_name', None)
        trading_pair = getattr(executor_config, 'trading_pair', None)
        side = getattr(executor_config, 'side', None)
        amount = getattr(executor_config, 'amount', None)
        price = getattr(executor_config, 'entry_price', None) or getattr(executor_config, 'price', None)
        if connector_name and trading_pair:
            self.logger().info(
                f"[ORDER PRE] controller={controller_id} Creating {side.name if side else '?'} order: "
                f"{amount} {trading_pair} @ {price} on {connector_name}"
            )
            self._log_balance_snapshot(connector_name, trading_pair, "PRE-ORDER")

        executor_class = self._executor_mapping.get(executor_config.type)
        if executor_class is not None:
            executor = executor_class(
                strategy=self.strategy,
                config=executor_config,
                update_interval=self.executors_update_interval,
                max_retries=self.executors_max_retries,
            )
        else:
            raise ValueError("Unsupported executor config type")

        executor.start()
        self.active_executors[controller_id].append(executor)
        try:
            get_structured_logger().emit("executor_created",
                controller_id=controller_id,
                executor_id=executor_config.id,
                executor_type=executor_config.type,
                connector=connector_name,
                trading_pair=trading_pair,
                side=side.name if side else None,
                amount=str(amount), price=str(price))
        except Exception:
            pass

        # Log balance AFTER order placement
        if connector_name and trading_pair:
            self._log_balance_snapshot(connector_name, trading_pair, "POST-ORDER")

        self.logger().debug(f"Created {type(executor).__name__} for controller {controller_id}")

    def stop_executor(self, action: StopExecutorAction):
        """
        Stop an executor based on the action details.
        """
        controller_id = action.controller_id
        executor_id = action.executor_id

        executor = next(
            (executor for executor in self.active_executors[controller_id] if executor.config.id == executor_id),
            None)
        if not executor:
            self.logger().error(f"Executor ID {executor_id} not found for controller {controller_id}.")
            return
        executor.early_stop(action.keep_position)

    def _update_positions_from_done_executors(self):
        """
        Update positions from executors that are done but haven't been processed yet.
        This is called before generating reports to ensure position state is current.

        An executor that raises keeps no other one from being counted. Its error is raised at the end, because a
        report without its fills would be wrong, and it is tried again the next time.
        """
        for _, error in self._add_done_executors_to_positions():
            raise error

    def _add_done_executors_to_positions(self) -> List[Tuple[str, Exception]]:
        """
        Count what the held executors have traded in the positions.

        :return: The ID and the error of each executor for which that failed.
        """
        failures = []
        for controller_id, executors_list in self.active_executors.items():
            for executor in executors_list:
                try:
                    executor_info = self._get_held_executor_info(executor)
                    if executor_info is None:
                        continue
                    for market_info in self._split_by_market(executor, executor_info):
                        self._add_executor_to_positions(controller_id, market_info)
                    # Only now: an executor that raised above is tried again. An order that was counted is skipped then.
                    if executor_info.config.id not in self.executors_ids_position_held:
                        self.executors_ids_position_held.append(executor_info.config.id)
                except Exception as error:
                    failures.append((self._executor_id(executor), error))
        return failures

    def _get_held_executor_info(self, executor) -> Optional[ExecutorInfo]:
        """The report of an executor whose fills still have to be counted in a position, or None."""
        try:
            executor_info = executor.executor_info
        except Exception:
            if not executor.is_closed:
                raise
            if executor.close_type != CloseType.POSITION_HOLD:
                return None
            # It cannot say one of the values it reports, or one of them is not valid. A position needs only the
            # orders and their market, so nothing else is asked or checked here: the rest is left out.
            executor_info = ExecutorInfo.model_construct(
                id=self._executor_id(executor), type=executor.config.type, config=executor.config,
                status=RunnableStatus.TERMINATED, close_type=CloseType.POSITION_HOLD,
                custom_info={"held_position_orders": executor._held_position_orders})
        if not executor_info.is_done or executor_info.close_type != CloseType.POSITION_HOLD:
            return None
        # An order executor can hold one more fill after it was processed; the position counts only what is new.
        if (executor_info.type != "order_executor" and
                executor_info.config.id in self.executors_ids_position_held):
            return None
        return executor_info

    def _split_by_market(self, executor, executor_info: ExecutorInfo) -> List[ExecutorInfo]:
        """
        The report of a held executor, once for each market it has traded on, with the orders placed there. An executor
        on two markets does not name its orders in its report, so they are read from the executor itself.
        """
        if not isinstance(executor, self._EXECUTORS_ON_TWO_MARKETS):
            return [executor_info]
        reports = []
        for connector_name, trading_pair, orders in self._orders_by_market(executor):
            orders = [executor._with_event_fills(order, connector_name) for order in orders]
            held_orders = [executor._order_json_safe(order, connector_name) for order in orders
                           if order.executed_amount_base > Decimal("0")]
            if held_orders:
                market = SimpleNamespace(
                    id=executor_info.config.id, connector_name=connector_name, trading_pair=trading_pair,
                    side=TradeType[held_orders[0]["trade_type"]])
                reports.append(executor_info.model_copy(
                    update={"config": market, "custom_info": {"held_position_orders": held_orders}}))
        return reports

    def _add_executor_to_positions(self, controller_id: str, executor_info: ExecutorInfo):
        """Count what one held executor has traded in the position of its market."""
        positions = self.positions_held.setdefault(controller_id, [])

        # Determine position side (handling perpetual markets)
        position_side = self._determine_position_side(executor_info)

        held_orders = executor_info.custom_info.get("held_position_orders", [])
        held_summary = [
            f"{o.get('trade_type')}:{o.get('executed_amount_base')}@{o.get('position', 'N/A')}"
            for o in held_orders
        ]

        self.logger().debug(
            f"Processing POSITION_HOLD executor: {executor_info.id[:8]} | "
            f"controller={controller_id} | side={executor_info.config.side} | "
            f"level={executor_info.custom_info.get('level_id', 'N/A')} | "
            f"position_side_resolved={position_side} | "
            f"held_orders({len(held_orders)}): {held_summary} | "
            f"existing_positions={len(positions)}"
        )

        # Find or create position. The one that has orders of this executor already stays the one, also
        # when the position mode has changed since. Two markets can use the same order ID.
        held_ids = {o.get("client_order_id") for o in held_orders} - {None}
        existing_position = next(
            (position for position in positions
             if held_ids & position.order_ids and
             position.connector_name == executor_info.connector_name and
             position.trading_pair == executor_info.trading_pair), None
        ) or self._find_existing_position(positions, executor_info, position_side)

        if existing_position:
            existing_position.add_orders_from_executor(executor_info)
            self.logger().debug(
                f"Merged executor {executor_info.id[:8]} into existing position: "
                f"net={existing_position.net_amount_base} avg_entry={existing_position.avg_entry_price:.4f}"
            )
        else:
            # Create new position (handles both spot/perp and LP)
            assigned_side = position_side
            self.logger().debug(
                f"Creating new PositionHold for executor {executor_info.id[:8]} with side={assigned_side}"
            )
            position = PositionHold(
                executor_info.connector_name,
                executor_info.trading_pair,
                assigned_side
            )
            position.add_orders_from_executor(executor_info)
            positions.append(position)

    def _determine_position_side(self, executor_info: ExecutorInfo) -> Optional[TradeType]:
        """
        Determine the position side used to bucket a position hold.

        Only perpetual markets in HEDGE mode can hold a long and a short position
        simultaneously, so only in that case do we return a specific side (allowing
        a separate long and short position hold per trading pair). For spot markets
        and perpetual markets in ONEWAY mode there can only be a single net position
        per trading pair, so we return None and let all activity merge into one
        PositionHold (whose net direction is derived from its buy/sell amounts).
        """
        is_perpetual = "_perpetual" in executor_info.connector_name
        if not is_perpetual:
            return None

        market = self.strategy.connectors.get(executor_info.connector_name)
        if not market or not hasattr(market, 'position_mode'):
            return None

        position_mode = market.position_mode
        if hasattr(executor_info.config, "position_action") and position_mode == PositionMode.HEDGE:
            opposite_side = TradeType.BUY if executor_info.config.side == TradeType.SELL else TradeType.SELL
            return opposite_side if executor_info.config.position_action == PositionAction.CLOSE else executor_info.config.side

        # Spot or perpetual ONEWAY: a single net position per trading pair (one side at a time).
        return None

    def _find_existing_position(self, positions: List[PositionHold],
                                executor_info: ExecutorInfo,
                                position_side: Optional[TradeType]) -> Optional[PositionHold]:
        """
        Find an existing position that matches the executor's trading pair and side.
        """
        for position in positions:
            if (position.trading_pair == executor_info.trading_pair and
                    position.connector_name == executor_info.connector_name):

                # If we have a specific position side, match it
                if position_side is not None:
                    if position.side == position_side:
                        return position
                else:
                    # No specific side requirement, return first match
                    return position

        return None

    def store_executor(self, action: StoreExecutorAction):
        """
        Store executor data based on the action details and update cached performance.

        An executor that cannot be written stays in the reports, and the next store action tries again.
        """
        controller_id = action.controller_id
        executor_id = action.executor_id

        executor = next(
            (executor for executor in self.active_executors[controller_id] if executor.config.id == executor_id),
            None)
        if not executor:
            self.logger().error(f"Executor ID {executor_id} not found for controller {controller_id}.")
            return
        if executor.is_active:
            self.logger().error(f"Executor ID {executor_id} is still active.")
            return
        if isinstance(executor, OrderExecutor) and executor.awaits_late_fills:
            # The strategy asks again on every tick, and until then the executor stays in the reports.
            self.logger().debug(f"Executor ID {executor_id} is not stored yet, because a fill can still be reported.")
            return
        # Once it is stored, only a position counts what a held executor traded, and no report may have
        # been made since it ended.
        error = dict(self._add_done_executors_to_positions()).get(executor_id)
        if error is not None:
            self._log_not_stored(executor_id, "the positions could not be updated", error)
            return
        try:
            _ei = self.report_of(executor)
            self._store_report(executor, _ei)
        except Exception as e:
            self._log_not_stored(executor_id, "it could not be written", e)
            return
        self._not_stored_log_ts.pop(executor_id, None)
        self._update_cached_performance(controller_id, _ei)
        try:
            get_structured_logger().emit("executor_completed",
                controller_id=controller_id, executor_id=executor_id,
                close_type=_ei.close_type.name if hasattr(_ei, 'close_type') and _ei.close_type else None,
                net_pnl_quote=str(_ei.net_pnl_quote) if hasattr(_ei, 'net_pnl_quote') else None,
                net_pnl_pct=str(_ei.net_pnl_pct) if hasattr(_ei, 'net_pnl_pct') else None,
                filled_amount_quote=str(_ei.filled_amount_quote) if hasattr(_ei, 'filled_amount_quote') else None)
        except Exception:
            pass

        self.active_executors[controller_id].remove(executor)
        if isinstance(executor, OrderExecutor):
            executor.stop_awaiting_late_fills()
        del executor
        # Trigger garbage collection after executor cleanup

    def _log_not_stored(self, executor_id: str, reason: str, error: Exception):
        """Log that an executor is not stored yet: the first time, and then at most every five minutes."""
        now = self.strategy.current_timestamp
        if now - self._not_stored_log_ts.get(executor_id, float("-inf")) < self._NOT_STORED_LOG_INTERVAL_S:
            return
        self._not_stored_log_ts[executor_id] = now
        self.logger().error(
            f"Executor ID {executor_id} is not stored yet, because {reason}. It stays in the reports and is "
            f"tried again.", exc_info=error)

    def get_executors_report(self) -> Dict[str, List[ExecutorInfo]]:
        """
        Generate a report of all executors.
        """
        report = {}
        for controller_id, executors_list in self.active_executors.items():
            report[controller_id] = [self.report_of(executor) for executor in executors_list if executor]
        return report

    def get_positions_report(self) -> Dict[str, List[PositionSummary]]:
        """
        Generate a report of all positions held.
        """
        report = {}
        for controller_id, positions_list in self.positions_held.items():
            positions_summary = []
            for position in positions_list:
                positions_summary.append(position.get_position_summary(self._get_mid_price(position)))
            report[controller_id] = positions_summary
        return report

    def get_all_reports(self) -> Dict[str, Dict]:
        """
        Generate a unified report containing executors, positions, and performance for all controllers.
        Returns a dictionary with controller_id as key and a dict containing all reports as value.
        """
        # Update any pending position holds from done executors
        self._update_positions_from_done_executors()

        # Generate all reports
        executors_report = self.get_executors_report()
        positions_report = self.get_positions_report()

        # Get all controller IDs
        all_controller_ids = set(list(self.active_executors.keys()) +
                                 list(self.positions_held.keys()) +
                                 list(self.cached_performance.keys()))

        # Use dict comprehension to compile reports for each controller
        return {
            controller_id: {
                "executors": executors_report.get(controller_id, []),
                "positions": positions_report.get(controller_id, []),
                "performance": self._generate_performance_report(controller_id)
            }
            for controller_id in all_controller_ids
        }

    def generate_performance_report(self, controller_id: str) -> PerformanceReport:
        # Update any pending position holds from done executors. Neither they nor their executors count otherwise.
        self._update_positions_from_done_executors()
        return self._generate_performance_report(controller_id)

    def _generate_performance_report(self, controller_id: str) -> PerformanceReport:
        # Create a new report starting from cached base values
        report = PerformanceReport()
        cached_report = self.cached_performance.get(controller_id, PerformanceReport())

        # Start with cached values (from DB)
        report.realized_pnl_quote = cached_report.realized_pnl_quote
        report.volume_traded = cached_report.volume_traded
        report.cum_fees_quote = cached_report.cum_fees_quote
        report.close_type_counts = cached_report.close_type_counts.copy() if cached_report.close_type_counts else {}
        in_other_assets = {quote_asset: cached.model_copy() for quote_asset, cached
                           in self._cached_in_other_assets.get(controller_id, {}).items()}

        # Add data from active executors
        active_executors = self.active_executors.get(controller_id, [])
        positions = self.positions_held.get(controller_id, [])

        for executor in active_executors:
            if isinstance(executor, self._EXECUTORS_ON_TWO_MARKETS):
                self._controllers_on_two_markets.add(controller_id)
            executor_info = self.report_of(executor)
            amounts = self._report_in(self._quote_asset_of(executor_info), controller_id, report, in_other_assets)
            if not executor_info.is_done:
                amounts.unrealized_pnl_quote += executor_info.net_pnl_quote
                amounts.volume_traded += executor_info.filled_amount_quote
                # net_pnl_quote already nets fees; cum_fees_quote is display-only here.
                amounts.cum_fees_quote += executor_info.cum_fees_quote
            else:
                # For done executors, only add to realized PnL if they're not already in position holds
                # Position holds will be counted separately to avoid double counting
                if executor_info.close_type != CloseType.POSITION_HOLD:
                    amounts.realized_pnl_quote += executor_info.net_pnl_quote
                    amounts.cum_fees_quote += executor_info.cum_fees_quote
                # Ordinary held fills are counted by positions; LP swap volume is not.
                if executor_info.close_type != CloseType.POSITION_HOLD or executor_info.type == "lp_executor":
                    amounts.volume_traded += executor_info.filled_amount_quote
                if executor_info.close_type:
                    report.close_type_counts[executor_info.close_type] = report.close_type_counts.get(executor_info.close_type, 0) + 1

        # Add data from positions held and collect position summaries
        positions_summary = []
        for position in positions:
            # Skip if the connector/trading pair is not in the current strategy markets
            if (position.connector_name not in self.strategy.markets or
                    position.trading_pair not in self.strategy.markets.get(position.connector_name, set())):
                self.logger().warning(f"Skipping position in performance report for {position.connector_name}.{position.trading_pair} - "
                                      f"not available in current strategy markets")
                continue
            position_summary = position.get_position_summary(self._get_mid_price(position))

            # Update report with position data.
            # PositionSummary.realized_pnl_quote is GROSS of fees (it is the matched-volume
            # breakeven spread, see PositionHold.get_position_summary), while cum_fees_quote is
            # tracked separately. Subtract fees here so held-position PnL is net of fees, matching
            # both PositionSummary.global_pnl_quote and the net_pnl_quote used for closed executors.
            # Without this, the dashboard's global_pnl_quote silently omitted all fees paid on held
            # inventory, overstating PnL for any POSITION_HOLD-based strategy (e.g. market making).
            amounts = self._report_in(self._quote_asset_of(position_summary), controller_id, report, in_other_assets)
            amounts.realized_pnl_quote += position_summary.realized_pnl_quote - position_summary.cum_fees_quote
            amounts.volume_traded += position_summary.volume_traded_quote
            amounts.unrealized_pnl_quote += position_summary.unrealized_pnl_quote
            amounts.cum_fees_quote += position_summary.cum_fees_quote
            positions_summary.append(position_summary)
        if len({self._quote_asset_of(position_summary) for position_summary in positions_summary}) > 1:
            self._controllers_on_two_markets.add(controller_id)  # its first executor may be still to come
        self._add_other_assets(controller_id, report, in_other_assets)
        if controller_id in self._controllers_with_unknown_profit:
            self._warn_about_totals(
                controller_id, "stored trades",
                f"The fees and profit of controller {controller_id} are incomplete: when a trade of it was stored, "
                f"there was no rate between its two quote assets. Only what was known then is in the totals.")

        # Set the positions summary (don't use dynamic attribute)
        report.positions_summary = positions_summary

        # Calculate global PNL values
        report.global_pnl_quote = report.unrealized_pnl_quote + report.realized_pnl_quote
        report.global_pnl_pct = (report.global_pnl_quote / report.volume_traded) * 100 if report.volume_traded != 0 else Decimal(0)

        # Calculate individual PNL percentages
        report.unrealized_pnl_pct = (report.unrealized_pnl_quote / report.volume_traded) * 100 if report.volume_traded != 0 else Decimal(0)
        report.realized_pnl_pct = (report.realized_pnl_quote / report.volume_traded) * 100 if report.volume_traded != 0 else Decimal(0)

        return report
