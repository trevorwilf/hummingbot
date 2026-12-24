import asyncio
import copy
import logging
from dataclasses import replace
from decimal import Decimal
from typing import Dict, List, Optional, Tuple, Union

from hummingbot.connector.client_order_tracker import ClientOrderTracker
from hummingbot.connector.connector_base import ConnectorBase
from hummingbot.connector.gateway.gateway_base import GatewayBase
from hummingbot.connector.markets_recorder import MarketsRecorder
from hummingbot.core.data_type.common import OrderType, PositionAction, PriceType, TradeType
from hummingbot.core.data_type.in_flight_order import InFlightOrder, OrderState, TradeUpdate
from hummingbot.core.data_type.order_candidate import OrderCandidate, PerpetualOrderCandidate
from hummingbot.core.event.events import (
    BuyOrderCompletedEvent,
    BuyOrderCreatedEvent,
    MarketEvent,
    MarketOrderFailureEvent,
    OrderCancelledEvent,
    OrderFilledEvent,
    SellOrderCompletedEvent,
    SellOrderCreatedEvent,
)
from hummingbot.logger import HummingbotLogger
from hummingbot.strategy.strategy_v2_base import StrategyV2Base
from hummingbot.strategy_v2.executors.executor_base import ExecutorBase
from hummingbot.strategy_v2.executors.gateway_utils import is_slippage_failure, next_slippage_pct
from hummingbot.strategy_v2.executors.order_executor.data_types import ExecutionStrategy, OrderExecutorConfig
from hummingbot.strategy_v2.models.base import RunnableStatus
from hummingbot.strategy_v2.models.executors import CloseType, TrackedOrder


class _OrderFromCompletion(InFlightOrder):
    """
    A filled order rebuilt from its completion event. Its amounts are the totals of the event, but
    its fills can be only some of them, so the average price comes from the totals.
    """

    @property
    def average_executed_price(self) -> Optional[Decimal]:
        if self.executed_amount_base == Decimal("0"):
            return None
        return self.executed_amount_quote / self.executed_amount_base

    @property
    def is_missing_fills(self) -> bool:
        fills = self.order_fills.values()
        return not fills or sum(fill.fill_base_amount for fill in fills) < self.executed_amount_base

    def raise_totals_to_fills(self):
        """
        The tracker can report an order as completed before it has every fill. Once the known fills are
        more than the totals of the event, they are the totals. Until then they only explain them.
        """
        fills = self.order_fills.values()
        filled_base = sum((fill.fill_base_amount for fill in fills), Decimal("0"))
        if filled_base > self.executed_amount_base:
            self.executed_amount_base = filled_base
            self.executed_amount_quote = sum((fill.fill_quote_amount for fill in fills), Decimal("0"))


