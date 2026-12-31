import asyncio
import copy
import hashlib
import importlib.util
import inspect
import json
import math
import re
import time
import uuid
from abc import abstractmethod
from collections import Counter
from contextvars import ContextVar
from dataclasses import dataclass, fields, replace
from decimal import Context, Decimal
from fractions import Fraction
from typing import (
    AbstractSet,
    Any,
    Awaitable,
    Callable,
    Dict,
    FrozenSet,
    List,
    NamedTuple,
    Optional,
    Set,
    Tuple,
)

import aiohttp

from hummingbot.client.settings import AllConnectorSettings
from hummingbot.connector.client_order_tracker import ClientOrderTracker
from hummingbot.connector.constants import s_decimal_NaN
from hummingbot.connector.exchange_py_base import ExchangePyBase
from hummingbot.connector.utilities.polled_exchange import polled_constants as CONSTANTS
from hummingbot.connector.utilities.polled_exchange.polled_errors import (
    OrderNotSentError,
    PolledAnswerIncompleteError,
    PolledAuthError,
    PolledOrderMissingError,
    PolledRefusalError,
    raise_if_best_prices_only,
)
from hummingbot.connector.utilities.polled_exchange.polled_order_book_data_source import (
    PolledBook,
    PolledOrderBookTracker,
    PolledQuote,
    _is_positive,
)
from hummingbot.connector.utils import split_hb_trading_pair
from hummingbot.core.data_type.cancellation_result import CancellationResult
from hummingbot.core.data_type.common import OrderType, TradeType
from hummingbot.core.data_type.in_flight_order import InFlightOrder, OrderState, OrderUpdate, TradeUpdate
from hummingbot.core.data_type.order_book_query_result import ClientOrderBookQueryResult
from hummingbot.core.data_type.trade_fee import TokenAmount, TradeFeeBase, TradeFeeSchema
from hummingbot.core.utils.async_utils import safe_ensure_future
from hummingbot.core.utils.estimate_fee import build_trade_fee
from hummingbot.core.web_assistant.connections.connections_factory import ConnectionsFactory
from hummingbot.core.web_assistant.connections.data_types import RESTMethod, RESTRequest, RESTResponse
from hummingbot.core.web_assistant.connections.rest_connection import RESTConnection

_NO_EXCHANGE_ORDER_ID = (None, "", CONSTANTS.UNKNOWN_EXCHANGE_ORDER_ID)
_FINAL_STATES = (OrderState.FILLED, OrderState.CANCELED, OrderState.FAILED)
_SNAPSHOT_STATES = (OrderState.OPEN, OrderState.PARTIALLY_FILLED, *_FINAL_STATES)
# How far an order has come with each state. It only ever goes on. A state that is not in here takes no order anywhere.
_STEPS = {
    OrderState.PENDING_CREATE: 0, OrderState.OPEN: 1, OrderState.PARTIALLY_FILLED: 2, OrderState.PENDING_CANCEL: 3,
    **dict.fromkeys(_FINAL_STATES, 4)}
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
    """Not every database takes a text with characters that cannot be printed."""
    return isinstance(value, str) and value.isprintable() and value.strip() != ""


def _is_exchange_order_id(value: Any) -> bool:
    """The only place that decides this, for the answer to a placing and for a report. No blank may be at one of its ends."""
    return _is_text(value) and value == value.strip() and value not in _NO_EXCHANGE_ORDER_ID


def _is_trading_pair(value: Any) -> bool:
    """Two tokens with one hyphen in between, and no blank anywhere. So a pair that is only written badly is none."""
    return _is_text(value) and re.fullmatch(r"[^\s-]+-[^\s-]+", value) is not None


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

    def __init__(self, order: InFlightOrder, stops: int, balance_failures: int):
        self.order = order
        self.stops = stops
        self.balance_failures = balance_failures
        self.has_left = False  # the request that places the order
        self.is_followed = False  # whether another request has begun after that one

    def begin_request(self):
        """For each request, before anything can go wrong with it."""
        self.is_followed = self.has_left


# None in every task that does not place an order. See _check_before_sending.
_PLACING: ContextVar[Optional[_Placing]] = ContextVar("placing", default=None)

# An HTTP refusal of an order request counts as soon as its status arrives. Its body can still be needed to decide
# what happened to the order itself, or it may never arrive.
_ORDER_REFUSAL: ContextVar[Optional[Callable[[int], None]]] = ContextVar("order_refusal", default=None)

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


