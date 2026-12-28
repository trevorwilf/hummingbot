import asyncio
import copy
import hashlib
import inspect
import json
import math
import re
import time
import uuid
from abc import abstractmethod
from collections import Counter
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, fields, replace
from decimal import Context, Decimal
from fractions import Fraction
from typing import AbstractSet, Any, Awaitable, Callable, Dict, Iterator, List, NamedTuple, Optional, Set, Tuple
from weakref import WeakValueDictionary

import aiohttp

from hummingbot.connector.client_order_tracker import ClientOrderTracker
from hummingbot.connector.constants import s_decimal_NaN
from hummingbot.connector.exchange_py_base import ExchangePyBase
from hummingbot.connector.utilities.polled_exchange import polled_constants as CONSTANTS
from hummingbot.connector.utilities.polled_exchange.polled_errors import (
    OrderNotSentError,
    PolledAnswerIncompleteError,
    PolledAuthError,
    PolledRefusalError,
)
from hummingbot.connector.utilities.polled_exchange.polled_order_book_data_source import (
    PolledBook,
    PolledOrderBookTracker,
    PolledQuote,
    _is_positive,
)
from hummingbot.core.data_type.common import OrderType, TradeType
from hummingbot.core.data_type.in_flight_order import InFlightOrder, OrderState, OrderUpdate, TradeUpdate
from hummingbot.core.data_type.trade_fee import TokenAmount, TradeFeeBase
from hummingbot.core.utils.async_utils import safe_ensure_future
from hummingbot.core.web_assistant.connections.connections_factory import ConnectionsFactory
from hummingbot.core.web_assistant.connections.data_types import RESTMethod, RESTRequest, RESTResponse
from hummingbot.core.web_assistant.connections.rest_connection import RESTConnection

_NO_EXCHANGE_ORDER_ID = (None, "", CONSTANTS.UNKNOWN_EXCHANGE_ORDER_ID)
_FINAL_STATES = (OrderState.FILLED, OrderState.CANCELED, OrderState.FAILED)
_SNAPSHOT_STATES = (OrderState.OPEN, OrderState.PARTIALLY_FILLED, *_FINAL_STATES)
_PROVENANCE = ("controller_id", "executor_id", "level_id", "bot_run_id")  # of an order: who has started it
# What the exchange says about an order is not used if one of its numbers has more than that. So any two of them can be
# compared exactly.
_MAX_REPORT_DECIMAL_PLACES = 18
_MAX_REPORT_DIGITS = 27
# For the difference of two of them, which has 46 digits at most. Decimal counts with 28 otherwise and rounds what has more.
_EXACT = Context(prec=60)
# The recorder writes the price and the amount of an order and of a fill as whole millionths, into columns of 64 bits.
_MAX_RECORDED_NUMBER = Decimal(2 ** 63 - 1) / 10 ** 6
_LAST_TIME = 253_402_300_799  # the last second of the year 9999


def _is_time(value: Any) -> bool:
    """
    For the time of an update, in seconds. A text is none, and neither is a number that no calendar has. JSON can say one
    that is too large for a float, and whoever counts with that gets an error. So it is only compared here.
    """
    return type(value) in (int, float) and 0 <= value <= _LAST_TIME


def _is_number(value: Any) -> bool:
    return isinstance(value, Decimal) and value.is_finite()


def _has_few_digits(number: Decimal) -> bool:
    """
    Whether a number of a report is within the limits. Zeros at the end of the decimal places do not count, because they say
    nothing. Not by Decimal.normalize(), which rounds, and not by the plain text: that of 1E+999999999 is a gigabyte.
    """
    if number == 0:
        return True
    _, digits, exponent = number.as_tuple()
    significant = "".join(map(str, digits)).rstrip("0")
    exponent += len(digits) - len(significant)
    return -exponent <= _MAX_REPORT_DECIMAL_PLACES and len(significant) + max(exponent, 0) <= _MAX_REPORT_DIGITS


def _comparable(value: Any) -> Any:
    """
    One part of a report, for the comparison with the same part of another report. A NaN is not equal to itself, and to
    compare a signaling one is an error. So what is no finite number is compared by its text.
    """
    is_finite = value.is_finite() if isinstance(value, Decimal) else not isinstance(value, float) or math.isfinite(value)
    return value if is_finite else str(value)


def _is_text(value: Any) -> bool:
    """For an exchange order id. Not every database takes a text with characters that cannot be printed."""
    return isinstance(value, str) and value.isprintable() and value.strip() != ""


def _is_exchange_order_id(value: Any) -> bool:
    return _is_text(value) and value not in _NO_EXCHANGE_ORDER_ID


def _can_be_recorded(order: InFlightOrder) -> bool:
    """
    For what an order gets here, not for a saved one: that is judged by its fingerprint alone. The recorder writes these
    texts into columns of their own, with the order and with each fill. JSON can say half a character and the character
    zero, but not every database takes them there, and none takes a list. The fills could not be recorded then.
    """
    texts = (order.client_order_id, order.trading_pair, *(getattr(order, name) for name in _PROVENANCE))
    try:
        return not any(text is not None and b"\0" in str.encode(text) for text in texts)
    except (TypeError, UnicodeEncodeError):  # it is no text, or has half a character
        return False


def _to_keep(saved_order: Any) -> Any:
    """
    A damaged order in the form in which it is saved again: as it is. Only one that has a NaN or an infinity that is no
    text becomes the text of its JSON as a whole. The recorder writes null for such a number, and null can be right where
    the number was wrong: the order would come back as a sound one. A text never does.
    """
    try:
        json.dumps(saved_order, allow_nan=False)
    except ValueError:
        return json.dumps(saved_order)
    return copy.deepcopy(saved_order)


def _pair_of_kept(saved_order: Any) -> Any:
    """The pair of a damaged order, None if it does not say one. See _to_keep for the text."""
    if isinstance(saved_order, str):
        try:
            saved_order = json.loads(saved_order)
        except ValueError:
            return None
    return saved_order.get("trading_pair") if isinstance(saved_order, dict) else None


class _UnseenKey(str):
    """
    A key that is written like any other text, but that nobody finds who looks for this text. See tracking_states.
    """

    __hash__ = object.__hash__

    def __eq__(self, other: Any) -> bool:
        return self is other


class _Placing:
    """How far the placing of one order has come. The hook that sends it and each task that it starts have the same one."""

    def __init__(self, order: InFlightOrder):
        self.order = order
        self.has_left = False  # the request that places the order
        self.is_followed = False  # whether another request has begun after that one

    def begin_request(self):
        """For each request, before anything can go wrong with it."""
        self.is_followed = self.has_left


# None in every task that does not place an order. See _check_before_sending.
_PLACING: ContextVar[Optional[_Placing]] = ContextVar("placing", default=None)

# None in every task that does not ask about orders. Otherwise each HTTP 429 leaves in this list until when, by
# time.monotonic(), the exchange wants to have no request. See _ask_about_orders.
_WAITS: ContextVar[Optional[List[float]]] = ContextVar("waits", default=None)
_LONGEST_WAIT = 300.0  # whatever the exchange says: nobody would see what happens to the orders for longer

# Errors of a request that never left, because there was no connection to send it on.
_NOT_SENT_ERRORS = (
    aiohttp.ClientConnectorError,
    getattr(aiohttp, "ConnectionTimeoutError", aiohttp.ClientConnectorError),  # since aiohttp 3.10
)


def _seconds_to_wait(retry_after: Optional[str]) -> float:
    """
    What the header Retry-After says, zero if it is not there or is no whole number of seconds. It can be a date too, but
    then only the clock of the exchange would say how long that is.
    """
    is_number = retry_after is not None and re.fullmatch(r"[0-9]{1,9}", retry_after) is not None
    return min(float(retry_after), _LONGEST_WAIT) if is_number else 0.0


class NoConnectionError(ConnectionError):
    """There was no connection to the exchange, so the request never left. Only the base class raises it."""


class _ConnectionWithoutRedirects(RESTConnection):
    """
    aiohttp follows a redirect by itself. With HTTP 307 and 308 it sends the whole request once more, so an order would be
    placed twice, and the headers with the key would go to another address. So no request follows one here.
    """

    def __init__(self, aiohttp_client_session: aiohttp.ClientSession,
                 check_before_sending: Callable[[RESTRequest], None]):
        super().__init__(aiohttp_client_session)
        self._check_before_sending = check_before_sending

    async def call(self, request: RESTRequest) -> RESTResponse:
        self._check_before_sending(request)
        aiohttp_resp = await self._client_session.request(
            method=request.method.value, url=request.url, params=request.params, data=request.data,
            headers=request.headers, allow_redirects=False)
        if 300 <= aiohttp_resp.status < 400:
            aiohttp_resp.release()
            raise PolledAnswerIncompleteError(
                f"The exchange sent the request on to another address (HTTP {aiohttp_resp.status}).")
        waits = _WAITS.get()
        if waits is not None and aiohttp_resp.status == 429:
            # The status line and the headers say it all. The body can come late or never, so nobody waits for it.
            waits.append(time.monotonic() + _seconds_to_wait(aiohttp_resp.headers.get("Retry-After")))
            aiohttp_resp.close()
            raise PolledRefusalError(429, "", "There were too many requests.")
        return await self._build_resp(aiohttp_resp)


class _ConnectionsWithoutRedirects:
    """The connections of the factory that all connectors share, with the same session."""

    def __init__(self, connections_factory: ConnectionsFactory, check_before_sending: Callable[[RESTRequest], None]):
        self._connections_factory = connections_factory
        self._check_before_sending = check_before_sending

    async def get_rest_connection(self) -> RESTConnection:
        client_session = await self._connections_factory._get_shared_client()
        return _ConnectionWithoutRedirects(client_session, self._check_before_sending)

    async def close(self):
        await self._connections_factory.close()


@dataclass(frozen=True)
class PolledOrderSnapshot:
    """
    What the exchange says about one order at one moment. The amounts are running totals: they count everything that has
    filled since the order was placed. What the exchange does not say is None, never zero.

    state is the one that the list of the exchange class has for the word of the exchange, None for a word that is not in it.
    cumulative_quote is the value of all fills without the fee. A class whose exchange says only the average price works it
    out from that. average_price is that of the fills too: None or zero as long as there are none, whatever the exchange
    writes there. cumulative_fee is below zero if the exchange has paid something. update_time is in seconds.

    A report with more digits than _has_few_digits allows is not used. So a class that divides to get one of the numbers, as
    for an average price, has to round it. And Decimal takes the true of JSON for 1. So a class has to look whether a number
    is one before it makes a Decimal of it.
    """
    client_order_id: Optional[str]
    exchange_order_id: Optional[str]
    trading_pair: str
    is_buy: Optional[bool]
    state: Optional[OrderState]
    cumulative_base: Optional[Decimal]
    cumulative_quote: Optional[Decimal]
    average_price: Optional[Decimal]
    cumulative_fee: Optional[Decimal]
    fee_token: Optional[str]
    update_time: Optional[float]

    def __post_init__(self):
        """
        JSON can have a list or a number where an id should be. That is the id of no order. It becomes the empty text, which
        is not the id of an order either, but can be looked up and compared like any other. So it spoils this report only.
        """
        for name in ("client_order_id", "exchange_order_id"):
            if not isinstance(getattr(self, name), (str, type(None))):
                object.__setattr__(self, name, "")

    def says_the_same_as(self, other: "PolledOrderSnapshot") -> bool:
        """Two reports are compared before anybody has looked at their numbers. So never by ==, see _comparable."""
        return all(
            _comparable(getattr(self, part.name)) == _comparable(getattr(other, part.name)) for part in fields(self))


class _BookedReport(NamedTuple):
    """
    What the exchange had said about an order when its last fill was booked: the running totals of that report. The next
    fill is the difference between a new report and this one, and nothing else. None is what the exchange did not say. An
    order that has no fill yet has zero for all, so its first fill is all that the first report says.

    It is saved as texts. Decimal reads and writes each of them without a change.
    """
    base: Decimal = Decimal(0)
    quote: Optional[Decimal] = Decimal(0)
    fee: Optional[Decimal] = Decimal(0)
    fee_token: Optional[str] = None

    @classmethod
    def of(cls, snapshot: PolledOrderSnapshot) -> "_BookedReport":
        """A fee without its token, or one that is no number, is not known."""
        says_fee = _is_number(snapshot.cumulative_fee) and _is_text(snapshot.fee_token)
        return cls(
            base=snapshot.cumulative_base, quote=snapshot.cumulative_quote,
            fee=snapshot.cumulative_fee if says_fee else None, fee_token=snapshot.fee_token if says_fee else None)

    @classmethod
    def from_texts(cls, texts: List[Optional[str]]) -> "_BookedReport":
        base, quote, fee, fee_token = texts
        return cls(
            base=Decimal(base), quote=None if quote is None else Decimal(quote), fee=None if fee is None else Decimal(fee),
            fee_token=fee_token)

    def to_texts(self) -> List[Optional[str]]:
        return [None if part is None else str(part) for part in self]

    def fee_until(self, later: "_BookedReport") -> Optional[Decimal]:
        """
        What the fee has risen by. None if one of the two reports does not say it, or if they say it in two tokens. Only the
        zero from before the first fill is without a token.
        """
        if self.fee is None or later.fee is None or self.fee_token not in (None, later.fee_token):
            return None
        return _EXACT.subtract(later.fee, self.fee)


