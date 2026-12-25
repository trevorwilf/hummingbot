import asyncio
import logging
import math
from decimal import Decimal
from typing import Dict, List, Optional, Tuple, Union

from hummingbot.connector.connector_base import ConnectorBase
from hummingbot.core.data_type.common import OrderType, PositionAction, PriceType, TradeType
from hummingbot.core.data_type.order_candidate import OrderCandidate, PerpetualOrderCandidate
from hummingbot.core.data_type.trade_fee import DeductedFromReturnsTradeFee
from hummingbot.core.event.events import (
    BuyOrderCompletedEvent,
    BuyOrderCreatedEvent,
    MarketOrderFailureEvent,
    OrderCancelledEvent,
    OrderFilledEvent,
    SellOrderCompletedEvent,
    SellOrderCreatedEvent,
)
from hummingbot.logger import HummingbotLogger
from hummingbot.strategy.strategy_v2_base import StrategyV2Base
from hummingbot.strategy_v2.executors.executor_base import ExecutorBase
from hummingbot.strategy_v2.executors.grid_executor.data_types import GridExecutorConfig, GridLevel, GridLevelStates
from hummingbot.strategy_v2.models.base import RunnableStatus
from hummingbot.strategy_v2.models.executors import CloseType, TrackedOrder
from hummingbot.strategy_v2.utils.distributions import Distributions