def _safe_text(error: Exception) -> str:
    """For a log line. The text of any other exception can have a part of an answer in it, so that one gives only its type."""
    has_safe_text = isinstance(error, (PolledRefusalError, PolledAuthError, PolledAnswerIncompleteError))
    return str(error) if has_safe_text else type(error).__name__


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
        refused = _ORDER_REFUSAL.get()
        if refused is not None and request.method is RESTMethod.POST and aiohttp_resp.status in (401, 403):
            refused(aiohttp_resp.status)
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
        JSON can have a list, a number or a blank where an id should be. That is the id of no order, and neither is the text
        for an unknown id, or one with a blank at one of its ends. It becomes the empty text, which is not the id of an order
        either, but can be looked up and compared like any other. So it spoils this report only, and names no other order.
        """
        for name in ("client_order_id", "exchange_order_id"):
            value = getattr(self, name)
            if value is not None and not _is_exchange_order_id(value):
                object.__setattr__(self, name, "")

    @property
    def names_fee(self) -> bool:
        """A fee without its token, or one that is no number, is not known."""
        return _is_number(self.cumulative_fee) and _is_text(self.fee_token)

    def is_about(self, order: InFlightOrder) -> bool:
        """By one of the two ids."""
        is_id_known = order.exchange_order_id not in _NO_EXCHANGE_ORDER_ID
        return self.client_order_id == order.client_order_id or (
            is_id_known and self.exchange_order_id == order.exchange_order_id)

    def says_the_same_as(self, other: "PolledOrderSnapshot") -> bool:
        """Two reports are compared before anybody has looked at their numbers. So never by ==, see _comparable."""
        return all(
            _comparable(getattr(self, part.name)) == _comparable(getattr(other, part.name)) for part in fields(self))


class _BookedReport(NamedTuple):
    """
    What the exchange had said about an order when its last fill was booked: the running totals of that report. The next
    fill is the difference between a new report and this one, and nothing else. An order without a fill has zero for all.

    The fees are the sum of what was booked as one so far, for each token on its own. The estimates are in there, all of them
    in the quote token. The value is None if that report did not say it. Each number is saved as a text, which Decimal reads
    and writes without a change.
    """
    base: Decimal = Decimal(0)
    quote: Optional[Decimal] = Decimal(0)
    fees: Dict[str, Decimal] = {}

    @classmethod
    def from_texts(cls, texts: List[Any]) -> "_BookedReport":
        base, quote, fees = texts
        fees = {token: Decimal(fee) for token, fee in fees.items()}
        return cls(Decimal(base), None if quote is None else Decimal(quote), fees)

    def to_texts(self) -> List[Any]:
        fees = {token: str(fee) for token, fee in self.fees.items()}
        return [str(self.base), None if self.quote is None else str(self.quote), fees]

    def followed_by(self, snapshot: PolledOrderSnapshot, fee: TokenAmount) -> "_BookedReport":
        """Once the fill is booked that is the difference between the two, with this fee."""
        fees = {**self.fees, fee.token: _EXACT.add(self.fees.get(fee.token, 0), fee.amount)}
        return _BookedReport(snapshot.cumulative_base, snapshot.cumulative_quote, fees)

    def fee_until(self, snapshot: PolledOrderSnapshot) -> Optional[TokenAmount]:
        """
        The named total less what is booked in its token, which is below zero after an estimate that was too high. None if the
        snapshot names none. What is booked in another token does not count: only a rate could say what it is worth in this one.
        """
        if not snapshot.names_fee:
            return None
        booked = self.fees.get(snapshot.fee_token, 0)
        return TokenAmount(snapshot.fee_token, _EXACT.subtract(snapshot.cumulative_fee, booked))


class PolledOrderTracker(ClientOrderTracker):
    """
    An order ends in one of three ways only: the exchange has refused its placing for certain, a status pass applies a
    report that says so, or the exchange does not know the order by the rule for missing orders, see _end_missing_orders.
    Whatever else calls it ended is dropped with one line, and the next pass asks for the order.

    What has ended has ended. The base class still knows such an order for a while, but nothing changes it any more.
    """

    def fetch_order(self, client_order_id: Optional[str] = None,
                    exchange_order_id: Optional[str] = None) -> Optional[InFlightOrder]:
        """Never by the text for an unknown exchange order id: more than one order can have it."""
        is_known = exchange_order_id not in _NO_EXCHANGE_ORDER_ID
        return super().fetch_order(client_order_id, exchange_order_id if is_known else None)

    def start_tracking_order(self, order: InFlightOrder):
        self._connector._register_order(order)
        self._connector._ended_orders.pop(order.client_order_id, None)  # if somebody tracks it once more
        self._connector._sent_at[order.client_order_id] = time.monotonic()  # _check_before_sending sets it anew
        super().start_tracking_order(order)

    def stop_tracking_order(self, client_order_id: str):
        """Every order leaves through here, also each one that has ended: the base class calls this for it."""
        order = self.active_orders.get(client_order_id)
        if order is not None:
            super().stop_tracking_order(client_order_id)
            self._connector._note_end(order)

    def process_trade_update(self, trade_update: TradeUpdate):
        if trade_update.client_order_id in self.active_orders:
            super().process_trade_update(trade_update)

    async def process_order_not_found(self, client_order_id: str):
        """The base class would call the order failed after some of these. So there are no lost orders here."""
        self._drop_end("not found", client_order_id)

    def _drop_end(self, what: str, order_id: Optional[str], exchange_order_id: Optional[str] = None):
        order = self.fetch_order(order_id, exchange_order_id)
        if order is not None and order.client_order_id in self.active_orders:
            self._connector._dropped_ends.add(order.client_order_id)
        self._connector.logger().warning(
            f"An end of order {order_id or exchange_order_id} ({what}) is not applied, because it does not come from a "
            f"status pass. The next pass asks for the order if it is still open.")

    async def _process_order_update(self, order_update: OrderUpdate):
        """
        For all that does not come from a report: the answer to a placing, its refusal, the end of a missing order, and
        whatever else somebody hands on. An update whose exchange order id belongs to another order, or is a second one for
        this order, is not used at all: nobody knows which of the two orders it is about.

        The recorder saves the orders when one was created, and when one that was created has filled or ends. Nobody else
        saves the end of one that was refused.
        """
        order_id, new_id = order_update.client_order_id, order_update.exchange_order_id
        is_refusal = order_update.new_state is OrderState.FAILED and order_id in self._connector._refused_orders
        order = self.fetch_order(order_id, new_id)
        if order_update.new_state in _FINAL_STATES and not is_refusal:
            # After a cancel that has worked the base class says once more what a report has said already.
            if order is None or order.current_state is not order_update.new_state:
                self._drop_end(order_update.new_state.name, order_id, new_id)
            return
        if order is None or order.client_order_id not in self.active_orders:
            self._connector._refused_orders.discard(order_id)  # it had left before its refusal arrived
            return
        if new_id not in _NO_EXCHANGE_ORDER_ID:
            try:
                self._connector._enter_exchange_order_id(order_id or order.client_order_id, new_id)
            except PolledAnswerIncompleteError as error:
                self._connector.logger().error(f"An update of order {order.client_order_id} is not used. {error}")
                return
        self.apply_state(order, order_update, is_end_proven=is_refusal)
        if is_refusal:
            self._connector._commit_tracking_states()
        self._connector._ask_for_balances_if_a_hold_can_end()

    def apply_state(self, order: InFlightOrder, order_update: OrderUpdate, is_end_proven: bool = False):
        """
        The one place in which the state of an order changes, at once and with all that others hear of it. Changes nothing if
        the order has come as far already: who has asked for its state while it was being placed can hand that on much later.

        Once the clock of the bot has let go of the connector, the base class has no time for its updates. The order would be
        saved without one.

        :param is_end_proven: only those that know it say True: a refusal of the placing, the rule for missing orders, and a
            report that a status pass applies. Without it an end is dropped here too.
        """
        previous, new_state = order.current_state, order_update.new_state
        if new_state in _FINAL_STATES and not is_end_proven:
            self._drop_end(new_state.name, order.client_order_id)
            return
        if _STEPS.get(new_state, 0) <= _STEPS.get(previous, 0):
            return
        if not _is_time(order_update.update_timestamp):
            order_update = order_update._replace(update_timestamp=self._connector._time())
        order.update_with_order_update(order_update)
        # The base class reports no creation with a cancel that is under way, and later it would be too late for that.
        self._trigger_order_creation(order, previous, OrderState.OPEN if new_state is OrderState.PENDING_CANCEL else new_state)
        self._trigger_order_completion(order, order_update)


class PolledExchangeBase(ExchangePyBase):
    """An exchange that is only asked, never listened to: no stream for the prices, and none for the account."""

    ORDER_POLL_INTERVAL = CONSTANTS.ORDER_POLL_INTERVAL
    QUOTE_POLL_INTERVAL = CONSTANTS.QUOTE_POLL_INTERVAL
    BALANCE_POLL_INTERVAL = CONSTANTS.BALANCE_POLL_INTERVAL
    # What an order holds is saved with the order itself, under this key.
    _HOLD_STATE_KEY = "polled_hold"
    # So is the last report of the exchange that was booked, if there is one. See _BookedReport.
    _REPORT_STATE_KEY = "polled_report"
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
    # The recorder never puts a saved order together by itself: without its fingerprint it would count as damaged.
    SAVES_ORDERS_WITH_FINGERPRINT = True
    _REFUSED_CANCEL_IN_STATUS = "new_orders_allowed (the exchange has refused a cancel)"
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
        # Webull already counts its stops before it calls stop_network of the base.
        self._count_stops_in_base = not hasattr(self, "_stops")
        if self._count_stops_in_base:
            self._stops = 0
        self._placing_in_progress: Set[str] = set()  # the client order ids whose placing is not answered yet
        self._waiting_to_be_sent: Set[str] = set()  # those of them whose request has not left yet
        # None between buy or sell and the first step of the placing task. After saving, only the task that can send it.
        self._pending_sends: Dict[str, Optional[asyncio.Task]] = {}
        # Orders given up before sending, refused for certain or ended by the rule for missing orders, until the
        # tracker has reported their failure.
        self._refused_orders: Set[str] = set()
        # By client order id: the token, and how much of it, as it was saved. See _holds_of_today.
        self._holds: Dict[str, Tuple[str, Decimal]] = {}
        # By client order id: what was saved, as it is. While there is one, no new order is sent. See restore_tracking_states.
        self._damaged_orders: Dict[str, Any] = {}
        # The client order ids that came back with a start and were not looked up since. While there is one, no new order is
        # sent. An order is looked up once a report about it was applied, or once the exchange has answered without showing it,
        # in whatever pass. An answer that cannot be used is none.
        self._not_looked_up: Set[str] = set()
        self._available_on_exchange: Dict[str, Decimal] = {}  # as the exchange said it last, without the holds
        self._balances_asked_at = -math.inf  # of time.monotonic()
        self._balance_generations: Dict[str, float] = {}
        self._balance_lock = asyncio.Lock()  # one request for the balances at a time, see _update_balances
        self._are_balances_good = False  # whether the last one has worked
        self._balance_failures = 0  # to recognize a failed read since buy or sell
        # True from a refusal of the key or the signature until a request for the balances that was made after it has worked.
        # Any other error says nothing about the key.
        self._is_account_refused = False
        self._is_cancel_refused = False  # a balance read says nothing about permission to cancel
        self._account_refusals = 0  # how many there were
        self._balance_task: Optional[asyncio.Task] = None  # see _ask_for_balances_if_a_hold_can_end
        self._pass_lock = asyncio.Lock()  # one status pass at a time, so each one knows its own failures
        self._has_read_failed = False  # one of the status pass that runs, or of the last one
        self._is_settled = False  # whether the last status pass since the start was complete, and nothing has failed since
        self._has_read_orders = False  # whether all tracked orders could be read once, together with the balances
        self._reconcile_lock = asyncio.Lock()  # one at a time asks for orders and applies the answers
        self._no_orders_until = -math.inf  # of time.monotonic(), see _ask_about_orders
        self._is_list_put_off = False  # whether the next pass leaves out the list of the changed orders, see _read_list
        self._has_more_changes = False  # a page of the current list has named a next one
        self._retry_single_orders = False  # the unfinished list also used up the time of a single lookup
        # By client order id, until the order ends: whether the tracker has dropped an end of it that nobody has asked for
        # since; its place in the row of those that are asked for, the first one is next; when it was last named as missing,
        # by time.monotonic(); and its last report that was booked, saved with the order.
        self._dropped_ends: Set[str] = set()
        self._turns: Dict[str, None] = {}
        self._missing_warned_at: Dict[str, float] = {}
        self._booked_reports: Dict[str, _BookedReport] = {}
        # The same for the rule for missing orders, both by time.monotonic() and in memory only: when the request that places
        # the order has left, or when the order came back with a start; and when each of its misses in a row was counted. See
        # _count_miss.
        self._sent_at: Dict[str, float] = {}
        self._misses: Dict[str, List[float]] = {}
        # And whether a question about one order has given a report about it, usable or not. Never saved, see _was_shown.
        self._shown_orders: Set[str] = set()
        self._cancels_under_way: Counter = Counter()  # by client order id: how many of them right now, see _was_shown
        # Whether a direct question has given a report about its order that could be used, since the start.
        self._has_found_an_order = False
        self._accepted_cancellations: Set[str] = set()  # also until the order ends, see accepted_cancellations
        self._ended_orders: Dict[str, Decimal] = {}  # by client order id: how much base was booked, see _is_late
        # The one register of the exchange order ids, in both directions. An order has one id, and no other order gets that
        # id, or both would book the same fills. The entries stay as they are after the end of an order, and no report about
        # it adds one. See _enter_exchange_order_id.
        self._ids_of_orders: Dict[str, str] = {}
        self._owners_of_ids: Dict[str, Set[str]] = {}  # more than one only if two came with it, see _register_order
        self._changes_since = 0.0  # when the last list of changed orders was asked for that could be used as a whole
        self._is_save_due = False  # whether the last try of _commit_tracking_states has failed, see _reconcile_orders
        super().__init__(balance_asset_limit, rate_limits_share_pct)
        # An exchange that is not in the settings has no DEFAULT_FEES yet, and no bot can use it.
        self._default_fee_percent: Optional[Decimal] = None
        setting = AllConnectorSettings.get_connector_settings().get(self.name)
        if setting is not None:
            # DEFAULT_FEES come from another run of the file that has them. The settings do not keep them: whoever asks there
            # for the fees writes what the owner has set over them, for good, and that can be before a connector is made.
            spec = importlib.util.find_spec(f"{setting.module_path().rpartition('.')[0]}.{setting.base_name()}_utils")
            utils = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(utils)
            schemas, default = [self.trade_fee_schema()], getattr(utils, "DEFAULT_FEES", None)
            if default is not None:
                schemas.append(AllConnectorSettings._validate_trade_fee_schema(self.name, default))
                self._default_fee_percent = schemas[-1].taker_percent_fee_decimal
            else:  # the settings take that for 0 percent, but a fee that is not known is never zero
                problem = f"{spec.name} has no DEFAULT_FEES, so nothing says what a fill costs whose fee is not named."
                if self.is_trading_required:
                    raise ValueError(problem)
                self.logger().warning(problem)
            for fees in schemas:
                percentages = fees.maker_percent_fee_decimal, fees.taker_percent_fee_decimal
                if not all(map(_is_number, percentages)) or fees != TradeFeeSchema(None, *percentages):
                    raise ValueError(
                        f"The fees of {self.name} have a fixed charge, a token of their own for the percentage, or a "
                        f"percentage that is no number or is taken from the base. Here a fee is a plain percentage.")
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

        In a class with RECOGNIZES_NOT_FOUND_ORDERS some of these answers can end an order, see _count_miss. So there each
        order is asked for by its client order id, also one whose exchange order id is known, and None is only the answer by
        which the exchange says that it does not have this order. In any other class None is also a complete answer that does
        not show the order.

        An answer that has one of the two ids is a report, and always becomes a snapshot. A part of it that is missing or
        cannot be read is None there, or a NaN if it should be a number, and never an error: that would hide from
        _note_shown that the exchange has shown the order.

        Everything else that goes wrong raises, PolledAuthError if the exchange refuses the signature, the key or the token.
        Too many requests are a PolledRefusalError with HTTP status 429, whatever the exchange calls them: see
        _ask_about_orders. The same goes for the list below.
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

    async def _send_cancel(self, order: InFlightOrder) -> bool:
        """
        Asks the exchange once to cancel this order. True if it has accepted that, False if its answer says that there is
        nothing to cancel: the order has ended, or the exchange does not have it. Both are only a reason to ask for the order
        at once. Everything else raises. Then nobody knows what has become of the cancel, and the next pass asks.

        If the answer shows that the exchange has the order, the class hands it to _note_shown in here, before it raises.

        An order whose exchange order id is not known comes here only if CAN_CANCEL_BY_CLIENT_ORDER_ID is True.
        """
        raise NotImplementedError

    async def _request_open_orders(self, trading_pair: str) -> List[Tuple[List[PolledOrderSnapshot], Optional[int]]]:
        """
        Asks the exchange for all orders of this pair that are open now, whoever has placed them. Reads each page once and
        gives all of them: its rows, each as a snapshot as in _request_order_snapshot, and the number of rows that the whole
        list has by the word of the exchange, None if it names none. Rows of other pairs may be among them.

        Raises if a page cannot be read, also if its rows are no list: an empty text would look like a page without orders. And
        raises if the next page is not after this one, instead of reading one twice. Whether the pages make a list is looked
        at in open_order_ids_on_exchange.
        """
        raise NotImplementedError

    # === Start and stop ===

    @property
    def status_dict(self) -> Dict[str, bool]:
        status = super().status_dict
        status["account_balance"] = status["account_balance"] and not self._is_account_refused
        # Also without trading: get_price rounds to the price step of the pair, and fails without the rules.
        status["trading_rule_initialized"] = len(self._trading_rules) > 0
        if self._damaged_orders:
            status[self._damage_in_status] = False
        if self._is_cancel_refused:
            status[self._REFUSED_CANCEL_IN_STATUS] = False
        return status

    @property
    def ready(self) -> bool:
        """
        A damaged saved order and a refused cancel are in the status, but do not count here. They stop new orders only: a
        strategy that waits for the connector would not look after the orders that are open, and would cancel none of them.
        """
        no_reason_to_wait = (self._damage_in_status, self._REFUSED_CANCEL_IN_STATUS)
        return all(is_good for name, is_good in self.status_dict.items() if name not in no_reason_to_wait)

    async def start_network(self):
        self._is_settled = False  # but a refused cancel still counts: the network also starts again after a short outage
        self._balances_asked_at = -math.inf  # the first pass after a start asks for them
        await super().start_network()
        if not self.is_trading_required:
            self._trading_rules_polling_task = safe_ensure_future(self._trading_rules_polling_loop())

    async def stop_network(self):
        if self._count_stops_in_base:
            self._stops += 1
        self._give_up_before_sending(*self._pending_sends)  # also those whose task has not begun yet
        for trading_pair, adding in self._pairs_being_added.items():
            if inspect.getcoroutinestate(adding.get_coro()) == inspect.CORO_SUSPENDED:  # it has begun, and is not done
                self._orderbook_ds.add_trading_pair(trading_pair)  # the next start makes its book
            adding.cancel()
        await super().stop_network()
        if self._balance_task is not None:
            self._balance_task.cancel()
            self._balance_task = None
        self._orderbook_ds.stop_and_empty_books()

    def add_trading_pair(self, trading_pair: str) -> Awaitable[bool]:
        """
        False too if the network stops before the pair has its book. If its task had begun by then, stop_network puts the
        pair into the list, and the next start makes its book.

        Until the tracker has made its first books each caller waits on its own. So one who gives up leaves nothing behind.

        From then on whoever asks for a pair that is just being added waits for the same task and gets the same answer. So
        the task also goes on if one of those who wait for it is cancelled, or all of them. It ends by itself, as soon as
        the request for the price is over, and takes its entry with it. A stop of the tracker takes the entry away before:
        who asks after the next start gets a task of that start.

        A removal of the pair makes each addition void that was asked for before it: False for all who still wait for one,
        also if the pair was there for a moment, or a later addition has brought it back by now. The count of the removals is
        read right here and not in the coroutine: a task can be made of it that a removal comes before. See
        PolledOrderBookTracker.remove_trading_pair.
        """
        return self._add_unless_removed(trading_pair, self.order_book_tracker.removals[trading_pair])

    async def _add_unless_removed(self, trading_pair: str, removals: int) -> bool:
        """See add_trading_pair. removals is how often the pair had been removed when it was asked for."""
        tracker = self.order_book_tracker
        stops = tracker.stops
        while trading_pair not in self.order_books and not tracker.ready:
            await self._sleep(0.1)
            if tracker.removals[trading_pair] != removals:
                return False
            if trading_pair in self.order_books:
                return True  # another one who waited was faster, or the start has made the book
            if tracker.stops != stops:  # the next start can be at work already
                return False
        if tracker.removals[trading_pair] != removals:
            return False  # the removal came before the first step of this
        adding = self._pairs_being_added.get(trading_pair)
        if adding is None or adding.done():  # the entry goes a moment after the end
            # Not by the method of the base class: that would call the tracker in the first step of the task, and a stop can
            # come before.
            adding = asyncio.ensure_future(tracker.add_trading_pair(trading_pair))
            self._pairs_being_added[trading_pair] = adding
            adding.add_done_callback(lambda done: self._forget_addition(trading_pair, done))
        await asyncio.wait({adding})
        # The task can have ended before the removal, and then no cancel changes its result.
        return tracker.removals[trading_pair] == removals and not adding.cancelled() and adding.result()

    def _forget_addition(self, trading_pair: str, adding: asyncio.Task):
        """If the pair is being added once more already, that is the entry of the newer task."""
        if self._pairs_being_added.get(trading_pair) is adding:
            del self._pairs_being_added[trading_pair]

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
        # A stop can come before the first step of the task, while the tracker still has no order to show.
        kwargs["_at_order_start"] = self._stops, self._balance_failures
        order_id = self._new_client_order_id()
        self._pending_sends[order_id] = None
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
        self._pending_sends.pop(order_id, None)
        try:
            if order_id in self._refused_orders:
                raise OrderNotSentError("The order was cancelled before its request had left.")
            self._price_and_amount_to_send(trading_pair, order_type, price, amount)
        except Exception as error:
            refusal = error if isinstance(error, OrderNotSentError) else OrderNotSentError(
                f"Price and amount cannot be rounded to the steps of {trading_pair} ({type(error).__name__}).")
            if self._damaged_orders:
                self.logger().error(f"Order {order_id} is refused. {refusal}")
            # An amount that is no number, is below zero, or is zero as a float would keep the tracker from reporting the
            # failure. It compares floats, so it would call an order for 1E-400 filled.
            amount = amount if _is_positive(amount) and float(amount) > 0 else Decimal(0)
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

    async def _place_order_and_process_update(self, order: InFlightOrder, **kwargs) -> Optional[str]:
        try:
            return await super()._place_order_and_process_update(order, **kwargs)
        except OrderNotSentError:
            if self._order_tracker.active_orders.get(order.client_order_id) is order:
                raise
            # The tracker cannot report this refusal any more. A failure by id could end a replacement instead.
            self.logger().warning(f"Order {order.client_order_id} left the tracker before sending. It was not sent.")
            self._refused_orders.discard(order.client_order_id)
            self._commit_tracking_states()
            return None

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
        the network can have stopped or the tracker can have let go of this order. Its price can be too old, a balance
        request can have failed, the funds can be too low, the key refused, or the rules or the fee can have changed.

        Whatever goes wrong in here, the order was not sent. And once it is sent, no later request of the same placing can
        say so any more.

        A question about orders can take several requests, and another one can get HTTP 429 meanwhile. Then the rest of its
        requests do not leave. No cancel waits for that.
        """
        placing = _PLACING.get()
        if placing is None:
            if _WAITS.get() is not None:
                self._raise_if_it_has_to_wait()
            return
        placing.begin_request()
        if placing.has_left:
            return
        order = placing.order
        order_id = order.client_order_id
        try:
            if placing.stops != self._stops:
                raise OrderNotSentError("The network of the connector has stopped before the order was sent.")
            if order_id not in self._placing_in_progress or self._order_tracker.active_orders.get(order_id) is not order:
                raise OrderNotSentError("The order has ended before it was sent.")
            if order_id in self._refused_orders:
                raise OrderNotSentError("The order was cancelled before its request had left.")
            if (order.price, order.amount) != self._price_and_amount_to_send(
                    order.trading_pair, order.order_type, order.price, order.amount):
                raise OrderNotSentError(f"Price and amount no longer fit the steps of {order.trading_pair}.")
            # Only a failed read since buy or sell invalidates the placing, and a later good read supersedes it.
            if not self._are_balances_good and placing.balance_failures != self._balance_failures:
                raise OrderNotSentError("The last request for the balances has failed since the order was started.")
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
            self._pending_sends.pop(order_id, None)
            placing.has_left = True
            if order_id in self._sent_at:  # it can have left the tracker meanwhile
                self._sent_at[order_id] = time.monotonic()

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
        if self._not_looked_up:
            # Without their ids. The base class searches this text for numbers like 429, which can be in an id by chance.
            raise OrderNotSentError(
                f"No new order is accepted before each order that came back with the start was looked up once. That is still "
                f"to come for {len(self._not_looked_up)} of them.")
        if order_type not in self.supported_order_types():
            raise OrderNotSentError(f"{order_type} is not in the list of supported order types.")
        if self._is_account_refused or self._is_cancel_refused:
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
                or self._sound_order(order_id, self._to_save(order_id, order.to_json(), hold)) != (order, hold, None)):
            raise OrderNotSentError("The order could not be brought back after a restart, so it was not sent.")
        # A fill with such a number is not booked, see _what_has_filled. So the order could stay open for ever.
        if max(price, amount) > _MAX_RECORDED_NUMBER:
            raise OrderNotSentError("The price or the amount is too large to be recorded, so the order was not sent.")
        self._holds[order_id] = hold
        if not self._commit_tracking_states():
            raise OrderNotSentError("The order could not be saved, so it was not sent.")
        self._placing_in_progress.add(order_id)
        self._waiting_to_be_sent.add(order_id)
        placing = _Placing(order, *kwargs.get("_at_order_start", (self._stops, self._balance_failures)))
        context = _PLACING.set(placing)
        refusal = _ORDER_REFUSAL.set(self._note_refused_placing)
        try:
            # Keep the send in the placing task. Saving and starting the request must share one turn of the loop.
            self._pending_sends[order_id] = asyncio.current_task()
            exchange_order_id = await asyncio.wait_for(self._send_order(order), timeout=CONSTANTS.PLACE_ORDER_TIMEOUT)
            # At once, and not only with the update of the tracker, which comes a moment later. A report can come in between.
            self._enter_exchange_order_id(order_id, exchange_order_id)
        except (Exception, asyncio.CancelledError) as error:
            # Also if this task is cancelled: the request can have left. Nothing is awaited any more after this, so the
            # task ends all the same.
            if not placing.has_left and order_id in self._refused_orders:
                if placing.stops != self._stops:
                    raise OrderNotSentError("The network of the connector has stopped before the order was sent.") from None
                raise OrderNotSentError("The order was cancelled before its request had left.") from None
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
            self._pending_sends.pop(order_id, None)
            _ORDER_REFUSAL.reset(refusal)
            _PLACING.reset(context)
        return exchange_order_id, self._time()

    def _note_refused_placing(self, status: int):
        was_refused = self._is_account_refused
        self._note_refused_account()  # even a repeated refusal invalidates an earlier balance request
        if not was_refused:
            self.logger().error(
                f"HTTP {status} while placing an order. Check the key, its permission to place orders and the computer "
                "clock. No new order will be sent until the balances have been read successfully.")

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

    # === Orders cancelling ===

    @property
    def is_cancel_request_in_exchange_synchronous(self) -> bool:
        """_place_cancel says True only of an order that has ended already. So there is no cancel that waits for its end."""
        return True

    def _is_order_not_found_during_cancelation_error(self, cancelation_exception: Exception) -> bool:
        """Never: the base class would count it towards losing the order."""
        return False

    @property
    def accepted_cancellations(self) -> FrozenSet[str]:
        """
        The client order ids of the orders that are still open although the exchange has accepted their cancel. TradingCore
        reads it while a stop waits for their end.
        """
        return frozenset(self._accepted_cancellations)

    def _give_up_before_sending(self, *order_ids: str):
        """The last check before sending removes the task. From then on even a lost answer leaves the order tracked."""
        was_saved = False
        for order_id in order_ids:
            if order_id not in self._pending_sends or order_id in self._refused_orders:
                continue
            self._refused_orders.add(order_id)
            sending = self._pending_sends[order_id]
            if sending is not None:
                sending.cancel()
                was_saved = True
        # A stop or cancel_all can return before the tracker reports the failures. A restart in between must
        # not bring these orders back with an unknown outcome. Save the whole batch once.
        if was_saved:
            self._commit_tracking_states()

    def cancel(self, trading_pair: str, client_order_id: str):
        # Do this before scheduling anything. The request could get its turn before the cancel task does.
        self._give_up_before_sending(client_order_id)
        if client_order_id in self._refused_orders:
            return client_order_id
        return super().cancel(trading_pair, client_order_id)

    def _note_refused_cancel(self, status: int):
        if not self._is_cancel_refused:
            self._is_cancel_refused = True
            self.logger().error(
                f"The exchange refused a cancel (HTTP {status}). Check the key, its permission to cancel orders and the "
                "computer clock. No new order will be sent until a cancel is accepted or the bot is started again.")

    async def _ask_to_cancel(self, order: InFlightOrder) -> bool:
        """
        Sends the cancel of this order. True if the exchange has answered it, whether it has accepted it or not: then the
        order can have ended, so it is asked for at once. False if nothing was sent, or if nobody knows what has become of
        the cancel.

        An order still waiting to be sent fails locally. For one that has left, the same order can have more than one
        cancel under way, so they are counted, see _was_shown.
        """
        order_id = order.client_order_id
        self._give_up_before_sending(order_id)
        if order_id in self._refused_orders:
            return False
        if order.exchange_order_id in _NO_EXCHANGE_ORDER_ID and not self.CAN_CANCEL_BY_CLIENT_ORDER_ID:
            self.logger().info(f"No cancel is sent for order {order_id}, because its exchange order id is not known yet.")
            return False
        self._cancels_under_way[order_id] += 1
        refusal = _ORDER_REFUSAL.set(self._note_refused_cancel)
        try:
            is_accepted = await self._answer_within(CONSTANTS.CANCEL_REQUEST_TIMEOUT, self._send_cancel(order))
        except Exception as error:
            self.logger().warning(
                f"Nobody can say whether the cancel of order {order_id} has worked ({_safe_text(error)}). The order stays as "
                f"it is until a status pass shows its end.")
            return False
        finally:
            _ORDER_REFUSAL.reset(refusal)
            self._cancels_under_way -= Counter([order_id])  # this also takes out what has come down to zero
        if is_accepted:
            self._is_cancel_refused = False
        if is_accepted and order_id in self._order_tracker.active_orders:  # it can have ended meanwhile
            self._accepted_cancellations.add(order_id)
        return True

    async def _place_cancel(self, order_id: str, tracked_order: InFlightOrder) -> bool:
        """
        True only if the exchange itself calls the order cancelled when it is asked for it after the cancel. Its fills are
        booked by then, and it has ended. An accepted cancel alone proves nothing, because the order can have filled first.
        In every other case the order goes on until a status pass shows its end.

        This waits for no exchange order id, and no error gets out: the base class would count a timeout as a sign that the
        order is lost.
        """
        if not await self._ask_to_cancel(tracked_order):
            return False
        try:
            await self._read_and_use(tracked_order)
        except Exception as error:
            self.logger().warning(
                f"Nobody can say yet whether order {order_id} is cancelled ({_safe_text(error)}). It is asked for again.")
        return tracked_order.is_cancelled

    async def cancel_all(self, timeout_seconds: float) -> List[CancellationResult]:
        """
        Give up unsent orders, send the cancels that can leave now and ask for the orders in one pass. Cancels that
        need an id from that pass share the same deadline. Only an order the exchange calls cancelled is a success.
        """
        deadline = asyncio.get_running_loop().time() + timeout_seconds
        orders = [order for order in self.in_flight_orders.values() if order.is_open]
        self._give_up_before_sending(*self._pending_sends)
        to_cancel, need_id = [], []
        for order in orders:
            if order.client_order_id in self._refused_orders:
                continue
            if not self.CAN_CANCEL_BY_CLIENT_ORDER_ID and order.exchange_order_id in _NO_EXCHANGE_ORDER_ID:
                need_id.append(order)
            else:
                to_cancel.append(order)

        async def cancel_and_read():
            await asyncio.gather(*(self._ask_to_cancel(order) for order in to_cancel))
            await self._reconcile_orders()
            # Only the ones we could not ask to cancel before the pass. Each gets its own confirming read, still
            # inside the original deadline. A report in the pass may already have ended it.
            await asyncio.gather(*(self._place_cancel(order.client_order_id, order) for order in need_id
                                   if order.exchange_order_id not in _NO_EXCHANGE_ORDER_ID
                                   and self.in_flight_orders.get(order.client_order_id) is order and order.is_open))

        if to_cancel or need_id:
            try:
                await asyncio.wait_for(cancel_and_read(), timeout=deadline - asyncio.get_running_loop().time())
            except asyncio.TimeoutError:
                self.logger().warning(
                    f"{timeout_seconds} seconds were not enough to cancel {len(orders)} orders and to ask for them.")
                self._poll_notifier.set()
        return [
            CancellationResult(
                order.client_order_id, order.is_cancelled,
                accepted=order.client_order_id in self._accepted_cancellations)
            for order in orders]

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
            order_id: self._to_save(order_id, order, self._holds.get(order_id), self._booked_reports.get(order_id))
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

        The sound ones stop new orders too, but only until each of them was looked up once with an answer, in whatever pass.
        Those that were saved without an exchange order id get the id UNKNOWN then, see _mark_as_unknown: their placing was
        not answered, or not even sent, when the bot stopped.
        """
        for order_id, saved_order in saved_states.items():
            if not self._bring_back(order_id, saved_order):
                self._damaged_orders[order_id] = _to_keep(saved_order)
        if self._damaged_orders:
            self.logger().error(self._damage_text)

    def _bring_back(self, order_id: str, saved_order: Any) -> bool:
        """
        False if the order is damaged. Each order comes back on its own, so one that fails on the way stops no other one. The
        tracker takes it last, so nothing of one that fails is left behind. One that has ended is sound, but does not come
        back: the recorder saves it once more at its end. Its exchange order id stays its own, and its reports are late.
        """
        sound = self._sound_order(order_id, saved_order)
        if sound is None:
            return False
        order, hold, report = sound
        try:
            if order.current_state in _FINAL_STATES:
                self._register_order(order)
                self._ended_orders[order_id] = (report or _BookedReport()).base
                return True
            if hold is None and order.exchange_order_id in _NO_EXCHANGE_ORDER_ID:
                hold = self._new_hold(order)
            super().restore_tracking_states({order_id: saved_order})
        except Exception:
            return False
        if hold is not None:
            self._holds[order_id] = hold
        if report is not None:
            self._booked_reports[order_id] = report
        if order_id in self._order_tracker.active_orders:
            self._not_looked_up.add(order_id)
        return True

    def _to_save(self, order_id: str, order: Dict[str, Any], hold: Optional[Tuple[str, Decimal]],
                 report: Optional[_BookedReport] = None) -> Dict[str, Any]:
        """The saved form of this order, with its hold, its booked report, and the fingerprint of all that."""
        from hummingbot.connector.markets_recorder import MarketsRecorder  # it imports the connectors

        if hold is not None:
            order = {**order, self._HOLD_STATE_KEY: [hold[0], str(hold[1])]}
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
            InFlightOrder, Optional[Tuple[str, Decimal]], Optional[_BookedReport]]]:
        """
        The one look at a saved order: the order, its hold and its booked report, each if it was saved with it. It is sound
        if its fingerprint is there and matches, and if all of that can be read without an error, the order by the loader of
        the base class. Every other one is damaged, whatever its state says: None.
        """
        try:
            if saved_order[self._FINGERPRINT_STATE_KEY] != self._fingerprint(order_id, saved_order):
                return None
            hold, report = None, None
            if self._HOLD_STATE_KEY in saved_order:
                token, amount = saved_order[self._HOLD_STATE_KEY]
                hold = token, Decimal(amount)
            if self._REPORT_STATE_KEY in saved_order:
                report = _BookedReport.from_texts(saved_order[self._REPORT_STATE_KEY])
            return self._order_tracker._restore_order_from_json(saved_order), hold, report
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
        # The owner can have set less than DEFAULT_FEES say, but a fill without a named fee is booked with those.
        return order.price * amount * (1 + max(fee.percent, self._default_fee_percent or 0))

    def buy_reserve_rate(self, trading_pair: str) -> Optional[Decimal]:
        """The taker percentage with the same floor as a limit buy in _highest_cost."""
        try:
            base, quote = split_hb_trading_pair(trading_pair)
            rate = self.get_fee(base, quote, OrderType.LIMIT, TradeType.BUY, Decimal(1), Decimal(1), is_maker=False).percent
        except Exception:  # the fee settings can be unavailable
            return None
        if not _is_number(rate) or not _is_number(self._default_fee_percent):
            return None
        return max(rate, self._default_fee_percent)

    def _get_fee(self, base_currency: str, quote_currency: str, order_type: OrderType, order_side: TradeType,
                 amount: Decimal, price: Decimal = s_decimal_NaN, is_maker: Optional[bool] = None) -> TradeFeeBase:
        """The percentage of the settings and nothing else, see __init__. That of a taker, unless somebody knows better."""
        return build_trade_fee(
            self.name, is_maker is True, base_currency, quote_currency, order_type, order_side, amount, price)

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

    def _is_outcome_known(self, order_id: str) -> bool:
        """The exchange has named the order, or the order has ended. A balance that is asked for from then on knows it."""
        if order_id in self._placing_in_progress:
            return False
        order = self._order_tracker.active_orders.get(order_id)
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

    # === Status and fills ===

    async def _update_order_status(self):
        await self._reconcile_orders()

    async def _reconcile_orders(self):
        """
        One pass over all tracked orders. First everything is read, and only then anything is applied, so reports that
        contradict each other are seen before one of them has changed an order. An order that cannot be read stops no other
        one, but the pass is not complete then. One that the exchange does not show keeps its state and its hold, until it
        ends by the rule for missing orders. That comes last, when all that can be used of this pass is applied.

        The next list of changed orders goes back to the time of the request for this one, or as far as this one did if
        something of this pass could not be used.

        What could not be saved is saved first, also if there is no order left to ask for: the last one can have ended.

        In the first pass after a start each order that came back without an exchange order id gets the id UNKNOWN. From then
        on it is one of unknown outcome like any other: only a report can give it a real id.

        If the task is cancelled in the middle, as by the time limit of cancel_all, nothing that was read is used: the
        connector can be about to stop, and then nobody would record a fill any more. The next pass gets the same running
        totals. If the exchange does not show the order any more by then, _note_shown has kept what counts: that it did.
        """
        async with self._reconcile_lock:
            if self._is_save_due:
                self._commit_tracking_states()
            orders = self._orders_in_turn()
            if not orders:
                return
            for order in orders:
                self._mark_as_unknown(order)
            if self._has_to_wait:
                self._note_incomplete_pass()
                return
            try:
                listed, asked_at = await self._read_list()
                reports = [(None, snapshot) for snapshot in listed or ()]
                for order in orders if listed is None else self._not_shown(orders, listed):
                    if self._has_to_wait:
                        self._note_incomplete_pass()
                        break
                    try:
                        snapshot = await self._read_order(order)
                    except Exception as error:
                        if listed is None and asked_at is not None and isinstance(error, asyncio.TimeoutError):
                            self._retry_single_orders = True
                        if self._may_be_read(order):
                            self._note_failed_read(f"Order {order.client_order_id}", error)
                        else:  # it has left the tracker meanwhile, so it is not asked for again
                            self._note_incomplete_pass()
                        continue
                    if snapshot is not None:
                        reports.append((order.client_order_id, snapshot))
            except asyncio.CancelledError:
                self._note_incomplete_pass()
                raise
            # A timed out list can be replaced only by usable answers about every order. A window without the order
            # proves nothing, and a failed or skipped lookup must not move the next list past an unseen change.
            if listed is None and asked_at is not None and len(reports) != len(orders):
                self._note_incomplete_pass()
                asked_at = None
            if self._use_reports(reports) and asked_at is not None:
                self._changes_since = asked_at
            self._end_missing_orders()

    def _mark_as_unknown(self, order: InFlightOrder):
        """
        For an order that came back with the start, before it is looked up for the first time, by a pass or by a question
        about it alone. Without an exchange order id it is one of unknown outcome from then on, whatever the answer says.
        """
        if order.client_order_id in self._not_looked_up and order.exchange_order_id in _NO_EXCHANGE_ORDER_ID:
            order.update_exchange_order_id(CONSTANTS.UNKNOWN_EXCHANGE_ORDER_ID)

    @property
    def _has_to_wait(self) -> bool:
        return time.monotonic() < self._no_orders_until

    def _raise_if_it_has_to_wait(self):
        if self._has_to_wait:
            raise PolledRefusalError(429, "", "There were too many requests, so nothing is asked about orders for a while.")

    def _may_be_read(self, order: InFlightOrder) -> bool:
        """
        False while the placing of the order is under way: an answer from before the exchange had it would say nothing. Also
        for an order that the exchange does not have for certain, and for one that has ended.
        """
        return (order.client_order_id not in self._placing_in_progress
                and order.client_order_id not in self._refused_orders
                and order.client_order_id in self._order_tracker.active_orders)

    def _orders_in_turn(self) -> List[InFlightOrder]:
        """
        Each order that may be read, the one that has waited longest first. A new order gets its turn after all that are
        there, and so does each one that was asked for. So nobody waits longer than for those that were before it, however
        many new ones come.
        """
        orders = {
            order_id: order for order_id, order in self._order_tracker.active_orders.items() if self._may_be_read(order)}
        for order_id in orders:
            self._turns.setdefault(order_id)
        return [orders[order_id] for order_id in self._turns if order_id in orders]

    def _not_shown(self, orders: List[InFlightOrder], listed: List[PolledOrderSnapshot]) -> List[InFlightOrder]:
        """
        Which orders are asked for one by one after a list of the changed ones: of those that it does not show, the ones
        without an exchange order id or with an end that was dropped, and one further order, the one whose turn it is. The
        others do not go first: if a pass gets no further than its first order, the further one would never be asked for.

        After a start also each one that was not looked up since. These are few: the first list goes back to the oldest order,
        so it shows all that the exchange has.
        """
        listed = [snapshot for snapshot in listed if not self._is_late(None, snapshot)]
        shown = {snapshot.client_order_id for snapshot in listed}
        shown.update(*(self._owners_of_ids.get(snapshot.exchange_order_id, ()) for snapshot in listed))
        left = {order.client_order_id: order for order in orders if order.client_order_id not in shown}
        due = {order_id for order_id, order in left.items()
               if order.exchange_order_id in _NO_EXCHANGE_ORDER_ID
               or order_id in self._dropped_ends or order_id in self._not_looked_up}
        due.update([order_id for order_id in left if order_id not in due][:1])
        return [order for order_id, order in left.items() if order_id in due]

    async def _read_list(self) -> Tuple[Optional[List[PolledOrderSnapshot]], Optional[float]]:
        """
        Asks for what has changed of the orders. Gives the reports, and when they were asked for. None and None if the
        exchange has no such list. None with a time asks for every order separately instead of an unfinished list.
        Other failures count as a list that shows no order, without a time.

        After HTTP 429 for the list, the next pass that may ask again leaves it out once, and begins with the single orders.
        Otherwise an exchange that refuses the list each time would keep all orders from being read. That pass is not
        complete: only the list would show whether the other orders have changed.
        """
        if self._is_list_put_off:
            self._is_list_put_off = False
            self._note_incomplete_pass()
            return [], None
        asked_at = self._time()
        if self._retry_single_orders:
            # A long history can consume the entire read pool again whenever it refills. Give the orders the first turn.
            self._retry_single_orders = False
            return None, asked_at
        # An order whose creation time is not known can be from any time.
        oldest = min(order.creation_timestamp if _is_time(order.creation_timestamp) else 0.0
                     for order in self._order_tracker.active_orders.values())
        self._has_more_changes = False
        try:
            snapshots = await self._ask_about_orders(
                self._request_changed_snapshots(max(self._changes_since, oldest)))
        except Exception as error:
            if isinstance(error, asyncio.TimeoutError) and self._has_more_changes:
                self.logger().warning("The list of changed orders ran out of time. Each open order is asked for separately.")
                return None, asked_at
            self._note_failed_read("The list of the changed orders", error)
            self._is_list_put_off = self._has_to_wait
            return [], None
        return snapshots, None if snapshots is None else asked_at

    def _note_shown(self, snapshot: PolledOrderSnapshot, asked_for: str):
        """
        For each report that answers the question about one order, at the moment at which it arrives. It makes no difference
        what becomes of it later: it can turn out that it cannot be used, and the pass can be broken off before that. The
        order that it names, by one of the two ids, has no misses any more and never ends as a missing one, see _was_shown.
        The row of a list does not come here. Only what is entered or booked from it counts.

        For the order that was asked for each report starts the count over. But one with another client order id shows only the
        order that it names, also if nobody here knows that. So does one that has only the exchange order id of another order
        that is known here, open or ended. Any other report counts as one about the order that was asked for.
        """
        orders = self._order_tracker.active_orders
        shown = {order_id for order_id, order in orders.items() if snapshot.is_about(order)}
        names_another = bool(snapshot.client_order_id) or self._is_late(None, snapshot)
        if not shown and not names_another and asked_for in orders:
            shown = {asked_for}
        self._shown_orders |= shown
        for order_id in shown | {asked_for}:
            self._misses.pop(order_id, None)

    def _use_reports(self, reports: List[Tuple[Optional[str], PolledOrderSnapshot]]) -> bool:
        """
        Applies all of these reports that can be used, each with the client order id that was asked for, None for a row of a
        list. False if one is left out that is about an open order of this connector, or could be. An order whose placing is
        under way can be in a list, and has to wait for the next one.

        If the report about an order that was asked for is applied, that question can find an order. A row of a list does not
        show that, and neither does a report that contradicts what is known.
        """
        asked_directly = {asked_for for asked_for, _ in reports}
        usable, are_all_used = self._without_contradictions([each for each in reports if not self._is_late(*each)])
        for asked_for, snapshot in reports:
            if self._is_late(asked_for, snapshot):
                self._note_late_report(snapshot)
                if asked_for in self._order_tracker.active_orders:  # it is no answer about this one, see _check_snapshot
                    usable.setdefault(asked_for, snapshot)
        for order_id, snapshot in usable.items():
            order = self._order_tracker.active_orders.get(order_id)
            if order is not None and not self._may_be_read(order):
                are_all_used = False
            elif order is not None:
                try:
                    self._apply_snapshot(order, snapshot)
                    self._not_looked_up.discard(order_id)
                    self._has_found_an_order = self._has_found_an_order or order_id in asked_directly
                except Exception as error:
                    are_all_used = False
                    self._note_failed_read(f"Order {order_id}", error)
        return are_all_used

    def _note_end(self, order: InFlightOrder):
        """From now on nothing of this order is booked any more. Only what a late report is compared with stays known."""
        order_id = order.client_order_id
        self._ended_orders[order_id] = self._booked_reports.pop(order_id, _BookedReport()).base
        self._dropped_ends.discard(order_id)
        self._turns.pop(order_id, None)
        self._missing_warned_at.pop(order_id, None)
        self._sent_at.pop(order_id, None)
        self._misses.pop(order_id, None)
        self._shown_orders.discard(order_id)
        self._not_looked_up.discard(order_id)
        self._accepted_cancellations.discard(order_id)
        self._refused_orders.discard(order_id)

    def _is_late(self, asked_for: Optional[str], snapshot: PolledOrderSnapshot) -> bool:
        """
        Whether this is about an order that the tracker does not follow any more. Such a report is taken out before the others
        are compared: its exchange order id can be that of an open order, and nothing of that one would be booked any more.
        Without a client order id it is about the order that has its exchange order id.
        """
        order_id = snapshot.client_order_id or asked_for
        owners = {order_id} if order_id else self._owners_of_ids.get(snapshot.exchange_order_id, set())
        return bool(owners) and owners <= self._ended_orders.keys()

    def _note_late_report(self, snapshot: PolledOrderSnapshot):
        """
        What has ended has ended. If the report says that more of the order has filled than was booked, one line names both
        amounts, and no second one. Nothing else in it is looked at, and only its own client order id can lead to the line.
        """
        order_id, total = snapshot.client_order_id, snapshot.cumulative_base
        booked = self._ended_orders.get(order_id)
        if booked is not None and _is_number(total) and total > booked:
            self._ended_orders[order_id] = Decimal("Infinity")  # no total is above that, and it is still known as ended
            self.logger().error(
                f"Order {order_id} has ended with a filled amount of {booked}, but now the exchange says {total}. The "
                f"difference is in no trade and is not booked any more.")

    def _without_contradictions(
            self, reports: List[Tuple[Optional[str], PolledOrderSnapshot]]) -> Tuple[Dict[str, PolledOrderSnapshot], bool]:
        """
        One report for each order, without those that contradict each other or the register of the exchange order ids: one id
        stands for two orders, or two ids for one, or two reports of the same order are not equal. One of them is wrong then,
        and nobody knows which. So all of them are left out, one line names them, and False comes with the others.

        A report without a client order id is about the order that has its exchange order id, also if only another one of
        these reports says which one that is.

        The same goes for orders of somebody else in a list: if their ids are mixed up, one of them can be ours. Only an empty
        client order id says nothing, so more than one of them can have it.
        """
        pairs = {(snapshot.client_order_id, snapshot.exchange_order_id) for _, snapshot in reports}
        pairs |= {(owner, exchange_order_id) for _, exchange_order_id in pairs
                  for owner in self._owners_of_ids.get(exchange_order_id, ())}
        pairs |= {(client_order_id, self._ids_of_orders[client_order_id]) for client_order_id, _ in pairs
                  if client_order_id in self._ids_of_orders}
        owned = [(exchange_order_id, client_order_id) for client_order_id, exchange_order_id in pairs
                 if client_order_id is not None and _is_exchange_order_id(exchange_order_id)]
        owners, orders_per_id = dict(owned), Counter(exchange_order_id for exchange_order_id, _ in owned)
        ids_per_order = Counter(client_order_id for client_order_id, _ in pairs if client_order_id)
        wrong = {(client_order_id, exchange_order_id) for client_order_id, exchange_order_id in pairs
                 if client_order_id is not None
                 and (ids_per_order[client_order_id] > 1 or orders_per_id[exchange_order_id] > 1)}
        first, named, is_one_without_ids = {}, [], False
        for asked_for, snapshot in reports:
            if snapshot.client_order_id is None:
                snapshot = replace(snapshot, client_order_id=owners.get(snapshot.exchange_order_id))
            pair = snapshot.client_order_id, snapshot.exchange_order_id
            if not first.setdefault(pair, snapshot).says_the_same_as(snapshot):
                wrong.add(pair)
            if asked_for or snapshot.client_order_id:
                named.append((asked_for or snapshot.client_order_id, pair, snapshot))
            elif not _is_exchange_order_id(snapshot.exchange_order_id):
                is_one_without_ids = True
        usable = {order_id: snapshot for order_id, pair, snapshot in named if pair not in wrong}
        if wrong:
            self._note_incomplete_pass()
            names = ", ".join(sorted(
                f"{client_order_id!r} with the exchange order id {exchange_order_id!r}"
                for client_order_id, exchange_order_id in wrong))
            self.logger().error(
                f"Reports about orders contradict each other, or what is known already: {names}. None of them is used. Those "
                f"of these orders that are still open are asked for again.")
        if is_one_without_ids:
            self._note_failed_read("A row in the list of the changed orders", PolledAnswerIncompleteError(
                "It does not say which order it is about."))
        return usable, not wrong and not is_one_without_ids

    def _note_failed_read(self, what: str, error: Exception):
        """
        The status pass that runs is not complete. An answer that contradicts itself, or what is booked, is an error. The
        text of any other exception can have a part of the answer in it, so only its type is logged.
        """
        self._note_incomplete_pass()
        log = self.logger().error if isinstance(error, PolledAnswerIncompleteError) else self.logger().warning
        log(f"{what} could not be read ({_safe_text(error)}). It is asked for again.")

    async def _handle_update_error_for_active_order(self, order: InFlightOrder, error: Exception):
        """No error counts towards the end of an order here, whatever it says. See _end_missing_orders."""
        self._note_failed_read(f"Order {order.client_order_id}", error)

    @staticmethod
    async def _answer_within(seconds: float, request: Awaitable[Any]) -> Any:
        """
        Raises asyncio.TimeoutError if the request takes longer. A CancelledError gets out only if the task that waits here
        is cancelled itself. Something else that the request has waited for can be cancelled too, and that is an error of this
        request like any other one.
        """
        try:
            return await asyncio.wait_for(request, timeout=seconds)
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling():
                raise
            raise ConnectionError("Something that the request has waited for was cancelled.") from None

    async def _ask_about_orders(self, request: Awaitable[Any]) -> Any:
        """
        The time includes the wait for the rate limit. Without an end one request could hold up all passes for ever.

        After HTTP 429 nobody asks about orders for as many seconds as Retry-After says, and at least for half of a poll
        interval. Nothing sleeps for that. The wait counts from the arrival of the headers, see _ConnectionWithoutRedirects.
        The question for all open orders can be asked next to a pass, so no request makes the wait of another one shorter.
        """
        waits: List[float] = []
        context = _WAITS.set(waits)
        try:
            return await self._answer_within(self.ORDER_POLL_INTERVAL, request)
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
                self._no_orders_until = max(
                    self._no_orders_until, time.monotonic() + self.ORDER_POLL_INTERVAL / 2, *waits)

    async def _read_order(self, order: InFlightOrder) -> Optional[PolledOrderSnapshot]:
        """
        Asks for this order. None if the exchange does not show it, or if it may not be read yet. Raises if the request
        fails, and without a request while the exchange has had too many. Only for who has the lock.

        The order can leave the tracker while the request is under way. Then nothing about it is noted any more.
        """
        if not self._may_be_read(order):
            return None
        self._mark_as_unknown(order)
        self._raise_if_it_has_to_wait()
        order_id, asked_at = order.client_order_id, time.monotonic()
        self._turns.pop(order_id, None)  # it goes to the end of the row
        self._turns[order_id] = None
        dropped = self._dropped_ends & {order_id}
        self._dropped_ends -= dropped  # now, because this answer can be older than an end that is dropped from here on
        try:
            snapshot = await self._ask_about_orders(self._request_order_snapshot(order))
        except (Exception, asyncio.CancelledError):
            self._misses.pop(order_id, None)  # only misses in a row count
            if self._may_be_read(order):
                self._dropped_ends |= dropped
            raise
        if snapshot is not None:
            self._note_shown(snapshot, order_id)
        elif self._may_be_read(order):
            self._not_looked_up.discard(order_id)
            self._warn_of_missing_order(order)
            self._count_miss(order, asked_at)
        return snapshot

    def _was_shown(self, order: InFlightOrder) -> bool:
        """
        Whether the exchange has ever shown this order. Then it had the order, and its absence says nothing. The signs are a
        real exchange order id, a booked fill, a kept report that is not all zero, and a report about the order that came as
        the answer to the question about one order, usable or not, see _note_shown. The last one is not saved: what was
        neither booked nor entered before a restart does not count after it. The row of a list alone is no sign, neither of
        the list of the changed orders nor of that of all open ones.

        Also True as long as a cancel of the order is under way: its answer can still show the order, see _send_cancel, and
        after an end by the rule for missing orders that would be too late. This is asked before an answer of not found
        counts, and once more right before such an end. What was counted before stays. If the cancel does not show the order,
        the next status pass goes on from there.
        """
        order_id = order.client_order_id
        kept = self._booked_reports.get(order_id, _BookedReport())
        return (order.exchange_order_id not in _NO_EXCHANGE_ORDER_ID
                or order.executed_amount_base > 0 or len(order.order_fills) > 0
                or any((kept.base, kept.quote, *kept.fees.values()))
                or order_id in self._shown_orders or order_id in self._cancels_under_way)

    def _count_miss(self, order: InFlightOrder, asked_at: float):
        """
        After each answer by which the exchange says that it does not have this order, whoever has asked. It is a miss only in
        a class whose exchange can say that, only if the order was never shown, and only if a question of this kind has found
        another order before: as long as none has, the question itself can be wrong.

        :param asked_at: when the question was asked. It has to be late enough after the sending, and after the last miss.
            Both count by time.monotonic(), and after a restart from the start. The miss itself counts from the answer.
        """
        if not self.RECOGNIZES_NOT_FOUND_ORDERS or not self._has_found_an_order or self._was_shown(order):
            return
        order_id = order.client_order_id
        misses = self._misses.get(order_id, [])
        if misses:
            is_due = asked_at - misses[-1] >= CONSTANTS.MISSING_ORDER_CHECK_INTERVAL
        else:
            is_due = asked_at - self._sent_at[order_id] >= CONSTANTS.MISSING_ORDER_MIN_SECONDS
        if is_due:
            self._misses[order_id] = [*misses, time.monotonic()]

    def _end_missing_orders(self):
        """
        The rule for missing orders, the only one by which absence ends an order: enough misses in a row, over a long enough
        time. The end goes the way of a refusal, so it is reported as a failure and saved. The hold ends with the next
        balance.
        """
        for order_id, misses in list(self._misses.items()):
            order = self._order_tracker.active_orders.get(order_id)
            if (order is None or order_id in self._refused_orders or self._was_shown(order)
                    or len(misses) < CONSTANTS.MISSING_ORDER_MIN_MISSES
                    or misses[-1] - misses[0] < CONSTANTS.MISSING_ORDER_MIN_SECONDS):
                continue
            error = PolledOrderMissingError(
                f"The exchange does not know the order. It has said so {len(misses)} times in a row, over "
                f"{misses[-1] - misses[0]:.0f} seconds, and has never shown the order.")
            self.logger().error(f"Order {order_id} of {order.trading_pair} has failed. {error}")
            self._refused_orders.add(order_id)
            self._update_order_after_failure(order_id=order_id, trading_pair=order.trading_pair, exception=error)

    async def _read_and_use(self, order: InFlightOrder):
        """For a question about this order alone. Raises if it cannot be read, or if the report cannot be used."""
        async with self._reconcile_lock:
            snapshot = await self._read_order(order)
            if snapshot is not None and not self._use_reports([(order.client_order_id, snapshot)]):
                raise PolledAnswerIncompleteError("The answer about the order could not be used.")

    def _warn_of_missing_order(self, order: InFlightOrder):
        now = time.monotonic()
        warned_at = self._missing_warned_at.get(order.client_order_id, -math.inf)
        if now - warned_at >= CONSTANTS.MISSING_ORDER_WARNING_INTERVAL:
            self._missing_warned_at[order.client_order_id] = now
            self.logger().warning(
                f"The exchange does not show order {order.client_order_id} ({order.exchange_order_id}) of "
                f"{order.trading_pair}. That does not prove that it has ended. So it stays {order.current_state.name}, "
                f"and what it holds stays held.")

    def _apply_snapshot(self, order: InFlightOrder, snapshot: PolledOrderSnapshot):
        """
        Awaits nothing, so nobody sees the order half changed. First its exchange order id, then its creation, its fill and
        its state. The recorder needs them in this order: without its creation it has a fill without an order.

        Raises PolledAnswerIncompleteError if the snapshot is not used, and changes nothing then. With one exception: if the
        exchange calls the order filled, but says that less than its amount is, that part is booked. The order goes on, or
        the fills that are missing would never be asked for.
        """
        order_id, total = order.client_order_id, snapshot.cumulative_base
        kept = self._booked_reports.get(order_id, _BookedReport())
        self._check_snapshot(order, snapshot, kept)
        fill = self._new_fill(order, snapshot, kept)
        self._enter_exchange_order_id(order_id, snapshot.exchange_order_id)
        update = OrderUpdate(
            client_order_id=order_id, exchange_order_id=order.exchange_order_id, trading_pair=order.trading_pair,
            update_timestamp=snapshot.update_time, new_state=OrderState.OPEN)
        self._order_tracker.apply_state(order, update)
        if fill is not None:
            if fill.source_channel == self._FILL_SOURCE_WITH_ESTIMATED_FEE:
                self.logger().info(
                    f"The exchange does not say the fee of fill {fill.trade_id}. It is booked with an estimate.")
            # First the report: the recorder saves the orders in the same step in which it hears of the fill. A fill that is
            # saved without its report would be booked once more after a restart, as a part of the next one.
            booked = self._booked_reports[order_id] = kept.followed_by(snapshot, *fill.fee.flat_fees)
            if len(kept.fees) == 1 < len(booked.fees):  # so it is said once, also if there is a restart
                self.logger().warning(
                    f"Order {order_id} has fees in {' and '.join(booked.fees)} now. What is booked in one of them stays as it "
                    f"is, also an estimate, because nobody can set one token off against another.")
            self._order_tracker.process_trade_update(fill)

        state, misc_updates = snapshot.state, None
        # Not by completely_filled_event: that compares only eight decimals, and the exchange can say more.
        lacks_fills = state is OrderState.FILLED and total != order.amount
        if state not in _FINAL_STATES or lacks_fills:
            state = OrderState.PARTIALLY_FILLED if total > 0 else OrderState.OPEN
        elif state is OrderState.FAILED and total > 0:
            state = OrderState.CANCELED  # what has filled is not undone by the refusal of the rest
        elif state is OrderState.FAILED:
            misc_updates = {
                "error_type": PolledRefusalError.__name__,
                "error_message": "The exchange has refused the order after it had accepted it."}
        self._order_tracker.apply_state(
            order, update._replace(new_state=state, misc_updates=misc_updates), is_end_proven=True)
        self._ask_for_balances_if_a_hold_can_end()
        risen_by = kept.fee_until(snapshot) if fill is None and state in _FINAL_STATES else None
        if risen_by is not None and risen_by.amount > 0:
            self.logger().warning(
                f"Order {order_id} has ended as {state.name}, and the exchange names {risen_by.amount} {risen_by.token} more "
                f"of fee than was booked in that token with its fills. That amount is in no trade.")
        if lacks_fills:
            raise PolledAnswerIncompleteError(
                "The exchange calls the order filled, but says that less than its amount is. It stays open.")

    @staticmethod
    def _check_snapshot(order: InFlightOrder, snapshot: PolledOrderSnapshot, kept: _BookedReport):
        """
        Raises PolledAnswerIncompleteError if this is not about the order, or cannot be true of it. What is booked already is
        what the kept report says. The exchange order id has its own check, see _enter_exchange_order_id. If the exchange
        says that one only, _without_contradictions has filled in the client order id.

        If the value of the fills is another one, but nothing new has filled, one of the two numbers is wrong. It can be the
        filled amount, and then the order would end without its last fill. So it is with the first report too: the value and
        the average price of nothing are zero. A fee can change without a fill, and is booked with the next one.
        """
        problem = None
        booked, booked_value, _ = kept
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
        elif cumulative > booked and None not in (value, booked_value) and value <= booked_value:
            problem = "The price of a new fill cannot be worked out from the answer: the value of the fills has not risen."
        elif cumulative == 0 and _is_positive(snapshot.average_price):
            problem = "The fills have an average price, but nothing has filled."
        if problem is not None:
            raise PolledAnswerIncompleteError(problem)

    def _register_order(self, order: InFlightOrder):
        """
        For an order that brings its exchange order id along: one that was saved, also with its end, or one that somebody
        starts to track with it. If another order has the same id, one of the two is wrong, and nobody knows which. Both are
        tracked all the same, but no report and no update with this id is used for either of them.
        """
        order_id, exchange_order_id = order.client_order_id, order.exchange_order_id
        if exchange_order_id in _NO_EXCHANGE_ORDER_ID:
            return
        owners = self._owners_of_ids.setdefault(exchange_order_id, set())
        owners.add(order_id)
        self._ids_of_orders[order_id] = exchange_order_id
        if len(owners) > 1:
            self.logger().error(
                f"Order {order_id} comes with an exchange order id that cannot be right: another order has it too.")

    def _enter_exchange_order_id(self, client_order_id: str, exchange_order_id: Any):
        """
        The one way in which an order gets an exchange order id that it has not brought along, wherever that comes from: from
        the answer to its placing, from a report or from an update of the tracker. It is saved at once, because nobody else
        may hear of it. Raises PolledAnswerIncompleteError, and enters nothing, if that is no id, if the order has another
        one, or if another order has this one.

        Nothing is entered either for an order that the tracker does not follow. The answer to a placing can come so late.
        """
        if not _is_exchange_order_id(exchange_order_id):
            raise PolledAnswerIncompleteError("The answer does not say the exchange order id.")
        if self._ids_of_orders.get(client_order_id, exchange_order_id) != exchange_order_id:
            raise PolledAnswerIncompleteError(
                "The answer has a second exchange order id for the order, which keeps the first one.")
        if self._owners_of_ids.get(exchange_order_id, set()) - {client_order_id}:
            raise PolledAnswerIncompleteError(
                "The answer has the exchange order id of another order, whose fills would be booked twice.")
        order = self._order_tracker.active_orders.get(client_order_id)
        if order is None:
            return
        self._ids_of_orders[client_order_id] = exchange_order_id
        self._owners_of_ids[exchange_order_id] = {client_order_id}
        if order.exchange_order_id in _NO_EXCHANGE_ORDER_ID:
            order.update_exchange_order_id(exchange_order_id)
            self._commit_tracking_states()

    @staticmethod
    def _what_has_filled(
            snapshot: PolledOrderSnapshot, kept: _BookedReport) -> Optional[Tuple[Decimal, Decimal, Decimal]]:
        """
        The amount, the value and the price of all that has filled between the kept report and the new one, None if nothing
        has. The price is the average of all fills if one of the two reports does not say their value.

        Raises if the price cannot be worked out, or if the recorder has no room for the price or the amount: the fill would
        be missing in the database for ever. An open order goes on, and a later report can have another price.
        """
        amount = _EXACT.subtract(snapshot.cumulative_base, kept.base)
        if amount == 0:
            return None
        value, price, average = None, None, snapshot.average_price
        if snapshot.cumulative_quote is not None and kept.quote is not None:
            value = _EXACT.subtract(snapshot.cumulative_quote, kept.quote)
            price = value / amount
        elif _is_positive(average):
            price = average
            value = price * amount
        if not _is_positive(value) or not _is_positive(price):
            raise PolledAnswerIncompleteError("The price of a new fill cannot be worked out from the answer.")
        if max(price, amount) > _MAX_RECORDED_NUMBER:
            raise PolledAnswerIncompleteError("The price or the amount of a new fill is too large to be recorded.")
        return amount, value, price

    def _new_fill(
            self, order: InFlightOrder, snapshot: PolledOrderSnapshot, kept: _BookedReport) -> Optional[TradeUpdate]:
        """
        One fill for all of _what_has_filled, None if nothing has. Its trade id comes from the running total, so the same
        report gives the same id again, also after a restart.

        Its fee is one amount in one token: the total that the exchange names less what is booked in that token. If it names
        none it is an estimate: what DEFAULT_FEES say for a taker, of the value of the fill, in the quote token. That is an
        amount too, because others convert a percentage by the rate of the moment in which they ask. It never changes. The next
        fill with a named total in the quote token has what is missing, or gives back what was too much.
        """
        new = self._what_has_filled(snapshot, kept)
        if new is None:
            return None
        amount, value, price = new
        named = kept.fee_until(snapshot)
        if named is None and self._default_fee_percent is None:
            raise PolledAnswerIncompleteError("The fee of a new fill is not known, and no DEFAULT_FEES give an estimate.")
        charge = named or TokenAmount(order.quote_asset, _EXACT.multiply(self._default_fee_percent, value))
        return TradeUpdate(
            trade_id=self._trade_id(order.client_order_id, snapshot.cumulative_base),
            client_order_id=order.client_order_id, exchange_order_id=snapshot.exchange_order_id,
            trading_pair=order.trading_pair,
            fill_timestamp=snapshot.update_time if _is_time(snapshot.update_time) else self._time(),
            fill_price=price, fill_base_amount=amount, fill_quote_amount=value,
            fee=TradeFeeBase.new_spot_fee(TradeFeeSchema(), order.trade_type, flat_fees=[charge]),
            received_timestamp_ms=int(self._time() * 1e3),
            source_channel=self._FILL_SOURCE_WITH_ESTIMATED_FEE if named is None else self._FILL_SOURCE)

    @staticmethod
    def _trade_id(client_order_id: str, cumulative_base: Decimal) -> str:
        """Not by Decimal.normalize(), which rounds to 28 digits: two totals could get the same id."""
        amount = f"{cumulative_base:f}"
        return f"{client_order_id}-{amount.rstrip('0').rstrip('.') if '.' in amount else amount}"

    async def _update_orders_fills(self, orders: List[InFlightOrder]):
        """The state of an order comes with its fills, and a report counts only together with the others of a pass."""
        await self._reconcile_orders()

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
        """Asks for nothing: there are no lost orders here, see PolledOrderTracker."""

    async def open_order_ids_on_exchange(self, trading_pair: str) -> List[str]:
        """
        One text for each order that the exchange shows as open for this pair, whoever has placed it: its client order id, or
        NO_CLIENT_ID_MARKER and its exchange order id if it has none that can be read.

        Raises PolledAnswerIncompleteError if a page fails or cannot be read, if the exchange names a total and the rows are
        not as many, or if an order comes twice on different pages. It never gives a part of what it has read. All pages
        together have as much time as any other question about orders, and nothing is asked while the exchange has had too
        many requests.

        The list is read once. Orders can come and go while its pages are read, and nothing here finds every such change. If
        one order ends and another one is placed between two pages, the numbers still fit, but the list can have the order
        that has ended, and lack one that was open all the time.

        No order changes by this, and none counts as shown because of it, see _was_shown.
        """
        try:
            self._raise_if_it_has_to_wait()
            pages = await self._ask_about_orders(self._request_open_orders(trading_pair))
            rows = sum(len(page) for page, _ in pages)
            if any(total not in (None, rows) for _, total in pages):
                raise PolledAnswerIncompleteError("The exchange names another number of orders than its pages have.")
            orders: Dict[Tuple[str, str, str], None] = {}  # client order id, exchange order id and pair of each row, once
            for page, _ in pages:
                on_earlier_pages = list(orders)
                for snapshot in page:
                    own_id, exchange_id = snapshot.client_order_id or "", snapshot.exchange_order_id or ""
                    pair = snapshot.trading_pair
                    if not own_id and not exchange_id:
                        raise PolledAnswerIncompleteError("An order in the list has none of the two ids.")
                    # A pair that is only written badly can be this one. If its order was left out, the list would lack it.
                    if not _is_trading_pair(pair) or (pair != trading_pair and pair.casefold() == trading_pair.casefold()):
                        raise PolledAnswerIncompleteError("An order in the list does not say its pair as it has to.")
                    # Two orders can have the same client order id. So it counts only if a row lacks the exchange order id.
                    if any(exchange_id == other_id if exchange_id and other_id
                           else (own_id, pair) == (other_own_id, other_pair)
                           for other_own_id, other_id, other_pair in on_earlier_pages):
                        raise PolledAnswerIncompleteError("An order is on two pages, so the list has moved meanwhile.")
                    orders[own_id, exchange_id, pair] = None
            return [own_id or f"{CONSTANTS.NO_CLIENT_ID_MARKER}{exchange_id}"
                    for own_id, exchange_id, pair in orders if pair == trading_pair]
        except Exception as error:
            raise PolledAnswerIncompleteError(
                f"The open orders of {trading_pair} could not be read completely ({_safe_text(error)}).") from None

    # === Depth ===
    # In a class with ORDER_BOOK_IS_BEST_PRICES_ONLY nobody gets an answer that is worked out from placeholders. The best bid,
    # the best ask and the middle are real there too, and do not come through here. But get_quote_price and get_order_price of
    # the base class do.

    def get_vwap_for_volume(self, trading_pair: str, is_buy: bool, volume: Decimal) -> ClientOrderBookQueryResult:
        raise_if_best_prices_only(self)
        return super().get_vwap_for_volume(trading_pair, is_buy, volume)

    def get_price_for_quote_volume(self, trading_pair: str, is_buy: bool, volume: Decimal) -> ClientOrderBookQueryResult:
        raise_if_best_prices_only(self)
        return super().get_price_for_quote_volume(trading_pair, is_buy, volume)

    def get_price_for_volume(self, trading_pair: str, is_buy: bool, volume: Decimal) -> ClientOrderBookQueryResult:
        raise_if_best_prices_only(self)
        return super().get_price_for_volume(trading_pair, is_buy, volume)

    def get_quote_volume_for_base_amount(self, trading_pair: str, is_buy: bool,
                                         base_amount: Decimal) -> ClientOrderBookQueryResult:
        raise_if_best_prices_only(self)
        return super().get_quote_volume_for_base_amount(trading_pair, is_buy, base_amount)

    def get_volume_for_price(self, trading_pair: str, is_buy: bool, price: Decimal) -> ClientOrderBookQueryResult:
        raise_if_best_prices_only(self)
        return super().get_volume_for_price(trading_pair, is_buy, price)

    def get_quote_volume_for_price(self, trading_pair: str, is_buy: bool, price: Decimal) -> ClientOrderBookQueryResult:
        raise_if_best_prices_only(self)
        return super().get_quote_volume_for_price(trading_pair, is_buy, price)

    # === Prices ===

    def _last_good_quote(self, trading_pair: str) -> Optional[PolledQuote]:
        """
        It can be too old: see PolledQuote.is_old. None for a pair that was removed, until it is in the list again. A pair
        that was never in the list has a price for those who ask.
        """
        is_removed = trading_pair in self._removed_at and trading_pair not in self.trading_pairs
        return None if is_removed else self._last_quotes.get(trading_pair)

    def _drop_quotes(self, trading_pair: str):
        """The order book tracker has removed the pair. See _update_quotes for the requests that are still under way."""
        self._removed_at[trading_pair] = self._quote_requests
        self._last_quotes.pop(trading_pair, None)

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

    async def get_fresh_mid_prices(self, trading_pairs: List[str]) -> Dict[str, Tuple[Decimal, float]]:
        """
        For whoever wants to know what coins are worth now, like the API: the middle of the best bid and the best ask of each
        pair, and its age in seconds, counted from the request that brought it. Not the last trade: that can be old, and not
        every exchange names one.

        One poll covers the pairs without a good price at the start. A pair without a good price at the end is left out
        and takes nothing from the others. Even on a healthy exchange a cached quote can expire while we wait for another
        pair. We leave it out of this result and ask for it on the next call if it still needs a price.
        """
        pairs = dict.fromkeys(trading_pairs)
        missing = [pair for pair in pairs if self._orderbook_ds.quote_to_show(pair) is None]
        if missing:
            try:
                await self._update_quotes(missing)
            except Exception as error:
                self.logger().warning(f"No new prices of {self.name} for {len(missing)} pairs ({type(error).__name__}).")
            self._orderbook_ds.update_books()  # the books must not go on showing a quote that was too old
        prices = {}
        for pair in pairs:
            # Even a quote we did not ask for can have expired while we waited.
            quote = self._orderbook_ds.quote_to_show(pair)
            if quote is None:
                continue
            try:
                mid = (quote.book._best_bid + quote.book._best_ask) / 2
            except ArithmeticError:
                continue  # a sum outside the range of Decimal spoils only this price
            age = quote.age
            if _is_positive(mid) and age <= CONSTANTS.PRICE_MAX_AGE:
                prices[pair] = mid, age
        return prices

    # === Requests ===

    def balance_generation(self, asset: str) -> Optional[float]:
        """Wall time when the last complete balance read for this asset started."""
        return self._balance_generations.get(asset) if asset in self._account_balances else None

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
            stops, started = self._stops, self._time()
            try:
                balances = await self._read_balances()
                self._apply_balances(balances, ending)
                # Webull can apply positions and then raise because it had to keep an older USD balance.
                if stops == self._stops:
                    self._balance_generations = dict.fromkeys(balances, started)
            except Exception as error:
                self._are_balances_good = False
                self._balance_failures += 1
                self._is_settled = False  # at once, also if this request was made for a hold and not by a pass
                if isinstance(error, PolledAuthError):
                    self._note_refused_account()
                raise
            self._has_read_balances = True
            if not self._order_tracker.active_orders and not self._has_read_failed:
                self._has_read_orders = True  # there is none to read
            self._are_balances_good = True
            if refusals == self._account_refusals:
                self._is_account_refused = False
        self._ask_for_balances_if_a_hold_can_end()

    def _apply_balances(self, balances: Dict[str, Tuple[Decimal, Decimal]], ending: List[str]):
        """Only release holds covered by the new balances, in the same step as publishing them."""
        for order_id in ending:
            self._holds.pop(order_id, None)
        self._account_balances = {token: total for token, (total, _) in balances.items()}
        self._available_on_exchange = {token: available for token, (_, available) in balances.items()}
        if ending:
            self._commit_tracking_states()  # without the holds that have ended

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
