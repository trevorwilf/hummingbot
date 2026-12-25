import asyncio
import copy
from dataclasses import replace
from decimal import Decimal
from functools import lru_cache
from typing import Dict, List, Optional, Set, Tuple, Union

from hummingbot.client.settings import AllConnectorSettings
from hummingbot.connector.client_order_tracker import ClientOrderTracker
from hummingbot.connector.connector_base import ConnectorBase
from hummingbot.connector.gateway.gateway_base import GatewayBase
from hummingbot.connector.markets_recorder import MarketsRecorder
from hummingbot.connector.trading_rule import TradingRule
from hummingbot.core.data_type.common import OrderType, PositionAction, PriceType, TradeType
from hummingbot.core.data_type.in_flight_order import InFlightOrder, OrderState, TradeUpdate
from hummingbot.core.data_type.order_candidate import OrderCandidate
from hummingbot.core.event.event_forwarder import SourceInfoEventForwarder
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
from hummingbot.strategy.strategy_v2_base import StrategyV2Base
from hummingbot.strategy_v2.executors.data_types import ExecutorConfigBase
from hummingbot.strategy_v2.models.base import RunnableStatus
from hummingbot.strategy_v2.models.executors import CloseType, TrackedOrder
from hummingbot.strategy_v2.models.executors_info import ExecutorInfo
from hummingbot.strategy_v2.runnable_base import RunnableBase


# These connectors send a market order that buys as an amount of the quote asset (see their _place_order), so it can buy
# less or more than was asked for. Every other one sends the amount to buy, and all of that has to be reported.
CONNECTORS_THAT_BUY_FOR_A_QUOTE_AMOUNT = frozenset({"bitget", "bitmart", "coinbase_advanced_trade", "gate_io"})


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