class PolledOrderTracker(ClientOrderTracker):
    """
    An order is open from the answer to its placing on, and only until something else is known of it. That answer can come
    after a status request has found fills of the order, or its end. An order that has ended stays as it ended, whatever
    comes later.
    """

    def __init__(self, connector: ExchangePyBase, lost_order_count_limit: int = 3):
        super().__init__(connector, lost_order_count_limit)
        # By client order id. One is there as long as an update of the order is being applied, or waits for that.
        self._update_locks: "WeakValueDictionary[str, asyncio.Lock]" = WeakValueDictionary()
        self._orders_being_read: Dict[str, InFlightOrder] = {}  # see keep_while_read

    @contextmanager
    def keep_while_read(self, orders: List[InFlightOrder]) -> Iterator[None]:
        """
        What the exchange says about these orders is applied only when all of it has been read. The base class forgets an
        order some time after its end, and then the last fill of one that has ended meanwhile would be lost. So these stay
        in the cache for as long as this takes. Only for who has the _reconcile_lock, so there is one at a time.

        An order that is forgotten already does not come back: what was booked of it is forgotten too.

        Only at the end of this is it certain what the fee of one that has ended was. See _name_fees_of_ended_orders.
        """
        fillable = self.all_fillable_orders
        self._orders_being_read = {
            order.client_order_id: order for order in orders if order.client_order_id in fillable}
        try:
            yield
        finally:
            self._orders_being_read = {}
            self._connector._name_fees_of_ended_orders()

    @property
    def cached_orders(self) -> Dict[str, InFlightOrder]:
        """Those that have ended. A lost one has not, and is in a list of its own."""
        there = self.all_updatable_orders
        ended = {order_id: order for order_id, order in self._orders_being_read.items() if order_id not in there}
        return {**ended, **super().cached_orders}

    @property
    def orders_in_progress(self) -> Dict[str, InFlightOrder]:
        """
        The orders whose next report is still to come: all that have not ended, and those that are just being read. A report
        can be about more than these: about each order that can still take a fill, see all_fillable_orders.
        """
        return {**self._orders_being_read, **self.all_updatable_orders}

    # Never by the text for an unknown exchange order id: more than one order can have it.

    def fetch_order(self, client_order_id: Optional[str] = None,
                    exchange_order_id: Optional[str] = None) -> Optional[InFlightOrder]:
        is_known = exchange_order_id not in _NO_EXCHANGE_ORDER_ID
        return super().fetch_order(client_order_id, exchange_order_id if is_known else None)

    def fetch_lost_order(self, client_order_id: Optional[str] = None,
                         exchange_order_id: Optional[str] = None) -> Optional[InFlightOrder]:
        is_known = exchange_order_id not in _NO_EXCHANGE_ORDER_ID
        return super().fetch_lost_order(client_order_id, exchange_order_id if is_known else None)

    def report_creation(self, order: InFlightOrder):
        """
        Before the first fill of an order, and before its end. Both can become known before its placing is answered, or when
        that was not answered before the bot was stopped. The base class would report the creation only after the fill, and
        never if the order was cancelled or has failed: the recorder would have a fill without its order, and nothing about
        the end. Such an order can still get a fill after its end, and that one needs the order too.
        """
        if order.is_pending_create:
            order.update_with_order_update(OrderUpdate(
                client_order_id=order.client_order_id, trading_pair=order.trading_pair,
                update_timestamp=order.last_update_timestamp, new_state=OrderState.OPEN))
            self._trigger_order_creation(order, OrderState.PENDING_CREATE, OrderState.OPEN)

    def process_order_update(self, order_update: OrderUpdate):
        return safe_ensure_future(self._process_and_save(order_update))

    async def _process_and_save(self, order_update: OrderUpdate):
        """
        The recorder saves the orders when one was created, and when one that was created has filled or ends. It does so
        before the order is gone from here. So an order that ends without a creation, because it was never sent or was
        refused, is still in the saved state, and would come back after a restart. So would a failed one, as a lost order.
        That is why both are saved once more.

        Nobody hears of it either if the exchange order id of a created order becomes known only now. So that is saved too.

        An order that process_order_not_found has just declared lost does not come this way: it has to stay saved.

        An update can say only the exchange order id. From here on it has the client order id too.

        What has filled is not undone by the refusal of the rest. So an order that the exchange has refused after a fill was
        cancelled, wherever the update comes from. It has failed only if nothing of it is booked.
        """
        if not order_update.client_order_id:
            by_exchange_id = None, order_update.exchange_order_id
            named = self.fetch_order(*by_exchange_id) or self.fetch_lost_order(*by_exchange_id)
            if named is not None:
                order_update = order_update._replace(client_order_id=named.client_order_id)
        booked = self._connector._booked_base(order_update.client_order_id)
        if order_update.new_state is OrderState.FAILED and booked > 0:
            order_update = order_update._replace(new_state=OrderState.CANCELED)
        order = self.all_updatable_orders.get(order_update.client_order_id)
        was_created = order is not None and not order.is_pending_create
        id_before = None if order is None else order.exchange_order_id
        await self._process_order_update(order_update)
        has_ended = order_update.client_order_id not in self.all_updatable_orders
        if has_ended:
            self._connector._refused_orders.discard(order_update.client_order_id)
            self._connector._name_fees_of_ended_orders()
        if order is not None:
            is_end_to_save = has_ended and (order.is_failure or not was_created)
            is_id_to_save = was_created and order.exchange_order_id != id_before
            if is_end_to_save or is_id_to_save:
                self._connector._commit_tracking_states()
        self._connector._ask_for_balances_if_a_hold_can_end()

    async def _process_order_update(self, order_update: OrderUpdate):
        """
        The base class lets a FILLED order wait some seconds for its last fills, and does not look at its state again after
        that. So the updates of one order are applied one after the other, in the order in which they came: the first end
        counts. The fills themselves do not come this way, and an exchange order id does not wait either.

        An update whose exchange order id belongs to another order, or is a second one for this order, is not used at all:
        nobody knows which of the two orders it is about. So it is if two orders were saved with one id, and the update has
        that one, with a client order id or without. For FILLED see _is_filled_too_early.

        No update takes an order back to a state from before. Who asks for its state while its placing is under way gets
        PENDING_CREATE, and can hand that on much later. The order would be reported as created once more then.

        The base class reports no creation with a cancel, a failure or a cancel that is under way. So that comes first here,
        unless the exchange does not have the order for certain: nobody hears then that it was created.

        Once the clock of the bot has let go of the connector, the base class has no time for its updates. The order would be
        saved without one.
        """
        if not _is_time(order_update.update_timestamp):
            order_update = order_update._replace(update_timestamp=self._connector._time())
        order = self.fetch_order(order_update.client_order_id, order_update.exchange_order_id)
        named = order or self.fetch_lost_order(order_update.client_order_id, order_update.exchange_order_id)
        if named is not None and order_update.exchange_order_id not in _NO_EXCHANGE_ORDER_ID:
            try:
                self._connector._enter_exchange_order_id(
                    order_update.client_order_id or named.client_order_id, order_update.exchange_order_id)
            except PolledAnswerIncompleteError as error:
                self._connector.logger().error(f"An update of order {named.client_order_id} is not used. {error}")
                return
            if named.exchange_order_id in _NO_EXCHANGE_ORDER_ID:
                named.update_exchange_order_id(order_update.exchange_order_id)
        if order is None:
            if named is None or not self._is_filled_too_early(named, order_update):
                await super()._process_order_update(order_update)
            return
        lock = self._update_locks.setdefault(order.client_order_id, asyncio.Lock())
        async with lock:
            if order.current_state in _FINAL_STATES:
                return
            if order_update.new_state in (OrderState.PENDING_CREATE, OrderState.OPEN) and not order.is_pending_create:
                return
            if self._is_filled_too_early(order, order_update):
                return
            if (order_update.new_state in (OrderState.CANCELED, OrderState.FAILED, OrderState.PENDING_CANCEL)
                    and self._connector._may_be_on_exchange(order.client_order_id)):
                self.report_creation(order)
            await super()._process_order_update(order_update)

    def _is_filled_too_early(self, order: InFlightOrder, order_update: OrderUpdate) -> bool:
        """
        An order is filled only when the last booked report says its whole amount, wherever the update comes from. Otherwise
        nobody would ask for it any more, and the fills that are missing would never be booked. So it goes on.
        """
        if (order_update.new_state is not OrderState.FILLED
                or self._connector._booked_base(order.client_order_id) == order.amount):
            return False
        self._connector.logger().error(
            f"An update calls order {order.client_order_id} filled, but less than its amount is booked. It stays open.")
        return True

    def _trigger_order_completion(self, tracked_order: InFlightOrder, order_update: Optional[OrderUpdate] = None):
        """
        The base class reports a failed order as complete if its fills come close to its amount. Here that can only be one
        that process_order_not_found declares lost, see _process_and_save. Its last fill is still missing, so it has failed
        for all who hear of it, like any other lost order.
        """
        if not tracked_order.is_failure:
            super()._trigger_order_completion(tracked_order, order_update)
            return
        self._trigger_failure_event(tracked_order, order_update)
        self.logger().info(f"Order {tracked_order.client_order_id} has failed. Order Update: {order_update}")
        self.stop_tracking_order(tracked_order.client_order_id)


