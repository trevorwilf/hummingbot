import asyncio
import logging
from decimal import Decimal
from typing import Dict, List, Optional, Tuple, Union

from hummingbot.connector.connector_base import ConnectorBase
from hummingbot.core.data_type.common import PositionAction, PriceType, TradeType
from hummingbot.core.data_type.order_candidate import OrderCandidate, PerpetualOrderCandidate
from hummingbot.core.event.events import (
    BuyOrderCompletedEvent,
    BuyOrderCreatedEvent,
    MarketOrderFailureEvent,
    OrderFilledEvent,
    SellOrderCompletedEvent,
    SellOrderCreatedEvent,
)
from hummingbot.logger import HummingbotLogger
from hummingbot.strategy.strategy_v2_base import StrategyV2Base
from hummingbot.strategy_v2.executors.executor_base import ExecutorBase
from hummingbot.strategy_v2.executors.twap_executor.data_types import TWAPExecutorConfig
from hummingbot.strategy_v2.models.base import RunnableStatus
from hummingbot.strategy_v2.models.executors import CloseType, TrackedOrder


class TWAPExecutor(ExecutorBase):
    _logger = None

    @classmethod
    def logger(cls) -> HummingbotLogger:
        if cls._logger is None:
            cls._logger = logging.getLogger(__name__)
        return cls._logger

    def __init__(self, strategy: StrategyV2Base, config: TWAPExecutorConfig, update_interval: float = 1.0,
                 max_retries: int = 15):
        super().__init__(strategy=strategy, connectors=[config.connector_name], config=config,
                         update_interval=update_interval, max_retries=max_retries)
        self.config = config
        if self.config.is_maker:
            self.logger().warning("Maker mode is in beta. Please use with caution.")
        self._start_timestamp = self._strategy.current_timestamp
        self._order_plan: Dict[float, Optional[TrackedOrder]] = self.create_order_plan()
        self._failed_orders = []
        self._refreshed_orders = []
        self._is_budget_spent = False  # nothing of the total amount is left that could be placed in this turn
        self._refresh_requests: Dict[str, float] = {}  # when the cancel of an order was asked for last, by order ID
        self._submitted: Dict[str, Tuple[Decimal, Decimal]] = {}  # amount and price of the orders, by order ID
        # order_amount_quote is in QUOTE units: compare against min_notional_size
        # directly, and against min_order_size (BASE units) through a price — mirroring
        # DCAExecutor.is_any_amount_lower_than_min_order_size.
        trading_rules = self.get_trading_rules(config.connector_name, config.trading_pair)
        below_min_notional = (trading_rules.min_notional_size > 0
                              and self.config.order_amount_quote < trading_rules.min_notional_size)
        below_min_order_size = False
        try:
            price = self.get_price(config.connector_name, config.trading_pair, PriceType.MidPrice)
            if price.is_finite() and price > 0:
                below_min_order_size = self.config.order_amount_quote / price < trading_rules.min_order_size
        except Exception:
            # No price at construction: the base-size check happens again per slice in
            # create_order via the amount gate.
            pass
        if below_min_notional or below_min_order_size:
            self.close_execution_by(CloseType.FAILED)
            self.logger().error(
                "Please increase the total amount or the interval between orders. The slice amount "
                f"{self.config.order_amount_quote} (quote) violates the exchange minimums "
                f"(min_notional_size={trading_rules.min_notional_size}, "
                f"min_order_size={trading_rules.min_order_size} base).")

    def create_order_plan(self):
        order_plan = {}
        for i in range(self.config.number_of_orders):
            timestamp = self._start_timestamp + i * self.config.order_interval
            order_plan[timestamp] = None  # Initialized with None, to be replaced with a TrackedOrder
        return order_plan

    def close_execution_by(self, close_type):
        self.close_type = close_type
        self.close_timestamp = self._strategy.current_timestamp
        self.stop()

    async def validate_sufficient_balance(self):
        mid_price = self.get_price(self.config.connector_name, self.config.trading_pair, PriceType.MidPrice)
        total_amount_base = self.config.total_amount_quote / mid_price
        if self.is_perpetual_connector(self.config.connector_name):
            order_candidate = PerpetualOrderCandidate(
                trading_pair=self.config.trading_pair,
                is_maker=self.config.is_maker,
                order_type=self.config.order_type,
                order_side=self.config.side,
                amount=total_amount_base,
                price=mid_price,
                leverage=Decimal(self.config.leverage),
            )
        else:
            order_candidate = OrderCandidate(
                trading_pair=self.config.trading_pair,
                is_maker=self.config.is_maker,
                order_type=self.config.order_type,
                order_side=self.config.side,
                amount=total_amount_base,
                price=mid_price,
            )
        adjusted_order_candidates = self.adjust_order_candidates(self.config.connector_name, [order_candidate])
        if adjusted_order_candidates[0].amount == Decimal("0"):
            self.close_type = CloseType.INSUFFICIENT_BALANCE
            self.logger().error("Not enough budget to open position.")
            self.stop()

    @property
    def _current_orders(self) -> List[TrackedOrder]:
        """The orders of the plan, and those that were cancelled to be placed again."""
        return [order for order in self._order_plan.values() if order] + self._refreshed_orders

    @property
    def _orders_with_fills(self) -> List[TrackedOrder]:
        return [self._with_event_fills(order) for order in self._current_orders + self._failed_orders]

    def _settle_orders(self):
        """
        Look up the orders whose creation event was missed, and the lost orders that the connector has dropped, which
        it does without an event. An order that is lost, or whose state is unknown, is kept, and not replaced.
        """
        if self.is_closed or self._connector_order_tracker is None:
            return
        for tracked in self._current_orders:
            self._attach_order(tracked)
            if self._is_finished(tracked) and not tracked.order.is_cancelled and not self._is_order_filled(tracked) \
                    and tracked not in self._refreshed_orders:
                self._end_failed_order(tracked)
        self._warn_about_unknown_orders()

    async def control_task(self):
        self._settle_orders()
        self.evaluate_max_retries()  # before another order is placed
        if self.status == RunnableStatus.RUNNING:
            self._is_budget_spent = False
            self._free_refreshed_slots()
            self.evaluate_create_order()
            self.evaluate_refresh_orders()
            if self._is_budget_spent and not self._has_unfinished_orders:
                # Orders at a better price than the plan's, or what a cancelled order had filled, have used it up
                self._status = RunnableStatus.SHUTTING_DOWN
            else:
                self.evaluate_all_orders_completed()
        elif self.status == RunnableStatus.SHUTTING_DOWN:
            await self.evaluate_all_orders_closed()

    def evaluate_create_order(self):
        for timestamp, tracked_order in self._order_plan.items():
            if self._strategy.current_timestamp >= timestamp and tracked_order is None:
                self.create_order(timestamp)

    def evaluate_refresh_orders(self):
        """
        Cancel the orders that rest for too long. Such an order can still fill until the exchange confirms the cancel,
        so it keeps its slot, and the next one is not placed before that (see _free_refreshed_slots).
        """
        if self.config.is_maker:
            for tracked_order in self._order_plan.values():
                if self.refresh_order_condition(tracked_order):
                    self._strategy.cancel(self.config.connector_name, self.config.trading_pair, tracked_order.order_id)
                    self._refresh_requests[tracked_order.order_id] = self._strategy.current_timestamp

    def _free_refreshed_slots(self):
        """Nothing more of an order that was cancelled here can fill. Its slot is free for one for what is left."""
        for timestamp, tracked_order in self._order_plan.items():
            if tracked_order and tracked_order.order_id in self._refresh_requests \
                    and self._is_finished(tracked_order) and not self._is_order_filled(tracked_order):
                self._refreshed_orders.append(tracked_order)
                self._order_plan[timestamp] = None

    def refresh_order_condition(self, tracked_order: TrackedOrder):
        """A cancel that has got no answer is asked for again after the same time."""
        if self.config.order_resubmission_time:
            return tracked_order and tracked_order.order and tracked_order.order.is_open \
                and not tracked_order.order.is_pending_cancel_confirmation \
                and self._refresh_requests.get(tracked_order.order_id, tracked_order.order.creation_timestamp) \
                < self._strategy.current_timestamp - self.config.order_resubmission_time
        else:
            return False

    def _reserved_quote(self, tracked: TrackedOrder) -> Decimal:
        """
        What no other order may trade again of this one, in the quote asset. A submitted order counts with its full
        amount until the connector has said how it ended, also before the connector has confirmed it. After that only
        what it has filled counts. A part that is not filled, or whose fill is not reported, has the price of the order.
        """
        order = self._with_event_fills(tracked)
        executed = order.executed_amount_base
        reserved = order.average_executed_price * executed if executed > Decimal("0") else Decimal("0")
        if tracked.order is None:
            amount, price = self._submitted.get(tracked.order_id, (Decimal("0"), Decimal("0")))
        else:
            amount, price = tracked.order.amount, tracked.order.price
        rest = (self._filled_base(tracked) if self._is_finished(tracked) else amount) - executed
        return reserved + rest * price if rest > Decimal("0") else reserved

    def evaluate_max_retries(self):
        """
        While the executor shuts down it places no more orders, and evaluate_all_orders_closed waits for those it has.
        """
        if self._current_retries > self._max_retries and self.status != RunnableStatus.SHUTTING_DOWN \
                and not self.is_closed:
            self._end_at_retry_limit()

    def create_order(self, timestamp):
        price = self.get_price(self.config.connector_name, self.config.trading_pair, PriceType.MidPrice)
        if not price.is_finite() or price <= 0:
            self.logger().warning(
                f"Executor {self.config.id} ({self.config.trading_pair}): mid price unavailable "
                f"({price}) — skipping this TWAP slice, will retry next tick.")
            return
        orders_amount_quote_left = self.config.total_amount_quote - sum(
            [self._reserved_quote(order) for order in self._current_orders + self._failed_orders])
        number_or_orders_left = self.config.number_of_orders - len([order for order in self._order_plan.values() if order])
        if self.config.is_maker:
            order_price = price * (1 + self.config.limit_order_buffer) if self.config.side == TradeType.SELL else price * (1 - self.config.limit_order_buffer)
        else:
            order_price = price
        target = self.config.total_amount_quote / order_price
        self._is_budget_spent = self._is_complete(target, target - orders_amount_quote_left / order_price)
        if self._is_budget_spent:  # see control_task
            self._repeat_warning(
                f"Executor {self.config.id} ({self.config.trading_pair}): what is left of the total amount, "
                f"{orders_amount_quote_left}, is not placeable. The plan ends if no order gives back a part of it.")
            return
        amount = (orders_amount_quote_left / number_or_orders_left) / order_price
        if not amount.is_finite() or amount <= 0:
            self.logger().warning(
                f"Executor {self.config.id} ({self.config.trading_pair}): computed slice amount "
                f"{amount} is not placeable — skipping this TWAP slice.")
            return
        order_id = self.place_order(
            connector_name=self.config.connector_name,
            trading_pair=self.config.trading_pair,
            order_type=self.config.order_type,
            side=self.config.side,
            amount=amount,
            price=order_price,
            position_action=PositionAction.OPEN
        )
        self._order_plan[timestamp] = TrackedOrder(order_id=order_id)
        self._submitted[order_id] = (amount, order_price)

    def process_order_created_event(self,
                                    event_tag: int,
                                    market: ConnectorBase,
                                    event: Union[BuyOrderCreatedEvent, SellOrderCreatedEvent]):
        """
        This method is responsible for processing the order created event. Here we will add the InFlightOrder to the
        active orders list.
        """
        self.update_tracked_orders_with_order_id(event.order_id)

    def process_order_failed_event(self,
                                   event_tag: int,
                                   market: ConnectorBase,
                                   event: MarketOrderFailureEvent):
        """
        This method is responsible for processing the order failed event. Here we will check if the order id is one of
        the order plan and if it is we will move the order to the failed collection and retry with a new order. An
        order the connector has only lost sight of has not failed: it can still fill, so it is kept and not replaced
        until the connector drops it (see _settle_orders). One that has filled up to a rest below the quantity step
        keeps its slot, because no order can be placed for that rest.
        """
        all_orders = self._order_plan.values()
        active_order = next((order for order in all_orders if order and order.order_id == event.order_id), None)
        if active_order:
            self._attach_order(active_order, is_last_chance=True)
            if not self._is_lost(event.order_id) and not self._is_order_filled(active_order):
                self._end_failed_order(active_order)

    def _end_failed_order(self, tracked: TrackedOrder):
        """Nothing more of the order can fill. What it has filled still counts, so the next order is for the rest."""
        self._failed_orders.append(tracked)
        self._submitted.pop(tracked.order_id, None)  # it has ended, also if the connector's order was never seen
        # Reset ONLY the failed slot for a retry — every other scheduled/placed/
        # filled slot (and its fill accounting) must be preserved.
        self._order_plan = {timestamp: (None if order is tracked else order)
                            for timestamp, order in self._order_plan.items()}
        self._current_retries += 1

    def process_order_filled_event(self,
                                   event_tag: int,
                                   market: ConnectorBase,
                                   event: OrderFilledEvent):
        """
        This method is responsible for processing the order filled event. The order can have the fill already, or only
        the event reports it, also for an order that has failed or was cancelled.
        """
        tracked = next((order for order in self._current_orders + self._failed_orders
                        if order.order_id == event.order_id), None)
        self._keep_event_fill(event, tracked, self.config.side, PositionAction.OPEN)
        self._convert_new_fees(event.order_id)

    def update_tracked_orders_with_order_id(self, order_id: str):
        all_orders = self._order_plan.values()
        active_order = next((order for order in all_orders if order and order.order_id == order_id), None)
        if active_order:
            in_flight_order = self.get_in_flight_order(self.config.connector_name, order_id)
            if in_flight_order:
                active_order.order = in_flight_order

    def process_order_completed_event(self,
                                      event_tag: int,
                                      market: ConnectorBase,
                                      event: Union[BuyOrderCompletedEvent, SellOrderCompletedEvent]):
        """
        This method is responsible for processing the order completed event. Here we will check if the order id is one
        of the order plan and if it is we will check if the rest of the orders are completed and if they are we will
        pass the executor to SHUTTING_DOWN state.
        """
        active_order = next((order for order in self._order_plan.values()
                             if order and order.order_id == event.order_id), None)
        if active_order and self._is_order_filled(active_order):
            self.evaluate_all_orders_completed()

    def evaluate_all_orders_completed(self):
        if self.evaluate_all_orders_created():
            # An order that was just placed has no in-flight order yet, and is not filled.
            if all([self._is_order_filled(order) for order in self._order_plan.values()]):
                self._status = RunnableStatus.SHUTTING_DOWN

    def evaluate_all_orders_created(self):
        return all([order for order in self._order_plan.values()])

    async def evaluate_all_orders_closed(self):
        """
        End once no order can fill any more. What has filled is held if that was asked for, or if the retries were used
        up: FAILED means that nothing has filled.
        """
        if self._has_unfinished_orders:
            self.cancel_open_orders()
            await asyncio.sleep(5)
        elif self.close_type in (CloseType.POSITION_HOLD, CloseType.FAILED):
            if self.close_type == CloseType.POSITION_HOLD:
                self.close_type = CloseType.EARLY_STOP
            self._stop_and_hold_fills()
        else:
            self.close_execution_by(CloseType.COMPLETED)
            self._status = RunnableStatus.TERMINATED

    def cancel_open_orders(self):
        for order in self._current_orders:
            if order.is_open:
                self._strategy.cancel(self.config.connector_name, self.config.trading_pair, order.order_id)

    def early_stop(self, keep_position: bool = False):
        """A stop that arrives after the executor has ended changes nothing: its control loop is gone."""
        if self.is_closed:
            return
        self.close_type = CloseType.POSITION_HOLD if keep_position else CloseType.EARLY_STOP
        self.close_timestamp = self._strategy.current_timestamp
        self.cancel_open_orders()
        self._status = RunnableStatus.SHUTTING_DOWN
        self.logger().info("Executor stopped early.")

    @property
    def filled_amount_quote(self) -> Decimal:
        return self.get_total_executed_amount_quote()

    @property
    def trade_pnl_pct(self) -> Decimal:
        """
        Calculate the trade pnl (Pure pnl without fees)

        :return: The trade pnl percentage.
        """
        mid_price = self.get_price(self.config.connector_name, self.config.trading_pair, PriceType.MidPrice)
        average_executed_price = self.get_average_executed_price()
        if average_executed_price != Decimal("0"):
            if self.config.side == TradeType.BUY:
                return (mid_price - average_executed_price) / average_executed_price
            else:
                return (average_executed_price - mid_price) / average_executed_price
        else:
            return Decimal("0")

    @property
    def trade_pnl_quote(self) -> Decimal:
        """
        This method is responsible for calculating the trade pnl in quote asset
        """
        return self.trade_pnl_pct * self.get_total_executed_amount_quote()

    def get_cum_fees_quote(self) -> Decimal:
        """
        This method is responsible for calculating the cumulative fees in quote asset
        """
        return self._known_fees_quote(self._orders_with_fills)

    def get_net_pnl_quote(self) -> Decimal:
        """
        This method is responsible for calculating the net pnl in quote asset
        """
        return self.trade_pnl_quote - self.cum_fees_quote

    def get_net_pnl_pct(self) -> Decimal:
        """
        This method is responsible for calculating the net pnl percentage
        """
        total_executed_quote = self.get_total_executed_amount_quote()
        return self.net_pnl_quote / total_executed_quote if total_executed_quote > Decimal("0") else Decimal("0")

    def get_average_executed_price(self) -> Decimal:
        """
        Get the weighted average executed price of the orders.
        """
        total_executed_amount = self.get_total_executed_amount()
        if total_executed_amount == Decimal("0"):
            return Decimal("0")
        return sum([order.average_executed_price * order.executed_amount_base
                    for order in self._orders_with_fills]) / total_executed_amount

    def get_total_executed_amount(self) -> Decimal:
        """
        Get the total executed amount of the orders.
        """
        return sum([order.executed_amount_base for order in self._orders_with_fills])

    def get_total_executed_amount_quote(self) -> Decimal:
        """
        Get the total executed amount of the orders in quote asset.
        """
        return self.get_total_executed_amount() * self.get_average_executed_price()

    def get_custom_info(self) -> Dict:
        return {
            "side": self.config.side,
            "current_position_average_price": self.get_average_executed_price(),
            "filled_amount_base": self.get_total_executed_amount(),
            "filled_amount_quote": self.get_total_executed_amount_quote(),
            "current_retries": self._current_retries,
            "max_retries": self._max_retries,
            "order_ids": [order.order_id for order in self._order_plan.values() if order],
            "held_position_orders": self._held_position_orders,
        }
