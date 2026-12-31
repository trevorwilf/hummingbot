"""One small spot limit buy per test_id in this bot's data folder.

The marker is durable before buy(). A fresh dashboard deployment with an empty
data folder cannot see it and can send again. Never redeploy a used test_id.
"""
import json
import os
from datetime import datetime, timezone
from decimal import Decimal, Inexact, localcontext
from pathlib import Path
from time import monotonic
from typing import Literal

from pydantic import AwareDatetime, ConfigDict, Field, field_serializer, field_validator
from pydantic.json_schema import model_json_schema

from hummingbot import data_path
from hummingbot.connector.utilities.polled_exchange.polled_constants import UNKNOWN_EXCHANGE_ORDER_ID
from hummingbot.connector.utilities.polled_exchange.polled_errors import (
    OrderNotSentError,
    PolledOrderMissingError,
    PolledRefusalError,
)
from hummingbot.connector.utilities.polled_exchange.polled_exchange_base import _PLACING, NoConnectionError
from hummingbot.core.data_type.common import MarketDict, OrderType, TradeType
from hummingbot.core.data_type.in_flight_order import InFlightOrder, OrderState
from hummingbot.core.event.event_forwarder import EventForwarder
from hummingbot.core.event.events import MarketEvent
from hummingbot.strategy_v2.controllers.controller_base import ControllerBase, ControllerConfigBase


class OneOrderTestConfig(ControllerConfigBase):
    model_config = ConfigDict(hide_input_in_errors=True)
    controller_type: Literal["generic"] = "generic"
    controller_name: Literal["one_order_test"] = "one_order_test"
    connector_name: Literal["robinhood", "webull", "crypto_com"] = Field(frozen=True)
    trading_pair: str = Field(pattern=r"^[A-Za-z0-9_]+-USD$", frozen=True)
    amount: Decimal = Field(gt=0, frozen=True)
    limit_price: Decimal = Field(gt=0, frozen=True)
    max_cost_quote: Decimal = Field(default=Decimal("3"), gt=0, le=5, frozen=True)
    min_distance_pct: Decimal = Field(ge=0, lt=100, frozen=True, description="1 means 1% below bid. 0 allows a fill now.")
    send_until: AwareDatetime = Field(frozen=True)
    test_id: str = Field(
        pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,95}$", frozen=True,
        description="Used once in this bot's data folder. A fresh deployment can send again. Never reuse a test_id.")

    @classmethod
    def model_json_schema(cls, *args, **kwargs):
        # BaseClientModel expects a CLI prompt even on the inherited controller fields.
        return model_json_schema(cls, *args, **kwargs)

    @field_validator("send_until", mode="before")
    @classmethod
    def explicit_zone(cls, value):
        # An epoch number would silently acquire UTC.
        if isinstance(value, datetime):
            return value
        if isinstance(value, str):
            return datetime.fromisoformat(value)
        raise ValueError("Use a date and time with an explicit time zone.")

    @field_serializer("send_until")
    def with_zone(self, value):
        return value.isoformat()

    def update_markets(self, markets: MarketDict) -> MarketDict:
        return markets.add_or_update(self.connector_name, self.trading_pair)


def _now():
    return datetime.now(timezone.utc)