class OrderExecutor(ExecutorBase):
    _logger = None

    # Warn about delayed shutdowns without abandoning possibly-live exchange orders.
    _SHUTDOWN_TIMEOUT_S = 30.0

    # How long after its end the executor is kept for a fill that is reported late. The order tracker
    # takes one for 30 seconds, and a connector searches the trade history every two minutes.
    _LATE_FILL_WAIT_S = 300.0

    @classmethod
    def logger(cls) -> HummingbotLogger:
        if cls._logger is None:
            cls._logger = logging.getLogger(__name__)
        return cls._logger

    def __init__(self, strategy: StrategyV2Base, config: OrderExecutorConfig,
                 update_interval: float = 1.0, max_retries: int = 10):
        """
        Initialize the OrderExecutor instance.

        :param strategy: The strategy to be used by the OrderExecutor.
        :param config: The configuration for the OrderExecutor.
        :param update_interval: The interval at which the OrderExecutor should be updated, defaults to 1.0.
        :param max_retries: The maximum number of retries for the OrderExecutor, defaults to 10.
        """
        super().__init__(strategy=strategy, config=config, connectors=[config.connector_name],
                         update_interval=update_interval, max_retries=max_retries)
        self.config: OrderExecutorConfig = config

        # Order tracking
        self._order: Optional[TrackedOrder] = None
        self._failed_orders: list[TrackedOrder] = []
        self._canceled_orders: list[TrackedOrder] = []
        self._partial_filled_orders: list[TrackedOrder] = []
        # Fills that only an event reported, by order ID (see _keep_event_fill).
        self._event_fills: Dict[str, InFlightOrder] = {}
        # The known fee of each fill and whether that is all of it, by order ID, trade ID and whether
        # it is in the quote asset (see _known_fee).
        self._fees: Dict[Tuple[str, str, bool], Tuple[Decimal, bool]] = {}
        # The last order the connector reported while it was lost. The connector drops such an
        # order without an event, so this outlives its place among the lost orders.
        self._lost_order_id: Optional[str] = None
        self._shutdown_start_timestamp: Optional[float] = None
        self._last_warning_timestamp: Optional[float] = None
        # The tolerance the next Gateway swap will carry. Gateway connectors only — a CEX
        # order has a price and a book and nothing to be tolerant about. Widens only on a
        # failure Gateway attributed to slippage, never past max_slippage_pct.
        self._slippage_pct: Decimal = config.slippage_pct

    @property
    def current_market_price(self) -> Decimal:
        """
        Get the current market price based on the order side.

        :return: The current market price.
        """
        price_type = PriceType.BestBid if self.config.side == TradeType.BUY else PriceType.BestAsk
        return self.get_price(self.config.connector_name, self.config.trading_pair, price_type=price_type)

    @property
    def executed_amount_base(self) -> Decimal:
        """
        Get the total executed amount in base currency.

        :return: The total executed amount.
        """
        return sum((order.executed_amount_base for order in self._orders_with_fills), Decimal("0"))

    @property
    def average_executed_price(self) -> Decimal:
        """
        Get the average executed price.

        :return: The average executed price.
        """
        total_amount = Decimal("0")
        total_value = Decimal("0")

        for order in self._orders_with_fills:
            if order.executed_amount_base > Decimal("0"):
                total_amount += order.executed_amount_base
                total_value += order.executed_amount_base * order.average_executed_price

        return total_value / total_amount if total_amount > Decimal("0") else Decimal("0")

    @property
    def filled_amount_quote(self) -> Decimal:
        """
        Get the filled amount in quote currency. It is what the orders themselves report, which is
        also what the held orders, the position and custom_info carry (owner decision D4).

        :return: The filled amount in quote currency.
        """
        return sum((order.executed_amount_quote for order in self._orders_with_fills), Decimal("0"))

    async def control_task(self):
        """
        Control the order execution process based on the execution strategy.
        """
        self._settle_dropped_order()
        if self.status == RunnableStatus.RUNNING:
            # Check before placing a retry; stopping after placement can abandon
            # the newly submitted order before it receives its creation event.
            self.evaluate_max_retries()
            if self.status == RunnableStatus.RUNNING:
                self.control_order()
        elif self.status == RunnableStatus.SHUTTING_DOWN:
            await self.control_shutdown_process()

    def control_order(self):
        """
        Control the order based on the execution strategy.
        """
        if not self._order:
            self.place_open_order()
        elif self.config.execution_strategy == ExecutionStrategy.LIMIT_CHASER:
            self.control_limit_chaser()

    def control_limit_chaser(self):
        """
        Control the limit chaser strategy by updating the order price based on market conditions.
        The distance is treated as a percentage of the current market price.
        """
        if not self._order or not self._order.order or not self._order.order.is_open:
            return
        if self._order.order.is_pending_cancel_confirmation:
            # A renewal is already in flight: wait for the cancel to resolve
            # (the replacement is placed by control_order once _order clears).
            return

        current_price = self.current_market_price
        threshold = self.config.chaser_config.refresh_threshold

        if self.config.side == TradeType.BUY:
            if current_price - self._order.order.price > (current_price * threshold):
                self.renew_order()
        else:  # SELL
            if self._order.order.price - current_price > (current_price * threshold):
                self.renew_order()

    def early_stop(self, keep_position: bool = True):
        """
        This method allows strategy to stop the executor early.

        keep_position=False is NOT supported here: an order executor cannot unwind
        fills (that is a position executor's job), so any filled quantity is always
        terminated as a POSITION_HOLD rather than silently dropped from the store.

        A stop that arrives after the executor has ended changes nothing. Its control loop is
        gone, so it would stay SHUTTING_DOWN, and be counted next to the position it became.

        :return: None
        """
        if self.is_closed:
            return
        if not keep_position:
            self.logger().warning(
                f"Executor {self.config.id}: keep_position=False is not supported by "
                "OrderExecutor — filled quantity (if any) will be held, not unwound."
            )
        self._status = RunnableStatus.SHUTTING_DOWN

    def _cancel_outstanding_orders(self):
        self.cancel_order()

    def _collect_held_position_orders(self) -> List[Dict]:
        """Snapshot residual exposure for a forced stop at the shutdown deadline.

        Every order with fills, each once: the partial fills from renewals and the current
        order. The current one counts in any state, also while it is open or its cancel is
        not confirmed, because after a forced stop nothing records its fills any more. Only what
        it executed counts: the tracker can call an order filled without having a fill of it.
        """
        held = list(self._held_position_orders)
        seen = {order.get("client_order_id") for order in held}
        candidates = list(self._partial_filled_orders)
        if self._order and self._executed_base(self._order) > Decimal("0"):
            candidates.append(self._order)
        for tracked in candidates:
            if tracked.order_id not in seen:
                seen.add(tracked.order_id)
                held.append(self._order_json_safe(tracked))
        return held

    async def control_shutdown_process(self):
        """
        Control the shutdown process of the executor.
        """
        if self.status != RunnableStatus.SHUTTING_DOWN:
            return
        if self._shutdown_start_timestamp is None:
            self._shutdown_start_timestamp = self._strategy.current_timestamp
        # A creation event may have been missed. Reattach from the connector, but
        # never interpret an absent tracker entry as proof of cancellation.
        if self._order and self._order.order is None:
            self.update_tracked_order_with_order_id(self._order.order_id)
        if self._order and self._order.order is not None and self._order.order.is_cancelled:
            self._record_cancelled_order()
        if self._order:
            if self._order.is_open:
                self.cancel_order()
            elif self._order.is_filled and self._is_finished():
                self._hold_completed_order(self._order_json_safe(self._order))
            # else: neither open nor finished (usually the created event never arrived).
            # Owner decision D2: during normal trading the executor keeps such an order and
            # stays in SHUTTING_DOWN, repeating the warning below; it is never force-stopped
            # here. Only the bot-level stop in ExecutorOrchestrator.stop() bounds the wait and
            # then calls force_stop_with_position_hold(), which records the known fills.
        else:
            if self._partial_filled_orders:
                self._held_position_orders.extend([self._order_json_safe(order) for order in self._partial_filled_orders])
                self.close_type = CloseType.POSITION_HOLD
            else:
                self.close_type = CloseType.EARLY_STOP
            self.stop()
        if self.status == RunnableStatus.SHUTTING_DOWN and \
                self._strategy.current_timestamp - self._shutdown_start_timestamp > self._SHUTDOWN_TIMEOUT_S:
            self._warn_shutdown_pending()
        await self._sleep(5.0)

    def _warn_shutdown_pending(self):
        """Keep ownership and event listeners until the connector confirms closure."""
        order_id = self._order.order_id if self._order else None
        self._repeat_warning(
            f"Executor {self.config.id} ({self.config.trading_pair} on {self.config.connector_name}): shutdown did "
            f"not complete within {self._SHUTDOWN_TIMEOUT_S:.0f}s — order {order_id} may still be live on the "
            f"exchange. Retaining ownership and retrying cancellation until closure is confirmed."
        )

    def _repeat_warning(self, message: str):
        """Log a warning that is due on every poll, but only once in _SHUTDOWN_TIMEOUT_S."""
        now = self._strategy.current_timestamp
        if self._last_warning_timestamp is not None and \
                now - self._last_warning_timestamp < self._SHUTDOWN_TIMEOUT_S:
            return
        self._last_warning_timestamp = now
        self.logger().warning(message)

    def _order_json_safe(self, tracked: TrackedOrder) -> Dict:
        """
        A TrackedOrder whose InFlightOrder was evicted by the connector has order=None;
        fall back to a minimal record instead of raising inside event handlers / shutdown.
        """
        tracked = self._with_event_fills(tracked)
        order = tracked.order
        record = None
        try:
            if order is not None:
                record = order.to_json()
        except Exception:
            pass
        if record is None:
            record = {
                "client_order_id": tracked.order_id,
                "exchange_order_id": None,
                "trading_pair": self.config.trading_pair,
                "trade_type": self.config.side.name,
                "price": str(self.config.price),
                "amount": str(self.config.amount),
                "executed_amount_base": str(tracked.executed_amount_base),
                "executed_amount_quote": str(tracked.executed_amount_quote),
            }
        if order is not None:
            # The position adds up the quote fee, and a Gateway order leaves it out of its JSON. The
            # JSON of any other order has only the part of its fee that could be converted, which is
            # zero for a single fee without a rate. A total that is not known is left out instead,
            # and the part that is known has a name of its own.
            for asset, to_quote in (("base", False), ("quote", True)):
                known, is_complete = self._known_fee(order, to_quote)
                record.pop(f"cumulative_fee_paid_{asset}", None)
                if is_complete:
                    record[f"cumulative_fee_paid_{asset}"] = float(known)
                else:
                    record[f"known_fee_paid_{asset}"] = float(known)
                    self.logger().warning(
                        f"The fee of held order {tracked.order_id} is not available in its {asset} asset. "
                        f"The known part of it is {known}.")
        return record

    def _known_fee(self, order: InFlightOrder, to_quote: bool) -> Tuple[Decimal, bool]:
        """
        What is known of the fee of the order, in its quote or its base asset, and whether that is
        all of it. A fee without a rate is not available, and not zero.

        A fee is converted once, when its fill is reported (see _convert_new_fees). Neither a later
        rate nor the time of a report changes what a fill has cost, and a fee that had no rate then
        stays unavailable, as it does in the record of the fill.
        """
        known = Decimal("0")
        is_complete = not (isinstance(order, _OrderFromCompletion) and order.is_missing_fills)
        for trade_id, fill in order.order_fills.items():
            key = (order.client_order_id, trade_id, to_quote)
            if key not in self._fees:
                self._fees[key] = self._convert_fee(order, fill, to_quote)
            fee, is_whole_fee = self._fees[key]
            known += fee
            is_complete = is_complete and is_whole_fee
        return known, is_complete

    @staticmethod
    def _convert_fee(order: InFlightOrder, fill: TradeUpdate, to_quote: bool) -> Tuple[Decimal, bool]:
        """
        The part of the fee of one fill that can be converted, by the rule of the recorder, and
        whether that is all of it. One fill can be charged in several assets, so each charge is
        converted on its own: one without a rate must not hide the others.
        """
        known, is_complete = Decimal("0"), True
        try:
            charges = [replace(fill.fee, flat_fees=[])]
            charges.extend(
                replace(fill.fee, percent=Decimal("0"), flat_fees=[flat_fee]) for flat_fee in fill.fee.flat_fees)
        except Exception:  # not a fee at all
            return known, False
        for charge in charges:
            try:
                amount = MarketsRecorder._convert_fee(
                    trade_fee=charge,
                    trading_pair=order.trading_pair,
                    price=fill.fill_price,
                    amount=fill.fill_base_amount,
                    to_quote=to_quote,
                )
                if not amount.is_finite():
                    raise ValueError(f"the result is {amount}")
                known += amount
            except Exception:
                is_complete = False
        return known, is_complete

    def _convert_new_fees(self, order_id: str):
        """
        Convert the fee of a fill of one of our orders as soon as it is reported. The recorder does so
        on the same event, so both use the same rate, and it does not matter who asks for it when.
        """
        for tracked in self._orders_with_fills:
            if tracked.order_id == order_id and tracked.order is not None:
                self._known_fee(tracked.order, to_quote=True)
                self._known_fee(tracked.order, to_quote=False)

    def _known_quote_fee(self, tracked: TrackedOrder) -> Tuple[Decimal, bool]:
        if tracked.order is None:
            return Decimal("0"), True
        return self._known_fee(tracked.order, to_quote=True)

    def _is_fee_available(self) -> bool:
        """Whether the fee of every known fill can be expressed in the quote currency."""
        return all(self._known_quote_fee(tracked)[1] for tracked in self._orders_with_fills)

    @property
    def _orders_with_fills(self) -> List[TrackedOrder]:
        """The current order and the ones that closed with fills, each with every fill known of it."""
        orders = [self._order] if self._order else []
        return [self._with_event_fills(order) for order in orders + self._partial_filled_orders]

    def _with_event_fills(self, tracked: TrackedOrder) -> TrackedOrder:
        """
        The order together with the fills that only an event reported.

        They are added to a copy, because the order itself belongs to the connector's tracker,
        which the executor never changes. A fill the tracker has taken as well counts once.
        """
        event_fills = self._event_fills.get(tracked.order_id)
        if event_fills is None:
            return tracked
        order = tracked.order
        if order is None:
            order = event_fills
        else:
            missing = {trade_id: fill for trade_id, fill in event_fills.order_fills.items()
                       if trade_id not in order.order_fills}
            if not missing:
                return tracked
            order = copy.copy(order)
            order.order_fills = {**order.order_fills, **missing}
            if isinstance(order, _OrderFromCompletion):  # its totals can include them already
                order.raise_totals_to_fills()
            else:
                order.executed_amount_base += sum(fill.fill_base_amount for fill in missing.values())
                order.executed_amount_quote += sum(fill.fill_quote_amount for fill in missing.values())
        complete = TrackedOrder(tracked.order_id)
        complete.order = order
        return complete

    def _executed_base(self, tracked: TrackedOrder) -> Decimal:
        return self._with_event_fills(tracked).executed_amount_base

    def _order_from_completion(self, event: Union[BuyOrderCompletedEvent, SellOrderCompletedEvent]) -> InFlightOrder:
        """
        Rebuild a filled order the connector no longer knows. Its completion event says how much
        it executed in total, but not what it cost in fees. Only the fills an event reported say so.
        """
        base, quote = event.base_asset_amount, event.quote_asset_amount
        order = _OrderFromCompletion(
            client_order_id=event.order_id,
            exchange_order_id=event.exchange_order_id,
            trading_pair=self.config.trading_pair,
            order_type=event.order_type,
            trade_type=self.config.side,
            price=quote / base if base > Decimal("0") else self.config.price,
            amount=base,
            creation_timestamp=event.timestamp,
            initial_state=OrderState.FILLED,
            leverage=self.config.leverage,
            position=self.config.position_action,
        )
        order.executed_amount_base = base
        order.executed_amount_quote = quote
        event_fills = self._event_fills.get(event.order_id)
        if event_fills is not None:
            # They are part of the total. Listed here, they are not added to it again.
            order.order_fills.update(event_fills.order_fills)
            order.raise_totals_to_fills()
        return order

    def place_open_order(self):
        """
        Place the order based on the execution strategy.
        Accounts for previously filled amounts so renewals only order the remaining quantity.
        """
        remaining = self.config.amount - self.executed_amount_base
        if self._is_complete(self.config.amount, self.executed_amount_base):
            self.logger().info(
                f"Executor {self.config.id}: fully filled ({self.executed_amount_base}/{self.config.amount}). "
                f"No new order needed."
            )
            self._held_position_orders.extend([self._order_json_safe(order) for order in self._partial_filled_orders])
            self.close_type = CloseType.POSITION_HOLD
            self.stop()
            return
        connector = self.connectors[self.config.connector_name]
        if isinstance(connector, GatewayBase):
            # Straight to the connector, because the strategy's buy/sell carries no
            # place for a slippage tolerance and a Gateway order is a swap against a
            # pool. Same call the LP executor's close-out swap makes.
            order_id = connector.place_order(
                is_buy=self.config.side == TradeType.BUY,
                trading_pair=self.config.trading_pair,
                amount=remaining,
                price=self.get_order_price(),
                slippage_pct=float(self._slippage_pct),
                max_retries=self._max_retries,
            )
        else:
            order_id = self.place_order(
                connector_name=self.config.connector_name,
                trading_pair=self.config.trading_pair,
                order_type=self.get_order_type(),
                amount=remaining,
                price=self.get_order_price(),
                side=self.config.side,
                position_action=self.config.position_action,
            )
        self._order = TrackedOrder(order_id=order_id)
        # The connector needs a moment to confirm a new order: no warning about it until then.
        self._last_warning_timestamp = self._strategy.current_timestamp
        self.logger().debug(
            f"Executor ID: {self.config.id} - Placing order {order_id} "
            f"(remaining: {remaining}, filled: {self.executed_amount_base}/{self.config.amount})"
        )

    def get_order_type(self) -> OrderType:
        """
        Get the order type based on the execution strategy.

        :return: The order type.
        """
        if self.config.execution_strategy == ExecutionStrategy.MARKET:
            return OrderType.MARKET
        elif self.config.execution_strategy in [ExecutionStrategy.LIMIT_MAKER, ExecutionStrategy.LIMIT_CHASER]:
            return OrderType.LIMIT_MAKER
        else:
            return OrderType.LIMIT

    def get_order_price(self) -> Decimal:
        """
        Get the order price based on the execution strategy.

        :return: The order price.
        """
        if self.config.execution_strategy == ExecutionStrategy.MARKET:
            return Decimal("NaN")
        elif self.config.execution_strategy == ExecutionStrategy.LIMIT_CHASER:
            if self.config.side == TradeType.BUY:
                return self.current_market_price * (Decimal("1") - self.config.chaser_config.distance)
            else:
                return self.current_market_price * (Decimal("1") + self.config.chaser_config.distance)
        elif self.config.execution_strategy == ExecutionStrategy.LIMIT_MAKER:
            if self.config.side == TradeType.BUY:
                return min(self.config.price, self.current_market_price)
            else:
                return max(self.config.price, self.current_market_price)
        else:
            return self.config.price

    def get_price_for_balance_validation(self) -> Decimal:
        """
        Get the price to use for balance validation.
        For MARKET orders, uses current market price since NaN cannot be used in calculations.

        :return: The price for balance validation.
        """
        if self.config.execution_strategy == ExecutionStrategy.MARKET:
            return self.current_market_price
        return self.get_order_price()

    def renew_order(self):
        """
        Renew the order: request cancellation of the current order and let
        control_order place the replacement once the cancel RESOLVES (the canceled
        event moves the order to the partial/canceled lists and clears self._order).

        Placing the replacement immediately used to reassign self._order before the
        cancel resolved: every subsequent event for the old id failed the identity
        check, so fills-during-cancel vanished from executed_amount_base and the
        replacement was sized without them — re-ordering quantity already bought.
        """
        self.cancel_order()
        self.logger().debug("Renewing order: cancel requested; replacement placed once the cancel resolves")

    def cancel_order(self):
        """
        Cancel the current order.
        """
        if self._order and self._order.order and self._order.order.is_open:
            self._strategy.cancel(
                connector_name=self.config.connector_name,
                trading_pair=self.config.trading_pair,
                order_id=self._order.order_id
            )
            self.logger().debug("Cancelling order")

    def update_tracked_order_with_order_id(self, order_id: str):
        """
        Update the tracked order with the information from the InFlightOrder.

        :param order_id: The order ID to update.
        """
        in_flight_order = self.get_in_flight_order(self.config.connector_name, order_id)
        if self._order and self._order.order_id == order_id and in_flight_order is not None:
            self._order.order = in_flight_order

    def process_order_created_event(self, _, market, event: Union[BuyOrderCreatedEvent, SellOrderCreatedEvent]):
        """
        Process the order created event.
        """
        self.update_tracked_order_with_order_id(event.order_id)

    def process_order_filled_event(self, _, market, event: OrderFilledEvent):
        """
        Process the order filled event.
        """
        self.update_tracked_order_with_order_id(event.order_id)
        self._keep_event_fill(event)
        self._keep_late_fill(event.order_id)
        self._convert_new_fees(event.order_id)
        if self.is_closed:
            self._hold_late_fill(event.order_id)

    @property
    def awaits_late_fills(self) -> bool:
        """
        Whether a fill can still be reported to the executor. The orchestrator stores it only after
        that: it then drops the executor, and no position would count the fill.
        """
        if not self.is_closed:
            return True
        has_placed_an_order = bool(
            self._order or self._failed_orders or self._canceled_orders or self._partial_filled_orders)
        return has_placed_an_order and \
            self._strategy.current_timestamp - self.close_timestamp < self._LATE_FILL_WAIT_S

    def unregister_events(self):
        """
        Stop listening when the executor ends, except for fills.

        The tracker still takes fills of an order that has just closed, and the executor may have
        ended by then. The orchestrator ends this too when it drops the executor.
        """
        super().unregister_events()
        for connector in self.connectors.values():
            connector.add_listener(MarketEvent.OrderFilled, self._fill_order_forwarder)

    def stop_awaiting_late_fills(self):
        """
        Stop listening for fills as well, because the orchestrator no longer has the executor.

        The connector has only a weak reference to the listener, but this must not be left to the
        garbage collector. PubSub removes dead listeners before it calls the others, not while it
        does, so one that is collected in between would crash the bot.
        """
        for connector in self.connectors.values():
            connector.remove_listener(MarketEvent.OrderFilled, self._fill_order_forwarder)

    def _hold_late_fill(self, order_id: str):
        """
        Hold a fill that was reported after the executor had ended.

        The order gets a new record in place of the one it has, if any. The position counts the
        difference (see PositionHold.add_orders_from_executor).
        """
        tracked = next((order for order in self._orders_with_fills if order.order_id == order_id), None)
        if tracked is None or tracked.executed_amount_base <= Decimal("0"):
            return
        # A new list, because the reports made so far refer to the old one.
        records = {order["client_order_id"]: order for order in self._held_position_orders}
        records[order_id] = self._order_json_safe(tracked)
        self._held_position_orders = list(records.values())
        self.close_type = CloseType.POSITION_HOLD

    def _keep_event_fill(self, event: OrderFilledEvent):
        """
        Keep a fill of one of our orders that the order itself does not have.

        The tracker adds a fill to the order before it reports it. For an order it does not look
        up, or no longer has, a connector can still find the fill in the trade history of the
        exchange, and then it only sends the event. Such a fill is kept in an order of our own,
        even if the executor has never seen the connector's (see _with_event_fills). The trade
        ID keeps the same fill from being added twice.
        """
        orders = [self._order, *self._failed_orders, *self._canceled_orders, *self._partial_filled_orders]
        tracked = next((order for order in orders if order is not None and order.order_id == event.order_id), None)
        if tracked is None or not event.exchange_trade_id:
            return
        order = tracked.order
        if order is not None and event.exchange_trade_id in order.order_fills:
            return
        exchange_order_id = event.exchange_order_id or None if order is None else order.exchange_order_id
        if tracked.order_id not in self._event_fills:
            self._event_fills[tracked.order_id] = InFlightOrder(
                client_order_id=tracked.order_id,
                exchange_order_id=exchange_order_id,
                trading_pair=self.config.trading_pair,
                order_type=event.order_type,
                trade_type=self.config.side,
                price=event.price,
                amount=self.config.amount,
                creation_timestamp=event.timestamp,
                initial_state=OrderState.PARTIALLY_FILLED,
                leverage=self.config.leverage,
                position=self.config.position_action,
            )
        self._event_fills[tracked.order_id].update_with_trade_update(TradeUpdate(
            trade_id=event.exchange_trade_id,
            client_order_id=tracked.order_id,
            exchange_order_id=exchange_order_id,
            trading_pair=event.trading_pair,
            fill_timestamp=event.timestamp,
            fill_price=event.price,
            fill_base_amount=event.amount,
            fill_quote_amount=event.amount * event.price,
            fee=event.trade_fee,
        ))

    def _keep_late_fill(self, order_id: str):
        """
        The connector can report a fill after the order it belongs to has failed or was
        cancelled. That order then counts as partly filled, like one that closed with fills.
        """
        for closed_orders in (self._failed_orders, self._canceled_orders):
            for tracked in closed_orders:
                if tracked.order_id == order_id and self._executed_base(tracked) > Decimal("0"):
                    closed_orders.remove(tracked)
                    self._partial_filled_orders.append(tracked)
                    return

    def process_order_completed_event(self, _, market, event: Union[BuyOrderCompletedEvent, SellOrderCompletedEvent]):
        """
        Process the order completed event.
        """
        if self.is_closed:
            return
        self.update_tracked_order_with_order_id(event.order_id)
        if self._order and self._order.order_id == event.order_id:
            if self._order.order is None:
                self._order.order = self._order_from_completion(event)
            elif not self._is_finished():
                # The tracker also calls an order complete that is only nearly so, or that it has
                # lost. The rest can still fill (see _settle_dropped_order).
                if self._is_lost(event.order_id):
                    self._lost_order_id = event.order_id
                return
            elif (self._order.order.is_failure or self._lost_order_id == event.order_id) and \
                    not self._is_current_order_complete():
                # The rest has to be ordered again. Either the exchange failed the order when it was
                # nearly complete, or the connector lost it and has dropped it since. The tracker can
                # still report a dropped order as completed, before the executor has settled it: an
                # answer "filled" that was waiting for the fills all the while does that.
                self._record_failed_order()
                return
            self._hold_completed_order(self._order_json_safe(self._order))

    def _hold_completed_order(self, held_order: Dict):
        """
        Hold the completed order AND every earlier partial fill from renewals —
        the position store must see the executor's full exposure.
        """
        self._held_position_orders.append(held_order)
        self._held_position_orders.extend(
            [self._order_json_safe(order) for order in self._partial_filled_orders])
        self.close_type = CloseType.POSITION_HOLD
        self.stop()

    def process_order_canceled_event(self, _, market: ConnectorBase, event: OrderCancelledEvent):
        """
        Process the order canceled event.
        """
        if self._order and event.order_id == self._order.order_id:
            self.update_tracked_order_with_order_id(event.order_id)
            self._record_cancelled_order()

    def _record_cancelled_order(self):
        if self._executed_base(self._order) > Decimal("0"):
            self._partial_filled_orders.append(self._order)
        else:
            self._canceled_orders.append(self._order)
        self._order = None

    def process_order_failed_event(self, _, market, event: MarketOrderFailureEvent):
        """
        Process the order failed event.
        """
        if self._order and event.order_id == self._order.order_id:
            if self._order.order is None and self._connector_order_tracker is not None:
                # It failed before its creation event. Attach it now, while the tracker still
                # finds it, so that a fill reported later is seen.
                self.update_tracked_order_with_order_id(event.order_id)
            if self._is_lost(event.order_id):
                self._lost_order_id = event.order_id
            else:
                self._record_failed_order()

    @property
    def _connector_order_tracker(self) -> Optional[ClientOrderTracker]:
        return getattr(self.connectors.get(self.config.connector_name), "_order_tracker", None)

    def _is_lost(self, order_id: str) -> bool:
        """
        Whether the connector reported the order as failed only because it could not find it.

        That is not a failure the exchange confirmed. The tracker keeps such an order among
        its lost orders, where it can still fill, and the connector goes on cancelling and
        polling it until the exchange has answered. The event is sent just before the order
        joins the lost orders; at that moment only the number of misses tells.
        """
        tracker = self._connector_order_tracker
        return tracker is not None and (
            order_id in tracker.lost_orders or
            tracker._order_not_found_records.get(order_id, 0) > tracker.lost_order_count_limit)

    def _is_finished(self) -> bool:
        """
        Whether nothing more of the current order can fill. InFlightOrder.is_filled does not say
        so: it also answers yes, in any state, for an order that is only nearly complete. A final
        state does not say so either while the order is lost: the tracker waits for the fills of
        an order the exchange calls filled, and can lose the order before it sets that state.
        """
        return self._is_current_order_complete() or (
            not self._is_lost(self._order.order_id)
            and self._order.order.current_state in (
                OrderState.CANCELED, OrderState.FILLED, OrderState.COMPLETED, OrderState.FAILED))

    def _is_current_order_complete(self) -> bool:
        return self._is_complete(self._order.order.amount, self._executed_base(self._order))

    def _is_complete(self, amount: Decimal, executed_amount: Decimal) -> bool:
        """
        Whether the amount is executed, apart from a remainder that cannot fill because it is
        smaller than the smallest quantity step of the trading rules.
        """
        missing = amount - executed_amount
        if missing <= Decimal("0"):
            return True
        if executed_amount <= Decimal("0"):
            return False
        try:
            rule = self.get_trading_rules(self.config.connector_name, self.config.trading_pair)
            return missing < Decimal(rule.min_base_amount_increment)
        except (AttributeError, KeyError, TypeError):
            # Gateway has no trading rules, and some rules leave the step out.
            return False

    def _settle_dropped_order(self):
        """
        Go on once the connector no longer follows the current order.

        The connector decides when an order is finished; the executor only reads its tracker
        and waits (owner decision D2). The end of a tracked order comes with an event. A lost
        order is dropped without one, and without the reason: cancelled, filled, or once more
        not found. Whatever its state says, it counts as one failed attempt with the fills it
        has. An order that is lost, or whose state is unknown, is kept.
        """
        tracker = self._connector_order_tracker
        if self.is_closed or self._order is None or tracker is None:
            return
        order = self._order.order
        if order is not None and self._order.order_id in tracker.active_orders:
            return
        if order is None or not self._is_finished():
            if self.status == RunnableStatus.RUNNING:  # a shutdown has its own warning
                self._repeat_warning(
                    f"Executor {self.config.id} ({self.config.trading_pair} on {self.config.connector_name}): the "
                    f"connector has not said whether order {self._order.order_id} is still live. Keeping it, "
                    f"without a replacement, until the connector does or the bot stops."
                )
        elif order.is_cancelled:
            self._record_cancelled_order()
        elif self._is_current_order_complete():
            self._hold_completed_order(self._order_json_safe(self._order))
        else:
            self._record_failed_order()

    def _record_failed_order(self):
        order_id = self._order.order_id
        self.logger().error(f"Order failed {order_id}. Retrying {self._current_retries}/{self._max_retries}")
        # Count the failure before the order is cleared: a cleared order that was not
        # counted would be replaced on the next tick without using up a retry.
        self._current_retries += 1
        # An order that failed AFTER partially filling carries real exposure:
        # keep those fills in the partial list so they count toward
        # executed_amount_base (sizing) and the terminal hold.
        if self._executed_base(self._order) > Decimal("0"):
            self._partial_filled_orders.append(self._order)
        else:
            self._failed_orders.append(self._order)
        self._order = None
        try:
            self._widen_slippage_if_that_was_it(order_id)
        except Exception:
            # The ramp only tunes the next attempt; it must never decide whether the
            # failure was handled.
            self.logger().exception(
                f"Could not check whether slippage caused the failure of order {order_id}. "
                f"The next attempt keeps {self._slippage_pct}%."
            )

    def _aggregate_fills(self):
        """Sum executed base/quote and quote fees across this executor's fill-bearing orders.

        The executor places one order at a time. ``self._order`` is retained on a full fill
        (``process_order_completed_event`` sets ``POSITION_HOLD`` without clearing it), and
        ``self._partial_filled_orders`` holds orders that closed after a partial fill, or got one
        reported later. The other cancelled and failed orders carry no fills, so they are
        intentionally excluded.
        """
        filled_base = Decimal("0")
        filled_quote = Decimal("0")
        cum_fees_quote = Decimal("0")
        for t in self._orders_with_fills:
            try:
                filled_base += Decimal(str(t.executed_amount_base or 0))
                filled_quote += Decimal(str(t.executed_amount_quote or 0))
                cum_fees_quote += self._known_quote_fee(t)[0]
            except Exception:
                # A tracked order without an underlying InFlightOrder yet; skip it.
                continue
        return filled_base, filled_quote, cum_fees_quote

    def _widen_slippage_if_that_was_it(self, order_id: str):
        """Widen the tolerance for the next attempt when slippage is what failed.

        The order tracker records FAILED and no reason, so the reason comes from the
        connector, which keeps what Gateway said. Retrying at a tolerance that has
        already been refused is the behaviour this replaces: ten identical attempts, each
        paying gas if it reached the chain.

        Nothing here applies to a CEX order — a non-Gateway connector remembers no
        reason, so the ramp never moves.
        """
        connector = self.connectors.get(self.config.connector_name)
        reason = getattr(connector, "order_failure_reason", lambda _: None)(order_id)
        if not reason or not is_slippage_failure(Exception(reason)):
            return

        widened = next_slippage_pct(
            self._slippage_pct, self.config.slippage_multiplier, self.config.max_slippage_pct
        )
        if widened is None:
            self.logger().warning(
                f"Slippage failure at {self._slippage_pct}%, which is max_slippage_pct "
                f"({self.config.max_slippage_pct}%). Not widening further."
            )
            return

        self.logger().info(
            f"Slippage failure at {self._slippage_pct}%; retrying at {widened}% "
            f"(x{self.config.slippage_multiplier}, ceiling {self.config.max_slippage_pct}%)."
        )
        self._slippage_pct = widened

    def evaluate_max_retries(self):
        """
        Stop after the retry budget, but never discard real exposure and never abandon
        an order that may still be live.

        Fork rule: stop only while RUNNING and with no order left to resolve. An order
        that is live or whose state is unknown keeps the executor (and its listeners)
        alive. One the connector has closed as FILLED has nothing left to resolve: it is
        exposure, and joins the hold. Only that state counts, and only if the order is not
        lost: is_filled also answers yes for an order in an unknown state whose executed
        amount happens to reach its size.
        Upstream rule: retry exhaustion with partial fills terminates POSITION_HOLD
        carrying them; FAILED only when nothing filled.

        This runs twice per tick: control_task calls it before it places an order, so no
        order goes out after the limit, and ExecutorBase.control_loop calls it again
        afterwards. The second call cannot stop an executor that has just placed an order,
        nor change the close type of one that has already stopped.
        """
        if self._current_retries <= self._max_retries or self.status != RunnableStatus.RUNNING:
            return
        if self._order and (self._order.order is None or self._order.order.current_state != OrderState.FILLED
                            or self._is_lost(self._order.order_id)):
            return
        filled_orders = [self._order] if self._order else []
        filled_orders.extend(self._partial_filled_orders)
        self._held_position_orders.extend([self._order_json_safe(order) for order in filled_orders])
        if self._held_position_orders:
            self.close_type = CloseType.POSITION_HOLD
        else:
            self.close_type = CloseType.FAILED
        self.stop()

    def get_custom_info(self) -> Dict:
        """
        Get custom information about the executor.

        :return: A dictionary containing custom information.
        """
        filled_base, filled_quote, cum_fees_quote = self._aggregate_fills()
        connector = self.connectors.get(self.config.connector_name)
        return {
            "side": self.config.side,
            "level_id": self.config.level_id,
            "current_retries": self._current_retries,
            "max_retries": self._max_retries,
            "order_id": self._order.order_id if self._order else None,
            "order_last_update": self._order.last_update_timestamp if self._order else None,
            "held_position_orders": self._held_position_orders,
            # --- exact, controller-consumable fill accounting ---
            # The same amounts as the public properties, before and after POSITION_HOLD (owner
            # decision D4). The orchestrator does not add these up: it counts the public
            # properties while the executor runs, and held_position_orders once it holds.
            "filled_amount_base": filled_base,
            "filled_amount_quote": filled_quote,
            # None when the fee of a fill cannot be converted: it is not known, and not zero.
            "cum_fees_quote": cum_fees_quote if self._is_fee_available() else None,
            "executed_amount_base": self.executed_amount_base,
            "average_executed_price": self.average_executed_price,
            # The LIVE tolerance, not the configured one. A value above
            # config.slippage_pct is the only evidence that attempts already failed and
            # this one is paying to get through — lp_executor reports it for exactly that
            # reason, and without it a widening leaves no trace after the fact.
            "slippage_pct": self._slippage_pct,
            "max_slippage_pct": self.config.max_slippage_pct,
            # On a Gateway swap the connector sets exchange_order_id to the transaction
            # hash. order_id is internal (buy-SOL-USDC-1787271213996599) and appears
            # nowhere on chain, so without this there is no path from an executor record
            # to what it actually did — confirming a swap meant querying the wallet's
            # recent signatures and matching by timestamp.
            "transaction_hash": (
                self._order.order.exchange_order_id
                if self._order and self._order.order else None
            ),
            # Who actually executed it, and from which wallet. connector_name names the
            # NETWORK (solana-mainnet-beta); the DEX comes from that network's configured
            # swapProvider and is resolved inside the connector, so this is the only place
            # it can be observed. Both are None off Gateway, where neither applies.
            "swap_provider": getattr(connector, "swap_provider", None),
            "wallet_address": getattr(connector, "address", None),
        }

    def to_format_status(self, scale=1.0):
        """
        Format the status of the executor.

        :param scale: The scale for formatting.
        :return: A list of formatted status lines.
        """
        lines = [f"""
| Trading Pair: {self.config.trading_pair} | Exchange: {self.config.connector_name} | Action: {self.config.position_action}
| Amount: {self.config.amount} | Price: {self._order.order.price if self._order and self._order.order else 'N/A'}
| Execution Strategy: {self.config.execution_strategy} | Retries: {self._current_retries}/{self._max_retries}
"""]
        return lines

    async def validate_sufficient_balance(self):
        connector = self.connectors[self.config.connector_name]
        # Gateway swap connectors have no order book and are not registered in
        # AllConnectorSettings, so they carry no CEX fee schema. The BudgetChecker /
        # OrderCandidate path raises trying to load that schema, so it cannot be used
        # here. Skip the pre-flight check: Gateway itself rejects an under-funded swap
        # (EVM reverts on gas estimation before submission, Solana fails the quote/sim),
        # and the executor surfaces that failure through its normal retry path. This
        # keeps the OrderExecutor identical across Hummingbot and Hummingbot API without
        # a per-order network round-trip to price the swap.
        if isinstance(connector, GatewayBase):
            return
        price_for_validation = self.get_price_for_balance_validation()
        if self.is_perpetual_connector(self.config.connector_name):
            order_candidate = PerpetualOrderCandidate(
                trading_pair=self.config.trading_pair,
                is_maker=self.get_order_type().is_limit_type(),
                order_type=self.get_order_type(),
                order_side=self.config.side,
                amount=self.config.amount,
                price=price_for_validation,
                leverage=Decimal(self.config.leverage),
                position_close=self.config.position_action == PositionAction.CLOSE,
            )
        else:
            order_candidate = OrderCandidate(
                trading_pair=self.config.trading_pair,
                is_maker=self.get_order_type().is_limit_type(),
                order_type=self.get_order_type(),
                order_side=self.config.side,
                amount=self.config.amount,
                price=price_for_validation,
            )
        adjusted_order_candidates = self.adjust_order_candidates(self.config.connector_name, [order_candidate])
        if adjusted_order_candidates[0].amount == Decimal("0"):
            self.close_type = CloseType.INSUFFICIENT_BALANCE
            self.logger().error("Not enough budget to open position.")
            self.stop()

    async def _sleep(self, delay: float):
        """
        Sleep for a specified delay.

        :param delay: The delay in seconds.
        """
        await asyncio.sleep(delay)

    def get_net_pnl_pct(self) -> Decimal:
        """
        Get the net profit and loss percentage.

        :return: The net profit and loss percentage.
        """
        filled_amount_quote = self.filled_amount_quote
        return self.get_net_pnl_quote() / filled_amount_quote if filled_amount_quote > Decimal("0") else Decimal("0")

    def get_net_pnl_quote(self) -> Decimal:
        """
        Get the net profit and loss in quote currency: what the fills are worth at the mid price,
        less what they cost and the known fees.

        Only until the executor ends. What it traded then belongs to a position, which calculates
        the same profit from the same price, so it counts once. Without a price only the fees are
        known.

        :return: The net profit and loss in quote currency.
        """
        if self.close_type is not None or self.executed_amount_base <= Decimal("0"):
            return Decimal("0")
        fees = self.get_cum_fees_quote()
        mid_price = self._get_mid_price()
        if mid_price is None:
            return -fees
        gain = mid_price * self.executed_amount_base - self.filled_amount_quote
        return (gain if self.config.side == TradeType.BUY else -gain) - fees

    def _get_mid_price(self) -> Optional[Decimal]:
        """The price the orchestrator values a position at, or None if there is none."""
        try:
            price = self._strategy.market_data_provider.get_price_by_type(
                self.config.connector_name, self.config.trading_pair, PriceType.MidPrice)
            return price if price > Decimal("0") else None
        except Exception:  # an empty order book, or a price that is not a number
            return None

    @property
    def is_trading(self) -> bool:
        """
        Always False, as before the executor reported a profit of its own. Controllers refresh and
        stop only the executors that are not trading, and a partial fill must not change that.
        """
        return False

    def get_cum_fees_quote(self) -> Decimal:
        """
        Get the cumulative fees in quote currency. It has to be a number, so a fee that is not
        available adds nothing here; custom_info says that it is missing.

        :return: The cumulative fees in quote currency.
        """
        return sum((self._known_quote_fee(order)[0] for order in self._orders_with_fills), Decimal("0"))
