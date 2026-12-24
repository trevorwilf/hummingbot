import asyncio
import logging
from decimal import Decimal
from typing import Dict, List, Optional, Set, Tuple, Union

from hummingbot.connector.connector_base import ConnectorBase
from hummingbot.core.data_type.common import OrderType, PositionAction, PositionMode, PriceType, TradeType
from hummingbot.core.data_type.in_flight_order import OrderState
from hummingbot.core.data_type.order_candidate import OrderCandidate, PerpetualOrderCandidate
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
from hummingbot.logger.structured_event_logger import get_structured_logger
from hummingbot.strategy.strategy_v2_base import StrategyV2Base
from hummingbot.strategy_v2.executors.executor_base import ExecutorBase
from hummingbot.strategy_v2.executors.position_executor.data_types import PositionExecutorConfig
from hummingbot.strategy_v2.models.base import RunnableStatus
from hummingbot.strategy_v2.models.executors import CloseType, TrackedOrder


class PositionExecutor(ExecutorBase):
    _logger = None

    # Terminal (non-retriable) failure patterns — deterministic rejections that will never succeed on retry
    _TERMINAL_ERROR_PATTERNS = (
        # Local validation rejects
        "lower than minimum notional size",
        "lower than minimum order size",
        "is not in the list of supported order types",
        # Exchange-side deterministic rejects
        "insufficient funds",
        "insufficient balance",
        "not enough balance",
        "oversold",
        "account has insufficient",
        "bad nonce",
        "nonce error",
        "duplicate clientorderid",
        "duplicate order",
        # Auth / permission failures
        "api key",
        "invalid signature",
        "permission denied",
        # NonKYC specific
        "20001",
        # MEXC specific
        "30005",
    )

    @classmethod
    def logger(cls) -> HummingbotLogger:
        if cls._logger is None:
            cls._logger = logging.getLogger(__name__)
        return cls._logger

    def __init__(self, strategy: StrategyV2Base, config: PositionExecutorConfig,
                 update_interval: float = 1.0, max_retries: int = 10):
        """
        Initialize the PositionExecutor instance.

        :param strategy: The strategy to be used by the PositionExecutor.
        :param config: The configuration for the PositionExecutor, subclass of PositionExecutoConfig.
        :param update_interval: The interval at which the PositionExecutor should be updated, defaults to 1.0.
        :param max_retries: The maximum number of retries for the PositionExecutor, defaults to 5.
        """
        # The config validates itself on construction, see PositionExecutorConfig.
        super().__init__(strategy=strategy, config=config, connectors=[config.connector_name],
                         update_interval=update_interval, max_retries=max_retries)
        if not config.entry_price:
            open_order_price_type = PriceType.BestBid if config.side == TradeType.BUY else PriceType.BestAsk
            config.entry_price = self.get_price(config.connector_name, config.trading_pair,
                                                price_type=open_order_price_type)
        self.config: PositionExecutorConfig = config
        self.trading_rules = self.get_trading_rules(self.config.connector_name, self.config.trading_pair)

        # Order tracking
        self._open_order: Optional[TrackedOrder] = None
        self._close_order: Optional[TrackedOrder] = None
        self._take_profit_limit_order: Optional[TrackedOrder] = None
        # Entries that ended without a fill, and close or take profit orders that ended, with or without.
        self._failed_orders: List[TrackedOrder] = []
        self._ended_close_orders: List[TrackedOrder] = []
        # Orders that have completed or ended (see _end_order). An entry stays the current one if a part has filled.
        self._ended_order_ids: Set[str] = set()
        # Close orders whose amount need not be the whole position (see _note_provisional_close and
        # open_and_close_volume_match).
        self._provisional_close_ids: Set[str] = set()
        # Orders the connector reported while they were lost. It drops them without an event, so this
        # outlives their place among its lost orders.
        self._lost_order_ids: Set[str] = set()
        # Orders with a completion event, unless they were only almost filled (see process_order_completed_event).
        # An order that the connector no longer finds does not show it itself.
        self._completed_order_ids: Set[str] = set()
        # The amount and the price each order asked for, by order ID. The executor may never get the connector's order.
        self._requested: Dict[str, Tuple[Decimal, Decimal]] = {}
        self._trailing_stop_trigger_pct: Optional[Decimal] = None

        self._total_executed_amount_backup: Decimal = Decimal("0")
        self._terminal_failure_reason: Optional[str] = None
        self._terminal_failure_reported: bool = False
        self._pending_close_after_cancel: bool = False
        self._pending_close_price: Decimal = Decimal("NaN")
        self._pending_close_timestamp: Optional[float] = None
        self._partial_barrier_logged: bool = False

    @property
    def is_perpetual(self) -> bool:
        """
        Check if the exchange connector is perpetual.

        :return: True if the exchange connector is perpetual, False otherwise.
        """
        return self.is_perpetual_connector(self.config.connector_name)

    @property
    def is_trading(self):
        """
        Check if the position is trading.

        :return: True if the position is trading, False otherwise.
        """
        return self.status == RunnableStatus.RUNNING and self.open_filled_amount > Decimal("0")

    @property
    def _current_orders(self) -> List[TrackedOrder]:
        """The entry, the close order and the take profit order, which can be the close order as well."""
        orders = [self._open_order, self._close_order]
        if self._take_profit_limit_order is not self._close_order:
            orders.append(self._take_profit_limit_order)
        return [order for order in orders if order]

    @property
    def _entry_orders(self) -> List[TrackedOrder]:
        """The current entry, and any earlier one that was reported to have filled after it had ended."""
        orders = [self._open_order] if self._open_order else []
        orders.extend(order for order in self._failed_orders if self._has_filled(order))
        return [self._with_event_fills(order) for order in orders]

    @property
    def _close_orders(self) -> List[TrackedOrder]:
        """Every order that was placed to close the position, each once."""
        orders = [*self._ended_close_orders, self._close_order, self._take_profit_limit_order]
        return [self._with_event_fills(order) for order in {order.order_id: order for order in orders if order}.values()]

    @property
    def _orders_with_fills(self) -> List[TrackedOrder]:
        return self._entry_orders + self._close_orders

    @staticmethod
    def _average_price(parts: List[Tuple[Decimal, Decimal]]) -> Optional[Decimal]:
        """The average price of these parts, each an amount and its price, or None if all the amounts are zero."""
        parts = [(amount, price) for amount, price in parts if amount > Decimal("0")]
        if len(parts) < 2:
            return parts[0][1] if parts else None
        return sum(amount * price for amount, price in parts) / sum(amount for amount, _ in parts)

    def _average_executed_price(self, orders: List[TrackedOrder]) -> Optional[Decimal]:
        """The average price of all that the orders executed, or None if they executed nothing."""
        return self._average_price([(order.executed_amount_base, order.average_executed_price) for order in orders])

    @property
    def _average_closed_price(self) -> Optional[Decimal]:
        """
        The average price of all that has been closed, or None if nothing has. An order the exchange calls filled counts
        in full. Until its first trade arrives, its price is the one it asked for (see TrackedOrder).
        """
        return self._average_price([
            (self._closed_amount(order), order.average_executed_price or Decimal("NaN"))
            for order in self._close_orders])

    @property
    def open_filled_amount(self) -> Decimal:
        """
        Get the filled amount of the entry.

        :return: The filled amount of the open order if it exists, otherwise 0.
        """
        entries = self._entry_orders
        if not entries:
            return Decimal("0")
        base_asset = self.config.trading_pair.split("-")[0]
        open_filled_amount = sum(
            entry.executed_amount_base - (entry.cum_fees_base if entry.fee_asset == base_asset else Decimal("0"))
            for entry in entries)
        return self.connectors[self.config.connector_name].quantize_order_amount(
            trading_pair=self.config.trading_pair,
            amount=open_filled_amount)

    @property
    def amount_to_close(self) -> Decimal:
        """
        Get the amount to close the position. What a filled close order has closed without all of its fills having
        arrived is not part of it: the exchange says that it is closed, so another order would close it twice.

        :return: The amount to close the position.
        """
        return self.open_filled_amount - sum((self._closed_amount(order) for order in self._close_orders), Decimal("0"))

    def _closed_amount(self, tracked: TrackedOrder) -> Decimal:
        """What a close or take profit order has closed: its fills, or all of it if the exchange calls it filled."""
        if self._is_reported_filled(tracked):
            return max(tracked.order.amount, tracked.executed_amount_base)
        return tracked.executed_amount_base

    def _is_reported_filled(self, tracked: TrackedOrder) -> bool:
        """
        Whether the exchange calls the order filled, also while fills of it are missing. It does not count for an order
        the connector had lost (see _settle_dropped_orders).
        """
        return (tracked.order is not None
                and tracked.order_id not in self._lost_order_ids
                and (tracked.order.current_state in (OrderState.FILLED, OrderState.COMPLETED)
                     or tracked.order_id in self._completed_order_ids))

    def _has_filled(self, tracked: TrackedOrder) -> bool:
        """Whether anything of the order has filled, also if only the exchange says so and the fills are missing."""
        return self._executed_base(tracked) > Decimal("0") or self._is_reported_filled(tracked)

    @property
    def open_filled_amount_quote(self) -> Decimal:
        """
        Get the filled amount of the open order in quote currency.

        :return: The filled amount of the open order in quote currency.
        """
        return self.open_filled_amount * self.entry_price

    @property
    def amount_to_close_quote(self) -> Decimal:
        """
        Get the quote value of the amount eligible for close orders,
        using the current market price for accurate min-notional checks.
        """
        price = self.current_market_price
        if price is None or not price.is_finite() or price <= Decimal("0"):
            price = self.entry_price
        return self.amount_to_close * price

    @property
    def order_role(self) -> str:
        """Describe the executor's role for logging/observability."""
        if self.close_type == CloseType.TAKE_PROFIT:
            return "tp_exit"
        elif self.close_type == CloseType.STOP_LOSS:
            return "sl_exit"
        elif self.close_type == CloseType.TIME_LIMIT:
            return "time_limit_exit"
        elif self.close_type == CloseType.TRAILING_STOP:
            return "trailing_exit"
        elif self._status == RunnableStatus.SHUTTING_DOWN:
            return "closing"
        else:
            return "entry"

    @property
    def close_filled_amount(self) -> Decimal:
        """
        Get what the close and take profit orders have filled, including those that ended before they were complete.

        :return: The filled amount of the close orders.
        """
        return sum((order.executed_amount_base for order in self._close_orders), Decimal("0"))

    @property
    def close_filled_amount_quote(self) -> Decimal:
        """
        Get the filled amount of the close orders in quote currency.

        :return: The filled amount of the close orders in quote currency.
        """
        average_price = self._average_executed_price(self._close_orders)
        return self.close_filled_amount * average_price if average_price is not None else Decimal("0")

    def _is_position_closed(self) -> bool:
        """Whether the close orders have closed the whole position, apart from what is too small to trade."""
        open_filled_amount = self.open_filled_amount
        closed_amount = open_filled_amount - self.amount_to_close
        return closed_amount > Decimal("0") and self._is_complete(open_filled_amount, closed_amount)

    @property
    def filled_amount(self) -> Decimal:
        """
        Get the filled amount of the position.
        """
        return self.open_filled_amount + self.close_filled_amount

    @property
    def filled_amount_quote(self) -> Decimal:
        """
        Get the filled amount of the position in quote currency.
        """
        return self.open_filled_amount_quote + self.close_filled_amount_quote if self.close_type != CloseType.POSITION_HOLD else Decimal("0")

    @property
    def is_expired(self) -> bool:
        """
        Check if the position is expired.

        :return: True if the position is expired, False otherwise.
        """
        return self.end_time and self.end_time <= self._strategy.current_timestamp

    @property
    def current_market_price(self) -> Decimal:
        """
        This method is responsible for getting the current market price to be used as a reference for control barriers.

        :return: The current market price.
        """
        price_type = PriceType.BestBid if self.config.side == TradeType.BUY else PriceType.BestAsk
        return self.get_price(self.config.connector_name, self.config.trading_pair, price_type=price_type)

    @property
    def entry_price(self) -> Decimal:
        """
        This method is responsible for getting the entry price. Once the entry has filled, also in part, it returns the
        average executed price. The price of a maker entry follows the market until then, and a stop loss that is
        measured from a price that follows the market never triggers.
        If the entry price is set in the configuration, it returns the entry price from the configuration.
        Otherwise, it returns the best ask price for buy orders and the best bid price for sell orders.

        :return: The entry price.
        """
        average_price = self._average_executed_price(self._entry_orders)
        if average_price is not None:
            return average_price
        elif self._open_order and self._open_order.is_done:
            return self._open_order.average_executed_price
        elif self.config.triple_barrier_config.open_order_type == OrderType.LIMIT_MAKER:
            if self.config.side == TradeType.BUY:
                best_bid = self.get_price(self.config.connector_name, self.config.trading_pair, PriceType.BestBid)
                return min(self.config.entry_price, best_bid)
            else:
                best_ask = self.get_price(self.config.connector_name, self.config.trading_pair, PriceType.BestAsk)
                return max(self.config.entry_price, best_ask)
        else:
            return self.config.entry_price

    @property
    def close_price(self) -> Decimal:
        """
        This method is responsible for getting the close price. If the close order is done, it returns the average
        price of all that closed the position. Otherwise, it returns the current market price. Once the executor has
        ended, what it closed does not follow the market any more, also if its entry gets another fill after that.

        :return: The close price.
        """
        is_close_order_done = bool(self._close_order and self._close_order.is_done)
        if is_close_order_done or self.is_closed or self._is_position_closed():
            average_price = self._average_closed_price
            if average_price is not None:
                return average_price
            if is_close_order_done:
                return self._close_order.average_executed_price
        return self.current_market_price

    @property
    def close_order_side(self):
        return TradeType.BUY if self.config.side == TradeType.SELL else TradeType.SELL

    @property
    def close_position_action(self) -> PositionAction:
        """
        Position action used for the close orders (take profit / stop loss / time limit).

        In ONEWAY position mode the account holds a single netted position, so tagging the close as
        ``PositionAction.CLOSE`` — which Binance and Hyperliquid translate into a reduce-only order — is both
        unnecessary and harmful: opposite-side level executors net against the shared position and their
        genuine reducing / round-trip orders get rejected ("reduce-only would increase position" / "ReduceOnly
        Order is rejected.", issues #8269 and #8283). OKX and Gate.io already treat ONEWAY as a plain netting
        account; we mirror that here by sending the close as a normal order (``PositionAction.OPEN`` carries no
        reduce-only flag) so buys and sells net freely. HEDGE mode keeps ``PositionAction.CLOSE`` because long
        and short positions are tracked separately and the close must target the right side.
        """
        if self.is_perpetual:
            connector = self.connectors[self.config.connector_name]
            if connector.position_mode == PositionMode.ONEWAY:
                return PositionAction.OPEN
        return PositionAction.CLOSE

    @property
    def trade_pnl_pct(self) -> Decimal:
        """
        Calculate the trade pnl (Pure pnl without fees)

        :return: The trade pnl percentage.
        """
        if self.open_filled_amount != Decimal("0") and self.close_type not in [CloseType.FAILED, CloseType.POSITION_HOLD]:
            if self.is_closed and self._average_closed_price is None:
                # The entry was reported to have filled after the end. Nothing has closed it, so there is no profit.
                return Decimal("0")
            entry = self.entry_price
            close = self.close_price
            if not (self._is_valid_price(entry) and close.is_finite()):
                return Decimal("0")
            if self.config.side == TradeType.BUY:
                return (close - entry) / entry
            else:
                return (entry - close) / entry
        else:
            return Decimal("0")

    @property
    def trade_pnl_quote(self) -> Decimal:
        """
        Calculate the trade pnl in quote asset

        :return: The trade pnl in quote asset.
        """
        return self.trade_pnl_pct * self.open_filled_amount * self.entry_price

    def get_net_pnl_quote(self) -> Decimal:
        """
        Calculate the net pnl in quote asset

        :return: The net pnl in quote asset.
        """
        return self.trade_pnl_quote - self.cum_fees_quote

    def get_cum_fees_quote(self) -> Decimal:
        """
        Calculate the cumulative fees in quote asset

        :return: The cumulative fees in quote asset.
        """
        return sum((order.cum_fees_quote for order in self._orders_with_fills), Decimal("0"))

    def get_net_pnl_pct(self) -> Decimal:
        """
        Calculate the net pnl percentage

        :return: The net pnl percentage.
        """
        if self.open_filled_amount_quote != Decimal("0"):
            net_quote = self.net_pnl_quote
            if not net_quote.is_finite():
                return Decimal("0")
            return net_quote / self.open_filled_amount_quote
        return Decimal("0")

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
    def take_profit_price(self):
        """
        This method is responsible for calculating the take profit price to place the take profit limit order.

        :return: The take profit price.
        """
        if self.config.side == TradeType.BUY:
            take_profit_price = self.entry_price * (1 + self.config.triple_barrier_config.take_profit)
            if self.config.triple_barrier_config.take_profit_order_type == OrderType.LIMIT_MAKER:
                take_profit_price = max(take_profit_price,
                                        self.get_price(self.config.connector_name, self.config.trading_pair,
                                                       PriceType.BestAsk))
        else:
            take_profit_price = self.entry_price * (1 - self.config.triple_barrier_config.take_profit)
            if self.config.triple_barrier_config.take_profit_order_type == OrderType.LIMIT_MAKER:
                take_profit_price = min(take_profit_price,
                                        self.get_price(self.config.connector_name, self.config.trading_pair,
                                                       PriceType.BestBid))
        return take_profit_price

    async def control_task(self):
        """
        This method is responsible for controlling the task based on the status of the executor.

        :return: None
        """
        self._settle_dropped_orders()
        if self.status == RunnableStatus.RUNNING and self._is_position_closed():
            # Only take profit orders close anything while the executor is running. The last of them can end
            # without being complete itself, or be reported as filled after it has ended.
            self.close_type = CloseType.TAKE_PROFIT
            self._status = RunnableStatus.SHUTTING_DOWN
        if self.status == RunnableStatus.RUNNING:
            self.evaluate_max_retries()  # Check BEFORE attempting new orders
            if self.status == RunnableStatus.RUNNING:
                self.control_open_order()
                self.control_barriers()
        elif self.status == RunnableStatus.SHUTTING_DOWN:
            await self.control_shutdown_process()

    def _is_unresolved(self, tracked: Optional[TrackedOrder]) -> bool:
        """Whether the order can still fill, as far as the connector has said (see ExecutorBase._is_finished)."""
        return tracked is not None and tracked.order_id not in self._ended_order_ids and not self._is_finished(tracked)

    def all_orders_completed(self):
        """
        This method is responsible for checking if the open orders are completed: nothing more of them can fill.

        :return: True if the open orders are completed, False otherwise.
        """
        return not any(self._is_unresolved(order) for order in self._current_orders)

    async def control_shutdown_process(self):
        """
        This method is responsible for controlling the shutdown process of the executor.

        :return: None
        """
        self.close_timestamp = self._strategy.current_timestamp
        if self._pending_close_after_cancel:
            now = self._strategy.current_timestamp
            if self._has_unknown_close_order():
                self._pending_close_timestamp = None  # its cancel cannot be asked for yet
            elif self._pending_close_timestamp is None:
                self._pending_close_timestamp = now  # it is asked for below, and the time for the answer starts
            elif now - self._pending_close_timestamp > 15.0 and self._has_pending_cancels():
                self.logger().warning(
                    f"Executor {self.config.id}: cancel not confirmed after {now - self._pending_close_timestamp:.0f}s, "
                    f"placing close order with current balance"
                )
                self._place_close_order_now(self._pending_close_price)
        if self.status != RunnableStatus.SHUTTING_DOWN:
            return
        if not self.all_orders_completed():
            self.cancel_open_orders()
        elif self.close_type == CloseType.POSITION_HOLD:
            self.close_type = CloseType.EARLY_STOP
            self._stop_and_hold_fills()
        elif not self._is_complete(self.close_filled_amount, self.open_filled_amount):
            # A close order and the take profit order have both filled, so more was closed than opened.
            self._stop_and_hold_fills()
        elif self.open_and_close_volume_match():
            if self.close_type == CloseType.FAILED or self.open_filled_amount == Decimal("0"):
                # Neither reports a trade. If there was one after all, only a held position can record it.
                self._stop_and_hold_fills()
            else:
                self.stop()
        elif self._current_retries >= self._max_retries:
            self.close_type = CloseType.FAILED
            self.logger().error(
                f"Executor {self.config.id} ({self.config.trading_pair}): max retries ({self._max_retries}) "
                f"exceeded while closing during shutdown — terminating, and holding what has filled. The position "
                f"may remain open on the exchange."
            )
            self._report_terminal_failure("max_retries_exceeded_in_shutdown")
            self._stop_and_hold_fills()
        else:
            await self.control_close_order()
            self._current_retries += 1
        await self._sleep(5.0)

    def open_and_close_volume_match(self):
        """
        Whether there is nothing left to close. A close order that has filled counts as closing all there was, even if
        the balance did not cover a rest that is too small to trade. That does not hold for a provisional one, which
        was for less than the position (see _note_provisional_close), nor if the price has changed since, and the rest
        is worth enough for an order now. Once the retries are used up any rest is held, so none counts as closed.
        Nor does it hold for one that is only almost filled, unless the exchange calls it filled: its rest is held too.
        """
        if self.open_filled_amount == Decimal("0") or self._is_position_closed():
            return True
        return bool(self._close_order and self._close_order.is_filled
                    and (self._is_reported_filled(self._close_order) or self._is_order_complete(self._close_order))
                    and self._current_retries < self._max_retries
                    and self._close_order.order_id not in self._provisional_close_ids
                    and not self._is_tradable(self.amount_to_close, self.get_price(
                        self.config.connector_name, self.config.trading_pair, PriceType.MidPrice)))

    async def control_close_order(self):
        """
        This method is responsible for placing the next close order. It is only called when nothing more of the earlier
        orders can fill, so a close order that is still here has ended without closing the position.
        """
        if self._close_order:
            self._end_order(self._close_order)
        self.place_close_order_and_cancel_open_orders(close_type=self.close_type)

    def evaluate_max_retries(self):
        """
        This method is responsible for evaluating the maximum number of retries to place an order and stop the executor
        if the maximum number of retries is reached.

        It runs twice per tick, before new orders are placed and again from ExecutorBase.control_loop, in every state.
        While the executor shuts down, control_shutdown_process applies the limit instead, once no order can fill any
        more. An order that still can is cancelled first, and the shutdown waits for it. What has filled by then ends
        as a held position; FAILED means that nothing has.

        :return: None
        """
        if self._current_retries < self._max_retries or self.status != RunnableStatus.RUNNING:
            return
        self.close_type = CloseType.FAILED
        self._report_terminal_failure("max_retries_exceeded")
        if self.all_orders_completed():
            self._stop_and_hold_fills()
        else:
            self.cancel_open_orders()
            self._status = RunnableStatus.SHUTTING_DOWN

    def _report_terminal_failure(self, reason: str):
        """Emit the structured event of an executor that has used up its retries, once."""
        if self._terminal_failure_reported:
            return
        self._terminal_failure_reported = True
        try:
            get_structured_logger().emit("executor_terminal_failure",
                controller_id=self.config.controller_id, executor_id=self.config.id,
                level_id=getattr(self.config, 'level_id', None),
                reason=reason,
                retries=self._current_retries, max_retries=self._max_retries)
        except Exception:
            pass

    def _stop_and_hold_fills(self):
        """Stop. If anything has filled, the executor ends as a held position that carries all of it."""
        self._held_position_orders = self._collect_held_position_orders()
        if self._held_position_orders:
            self.close_type = CloseType.POSITION_HOLD
        self.stop()

    async def on_start(self):
        """
        This method is responsible for starting the executor and validating if the position is expired. The base method
        validates if there is enough balance to place the open order.

        :return: None
        """
        await super().on_start()
        if self.is_expired:
            self.close_type = CloseType.EXPIRED
            self.stop()

    def control_open_order(self):
        """
        This method is responsible for controlling the open order. It checks if the open order is not placed and if the
        close price is within the activation bounds to place the open order.

        :return: None
        """
        if not self._open_order:
            # The time limit acts in this same tick, and an entry placed now could fill after it.
            if not self.is_expired and self._is_within_activation_bounds(
                    self.config.entry_price, self.config.side, self.config.triple_barrier_config.open_order_type):
                self.place_open_order()
        else:
            # An entry that ended with a part of it filled is the position. There is nothing left to cancel.
            # An entry that replaced one which has filled after all would open the position a second time.
            if self._open_order.is_open and not self._open_order.is_filled and (
                    len(self._entry_orders) > 1 or self._is_within_activation_bounds(
                        self.config.entry_price, self.config.side,
                        self.config.triple_barrier_config.open_order_type) is False):
                self.cancel_open_order()

    def _is_within_activation_bounds(self, order_price: Decimal, side: TradeType,
                                     order_type: OrderType) -> Optional[bool]:
        """
        This method is responsible for checking if the close price is within the activation bounds to place the open
        order. If the activation bounds are not set, it returns True. This makes the executor more capital efficient.

        :param close_price: The close price to be checked.
        :return: True if the close price is within the activation bounds, False otherwise. None if there is no price to
            tell: then no order is placed, and none is cancelled.
        """
        activation_bounds = self.config.activation_bounds
        mid_price = self.get_price(self.config.connector_name, self.config.trading_pair, PriceType.MidPrice)
        if activation_bounds:
            if not self._is_valid_price(mid_price):
                return None
            if order_type.is_limit_type():
                if side == TradeType.BUY:
                    return order_price >= mid_price * (1 - activation_bounds[0])
                else:
                    return order_price <= mid_price * (1 + activation_bounds[0])
            else:
                if side == TradeType.BUY:
                    min_price_to_buy = order_price * (1 - activation_bounds[0])
                    max_price_to_buy = order_price * (1 + activation_bounds[1])
                    return min_price_to_buy <= mid_price <= max_price_to_buy
                else:
                    min_price_to_sell = order_price * (1 - activation_bounds[1])
                    max_price_to_sell = order_price * (1 + activation_bounds[0])
                    return min_price_to_sell <= mid_price <= max_price_to_sell
        else:
            return True

    def _track_new_order(self, order_id: str, amount: Decimal, price: Decimal) -> TrackedOrder:
        self._requested[order_id] = (amount, price)
        # The connector needs a moment to confirm a new order: no warning about it until then.
        self._last_warning_timestamp = self._strategy.current_timestamp
        return TrackedOrder(order_id=order_id)

    def place_open_order(self):
        """
        This method is responsible for placing the open order.

        :return: None
        """
        price = self.entry_price
        order_id = self.place_order(
            connector_name=self.config.connector_name,
            trading_pair=self.config.trading_pair,
            order_type=self.config.triple_barrier_config.open_order_type,
            amount=self.config.amount,
            price=price,
            side=self.config.side,
            position_action=PositionAction.OPEN,
        )
        self._open_order = self._track_new_order(order_id, self.config.amount, price)
        self.logger().debug(f"Executor ID: {self.config.id} - Placing open order {order_id}")
        try:
            get_structured_logger().emit("executor_open_order_submitted",
                controller_id=self.config.controller_id, executor_id=self.config.id,
                level_id=getattr(self.config, 'level_id', None),
                connector=self.config.connector_name, trading_pair=self.config.trading_pair,
                side=self.config.side.name, amount=str(self.config.amount),
                order_id=order_id)
        except Exception:
            pass

    def control_barriers(self):
        """
        Control barriers (stop loss, take profit, trailing stop, time limit).
        Barriers are armed when the filled amount eligible for closing meets
        exchange minimum order size and notional requirements — NOT gated
        on the entry order being 100% filled. This ensures partial fills
        get protective exits promptly.
        """
        if self._open_order is not None:
            eligible = (
                self.amount_to_close >= self.trading_rules.min_order_size
                and self.amount_to_close_quote >= self.trading_rules.min_notional_size
            )
            if eligible:
                if not self._open_order.is_filled and not getattr(self, '_partial_barrier_logged', False):
                    self._partial_barrier_logged = True
                    self.logger().info(
                        f"Executor {self.config.id}: arming barriers for partial fill — "
                        f"filled={self.open_filled_amount}, amount_to_close={self.amount_to_close}, "
                        f"entry_order_remaining={self.config.amount - self.open_filled_amount}"
                    )
                self.control_stop_loss()
                if self.status != RunnableStatus.RUNNING:
                    return
                self.control_trailing_stop()
                if self.status != RunnableStatus.RUNNING:
                    return
            if self._is_take_profit_too_large():
                # It is in the book already, so neither a missing price nor the exchange minimum may keep it there.
                if not self.is_expired:  # the time limit cancels it in this same tick
                    self.cancel_take_profit()
            elif eligible:
                self.control_take_profit()
                if self.status != RunnableStatus.RUNNING:
                    return
        self.control_time_limit()

    def _is_take_profit_too_large(self) -> bool:
        """Whether the take profit order can still close more than the position, because an earlier one filled late."""
        take_profit = self._take_profit_limit_order
        return bool(take_profit and take_profit.order
                    and take_profit.order.current_state in (OrderState.OPEN, OrderState.PARTIALLY_FILLED)
                    and take_profit.order.amount - self._executed_base(take_profit) > self.amount_to_close)

    def place_close_order_and_cancel_open_orders(self, close_type: CloseType, price: Decimal = Decimal("NaN")):
        """
        This method is responsible for placing the close order and canceling the open orders. If the difference between
        the open filled amount and the close filled amount is greater than the minimum order size, it places the close
        order. It also cancels the open orders.

        For spot positions, if there are open orders to cancel (open order or TP limit order),
        the close order is deferred until the cancel is confirmed, so that released inventory
        is available for the close order.

        A take profit order the connector has lost, or has not confirmed yet, is not replaced by a close order, also
        not on a perpetual market: it can still close the position, and it cannot be cancelled now.

        :param close_type: The type of the close order.
        :param price: The price to be used in the close order.
        :return: None
        """
        has_open_orders_to_cancel = self._has_pending_cancels()
        has_unknown_close_order = self._has_unknown_close_order()
        self.cancel_open_orders()
        self.close_type = close_type
        self.close_timestamp = self._strategy.current_timestamp
        self._status = RunnableStatus.SHUTTING_DOWN

        if (has_open_orders_to_cancel and not self.is_perpetual) or has_unknown_close_order:
            self._pending_close_after_cancel = True
            self._pending_close_price = price
            # When the cancel was asked for. Without that, control_shutdown_process sets it.
            self._pending_close_timestamp = None if has_unknown_close_order else self._strategy.current_timestamp
            self.logger().info(
                f"Executor {self.config.id}: deferring close order until cancel releases inventory"
            )
            return
        self._place_close_order_now(price)

    def _place_close_order_now(self, price: Decimal = Decimal("NaN")):
        """
        Actually place the close order. Extracted from place_close_order_and_cancel_open_orders
        so it can be called either immediately or after a deferred cancel confirmation.
        """
        self._pending_close_after_cancel = False
        close_amount = self.amount_to_close
        if Decimal("0") < close_amount < self.trading_rules.min_order_size:
            # Too small at any price. The order book can be empty, and then there is no price to compare.
            self._end_with_dust(f"close order amount {close_amount}")
            return
        # For spot positions, cap close amount to available balance to prevent
        # "Insufficient funds" retry storms when balance < theoretical position size.
        if not self.is_perpetual:
            connector = self.connectors[self.config.connector_name]
            if self.close_order_side == TradeType.SELL:
                base_asset = self.config.trading_pair.split("-")[0]
                available = connector.available_balances.get(base_asset, Decimal("0"))
                if Decimal("0") < available < close_amount:
                    close_amount = connector.quantize_order_amount(
                        self.config.trading_pair, available)
            else:
                quote_asset = self.config.trading_pair.split("-")[1]
                available_quote = connector.available_balances.get(quote_asset, Decimal("0"))
                mid_price = self.get_price(
                    self.config.connector_name, self.config.trading_pair, PriceType.MidPrice)
                if mid_price > Decimal("0"):
                    max_base = available_quote / mid_price
                    if Decimal("0") < max_base < close_amount:
                        close_amount = connector.quantize_order_amount(
                            self.config.trading_pair, max_base)
        close_notional = close_amount * (
            price if not price.is_nan() and price > 0
            else self.get_price(self.config.connector_name, self.config.trading_pair, PriceType.MidPrice)
        )
        # For market orders, use mid-price as reference price for logging/events
        # instead of NaN, which breaks event serialization and telemetry
        order_price = price
        if price.is_nan():
            mid = self.get_price(
                self.config.connector_name, self.config.trading_pair, PriceType.MidPrice)
            order_price = mid if mid > Decimal("0") else Decimal("0")

        if (close_amount >= self.trading_rules.min_order_size
                and (close_notional >= self.trading_rules.min_notional_size or self.trading_rules.min_notional_size == 0)
                and self.close_type != CloseType.POSITION_HOLD):
            order_id = self.place_order(
                connector_name=self.config.connector_name,
                trading_pair=self.config.trading_pair,
                order_type=OrderType.MARKET,
                amount=close_amount,
                price=order_price,
                side=self.close_order_side,
                position_action=self.close_position_action,
            )
            self._note_provisional_close(order_id, close_amount, order_price)
            self._close_order = self._track_new_order(order_id, close_amount, order_price)
            self.logger().debug(f"Executor ID: {self.config.id} - Placing close order {order_id} --> Filled amount: {self.open_filled_amount}")
            try:
                get_structured_logger().emit("executor_close_order_placed",
                    controller_id=self.config.controller_id, executor_id=self.config.id,
                    order_id=order_id, close_type=self.close_type.name if self.close_type else None,
                    amount=str(close_amount), price=str(order_price))
            except Exception:
                pass
        elif close_amount > 0:
            self._end_with_dust(f"close order amount {close_amount} / notional ~{close_notional:.8f}")

    def _end_with_dust(self, remainder: str):
        """The exchange takes no order for what is left to close, so it can only be held."""
        if self.close_type == CloseType.POSITION_HOLD:
            return
        self.logger().warning(
            f"Executor {self.config.id}: {remainder} "
            f"below exchange minimums (min_size={self.trading_rules.min_order_size}, "
            f"min_notional={self.trading_rules.min_notional_size}). "
            f"Treating as dust remainder."
        )
        self.close_type = CloseType.FAILED
        self._terminal_failure_reason = "Close order below exchange minimums (dust remainder)"
        if self.all_orders_completed():
            self._stop_and_hold_fills()
        # Otherwise the shutdown goes on: an order that can still fill is not abandoned.

    def _note_provisional_close(self, order_id: str, amount: Decimal, price: Decimal):
        """
        Remember a close or take profit order that need not close the whole position once it has filled: an order from
        before can still fill, or the balance did not cover it and the rest is enough for an order of its own.
        """
        if self._is_tradable(self.amount_to_close - amount, price) or self._has_pending_cancels():
            self._provisional_close_ids.add(order_id)

    def _is_tradable(self, amount: Decimal, price: Decimal) -> bool:
        """
        Whether the exchange takes an order for this amount. If there is no price to tell its value, the size decides:
        an amount that could be traded is not given up.
        """
        return (amount > Decimal("0") and amount >= self.trading_rules.min_order_size
                and (not self._is_valid_price(price) or amount * price >= self.trading_rules.min_notional_size))

    def _has_pending_cancels(self) -> bool:
        """Whether the entry or the take profit order can still fill."""
        return self._is_unresolved(self._open_order) or self._is_unresolved(self._take_profit_limit_order)

    def _has_unknown_close_order(self) -> bool:
        """
        Whether an order that can still close the position cannot be cancelled now: the connector has lost sight of
        it, or the exchange has not confirmed it yet. A fill can be reported before that.
        """
        return any(self._is_unresolved(order) and (
            not order.is_open or order.order.current_state == OrderState.PENDING_CREATE
            or self._is_lost(order.order_id)) for order in (self._close_order, self._take_profit_limit_order))

    def cancel_open_orders(self):
        """
        This method is responsible for canceling the open orders.

        :return: None
        """
        if self._open_order and self._open_order.order and self._open_order.order.is_open:
            self.cancel_open_order()
        if self._take_profit_limit_order and self._take_profit_limit_order.order and self._take_profit_limit_order.order.is_open:
            self.cancel_take_profit()

    @staticmethod
    def _is_valid_price(value: Decimal) -> bool:
        """Check if a Decimal value is finite and usable for trading calculations."""
        return value.is_finite() and value > Decimal("0")

    def control_stop_loss(self):
        """
        This method is responsible for controlling the stop loss. If the net pnl percentage is less than the stop loss
        percentage, it places the close order and cancels the open orders.

        :return: None
        """
        if self.config.triple_barrier_config.stop_loss:
            current_price = self.current_market_price
            if not self._is_valid_price(current_price):
                self.logger().debug(
                    f"Skipping stop-loss check: market price is unavailable "
                    f"(NaN/non-finite) for {self.config.trading_pair}"
                )
                return
            if self.net_pnl_pct <= -self.config.triple_barrier_config.stop_loss:
                self.place_close_order_and_cancel_open_orders(close_type=CloseType.STOP_LOSS)

    def control_take_profit(self):
        """
        This method is responsible for controlling the take profit. If the net pnl percentage is greater than the take
        profit percentage, it places the close order and cancels the open orders. If the take profit order type is limit,
        it places the take profit limit order. If the amount left of the take profit order is different than the amount
        left to close, it renews the take profit order (can happen with partial fills of the open order).

        :return: None
        """
        if self.config.triple_barrier_config.take_profit:
            current_price = self.current_market_price
            if not self._is_valid_price(current_price):
                self.logger().debug(
                    f"Skipping take-profit check: market price is unavailable "
                    f"(NaN/non-finite) for {self.config.trading_pair}"
                )
                return
            if self.config.triple_barrier_config.take_profit_order_type.is_limit_type():
                if self.is_expired:
                    # The time limit closes the position in this same tick. An order placed now would be a second one.
                    return
                is_within_activation_bounds = self._is_within_activation_bounds(
                    self.take_profit_price, self.close_order_side,
                    self.config.triple_barrier_config.take_profit_order_type)
                if not self._take_profit_limit_order:
                    if is_within_activation_bounds:
                        self.place_take_profit_limit_order()
                else:
                    if self._take_profit_limit_order.is_open and not self._take_profit_limit_order.is_filled:
                        if is_within_activation_bounds is False:
                            self.cancel_take_profit()
                        else:
                            # Renew TP if amount_to_close has changed materially
                            # (e.g., additional partial fills arrived since TP was placed).
                            # What the TP has filled itself is no longer in amount_to_close.
                            if self._take_profit_limit_order.order.is_pending_cancel_confirmation:
                                return
                            current_tp_amount = (self._take_profit_limit_order.order.amount
                                                 - self._executed_base(self._take_profit_limit_order))
                            desired_amount = self.amount_to_close
                            if current_tp_amount > Decimal("0") and desired_amount > Decimal("0"):
                                delta_pct = abs(desired_amount - current_tp_amount) / current_tp_amount
                                # Renew if the difference is > 1% to avoid churn
                                if delta_pct > Decimal("0.01"):
                                    self.logger().info(
                                        f"Executor {self.config.id}: renewing TP order — "
                                        f"amount changed {current_tp_amount} -> {desired_amount} "
                                        f"(delta {delta_pct*100:.1f}%)"
                                    )
                                    self.renew_take_profit_order()
                                    try:
                                        get_structured_logger().emit("executor_tp_order_renewed",
                                            controller_id=self.config.controller_id,
                                            executor_id=self.config.id,
                                            old_amount=str(current_tp_amount),
                                            new_amount=str(desired_amount),
                                            delta_pct=str(round(float(delta_pct * 100), 1)))
                                    except Exception:
                                        pass
            elif self.net_pnl_pct >= self.config.triple_barrier_config.take_profit:
                self.place_close_order_and_cancel_open_orders(close_type=CloseType.TAKE_PROFIT)

    def control_time_limit(self):
        """
        This method is responsible for controlling the time limit. If the position is expired, it places the close order
        and cancels the open orders.

        :return: None
        """
        if self.is_expired:
            self.place_close_order_and_cancel_open_orders(close_type=CloseType.TIME_LIMIT)

    def place_take_profit_limit_order(self):
        """
        Place the take profit limit order, capped to available balance for spot.
        """
        amount = self.amount_to_close

        # For spot positions, cap to available balance (mirrors _place_close_order_now logic)
        if not self.is_perpetual:
            connector = self.connectors[self.config.connector_name]
            if self.close_order_side == TradeType.SELL:
                base_asset = self.config.trading_pair.split("-")[0]
                available = connector.available_balances.get(base_asset, Decimal("0"))
                if available <= Decimal("0"):
                    self.logger().warning(
                        f"Executor {self.config.id}: TP sell deferred — no {base_asset} available "
                        f"(needed {amount}, available {available}). Will retry on next cycle."
                    )
                    try:
                        get_structured_logger().emit("executor_tp_order_deferred",
                            controller_id=self.config.controller_id, executor_id=self.config.id,
                            reason="no_spendable_base", asset=base_asset,
                            needed=str(amount), available=str(available))
                    except Exception:
                        pass
                    return
                if available < amount:
                    amount = connector.quantize_order_amount(self.config.trading_pair, available)
                    self.logger().info(
                        f"Executor {self.config.id}: TP sell capped {self.amount_to_close} -> {amount} "
                        f"(available {base_asset}: {available})"
                    )
            else:
                quote_asset = self.config.trading_pair.split("-")[1]
                available_quote = connector.available_balances.get(quote_asset, Decimal("0"))
                mid_price = self.get_price(
                    self.config.connector_name, self.config.trading_pair, PriceType.MidPrice)
                if mid_price > Decimal("0"):
                    max_base = available_quote / mid_price
                    if max_base <= Decimal("0"):
                        self.logger().warning(
                            f"Executor {self.config.id}: TP buy deferred — insufficient {quote_asset} "
                            f"(needed ~{amount * mid_price}, available {available_quote}). Will retry on next cycle."
                        )
                        try:
                            get_structured_logger().emit("executor_tp_order_deferred",
                                controller_id=self.config.controller_id, executor_id=self.config.id,
                                reason="insufficient_quote", asset=quote_asset,
                                needed=str(amount * mid_price), available=str(available_quote))
                        except Exception:
                            pass
                        return
                    if max_base < amount:
                        amount = connector.quantize_order_amount(self.config.trading_pair, max_base)
                        self.logger().info(
                            f"Executor {self.config.id}: TP buy capped {self.amount_to_close} -> {amount} "
                            f"(available {quote_asset}: {available_quote})"
                        )

        if amount < self.trading_rules.min_order_size:
            self.logger().warning(
                f"Executor {self.config.id}: TP order amount {amount} below min order size "
                f"{self.trading_rules.min_order_size}. Deferring to next cycle."
            )
            return

        # Check min notional
        tp_notional = amount * self.take_profit_price
        if self.trading_rules.min_notional_size > 0 and tp_notional < self.trading_rules.min_notional_size:
            self.logger().warning(
                f"Executor {self.config.id}: TP order notional {tp_notional:.8f} below min notional "
                f"{self.trading_rules.min_notional_size}. Deferring to next cycle."
            )
            return

        order_id = self.place_order(
            connector_name=self.config.connector_name,
            trading_pair=self.config.trading_pair,
            amount=amount,
            price=self.take_profit_price,
            order_type=self.config.triple_barrier_config.take_profit_order_type,
            position_action=self.close_position_action,
            side=self.close_order_side,
        )
        self._note_provisional_close(order_id, amount, self.take_profit_price)
        self._take_profit_limit_order = self._track_new_order(order_id, amount, self.take_profit_price)
        self.logger().debug(f"Executor ID: {self.config.id} - Placing take profit order {order_id}")
        try:
            get_structured_logger().emit("executor_tp_order_placed",
                controller_id=self.config.controller_id, executor_id=self.config.id,
                order_id=order_id, amount=str(amount),
                take_profit_price=str(self.take_profit_price))
        except Exception:
            pass

    def renew_take_profit_order(self):
        """
        This method is responsible for renewing the take profit order. It only asks for the cancel: control_take_profit
        places the next one once the cancel is confirmed. Until then the old order can fill, and two orders together
        could close more than the position.

        :return: None
        """
        self.cancel_take_profit()
        self.logger().debug("Renewing take profit order: replaced once the cancel is confirmed")

    def cancel_take_profit(self):
        """
        This method is responsible for canceling the take profit order.

        :return: None
        """
        self._strategy.cancel(
            connector_name=self.config.connector_name,
            trading_pair=self.config.trading_pair,
            order_id=self._take_profit_limit_order.order_id
        )
        self.logger().debug("Removing take profit")

    def cancel_open_order(self):
        """
        This method is responsible for canceling the open order.

        :return: None
        """
        self._strategy.cancel(
            connector_name=self.config.connector_name,
            trading_pair=self.config.trading_pair,
            order_id=self._open_order.order_id
        )
        self.logger().debug("Removing open order")

    def early_stop(self, keep_position: bool = False):
        """
        This method allows strategy to stop the executor early. A stop that arrives after the executor has ended changes
        nothing: its control loop is gone, so it would stay SHUTTING_DOWN.

        :return: None
        """
        if self.is_closed:
            return
        self.close_type = CloseType.POSITION_HOLD if keep_position else CloseType.EARLY_STOP
        self._status = RunnableStatus.SHUTTING_DOWN

    def _collect_held_position_orders(self) -> List[Dict]:
        """Every order that executed anything, each once: what the executor traded, however it ends.

        An order counts in any state. After a forced stop nothing records the fills of an open one any more. Only what
        it executed counts: the tracker can call an order filled without having a fill of it.
        """
        held = list(self._held_position_orders)
        seen = {order.get("client_order_id") for order in held}
        for tracked in self._orders_with_fills:
            if tracked.executed_amount_base > Decimal("0") and tracked.order_id not in seen:
                seen.add(tracked.order_id)
                held.append(self._order_json_safe(tracked))
        return held

    @property
    def _all_orders(self) -> List[TrackedOrder]:
        """Every order of this executor, also those that have ended."""
        return [*self._current_orders, *self._failed_orders, *self._ended_close_orders]

    def _find_order(self, order_id: str) -> Optional[TrackedOrder]:
        """The order of this executor with that ID, also if it has ended."""
        return next((order for order in self._all_orders if order.order_id == order_id), None)

    def update_tracked_orders_with_order_id(self, order_id: str):
        """
        This method is responsible for updating the tracked orders with the information from the InFlightOrder, using
        the order_id as a reference. An order the connector no longer finds keeps the information it has.

        :param order_id: The order_id to be used as a reference.
        :return: None
        """
        tracked = self._find_order(order_id)
        if tracked is None:
            return
        in_flight_order = self.get_in_flight_order(self.config.connector_name, order_id)
        if in_flight_order is not None:
            tracked.order = in_flight_order

    def _attach_order(self, tracked: TrackedOrder, is_last_chance: bool = False):
        """
        Get the connector's order if the creation event was missed, so that its fills are seen and it can be cancelled.
        An order the connector does not find stays: that does not prove that it has ended. One the exchange has not
        confirmed is left for later, as its creation event would do. The connector may not be able to cancel it yet,
        and counts an attempt that fails as an order that was not found.

        :param tracked: One of the orders of this executor.
        :param is_last_chance: Take an order that is not confirmed as well. It can have a fill already.
        """
        if tracked.order is not None:
            return
        order = self._find_in_tracker(tracked.order_id)
        if order is None or (order.current_state == OrderState.PENDING_CREATE and not is_last_chance):
            return
        if tracked.order_id in self._connector_order_tracker.lost_orders:
            self._lost_order_ids.add(tracked.order_id)
        tracked.order = order

    def _attach_missed_orders(self):
        for tracked in self._all_orders:
            self._attach_order(tracked, is_last_chance=True)

    def _end_order(self, tracked: TrackedOrder):
        """
        Nothing more of the order can fill, so another one can take its place. The exception is an entry with a part
        of it filled: that part is the position, and the entry stays without a replacement. An entry without a fill
        needs none either if the one it had replaced has filled after all.
        """
        self._ended_order_ids.add(tracked.order_id)
        if tracked is self._open_order:
            if self._executed_base(tracked) <= Decimal("0"):
                self._open_order = None
                self._failed_orders.append(tracked)
                self._adopt_late_entry()
            return
        if tracked is self._close_order:
            self._close_order = None
        if tracked is self._take_profit_limit_order:
            self._take_profit_limit_order = None
        self._ended_close_orders.append(tracked)

    def _end_failed_order(self, tracked: TrackedOrder, terminal_reason: Optional[str] = None):
        """
        End an order that failed, and count the attempt.

        :param tracked: One of the current orders.
        :param terminal_reason: The rejection, if it would come again for every new order.
        """
        if tracked is self._open_order:
            name = "Open"
        elif tracked is self._take_profit_limit_order:
            name = "Take profit"
        else:
            name = "Close"
        self._end_order(tracked)
        if tracked is self._open_order:
            self.logger().warning(
                f"Open order {tracked.order_id} failed after a part of it had filled. That part is the position.")
        elif terminal_reason is not None:
            self.logger().warning(
                f"{name} order permanently failed for {tracked.order_id}: {terminal_reason}. Will not retry.")
            self._terminal_failure_reason = terminal_reason
            self._current_retries = self._max_retries
        else:
            self._current_retries += 1
            self.logger().error(
                f"{name} order failed {tracked.order_id}. "
                f"Retrying {self._current_retries}/{self._max_retries}")

    def _complete_take_profit(self):
        """The take profit order has filled. Unless a close order did it already, that ends the position."""
        if self._close_order is None:
            self._close_order = self._take_profit_limit_order
            if self.close_type != CloseType.POSITION_HOLD:
                self.close_type = CloseType.TAKE_PROFIT
        self._status = RunnableStatus.SHUTTING_DOWN

    def _settle_dropped_orders(self):
        """
        Look up the current orders whose creation event was missed, before anything on this tick depends on them. Go on
        once the connector no longer follows one of them.

        The connector decides when an order is finished; the executor only reads its tracker and waits (owner decision
        D2). The end of a tracked order comes with an event. A lost order is dropped without one, and without the
        reason: cancelled, filled, or once more not found. Whatever its state says, it counts as one failed attempt
        with the fills it has. An order that is lost, or whose state is unknown, is kept, and not replaced.
        """
        tracker = self._connector_order_tracker
        if self.is_closed or tracker is None:
            return
        unknown = []
        for tracked in self._current_orders:
            self._attach_order(tracked)
            order = tracked.order
            if tracked.order_id in self._ended_order_ids or (
                    order is not None and tracked.order_id in tracker.active_orders):
                continue
            if self._is_unresolved(tracked):
                unknown.append(tracked.order_id)
            elif self._is_order_complete(tracked) or self._is_reported_filled(tracked):
                if tracked is self._take_profit_limit_order and tracked is not self._close_order:
                    self._complete_take_profit()
            elif order.is_cancelled:
                self._end_order(tracked)
            elif tracked is not self._open_order or self._executed_base(tracked) <= Decimal("0"):
                self._end_failed_order(tracked)
        if unknown:
            self._repeat_warning(
                f"Executor {self.config.id} ({self.config.trading_pair} on {self.config.connector_name}): the connector "
                f"has not said whether these orders are still live: {', '.join(unknown)}. Keeping them, without a "
                f"replacement, until the connector does or the bot stops."
            )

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
        tracked = self._find_order(event.order_id)
        if tracked is None:
            return
        if tracked is self._open_order or tracked in self._failed_orders:
            self._keep_event_fill(event, tracked, self.config.side, PositionAction.OPEN)
            self._note_entry_fill()
        else:
            self._keep_event_fill(event, tracked, self.close_order_side, self.close_position_action)
        self._convert_new_fees(event.order_id)

    def _note_entry_fill(self):
        """More of an entry has filled: the close orders that are out were placed for less than the position is now."""
        self._adopt_late_entry()
        self._provisional_close_ids.update(
            order.order_id for order in (self._close_order, self._take_profit_limit_order) if order)

    def _adopt_late_entry(self):
        """An entry that had ended without a fill has filled after all: it is the position, and is not replaced."""
        if self._open_order is not None:
            return
        late_entry = next((order for order in self._failed_orders if self._has_filled(order)), None)
        if late_entry is not None:
            self._failed_orders.remove(late_entry)
            self._open_order = late_entry

    def process_order_completed_event(self, _, market, event: Union[BuyOrderCompletedEvent, SellOrderCompletedEvent]):
        """
        This method is responsible for processing the order completed event. Here we will check if the id is one of the
        tracked orders and update the state. An order that has ended counts as well: it can have filled after all.
        """
        self._total_executed_amount_backup += event.base_asset_amount
        if self.is_closed:
            return
        self.update_tracked_orders_with_order_id(event.order_id)
        tracked = self._find_order(event.order_id)
        if tracked is None:
            return
        self._attach_order(tracked)  # it can be a lost order, with the fills it had
        is_entry = tracked is self._open_order or tracked in self._failed_orders
        order = tracked.order
        tells_more = event.base_asset_amount > self._executed_base(tracked)
        if order is None or (
                tells_more and self.get_in_flight_order(self.config.connector_name, event.order_id) is None):
            # The connector does not find the order, and only the event knows all that it executed.
            if is_entry:
                tracked.order = self._order_from_completion(event, self.config.side, PositionAction.OPEN)
            else:
                tracked.order = self._order_from_completion(event, self.close_order_side, self.close_position_action)
            # The amount stays the one that was asked for. The rest can still fill if the connector has only lost the
            # order, and if the exchange calls the order filled, no other order may close the rest again.
            if order is not None:
                # The fills known so far are a part of that total, and only they say what it cost in fees.
                tracked.order.order_fills.update(order.order_fills)
                tracked.order.amount = order.amount
            elif event.order_id in self._requested:
                tracked.order.amount, tracked.order.price = self._requested[event.order_id]
            if is_entry and tells_more:
                self._note_entry_fill()
        if not self._is_order_complete(tracked) and (
                self._is_lost(event.order_id) or event.order_id in self._lost_order_ids):
            # The tracker also calls an order complete that it has lost, or has dropped since. What is missing
            # can still fill, or has to be closed by another order (see _settle_dropped_orders).
            self._lost_order_ids.add(event.order_id)
            return
        if (tracked.order.is_filled and tracked.order.current_state not in (OrderState.FILLED, OrderState.COMPLETED)
                and self._find_in_tracker(event.order_id) is not None):
            # The tracker calls an order complete when almost all of it has filled, also if the exchange says that it
            # has failed. Only what it executed counts then, and not its whole size. Once the tracker has let go of the
            # order, the completion does not come from there, and it counts like that of any other order.
            if not is_entry and not self._is_finished(tracked):
                return  # the exchange has not said what became of it, so the rest can still fill
        else:
            self._completed_order_ids.add(event.order_id)
        self._ended_order_ids.add(event.order_id)
        if is_entry:
            self._adopt_late_entry()
        elif tracked is self._take_profit_limit_order:
            self._complete_take_profit()

    def process_order_canceled_event(self, _, market: ConnectorBase, event: OrderCancelledEvent):
        """
        This method is responsible for processing the order canceled event
        """
        if self.is_closed:
            return
        tracked = next((order for order in self._current_orders if order.order_id == event.order_id), None)
        if tracked is not None:
            self._attach_order(tracked)  # with the fills it had, if its creation event was missed
            self._end_order(tracked)

        if self._pending_close_after_cancel and not self._has_pending_cancels():
            self.logger().info(
                f"Executor {self.config.id}: cancel confirmed, placing deferred close order"
            )
            self._place_close_order_now(self._pending_close_price)

    def _is_terminal_failure(self, event: MarketOrderFailureEvent) -> bool:
        """Check if an order failure is terminal (will never succeed on retry)."""
        if event.error_message:
            error_msg_lower = event.error_message.lower()
            return any(pattern in error_msg_lower for pattern in self._TERMINAL_ERROR_PATTERNS)
        return False

    def process_order_failed_event(self, _, market, event: MarketOrderFailureEvent):
        """
        Process order failed event. Terminal failures (local validation rejections)
        are not retried. Transient failures increment retry counter. An order the
        connector has only lost sight of has not failed: it can still fill, so it is
        kept and not replaced until the connector drops it (see _settle_dropped_orders).
        """
        if self.is_closed:
            return
        tracked = next((order for order in self._current_orders if order.order_id == event.order_id), None)
        if tracked is None:
            return
        # It can fail before its creation event. Attach it now, while the tracker still finds it.
        self._attach_order(tracked)
        if self._is_terminal_failure(event):
            self._end_failed_order(tracked, terminal_reason=event.error_message)
        elif self._is_lost(event.order_id):
            self._lost_order_ids.add(event.order_id)
        else:
            self._end_failed_order(tracked)

    def get_custom_info(self) -> Dict:
        has_open_close_order = bool(
            self._take_profit_limit_order
            and self._take_profit_limit_order.order
            and self._take_profit_limit_order.order.is_open
        ) or bool(
            self._close_order
            and self._close_order.order
            and self._close_order.order.is_open
        )

        close_order_side = None
        if self.is_trading or self.open_filled_amount > Decimal("0"):
            close_order_side = TradeType.SELL if self.config.side == TradeType.BUY else TradeType.BUY

        return {
            "level_id": self.config.level_id,
            "current_position_average_price": self.entry_price,
            "side": self.config.side,
            "current_retries": self._current_retries,
            "max_retries": self._max_retries,
            "close_price": self.close_price,
            "open_order_last_update": self._open_order.last_update_timestamp if self._open_order else None,
            "order_ids": [order.order_id for order in [self._open_order, self._close_order, self._take_profit_limit_order] if order],
            "held_position_orders": self._held_position_orders,
            "terminal_failure_reason": self._terminal_failure_reason,
            "amount_to_close": str(self.amount_to_close),
            "open_filled_amount": str(self.open_filled_amount),
            "has_open_close_order": has_open_close_order,
            "close_order_side": close_order_side,
            "order_role": self.order_role,
        }

    def to_format_status(self, scale=1.0):
        lines = []
        current_price = self.get_price(self.config.connector_name, self.config.trading_pair)
        amount_in_quote = self.entry_price * (self.open_filled_amount if self.open_filled_amount > Decimal("0") else self.config.amount)
        quote_asset = self.config.trading_pair.split("-")[1]
        if self.is_closed:
            lines.extend([f"""
| Trading Pair: {self.config.trading_pair} | Exchange: {self.config.connector_name} | Side: {self.config.side}
| Entry price: {self.entry_price:.6f} | Close price: {self.close_price:.6f} | Amount: {amount_in_quote:.4f} {quote_asset}
| Realized PNL: {self.trade_pnl_quote:.6f} {quote_asset} | Total Fee: {self.cum_fees_quote:.6f} {quote_asset}
| PNL (%): {self.net_pnl_pct * 100:.2f}% | PNL (abs): {self.net_pnl_quote:.6f} {quote_asset} | Close Type: {self.close_type}
"""])
        else:
            lines.extend([f"""
| Trading Pair: {self.config.trading_pair} | Exchange: {self.config.connector_name} | Side: {self.config.side} |
| Entry price: {self.entry_price:.6f} | Close price: {self.close_price:.6f} | Amount: {amount_in_quote:.4f} {quote_asset}
| Unrealized PNL: {self.trade_pnl_quote:.6f} {quote_asset} | Total Fee: {self.cum_fees_quote:.6f} {quote_asset}
| PNL (%): {self.net_pnl_pct * 100:.2f}% | PNL (abs): {self.net_pnl_quote:.6f} {quote_asset} | Close Type: {self.close_type}
        """])

        if self.is_trading:
            progress = 0
            if self.config.triple_barrier_config.time_limit:
                time_scale = int(scale * 60)
                seconds_remaining = (self.end_time - self._strategy.current_timestamp)
                time_progress = (self.config.triple_barrier_config.time_limit - seconds_remaining) / self.config.triple_barrier_config.time_limit
                time_bar = "".join(['*' if i < time_scale * time_progress else '-' for i in range(time_scale)])
                lines.extend([f"Time limit: {time_bar}"])

            if self.config.triple_barrier_config.take_profit and self.config.triple_barrier_config.stop_loss:
                price_scale = int(scale * 60)
                stop_loss_price = self.entry_price * (1 - self.config.triple_barrier_config.stop_loss) if self.config.side == TradeType.BUY \
                    else self.entry_price * (1 + self.config.triple_barrier_config.stop_loss)
                take_profit_price = self.entry_price * (1 + self.config.triple_barrier_config.take_profit) if self.config.side == TradeType.BUY \
                    else self.entry_price * (1 - self.config.triple_barrier_config.take_profit)
                if self.config.side == TradeType.BUY:
                    price_range = take_profit_price - stop_loss_price
                    progress = (current_price - stop_loss_price) / price_range
                elif self.config.side == TradeType.SELL:
                    price_range = stop_loss_price - take_profit_price
                    progress = (stop_loss_price - current_price) / price_range
                price_bar = [f'--{current_price:.5f}--' if i == int(price_scale * progress) else '-' for i in range(price_scale)]
                price_bar.insert(0, f"SL:{stop_loss_price:.5f}")
                price_bar.append(f"TP:{take_profit_price:.5f}")
                lines.extend(["".join(price_bar)])
            if self.config.triple_barrier_config.trailing_stop:
                lines.extend([f"Trailing stop pnl trigger: {self._trailing_stop_trigger_pct:.5f}"])
            lines.extend(["-----------------------------------------------------------------------------------------------------------"])
        return lines

    def control_trailing_stop(self):
        if self.config.triple_barrier_config.trailing_stop:
            net_pnl_pct = self.get_net_pnl_pct()
            if not self._trailing_stop_trigger_pct:
                if net_pnl_pct > self.config.triple_barrier_config.trailing_stop.activation_price:
                    self._trailing_stop_trigger_pct = net_pnl_pct - self.config.triple_barrier_config.trailing_stop.trailing_delta
            else:
                if net_pnl_pct < self._trailing_stop_trigger_pct:
                    self.place_close_order_and_cancel_open_orders(close_type=CloseType.TRAILING_STOP)
                if net_pnl_pct - self.config.triple_barrier_config.trailing_stop.trailing_delta > self._trailing_stop_trigger_pct:
                    self._trailing_stop_trigger_pct = net_pnl_pct - self.config.triple_barrier_config.trailing_stop.trailing_delta

    async def validate_sufficient_balance(self):
        if self.is_perpetual:
            order_candidate = PerpetualOrderCandidate(
                trading_pair=self.config.trading_pair,
                is_maker=self.config.triple_barrier_config.open_order_type.is_limit_type(),
                order_type=self.config.triple_barrier_config.open_order_type,
                order_side=self.config.side,
                amount=self.config.amount,
                price=self.entry_price,
                leverage=Decimal(self.config.leverage),
            )
        else:
            order_candidate = OrderCandidate(
                trading_pair=self.config.trading_pair,
                is_maker=self.config.triple_barrier_config.open_order_type.is_limit_type(),
                order_type=self.config.triple_barrier_config.open_order_type,
                order_side=self.config.side,
                amount=self.config.amount,
                price=self.entry_price,
            )
        adjusted_order_candidates = self.adjust_order_candidates(self.config.connector_name, [order_candidate])
        if adjusted_order_candidates[0].amount == Decimal("0"):
            self.close_type = CloseType.INSUFFICIENT_BALANCE
            self.logger().error("Not enough budget to open position.")
            self.stop()

    async def _sleep(self, delay: float):
        """
        This method is responsible for sleeping the executor for a specific time.

        :param delay: The time to sleep.
        :return: None
        """
        await asyncio.sleep(delay)