class OneOrderTest(ControllerBase):
    _events = (MarketEvent.BuyOrderCreated, MarketEvent.OrderFilled, MarketEvent.BuyOrderCompleted,
               MarketEvent.OrderCancelled, MarketEvent.OrderFailure)

    def __init__(self, config: OneOrderTestConfig, *args, **kwargs):
        super().__init__(config, *args, **kwargs)
        self._spent = False
        self._marker_name = f"one_order_test_{config.test_id}.json"
        self._marker_notice = (
            f"Keep {self._marker_name} in this bot's data folder across restarts. "
            "A fresh deployment can send again. Never redeploy a used test_id.")
        self._path = None
        self._next_order_check = 0.0
        self._waiting_for = set()
        self._state = "waiting"
        self._timeline = []
        self._connector = None
        self._listener = EventForwarder(self._on_event)
        self._client_id = None
        self._sent_at = None
        self._has_id = self._shown = self._ended = False
        self._fills = set()
        self._next_warning = 60

    async def on_start(self):
        self.logger().warning(self._marker_notice)

    def _wait(self, reason):
        self._state = f"waiting for {reason}"
        if reason not in self._waiting_for:
            self._waiting_for.add(reason)
            self.logger().info(self._state)

    def _give_up(self, reason):
        self._spent = True
        self._state = reason
        self.logger().warning(reason)

    def _check(self, connector, own_id=None):
        """Also called after waiting for the request budget. Only our own hold can then be ignored."""
        c = self.config
        if self.terminated.is_set() or c.manual_kill_switch or (self._startup_gate and not self._startup_gate.is_set()):
            return "permission to start"
        if _now() >= c.send_until:
            return "an unexpired send window"
        if (self.market_data_provider.get_connector(c.connector_name) is not connector
                or connector.name != c.connector_name or not connector.is_trading_required or not connector.ready):
            return "the trading connector"
        if connector.is_balance_settling:
            return "a complete account update"
        if (set(connector.in_flight_orders) - {own_id} or set(connector._pending_sends) - {own_id}
                or connector._placing_in_progress - {own_id}
                or connector._order_tracker.lost_orders or connector._damaged_orders):
            return "no open or unresolved orders"
        if c.trading_pair not in connector.trading_rules:
            return "a trading rule for the pair"
        quote = connector._orderbook_ds.quote_to_show(c.trading_pair)
        if quote is None or not quote.book.is_good:
            return "a fresh bid"
        try:
            terms = connector._price_and_amount_to_send(c.trading_pair, OrderType.LIMIT, c.limit_price, c.amount)
        except OrderNotSentError as error:
            # This local check reports only the rule, quote or permission that blocked the order.
            return f"the connector to allow the order. {error}"
        if terms != (c.limit_price, c.amount):
            return "exact price and amount steps"
        if connector._default_fee_percent is None:
            return "a known fee"
        order = InFlightOrder(own_id or "", c.trading_pair, OrderType.LIMIT, TradeType.BUY, c.amount, 0, c.limit_price)
        with localcontext() as ctx:
            ctx.prec = 60
            ctx.traps[Inexact] = True
            if c.min_distance_pct and 100 * c.limit_price > quote.book._best_bid * (100 - c.min_distance_pct):
                return "the minimum distance below the bid"
            # Use the same worst-case taker fee (including the default floor) as the saved hold.
            token, cost = connector._new_hold(order)
            if not cost.is_finite() or not 0 < cost <= min(c.max_cost_quote, 5):
                return "a cost including fees within the cap"
        if own_id is None:
            available = connector.get_available_balance(token)
            if not available.is_finite() or available < cost:
                return "sufficient available funds"
        # At dispatch the connector itself rechecks funds excluding this order's saved hold.

    def _claim(self):
        c = self.config
        terms = c.model_dump(mode="json", include={
            "test_id", "connector_name", "trading_pair", "amount", "limit_price",
            "max_cost_quote", "min_distance_pct", "send_until"})
        with self._path.open("x", encoding="utf-8") as file:
            json.dump(dict(terms, created_at=_now().isoformat()), file)
            file.flush()
            os.fsync(file.fileno())
        if os.name == "posix":
            directory = os.open(self._path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)

    async def control_task(self):
        if self._spent:
            # A fill can be booked even when the rest of the report is incomplete.
            if self._sent_at is not None and not self._shown and not self._fills and not self._ended:
                elapsed = monotonic() - self._sent_at
                if elapsed >= self._next_warning:
                    self._next_warning = elapsed + 60
                    self.logger().warning(f"+{elapsed:.1f}s No order status from the exchange yet.")
            return
        c = self.config
        if self._path is None:
            # A restart with an open order should not even poll the open-order lists.
            # Exclusive creation below decides races between two starts.
            try:
                self._path = Path(data_path()) / self._marker_name
                if self._path.exists() or self._path.is_symlink():
                    return self._give_up("test_id already used")
            except Exception:
                return self._give_up("could not check test_id")
        if _now() >= c.send_until:
            return self._give_up("send window closed")
        if monotonic() < self._next_order_check:
            return
        try:
            connector = self.market_data_provider.get_connector(c.connector_name)
            reason = self._check(connector)
            if reason:
                return self._wait(reason)
            # Robinhood shares reads with quotes and network checks. Budget one poll interval
            # per pair for a full scan, even if a read fails. Never send from a cached list.
            pairs = sorted(set(connector.trading_pairs) | {c.trading_pair})
            self._next_order_check = monotonic() + len(pairs) * connector.ORDER_POLL_INTERVAL
            for pair in pairs:
                if await connector.open_order_ids_on_exchange(pair):
                    return self._wait("no open orders on the exchange")
            if self._spent:
                return
            reason = self._check(connector)
            if reason:
                return self._wait(reason)
        except Exception as error:
            return self._wait(f"complete connector and open order information ({type(error).__name__})")

        self._spent = True  # No path back, even on a failed write or an exception from buy.
        try:
            self._claim()
        except FileExistsError:
            return self._give_up("test_id already used")
        except Exception:
            self._state = "could not save test_id"
            self.logger().error(self._state)
            return
        try:
            if self._check(connector):
                return self._give_up("conditions changed while saving, no order sent")
            self._listen(connector)
            self._state = "awaiting dispatch"
            self._client_id = connector.buy(c.trading_pair, c.amount, OrderType.LIMIT, c.limit_price)
        except Exception:
            self.stop_awaiting_late_fills()
            self._state = "dispatch outcome unknown"
            self.logger().error(self._state)

    def _listen(self, connector):
        # This version has no event for dispatch after throttling, or for an OPEN report
        # that leaves an already OPEN order unchanged. Observe those two instance callbacks.
        self._connections = connector._web_assistants_factory._connections_factory
        self._check_request = self._connections._check_before_sending
        self._apply = connector._apply_snapshot
        self._connector = connector
        for event in self._events:
            connector.add_listener(event, self._listener)
        self._connections._check_before_sending = self._before_send
        connector._apply_snapshot = self._on_report

    def _before_send(self, request):
        placing = _PLACING.get()
        if placing is None or placing.order.client_order_id != self._client_id:
            return self._check_request(request)
        c = self.config
        try:
            allowed = (self._sent_at is None and (placing.order.price, placing.order.amount) == (c.limit_price, c.amount)
                       and not self._check(self._connector, self._client_id) and _now() < c.send_until)
        except Exception:
            allowed = False
        if not allowed:
            raise OrderNotSentError("The one order test no longer allows this request.")
        self._check_request(request)
        self._connections._check_before_sending = self._check_request
        self._sent_at = monotonic()  # Dispatch to HTTP. A connection failure can still prove nothing left.
        self._record(f"sent {self._client_id}")

    def _on_report(self, order, snapshot):
        self._apply(order, snapshot)
        if (order.client_order_id == self._client_id and not self._shown
                and order.current_state in (OrderState.OPEN, OrderState.PARTIALLY_FILLED)):
            self._connector._apply_snapshot = self._apply
            self._note_id(order)
            self._shown = True
            self._record("open on exchange")
            self._state = order.current_state.name

    def _note_id(self, order):
        if not self._has_id and order.exchange_order_id not in (None, "", UNKNOWN_EXCHANGE_ORDER_ID):
            self._has_id = True
            self._record("exchange order id received")

    def _on_event(self, event):
        if event.order_id != self._client_id or self._ended:
            return
        order = self._connector.in_flight_orders[self._client_id]
        self._note_id(order)
        if order.exchange_order_id == UNKNOWN_EXCHANGE_ORDER_ID:
            self._state = "outcome unknown"
        for trade_id, fill in order.order_fills.items():
            if trade_id not in self._fills:
                self._fills.add(trade_id)
                fee, = fill.fee.flat_fees
                estimate = " estimated" if fill.source_channel == self._connector._FILL_SOURCE_WITH_ESTIMATED_FEE else ""
                self._record(f"fill {fill.fill_base_amount:f} at {fill.fill_price:f} fee {fee.amount:f} {fee.token}{estimate}")
                self._state = "PARTIALLY_FILLED"
        if order.current_state in (OrderState.FILLED, OrderState.CANCELED, OrderState.FAILED):
            self._ended = True
            end = order.current_state.name
            if order.current_state is OrderState.FAILED:
                end = {
                    PolledOrderMissingError.__name__: "missing",
                    OrderNotSentError.__name__: "not sent",
                    NoConnectionError.__name__: "not sent (no connection)",
                    PolledRefusalError.__name__: "refused",
                }.get(event.error_type, "FAILED")
            self._record(f"ended {end}")
            self.stop_awaiting_late_fills()

    def stop_awaiting_late_fills(self):
        if self._connector is not None:
            for event in self._events:
                self._connector.remove_listener(event, self._listener)
            if self._connections._check_before_sending == self._before_send:
                self._connections._check_before_sending = self._check_request
            if self._connector._apply_snapshot == self._on_report:
                self._connector._apply_snapshot = self._apply
            self._connector = None

    def _record(self, state):
        self._state = state
        elapsed = 0 if self._sent_at is None else monotonic() - self._sent_at
        line = f"+{elapsed:.1f}s {state}"
        self._timeline.append(line)
        self.logger().info(line)

    def to_format_status(self):
        c = self.config
        return [f"{c.test_id} {c.connector_name} {c.trading_pair} LIMIT BUY {c.amount} at {c.limit_price}",
                f"max cost {c.max_cost_quote} including fees, distance {c.min_distance_pct}%, until {c.send_until.isoformat()}",
                self._marker_notice, f"State {self._state}", *self._timeline]