class PolledExchangeBase(ExchangePyBase):
    """An exchange that is only asked, never listened to: no stream for the prices, and none for the account."""

    ORDER_POLL_INTERVAL = CONSTANTS.ORDER_POLL_INTERVAL
    QUOTE_POLL_INTERVAL = CONSTANTS.QUOTE_POLL_INTERVAL
    BALANCE_POLL_INTERVAL = CONSTANTS.BALANCE_POLL_INTERVAL
    # What an order holds is saved with the order itself, under this key.
    _HOLD_STATE_KEY = "polled_hold"
    # So is the last report of the exchange that was booked, if there is one. See _BookedReport.
    _REPORT_STATE_KEY = "polled_report"
    # So is what the fee has risen by since then, if it has. See _name_fees_of_ended_orders.
    _FEE_STATE_KEY = "polled_fee_without_fill"
    # And so is its fingerprint. The recorder works out its own fee totals anew at each save, so those are not in it. See
    # _fingerprint.
    _FINGERPRINT_STATE_KEY = "polled_fingerprint"
    _NOT_IN_FINGERPRINT = (_FINGERPRINT_STATE_KEY, "cumulative_fee_paid_base", "cumulative_fee_paid_quote")
    # True: the order books have the best bid and the best ask only, with an amount that says nothing.
    ORDER_BOOK_IS_BEST_PRICES_ONLY = False
    # True: without keys there are no prices either.
    MARKET_DATA_NEEDS_KEYS = False
    # True: an order can be cancelled before its exchange order id is known.
    CAN_CANCEL_BY_CLIENT_ORDER_ID = False
    # Where a fill comes from, as it is recorded with it. The second one marks a fee that the exchange has not said.
    _FILL_SOURCE = "rest_poll"
    _FILL_SOURCE_WITH_ESTIMATED_FEE = "rest_poll (fee estimated)"

    def __init__(self,
                 balance_asset_limit: Optional[Dict[str, Dict[str, Decimal]]] = None,
                 rate_limits_share_pct: Decimal = Decimal("100")):
        self._last_quotes: Dict[str, PolledQuote] = {}  # each price of a pair comes from the one quote it has here
        self._quote_requests = 0  # how many there were
        self._removed_at: Dict[str, int] = {}  # how many there were when this pair was removed
        self._has_read_balances = False
        self._has_read_rules = False
        self._pairs_being_added: Dict[str, asyncio.Task] = {}  # since the last start of the order book tracker
        self._placing_in_progress: Set[str] = set()  # the client order ids whose placing is not answered yet
        self._waiting_to_be_sent: Set[str] = set()  # those of them whose request has not left yet
        # The client order ids that the exchange does not have for certain, until the tracker has reported their failure.
        self._refused_orders: Set[str] = set()
        # By client order id: the token, and how much of it, as it was saved. See _holds_of_today.
        self._holds: Dict[str, Tuple[str, Decimal]] = {}
        # By client order id: what was saved, as it is. While there is one, no new order is sent. See restore_tracking_states.
        self._damaged_orders: Dict[str, Any] = {}
        self._available_on_exchange: Dict[str, Decimal] = {}  # as the exchange said it last, without the holds
        self._balances_asked_at = -math.inf  # of time.monotonic()
        self._balance_lock = asyncio.Lock()  # one request for the balances at a time, see _update_balances
        self._are_balances_good = False  # whether the last one has worked
        # True from a refusal of the key or the signature until a request for the balances that was made after it has worked.
        # Any other error says nothing about the key.
        self._is_account_refused = False
        self._account_refusals = 0  # how many there were
        self._balance_task: Optional[asyncio.Task] = None  # see _ask_for_balances_if_a_hold_can_end
        self._pass_lock = asyncio.Lock()  # one status pass at a time, so each one knows its own failures
        self._has_read_failed = False  # one of the status pass that runs, or of the last one
        self._is_settled = False  # whether the last status pass since the start was complete, and nothing has failed since
        self._has_read_orders = False  # whether all tracked orders could be read once, together with the balances
        self._reconcile_lock = asyncio.Lock()  # one at a time asks for orders and applies the answers
        self._no_orders_until = -math.inf  # of time.monotonic(), see _ask_about_orders
        self._is_list_put_off = False  # whether the next pass leaves out the list of the changed orders, see _read_list
        # By client order id, only for orders that are tracked: when it is this one's turn to be asked for, the lowest number
        # first; when it was last named as missing, by time.monotonic(); and what its fee has risen by since its last fill, as
        # token and amount, which is saved with the order, see _name_fees_of_ended_orders.
        self._turns: Dict[str, int] = {}
        self._missing_warned_at: Dict[str, float] = {}
        self._fees_without_fill: Dict[str, Tuple[str, Decimal]] = {}
        # The same for an order that has ended, once a line has named it. The entry stays as long as the order can be asked for.
        self._named_fees: Dict[str, Tuple[str, Decimal]] = {}
        self._last_turn = 0
        # By client order id: the last report of it that was booked. It is saved with the order. The entry stays as long as the
        # tracker can take a fill of the order, so also for a while after its end. Without it a late answer would be booked as
        # if nothing of the order was booked yet.
        self._booked_reports: Dict[str, _BookedReport] = {}
        # The one register of the exchange order ids, in both directions. Only _enter_exchange_order_id writes into it. An
        # order has one id, and no other order gets that id, or both would book the same fills. The entries stay, because the
        # tracker forgets an order some time after its end.
        self._owners_of_ids: Dict[str, str] = {}
        self._ids_of_orders: Dict[str, str] = {}
        self._changes_since = 0.0  # when the last list of changed orders was asked for that could be used as a whole
        self._is_save_due = False  # whether the last try of _commit_tracking_states has failed, see _reconcile_orders
        super().__init__(balance_asset_limit, rate_limits_share_pct)
        self._set_order_book_tracker(PolledOrderBookTracker(self._orderbook_ds, self.trading_pairs, self.domain))
        # Here and not in the exchange classes, so that none of them can forget it.
        self._web_assistants_factory._connections_factory = _ConnectionsWithoutRedirects(
            self._web_assistants_factory._connections_factory, self._check_before_sending)

    # === What each exchange fills in ===

    def _new_client_order_id(self) -> str:
        return uuid.uuid4().hex

    @abstractmethod
    async def _request_quotes(self, trading_pairs: List[str]) -> Dict[str, PolledBook]:
        """
        Asks the exchange for the prices of these pairs. A pair that the exchange does not know or gives no prices for is
        left out, so that the others keep theirs. So is one whose prices the exchange class itself finds too old.
        """
        raise NotImplementedError

    @abstractmethod
    async def _request_balances(self) -> Dict[str, Tuple[Decimal, Decimal]]:
        """
        Asks the exchange for the total and the available amount of each token. Raises PolledAuthError if the exchange
        refuses the signature, the key or the token: the connector is not ready then until the account can be read again.

        The available amount is a part of the total. An answer in which it is more counts for nothing, for no token. So a
        class whose exchange has another meaning for one of the two, or rounds them differently, has to settle that here.
        """
        raise NotImplementedError

    async def _send_order(self, order: InFlightOrder) -> str:
        """
        Sends the order once, reads the answer, and gives the exchange order id. Price and amount are rounded already.

        Any error counts as an unknown outcome, except for a refusal that _is_place_refusal recognizes. So whatever fails
        here before the request leaves has to raise OrderNotSentError. The request itself raises one too, if the order may
        no longer be sent after the wait for the rate limit: that one has to get through. Only if this is cancelled or takes
        too long, the connector knows by itself whether the request had left.

        The first request in here that is not a GET counts as the one that places the order. See _check_before_sending. No
        other request may be under way at the same time. One may come later, but from then on every error counts as an
        unknown outcome, because it can be an error of that one.
        """
        raise OrderNotSentError("This connector does not place orders.")

    def _is_place_refusal(self, error: Exception) -> bool:
        """
        True only for an answer that is in the list of the exchange class, because it proves that there is no such order.
        It is asked about PolledRefusalError below HTTP 500 and about PolledAuthError.
        """
        return False

    async def _request_order_snapshot(self, order: InFlightOrder) -> Optional[PolledOrderSnapshot]:
        """
        Asks the exchange for this one order. As long as its exchange order id is None or UNKNOWN, it is asked for by its
        client order id, and never by that text.

        None only if the exchange says that it does not have the order, or if a complete answer does not show it. Everything
        else that goes wrong raises, PolledAuthError if the exchange refuses the signature, the key or the token. Too many
        requests are a PolledRefusalError with HTTP status 429, whatever the exchange calls them: see _ask_about_orders. The
        same goes for the list below.
        """
        raise NotImplementedError

    async def _request_changed_snapshots(self, since: float) -> Optional[List[PolledOrderSnapshot]]:
        """
        Only for an exchange that can list all orders that have changed since a time, in one request. None: it cannot, so
        each order is asked for in each pass. Orders of somebody else may be in the list.

        :param since: in seconds, by the clock of this computer. That of the exchange can differ, so the exchange class goes
            back a little further. A list that may lack an order has to raise.
        """
        return None

    # === Start and stop ===

    @property
    def status_dict(self) -> Dict[str, bool]:
        status = super().status_dict
        status["account_balance"] = status["account_balance"] and not self._is_account_refused
        # Also without trading: get_price rounds to the price step of the pair, and fails without the rules.
        status["trading_rule_initialized"] = len(self._trading_rules) > 0
        if self._damaged_orders:
            status[self._damage_in_status] = False
        return status

    @property
    def ready(self) -> bool:
        """
        A damaged saved order is in the status, but does not count here. It stops new orders only: a strategy that waits for
        the connector would not look after the orders that came back.
        """
        return all(is_good for name, is_good in self.status_dict.items() if name != self._damage_in_status)

    async def start_network(self):
        self._is_settled = False
        self._balances_asked_at = -math.inf  # the first pass after a start asks for them
        await super().start_network()
        if not self.is_trading_required:
            self._trading_rules_polling_task = safe_ensure_future(self._trading_rules_polling_loop())

    async def stop_network(self):
        for trading_pair, adding in self._pairs_being_added.items():
            if inspect.getcoroutinestate(adding.get_coro()) == inspect.CORO_SUSPENDED:  # it has begun, and is not done
                self._orderbook_ds.add_trading_pair(trading_pair)  # the next start makes its book
            adding.cancel()
        await super().stop_network()
        if self._balance_task is not None:
            self._balance_task.cancel()
            self._balance_task = None
        self._orderbook_ds.stop_and_empty_books()

    @property
    def _has_tracker_started(self) -> bool:
        """True from each start of the order book tracker to its stop. Paper trading starts the tracker only."""
        return self.order_book_tracker._init_order_books_task is not None

    async def add_trading_pair(self, trading_pair: str) -> bool:
        """
        False too if the network stops before the pair has its book. If its task had begun by then, stop_network puts the
        pair into the list, and the next start makes its book.

        Until the tracker has made its first books each caller waits on its own. So one who gives up leaves nothing behind.

        From then on whoever asks for a pair that is just being added waits for the same task and gets the same answer. So
        the task also goes on if one of those who wait for it is cancelled, or all of them. It ends by itself, as soon as
        the request for the price is over, and takes its entry with it. A stop of the tracker takes the entry away before:
        who asks after the next start gets a task of that start.
        """
        stops = self.order_book_tracker.stops
        while trading_pair not in self.order_books and not self.order_book_tracker.ready:
            await self._sleep(0.1)
            if trading_pair in self.order_books:
                return True  # another one who waited was faster, or the start has made the book
            if self.order_book_tracker.stops != stops:  # the next start can be at work already
                return False
        adding = self._pairs_being_added.get(trading_pair)
        if adding is None or adding.done():  # the entry goes a moment after the end, and the pair can be removed before
            # Not by the method of the base class: that would call the tracker in the first step of the task, and a stop can
            # come before.
            adding = asyncio.ensure_future(self.order_book_tracker.add_trading_pair(trading_pair))
            self._pairs_being_added[trading_pair] = adding
            adding.add_done_callback(lambda done: self._forget_addition(trading_pair, done))
        await asyncio.wait({adding})
        return not adding.cancelled() and adding.result()

    def _forget_addition(self, trading_pair: str, adding: asyncio.Task):
        """If the pair is being added once more already, that is the entry of the newer task."""
        if self._pairs_being_added.get(trading_pair) is adding:
            del self._pairs_being_added[trading_pair]

    async def remove_trading_pair(self, trading_pair: str) -> bool:
        """
        Nothing looks at the age of its price any more. So the book is emptied for those who still hold it.

        While the tracker makes the first books it goes through the list of the pairs, and would skip another pair if this
        one left the list. So it has to be done with them first, or be stopped. From then on nothing is awaited here, as a
        start in between would go through the list again. That is why the task of the pair, for whose end the tracker would
        wait, is taken from it.
        """
        while self._has_tracker_started and not self.order_book_tracker.ready:
            await self._sleep(0.1)
        order_book = self.order_books.get(trading_pair)
        tracking = self.order_book_tracker._tracking_tasks.pop(trading_pair, None)
        if tracking is not None:
            tracking.cancel()
        is_removed = await super().remove_trading_pair(trading_pair)
        if is_removed:
            self._removed_at[trading_pair] = self._quote_requests
            self._last_quotes.pop(trading_pair, None)
            self._orderbook_ds.empty_book(trading_pair, order_book)
        return is_removed

    async def _update_trading_rules(self):
        try:
            await super()._update_trading_rules()
            self._has_read_rules = True
        finally:
            # A pair can have lost its rule or got it back. Its price goes or comes in the same step.
            self._orderbook_ds.update_books()

    @property
    def _awaits_trading_rules(self) -> bool:
        """True from the start of the network until the trading rules could be read once."""
        return self._trading_rules_polling_task is not None and not self._has_read_rules

    def _lacks_trading_rule(self, trading_pair: str) -> bool:
        """
        True if the pair has no trading rule, or none yet. Its order book is empty then: get_price rounds each price to the
        price step of the pair, and fails without the rule.

        False as long as nobody asks for the rules. Paper trading starts the order book tracker and nothing else of the
        connector, and it rounds by steps of its own.
        """
        return (self._has_read_rules or self._awaits_trading_rules) and trading_pair not in self._trading_rules

    # === No stream, no time of the exchange ===

    @property
    def client_order_id_prefix(self) -> str:
        return ""

    def _create_user_stream_tracker(self):
        return None

    def _create_user_stream_tracker_task(self):
        return None

    def _create_user_stream_data_source(self):
        return None

    async def _user_stream_event_listener(self):
        await asyncio.Event().wait()

    def _is_user_stream_initialized(self) -> bool:
        """
        There is no stream to wait for. Instead it takes one pass in which the balances and all tracked orders could be read.
        Without a tracked order the balances alone are such a pass. But if a pass has failed, only the next one can say so.
        """
        return (self._has_read_balances and self._has_read_orders) or not self.is_trading_required

    def _get_poll_interval(self, timestamp: float) -> float:
        return self.ORDER_POLL_INTERVAL

    async def _update_time_synchronizer(self, pass_on_non_cancelled_error: bool = False):
        pass

    def _is_request_exception_related_to_time_synchronizer(self, request_exception: Exception) -> bool:
        # True would send the request a second time, also one that places an order.
        return False

    # === Orders placing ===

    def buy(self,
            trading_pair: str,
            amount: Decimal,
            order_type: OrderType = OrderType.LIMIT,
            price: Decimal = s_decimal_NaN,
            **kwargs) -> str:
        return self._start_order(TradeType.BUY, trading_pair, amount, order_type, price, **kwargs)

    def sell(self,
             trading_pair: str,
             amount: Decimal,
             order_type: OrderType = OrderType.LIMIT,
             price: Decimal = s_decimal_NaN,
             **kwargs) -> str:
        return self._start_order(TradeType.SELL, trading_pair, amount, order_type, price, **kwargs)

    def _start_order(self, trade_type: TradeType, trading_pair: str, amount: Decimal, order_type: OrderType,
                     price: Decimal, **kwargs) -> str:
        order_id = self._new_client_order_id()
        safe_ensure_future(self._create_order(
            trade_type=trade_type,
            order_id=order_id,
            trading_pair=trading_pair,
            amount=amount,
            order_type=order_type,
            price=price,
            **kwargs))
        return order_id

    def set_order_provenance(self, order_id: str, *args, **kwargs) -> None:
        """
        Mostly this comes before the order is tracked, and _place_order looks at it. An order that is tracked is saved
        already, and can leave or be filled at any moment. So it gets only what can be recorded, and only if that is saved
        with it at once. Otherwise it keeps what it has. No error is raised: the order goes on all the same.
        """
        order = self._order_tracker.all_orders.get(order_id)
        before = {} if order is None else {name: getattr(order, name) for name in _PROVENANCE}
        super().set_order_provenance(order_id, *args, **kwargs)
        if order is not None and not (_can_be_recorded(order) and self._commit_tracking_states()):
            for name, value in before.items():
                setattr(order, name, value)
            self.logger().warning(
                f"Order {order_id} keeps the ids of its controller and executor. The new ones could not be saved.")

    async def _create_order(self,
                            trade_type: TradeType,
                            order_id: str,
                            trading_pair: str,
                            amount: Decimal,
                            order_type: OrderType,
                            price: Optional[Decimal] = None,
                            **kwargs):
        """
        Refuses first what can be refused here. Without a trading rule the base class fails before it tracks the order, and
        without a usable price in the middle: nobody would hear that the order has ended.
        """
        try:
            self._price_and_amount_to_send(trading_pair, order_type, price, amount)
        except Exception as error:
            refusal = error if isinstance(error, OrderNotSentError) else OrderNotSentError(
                f"Price and amount cannot be rounded to the steps of {trading_pair} ({type(error).__name__}).")
            if self._damaged_orders:
                self.logger().error(f"Order {order_id} is refused. {refusal}")
            # An amount that is no number, or is below zero, would keep the tracker from reporting the failure.
            amount = amount if _is_positive(amount) else Decimal(0)
            price = s_decimal_NaN if price is None else price
            self.start_tracking_order(
                order_id=order_id, exchange_order_id=None, trading_pair=trading_pair, trade_type=trade_type, price=price,
                amount=amount, order_type=order_type, **kwargs)
            self._on_order_failure(
                order_id=order_id, trading_pair=trading_pair, amount=amount, trade_type=trade_type,
                order_type=order_type, price=price, exception=refusal, **kwargs)
            return
        await super()._create_order(
            trade_type=trade_type, order_id=order_id, trading_pair=trading_pair, amount=amount, order_type=order_type,
            price=price, **kwargs)

    def _on_order_failure(self, order_id: str, *args, **kwargs):
        """
        Only for an order that the exchange does not have for certain. The tracker reports its end a moment later, and until
        then another order can be saved. This one must not be saved with it, or it would be open after a restart.
        """
        self._refused_orders.add(order_id)
        super()._on_order_failure(order_id, *args, **kwargs)

    def _check_price(self, trading_pair: str):
        quote = self._last_good_quote(trading_pair)
        if quote is None or quote.is_old:
            raise OrderNotSentError(
                f"There is no good price of {trading_pair} from the last {CONSTANTS.PRICE_MAX_AGE} seconds.")

    def _check_before_sending(self, request: RESTRequest):
        """
        For each request, right before it leaves. An order can have waited for the rate limit since it was checked. By now
        its price can be too old, a new balance can be too low for it, the exchange can have refused the key, the rules or
        the fee can be others, or the order can have ended. So everything is checked once more.

        Whatever goes wrong in here, the order was not sent. And once it is sent, no later request of the same placing can
        say so any more.
        """
        placing = _PLACING.get()
        if placing is None:
            return
        placing.begin_request()
        if placing.has_left:
            return
        order = placing.order
        order_id = order.client_order_id
        try:
            # Its placing can be over a moment before the tracker has its end.
            if order.current_state in _FINAL_STATES or order_id not in self._placing_in_progress:
                raise OrderNotSentError("The order has ended before it was sent.")
            if (order.price, order.amount) != self._price_and_amount_to_send(
                    order.trading_pair, order.order_type, order.price, order.amount):
                raise OrderNotSentError(f"Price and amount no longer fit the steps of {order.trading_pair}.")
            hold = self._holds[order_id]
            if self._new_hold(order)[1] > hold[1]:
                raise OrderNotSentError("The fee has risen, so the order can cost more than its saved hold.")
            self._check_funds(order_id, hold, not_counted=self._waiting_to_be_sent)
        except OrderNotSentError:
            raise
        except Exception as error:
            raise OrderNotSentError(
                f"The order could not be checked once more before it was sent ({type(error).__name__}).") from None
        if request.method is not RESTMethod.GET:
            self._waiting_to_be_sent.discard(order_id)
            placing.has_left = True

    def in_flight_asset_balances(self, in_flight_orders: Dict[str, InFlightOrder]) -> Dict[str, Decimal]:
        """
        What these orders can still take, for the limit that the owner has set. The base class takes the fee of a maker. But
        each order is checked with the fee of a taker, as in its hold, and has to count for as much when it is there. So the
        fee is the same here. An order that has ended, or that the exchange does not have for certain, takes nothing.

        Not by InFlightOrder.is_done: that is True already if only the last step of a large order is still open.
        """
        balances: Dict[str, Decimal] = {}
        for order_id, order in in_flight_orders.items():
            if order.current_state not in _FINAL_STATES and order_id not in self._refused_orders:
                token = self._token_to_hold(order)
                balances[token] = balances.get(token, Decimal(0)) + self._cost_of_open_part(order)
        return balances

    def _cost_of_open_part(self, order: InFlightOrder) -> Decimal:
        """
        What the exchange can still take for the part of the order that is not filled. As long as the order has a hold, at
        least that part of the hold: the fee can be lower by now than when the order was placed.

        What is filled is not in here. The base class counts it in order_filled_balances, for every exchange without its fee.
        """
        filled = order.executed_amount_base
        if filled >= order.amount:
            return Decimal(0)
        _, held = self._holds.get(order.client_order_id, (None, Decimal(0)))
        return max(self._highest_cost(order, order.amount - filled), held - held * filled / order.amount)

    def _check_funds(self, order_id: str, hold: Tuple[str, Decimal], not_counted: AbstractSet[str] = frozenset()):
        """
        Raises OrderNotSentError if the hold of this order is more than the exchange has available, or more than what is
        left of the limit that the owner has set for the token. The other orders count in both. The limit is worked out as
        in get_available_balance, but there this order would count too, as it is tracked already.

        :param not_counted: the orders that are not sent yet, if this one is about to leave. Each of them is checked against
            this one before it leaves itself. So if a new balance is too low for all of them, those that fit still go.
        """
        token, needed = hold
        held = sum(amount for other_id, (held_token, amount) in self._holds_of_today.items()
                   if held_token == token and other_id != order_id and other_id not in not_counted)
        if needed > self._available_on_exchange.get(token, Decimal(0)) - held:
            # Not with the words by which the position executor gives up: the next balance can have enough.
            raise OrderNotSentError(f"The available balance of {token} is lower than what the order can cost.")
        limits = self.get_exchange_limit_config(self.name)
        if token not in limits:
            return
        others = {other_id: order for other_id, order in self.in_flight_orders.items()
                  if other_id != order_id and other_id not in not_counted}
        left = (Decimal(str(limits[token])) - self.in_flight_asset_balances(others).get(token, Decimal(0))
                + self.order_filled_balances().get(token, Decimal(0)))
        if needed > left:
            raise OrderNotSentError(f"The limit that is set for {token} leaves less than what the order can cost.")

    def _price_and_amount_to_send(self, trading_pair: str, order_type: OrderType, price: Decimal,
                                  amount: Decimal) -> Tuple[Decimal, Decimal]:
        """
        Both rounded down to the steps of the exchange. Raises OrderNotSentError if such an order may not be sent.

        The position executor knows by some of these texts that another try is of no use.
        """
        if self._damaged_orders:
            raise OrderNotSentError(self._damage_text)
        if order_type not in self.supported_order_types():
            raise OrderNotSentError(f"{order_type} is not in the list of supported order types.")
        if self._is_account_refused:
            raise OrderNotSentError("The exchange refuses the key or the signature, so no new order is accepted.")
        self._check_price(trading_pair)
        rule = self._trading_rules.get(trading_pair)
        if rule is None:
            raise OrderNotSentError(f"There is no trading rule for {trading_pair}.")
        if not rule.supports_limit_orders:
            raise OrderNotSentError(
                f"{order_type} is not in the list of supported order types: {trading_pair} does not allow limit orders.")
        if not _is_positive(price) or not _is_positive(amount):
            raise OrderNotSentError("Price and amount have to be numbers above zero.")
        price = self.quantize_order_price(trading_pair, price)
        amount = self.quantize_order_amount(trading_pair, amount)
        if price <= 0:
            raise OrderNotSentError(f"The price is lower than the price step {rule.min_price_increment}.")
        if amount <= 0 or amount < rule.min_order_size:
            raise OrderNotSentError(f"The amount {amount} is lower than minimum order size {rule.min_order_size}.")
        if amount > rule.max_order_size:
            raise OrderNotSentError(f"The amount {amount} is higher than maximum order size {rule.max_order_size}.")
        min_value = max(rule.min_notional_size, rule.min_order_value)
        if price * amount < min_value:
            raise OrderNotSentError(f"The value {price * amount} is lower than minimum notional size {min_value}.")
        return price, amount

    async def _place_order(self,
                           order_id: str,
                           trading_pair: str,
                           amount: Decimal,
                           trade_type: TradeType,
                           order_type: OrderType,
                           price: Decimal,
                           **kwargs) -> Tuple[str, float]:
        """
        Saves the order and sends it once. Raises only if the exchange does not have the order for certain. If nobody can
        say so, the exchange order id is UNKNOWN: the order counts as open, and is looked up by its client order id.

        Until the order is saved nothing is awaited. So the hold is there before anybody else reads the balance, and an
        order that does not fit into what the others have left is not sent.
        """
        if (price, amount) != self._price_and_amount_to_send(trading_pair, order_type, price, amount):
            raise OrderNotSentError(f"Price and amount are not rounded to the steps of {trading_pair}.")
        order = self._order_tracker.fetch_tracked_order(order_id)
        if order is None:
            raise OrderNotSentError("The order is not tracked, so it cannot be saved.")
        hold = self._new_hold(order)
        self._check_funds(order_id, hold)
        # Nobody could look after an order that does not come back from its saved form as it is. That is so, for example, if
        # the clock of the bot has let go of the connector since the order was started: then its creation time is a NaN, and
        # the recorder writes null for it.
        if (not _can_be_recorded(order)
                or self._sound_order(order_id, self._to_save(order_id, order.to_json(), hold)) != (order, hold, None, None)):
            raise OrderNotSentError("The order could not be brought back after a restart, so it was not sent.")
        # A fill with such a number is not booked, see _new_fill. So the order could stay open for ever.
        if max(price, amount) > _MAX_RECORDED_NUMBER:
            raise OrderNotSentError("The price or the amount is too large to be recorded, so the order was not sent.")
        self._holds[order_id] = hold
        if not self._commit_tracking_states():
            raise OrderNotSentError("The order could not be saved, so it was not sent.")
        self._placing_in_progress.add(order_id)
        self._waiting_to_be_sent.add(order_id)
        placing = _Placing(order)
        context = _PLACING.set(placing)
        try:
            # The time includes the wait for the rate limit and the reading of the answer.
            exchange_order_id = await asyncio.wait_for(self._send_order(order), timeout=CONSTANTS.PLACE_ORDER_TIMEOUT)
            # At once, and not only with the update of the tracker, which comes a moment later. A report can come in between.
            self._enter_exchange_order_id(order_id, exchange_order_id)
        except (Exception, asyncio.CancelledError) as error:
            # Also if this task is cancelled: the request can have left. Nothing is awaited any more after this, so the
            # task ends all the same.
            if not self._is_creation_outcome_unknown(error, placing):
                if isinstance(error, (asyncio.TimeoutError, asyncio.CancelledError)):
                    # The base class reports no end of the order if the task is cancelled.
                    raise OrderNotSentError(
                        f"The order was given up before its request had left ({type(error).__name__}).") from None
                raise
            has_safe_text = isinstance(error, (PolledRefusalError, PolledAuthError, PolledAnswerIncompleteError))
            self.logger().warning(
                f"Nobody can say whether the exchange has order {order_id} "
                f"({error if has_safe_text else type(error).__name__}). It is kept, and not sent again.")
            exchange_order_id = CONSTANTS.UNKNOWN_EXCHANGE_ORDER_ID
        finally:
            self._placing_in_progress.discard(order_id)
            self._waiting_to_be_sent.discard(order_id)
            _PLACING.reset(context)
        return exchange_order_id, self._time()

    def _is_creation_outcome_unknown(self, error: BaseException, placing: Optional[_Placing] = None) -> bool:
        """
        False only if the request never left, or if the answer is a refusal from the list of the exchange. HTTP 5xx is
        never one, whatever the list says: the exchange can have carried out the request before it failed.

        :param placing: how far the placing had come. Without it the error counts as one of the request that places the order.
        """
        if placing is not None and placing.is_followed:
            return True  # it can be an error of the later request, which says nothing about the order
        if isinstance(error, OrderNotSentError):
            return placing is not None and placing.has_left  # whoever says so after that is wrong
        if isinstance(error, (asyncio.TimeoutError, asyncio.CancelledError)):
            return placing is None or placing.has_left  # before that the order has only waited, as for the rate limit
        if isinstance(error, NoConnectionError):
            return False
        is_answer = isinstance(error, PolledAuthError) or (isinstance(error, PolledRefusalError) and error.status < 500)
        return not (is_answer and self._is_place_refusal(error))

    @staticmethod
    def _amount_step(exchange_step: Decimal) -> Optional[Decimal]:
        """
        The amount step for the trading rule of a pair. None: the pair gets no rule.

        The order tracker compares amounts with eight decimals. So a finer step of the exchange is replaced by that one, if
        each amount in it is one in the step of the exchange too.
        """
        if not _is_positive(exchange_step):
            return None
        if exchange_step >= CONSTANTS.MIN_AMOUNT_STEP:
            return exchange_step
        # Not by the remainder of Decimal: that is an error if the step fits in more often than 28 digits can say.
        is_divided = (Fraction(CONSTANTS.MIN_AMOUNT_STEP) / Fraction(exchange_step)).denominator == 1
        return CONSTANTS.MIN_AMOUNT_STEP if is_divided else None

    # === What is saved ===

    def _create_order_tracker(self) -> ClientOrderTracker:
        return PolledOrderTracker(connector=self)

    def _commit_tracking_states(self) -> bool:
        """
        True only if the recorder of this connector has written the orders and their holds, and the write is committed. If
        not, each pass tries it again until it is: what changes only here is reported to nobody else who would save it.
        """
        from hummingbot.connector.markets_recorder import MarketsRecorder  # it imports the connectors

        self._is_save_due = True
        recorder = MarketsRecorder._shared_instance
        if recorder is None or self not in recorder._markets:
            return False
        try:
            with recorder.sql_manager.get_new_session() as session:
                with session.begin():
                    recorder.save_market_states(recorder.config_file_path, self, session=session)
        except Exception as error:
            # Not its text: that of a database has the statement with everything that was to be written.
            self.logger().warning(
                f"The orders could not be saved ({type(error).__name__}). A restart would find them as they were saved last.")
            return False
        self._is_save_due = False
        return True

    @property
    def tracking_states(self) -> Dict[str, Any]:
        """
        A damaged order goes back as it was saved, see _to_keep. The recorder works out the fee totals of each order anew
        that has saved fills, and would write other ones into it. So it must not find the fills of this one.
        """
        states = {
            order_id: self._to_save(
                order_id, order, self._holds.get(order_id), self._booked_reports.get(order_id),
                self._fees_without_fill.get(order_id))
            for order_id, order in super().tracking_states.items() if order_id not in self._refused_orders}
        for order_id, saved_order in copy.deepcopy(self._damaged_orders).items():
            if isinstance(saved_order, dict):
                saved_order = {
                    _UnseenKey(name) if name == "order_fills" else name: value for name, value in saved_order.items()}
            states[order_id] = saved_order
        return states

    def restore_tracking_states(self, saved_states: Dict[str, Any]):
        """
        Each saved order that is sound comes back, and each hold that was saved with one, also that of an order with an
        exchange order id: the next balance ends it.

        One that is not sound is not repaired and not completed: nobody knows what is true of it, and it can be on the
        exchange. It is not tracked, but it is written back with every save as it is, and no new order is sent, for any
        pair. That ends only when the owner starts the bot with a configuration that does not bring this order along.
        """
        for order_id, saved_order in saved_states.items():
            if not self._bring_back(order_id, saved_order):
                self._damaged_orders[order_id] = _to_keep(saved_order)
        if self._damaged_orders:
            self.logger().error(self._damage_text)

    def _bring_back(self, order_id: str, saved_order: Any) -> bool:
        """
        False if the order is damaged. Each order comes back on its own, so one that fails on the way stops no other one. The
        tracker takes it last, so nothing of one that fails is left behind.
        """
        sound = self._sound_order(order_id, saved_order)
        if sound is None:
            return False
        order, hold, report, fee_without_fill = sound
        try:
            if hold is None and order.exchange_order_id in _NO_EXCHANGE_ORDER_ID:
                hold = self._new_hold(order)
            super().restore_tracking_states({order_id: saved_order})
        except Exception:
            return False
        # The loader leaves out an order that has ended.
        if order_id in self._order_tracker.all_updatable_orders:
            if hold is not None:
                self._holds[order_id] = hold
            if report is not None:
                self._booked_reports[order_id] = report
            if fee_without_fill is not None:
                self._fees_without_fill[order_id] = fee_without_fill
        if order.exchange_order_id not in _NO_EXCHANGE_ORDER_ID:
            try:
                self._enter_exchange_order_id(order_id, order.exchange_order_id)
            except PolledAnswerIncompleteError as error:
                # Nothing here saves two orders like that. Both are sound by their fingerprints, so both are tracked. But no
                # pass uses a report about one of them, see _without_contradictions, none gets another id, and no update of
                # the tracker that has this id is used for either, see _enter_exchange_order_id.
                self.logger().error(f"Order {order_id} was saved with an id that cannot be right. {error}")
        return True

    def _to_save(self, order_id: str, order: Dict[str, Any], hold: Optional[Tuple[str, Decimal]],
                 report: Optional[_BookedReport] = None,
                 fee_without_fill: Optional[Tuple[str, Decimal]] = None) -> Dict[str, Any]:
        """
        The saved form of this order, with its hold, its booked report, what its fee has risen by since that one, and the
        fingerprint of all that.
        """
        from hummingbot.connector.markets_recorder import MarketsRecorder  # it imports the connectors

        for name, held in ((self._HOLD_STATE_KEY, hold), (self._FEE_STATE_KEY, fee_without_fill)):
            if held is not None:
                order = {**order, name: [held[0], str(held[1])]}
        if report is not None:
            order = {**order, self._REPORT_STATE_KEY: report.to_texts()}
        # As the recorder writes it and the next start reads it: a NaN is null, and each name is a text.
        saved_order = json.loads(json.dumps(MarketsRecorder._strict_json(order)))
        return {**saved_order, self._FINGERPRINT_STATE_KEY: self._fingerprint(order_id, saved_order)}

    @classmethod
    def _fingerprint(cls, order_id: str, saved_order: Dict[str, Any]) -> str:
        """Of the text of everything that is saved for this order, also of the id under which it is saved."""
        covered = {name: value for name, value in saved_order.items() if name not in cls._NOT_IN_FINGERPRINT}
        return hashlib.sha256(json.dumps({order_id: covered}, sort_keys=True).encode()).hexdigest()

    def _sound_order(self, order_id: str, saved_order: Any) -> Optional[Tuple[
            InFlightOrder, Optional[Tuple[str, Decimal]], Optional[_BookedReport], Optional[Tuple[str, Decimal]]]]:
        """
        The one look at a saved order: the order, its hold, its booked report and what its fee has risen by since that one,
        each if it was saved with it. It is sound if its fingerprint is there and matches, and if all of that can be read
        without an error, the order by the loader of the base class. Every other one is damaged, whatever its state says: None.
        """
        try:
            if saved_order[self._FINGERPRINT_STATE_KEY] != self._fingerprint(order_id, saved_order):
                return None
            hold, fee_without_fill = None, None
            if self._HOLD_STATE_KEY in saved_order:
                token, amount = saved_order[self._HOLD_STATE_KEY]
                hold = token, Decimal(amount)
            if self._FEE_STATE_KEY in saved_order:
                token, amount = saved_order[self._FEE_STATE_KEY]
                fee_without_fill = token, Decimal(amount)
            report = None
            if self._REPORT_STATE_KEY in saved_order:
                report = _BookedReport.from_texts(saved_order[self._REPORT_STATE_KEY])
            return self._order_tracker._restore_order_from_json(saved_order), hold, report, fee_without_fill
        except Exception:
            return None

    @property
    def _damaged_order_names(self) -> str:
        names = []
        for order_id, saved_order in self._damaged_orders.items():
            names.append(f"{order_id} of {_pair_of_kept(saved_order) or 'an unknown pair'}")
        return ", ".join(names)

    @property
    def _damage_text(self) -> str:
        return (
            f"No new order is sent, for any pair, because of what is damaged in the saved state: order "
            f"{self._damaged_order_names}. It is kept as it was saved, is not looked after, and can be on the exchange. "
            f"This ends only with a start under a configuration that does not bring it along.")

    @property
    def _damage_in_status(self) -> str:
        return f"new_orders_allowed (damaged in the saved state: order {self._damaged_order_names})"

    # === Holds ===

    @staticmethod
    def _token_to_hold(order: InFlightOrder) -> str:
        return order.base_asset if order.trade_type is TradeType.SELL else order.quote_asset

    def _new_hold(self, order: InFlightOrder) -> Tuple[str, Decimal]:
        """For the full amount of the order."""
        return self._token_to_hold(order), self._highest_cost(order, order.amount)

    def _highest_cost(self, order: InFlightOrder, amount: Decimal) -> Decimal:
        """What the exchange can take or reserve at most for this amount of the order, in the token that it holds."""
        if order.trade_type is TradeType.SELL:
            return amount
        fee = self.get_fee(
            order.base_asset, order.quote_asset, order.order_type, order.trade_type, amount, order.price, is_maker=False)
        return order.price * amount * (1 + fee.percent)

    @property
    def _holds_of_today(self) -> Dict[str, Tuple[str, Decimal]]:
        """
        What each hold takes from the available balance: as much as was saved with the order, or its full cost with the fee
        of today if that is more. The fee can have risen since then, also between two starts.
        """
        orders = self._order_tracker.all_fillable_orders
        holds = {}
        for order_id, (token, amount) in self._holds.items():
            order = orders.get(order_id)
            if order is not None:
                amount = max(amount, self._highest_cost(order, order.amount))
            holds[order_id] = (token, amount)
        return holds

    def _may_be_on_exchange(self, order_id: str) -> bool:
        """
        False only if the request that places the order has not left yet, or if the exchange does not have the order for
        certain. An order of unknown outcome counts as one that is there.
        """
        return order_id not in self._waiting_to_be_sent and order_id not in self._refused_orders

    def _is_outcome_known(self, order_id: str) -> bool:
        """
        The exchange has named the order, or the order has ended. A balance that is asked for from then on knows it. An
        order that counts as lost has not ended yet.
        """
        if order_id in self._placing_in_progress:
            return False
        order = self._order_tracker.all_updatable_orders.get(order_id)
        return order is None or order.exchange_order_id not in _NO_EXCHANGE_ORDER_ID

    @property
    def _orders_whose_hold_can_end(self) -> List[str]:
        return [order_id for order_id in self._holds if self._is_outcome_known(order_id)]

    def _ask_for_balances_if_a_hold_can_end(self):
        """
        Called after each update of an order, so that a hold does not wait for the next status pass. And after each answer
        about the balances: the outcome of another order can have become known while that one was under way.

        It does not wait for the orders whose placing is not answered yet: that can take as long as PLACE_ORDER_TIMEOUT. All
        holds that can end while a request is under way share the next one, so many orders do not lead to as many requests.
        After a failed request only the next pass asks again: each update would lead to one more otherwise, and the prices
        need the same rate limit.
        """
        is_running = self._status_polling_task is not None
        # The task that asks here has its answer already if it is the one that calls this.
        is_asking = self._balance_task not in (None, asyncio.current_task()) and not self._balance_task.done()
        if is_running and self._are_balances_good and not is_asking and self._orders_whose_hold_can_end:
            # The method of the base class: this request is not one of the status pass, so it says nothing about the pass.
            self._balance_task = safe_ensure_future(super()._update_all_balances())

    @property
    def available_balances(self) -> Dict[str, Decimal]:
        self._show_available_balances()
        return super().available_balances

    def get_available_balance(self, currency: str) -> Decimal:
        self._show_available_balances()
        return super().get_available_balance(currency)

    def _show_available_balances(self):
        """
        Worked out for each one who asks, as in _check_funds. What the holds take changes with the orders, with the balances
        and with the fee, and nobody hears of a new fee.
        """
        available_balances = dict(self._available_on_exchange)
        for token, amount in self._holds_of_today.values():
            if token in available_balances:
                available_balances[token] -= amount
        self._account_available_balances = {
            token: max(Decimal(0), available) for token, available in available_balances.items()}

    @property
    def is_balance_settling(self) -> bool:
        """
        True from the start until the first complete status pass, and from the moment at which a pass, or any request for the
        balances, fails until a later pass is complete. The balances and the orders need not fit together then, so a
        controller places no new orders.
        """
        return not self._is_settled

    def _note_incomplete_pass(self):
        """
        For everything that a status pass could not read or use. is_balance_settling says so at once: the pass goes on with
        the other orders, and that can take minutes. The start of the next pass does not take it back, only its good end.
        """
        self._has_read_failed = True
        self._is_settled = False

    async def _status_polling_loop_fetch_updates(self):
        async with self._pass_lock:
            self._has_read_failed = False
            is_complete = False
            try:
                await super()._status_polling_loop_fetch_updates()  # it only logs most errors
                is_complete = self._are_balances_good and not self._has_read_failed
            finally:
                self._is_settled = is_complete
                self._has_read_orders = self._has_read_orders or is_complete

    async def _update_all_balances(self):
        """
        Only for the status pass. The base class only logs that the balances could not be read. Here the pass is not
        complete then, also if another request has worked in the meantime.
        """
        try:
            await self._update_balances()
        except Exception as error:
            self._note_incomplete_pass()
            self.logger().warning(f"Failed to update balances. Error: {error}", exc_info=error)

    async def _handle_update_error_for_active_order(self, order: InFlightOrder, error: Exception):
        self._note_incomplete_pass()
        await super()._handle_update_error_for_active_order(order, error)

    # === Status and fills ===

    async def _update_order_status(self):
        await self._reconcile_orders()

    async def _reconcile_orders(self):
        """
        One pass over all tracked orders, the lost ones included. An order that cannot be read stops no other one, but the
        pass is not complete then. One that the exchange does not show counts as read: it keeps its state and its hold.

        First everything is read, and only then anything is applied. So reports that contradict each other are seen before
        one of them has changed an order. See _without_contradictions.

        An order that has ended is not asked for any more. But the tracker still takes a fill of it for a while, and a list
        that is asked for because of the other orders can show one. So these orders are kept too until the pass is over, and
        the list goes back as far as for the others. The order gets the fill then, and stays as it ended.

        The next list of changed orders goes back to the time of the request for this one. If something of this pass could
        not be used, it goes back as far as this one did, so that no change is left out.

        What could not be saved is saved first, also if there is no order left to ask for: the last one can have ended.
        """
        async with self._reconcile_lock:
            if self._is_save_due:
                self._commit_tracking_states()
            orders = self._orders_in_turn()
            if not orders:
                return
            if self._has_to_wait:
                self._note_incomplete_pass()
                return
            fillable = list(self._order_tracker.all_fillable_orders.values())
            with self._order_tracker.keep_while_read(fillable):
                listed, asked_at = await self._read_list(fillable)
                reports = [(self._order_of(snapshot), snapshot) for snapshot in listed or ()]
                shown = {order.client_order_id for order, _ in reports if order is not None}
                for order in orders if listed is None else self._not_shown(orders, shown):
                    if order.client_order_id in self._order_tracker.all_updatable_orders:  # it can have ended meanwhile
                        reports += await self._read_in_turn(order)
                if await self._use_reports(reports) and asked_at is not None:
                    self._changes_since = asked_at

    async def _read_in_turn(self, order: InFlightOrder) -> List[Tuple[InFlightOrder, PolledOrderSnapshot]]:
        """
        The report of this order, or nothing if there is none. Asks for nothing while the exchange has had too many
        requests. The order keeps its turn then, so the pass after the wait begins with those that this one has left out.
        """
        if self._has_to_wait:
            self._note_incomplete_pass()
            return []
        try:
            snapshot = await self._read_order(order)
        except Exception as error:
            self._note_failed_read(f"Order {order.client_order_id}", error)
            return []
        return [] if snapshot is None else [(order, snapshot)]

    @property
    def _has_to_wait(self) -> bool:
        return time.monotonic() < self._no_orders_until

    def _may_be_read(self, order: InFlightOrder) -> bool:
        """
        False while the placing of the order is under way: an answer from before the exchange had it would say nothing. Also
        for an order that the exchange does not have for certain, and for one that has ended so long ago that the tracker has
        forgotten it, and what was booked of it: a fill of it could no longer be booked.
        """
        return (order.client_order_id not in self._placing_in_progress
                and order.client_order_id not in self._refused_orders
                and order.client_order_id in self._order_tracker.all_fillable_orders)

    def _orders_in_turn(self) -> List[InFlightOrder]:
        """
        Each order that may be read, the one that has waited longest first. A new order gets its turn after all that are
        there, and so does each one that was asked for. So nobody waits longer than for those that were before it, however
        many new ones come.

        What is kept for orders that are gone is forgotten here.
        """
        tracked, fillable = self._order_tracker.all_updatable_orders, self._order_tracker.all_fillable_orders
        self._name_fees_of_ended_orders()  # of one that has left the tracker without an update
        for of_orders, there in (
                (self._turns, tracked), (self._missing_warned_at, tracked), (self._booked_reports, fillable),
                (self._named_fees, fillable)):
            for order_id in of_orders.keys() - there.keys():
                del of_orders[order_id]
        orders = [order for order in tracked.values() if self._may_be_read(order)]
        for order in orders:
            if order.client_order_id not in self._turns:
                self._give_next_turn(order)
        return sorted(orders, key=lambda order: self._turns[order.client_order_id])

    @staticmethod
    def _not_shown(orders: List[InFlightOrder], shown: Set[str]) -> List[InFlightOrder]:
        """
        Which orders are asked for one by one after a list of the changed ones: of those that it does not show, the ones
        without an exchange order id, and one further order, the one whose turn it is. The orders without an id do not go
        first: if a pass gets no further than its first order, the further one would never be asked for.

        An order that the list shows is not asked for, also if that report cannot be used. A second report that says
        something else would only contradict it.
        """
        left = [order for order in orders if order.client_order_id not in shown]
        further = next((order for order in left if order.exchange_order_id not in _NO_EXCHANGE_ORDER_ID), None)
        return [order for order in left if order is further or order.exchange_order_id in _NO_EXCHANGE_ORDER_ID]

    def _give_next_turn(self, order: InFlightOrder):
        self._last_turn += 1
        self._turns[order.client_order_id] = self._last_turn

    async def _read_list(
            self, orders: List[InFlightOrder]) -> Tuple[Optional[List[PolledOrderSnapshot]], Optional[float]]:
        """
        Asks for what has changed of these orders. Gives the reports, and when they were asked for. None and None if the
        exchange has no such list. A request that fails counts as a list that shows no order, without a time.

        After HTTP 429 for the list, the next pass that may ask again leaves it out once, and begins with the single orders.
        Otherwise an exchange that refuses the list each time would keep all orders from being read. That pass is not
        complete: only the list would show whether the other orders have changed.
        """
        if self._is_list_put_off:
            self._is_list_put_off = False
            self._note_incomplete_pass()
            return [], None
        asked_at = self._time()
        # An order whose creation time is not known can be from any time.
        oldest = min(order.creation_timestamp if _is_time(order.creation_timestamp) else 0.0 for order in orders)
        try:
            snapshots = await self._ask_about_orders(
                self._request_changed_snapshots(max(self._changes_since, oldest)))
        except Exception as error:
            self._note_failed_read("The list of the changed orders", error)
            self._is_list_put_off = self._has_to_wait
            return [], None
        return snapshots, None if snapshots is None else asked_at

    def _order_of(self, snapshot: PolledOrderSnapshot) -> Optional[InFlightOrder]:
        """
        The order that this may be about, also one that has ended if it can still take a fill. _check_snapshot says whether
        it is.
        """
        orders = self._order_tracker.all_fillable_orders
        order = orders.get(snapshot.client_order_id)
        return orders.get(self._owners_of_ids.get(snapshot.exchange_order_id)) if order is None else order

    async def _use_reports(self, reports: List[Tuple[Optional[InFlightOrder], PolledOrderSnapshot]]) -> bool:
        """
        Applies all of these reports that can be used. False if one is left out that is about an order of this connector, or
        could be. An order whose placing is under way can be in a list, and has to wait for the next one.
        """
        usable, are_all_used = self._without_contradictions(reports)
        for order, snapshot in usable:
            if not self._may_be_read(order):
                are_all_used = False
                continue
            try:
                await self._use_snapshot(order, snapshot)
            except Exception as error:
                are_all_used = False
                self._note_failed_read(f"Order {order.client_order_id}", error)
        return are_all_used

    def _without_contradictions(self, reports: List[Tuple[Optional[InFlightOrder], PolledOrderSnapshot]]) -> Tuple[
            List[Tuple[InFlightOrder, PolledOrderSnapshot]], bool]:
        """
        The reports about orders of this connector, one for each, without those that contradict each other, one of these
        orders or the register of the exchange order ids. There one id stands for two orders, or two ids for one, or two
        reports of the same order are not equal. One of them is wrong then, and nobody knows which: the wrong one could give
        an order the fills of another one, and end it. So all reports that have to do with it are left out, one line names
        them, and the pass is not complete. False comes with the others then.

        A report without a client order id is about the order that has its exchange order id, also if only another one of
        these reports says which one that is.

        Orders of somebody else can be in a list. The same goes for them: if their ids are mixed up, one of them can be ours.
        Only an empty client order id says nothing, so more than one of them can have it.
        """
        orders = self._order_tracker.all_fillable_orders
        says = {(snapshot.client_order_id, snapshot.exchange_order_id) for _, snapshot in reports
                if snapshot.client_order_id is not None and _is_exchange_order_id(snapshot.exchange_order_id)}
        client_ids = {snapshot.client_order_id for _, snapshot in reports}
        exchange_ids = {snapshot.exchange_order_id for _, snapshot in reports}
        known = {(client_order_id, order.exchange_order_id) for client_order_id, order in orders.items()
                 if order.exchange_order_id not in _NO_EXCHANGE_ORDER_ID
                 and (client_order_id in client_ids or order.exchange_order_id in exchange_ids)}
        known |= {(self._owners_of_ids[exchange_order_id], exchange_order_id) for exchange_order_id in exchange_ids
                  if exchange_order_id in self._owners_of_ids}
        known |= {(client_order_id, self._ids_of_orders[client_order_id]) for client_order_id in client_ids
                  if client_order_id in self._ids_of_orders}
        pairs = says | known
        orders_per_id = Counter(exchange_order_id for _, exchange_order_id in pairs)
        ids_per_order = Counter(client_order_id for client_order_id, _ in pairs if client_order_id != "")

        def is_wrong(client_order_id: Optional[str], exchange_order_id: Optional[str]) -> bool:
            return orders_per_id[exchange_order_id] > 1 or ids_per_order[client_order_id] > 1

        wrong = {pair for pair in pairs if is_wrong(*pair)}
        owners = {exchange_order_id: client_order_id for client_order_id, exchange_order_id in pairs}
        # By what a report says about whose it is. The answer to a question about one order can be about another one.
        first: Dict[Tuple[Optional[str], Optional[str]], PolledOrderSnapshot] = {}
        named, unequal, is_one_without_ids = [], set(), False
        for order, snapshot in reports:
            if snapshot.client_order_id is None and snapshot.exchange_order_id in owners:
                snapshot = replace(snapshot, client_order_id=owners[snapshot.exchange_order_id])
            subject = snapshot.client_order_id, None if snapshot.client_order_id else snapshot.exchange_order_id
            if snapshot.client_order_id or _is_exchange_order_id(snapshot.exchange_order_id):
                if not first.setdefault(subject, snapshot).says_the_same_as(snapshot):
                    unequal.add(subject)
            elif order is None:
                is_one_without_ids = True
            named.append((order or orders.get(snapshot.client_order_id), snapshot, subject))
        usable: Dict[str, Tuple[InFlightOrder, PolledOrderSnapshot]] = {}
        for order, snapshot, subject in named:
            pair = snapshot.client_order_id, snapshot.exchange_order_id
            if subject in unequal:
                wrong.add(pair)
            elif order is not None and not is_wrong(*pair):
                usable[order.client_order_id] = order, snapshot
        if wrong:
            self._note_incomplete_pass()
            names = ", ".join(sorted(
                f"{client_order_id!r} with the exchange order id {exchange_order_id!r}"
                for client_order_id, exchange_order_id in wrong))
            self.logger().error(
                f"Reports about orders contradict each other, or what is known already: {names}. None of them is used, and "
                f"these orders are asked for again.")
        if is_one_without_ids:
            self._note_failed_read("A row in the list of the changed orders", PolledAnswerIncompleteError(
                "It does not say which order it is about."))
        return list(usable.values()), not wrong and not is_one_without_ids

    def _note_failed_read(self, what: str, error: Exception):
        """
        The status pass that runs is not complete. An answer that contradicts itself, or what is booked, is an error. The
        text of any other exception can have a part of the answer in it, so only its type is logged.
        """
        self._note_incomplete_pass()
        log = self.logger().error if isinstance(error, PolledAnswerIncompleteError) else self.logger().warning
        has_safe_text = isinstance(error, (PolledRefusalError, PolledAuthError, PolledAnswerIncompleteError))
        log(f"{what} could not be read ({error if has_safe_text else type(error).__name__}). It is asked for again.")

    async def _ask_about_orders(self, request: Awaitable[Any]) -> Any:
        """
        The time includes the wait for the rate limit. Without an end one request could hold up all passes for ever.

        After HTTP 429 nobody asks about orders for as many seconds as Retry-After says, and at least for half of a poll
        interval. Nothing sleeps for that, so nobody who needs the lock has to wait too. If the exchange still refuses after
        that, it is one request per wait. Only the questions about orders wait. A cancel does not.

        The status line and the headers of such an answer are enough: the wait counts from their arrival, and nobody waits
        for the body. See _ConnectionWithoutRedirects.
        """
        waits: List[float] = []
        context = _WAITS.set(waits)
        try:
            return await asyncio.wait_for(request, timeout=self.ORDER_POLL_INTERVAL)
        except PolledAuthError:
            self._note_refused_account()
            raise
        except PolledRefusalError as error:
            if error.status == 429:
                waits.append(-math.inf)  # the exchange can say this in another way than by the HTTP status
            raise
        finally:
            _WAITS.reset(context)
            if waits:
                self._no_orders_until = max(time.monotonic() + self.ORDER_POLL_INTERVAL / 2, *waits)

    async def _read_order(self, order: InFlightOrder) -> Optional[PolledOrderSnapshot]:
        """
        Asks for this order. None if the exchange does not show it, or if it may not be read yet. Raises if the request
        fails, and without a request while the exchange has had too many. Only for who has the lock.
        """
        if not self._may_be_read(order):
            return None
        if self._has_to_wait:
            raise PolledRefusalError(429, "", "There were too many requests, so nothing is asked about orders for a while.")
        self._give_next_turn(order)
        snapshot = await self._ask_about_orders(self._request_order_snapshot(order))
        if snapshot is None:
            self._warn_of_missing_order(order)
        return snapshot

    async def _read_and_use(self, order: InFlightOrder):
        """For a question about this order alone. Raises if it cannot be read, or if the report cannot be used."""
        async with self._reconcile_lock:
            with self._order_tracker.keep_while_read([order]):
                snapshot = await self._read_order(order)
                if snapshot is None:
                    return
                usable, _ = self._without_contradictions([(order, snapshot)])
                if not usable:
                    raise PolledAnswerIncompleteError("The answer contradicts what is known of the exchange order ids.")
                await self._use_snapshot(*usable[0])

    async def _use_snapshot(self, order: InFlightOrder, snapshot: PolledOrderSnapshot):
        """
        A task of the tracker only logs its error. So the order itself has to show that it has its new state: that it is no
        longer tracked if the report ends it, or that it is no longer OPEN after a fill. If not, the report is not used.
        """
        updating = self._apply_snapshot(order, snapshot)
        if updating is None:
            return
        await asyncio.wait({updating})  # it goes on if this is cancelled
        is_tracked = order.client_order_id in self._order_tracker.all_updatable_orders
        if is_tracked and (snapshot.state in _FINAL_STATES or order.current_state is OrderState.OPEN):
            raise PolledAnswerIncompleteError("The tracker could not apply the new state of the order.")

    def _warn_of_missing_order(self, order: InFlightOrder):
        now = time.monotonic()
        warned_at = self._missing_warned_at.get(order.client_order_id, -math.inf)
        if now - warned_at >= CONSTANTS.MISSING_ORDER_WARNING_INTERVAL:
            self._missing_warned_at[order.client_order_id] = now
            self.logger().warning(
                f"The exchange does not show order {order.client_order_id} ({order.exchange_order_id}) of "
                f"{order.trading_pair}. That does not prove that it has ended. So it stays {order.current_state.name}, "
                f"and what it holds stays held.")

    def _apply_snapshot(self, order: InFlightOrder, snapshot: PolledOrderSnapshot) -> Optional[asyncio.Future]:
        """
        Awaits nothing, so nobody sees the order half changed. First its exchange order id, then its creation, then its fills:
        all of that at once. Its new state follows in a task of the tracker, which is given back, None if there is none.

        Raises PolledAnswerIncompleteError if the snapshot is not used, and changes nothing then. With one exception: if the
        exchange calls the order filled, but says that less than its amount is, that part is booked. The order goes on, or
        the fills that are missing would never be asked for.
        """
        self._check_snapshot(order, snapshot)
        order_id, report = order.client_order_id, _BookedReport.of(snapshot)
        kept = self._booked_report(order_id)
        fill = self._new_fill(order, snapshot, kept, report)
        self._enter_exchange_order_id(order_id, snapshot.exchange_order_id)
        is_named_now = order.exchange_order_id in _NO_EXCHANGE_ORDER_ID
        if is_named_now:
            order.update_exchange_order_id(snapshot.exchange_order_id)
        self._order_tracker.report_creation(order)
        if is_named_now:
            self._commit_tracking_states()  # nobody else hears of the id
            self._ask_for_balances_if_a_hold_can_end()
        if fill is not None:
            if fill.source_channel == self._FILL_SOURCE_WITH_ESTIMATED_FEE:
                self.logger().info(
                    f"The exchange does not say the fee of fill {fill.trade_id}. It is booked with an estimate.")
            # First the report: the recorder saves the orders in the same step in which it hears of the fill. A fill that is
            # saved without its report would be booked once more after a restart, as a part of the next one.
            self._booked_reports[order_id] = report
            self._fees_without_fill.pop(order_id, None)
            self._named_fees.pop(order_id, None)
            self._order_tracker.process_trade_update(fill)
        else:
            risen_by = report.fee_token, kept.fee_until(report)
            known = self._fees_without_fill.get(order_id, self._named_fees.get(order_id, (report.fee_token, 0)))
            if risen_by[1] is not None and risen_by != known:
                self._fees_without_fill[order_id] = risen_by
                self._commit_tracking_states()  # the last report need not say the fee any more, also after a restart

        new_state, misc_updates = None, None
        # Whether there is a new fill or not, the kept report has the same filled amount as this one by now. Not by
        # completely_filled_event: that compares only eight decimals, and the exchange can say more.
        booked = report.base
        lacks_fills = snapshot.state is OrderState.FILLED and booked != order.amount
        if snapshot.state in _FINAL_STATES and not lacks_fills:
            new_state = snapshot.state  # a refusal after a fill becomes a cancel in the tracker, see _process_and_save
            if new_state is OrderState.FAILED:
                misc_updates = {
                    "error_type": PolledRefusalError.__name__,
                    "error_message": "The exchange has refused the order after it had accepted it."}
        elif order.current_state is OrderState.OPEN and booked > 0:
            new_state = OrderState.PARTIALLY_FILLED
        updating = None
        if new_state is not None:
            updating = self._order_tracker.process_order_update(OrderUpdate(
                client_order_id=order.client_order_id, exchange_order_id=order.exchange_order_id,
                trading_pair=order.trading_pair, update_timestamp=snapshot.update_time, new_state=new_state,
                misc_updates=misc_updates))
        if lacks_fills:
            raise PolledAnswerIncompleteError(
                "The exchange calls the order filled, but says that less than its amount is. It stays open.")
        return updating

    def _booked_report(self, order_id: str) -> _BookedReport:
        """What the exchange had said of this order when its last fill was booked, zero for all if it has none yet."""
        return self._booked_reports.get(order_id, _BookedReport())

    def _booked_base(self, order_id: str) -> Decimal:
        return self._booked_report(order_id).base

    def _check_snapshot(self, order: InFlightOrder, snapshot: PolledOrderSnapshot):
        """
        Raises PolledAnswerIncompleteError if this is not about the order, or cannot be true of it. What is booked already is
        what the kept report says. The exchange order id has its own check, see _enter_exchange_order_id. If the exchange
        says that one only, _without_contradictions has filled in the client order id.

        If the value of the fills is another one, but nothing new has filled, one of the two numbers is wrong. It can be the
        filled amount, and then the order would end without its last fill. So it is with the first report too: the value and
        the average price of nothing are zero. A fee can change without a fill, see _name_fees_of_ended_orders.
        """
        problem = None
        booked, booked_value, _, _ = self._booked_report(order.client_order_id)
        cumulative, value = snapshot.cumulative_base, snapshot.cumulative_quote
        numbers = cumulative, value, snapshot.cumulative_fee, snapshot.average_price
        if snapshot.client_order_id != order.client_order_id:
            problem = "The answer has another client order id, or none that would say which order it is about."
        elif snapshot.trading_pair != order.trading_pair:
            problem = "The answer has another pair than the order."
        elif snapshot.is_buy is not (order.trade_type is TradeType.BUY):
            problem = "The answer has another side than the order."
        elif snapshot.state not in _SNAPSHOT_STATES:
            problem = "The exchange has a word for the state of the order that is not in the list."
        elif not _is_number(cumulative):
            problem = "The filled amount is missing or is not a number."
        elif cumulative < booked:
            problem = f"The filled amount {cumulative} is lower than the {booked} that are booked already."
        elif cumulative > order.amount:
            problem = f"The filled amount {cumulative} is higher than the amount {order.amount} of the order."
        elif value is not None and not _is_number(value):
            problem = "The value of the fills is not a number."
        elif cumulative > 0 and value is not None and value <= 0:
            problem = "The value of the fills is not above zero, but something has filled."
        elif not all(_has_few_digits(number) for number in numbers if _is_number(number)):
            problem = (
                f"A number has more than {_MAX_REPORT_DECIMAL_PLACES} decimal places or more than {_MAX_REPORT_DIGITS} "
                f"digits, so it could not be compared exactly. The order stays as it is.")
        elif cumulative == booked and None not in (value, booked_value) and value != booked_value:
            problem = f"The value of the fills is {value} and was {booked_value}, but the filled amount is the same."
        elif cumulative == 0 and _is_positive(snapshot.average_price):
            problem = "The fills have an average price, but nothing has filled."
        if problem is not None:
            raise PolledAnswerIncompleteError(problem)

    def _enter_exchange_order_id(self, client_order_id: str, exchange_order_id: Any):
        """
        The one way in which an order gets its exchange order id, wherever it comes from: from the answer to its placing, from
        a report, from what was saved, or from an update of the tracker. Raises PolledAnswerIncompleteError, and enters
        nothing, if that is no id, if the order has another one, or if another order has this one.

        The register alone does not say everything: an id that was saved for two orders is entered for the first one only. So
        what the orders of the tracker have counts too, for both of the two questions. Then neither of those two orders can
        be the one that is meant by this id, also not the first one.
        """
        if not _is_exchange_order_id(exchange_order_id):
            raise PolledAnswerIncompleteError("The answer does not say the exchange order id.")
        orders = self._order_tracker.all_fillable_orders
        order = orders.get(client_order_id)
        its_ids = self._ids_of_orders.get(client_order_id), None if order is None else order.exchange_order_id
        if any(its_id not in (*_NO_EXCHANGE_ORDER_ID, exchange_order_id) for its_id in its_ids):
            raise PolledAnswerIncompleteError(
                "The answer has a second exchange order id for the order, which keeps the first one.")
        owners = {order_id for order_id, other in orders.items() if other.exchange_order_id == exchange_order_id}
        owners.add(self._owners_of_ids.get(exchange_order_id, client_order_id))
        if owners != {client_order_id}:
            raise PolledAnswerIncompleteError(
                "The answer has the exchange order id of another order, whose fills would be booked twice.")
        self._ids_of_orders[client_order_id] = exchange_order_id
        self._owners_of_ids[exchange_order_id] = client_order_id

    def _new_fill(self, order: InFlightOrder, snapshot: PolledOrderSnapshot, kept: _BookedReport,
                  report: _BookedReport) -> Optional[TradeUpdate]:
        """
        One fill for all that has filled between the kept report and the new one, None if nothing has. Its trade id comes
        from the running total, so the same report gives the same id again, also after a restart. Raises if its price cannot
        be worked out.

        If one of the two reports does not say the value of all fills, that of this one cannot be told from it. Then its
        price is the average of all fills.

        Also raises if the recorder has no room for its price or its amount. The fill would be booked here and be missing in
        the database for ever. So the kept report stays, and the order goes on: a later report can have more fills, and
        another price for all of them together.
        """
        amount = _EXACT.subtract(report.base, kept.base)
        if amount == 0:
            return None
        value, price, average = None, None, snapshot.average_price
        if report.quote is not None and kept.quote is not None:
            value = _EXACT.subtract(report.quote, kept.quote)
            price = value / amount
        elif _is_positive(average):
            price = average
            value = price * amount
        if not _is_positive(value) or not _is_positive(price):
            raise PolledAnswerIncompleteError("The price of a new fill cannot be worked out from the answer.")
        if max(price, amount) > _MAX_RECORDED_NUMBER:
            raise PolledAnswerIncompleteError("The price or the amount of a new fill is too large to be recorded.")
        fee, is_estimated = self._fee_of_new_fill(order, kept, report, amount, price)
        return TradeUpdate(
            trade_id=self._trade_id(order.client_order_id, report.base), client_order_id=order.client_order_id,
            exchange_order_id=snapshot.exchange_order_id, trading_pair=order.trading_pair,
            fill_timestamp=snapshot.update_time if _is_time(snapshot.update_time) else self._time(),
            fill_price=price, fill_base_amount=amount, fill_quote_amount=value, fee=fee,
            received_timestamp_ms=int(self._time() * 1e3),
            source_channel=self._FILL_SOURCE_WITH_ESTIMATED_FEE if is_estimated else self._FILL_SOURCE)

    @staticmethod
    def _trade_id(client_order_id: str, cumulative_base: Decimal) -> str:
        """Not by Decimal.normalize(), which rounds to 28 digits: two totals could get the same id."""
        amount = f"{cumulative_base:f}"
        return f"{client_order_id}-{amount.rstrip('0').rstrip('.') if '.' in amount else amount}"

    def _fee_of_new_fill(self, order: InFlightOrder, kept: _BookedReport, report: _BookedReport, amount: Decimal,
                         price: Decimal) -> Tuple[TradeFeeBase, bool]:
        """
        The fee, and whether it is only an estimate: that of a taker, as in the hold. The exchange says the fee of all fills
        together, so that of the new one is what it has risen by since the kept report. A reported fee is an amount of a
        token, and an estimate is a percentage.
        """
        estimate = self.get_fee(
            order.base_asset, order.quote_asset, order.order_type, order.trade_type, amount, price, is_maker=False)
        risen_by = kept.fee_until(report)
        if risen_by is None:
            return estimate, True
        return type(estimate)(flat_fees=[TokenAmount(report.fee_token, risen_by)]), False

    def _name_fees_of_ended_orders(self):
        """
        A fee that rises without a new fill is booked with the next one. When the order has ended there is none any more. So
        the amount is in no trade, and only this line says it, once.

        Not while the order is still being read: that answer can have one more fill, which takes the amount with it, or can
        say another amount. So this is called after an update that ends an order, and again when a reading is over.

        The tracker keeps an order that has ended for a while, and somebody can still ask for it then. The same answer names
        nothing again, see _apply_snapshot. Only another amount is new. A fill that comes as late as that takes the amount
        with it all the same, so the line does not rule it out.
        """
        for order_id in self._fees_without_fill.keys() - self._order_tracker.orders_in_progress.keys():
            token, amount = self._named_fees[order_id] = self._fees_without_fill.pop(order_id)
            if amount != 0:
                self.logger().warning(
                    f"The fee of order {order_id} has changed by {amount} {token} after its last fill, and the order has "
                    f"ended. That amount is in no trade, unless the exchange still reports one more fill of the order.")

    async def _update_orders_fills(self, orders: List[InFlightOrder]):
        """The state of an order comes with its fills, so both are applied. As in a pass, first all of them are read."""
        async with self._reconcile_lock:
            with self._order_tracker.keep_while_read(orders):
                reports = []
                for order in orders:
                    reports += await self._read_in_turn(order)
                await self._use_reports(reports)

    async def _all_trade_updates_for_order(self, order: InFlightOrder) -> List[TradeUpdate]:
        """All of them are booked already when this returns. Whoever books them once more changes nothing."""
        await self._read_and_use(order)
        return list(order.order_fills.values())

    async def _request_order_status(self, tracked_order: InFlightOrder) -> OrderUpdate:
        """
        The state that the order has once the answer is applied. If the exchange does not show the order, that is the one it
        had before, and no error: nobody may take it for lost because of that. While nothing is asked because of too many
        requests, this raises the error of HTTP 429: nobody may take the state from before for an answer.
        """
        await self._read_and_use(tracked_order)
        return OrderUpdate(
            client_order_id=tracked_order.client_order_id, exchange_order_id=tracked_order.exchange_order_id,
            trading_pair=tracked_order.trading_pair, update_timestamp=self._time(), new_state=tracked_order.current_state)

    async def _update_lost_orders_status(self):
        """
        Asks for nothing: each status pass reads these orders too. The base class would ask for them twice every few seconds,
        and would forget one that the exchange does not show, because its state is FAILED already.
        """

    # === Prices ===

    def _last_good_quote(self, trading_pair: str) -> Optional[PolledQuote]:
        """
        It can be too old: see PolledQuote.is_old. None for a pair that was removed, until it is in the list again. A pair
        that was never in the list has a price for those who ask.
        """
        is_removed = trading_pair in self._removed_at and trading_pair not in self.trading_pairs
        return None if is_removed else self._last_quotes.get(trading_pair)

    async def _update_quotes(self, trading_pairs: List[str]):
        """
        Asks once. The last good quote of a pair stays, with its age, if the answer comes too late, is not good or may not
        replace it. The answer to a request from before the removal of a pair never counts for it.
        """
        self._quote_requests += 1
        request, asked_at = self._quote_requests, time.monotonic()
        books = await asyncio.wait_for(self._request_quotes(trading_pairs), timeout=CONSTANTS.QUOTE_REQUEST_TIMEOUT)
        for trading_pair in trading_pairs:
            book = books.get(trading_pair)
            if book is None or not book.is_good or request <= self._removed_at.get(trading_pair, 0):
                continue
            quote = PolledQuote(book, asked_at, request)
            if quote.may_replace(self._last_quotes.get(trading_pair)):
                self._last_quotes[trading_pair] = quote

    async def _get_last_traded_price(self, trading_pair: str) -> float:
        quote = self._last_good_quote(trading_pair)
        if quote is None or quote.is_old:
            await self._update_quotes([trading_pair])
            self._orderbook_ds.update_books()  # the book must not go on showing the quote that was too old
        quote = self._orderbook_ds.quote_to_show(trading_pair)
        if quote is None:
            raise PolledAnswerIncompleteError(f"There is no good price for {trading_pair}.")
        return float(quote.book.price)

    # === Requests ===

    async def _update_balances(self):
        """
        Asks at most once per BALANCE_POLL_INTERVAL, and in between only if a hold waits for its end. The answer ends the
        holds of the orders whose outcome was known when it was asked for. No other answer does: it can be from before the
        exchange had the order.

        One request at a time. Who comes while one is under way waits for it, and then asks only for what it has left open.
        So the answers arrive in the order of the requests, and the last one counts for everything: for the balances, for
        the holds, and for whether the exchange refuses the key. But the orders are asked for at the same time. If the key was
        refused there while this request was under way, its answer can be older than that, and only the next one counts.

        Also raises if the last request has failed and the next one is not due yet. Otherwise it would look as if the
        balances were good again.
        """
        async with self._balance_lock:
            ending = self._orders_whose_hold_can_end
            asked_at = time.monotonic()
            if not ending and asked_at - self._balances_asked_at < self.BALANCE_POLL_INTERVAL:
                if not self._are_balances_good:
                    raise PolledAnswerIncompleteError(
                        "The last request for the balances has failed, and the next one is not due yet.")
                return
            self._balances_asked_at = asked_at
            refusals = self._account_refusals
            try:
                balances = await self._read_balances()
            except Exception as error:
                self._are_balances_good = False
                self._is_settled = False  # at once, also if this request was made for a hold and not by a pass
                if isinstance(error, PolledAuthError):
                    self._note_refused_account()
                raise
            for order_id in ending:
                self._holds.pop(order_id, None)
            self._account_balances = {token: total for token, (total, _) in balances.items()}
            self._available_on_exchange = {token: available for token, (_, available) in balances.items()}
            self._has_read_balances = True
            # Not if the last order has ended while a pass still reads it: that can fail, so the end of the pass decides.
            if not self._order_tracker.orders_in_progress and not self._has_read_failed:
                self._has_read_orders = True  # there is none to read
            self._are_balances_good = True
            if refusals == self._account_refusals:
                self._is_account_refused = False
            if ending:
                self._commit_tracking_states()  # without the holds that have ended
        self._ask_for_balances_if_a_hold_can_end()

    def _note_refused_account(self):
        """Until a request for the balances that is made from now on has worked. See _update_balances."""
        self._is_account_refused = True
        self._account_refusals += 1

    async def _read_balances(self) -> Dict[str, Tuple[Decimal, Decimal]]:
        try:
            # The loop that asks for the orders waits for this too, and at most for one other request before it. So both
            # have to be over before the next poll is due.
            balances = await asyncio.wait_for(self._request_balances(), timeout=self.ORDER_POLL_INTERVAL / 2)
        except asyncio.TimeoutError as error:
            raise self._without_details(error) from None
        if not all(isinstance(amount, Decimal) and amount.is_finite() for row in balances.values() for amount in row):
            raise PolledAnswerIncompleteError("An amount in the answer about the balances is not a number.")
        # One of the two is wrong then, and nobody knows which. Zero available is never too much, whatever the total is.
        if any(available > max(total, Decimal(0)) for total, available in balances.values()):
            raise PolledAnswerIncompleteError("The answer about the balances has more available of a token than in total.")
        return balances

    async def _api_request(self, path_url: str, *args, **kwargs) -> Dict[str, Any]:
        """
        The web layer puts the URL with its query and the body of the answer into its errors, and the loops of the base
        class log them. So each of them is replaced here by one that says what happened without these.
        """
        placing = _PLACING.get()
        if placing is not None:
            placing.begin_request()  # here too: a request can also fail before it is about to leave
        try:
            return await super()._api_request(path_url, *args, **kwargs)
        except (IOError, aiohttp.ClientError, ValueError) as error:
            raise self._without_details(error) from None

    @staticmethod
    def _without_details(error: Exception) -> Exception:
        if isinstance(error, _NOT_SENT_ERRORS):  # first of all, because one of them is a timeout too
            return NoConnectionError(f"There is no connection to the exchange ({type(error).__name__}).")
        if isinstance(error, asyncio.TimeoutError):
            return asyncio.TimeoutError("The exchange did not answer in time.")
        status = re.search(r"HTTP status is (\d+)", str(error))
        if status is not None:
            return PolledRefusalError(int(status[1]), "", "The exchange answered with an error.")
        if isinstance(error, (aiohttp.ContentTypeError, ValueError)):
            return PolledAnswerIncompleteError("The answer of the exchange cannot be read.")
        return ConnectionError(f"The connection to the exchange failed ({type(error).__name__}).")

    @staticmethod
    def _answer_of(error: Exception) -> Any:
        """
        The answer that came with an HTTP error of the web layer, None if not all of it can be read. An exchange class takes
        the code only from here: a text that was cut can still show a code of its list, and proves nothing.
        """
        try:
            return json.loads(str(error).partition(". Error: ")[2])
        except ValueError:
            return None