class ExecutorBase(RunnableBase):
    """
    Base class for all executors. Executors are responsible for executing orders based on the strategy.
    """

    # Warn about an order that does not come to an end, and repeat that no more often than this.
    _SHUTDOWN_TIMEOUT_S = 30.0

    def __init__(self, strategy: StrategyV2Base, connectors: List[str], config: ExecutorConfigBase,
                 update_interval: float = 0.5, max_retries: int = 10):
        """
        Initializes the executor with the given strategy, connectors and update interval.

        :param strategy: The strategy to be used by the executor.
        :param connectors: The connectors to be used by the executor.
        :param update_interval: The update interval for the executor.
        :param max_retries: The maximum number of retries for the executor.
        """
        super().__init__(update_interval)
        self.config = config
        self.close_type: Optional[CloseType] = None
        self.close_timestamp: Optional[float] = None
        self._strategy: StrategyV2Base = strategy
        self._max_retries = max_retries
        self._current_retries = 0
        self._held_position_orders = []  # Keep track of orders that become held positions
        # Fills that only an event reported, by connector and order ID (see _keep_event_fill). The connector is None
        # for an executor whose configuration names a single one.
        self._event_fills: Dict[Tuple[Optional[str], str], InFlightOrder] = {}
        # The known fee of each fill and whether that is all of it, by connector (as in _event_fills), order ID,
        # trade ID and whether it is in the quote asset (see _known_fee).
        self._fees: Dict[Tuple[Optional[str], str, str, bool], Tuple[Decimal, bool]] = {}
        # The orders that the connector has lost at some time, by connector and order ID (see _was_lost).
        self._lost_orders_seen: Set[Tuple[Optional[str], str]] = set()
        self._last_warning_timestamp: Optional[float] = None
        # The stop of the bot sets this. A running executor then places no order any more, and waits to be stopped.
        self.is_paused: bool = False
        self.connectors = {connector_name: connector for connector_name, connector in strategy.connectors.items() if
                           connector_name in connectors}

        # Event forwarders for different order events
        self._create_buy_order_forwarder = SourceInfoEventForwarder(self.process_order_created_event)
        self._create_sell_order_forwarder = SourceInfoEventForwarder(self.process_order_created_event)
        self._fill_order_forwarder = SourceInfoEventForwarder(self.process_order_filled_event)
        self._complete_buy_order_forwarder = SourceInfoEventForwarder(self._process_completion)
        self._complete_sell_order_forwarder = SourceInfoEventForwarder(self._process_completion)
        self._cancel_order_forwarder = SourceInfoEventForwarder(self.process_order_canceled_event)
        self._failed_order_forwarder = SourceInfoEventForwarder(self.process_order_failed_event)

        # Pairs of market events and their corresponding event forwarders
        self._event_pairs: List[Tuple[MarketEvent, SourceInfoEventForwarder]] = [
            (MarketEvent.OrderCancelled, self._cancel_order_forwarder),
            (MarketEvent.BuyOrderCreated, self._create_buy_order_forwarder),
            (MarketEvent.SellOrderCreated, self._create_sell_order_forwarder),
            (MarketEvent.OrderFilled, self._fill_order_forwarder),
            (MarketEvent.BuyOrderCompleted, self._complete_buy_order_forwarder),
            (MarketEvent.SellOrderCompleted, self._complete_sell_order_forwarder),
            (MarketEvent.OrderFailure, self._failed_order_forwarder),
        ]

    @property
    def status(self):
        """
        Returns the status of the executor.
        """
        return self._status

    @property
    def is_trading(self):
        """
        Returns whether the executor is trading.
        """
        return self.is_active and self.net_pnl_quote != 0

    @property
    def filled_amount_quote(self):
        """
        Returns the filled amount in quote currency.
        """
        return Decimal("0")

    @property
    def is_active(self):
        """
        Returns whether the executor is open or trading.
        """
        return self._status in [RunnableStatus.RUNNING, RunnableStatus.NOT_STARTED]

    @property
    def is_closed(self):
        """
        Returns whether the executor is closed.
        """
        return self._status == RunnableStatus.TERMINATED

    @property
    def executor_info(self) -> ExecutorInfo:
        """
        Returns the executor info.
        """
        def _safe_decimal(value) -> Decimal:
            d = Decimal(str(value))
            return d if d.is_finite() else Decimal("0")

        ei = ExecutorInfo(
            id=self.config.id,
            timestamp=self.config.timestamp,
            type=self.config.type,
            status=self.status,
            close_type=self.close_type,
            close_timestamp=self.close_timestamp,
            config=self.config,
            net_pnl_pct=_safe_decimal(self.net_pnl_pct),
            net_pnl_quote=_safe_decimal(self.net_pnl_quote),
            cum_fees_quote=_safe_decimal(self.cum_fees_quote),
            filled_amount_quote=_safe_decimal(self.filled_amount_quote),
            is_active=self.is_active,
            is_trading=self.is_trading,
            custom_info=self.get_custom_info(),
            controller_id=self.config.controller_id,
        )
        return ei

    def get_custom_info(self) -> Dict:
        """
        Returns the custom info of the executor. Returns an empty dictionary by default, and can be reimplemented
        by subclasses.
        """
        return {}

    @staticmethod
    def is_perpetual_connector(connector_name: str):
        """
        Returns whether the specified connector is a perpetual connector.

        :param connector_name: The name of the connector.
        :return: True if the connector is a perpetual connector, False otherwise.
        """
        return "perpetual" in connector_name.lower()

    @staticmethod
    @lru_cache(maxsize=10)
    def is_amm_connector(exchange: str) -> bool:
        return exchange in sorted(
            AllConnectorSettings.get_gateway_amm_connector_names()
        )

    def start(self):
        """
        Starts the executor and registers the events.
        """
        super().start()
        self.register_events()

    def stop(self):
        """
        Stops the executor and unregisters the events.
        """
        self.close_timestamp = self._strategy.current_timestamp
        super().stop()
        self.unregister_events()

    async def on_start(self):
        """
        Called when the executor is started.
        """
        await self.validate_sufficient_balance()

    def on_stop(self):
        """
        Called when the executor is stopped.
        """
        pass

    async def control_loop(self):
        """
        Override control loop to evaluate max retries after each control task.
        """
        try:
            await self.on_start()
        except Exception as e:
            # on_start() runs before the retry loop below, so an exception here used to
            # escape control_loop altogether and strand the executor: never terminated,
            # so it kept reporting RUNNING/is_active with no close_type, and nothing
            # ticked it again. Close it as FAILED instead, so a startup failure reaches
            # a terminal state and stays visible rather than becoming a silent zombie.
            self.logger().error(f"Executor failed to start: {e}", exc_info=True)
            self.close_type = CloseType.FAILED
            self.stop()
        while not self.terminated.is_set():
            try:
                if not (self.is_paused and self._status == RunnableStatus.RUNNING):
                    await self.control_task()
                    self.evaluate_max_retries()
            except Exception as e:
                self.logger().error(e, exc_info=True)
            finally:
                await asyncio.sleep(self.update_interval)
        self.on_stop()

    def early_stop(self, keep_position: bool = False):
        """
        This method allows strategy to stop the executor early.
        """
        raise NotImplementedError

    def _collect_held_position_orders(self) -> List[Dict]:
        """
        Synchronous snapshot of every order that executed anything, each once: what the
        executor traded, however it ends.

        There is no awaiting and no extra control-loop tick, so that a forced stop at the
        shutdown deadline can convert whatever executed into a position hold. An order counts
        in any state, because after a forced stop nothing records the fills of an open one any
        more. Only what it executed counts: the tracker can call an order filled without having
        a fill of it. An executor reports its orders with _orders_with_fills.
        """
        held = list(self._held_position_orders)
        seen = {order.get("client_order_id") for order in held}
        for tracked in self._orders_with_fills:
            if tracked.executed_amount_base > Decimal("0") and tracked.order_id not in seen:
                seen.add(tracked.order_id)
                held.append(self._order_json_safe(tracked))
        return held

    def _stop_and_hold_fills(self):
        """Stop. If anything has filled, the executor ends as a held position that carries all of it."""
        self._held_position_orders = self._collect_held_position_orders()
        if self._held_position_orders:
            self.close_type = CloseType.POSITION_HOLD
        self.stop()

    def _attach_missed_orders(self):
        """
        Get the connector's order for every order whose creation event was missed (see
        _find_in_tracker), so that a forced stop can cancel it and record what it executed. No
        later poll does that.
        """
        for tracked in self._current_orders:
            self._attach_order(tracked, is_last_chance=True)

    def _cancel_outstanding_orders(self):
        """
        Best-effort cancellation of live orders before a forced stop. Subclasses whose
        cancellation entry point is not ``cancel_open_orders`` override this.
        """
        cancel_open_orders = getattr(self, "cancel_open_orders", None)
        if callable(cancel_open_orders):
            cancel_open_orders()

    def force_stop_with_position_hold(self):
        """
        Terminate immediately, converting whatever has already executed into a
        position hold.

        This is the shutdown-deadline fallback. A normal shutdown lets the control
        loop finish its close/unwind asynchronously; when the orchestrator's budget
        expires the loop is about to lose its market registrations, so the only safe
        move is to stop synchronously and hand any residual exposure to the position
        store for recovery on the next start. Executors with nothing executed are
        closed as FAILED so the abnormal end stays visible.
        """
        try:
            self._attach_missed_orders()
        except Exception:
            self.logger().exception("Failed to look up orders in the connector during forced stop.")
        try:
            self._cancel_outstanding_orders()
        except Exception:
            # The exposure still has to be persisted and the control loop stopped even
            # if shutdown has already made strategy-level cancellation unavailable.
            self.logger().exception("Failed to cancel outstanding orders during forced stop.")
        held_orders = self._collect_held_position_orders()
        self._held_position_orders = held_orders
        self.close_type = CloseType.POSITION_HOLD if held_orders else CloseType.FAILED
        self.stop()

    def evaluate_max_retries(self):
        """
        Evaluates the maximum number of retries to place an order and stops the executor
        if the maximum number of retries is reached. Subclasses can override this method
        to customize the behavior.
        """
        if self._current_retries > self._max_retries:
            self.close_type = CloseType.FAILED
            self.stop()

    def _end_at_retry_limit(self):
        """
        End a running executor that has used up its retries. FAILED means that nothing has filled and nothing can
        fill any more, so an order that still can is cancelled first, and the shutdown waits for it. What has filled
        ends as a held position. An executor that uses this overrides _current_orders and _orders_with_fills.
        """
        self.close_type = CloseType.FAILED
        if self._has_unfinished_orders:
            self._cancel_outstanding_orders()
            self._status = RunnableStatus.SHUTTING_DOWN
        else:
            self._stop_and_hold_fills()

    async def validate_sufficient_balance(self):
        """
        Validates that the executor has sufficient balance to place orders.
        """
        raise NotImplementedError

    @property
    def net_pnl_quote(self) -> Decimal:
        """
        Returns the net profit or loss in quote currency.
        """
        return self.get_net_pnl_quote()

    @property
    def net_pnl_pct(self) -> Decimal:
        """
        Returns the net profit or loss in percentage.
        """
        return self.get_net_pnl_pct()

    @property
    def cum_fees_quote(self) -> Decimal:
        """
        Returns the cumulative fees in quote currency.
        """
        return self.get_cum_fees_quote()

    def get_net_pnl_quote(self) -> Decimal:
        """
        Returns the net profit or loss in quote currency.
        """
        raise NotImplementedError

    def get_net_pnl_pct(self) -> Decimal:
        """
        Returns the net profit or loss in percentage.
        """
        raise NotImplementedError

    def get_cum_fees_quote(self) -> Decimal:
        """
        Returns the cumulative fees in quote currency.
        """
        raise NotImplementedError

    def get_in_flight_order(self, connector_name: str, order_id: str):
        """
        Retrieves an in-flight order from the specified connector using the order ID.

        :param connector_name: The name of the connector.
        :param order_id: The ID of the order.
        :return: The in-flight order.
        """
        return self.connectors[connector_name]._order_tracker.fetch_order(client_order_id=order_id)

    # --- What the executors share about their orders ---
    #
    # The connector decides when an order is finished. The executor only reads its tracker and
    # waits (owner decision D2), and never changes the tracker or an order that belongs to it.
    #
    # An executor that trades on two markets has no connector of its own in its configuration, and
    # names the one of the order in each call.

    @property
    def _connector_order_tracker(self) -> Optional[ClientOrderTracker]:
        return self._order_tracker_of(self.config.connector_name)

    def _order_tracker_of(self, connector_name: Optional[str]) -> Optional[ClientOrderTracker]:
        if connector_name is None:
            return self._connector_order_tracker
        return getattr(self.connectors.get(connector_name), "_order_tracker", None)

    def _find_in_tracker(self, order_id: str, connector_name: Optional[str] = None) -> Optional[InFlightOrder]:
        """
        The connector's order with this ID, or None. It can be active, closed a short time ago, or
        lost: a lost order is only among the lost orders. This reads the tracker and changes nothing.

        It reads all of them once. A closed order expires after a while, and fetch_order, which reads
        the tracker twice, raises an error when that happens in between.
        """
        tracker = self._order_tracker_of(connector_name)
        return None if tracker is None else tracker.all_fillable_orders.get(order_id)

    def _attach_order(self, tracked: TrackedOrder, is_last_chance: bool = False, connector_name: Optional[str] = None):
        """
        Get the connector's order if the creation event was missed, so that its fills are seen and it can be cancelled.
        An order the connector does not find stays: that does not prove that it has ended. One the exchange has not
        confirmed is left for later, as its creation event would do. The connector may not be able to cancel it yet,
        and counts an attempt that fails as an order that was not found.

        :param tracked: One of the orders of this executor.
        :param is_last_chance: Take an order that is not confirmed as well. It can have a fill already.
        :param connector_name: The connector of the order, if the configuration does not name a single one.
        """
        if tracked.order is not None:
            return
        order = self._find_in_tracker(tracked.order_id, connector_name)
        if order is not None and (is_last_chance or order.current_state != OrderState.PENDING_CREATE):
            tracked.order = order

    @property
    def _current_orders(self) -> List[TrackedOrder]:
        """The orders whose end the executor has not dealt with yet. An executor that waits for them overrides this."""
        return []

    @property
    def _has_unfinished_orders(self) -> bool:
        return any(not self._is_finished(tracked) for tracked in self._current_orders)

    def _warn_about_unknown_orders(self):
        """Say which orders are kept although the connector does not follow them, or has lost them."""
        tracker = self._connector_order_tracker
        if tracker is None:
            return
        active = tracker.active_orders
        unknown = [tracked.order_id for tracked in self._current_orders
                   if tracked.order_id not in active and not self._is_finished(tracked)]
        if unknown:
            self._repeat_warning(
                f"Executor {self.config.id} ({self.config.trading_pair} on {self.config.connector_name}): the connector "
                f"has not said whether these orders are still live: {', '.join(unknown)}. Keeping them, without a "
                f"replacement, until the connector does or the bot stops.")

    def _is_lost(self, order_id: str, connector_name: Optional[str] = None) -> bool:
        """
        Whether the connector reported the order as failed only because it could not find it.

        That is not a failure the exchange confirmed. The tracker keeps such an order among
        its lost orders, where it can still fill, and the connector goes on cancelling and
        polling it until the exchange has answered. The event is sent just before the order
        joins the lost orders; at that moment only the number of misses tells.
        """
        tracker = self._order_tracker_of(connector_name)
        is_lost = tracker is not None and (
            order_id in tracker.lost_orders or
            tracker._order_not_found_records.get(order_id, 0) > tracker.lost_order_count_limit)
        if is_lost:
            self._lost_orders_seen.add((connector_name, order_id))
        return is_lost

    def _was_lost(self, order_id: str, connector_name: Optional[str] = None) -> bool:
        """
        Whether the connector has lost the order, also if it has dropped it since. The tracker forgets a dropped order,
        as it forgets one that was completed some time ago, so only the executor can tell the two apart. It knows of a
        loss at once: whatever deals with the event that reports one asks _is_lost, which remembers it. That is the
        failure event, or the completion event (see _process_completion).
        """
        return self._is_lost(order_id, connector_name) or (connector_name, order_id) in self._lost_orders_seen

    def _process_completion(self, event_tag: int, market: ConnectorBase,
                            event: Union[BuyOrderCompletedEvent, SellOrderCompletedEvent]):
        """
        Pass a completion event on to the executor, and remember the order if the connector has just lost it. The
        tracker reports a lost order as completed, and not as failed, if it is nearly filled. It can drop the order
        before the next poll, and an executor need not look at the order when this event arrives.
        """
        self.process_order_completed_event(event_tag, market, event)
        if getattr(self.config, "connector_name", None) is not None:
            self._is_lost(event.order_id)
            return
        for connector_name in self.connectors:
            if self._is_event_of(market, connector_name):
                self._is_lost(event.order_id, connector_name)

    def _is_finished(self, tracked: TrackedOrder, connector_name: Optional[str] = None) -> bool:
        """
        Whether nothing more of the order can fill. InFlightOrder.is_filled does not say so: it
        also answers yes, in any state, for an order that is only nearly complete. A final
        state does not say so either while the order is lost: the tracker waits for the fills of
        an order the exchange calls filled, and can lose the order before it sets that state.
        """
        if tracked.order is None:
            return False
        return self._is_order_complete(tracked, connector_name) or (
            not self._is_lost(tracked.order_id, connector_name)
            and tracked.order.current_state in (
                OrderState.CANCELED, OrderState.FILLED, OrderState.COMPLETED, OrderState.FAILED))

    def _is_event_of(self, market: ConnectorBase, connector_name: str) -> bool:
        """
        Whether an event of this market can be about an order at this connector. The order ID alone does not say so:
        two exchanges can each have given the same one, because some connectors only count up from the time.
        """
        return market is self.connectors.get(connector_name) or \
            not any(market is connector for connector in self.connectors.values())

    def _is_leg_filled(self, orders: List[TrackedOrder], amount: Decimal, connector_name: str) -> bool:
        """
        Whether one side of a trade on two markets is done: the last of its orders is filled, or all of them together
        have filled the amount, and nothing more of the last one can fill.
        """
        tracked = orders[-1]
        if self._order_tracker_of(connector_name) is None:
            return tracked.is_filled
        if not self._is_finished(tracked, connector_name):
            return False
        executed = sum((self._executed_base(order, connector_name) for order in orders), Decimal("0"))
        return (self._is_order_filled(tracked, connector_name)
                or self._is_complete(amount, executed, connector_name, tracked.order.trading_pair))

    def _is_called_filled(self, tracked: TrackedOrder, connector_name: Optional[str] = None) -> bool:
        """
        Whether the exchange has called the order filled, also if a fill of it has not been reported. That does not
        count for an order the connector has lost, not even once it has dropped it: an answer that was under way can
        still set that state, but the order is settled at what is known to have filled.
        """
        if tracked.order is None or self._was_lost(tracked.order_id, connector_name):
            return False
        return tracked.order.current_state in (OrderState.FILLED, OrderState.COMPLETED)

    def _is_order_filled(self, tracked: TrackedOrder, connector_name: Optional[str] = None) -> bool:
        """
        Whether the order needs no other one for a rest: the exchange has called it filled, or what is missing is
        smaller than the quantity step. InFlightOrder.is_filled overlooks more than that in a large order. An order
        that was rounded down to an amount of zero, and rejected, has nothing missing, but it has not filled either.
        """
        return tracked.order is not None and (
            self._is_called_filled(tracked, connector_name)
            or (self._executed_base(tracked, connector_name) > Decimal("0")
                and self._is_order_complete(tracked, connector_name)))

    def _buys_for_a_quote_amount(self, tracked: TrackedOrder, connector_name: str) -> bool:
        order = tracked.order
        return (connector_name in CONNECTORS_THAT_BUY_FOR_A_QUOTE_AMOUNT and order.order_type is OrderType.MARKET
                and order.trade_type is TradeType.BUY)

    def _has_all_fills(self, tracked: TrackedOrder, connector_name: str) -> bool:
        """
        Whether no more trades of a finished order will be reported. An exchange can call an order filled before it
        reports the trades. They can come as long as the connector follows the order, which it does for 30 seconds more.
        After that, what is known is what has filled (see _is_leg_uneven). Only an order that was called filled without a
        single known trade is waited for until the bot stops: it has filled, and nobody knows what.
        """
        if self._order_tracker_of(connector_name) is None or tracked.order is None:
            return True
        if not self._executed_base(tracked, connector_name) > Decimal("0"):
            return not self._is_called_filled(tracked, connector_name)
        if self._find_in_tracker(tracked.order_id, connector_name) is None:
            return True
        if self._buys_for_a_quote_amount(tracked, connector_name):  # it can buy more than was asked for
            return ((tracked.order.is_failure or tracked.order.is_cancelled)
                    and not self._is_lost(tracked.order_id, connector_name))
        return (not self._is_called_filled(tracked, connector_name)
                or isinstance(self.connectors[connector_name], GatewayBase)
                or self._is_order_complete(tracked, connector_name))

    def _is_leg_uneven(self, orders: List[TrackedOrder], amount: Decimal, connector_name: str) -> bool:
        """
        Whether the orders of a finished leg are known to have filled less, or more, than the leg was for. Less: a trade
        was not reported, or the exchange has ended a market order early and calls that filled as well. Nobody can tell
        the two apart. More: a fill of an order that has failed was reported after its replacement was placed. In both
        cases the trade that the leg belongs to is not even. A swap can move a little less, and a purchase for an amount
        of the quote asset buys what that amount pays for, so with one of them nothing is known by the amount.
        """
        known = [tracked for tracked in orders if tracked is not None and tracked.order is not None]
        if not known or self._order_tracker_of(connector_name) is None \
                or isinstance(self.connectors[connector_name], GatewayBase) \
                or any(self._buys_for_a_quote_amount(tracked, connector_name) for tracked in known):
            return False
        executed = sum((self._executed_base(tracked, connector_name) for tracked in known), Decimal("0"))
        trading_pair = known[-1].order.trading_pair
        return not (self._is_complete(amount, executed, connector_name, trading_pair)
                    and self._is_complete(executed, amount, connector_name, trading_pair))

    def _filled_base(self, tracked: TrackedOrder) -> Decimal:
        """
        What of the order no other order may open or close again. It is the whole order once the exchange calls it
        filled (see _is_called_filled).
        """
        executed = self._executed_base(tracked)
        return max(tracked.order.amount, executed) if self._is_called_filled(tracked) else executed

    def _is_order_complete(self, tracked: TrackedOrder, connector_name: Optional[str] = None) -> bool:
        return self._is_complete(tracked.order.amount, self._executed_base(tracked, connector_name),
                                 connector_name, connector_name and tracked.order.trading_pair)

    def _is_complete(self, amount: Decimal, executed_amount: Decimal, connector_name: Optional[str] = None,
                     trading_pair: Optional[str] = None) -> bool:
        """
        Whether the amount is executed, apart from a remainder that cannot fill because it is
        smaller than the smallest quantity step of the trading rules. The rules are those of the market
        in the configuration, unless another one is named.
        """
        missing = amount - executed_amount
        if missing <= Decimal("0"):
            return True
        if executed_amount <= Decimal("0"):
            return False
        try:
            rule = self.get_trading_rules(connector_name or self.config.connector_name,
                                          trading_pair or self.config.trading_pair)
            return missing < Decimal(rule.min_base_amount_increment)
        except (AttributeError, KeyError, TypeError):
            # Gateway has no trading rules, and some rules leave the step out.
            return False

    def _repeat_warning(self, message: str):
        """Log a warning that is due on every poll, but only once in _SHUTDOWN_TIMEOUT_S."""
        now = self._strategy.current_timestamp
        if self._last_warning_timestamp is not None and \
                now - self._last_warning_timestamp < self._SHUTDOWN_TIMEOUT_S:
            return
        self._last_warning_timestamp = now
        self.logger().warning(message)

    @property
    def _orders_with_fills(self) -> List[TrackedOrder]:
        """
        The orders that count towards the executor's fills, each with every fill known of it (see
        _with_event_fills). An executor that uses the fee conversion below overrides this.
        """
        return []

    @property
    def _config_price(self) -> Optional[Decimal]:
        """The price in the configuration, which not every executor calls by the same name."""
        return getattr(self.config, "price", getattr(self.config, "entry_price", None))

    def _order_json_safe(self, tracked: TrackedOrder, connector_name: Optional[str] = None) -> Dict:
        """
        A TrackedOrder whose InFlightOrder was evicted by the connector has order=None;
        fall back to a minimal record instead of raising inside event handlers / shutdown.
        """
        tracked = self._with_event_fills(tracked, connector_name)
        order = tracked.order
        record = None
        try:
            if order is not None:
                record = order.to_json()
        except Exception:
            pass
        if record is None:
            side = order.trade_type if order is not None else self.config.side
            # The configuration of an executor that places several orders has no amount of its own.
            amount = getattr(self.config, "amount", None) or (order.amount if order is not None else None)
            record = {
                "client_order_id": tracked.order_id,
                "exchange_order_id": None,
                "trading_pair": self.config.trading_pair,
                "trade_type": side.name,
                "price": str(self._config_price),
                "amount": str(amount),
                "executed_amount_base": str(tracked.executed_amount_base),
                "executed_amount_quote": str(tracked.executed_amount_quote),
            }
        if order is not None:
            # The position adds up the quote fee, and a Gateway order leaves it out of its JSON. The
            # JSON of any other order has only the part of its fee that could be converted, which is
            # zero for a single fee without a rate. A total that is not known is left out instead,
            # and the part that is known has a name of its own.
            for asset, to_quote in (("base", False), ("quote", True)):
                known, is_complete = self._known_fee(order, to_quote, connector_name)
                record.pop(f"cumulative_fee_paid_{asset}", None)
                if is_complete:
                    record[f"cumulative_fee_paid_{asset}"] = float(known)
                else:
                    record[f"known_fee_paid_{asset}"] = float(known)
                    self.logger().warning(
                        f"The fee of held order {tracked.order_id} is not available in its {asset} asset. "
                        f"The known part of it is {known}.")
        return record

    def _known_fee(self, order: InFlightOrder, to_quote: bool,
                   connector_name: Optional[str] = None) -> Tuple[Decimal, bool]:
        """
        What is known of the fee of the order, in its quote or its base asset, and whether that is
        all of it. A fee without a rate is not available, and not zero.

        A fee is converted once, when its fill is reported (see _convert_new_fees). Neither a later
        rate nor the time of a report changes what a fill has cost, and a fee that had no rate then
        stays unavailable, as it does in the record of the fill.

        :param connector_name: the connector of the order, if the configuration does not name a single one. Two
            exchanges can use the same order ID and the same trade ID.
        """
        known = Decimal("0")
        is_complete = not (isinstance(order, _OrderFromCompletion) and order.is_missing_fills)
        for trade_id, fill in order.order_fills.items():
            key = (connector_name, order.client_order_id, trade_id, to_quote)
            if key not in self._fees:
                self._fees[key] = self._convert_fee(order, fill, to_quote)
            fee, is_whole_fee = self._fees[key]
            known += fee
            is_complete = is_complete and is_whole_fee
        return known, is_complete

    def _known_fees_quote(self, orders: List[TrackedOrder]) -> Decimal:
        """What is known of the fees of these orders. The report and a held position use the same numbers."""
        return sum((self._known_fee(tracked.order, to_quote=True)[0] for tracked in orders if tracked.order),
                   Decimal("0"))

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

    def _convert_new_fees_at(self, connector_name: str, tracked: Optional[TrackedOrder]):
        """
        The same for a fill on one of the two markets of an executor. The order ID does not name the market.

        :param tracked: the executor's order the fill belongs to, or None if it is not one of its orders.
        """
        order = self._with_event_fills(tracked, connector_name).order if tracked is not None else None
        if order is not None:
            self._known_fee(order, to_quote=True, connector_name=connector_name)
            self._known_fee(order, to_quote=False, connector_name=connector_name)

    def _with_event_fills(self, tracked: TrackedOrder, connector_name: Optional[str] = None) -> TrackedOrder:
        """
        The order together with the fills that only an event reported.

        They are added to a copy, because the order itself belongs to the connector's tracker,
        which the executor never changes. A fill the tracker has taken as well counts once.
        """
        event_fills = self._event_fills.get((connector_name, tracked.order_id))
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

    def _executed_base(self, tracked: TrackedOrder, connector_name: Optional[str] = None) -> Decimal:
        return self._with_event_fills(tracked, connector_name).executed_amount_base

    def _order_from_completion(self,
                               event: Union[BuyOrderCompletedEvent, SellOrderCompletedEvent],
                               side: TradeType,
                               position_action: PositionAction) -> InFlightOrder:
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
            trade_type=side,
            price=quote / base if base > Decimal("0") else self._config_price,
            amount=base,
            creation_timestamp=event.timestamp,
            initial_state=OrderState.FILLED,
            leverage=self.config.leverage,
            position=position_action,
        )
        order.executed_amount_base = base
        order.executed_amount_quote = quote
        event_fills = self._event_fills.get((None, event.order_id))
        if event_fills is not None:
            # They are part of the total. Listed here, they are not added to it again.
            order.order_fills.update(event_fills.order_fills)
            order.raise_totals_to_fills()
        return order

    def _keep_event_fill(self,
                         event: OrderFilledEvent,
                         tracked: Optional[TrackedOrder],
                         side: TradeType,
                         position_action: PositionAction,
                         connector_name: Optional[str] = None):
        """
        Keep a fill of one of our orders that the order itself does not have.

        The tracker adds a fill to the order before it reports it. For an order it does not look
        up, or no longer has, a connector can still find the fill in the trade history of the
        exchange, and then it only sends the event. Such a fill is kept in an order of our own,
        even if the executor has never seen the connector's (see _with_event_fills). The trade
        ID keeps the same fill from being added twice.

        :param tracked: the executor's order the fill belongs to, or None if it is not one of its orders.
        :param connector_name: the connector of the order, if the configuration does not name a single one.
        """
        if tracked is None or not event.exchange_trade_id:
            return
        order = tracked.order
        if order is not None and event.exchange_trade_id in order.order_fills:
            return
        exchange_order_id = event.exchange_order_id or None if order is None else order.exchange_order_id
        key = (connector_name, tracked.order_id)
        if key not in self._event_fills:
            self._event_fills[key] = InFlightOrder(
                client_order_id=tracked.order_id,
                exchange_order_id=exchange_order_id,
                trading_pair=event.trading_pair if connector_name else self.config.trading_pair,
                order_type=event.order_type,
                trade_type=side,
                price=event.price,
                amount=getattr(self.config, "amount", event.amount),
                creation_timestamp=event.timestamp,
                initial_state=OrderState.PARTIALLY_FILLED,
                leverage=getattr(self.config, "leverage", 1),
                position=position_action,
            )
        self._event_fills[key].update_with_trade_update(TradeUpdate(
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

    def register_events(self):
        """
        Registers the events with the connectors.
        """
        for connector in self.connectors.values():
            for event_pair in self._event_pairs:
                connector.add_listener(event_pair[0], event_pair[1])

    def unregister_events(self):
        """
        Unregisters the events from the connectors.
        """
        for connector in self.connectors.values():
            for event_pair in self._event_pairs:
                connector.remove_listener(event_pair[0], event_pair[1])

    def adjust_order_candidates(self, exchange: str, order_candidates: List[OrderCandidate]) -> List[OrderCandidate]:
        """
        Adjusts the order candidates based on the budget checker of the specified exchange.
        """
        return self.connectors[exchange].budget_checker.adjust_candidates(order_candidates)

    def place_order(self,
                    connector_name: str,
                    trading_pair: str,
                    order_type: OrderType,
                    side: TradeType,
                    amount: Decimal,
                    position_action: PositionAction = PositionAction.NIL,
                    price=Decimal("NaN"),
                    ):
        """
        Places an order with the specified parameters.

        :param connector_name: The name of the connector.
        :param trading_pair: The trading pair for the order.
        :param order_type: The type of the order.
        :param side: The side of the order (buy or sell).
        :param amount: The amount for the order.
        :param position_action: The position action for the order.
        :param price: The price for the order.
        :return: The result of the order placement.
        """
        if side == TradeType.BUY:
            order_id = self._strategy.buy(connector_name, trading_pair, amount, order_type, price, position_action)
        else:
            order_id = self._strategy.sell(connector_name, trading_pair, amount, order_type, price, position_action)
        # Stage provenance synchronously. Connector order creation is asynchronous, so a
        # direct tracker lookup here usually runs before the InFlightOrder exists and loses
        # the metadata. ExchangePyBase consumes this hand-off when it starts tracking.
        try:
            bot_run_id = None
            try:
                from hummingbot.connector.markets_recorder import MarketsRecorder
                recorder = MarketsRecorder._shared_instance
                if recorder:
                    bot_run_id = recorder._bot_run_id
            except Exception:
                pass
            connector = self.connectors[connector_name]
            connector.set_order_provenance(
                order_id=order_id,
                controller_id=getattr(self.config, 'controller_id', None),
                executor_id=getattr(self.config, 'id', None),
                level_id=getattr(self.config, 'level_id', None) or getattr(self, 'level_id', None),
                bot_run_id=bot_run_id,
            )
        except Exception:
            pass
        return order_id

    def get_price(self, connector_name: str, trading_pair: str, price_type: PriceType = PriceType.MidPrice):
        """
        Retrieves the price for the specified trading pair from the specified connector.

        :param connector_name: The name of the connector.
        :param trading_pair: The trading pair.
        :param price_type: The type of the price.
        :return: The price.
        """
        return self.connectors[connector_name].get_price_by_type(trading_pair, price_type)

    def get_trading_rules(self, connector_name: str, trading_pair: str) -> TradingRule:
        """
        Retrieves the trading rules for the specified trading pair from the specified connector.

        :param connector_name: The name of the connector.
        :param trading_pair: The trading pair.
        :return: The trading rules.
        """
        return self.connectors[connector_name].trading_rules[trading_pair]

    def get_order_book(self, connector_name: str, trading_pair: str):
        """
        Retrieves the order book for the specified trading pair from the specified connector.

        :param connector_name: The name of the connector.
        :param trading_pair: The trading pair.
        :return: The order book.
        """
        return self.connectors[connector_name].get_order_book(connector_name, trading_pair)

    def get_balance(self, connector_name: str, asset: str):
        """
        Retrieves the balance of the specified asset from the specified connector.

        :param connector_name: The name of the connector.
        :param asset: The asset.
        :return: The balance.
        """
        return self.connectors[connector_name].get_balance(asset)

    def get_available_balance(self, connector_name: str, asset: str):
        """
        Retrieves the available balance of the specified asset from the specified connector.

        :param connector_name: The name of the connector.
        :param asset: The asset.
        :return: The available balance.
        """
        return self.connectors[connector_name].get_available_balance(asset)

    def get_active_orders(self, connector_name: str):
        """
        Retrieves the active orders from the specified connector.

        :param connector_name: The name of the connector.
        :return: The active orders.
        """
        return self._strategy.get_active_orders(connector_name)

    def process_order_completed_event(self,
                                      event_tag: int,
                                      market: ConnectorBase,
                                      event: Union[BuyOrderCompletedEvent, SellOrderCompletedEvent]):
        """
        Processes the order completed event. This method should be overridden by subclasses.

        :param event_tag: The event tag.
        :param market: The market where the event occurred.
        :param event: The event.
        """
        pass

    def process_order_created_event(self,
                                    event_tag: int,
                                    market: ConnectorBase,
                                    event: Union[BuyOrderCreatedEvent, SellOrderCreatedEvent]):
        """
        Processes the order created event. This method should be overridden by subclasses.

        :param event_tag: The event tag.
        :param market: The market where the event occurred.
        :param event: The event.
        """
        pass

    def process_order_canceled_event(self,
                                     event_tag: int,
                                     market: ConnectorBase,
                                     event: OrderCancelledEvent):
        """
        Processes the order canceled event. This method should be overridden by subclasses.

        :param event_tag: The event tag.
        :param market: The market where the event occurred.
        :param event: The event.
        """
        pass

    def process_order_filled_event(self,
                                   event_tag: int,
                                   market: ConnectorBase,
                                   event: OrderFilledEvent):
        """
        Processes the order filled event. This method should be overridden by subclasses.

        :param event_tag: The event tag.
        :param market: The market where the event occurred.
        :param event: The event.
        """
        pass

    def process_order_failed_event(self,
                                   event_tag: int,
                                   market: ConnectorBase,
                                   event: MarketOrderFailureEvent):
        """
        Processes the order failed event. This method should be overridden by subclasses.

        :param event_tag: The event tag.
        :param market: The market where the event occurred.
        :param event: The event.
        """
        pass