class GridExecutor(ExecutorBase):
    _logger = None

    @classmethod
    def logger(cls) -> HummingbotLogger:
        if cls._logger is None:
            cls._logger = logging.getLogger(__name__)
        return cls._logger

    def __init__(self, strategy: StrategyV2Base, config: GridExecutorConfig,
                 update_interval: float = 1.0, max_retries: int = 10):
        """
        Initialize the PositionExecutor instance.

        :param strategy: The strategy to be used by the PositionExecutor.
        :param config: The configuration for the PositionExecutor, subclass of PositionExecutoConfig.
        :param update_interval: The interval at which the PositionExecutor should be updated, defaults to 1.0.
        :param max_retries: The maximum number of retries for the PositionExecutor, defaults to 5.
        """
        # The config validates itself on construction, see GridExecutorConfig.
        self.config: GridExecutorConfig = config
        super().__init__(strategy=strategy, config=config, connectors=[config.connector_name],
                         update_interval=update_interval, max_retries=max_retries)
        self.open_order_price_type = PriceType.BestBid if config.side == TradeType.BUY else PriceType.BestAsk
        self.close_order_price_type = PriceType.BestAsk if config.side == TradeType.BUY else PriceType.BestBid
        self.close_order_side = TradeType.BUY if config.side == TradeType.SELL else TradeType.SELL
        self.trading_rules = self.get_trading_rules(self.config.connector_name, self.config.trading_pair)
        # All state is initialized BEFORE grid generation so a failed construction still
        # leaves a fully-initialized, queryable executor (no half-init AttributeErrors).
        self.grid_levels = []
        self.levels_by_state = {state: [] for state in GridLevelStates}
        self._close_order: Optional[TrackedOrder] = None
        # Orders that have ended and no longer belong to a level (see _end_order). A fill can still be reported for one.
        self._ended_open_orders: List[TrackedOrder] = []
        self._ended_close_orders: List[TrackedOrder] = []
        # The orders of each completed round, the open order first, and what a round has not closed of its open order,
        # by the ID of that order. It is below zero if the round has closed more than it opened.
        self._completed_rounds: List[List[TrackedOrder]] = []
        self._round_rests: Dict[str, Tuple[TrackedOrder, Decimal]] = {}
        self._round_rests_quote = Decimal("0")
        self._open_round_rests_quote = Decimal("0")  # only those that are above zero
        self._filled_orders = []
        self._failed_orders = []
        self._canceled_orders = []

        self.step = Decimal("0")
        self.position_break_even_price = Decimal("0")
        self.position_size_base = Decimal("0")
        self.position_size_quote = Decimal("0")
        self.position_fees_quote = Decimal("0")
        self.position_pnl_quote = Decimal("0")
        self.position_pnl_pct = Decimal("0")
        self.open_liquidity_placed = Decimal("0")
        self.close_liquidity_placed = Decimal("0")
        self.realized_buy_size_quote = Decimal("0")
        self.realized_sell_size_quote = Decimal("0")
        self.realized_imbalance_quote = Decimal("0")
        self.realized_fees_quote = Decimal("0")
        self.realized_pnl_quote = Decimal("0")
        self.realized_pnl_pct = Decimal("0")
        self.max_open_creation_timestamp = 0
        self.max_close_creation_timestamp = 0
        # The value in quote of what each stored order was charged in the base asset, by order ID (see _record_of), and
        # what realized_buy_size_quote leaves out because of that.
        self._base_fees_quote: Dict[str, Decimal] = {}
        self._base_fees: Dict[str, Decimal] = {}
        self._realized_base_fees_quote = Decimal("0")
        # What the current position adds to the volume (see filled_amount_quote). It is never below zero, although the
        # size of the position is if more was closed than opened.
        self._position_volume_quote = Decimal("0")

        self._trailing_stop_trigger_pct: Optional[Decimal] = None
        self._barriers_suspended_warning_ts: float = 0.0

        # Grid levels are generated last: an empty/NaN order book during construction
        # (WS reconnect) must not raise out of __init__ into the orchestrator.
        try:
            self.grid_levels = self._generate_grid_levels()
        except Exception:
            self.logger().error(
                f"Executor {self.config.id} ({self.config.trading_pair}): failed to generate "
                f"grid levels (mid price unavailable?) — terminating as FAILED.", exc_info=True)
            self.close_type = CloseType.FAILED
            self.stop()

    def start(self):
        """
        A FAILED-at-construction executor must never register events or start its loop.
        """
        if self.is_closed:
            return
        super().start()

    def _warn_barriers_suspended(self, detail: str):
        now = self._strategy.current_timestamp
        if now - self._barriers_suspended_warning_ts >= 30.0:
            self._barriers_suspended_warning_ts = now
            self.logger().warning(
                f"Executor {self.config.id} ({self.config.trading_pair}): barriers suspended — "
                f"price unavailable ({detail}). Rate-limited to one warning per 30s.")

    @property
    def is_perpetual(self) -> bool:
        """
        Check if the exchange connector is perpetual.

        :return: True if the exchange connector is perpetual, False otherwise.
        """
        return self.is_perpetual_connector(self.config.connector_name)

    async def validate_sufficient_balance(self):
        try:
            mid_price = self.get_price(self.config.connector_name, self.config.trading_pair, PriceType.MidPrice)
        except Exception:
            mid_price = Decimal("NaN")
        if not mid_price.is_finite() or mid_price <= 0:
            # A raise here would escape on_start and kill the control loop, leaving the
            # executor RUNNING forever. Fail closed instead; the controller re-creates.
            self.close_type = CloseType.FAILED
            self.logger().error(
                f"Executor {self.config.id} ({self.config.trading_pair}): mid price unavailable "
                f"at startup — cannot validate balance, terminating as FAILED.")
            self.stop()
            return
        total_amount_base = self.config.total_amount_quote / mid_price
        if self.is_perpetual:
            order_candidate = PerpetualOrderCandidate(
                trading_pair=self.config.trading_pair,
                is_maker=self.config.triple_barrier_config.open_order_type.is_limit_type(),
                order_type=self.config.triple_barrier_config.open_order_type,
                order_side=self.config.side,
                amount=total_amount_base,
                price=mid_price,
                leverage=Decimal(self.config.leverage),
            )
        else:
            order_candidate = OrderCandidate(
                trading_pair=self.config.trading_pair,
                is_maker=self.config.triple_barrier_config.open_order_type.is_limit_type(),
                order_type=self.config.triple_barrier_config.open_order_type,
                order_side=self.config.side,
                amount=total_amount_base,
                price=mid_price,
            )
        adjusted_order_candidates = self.adjust_order_candidates(self.config.connector_name, [order_candidate])
        if adjusted_order_candidates[0].amount == Decimal("0"):
            self.close_type = CloseType.INSUFFICIENT_BALANCE
            self.logger().error("Not enough budget to open position.")
            self.stop()

    def _generate_grid_levels(self):
        grid_levels = []
        price = self.get_price(self.config.connector_name, self.config.trading_pair, PriceType.MidPrice)
        if not price.is_finite() or price <= 0:
            raise ValueError(f"Mid price unavailable for grid generation: {price}")
        # Get minimum notional and base amount increment from trading rules
        min_notional = max(
            self.config.min_order_amount_quote,
            self.trading_rules.min_notional_size
        )
        min_base_increment = self.trading_rules.min_base_amount_increment
        # Add safety margin to minimum notional to account for price movements and quantization
        min_notional_with_margin = min_notional * Decimal("1.05")  # 5% margin for safety
        # Calculate minimum base amount that satisfies both min_notional and quantization
        min_base_amount = max(
            min_notional_with_margin / price,  # Minimum from notional requirement
            min_base_increment * Decimal(str(math.ceil(float(min_notional) / float(min_base_increment * price))))
        )
        # Quantize the minimum base amount
        min_base_amount = Decimal(
            str(math.ceil(float(min_base_amount) / float(min_base_increment)))) * min_base_increment
        # Verify the quantized amount meets minimum notional
        min_quote_amount = min_base_amount * price
        # Calculate grid range and minimum step size
        grid_range = (self.config.end_price - self.config.start_price) / self.config.start_price
        min_step_size = max(
            self.config.min_spread_between_orders,
            self.trading_rules.min_price_increment / price
        )
        # Calculate maximum possible levels based on total amount
        max_possible_levels = int(self.config.total_amount_quote / min_quote_amount)
        if max_possible_levels == 0:
            # If we can't even create one level, create a single level with minimum amount
            n_levels = 1
            quote_amount_per_level = min_quote_amount
        else:
            # Calculate optimal number of levels
            max_levels_by_step = int(grid_range / min_step_size)
            n_levels = min(max_possible_levels, max_levels_by_step)
            # Calculate quote amount per level ensuring it meets minimum after quantization
            base_amount_per_level = max(
                min_base_amount,
                Decimal(str(math.floor(float(self.config.total_amount_quote / (price * n_levels)) /
                                       float(min_base_increment)))) * min_base_increment
            )
            quote_amount_per_level = base_amount_per_level * price
            # Adjust number of levels if total amount would be exceeded
            n_levels = min(n_levels, int(float(self.config.total_amount_quote) / float(quote_amount_per_level)))
        # Ensure we have at least one level
        n_levels = max(1, n_levels)
        # Generate price levels with even distribution
        if n_levels > 1:
            prices = Distributions.linear(n_levels, float(self.config.start_price), float(self.config.end_price))
            self.step = grid_range / (n_levels - 1)
        else:
            # For single level, use mid-point of range
            mid_price = (self.config.start_price + self.config.end_price) / 2
            prices = [mid_price]
            self.step = grid_range
        take_profit = max(self.step, self.config.triple_barrier_config.take_profit) if self.config.coerce_tp_to_step else self.config.triple_barrier_config.take_profit
        # Create grid levels
        for i, price in enumerate(prices):
            grid_levels.append(
                GridLevel(
                    id=f"L{i}",
                    price=price,
                    amount_quote=quote_amount_per_level,
                    take_profit=take_profit,
                    side=self.config.side,
                    open_order_type=self.config.triple_barrier_config.open_order_type,
                    take_profit_order_type=self.config.triple_barrier_config.take_profit_order_type,
                )
            )
        # Log grid creation details
        self.logger().info(
            f"Created {len(grid_levels)} grid levels with "
            f"amount per level: {quote_amount_per_level:.4f} {self.config.trading_pair.split('-')[1]} "
            f"(base amount: {(quote_amount_per_level / price):.8f} {self.config.trading_pair.split('-')[0]})"
        )
        return grid_levels

    @property
    def end_time(self) -> Optional[float]:
        """
        Calculate the end time of the position based on the time limit

        :return: The end time of the position.
        """
        if not self.config.triple_barrier_config.time_limit:
            return None
        return self.config.timestamp + self.config.triple_barrier_config.time_limit

    @property
    def is_expired(self) -> bool:
        """
        Check if the position is expired.

        :return: True if the position is expired, False otherwise.
        """
        return self.end_time and self.end_time <= self._strategy.current_timestamp

    @property
    def is_trading(self):
        """
        Check if the position is trading.

        :return: True if the position is trading, False otherwise.
        """
        return self.status == RunnableStatus.RUNNING and self.position_size_quote > Decimal("0")

    @property
    def is_active(self):
        """
        Returns whether the executor is open or trading.
        """
        return self._status in [RunnableStatus.RUNNING, RunnableStatus.NOT_STARTED, RunnableStatus.SHUTTING_DOWN]

    @property
    def _current_orders(self) -> List[TrackedOrder]:
        """The orders of the levels and the market close order, without the open orders that ended partly filled."""
        orders = []
        for level in self.grid_levels:
            if not level.open_order_ended:
                orders.append(level.active_open_order)
            orders.append(level.active_close_order)
        orders.append(self._close_order)
        return [order for order in orders if order]

    @property
    def _open_orders(self) -> List[TrackedOrder]:
        """Every order that opened a position, apart from those of the completed rounds."""
        return [level.active_open_order for level in self.grid_levels if level.active_open_order] + \
            self._ended_open_orders

    @property
    def _close_orders(self) -> List[TrackedOrder]:
        """Every order that closed a position, apart from those of the completed rounds."""
        orders = [order for level in self.grid_levels for order in [*level.ended_close_orders, level.active_close_order]]
        return [order for order in [*orders, *self._ended_close_orders, self._close_order] if order]

    @property
    def _orders_with_fills(self) -> List[TrackedOrder]:
        return [self._with_event_fills(order) for order in self._open_orders + self._close_orders]

    def evaluate_max_retries(self):
        """
        While the grid shuts down, control_shutdown_process applies the limit instead, once no order can fill any more.
        """
        if self._current_retries > self._max_retries and self.status != RunnableStatus.SHUTTING_DOWN \
                and not self.is_closed:
            self._end_at_retry_limit()

    def _end_order(self, tracked: TrackedOrder):
        """
        Nothing more of the order can fill, so another one can take its place. What it has filled stays: a part of an
        open order is the position of its level, and the next close order leaves out what this one has closed.
        """
        for level in self.grid_levels:
            if tracked is level.active_open_order:
                self.max_open_creation_timestamp = 0
                if self._filled_base(tracked) > Decimal("0"):
                    level.open_order_ended = True
                else:
                    level.reset_open_order()
                    self._ended_open_orders.append(tracked)
            elif tracked is level.active_close_order:
                self.max_close_creation_timestamp = 0
                level.ended_close_orders.append(tracked)
                level.reset_close_order()
        if tracked is self._close_order:
            self._ended_close_orders.append(tracked)
            self._close_order = None

    def _settle_orders(self):
        """
        Look up the orders whose creation event was missed, and deal with those that have ended although no event said
        so. The connector drops a lost order without one. An order that is lost, or whose state is unknown, is kept,
        and not replaced.
        """
        if self.is_closed or self._connector_order_tracker is None:
            return
        for tracked in self._current_orders:
            self._attach_order(tracked)
            if self._is_finished(tracked) and not self._is_order_filled(tracked):
                ended_ids = self._canceled_orders if tracked.order.is_cancelled else self._failed_orders
                ended_ids.append(tracked.order_id)
                self._end_order(tracked)
        self._warn_about_unknown_orders()

    async def control_task(self):
        """
        This method is responsible for controlling the task based on the status of the executor.

        :return: None
        """
        self._settle_orders()
        self.update_grid_levels()
        metrics_ok = self.update_metrics()
        if self.status == RunnableStatus.RUNNING:
            if not metrics_ok:
                # No trustworthy prices this tick: do not evaluate barriers (a NaN
                # comparison would silently disarm them) and do not place orders.
                return
            if self.control_triple_barrier():
                self.cancel_open_orders()
                self._status = RunnableStatus.SHUTTING_DOWN
                return
            open_orders_to_create = self.get_open_orders_to_create()
            close_orders_to_create = self.get_close_orders_to_create()
            open_order_ids_to_cancel = self.get_open_order_ids_to_cancel()
            close_order_ids_to_cancel = self.get_close_order_ids_to_cancel()
            for level in open_orders_to_create:
                self.adjust_and_place_open_order(level)
            for level in close_orders_to_create:
                self.adjust_and_place_close_order(level)
            for orders_id_to_cancel in open_order_ids_to_cancel + close_order_ids_to_cancel:
                # TODO: Implement batch order cancel
                self._strategy.cancel(
                    connector_name=self.config.connector_name,
                    trading_pair=self.config.trading_pair,
                    order_id=orders_id_to_cancel
                )
        elif self.status == RunnableStatus.SHUTTING_DOWN:
            await self.control_shutdown_process()

    def early_stop(self, keep_position: bool = False):
        """
        This method allows strategy to stop the executor early. A stop that arrives after the executor has ended changes
        nothing: its control loop is gone, so it would stay SHUTTING_DOWN.

        :return: None
        """
        if self.is_closed:
            return
        self.cancel_open_orders()
        self._status = RunnableStatus.SHUTTING_DOWN
        self.close_type = CloseType.POSITION_HOLD if keep_position else CloseType.EARLY_STOP

    def _collect_held_position_orders(self) -> List[Dict]:
        """
        Every order that executed anything, if a position is left. The profit, the volume and the fees of an executor
        that ends as a held position are only reported by that position, so the completed rounds are part of it.
        """
        held = super()._collect_held_position_orders()
        if not held and not self._round_rests:
            return held
        for tracked in self._orders_with_fills:
            self._note_base_fee(tracked)
        held_ids = {order.get("client_order_id") for order in held}
        return [order for order in self._filled_orders if order.get("client_order_id") not in held_ids] + held

    def update_grid_levels(self):
        self.levels_by_state = {state: [] for state in GridLevelStates}
        for level in self.grid_levels:
            level.update_state(self._is_order_filled)
            if level.state == GridLevelStates.COMPLETE or self._is_closed_by_ended_orders(level):
                self._complete_round(level)
            self.levels_by_state[level.state].append(level)

    def _is_closed_by_ended_orders(self, level: GridLevel) -> bool:
        """
        Whether the close orders of a level have closed all of it, or too much, although none of them was filled. That
        is so when one was cancelled because it was for too much (see _closes_too_much).
        """
        if level.state != GridLevelStates.OPEN_ORDER_FILLED or not level.ended_close_orders:
            return False
        _, rest = self._rest_of_round([level.active_open_order, *level.ended_close_orders])
        return rest <= Decimal("0")

    def _complete_round(self, level: GridLevel):
        """
        Store the orders of a level that has been closed, and make it available again. That waits for every fill of
        them. If more of the open order has filled since the close order was placed, the level needs another one.
        """
        close_order = level.active_close_order  # None if it was closed by orders that have ended
        if not (level.open_order_ended or self._has_every_fill(level.active_open_order)) \
                or (close_order and not self._has_every_fill(close_order)):
            return
        if close_order and self._is_rest_tradable(level):
            level.ended_close_orders.append(close_order)
            level.reset_close_order()
            return
        orders = [level.active_open_order, *level.ended_close_orders, *([close_order] if close_order else [])]
        self._completed_rounds.append(orders)
        self._store_filled_orders(orders)
        self._update_round_rest(orders)
        level.reset_level()

    def _update_round_rest(self, orders: List[TrackedOrder]):
        """
        What a completed round leaves open is a part of the position of the grid, and is closed or held with it. It
        can be too small for an order of its own, or a fill has been reported after the round was completed.
        """
        open_order, rest = self._rest_of_round(orders)
        if rest == Decimal("0"):
            self._round_rests.pop(open_order.order_id, None)
        else:
            self._round_rests[open_order.order_id] = (open_order, rest)

    def _rest_of_round(self, orders: List[TrackedOrder]) -> Tuple[TrackedOrder, Decimal]:
        """
        The open order of a round, and what the round has not closed of it: below zero if it has closed more, and zero
        if the difference is smaller than the quantity step.
        """
        open_order = self._with_event_fills(orders[0])
        opened = self._filled_base(open_order)
        rest = opened - sum((self._filled_base(order) for order in orders[1:]), Decimal("0"))
        rest -= self._fee_in_base(open_order)  # the exchange has kept that part, so the round can have closed too much
        return open_order, Decimal("0") if self._is_complete(opened, opened - abs(rest)) else rest

    def _open_rests(self) -> List[Tuple[TrackedOrder, Decimal]]:
        """
        What the rounds have left open, each with its open order. A level whose close order is filled counts as well
        while its round waits for fills that have not been reported (see _complete_round).
        """
        waiting = [self._rest_of_round([level.active_open_order, *level.ended_close_orders, level.active_close_order])
                   for level in self.levels_by_state[GridLevelStates.COMPLETE]]
        return [*self._round_rests.values(), *((order, rest) for order, rest in waiting if rest != Decimal("0"))]

    def _fee_in_base(self, tracked: TrackedOrder, in_quote: bool = False) -> Decimal:
        """
        What the exchange has kept of this open order, because it has charged its fee in the base asset itself. That
        part of the order is gone, and cannot be closed. It counts only if the configuration says so, and only for a
        grid that buys on a spot market: a sale has sold all of its amount, whatever its fee was charged in, and a
        perpetual market takes the fee from the collateral, so the position has every contract that was traded. A fee
        in another asset has taken nothing from the order, so it is left out and not converted.

        :param in_quote: Answer in the quote asset, at the price of each fill.
        """
        charged = Decimal("0")
        order = self._with_event_fills(tracked).order
        if order is None or not self.config.deduct_base_fees or self.config.side != TradeType.BUY or self.is_perpetual:
            return charged
        base = self.config.trading_pair.split("-")[0]
        # A percentage that is deducted from what a purchase returns is one of the base asset.
        returns_base = order.trade_type == TradeType.BUY
        for fill in order.order_fills.values():
            fee = sum((flat_fee.amount for flat_fee in fill.fee.flat_fees if flat_fee.token == base), Decimal("0"))
            if fill.fee.percent_token == base or (
                    returns_base and not fill.fee.percent_token and isinstance(fill.fee, DeductedFromReturnsTradeFee)):
                fee += fill.fee.percent * fill.fill_base_amount
            charged += fee * fill.fill_price if in_quote else fee
        return charged

    def _open_price(self, tracked: TrackedOrder) -> Decimal:
        """
        The average price of what this open order has added to the position: each fill at its own price, and a part
        whose fill has not been reported yet (see _filled_base) at the price of the order. What the exchange has kept
        of a fill (see _fee_in_base) is left out at the price of that fill, because it is one of the fees.
        """
        order = self._with_event_fills(tracked)
        filled, executed, kept = self._filled_base(order), order.executed_amount_base, self._fee_in_base(order)
        if (filled <= executed and kept == Decimal("0")) or filled <= kept:
            return order.average_executed_price
        cost = order.average_executed_price * executed - self._fee_in_base(order, in_quote=True)
        if filled > executed:
            cost += order.price * (filled - executed)
        return cost / (filled - kept)

    def _add_fill_to_completed_round(self, event: OrderFilledEvent):
        """A fill of an order of a completed round counts in the stored record of the order as well."""
        for orders in self._completed_rounds:
            tracked = next((order for order in orders if order.order_id == event.order_id), None)
            if tracked is None:
                continue
            if tracked is orders[0]:
                self._keep_event_fill(event, tracked, self.config.side, PositionAction.OPEN)
            else:
                self._keep_event_fill(event, tracked, self.close_order_side, PositionAction.CLOSE)
            if self._filled_base(tracked) == Decimal("0"):
                return
            index = next((index for index, order in enumerate(self._filled_orders)
                          if order.get("client_order_id") == event.order_id), len(self._filled_orders))
            self._filled_orders[index:index + 1] = [self._record_of(tracked)]
            self._update_round_rest(orders)
            return

    def _has_every_fill(self, tracked: TrackedOrder) -> bool:
        return tracked.order.completely_filled_event.is_set() or self._is_order_complete(tracked)

    def _store_filled_orders(self, orders: List[TrackedOrder]):
        self._filled_orders.extend(
            self._record_of(order) for order in orders if self._filled_base(order) > Decimal("0"))

    def _record_of(self, tracked: TrackedOrder) -> Dict:
        """What is stored of an order. The realized profit also needs what it was charged in the base asset."""
        self._note_base_fee(tracked)
        return self._order_json_safe(tracked)

    def _note_base_fee(self, tracked: TrackedOrder):
        self._base_fees[tracked.order_id] = self._fee_in_base(tracked)
        self._base_fees_quote[tracked.order_id] = self._fee_in_base(tracked, in_quote=True)

    def _as_held(self, record: Dict) -> Dict:
        """
        The record of an order for the position that takes it over. A fee in the base asset (see _fee_in_base) has made
        the position smaller: a purchase has added less for all that was paid, and a sale has taken more for all that it
        got. So that part of the fee is in the price, and is taken off the fee. The volume is what was traded.
        """
        kept = self._base_fees.get(record.get("client_order_id"), Decimal("0"))
        if kept <= Decimal("0"):
            return record
        change = -kept if record["trade_type"] == TradeType.BUY.name else kept
        record = {**record, "executed_amount_base": str(Decimal(str(record["executed_amount_base"])) + change)}
        kept_quote = self._base_fees_quote[record["client_order_id"]]
        for name in ("cumulative_fee_paid_quote", "known_fee_paid_quote"):
            if name in record:
                record[name] = float(Decimal(str(record[name])) - kept_quote)  # below zero if there was a rebate
        return record

    def _is_rest_tradable(self, level: GridLevel) -> bool:
        """Whether the exchange takes a close order for what is still open of a level whose open order has ended."""
        open_order = level.active_open_order
        rest = self._filled_base(open_order) - self._closed_base(level) - self._fee_in_base(open_order)
        return (rest > Decimal("0") and rest >= self.trading_rules.min_order_size
                and rest * level.price >= self.trading_rules.min_notional_size)

    def _closed_base(self, level: GridLevel) -> Decimal:
        """What the close orders of a level have closed."""
        orders = [*level.ended_close_orders, level.active_close_order]
        return sum((self._filled_base(order) for order in orders if order), Decimal("0"))

    def _base_to_close(self, level: GridLevel) -> Decimal:
        """What the next close order of a level is for, or what the live one should be for."""
        open_order = level.active_open_order
        closed = sum((self._filled_base(order) for order in level.ended_close_orders), Decimal("0"))
        return self._filled_base(open_order) - closed - self._fee_in_base(open_order)

    def _closes_too_much(self, level: GridLevel) -> bool:
        """
        Whether the live close order of a level is for more than the level has, by a quantity step or more. That is so
        if something was reported after it was placed: a fee that the exchange has taken from the open order, or a
        fill of an earlier close order. The order would close what does not belong to this level.
        """
        return not self._is_complete(level.active_close_order.order.amount, self._base_to_close(level))

    @property
    def _position_levels(self) -> List[GridLevel]:
        """The levels whose orders are in the current position. What a completed one has left is in _open_rests."""
        return self.levels_by_state[GridLevelStates.OPEN_ORDER_PLACED] + self.levels_by_state[
            GridLevelStates.OPEN_ORDER_FILLED] + self.levels_by_state[GridLevelStates.CLOSE_ORDER_PLACED]

    def _position_orders(self) -> Tuple[List[TrackedOrder], List[TrackedOrder]]:
        """
        The orders that opened the current position, and those that closed a part of it, each with what it has filled.
        That is in the account while the order is still live, so it counts then as well.
        """
        levels = self._position_levels
        opened = [level.active_open_order for level in levels if level.active_open_order] + self._ended_open_orders
        closed = [order for level in levels for order in [*level.ended_close_orders, level.active_close_order] if order]
        closed += self._ended_close_orders + ([self._close_order] if self._close_order else [])
        return ([self._with_event_fills(order) for order in opened if self._filled_base(order) > Decimal("0")],
                [self._with_event_fills(order) for order in closed if self._filled_base(order) > Decimal("0")])

    def _position_amounts(self) -> Tuple[Decimal, Decimal]:
        """
        How much the current position has opened, without a fee that was paid from it, and how much is closed. What the
        rounds have left open, or have closed too much, is a part of it.
        """
        opened, closed = self._position_orders()
        opened_base = sum((self._filled_base(order) - self._fee_in_base(order) for order in opened), Decimal("0"))
        closed_base = sum((self._filled_base(order) for order in closed), Decimal("0"))
        for _, rest in self._open_rests():
            if rest > Decimal("0"):
                opened_base += rest
            else:
                closed_base -= rest
        return opened_base, closed_base

    def _position_parts(self) -> List[Tuple[Decimal, Decimal, Decimal, Decimal]]:
        """
        Everything that opened a part of the current position: its price, what it has filled, what its own level or
        round has not closed of that, and the share of its fees that belongs to this rest. The rest is below zero if
        more was closed than opened. The fees of a completed round are realized, also if a part of it is still open.
        The market order that closes the position closes a bit of every part, so it is not subtracted here.
        """
        orders = [(level.active_open_order, self._closed_base(level)) for level in self._position_levels
                  if level.active_open_order]
        orders += [(order, Decimal("0")) for order in self._ended_open_orders]
        parts = []
        for order, closed in orders:
            filled = self._filled_base(order)
            if filled <= Decimal("0"):
                continue
            opened = filled - self._fee_in_base(order)
            rest = opened - closed
            fees = self._known_fees_quote([self._with_event_fills(order)]) * rest / opened \
                if rest > Decimal("0") else Decimal("0")
            parts.append((self._open_price(order), filled, rest, fees))
        parts += [(self._open_price(order), abs(rest), rest, Decimal("0")) for order, rest in self._open_rests()]
        return parts

    async def control_shutdown_process(self):
        """
        Control the shutdown process of the executor. It waits until no order can fill any more, and closes what is
        open then. What stays open ends as a held position: because that was asked for, because the retries are used
        up, or because the exchange does not take an order for it. FAILED means that nothing is left.
        """
        self.close_timestamp = self._strategy.current_timestamp
        if self._has_unfinished_orders:
            self.cancel_open_orders()
            await self._sleep(5.0)
            return
        opened, closed = self._position_amounts()
        if self._is_complete(opened, closed) and self._is_complete(closed, opened):
            if self.close_type == CloseType.POSITION_HOLD:
                self.close_type = CloseType.EARLY_STOP
            self._store_filled_orders(self._open_orders + self._close_orders)
            for level in self.grid_levels:
                level.reset_level()
            self._ended_open_orders = []
            self._ended_close_orders = []
            self._round_rests = {}
            self._close_order = None
            self._reset_position_metrics()  # there may be no price now to update them with
            self.update_realized_pnl_metrics()
            self.levels_by_state = {}
            self.stop()
        elif self.close_type == CloseType.POSITION_HOLD:
            self._hold_position()
        elif self._current_retries > self._max_retries:
            self.close_type = CloseType.FAILED
            self.logger().error(
                f"Executor {self.config.id} ({self.config.trading_pair}): max retries ({self._max_retries}) exceeded "
                f"while closing. Holding what has filled. The position may remain open on the exchange.")
            self._hold_position()
        elif opened - closed < self.trading_rules.min_order_size:
            self.logger().warning(
                f"Executor {self.config.id} ({self.config.trading_pair}): opened {opened} and closed {closed}. The "
                f"exchange takes no close order for the difference, so it is held.")
            self._hold_position()
        else:
            await self.control_close_order()
            self._current_retries += 1
        await self._sleep(5.0)

    def _hold_position(self):
        self._stop_and_hold_fills()
        self.levels_by_state = {}

    async def control_close_order(self):
        """
        This method is responsible for placing the next close order. It is only called when nothing more of the earlier
        orders can fill, so a close order that is still here has filled without closing the whole position.
        """
        if self._close_order:
            self._end_order(self._close_order)
        self.place_close_order_and_cancel_open_orders(close_type=self.close_type)

    def adjust_and_place_open_order(self, level: GridLevel):
        """
        This method is responsible for adjusting the open order and placing it.

        :param level: The level to adjust and place the open order.
        :return: None
        """
        order_candidate = self._get_open_order_candidate(level)
        self.adjust_order_candidates(self.config.connector_name, [order_candidate])
        if order_candidate.amount > 0:
            order_id = self.place_order(
                connector_name=self.config.connector_name,
                trading_pair=self.config.trading_pair,
                order_type=self.config.triple_barrier_config.open_order_type,
                amount=order_candidate.amount,
                price=order_candidate.price,
                side=order_candidate.order_side,
                position_action=PositionAction.OPEN,
            )
            level.active_open_order = TrackedOrder(order_id=order_id)
            self.max_open_creation_timestamp = self._strategy.current_timestamp
            self.logger().debug(f"Executor ID: {self.config.id} - Placing open order {order_id}")

    def adjust_and_place_close_order(self, level: GridLevel):
        order_candidate = self._get_close_order_candidate(level)
        self.adjust_order_candidates(self.config.connector_name, [order_candidate])
        if order_candidate.amount > 0:
            order_id = self.place_order(
                connector_name=self.config.connector_name,
                trading_pair=self.config.trading_pair,
                order_type=self.config.triple_barrier_config.take_profit_order_type,
                amount=order_candidate.amount,
                price=order_candidate.price,
                side=order_candidate.order_side,
                position_action=PositionAction.CLOSE,
            )
            level.active_close_order = TrackedOrder(order_id=order_id)
            self.logger().debug(f"Executor ID: {self.config.id} - Placing close order {order_id}")

    def get_take_profit_price(self, level: GridLevel):
        return level.price * (1 + level.take_profit) if self.config.side == TradeType.BUY else level.price * (1 - level.take_profit)

    def _get_open_order_candidate(self, level: GridLevel):
        if ((level.side == TradeType.BUY and level.price >= self.current_open_quote) or
                (level.side == TradeType.SELL and level.price <= self.current_open_quote)):
            entry_price = self.current_open_quote * (1 - self.config.safe_extra_spread) if level.side == TradeType.BUY else self.current_open_quote * (1 + self.config.safe_extra_spread)
        else:
            entry_price = level.price
        if self.is_perpetual:
            return PerpetualOrderCandidate(
                trading_pair=self.config.trading_pair,
                is_maker=self.config.triple_barrier_config.open_order_type.is_limit_type(),
                order_type=self.config.triple_barrier_config.open_order_type,
                order_side=self.config.side,
                amount=level.amount_quote / self.mid_price,
                price=entry_price,
                leverage=Decimal(self.config.leverage)
            )
        return OrderCandidate(
            trading_pair=self.config.trading_pair,
            is_maker=self.config.triple_barrier_config.open_order_type.is_limit_type(),
            order_type=self.config.triple_barrier_config.open_order_type,
            order_side=self.config.side,
            amount=level.amount_quote / self.mid_price,
            price=entry_price
        )

    def _get_close_order_candidate(self, level: GridLevel):
        take_profit_price = self.get_take_profit_price(level)
        if ((level.side == TradeType.BUY and take_profit_price <= self.current_close_quote) or
                (level.side == TradeType.SELL and take_profit_price >= self.current_close_quote)):
            take_profit_price = self.current_close_quote * (
                1 + self.config.safe_extra_spread) if level.side == TradeType.BUY else self.current_close_quote * (
                1 - self.config.safe_extra_spread)
        amount = self._base_to_close(level)
        if self.is_perpetual:
            return PerpetualOrderCandidate(
                trading_pair=self.config.trading_pair,
                is_maker=self.config.triple_barrier_config.take_profit_order_type.is_limit_type(),
                order_type=self.config.triple_barrier_config.take_profit_order_type,
                order_side=self.close_order_side,
                amount=amount,
                price=take_profit_price,
                leverage=Decimal(self.config.leverage)
            )
        return OrderCandidate(
            trading_pair=self.config.trading_pair,
            is_maker=self.config.triple_barrier_config.take_profit_order_type.is_limit_type(),
            order_type=self.config.triple_barrier_config.take_profit_order_type,
            order_side=self.close_order_side,
            amount=amount,
            price=take_profit_price
        )

    def update_metrics(self) -> bool:
        """
        Refresh price-derived metrics. Returns False when any fetched price is
        non-finite/non-positive (empty book during a reconnect) — the previous metric
        values are kept and the caller must skip barrier evaluation for this tick
        instead of letting NaN comparisons silently disarm the stop-loss.
        """
        try:
            mid_price = self.get_price(self.config.connector_name, self.config.trading_pair, PriceType.MidPrice)
            current_open_quote = self.get_price(self.config.connector_name, self.config.trading_pair,
                                                price_type=self.open_order_price_type)
            current_close_quote = self.get_price(self.config.connector_name, self.config.trading_pair,
                                                 price_type=self.close_order_price_type)
        except Exception as e:
            self._warn_barriers_suspended(f"price fetch failed: {e}")
            return False
        if any(not price.is_finite() or price <= 0
               for price in (mid_price, current_open_quote, current_close_quote)):
            self._warn_barriers_suspended(
                f"mid={mid_price} open_quote={current_open_quote} close_quote={current_close_quote}")
            return False
        self.mid_price = mid_price
        self.current_open_quote = current_open_quote
        self.current_close_quote = current_close_quote
        self.update_position_metrics()
        self.update_realized_pnl_metrics()
        return True

    def get_open_orders_to_create(self):
        """
        This method is responsible for controlling the open orders. Will check for each grid level if the order if there
        is an open order. If not, it will place a new orders from the proposed grid levels based on the current price,
        max open orders, max orders per batch, activation bounds and order frequency.
        """
        n_open_orders = len(
            [level.active_open_order for level in self.levels_by_state[GridLevelStates.OPEN_ORDER_PLACED]])
        if (self.max_open_creation_timestamp > self._strategy.current_timestamp - self.config.order_frequency or
                n_open_orders >= self.config.max_open_orders):
            return []
        levels_allowed = self._filter_levels_by_activation_bounds()
        sorted_levels_by_proximity = self._sort_levels_by_proximity(levels_allowed)
        return sorted_levels_by_proximity[:self.config.max_orders_per_batch]

    def get_close_orders_to_create(self):
        """
        This method is responsible for controlling the take profit. It will check if the net pnl percentage is greater
        than the take profit percentage and place the close order.

        :return: None
        """
        close_orders_proposal = []
        open_orders_filled = self.levels_by_state[GridLevelStates.OPEN_ORDER_FILLED]
        for level in open_orders_filled:
            if (level.open_order_ended or level.ended_close_orders) and not self._is_rest_tradable(level):
                continue  # it is closed together with the grid
            if self.config.activation_bounds:
                tp_to_mid = abs(self.get_take_profit_price(level) - self.mid_price) / self.mid_price
                if tp_to_mid < self.config.activation_bounds:
                    close_orders_proposal.append(level)
            else:
                close_orders_proposal.append(level)
        return close_orders_proposal

    def get_open_order_ids_to_cancel(self):
        if self.config.activation_bounds:
            open_orders_to_cancel = []
            open_orders_placed = [level.active_open_order for level in
                                  self.levels_by_state[GridLevelStates.OPEN_ORDER_PLACED]]
            for order in open_orders_placed:
                price = order.price
                if price and order.is_open:
                    distance_pct = abs(price - self.mid_price) / self.mid_price
                    if distance_pct > self.config.activation_bounds:
                        open_orders_to_cancel.append(order.order_id)
                        self.logger().debug(f"Executor ID: {self.config.id} - Canceling open order {order.order_id}")
            return open_orders_to_cancel
        return []

    def get_close_order_ids_to_cancel(self):
        """
        This method is responsible for controlling the close orders. It will check if the take profit is greater than the
        current price and cancel the close order. An order that is for more than its level has is cancelled as well. The
        level keeps it until it has ended, and only then gets another one for what is left (see _end_order).

        :return: The IDs of the close orders to cancel.
        """
        close_orders_to_cancel = []
        for level in self.levels_by_state[GridLevelStates.CLOSE_ORDER_PLACED]:
            order = level.active_close_order
            if not order.is_open:
                continue
            is_too_far = bool(self.config.activation_bounds and order.price) and (
                abs(order.price - self.mid_price) / self.mid_price > self.config.activation_bounds)
            if is_too_far or self._closes_too_much(level):
                close_orders_to_cancel.append(order.order_id)
        return close_orders_to_cancel

    def _filter_levels_by_activation_bounds(self):
        not_active_levels = self.levels_by_state[GridLevelStates.NOT_ACTIVE]
        if self.config.activation_bounds:
            if self.config.side == TradeType.BUY:
                activation_bounds_price = self.mid_price * (1 - self.config.activation_bounds)
                return [level for level in not_active_levels if level.price >= activation_bounds_price]
            else:
                activation_bounds_price = self.mid_price * (1 + self.config.activation_bounds)
                return [level for level in not_active_levels if level.price <= activation_bounds_price]
        return not_active_levels

    def _sort_levels_by_proximity(self, levels: List[GridLevel]):
        return sorted(levels, key=lambda level: abs(level.price - self.mid_price))

    def control_triple_barrier(self):
        """
        This method is responsible for controlling the barriers. It controls the stop loss, take profit, time limit and
        trailing stop.

        :return: None
        """
        if self.stop_loss_condition():
            self.close_type = CloseType.STOP_LOSS
            return True
        elif self.limit_price_condition():
            self.close_type = CloseType.POSITION_HOLD if self.config.keep_position else CloseType.STOP_LOSS
            return True
        elif self.is_expired:
            self.close_type = CloseType.TIME_LIMIT
            return True
        elif self.trailing_stop_condition():
            self.close_type = CloseType.TRAILING_STOP
            return True
        elif self.take_profit_condition():
            self.close_type = CloseType.TAKE_PROFIT
            return True
        return False

    def take_profit_condition(self):
        """
        Take profit will be when the mid price is above the end price of the grid and there are no active executors.
        """
        if self.mid_price > self.config.end_price if self.config.side == TradeType.BUY else self.mid_price < self.config.start_price:
            return True
        return False

    def stop_loss_condition(self):
        """
        This method is responsible for controlling the stop loss. If the net pnl percentage is less than the stop loss
        percentage, it places the close order and cancels the open orders.

        :return: None
        """
        if self.config.triple_barrier_config.stop_loss:
            if not self.position_pnl_pct.is_finite():
                self._warn_barriers_suspended(f"position_pnl_pct={self.position_pnl_pct}")
                return False
            return self.position_pnl_pct <= -self.config.triple_barrier_config.stop_loss
        return False

    def limit_price_condition(self):
        """
        This method is responsible for controlling the limit price. If the current price is greater than the limit price,
        it places the close order and cancels the open orders.

        :return: None
        """
        if self.config.limit_price:
            if self.config.side == TradeType.BUY:
                return self.mid_price <= self.config.limit_price
            else:
                return self.mid_price >= self.config.limit_price
        return False

    def trailing_stop_condition(self):
        if self.config.triple_barrier_config.trailing_stop:
            net_pnl_pct = self.position_pnl_pct
            if not self._trailing_stop_trigger_pct:
                if net_pnl_pct > self.config.triple_barrier_config.trailing_stop.activation_price:
                    self._trailing_stop_trigger_pct = net_pnl_pct - self.config.triple_barrier_config.trailing_stop.trailing_delta
            else:
                if net_pnl_pct < self._trailing_stop_trigger_pct:
                    return True
                if net_pnl_pct - self.config.triple_barrier_config.trailing_stop.trailing_delta > self._trailing_stop_trigger_pct:
                    self._trailing_stop_trigger_pct = net_pnl_pct - self.config.triple_barrier_config.trailing_stop.trailing_delta
        return False

    def place_close_order_and_cancel_open_orders(self, close_type: CloseType, price: Decimal = Decimal("NaN")):
        """
        This method is responsible for placing the close order and canceling the open orders. If the difference between
        the open filled amount and the close filled amount is greater than the minimum order size, it places the close
        order. It also cancels the open orders.

        :param close_type: The type of the close order.
        :param price: The price to be used in the close order.
        :return: None
        """
        self.cancel_open_orders()
        opened, closed = self._position_amounts()
        if opened - closed >= self.trading_rules.min_order_size:
            order_id = self.place_order(
                connector_name=self.config.connector_name,
                trading_pair=self.config.trading_pair,
                order_type=OrderType.MARKET,
                amount=opened - closed,
                price=price,
                side=self.close_order_side,
                position_action=PositionAction.CLOSE,
            )
            self._close_order = TrackedOrder(order_id=order_id)
            self.logger().debug(f"Executor ID: {self.config.id} - Placing close order {order_id}")
        self.close_type = close_type
        self._status = RunnableStatus.SHUTTING_DOWN

    def cancel_open_orders(self):
        """
        This method is responsible for canceling the open orders of the levels. The connector goes on cancelling an
        order that it has lost by itself, and cannot cancel one that it has not reported as created yet.

        :return: None
        """
        for order in self._current_orders:
            # TODO: Implement cancel batch orders
            if order is not self._close_order and order.is_open:
                self._strategy.cancel(
                    connector_name=self.config.connector_name,
                    trading_pair=self.config.trading_pair,
                    order_id=order.order_id
                )
                self.logger().debug("Removing open order")
                self.logger().debug(f"Executor ID: {self.config.id} - Canceling open order {order.order_id}")

    def get_custom_info(self) -> Dict:
        held_position_value = abs(sum([
            Decimal(order["executed_amount_quote"]) * (1 if order["trade_type"] == TradeType.BUY.name else -1)
            for order in self._held_position_orders
        ]))

        # Grid visualization data (shared structure with backtesting simulator)
        grid_level_prices = [float(level.price) for level in self.grid_levels]
        tp_prices = []
        for level in self.grid_levels:
            tp = float(level.take_profit)
            price = float(level.price)
            if self.config.side == TradeType.BUY:
                tp_prices.append(price * (1 + tp))
            else:
                tp_prices.append(price * (1 - tp))

        return {
            "side": self.config.side,
            "levels_by_state": {key.name: len(value) for key, value in self.levels_by_state.items()},
            "filled_orders": self._filled_orders,
            "held_position_orders": [self._as_held(order) for order in self._held_position_orders],
            "held_position_value": held_position_value,
            "failed_orders": self._failed_orders,
            "canceled_orders": self._canceled_orders,
            "realized_buy_size_quote": self.realized_buy_size_quote,
            "realized_sell_size_quote": self.realized_sell_size_quote,
            "realized_imbalance_quote": self.realized_imbalance_quote,
            "realized_fees_quote": self.realized_fees_quote,
            "realized_pnl_quote": self.realized_pnl_quote,
            "realized_pnl_pct": self.realized_pnl_pct,
            "position_size_quote": self.position_size_quote,
            "position_fees_quote": self.position_fees_quote,
            "current_position_average_price": self.position_break_even_price,
            "position_pnl_quote": self.position_pnl_quote,
            "open_liquidity_placed": self.open_liquidity_placed,
            "close_liquidity_placed": self.close_liquidity_placed,
            # Shared grid viz fields (same keys as backtesting simulator)
            "grid_level_prices": grid_level_prices,
            "grid_tp_prices": tp_prices,
            "grid_side": self.config.side.name,
            "grid_limit_price": float(self.config.limit_price) if self.config.limit_price else None,
            "fill_events": self._filled_orders,
        }

    async def on_start(self):
        """
        This method is responsible for starting the executor and validating if the position is expired. The base method
        validates if there is enough balance to place the open order.

        :return: None
        """
        await super().on_start()
        self.update_metrics()
        if self.control_triple_barrier():
            self.logger().error(f"Grid is already expired by {self.close_type}.")

            self._status = RunnableStatus.SHUTTING_DOWN

    def update_tracked_orders_with_order_id(self, order_id: str):
        """
        This method is responsible for updating the tracked orders with the information from the InFlightOrder, using
        the order_id as a reference.

        :param order_id: The order_id to be used as a reference.
        :return: None
        """
        self.update_grid_levels()
        in_flight_order = self.get_in_flight_order(self.config.connector_name, order_id)
        if in_flight_order:
            for level in self.grid_levels:
                if level.active_open_order and level.active_open_order.order_id == order_id:
                    level.active_open_order.order = in_flight_order
                if level.active_close_order and level.active_close_order.order_id == order_id:
                    level.active_close_order.order = in_flight_order
            if self._close_order and self._close_order.order_id == order_id:
                self._close_order.order = in_flight_order

    def process_order_created_event(self, _, market, event: Union[BuyOrderCreatedEvent, SellOrderCreatedEvent]):
        """
        This method is responsible for processing the order created event. Here we will update the TrackedOrder with the
        order_id.
        """
        self.update_tracked_orders_with_order_id(event.order_id)

    def process_order_filled_event(self, _, market, event: OrderFilledEvent):
        """
        This method is responsible for processing the order filled event. The order can have the fill already, or only
        the event reports it, also for an order that has ended.
        """
        self.update_tracked_orders_with_order_id(event.order_id)
        for orders, side, position_action in ((self._open_orders, self.config.side, PositionAction.OPEN),
                                              (self._close_orders, self.close_order_side, PositionAction.CLOSE)):
            tracked = next((order for order in orders if order.order_id == event.order_id), None)
            self._keep_event_fill(event, tracked, side, position_action)
        self._convert_new_fees(event.order_id)
        self._add_fill_to_completed_round(event)

    def process_order_completed_event(self, _, market, event: Union[BuyOrderCompletedEvent, SellOrderCompletedEvent]):
        """
        This method is responsible for processing the order completed event. Here we will check if the id is one of the
        tracked orders and update the state
        """
        self.update_tracked_orders_with_order_id(event.order_id)

    def process_order_canceled_event(self, _, market: ConnectorBase, event: OrderCancelledEvent):
        """
        This method is responsible for processing the order canceled event
        """
        tracked = next((order for order in self._current_orders if order.order_id == event.order_id), None)
        if tracked is None:
            return
        self._attach_order(tracked, is_last_chance=True)  # with the fills it had, if its creation event was missed
        if not self._is_order_filled(tracked):
            self._canceled_orders.append(event.order_id)
            self._end_order(tracked)

    def process_order_failed_event(self, _, market, event: MarketOrderFailureEvent):
        """
        This method is responsible for processing the order failed event. Here we will add the InFlightOrder to the
        failed orders list. An order the connector has only lost sight of has not failed: it can still fill, so it is
        kept and not replaced until the connector drops it (see _settle_orders).
        """
        tracked = next((order for order in self._current_orders if order.order_id == event.order_id), None)
        if tracked is None:
            return
        self._attach_order(tracked, is_last_chance=True)
        if not self._is_order_filled(tracked) and not self._is_lost(event.order_id):
            self._failed_orders.append(event.order_id)
            self._end_order(tracked)

    def update_position_metrics(self):
        """
        Calculate the unrealized pnl in quote asset

        :return: The unrealized pnl in quote asset.
        """
        opened, _ = self._position_orders()
        parts = self._position_parts()
        side_multiplier = 1 if self.config.side == TradeType.BUY else -1
        if not parts:
            self._reset_position_metrics()
        else:
            # The barriers judge what is still to be closed, at the price that it has cost. What a level has closed
            # already has no weight in that, and neither has a round that has closed too much. If the rounds have only
            # closed too much, the size of the position is below zero.
            held = [(price, rest) for price, _, rest, _ in parts if rest > Decimal("0")]
            weights = held or [(price, filled) for price, filled, _, _ in parts]
            weights_quote = sum(price * base for price, base in weights)
            self.position_break_even_price = weights_quote / sum(base for _, base in weights)
            opened_base, closed_base = self._position_amounts()
            self.position_size_base = opened_base - closed_base
            self.position_size_quote = self.position_size_base * self.position_break_even_price
            # A round that has closed too much counts here at its own price, because the realized profit has it at that
            # price too (see update_realized_pnl_metrics). What the market close order has closed leaves at the average.
            market_closed = sum(rest for _, _, rest, _ in parts) - self.position_size_base
            market_closed_quote = market_closed * self.position_break_even_price
            cost_quote = sum(price * rest for price, _, rest, _ in parts) - market_closed_quote
            # The volume has no sign. What was closed too much takes nothing from it, neither by a level or a round nor
            # by the market close order. What the exchange has kept is not in the position, but it was traded.
            self._position_volume_quote = max(
                sum((price * rest for price, rest in held), Decimal("0")) - market_closed_quote, Decimal("0"))
            self._position_volume_quote += sum(
                (self._fee_in_base(order, in_quote=True) for order in opened), Decimal("0"))
            self.position_fees_quote = self._known_fees_quote(opened)
            price_pnl_pct = side_multiplier * (
                (self.mid_price - self.position_break_even_price) / self.position_break_even_price)
            self.position_pnl_quote = side_multiplier * (
                self.position_size_base * self.mid_price - cost_quote) - self.position_fees_quote
            # Only the fees of what is left count here. Those of all that was opened could reach the stop loss alone.
            self.position_pnl_pct = price_pnl_pct - sum(
                fees for _, _, _, fees in parts) / weights_quote if self.position_size_quote > 0 else Decimal("0")
            self.close_liquidity_placed = sum([level.amount_quote for level in self.levels_by_state[GridLevelStates.CLOSE_ORDER_PLACED] if level.active_close_order and level.active_close_order.executed_amount_base == Decimal("0")])
        if len(self.levels_by_state[GridLevelStates.OPEN_ORDER_PLACED]) > 0:
            self.open_liquidity_placed = sum([level.amount_quote for level in self.levels_by_state[GridLevelStates.OPEN_ORDER_PLACED] if level.active_open_order and level.active_open_order.executed_amount_base == Decimal("0")])
        else:
            self.open_liquidity_placed = Decimal("0")

    def _reset_position_metrics(self):
        """There is no open position."""
        self.position_size_base = Decimal("0")
        self.position_size_quote = Decimal("0")
        self._position_volume_quote = Decimal("0")
        self.position_fees_quote = Decimal("0")
        self.position_pnl_quote = Decimal("0")
        self.position_pnl_pct = Decimal("0")
        self.close_liquidity_placed = Decimal("0")

    @staticmethod
    def _known_fee_quote(order: Dict) -> Decimal:
        """The fee of a stored order, or the known part of it if the whole of it is not available."""
        return Decimal(str(order.get("cumulative_fee_paid_quote", order.get("known_fee_paid_quote", 0))))

    def update_realized_pnl_metrics(self):
        """
        Calculate the realized pnl in quote asset, excluding held positions. The stored orders have the cost of what a
        completed round has left open. That is not realized yet, and is in the size of the position too.
        """
        rests_quote = [self._open_price(order) * rest for order, rest in self._round_rests.values()]
        self._round_rests_quote = sum(rests_quote, Decimal("0"))
        self._open_round_rests_quote = sum((rest for rest in rests_quote if rest > Decimal("0")), Decimal("0"))
        if len(self._filled_orders) == 0:
            self._reset_metrics()
            return
        # Calculate metrics only for fully closed trades (not held positions)
        regular_filled_orders = [order for order in self._filled_orders
                                 if order not in self._held_position_orders]
        if len(regular_filled_orders) == 0:
            self._reset_metrics()
            return
        self.realized_buy_size_quote = sum([
            Decimal(order["executed_amount_quote"])
            for order in regular_filled_orders if order["trade_type"] == TradeType.BUY.name
        ])
        # What the exchange has kept of an open order was not sold. It is a part of the fees below, and of the volume.
        self._realized_base_fees_quote = sum([
            self._base_fees_quote.get(order["client_order_id"], Decimal("0"))
            for order in regular_filled_orders if order["trade_type"] == TradeType.BUY.name
        ], Decimal("0"))
        self.realized_buy_size_quote -= self._realized_base_fees_quote
        self.realized_sell_size_quote = sum([
            Decimal(order["executed_amount_quote"])
            for order in regular_filled_orders if order["trade_type"] == TradeType.SELL.name
        ])
        self.realized_imbalance_quote = self.realized_buy_size_quote - self.realized_sell_size_quote
        self.realized_fees_quote = sum([
            self._known_fee_quote(order)
            for order in regular_filled_orders
        ])
        self.realized_pnl_quote = (
            self.realized_sell_size_quote -
            self.realized_buy_size_quote -
            self.realized_fees_quote +
            (self._round_rests_quote if self.config.side == TradeType.BUY else -self._round_rests_quote)
        )
        self.realized_pnl_pct = (
            self.realized_pnl_quote / self.realized_buy_size_quote
            if self.realized_buy_size_quote > 0 else Decimal("0")
        )

    def _reset_metrics(self):
        """Helper method to reset all PnL metrics"""
        self.realized_buy_size_quote = Decimal("0")
        self._realized_base_fees_quote = Decimal("0")
        self.realized_sell_size_quote = Decimal("0")
        self.realized_imbalance_quote = Decimal("0")
        self.realized_fees_quote = Decimal("0")
        self.realized_pnl_quote = Decimal("0")
        self.realized_pnl_pct = Decimal("0")

    def get_net_pnl_quote(self) -> Decimal:
        """
        Calculate the net pnl in quote asset

        :return: The net pnl in quote asset.
        """
        return self.position_pnl_quote + self.realized_pnl_quote if self.close_type != CloseType.POSITION_HOLD else self.realized_pnl_quote

    def get_cum_fees_quote(self) -> Decimal:
        """
        Calculate the cumulative fees in quote asset. For a held position they are the ones it reports.

        :return: The cumulative fees in quote asset.
        """
        if self._held_position_orders:
            return sum((self._known_fee_quote(order) for order in self._held_position_orders), Decimal("0"))
        return self.position_fees_quote + self.realized_fees_quote

    @property
    def filled_amount_quote(self) -> Decimal:
        """
        Calculate the total amount in quote asset. For a held position it is the volume it reports. What a completed
        round has left open is in the volume of the position and in that of the round, so one of them leaves it out.

        :return: The total amount in quote asset.
        """
        if self._held_position_orders:
            return sum((Decimal(str(order["executed_amount_quote"])) for order in self._held_position_orders),
                       Decimal("0"))
        matched_volume = self.realized_buy_size_quote + self._realized_base_fees_quote + self.realized_sell_size_quote
        return self._position_volume_quote - self._open_round_rests_quote + matched_volume

    def get_net_pnl_pct(self) -> Decimal:
        """
        Calculate the net pnl percentage

        :return: The net pnl percentage.
        """
        return self.get_net_pnl_quote() / self.filled_amount_quote if self.filled_amount_quote > 0 else Decimal("0")

    async def _sleep(self, delay: float):
        """
        This method is responsible for sleeping the executor for a specific time.

        :param delay: The time to sleep.
        :return: None
        """
        await asyncio.sleep(delay)
