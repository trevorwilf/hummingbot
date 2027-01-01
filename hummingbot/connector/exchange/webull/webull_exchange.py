import asyncio
import math
import re
import time
from contextvars import Context as TaskContext, ContextVar
from datetime import datetime, timedelta, timezone
from decimal import ROUND_CEILING, Context, Decimal, InvalidOperation
from typing import AbstractSet, Any, Awaitable, Dict, List, NamedTuple, Optional, Tuple

from bidict import bidict

from hummingbot.connector.constants import s_decimal_0, s_decimal_NaN
from hummingbot.connector.exchange.webull import webull_constants as CONSTANTS, webull_web_utils
from hummingbot.connector.exchange.webull.webull_api_order_book_data_source import (
    WebullAPIOrderBookDataSource,
    has_old_quote_time,
)
from hummingbot.connector.exchange.webull.webull_auth import WebullAuth
from hummingbot.connector.exchange.webull.webull_utils import spending_limit, spending_since
from hummingbot.connector.trading_rule import TradingRule
from hummingbot.connector.utilities.polled_exchange import polled_constants, polled_exchange_base
from hummingbot.connector.utilities.polled_exchange.polled_errors import (
    OrderNotSentError,
    PolledAnswerIncompleteError,
    PolledAuthError,
    PolledRefusalError,
)
from hummingbot.connector.utilities.polled_exchange.polled_exchange_base import PolledExchangeBase, PolledOrderSnapshot
from hummingbot.connector.utilities.polled_exchange.polled_order_book_data_source import PolledBook
from hummingbot.connector.utils import combine_to_hb_trading_pair
from hummingbot.core.api_throttler.data_types import RateLimit
from hummingbot.core.data_type.common import OrderType, TradeType
from hummingbot.core.data_type.in_flight_order import InFlightOrder, OrderState
from hummingbot.core.data_type.order_book_tracker_data_source import OrderBookTrackerDataSource
from hummingbot.core.network_iterator import NetworkStatus
from hummingbot.core.web_assistant.auth import AuthBase
from hummingbot.core.web_assistant.connections.data_types import RESTRequest
from hummingbot.core.web_assistant.web_assistants_factory import WebAssistantsFactory

# Decimal counts with 28 digits otherwise. An amount and a price of Webull can have more than that together. What does not fit
# into this either becomes a NaN and no error: see _snapshot_of.
_EXACT = Context(prec=60, traps=[])
_LAST_DECIMAL_PLACE = Decimal("1E-18")  # the base class uses no report about an order that has more of them

# Value is positive for a buy and negative for a sale. Only a history row can lack a fee. Booked
# fills already include the estimate or correction applied by the order tracker.
_PastFill = NamedTuple("_PastFill", [
    ("quantity", Decimal), ("value", Decimal), ("fee", Optional[Decimal]), ("when", float), ("earliest", Optional[float])])

# Only a lookup that the base accepts can establish a lower bound for the next part of a sale.
_SaleLookup = NamedTuple("_SaleLookup", [
    ("snapshot", PolledOrderSnapshot), ("placed", Optional[float]), ("last_purchase", float)])

# Keep the source with the balance. Fully frozen cash can also leave zero usable USD.
_UsdFunds = NamedTuple("_UsdFunds", [("reported", Decimal), ("linked", bool)])

# How often the network had stopped when the order was placed that this task sends. None in every other task.
_STOPS_AT_PLACING: ContextVar[Optional[int]] = ContextVar("stops_at_placing", default=None)

# The same for the question about orders that this task asks, see _ask_until_a_stop. A task that is started in the middle of
# one has it too. So only what is a part of each such question looks at it.
_STOPS_AT_QUESTION: ContextVar[Optional[int]] = ContextVar("stops_at_question", default=None)


def _rows(rows: Any) -> List[Dict[str, Any]]:
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise PolledAnswerIncompleteError("The answer of Webull does not have the list that it has to have.")
    return rows


def _rows_in(answer: Any, name: str) -> List[Dict[str, Any]]:
    return _rows(answer.get(name) if isinstance(answer, dict) else None)


def _number_or_nan(row: Dict[str, Any], name: str) -> Decimal:
    """The numbers come as texts. One with decimals that is none was rounded by the web layer before, so it is not taken."""
    value = row.get(name)
    try:
        number = Decimal(value) if isinstance(value, (str, int)) and not isinstance(value, bool) else s_decimal_NaN
    except InvalidOperation:
        return s_decimal_NaN
    return number if number.is_finite() else s_decimal_NaN


def _number(row: Dict[str, Any], name: str) -> Decimal:
    number = _number_or_nan(row, name)
    if number.is_nan():
        raise PolledAnswerIncompleteError(f"The field {name} in the answer of Webull is missing or is not a number.")
    return number


def _base_token(row: Dict[str, Any]) -> str:
    """The symbol without its ending USD. Empty if it does not end like this, or if the field currency is another one."""
    symbol, ending = row.get("symbol"), CONSTANTS.WEBULL_CURRENCY
    if row.get("currency") != ending or not isinstance(symbol, str) or not symbol.endswith(ending):
        return ""
    return symbol[:-len(ending)]


def _rounded(number: Decimal) -> Decimal:
    return number.quantize(_LAST_DECIMAL_PLACE, context=_EXACT)


def _plain_text(number: Decimal) -> str:
    """As the documentation writes a number in an order. One that would have to be rounded for that is not sent."""
    text = f"{number:f}"
    text = text.rstrip("0").rstrip(".") if "." in text else text
    if len(text.partition(".")[2]) > CONSTANTS.WEBULL_MAX_DECIMAL_PLACES:
        raise OrderNotSentError(
            f"The price or the amount has more than {CONSTANTS.WEBULL_MAX_DECIMAL_PLACES} decimal places.")
    return text


def _seconds(text: Any) -> Optional[float]:
    """Of a time with its zone, as 2025-11-11T05:44:35.385Z. None for anything else: the base class takes its own time then."""
    try:
        moment = datetime.fromisoformat(text)
    except (TypeError, ValueError):
        return None
    return None if moment.tzinfo is None else moment.timestamp()


def _reported_fee(row: Dict[str, Any]) -> Optional[Decimal]:
    """
    The commission and the fees that Webull calls actual, for everything that has filled. None if one of them is missing or
    cannot be read, or if the total has more digits than the base class takes: it would not book the fill then either.
    """
    try:
        [commission] = _rows([row.get("commission")])
        total = _number(commission, "actual_commission")
        for fee in _rows_in(row, "fees"):
            total = _EXACT.add(total, _number(fee, "actual_value"))
    except PolledAnswerIncompleteError:
        return None  # only the fee is missing. The amounts and the state in the same answer count all the same
    return None if (total := _rounded(total)).is_nan() or not polled_exchange_base._has_few_digits(total) else total


class WebullTradingRule(TradingRule):
    """The base class has no place for the largest value of an order."""

    def __init__(self, trading_pair: str, max_order_value: Decimal, **kwargs):
        super().__init__(trading_pair, **kwargs)
        self.max_order_value = max_order_value


class WebullExchange(PolledExchangeBase):
    """
    Crypto on the spot market of Webull. It reads the account, the trading rules, the balances and the prices, places limit
    orders, looks them up and cancels them.
    """

    ORDER_POLL_INTERVAL = 5.0
    ORDER_BOOK_IS_BEST_PRICES_ONLY = True
    MARKET_DATA_NEEDS_KEYS = True
    CAN_CANCEL_BY_CLIENT_ORDER_ID = True
    ONLY_NOT_FOUND_LOSES_AN_ORDER = True
    RECOGNIZES_NOT_FOUND_ORDERS = True
    _LINKED_BUY_STATE_KEY = "webull_linked_buy"

    web_utils = webull_web_utils

    def __init__(self,
                 webull_app_key: str,
                 webull_app_secret: str,
                 webull_access_token: Optional[str] = None,
                 balance_asset_limit: Optional[Dict[str, Dict[str, Decimal]]] = None,
                 rate_limits_share_pct: Decimal = Decimal("100"),
                 trading_pairs: Optional[List[str]] = None,
                 trading_required: bool = True,
                 webull_spending_limit_usd: Decimal = s_decimal_0,
                 webull_spending_limit_since: str = ""):
        self._app_key = webull_app_key
        self._app_secret = webull_app_secret
        self._access_token = webull_access_token
        self._trading_pairs = trading_pairs or []
        self._trading_required = trading_required
        self._account_id: Optional[str] = None  # in memory only, and in no text
        self._is_account_confirmed = False  # since the last start, or right before it
        self._account_checked_at = -math.inf  # when the network check confirmed it, by time.monotonic()
        self._account_turn = asyncio.Lock()  # one asks for it at a time, see _get_account_id
        self._stops = 0  # of the network. Each start begins with one too. See _drop_after_a_stop
        self._price_lock = asyncio.Lock()  # one request for prices at a time, see _update_quotes
        self._price_answers = asyncio.Event()  # set for a moment at the end of each of them, for those who wait
        self._balances_turn, self._symbols_turn = asyncio.Lock(), asyncio.Lock()  # see _update_balances
        self._filled_in_balances: Dict[str, Decimal] = {}  # what the last balances know of each sell: see _request_balances
        self._filled_before_request: Dict[str, Decimal] = {}  # the same for the last request, whatever comes of it
        self._is_usd_missing = False
        self._logged_buying_power = False
        self._spending_limit = spending_limit(webull_spending_limit_usd)
        self._spending_since = spending_since(webull_spending_limit_since, self._spending_limit)
        self._usable_usd: Optional[_UsdFunds] = None
        self._usable_before_request: Optional[_UsdFunds] = None
        self._remaining_usd = s_decimal_0
        self._linked_buys: set[str] = set()
        self._linked_buys_paused_until = -math.inf
        # Same exchange order id in both sources. History gives one total, the tracker can give several fills.
        self._history: Dict[str, _PastFill] = {}
        self._own_fills: Dict[str, Dict[str, _PastFill]] = {}
        self._last_purchase = -math.inf  # latest purchase time reported by Webull, never the local clock
        self._sale_lookups: Dict[str, _SaleLookup] = {}
        self._sale_checked_after: Dict[str, float] = {}
        self._has_read_history = False  # once for this connector, even if its network reconnects
        self._history_complete = False
        self._history_read_at = -math.inf
        self._history_task: Optional[asyncio.Task] = None
        self._warned_history = False
        self._logged_history_estimate = False
        self._logged_problem = ""  # of the network check
        super().__init__(balance_asset_limit, rate_limits_share_pct)

    @property
    def name(self) -> str:
        return CONSTANTS.EXCHANGE_NAME

    @property
    def authenticator(self) -> AuthBase:
        return WebullAuth(self._app_key, self._app_secret, self._access_token)

    @property
    def rate_limits_rules(self) -> List[RateLimit]:
        return CONSTANTS.RATE_LIMITS

    @property
    def domain(self) -> str:
        return ""

    @property
    def client_order_id_max_length(self) -> int:
        return 32

    @property
    def trading_rules_request_path(self) -> str:
        return CONSTANTS.INSTRUMENTS_PATH_URL

    @property
    def trading_pairs_request_path(self) -> str:
        return CONSTANTS.INSTRUMENTS_PATH_URL

    @property
    def check_network_request_path(self) -> str:
        return CONSTANTS.ACCOUNTS_PATH_URL

    @property
    def trading_pairs(self) -> List[str]:
        return self._trading_pairs

    @property
    def is_trading_required(self) -> bool:
        return self._trading_required

    @property
    def status_dict(self) -> Dict[str, bool]:
        status = super().status_dict
        # Wait to initialize the strategy until USD is known. Later failures must leave it able to cancel.
        status["account_balance"] = (status["account_balance"] and self._is_account_confirmed
                                     and (not self.is_trading_required or not self._spending_limit or self._has_read_history))
        return status

    @property
    def is_balance_settling(self) -> bool:
        # A successful balance and order poll alone cannot distinguish blocked USD from an exhausted limit.
        return super().is_balance_settling or (self._spending_limit > 0 and not self._history_complete)

    def supported_order_types(self) -> List[OrderType]:
        return [OrderType.LIMIT]

    def _create_web_assistants_factory(self) -> WebAssistantsFactory:
        """
        The only one that signs requests. The base class takes its connections over, so that they follow no redirect: another
        one would send an order twice at an HTTP 307 or 308.
        """
        return WebAssistantsFactory(
            throttler=self._throttler, auth=self._auth, connections_factory=webull_web_utils.SentOnceConnections(),
            rest_post_processors=[webull_web_utils.ErrorAnswers(self._auth, self._refuse_credentials)])

    def _create_order_book_data_source(self) -> OrderBookTrackerDataSource:
        return WebullAPIOrderBookDataSource(trading_pairs=self._trading_pairs, connector=self)

    # === Start and stop ===

    async def start_network(self):
        """
        Each start needs the list of the accounts anew. Only the one that the network check has read right before is good
        enough, and for one start: the budget has no second request then. Any other one from before does not count.
        """
        is_just_checked = time.monotonic() - self._account_checked_at < self.check_network_interval
        await super().start_network()  # it begins with a stop
        self._is_account_confirmed = is_just_checked

    async def stop_network(self):
        """Whoever asks next reads the account and the balances again: the ones from before can be wrong by then."""
        self._stops += 1
        self._is_account_confirmed, self._account_checked_at = False, -math.inf
        self._has_read_balances, self._balances_asked_at = False, -math.inf
        if self._spending_limit:
            if self._history_task is not None:
                self._history_task.cancel()
                self._history_task = None
            # Refresh balances and history on reconnect, but keep the deadline of any linked buy pause.
            self._history_complete, self._history_read_at = False, -math.inf
            self._usable_usd = None
            self._update_limited_usd()
        await super().stop_network()

    # === Requests ===

    @staticmethod
    def _refuse_credentials():
        """For each HTTP 401, whatever was asked for: the documentation gives it for nothing else."""
        raise PolledAuthError(CONSTANTS.WEBULL_REFUSED_CREDENTIALS_MESSAGE)

    def _drop_after_a_stop(self, stops: Optional[int]):
        """
        The one place where the result of a read is dropped, also a refusal: what was asked for before a stop counts for nobody
        after it. The base class ends its own reads at a stop. One of somebody else goes on, also if it waits for its budget.

        :param stops: how often the network had stopped when it was asked for. None if nobody has kept that.
        """
        if stops not in (None, self._stops):
            raise ConnectionError("The network of the connector has stopped since this was asked for.")

    async def _signed_get(self, path_url: str, **params: str) -> Any:
        """
        Every read goes through here. The base class ends a refusal with the next good balances, and only so. It notes one of
        the balances or of an order by itself once more, in the same step. That changes nothing: it only looks whether there
        was another one since a request.
        """
        stops = self._stops
        try:
            answer = await self._api_get(path_url=path_url, params=params, is_auth_required=True)
        except (PolledAuthError, PolledRefusalError) as error:
            self._drop_after_a_stop(stops)
            if isinstance(error, PolledAuthError):
                self._note_refused_account()
            raise
        self._drop_after_a_stop(stops)
        return answer

    async def _read_pages(self, path_url: str, *, max_pages: Optional[int] = None,
                          **params: str) -> List[List[Dict[str, Any]]]:
        """
        Asks for all pages of a list, for each one once. If one is missing it raises, so nobody gets a part of the list. By the
        documentation only an answer without the key is the last page. A key that is there and says nothing, also a null, can be
        a mistake in the middle.
        """
        pages, keys = [], set()
        while True:
            request = self._signed_get(path_url, **params)
            if max_pages is None:
                answer = await request
            else:
                answer = await self._answer_within(CONSTANTS.WEBULL_HISTORY_PAGE_TIMEOUT, request)
            pages.append(_rows_in(answer, "data"))
            if max_pages is not None and not pages[-1] and (keys or "pagination_key" in answer):
                raise PolledAnswerIncompleteError("An expected page of the order history is empty.")
            if "pagination_key" not in answer:
                return pages
            if max_pages is not None and len(pages) >= max_pages:
                raise PolledAnswerIncompleteError("The order history has more pages than the connector can read.")
            key = answer["pagination_key"]
            if not isinstance(key, str) or not key or key in keys or (max_pages is not None and not key.strip()):
                raise PolledAnswerIncompleteError(
                    "The pagination_key in a list of Webull is no text, is empty or came before.")
            keys.add(key)
            params["pagination_key"] = key

    # === The account ===

    async def _make_network_check_request(self):
        """
        Without exactly one crypto account the network does not start. check_network drops the error, so the log says here why,
        once for each reason. While the network runs the list does not matter: a stop would only end the polls.
        """
        is_running = self.network_status is NetworkStatus.CONNECTED
        try:
            accounts = await self._signed_get(self.check_network_request_path)
            if not is_running:  # if this check is good, a start comes next
                self._confirm_account(accounts)
                self._account_checked_at = time.monotonic()
        except (PolledAuthError, PolledAnswerIncompleteError) as error:
            if str(error) != self._logged_problem:
                self._logged_problem = str(error)
                self.logger().error(f"The connector does not start. {error}")
            raise
        self._logged_problem = ""

    async def _get_account_id(self) -> str:
        """
        The network check has confirmed it already, unless nobody has made one right before the start. Then one asks, and all
        others who need it wait for that answer: the budget has one request in 10 seconds. The bot cancels all orders that
        came back with a start before its clock runs, and no cancel can wait that long. After an error the next one asks.
        """
        stops = self._stops
        if not self._is_account_confirmed:
            async with self._account_turn:
                self._drop_after_a_stop(stops)
                if not self._is_account_confirmed:
                    self._confirm_account(await self._signed_get(self.check_network_request_path))
        return self._account_id

    def _confirm_account(self, accounts: Any):
        """Raises unless there is exactly one crypto account, and the one from before: the orders of this connector are there."""
        self._is_account_confirmed, self._account_checked_at = False, -math.inf
        ids = [row.get("account_id") for row in _rows(accounts)
               if row.get("account_class") == CONSTANTS.WEBULL_ACCOUNT_CLASS]
        if len(ids) != 1:
            raise PolledAnswerIncompleteError(
                f"The app key has to give access to exactly one crypto account, and Webull lists {len(ids)}.")
        if not isinstance(ids[0], str) or not ids[0]:
            raise PolledAnswerIncompleteError("The crypto account in the answer of Webull has no account_id.")
        if self._account_id not in (None, ids[0]):
            raise PolledAnswerIncompleteError(
                "Webull lists another crypto account than the one that this connector has worked with since it was made.")
        self._account_id, self._is_account_confirmed = ids[0], True

    # === Trading rules ===

    async def _update_trading_rules(self):
        """
        The account comes first at each start. Without trading nobody asks for the balances, and the market data provider
        starts a connector without a network check. So it is read here if nobody has confirmed it yet.
        """
        await self._get_account_id()
        await super()._update_trading_rules()

    async def _make_trading_rules_request(self) -> Dict[str, WebullTradingRule]:
        """If a page is missing it raises, so the rules from before stay."""
        pages = await self._read_pages(self.trading_rules_request_path, category=CONSTANTS.WEBULL_CATEGORY)
        return self._rules_by_symbol([row for page in pages for row in page])

    _make_trading_pairs_request = _make_trading_rules_request

    async def _format_trading_rules(self, exchange_info_dict: Dict[str, WebullTradingRule]) -> List[TradingRule]:
        return list(exchange_info_dict.values())

    async def trading_pair_symbol_map(self) -> bidict:
        """One asks at a time, and nobody asks who has waited over a stop: see _update_balances."""
        stops = self._stops
        if not self.trading_pair_symbol_map_ready():
            async with self._symbols_turn:
                self._drop_after_a_stop(stops)
                return await super().trading_pair_symbol_map()
        return await super().trading_pair_symbol_map()

    async def _initialize_trading_pair_symbol_map(self):
        """
        For whoever needs the symbols before the rules were read. From then on only the rules bring them, also if there is none.
        An error is only logged, as in the base class. But refused credentials go on to whoever asked: see _update_quotes.
        """
        if self._has_read_rules:
            return
        try:
            instruments = await self._make_trading_pairs_request()
            if not self._has_read_rules:  # otherwise they have come in the meantime
                self._initialize_trading_pair_symbols_from_exchange_info(instruments)
        except PolledAuthError:
            raise
        except Exception:
            self.logger().exception("There was an error requesting exchange info.")

    def _initialize_trading_pair_symbols_from_exchange_info(self, exchange_info: Dict[str, WebullTradingRule]):
        self._set_trading_pair_symbol_map(bidict(
            {symbol: rule.trading_pair for symbol, rule in exchange_info.items()}))

    def _rules_by_symbol(self, instruments: List[Dict[str, Any]]) -> Dict[str, WebullTradingRule]:
        rules, unusable = {}, 0
        for row in instruments:
            if (row.get("category") != CONSTANTS.WEBULL_CATEGORY
                    or row.get("status") != CONSTANTS.WEBULL_TRADABLE_STATUS or not _base_token(row)):
                continue
            try:
                rules[row["symbol"]] = self._trading_rule(row)
            except (PolledAnswerIncompleteError, ArithmeticError, ValueError):
                unusable += 1
        if unusable:
            self.logger().warning(
                f"{unusable} instruments get no trading rule, because the numbers that Webull gives for them cannot be used.")
        return rules

    @staticmethod
    def _trading_rule(row: Dict[str, Any]) -> WebullTradingRule:
        """Raises if one of the numbers is missing, makes no sense, or has steps that this bot cannot count in."""
        lot_size, price_step, max_quantity, max_value = (
            _number(row, name) for name in ("lot_size", "price_step", "max_trade_qty", "max_trade_amt"))
        min_quantity, min_value = _number(row, "min_trade_qty"), _number(row, "min_trade_amt")
        if min(lot_size, price_step, max_quantity, max_value) <= 0 or min(min_quantity, min_value) < 0:
            raise ValueError("A number is too low.")
        amount_step = PolledExchangeBase._amount_step(lot_size)
        # The base class takes a coarser step as it is, also one that is no multiple of the finest one.
        if amount_step is None or amount_step % polled_constants.MIN_AMOUNT_STEP != 0:
            raise ValueError("The steps do not fit.")
        return WebullTradingRule(
            combine_to_hb_trading_pair(_base_token(row), row["currency"]),
            max_order_value=max_value,
            min_order_size=min_quantity,
            max_order_size=max_quantity,
            min_price_increment=price_step,
            min_base_amount_increment=amount_step,
            min_notional_size=max(min_value, CONSTANTS.WEBULL_MIN_ORDER_USD),
            supports_market_orders=False,
        )

    # === Balances ===

    async def _update_balances(self):
        """One asks at a time in the base class too. But there, whoever has waited over a stop would ask after it."""
        stops = self._stops
        async with self._balances_turn:
            self._drop_after_a_stop(stops)
            await super()._update_balances()
        if self._spending_limit:
            self._start_history_read()
            # A caller reading balances once needs the result. The running bot must go straight on to its next
            # order poll even if the history has many pages. Until the first complete read it shows zero USD.
            history_task = self._history_task
            if self._status_polling_task is None and history_task is not None:
                # A stop cancels the shared read. Only cancellation of the caller should cancel its wait.
                await asyncio.wait((history_task,))
                self._drop_after_a_stop(stops)
                history_task.result()

    async def _request_balances(self) -> Dict[str, Tuple[Decimal, Decimal]]:
        """
        The positions say nothing about open sells or the reserve, so all of a coin counts as available here. Only the fills that
        were known right before the request are in them for sure. What a sell has sold since then is held: see _holds_of_today.
        """
        account_id = await self._get_account_id()
        answer = await self._signed_get(CONSTANTS.BALANCES_PATH_URL, account_id=account_id)
        self._filled_before_request = {
            order_id: order.executed_amount_base for order_id, order in self._order_tracker.all_orders.items()
            if order.trade_type is TradeType.SELL}
        positions = _rows(await self._signed_get(CONSTANTS.POSITIONS_PATH_URL, account_id=account_id))

        currencies = [row for row in _rows_in(answer, "account_currency_assets")
                      if row.get("currency") == CONSTANTS.WEBULL_CURRENCY]
        if len(currencies) != 1:
            raise PolledAnswerIncompleteError(
                f"The balances of Webull have to have exactly one row for {CONSTANTS.WEBULL_CURRENCY}.")
        currency, balances = currencies[0], {}
        if "cash_balance" in currency and "buying_power" in currency:
            cash, buying_power = _number(currency, "cash_balance"), _number(currency, "buying_power")
            if not self._logged_buying_power:
                self.logger().info(
                    f"Is Webull crypto buying power greater than cash? {'yes' if buying_power > cash else 'no'}")
                self._logged_buying_power = True
            frozen = cash - buying_power
            if "frozen_amount" in currency:
                frozen = _number(currency, "frozen_amount")
            elif self._spending_limit:
                frozen = max(frozen, s_decimal_0)
            if frozen < 0:  # it would add to the cash that is there
                raise PolledAnswerIncompleteError("The frozen_amount in the balances of Webull is below zero.")
            if self._spending_limit:
                self._usable_before_request = _UsdFunds(
                    reported=max(s_decimal_0, cash - frozen, buying_power), linked=cash == buying_power == 0)
                balances[CONSTANTS.WEBULL_CURRENCY] = self._limited_usd(self._usable_before_request)
            else:
                balances[CONSTANTS.WEBULL_CURRENCY] = cash, min(cash - frozen, buying_power)
        for row in positions:
            # Of a coin without its type or its name an amount would be missing in the balances, and nobody would notice.
            if row.get("instrument_type") in CONSTANTS.WEBULL_OTHER_POSITION_TYPES:
                continue
            token = _base_token(row)
            if (row.get("instrument_type") != CONSTANTS.WEBULL_POSITION_TYPE
                    or not token or token == CONSTANTS.WEBULL_CURRENCY or token in balances):
                raise PolledAnswerIncompleteError(
                    "A position of Webull has no known type or no name of a coin, or its coin comes twice.")
            quantity = _number(row, "quantity")
            balances[token] = quantity, quantity
        return balances

    def _limited_usd(self, usable: Optional[_UsdFunds]) -> Tuple[Decimal, Decimal]:
        # Keep the last known total unavailable while the answer is uncertain. A new controller can
        # otherwise initialize its fund from a false zero even though the balance is still settling.
        if not self._history_complete or usable is None:
            return self.get_balance(CONSTANTS.WEBULL_CURRENCY), s_decimal_0
        capped = self._remaining_usd if usable.linked else min(usable.reported, self._remaining_usd)
        return capped, capped

    def _apply_balances(self, balances: Dict[str, Tuple[Decimal, Decimal]], ending: List[str]):
        """Missing cash preserves holds and blocks buys."""
        usd = CONSTANTS.WEBULL_CURRENCY
        self._is_usd_missing = usd not in balances
        if self._is_usd_missing:
            if usd in self._available_on_exchange:
                balances[usd] = self._account_balances[usd], self._available_on_exchange[usd]
            ending = [order_id for order_id in ending if self._holds[order_id][0] != usd]
        if self._spending_limit:
            self._usable_usd = None if self._is_usd_missing else self._usable_before_request
            # A fill or a history read can have arrived while positions were being read.
            balances[usd] = self._limited_usd(self._usable_usd)
        self._filled_in_balances = self._filled_before_request
        super()._apply_balances(balances, ending)
        if self._is_usd_missing:
            raise PolledAnswerIncompleteError(
                "Webull omitted cash_balance or buying_power. Positions were updated but new buys must wait for USD.")

    @property
    def _orders_whose_hold_can_end(self) -> List[str]:
        """
        No balance of Webull ever shows what is in an open sell. So its hold goes on until an answer that was asked for after
        its end, however it ended: the one before can still have the coins in it that this order has sold.
        """
        orders = self._order_tracker.active_orders
        return [order_id for order_id in super()._orders_whose_hold_can_end
                if order_id not in orders or orders[order_id].trade_type is not TradeType.SELL]

    @property
    def _holds_of_today(self) -> Dict[str, Tuple[str, Decimal]]:
        """
        A sell holds what the last balances still have of it. No hold is below zero: it would add to what is available. And a
        part of each coin has to stay unsold, which changes with its best bid. It is in here too, under the id of no order.
        """
        holds = {
            order_id: (token, max(s_decimal_0, amount - self._filled_in_balances.get(order_id, s_decimal_0)))
            for order_id, (token, amount) in super()._holds_of_today.items()}
        if self._spending_limit:
            # Count the open part against the limit after the balance releases a buy's hold.
            # Deduct only what reported funds do not already exclude. Linked funds need the full hold.
            usd = CONSTANTS.WEBULL_CURRENCY
            available = self._available_on_exchange.get(usd, s_decimal_0)
            open_cost = sum(self._cost_of_open_part(order) for order_id, order in self.in_flight_orders.items()
                            if order.trade_type is TradeType.BUY and order_id not in holds
                            and order_id not in self._refused_orders and order_id in self._ids_of_orders)
            extra = available - (self._remaining_usd - open_cost)
            # Both the displayed availability and the final check before sending use these holds.
            # A failed read cannot leave an earlier pair of zeroes available for spending.
            if (self._usable_usd is not None and self._usable_usd.linked
                    and (not self._are_balances_good or time.monotonic() < self._linked_buys_paused_until)):
                holds["unavailable linked USD"] = usd, available
            elif extra > 0:
                holds["open Webull buys"] = usd, extra
        for token, quantity in self._available_on_exchange.items():
            if token != CONSTANTS.WEBULL_CURRENCY:
                holds[f"reserve of {token}"] = token, self._reserve(token, quantity)
        return holds

    def unsellable_amount(self, trading_pair: str) -> Optional[Decimal]:
        """Only the mandatory remainder, independent of what open sells hold."""
        token, _, quote = trading_pair.partition("-")
        total = self._account_balances.get(token)
        if quote != CONSTANTS.WEBULL_CURRENCY or total is None or total < 0:
            return None
        reserve = self._reserve(token, None)
        return min(total, reserve) if reserve is not None else None

    def _reserve(self, token: str, quantity: Optional[Decimal]) -> Optional[Decimal]:
        """All of the coin if nobody can say how much it is, because there is no trading rule or no good price now."""
        trading_pair = combine_to_hb_trading_pair(token, CONSTANTS.WEBULL_CURRENCY)
        rule, quote = self._trading_rules.get(trading_pair), self._orderbook_ds.quote_to_show(trading_pair)
        if rule is None or quote is None:
            return quantity
        best_bid, step = quote.book.bids[0][0], rule.min_base_amount_increment
        reserve = (CONSTANTS.WEBULL_MIN_REMAINING_USD + CONSTANTS.WEBULL_RESIDUAL_MARGIN) / best_bid
        return (reserve / step).to_integral_value(rounding=ROUND_CEILING) * step

    # === The owner's spending limit ===

    def _start_history_read(self):
        """Share one read between balance requests and order ends. Never wait under an order or balance lock."""
        interval = CONSTANTS.WEBULL_HISTORY_POLL_INTERVAL
        if not self._history_complete:
            interval = min(interval, CONSTANTS.WEBULL_HISTORY_RETRY_INTERVAL)
        if (self._is_account_confirmed
                and time.monotonic() - self._history_read_at >= interval
                and (self._history_task is None or self._history_task.done())):
            # An order update can originate in a placing or a lookup. History has its own endpoint budget and
            # must inherit neither the placing's request checks nor the lookup's wait on a 429.
            self._history_task = asyncio.create_task(self._refresh_history(), context=TaskContext())

    async def _refresh_history(self):
        stops = self._stops
        while stops == self._stops:
            self._history_read_at = time.monotonic()
            try:
                history = await self._answer_within(CONSTANTS.WEBULL_HISTORY_TIMEOUT, self._read_history())
                if stops != self._stops:
                    return
                # An apparently complete answer which loses a previously listed fill is unsafe too.
                for key, previous in self._history.items():
                    current = history.get(key)
                    if current is None or current.quantity < previous.quantity:
                        raise PolledAnswerIncompleteError("Previously listed fills are missing.")
                    if current.quantity == previous.quantity and current.fee is None and previous.fee is not None:
                        history[key] = previous
                self._history = history
                for fill in history.values():
                    if fill.value > 0:
                        self._last_purchase = max(self._last_purchase, fill.when)
                self._has_read_history = True
                self._history_complete, self._warned_history = True, False
            except Exception as error:
                if stops != self._stops:
                    return
                self._history_complete = False
                # A long read can outlast the retry interval. Wait from the failure unless an order ended.
                if self._history_read_at != -math.inf:
                    self._history_read_at = time.monotonic()
                if not self._warned_history:
                    if isinstance(error, PolledAnswerIncompleteError):
                        reason = str(error)
                    elif isinstance(error, PolledRefusalError):
                        reason = f"Webull refused the request (HTTP {error.status})."
                    elif isinstance(error, asyncio.TimeoutError):
                        reason = "The history request timed out."
                    else:
                        reason = f"The history request failed ({type(error).__name__})."
                    self.logger().warning(f"Webull order history is incomplete. Buys are blocked. {reason}")
                    self._warned_history = True
            self._update_limited_usd()
            if self._history_read_at != -math.inf:  # otherwise another order ended during this read
                return

    async def _read_history(self) -> Dict[str, _PastFill]:
        """All pairs of the crypto account, including orders with no bot client id. No row changes order state."""
        now = datetime.now(timezone.utc)
        if self._spending_since > now:
            raise PolledAnswerIncompleteError("The start of the spending limit is still in the future.")
        # Webull may filter by placement date. Include a resting GTC order and the preceding US calendar date.
        start = self._spending_since.date() - timedelta(days=CONSTANTS.WEBULL_GTC_DAYS + 1)
        pages = await self._read_pages(
            CONSTANTS.PAST_ORDERS_PATH_URL, max_pages=CONSTANTS.WEBULL_HISTORY_MAX_PAGES,
            account_id=self._account_id, start_date=start.isoformat(), end_date=now.date().isoformat())
        history = {}
        for page in pages:
            # Give lookups and cancels a turn between pages of a long history.
            await asyncio.sleep(0)
            for group in page:
                orders = _rows_in(group, "orders")
                if not orders:
                    raise PolledAnswerIncompleteError("An entry in the order history has no orders.")
                for row in orders:
                    key = self._usable_id(row.get("order_id"))
                    if not key:
                        raise PolledAnswerIncompleteError("A past order has no usable order id.")
                    filled = self._past_fill(row)
                    if filled is not None and history.setdefault(key, filled) != filled:
                        raise PolledAnswerIncompleteError("Two entries disagree about the same past order.")
        return history

    def _past_fill(self, row: Dict[str, Any]) -> Optional[_PastFill]:
        side = row.get("side")
        if side not in ("BUY", "SELL"):
            raise PolledAnswerIncompleteError("The side of a past order is unclear.")
        # Only a full fill establishes the amount from the order total. An explicit null is ambiguous.
        full = row.get("status") == "FILLED" and "filled_quantity" not in row
        quantity = _number(row, "total_quantity" if full else "filled_quantity")
        if quantity == 0 and row.get("status") in ("CANCELLED", "FAILED", "PENDING", "SUBMITTED"):
            return None
        if quantity <= 0 or not polled_exchange_base._has_few_digits(quantity):
            raise PolledAnswerIncompleteError("The filled amount of a past order is unclear.")
        price = _number(row, "filled_price")
        if price <= 0 or not polled_exchange_base._has_few_digits(price):
            raise PolledAnswerIncompleteError("The filled price of a past order is unclear.")
        when = _seconds(row.get("filled_time_at"))
        if when is None:
            raise PolledAnswerIncompleteError("The fill time of a past order is unclear.")
        if when < self._spending_since.timestamp():
            return None
        value = _EXACT.multiply(quantity, price)
        fee = _reported_fee(row)
        if fee is None and self._default_fee_percent is None:
            raise PolledAnswerIncompleteError("There is no estimate for a missing fee.")
        # Keep the reported time even for sales so two pages must agree about the fill.
        if side == "SELL":
            return _PastFill(quantity, value.copy_negate(), fee, when, _seconds(row.get("place_time_at")))
        return _PastFill(quantity, value, fee, when, None)

    def _remember_fills(self, order: InFlightOrder, earliest: Optional[float] = None):
        """Keep each booked part and its original timing evidence beyond the lifetime of the tracker's cache."""
        if not order.order_fills:
            return
        fills = self._own_fills.setdefault(order.exchange_order_id, {})
        for trade_id, fill in order.order_fills.items():
            if trade_id not in fills and fill.fill_timestamp >= self._spending_since.timestamp():
                value = fill.fill_quote_amount
                if order.trade_type is TradeType.SELL:
                    value = value.copy_negate()
                charge = s_decimal_0
                for fee in fill.fee.flat_fees:
                    charge = _EXACT.add(charge, fee.amount)
                fills[trade_id] = _PastFill(fill.fill_base_amount, value, charge, fill.fill_timestamp, earliest)
        if fills:
            self._update_limited_usd()

    def _costs_of_order(self, key: str) -> List[Tuple[float, Decimal]]:
        """Keep the times of all booked parts. History supplies only the difference from their total."""
        past = self._history.get(key)
        # A restored fill, like a history row, can combine several executions. Without evidence
        # from an earlier lookup, credit only spending that predates placement.
        placed = past.earliest if past is not None and past.earliest is not None else self._spending_since.timestamp()
        costs = []
        quantity = value = fees = s_decimal_0
        for fill in self._own_fills.get(key, {}).values():
            cost = _EXACT.add(fill.value, fill.fee)
            when = fill.when
            if cost < 0:
                when = min(when, fill.earliest if fill.earliest is not None else placed)
            costs.append((when, cost))
            quantity = _EXACT.add(quantity, fill.quantity)
            value = _EXACT.add(value, fill.value)
            fees = _EXACT.add(fees, fill.fee)

        if past is None or past.quantity < quantity or (past.quantity == quantity and past.fee is None):
            return costs
        extra_value = _EXACT.subtract(past.value, value)
        if past.fee is None:
            # An estimate on the whole order could erase a known fee on a booked part.
            extra_fee = _EXACT.multiply(extra_value.copy_abs(), self._default_fee_percent)
            if not self._logged_history_estimate:
                self.logger().info("Webull order history lacks a fee. The spending limit uses an estimate for it.")
                self._logged_history_estimate = True
        else:
            extra_fee = _EXACT.subtract(past.fee, fees)
        difference = _EXACT.add(extra_value, extra_fee)
        if past.quantity > quantity:
            when = past.when
            if difference < 0:
                # History can put several executions at the last fill time. Only restore spending that
                # predates placement, since even the first execution could have produced a surplus.
                when = min(when, placed)
            costs.append((when, difference))
        elif difference:
            # A corrected total at the same quantity changes no fill time. Apply a credit to the
            # earliest part and a charge to the last, so a correction cannot carry a surplus forward.
            costs.sort()
            index = 0 if difference < 0 else -1
            when, cost = costs[index]
            costs[index] = when, _EXACT.add(cost, difference)
        return costs

    def _update_limited_usd(self):
        """Replay fills across all orders, discarding any surplus proceeds before the next purchase."""
        self._remaining_usd = s_decimal_0
        if self._history_complete:
            costs = []
            for key in self._own_fills.keys() | self._history.keys():
                costs.extend(self._costs_of_order(key))
            spent = s_decimal_0
            for _, cost in sorted(costs):  # time first, then proceeds before purchases at a tie
                spent = max(s_decimal_0, _EXACT.add(spent, cost))
            self._remaining_usd = max(s_decimal_0, _EXACT.subtract(self._spending_limit, spent))
        usd = CONSTANTS.WEBULL_CURRENCY
        if usd in self._available_on_exchange:
            self._account_balances[usd], self._available_on_exchange[usd] = self._limited_usd(self._usable_usd)

    def _to_save(self, order_id: str, order: Dict[str, Any], hold: Optional[Tuple[str, Decimal]],
                 report=None) -> Dict[str, Any]:
        # Include the funding source in the order fingerprint. The balance at restart can be different.
        if order_id in self._linked_buys:
            order = {**order, self._LINKED_BUY_STATE_KEY: True}
        return super()._to_save(order_id, order, hold, report)

    def _bring_back(self, order_id: str, saved_order: Any) -> bool:
        if not super()._bring_back(order_id, saved_order):
            return False
        order = self._order_tracker.fetch_tracked_order(order_id)
        if order is not None and order.trade_type is TradeType.BUY and saved_order.get(self._LINKED_BUY_STATE_KEY):
            self._linked_buys.add(order_id)
        return True

    def _register_order(self, order: InFlightOrder):
        # The recorder's last write can include an ended order. Its fills still count while history catches up,
        # even though the base never puts that order back into the active tracker.
        super()._register_order(order)
        if self._spending_limit:
            self._remember_fills(order)

    def _apply_snapshot(self, order: InFlightOrder, snapshot: PolledOrderSnapshot):
        previous = order.executed_amount_base
        key = order.client_order_id
        was_linked = key in self._linked_buys
        lookup = self._sale_lookups.pop(key, None)
        if lookup is not None and lookup.snapshot is not snapshot:
            lookup = None
        earliest = self._sale_checked_after.get(key)
        if lookup is not None and lookup.placed is not None:
            earliest = max(lookup.placed, earliest) if earliest is not None else lookup.placed
        try:
            super()._apply_snapshot(order, snapshot)
        finally:
            # The base can book a partial fill and then raise because a final report lacks the rest.
            if self._spending_limit and order.executed_amount_base > previous:
                if order.trade_type is TradeType.BUY and snapshot.update_time is not None:
                    self._last_purchase = max(self._last_purchase, snapshot.update_time)
                self._remember_fills(order, earliest)
        # Webull can also refuse after acceptance. Only an applied failure with no fills counts.
        if was_linked and order.current_state is OrderState.FAILED:
            self._pause_linked_buys()
        if lookup is not None and not order.is_done and lookup.last_purchase != -math.inf:
            past = self._history.get(order.exchange_order_id)
            if past is None or past.quantity <= order.executed_amount_base:
                # A later increase can repay purchases already seen BEFORE this request. Sort just
                # after that purchase, capped at the reported fill time so ties still go to sales.
                self._sale_checked_after[key] = math.nextafter(lookup.last_purchase, math.inf)

    def _note_end(self, order: InFlightOrder):
        super()._note_end(order)
        self._linked_buys.discard(order.client_order_id)
        self._sale_lookups.pop(order.client_order_id, None)
        self._sale_checked_after.pop(order.client_order_id, None)
        if self._spending_limit and (order.client_order_id in self._ids_of_orders or order.client_order_id in self._holds):
            self._history_read_at = -math.inf
            self._start_history_read()

    # === Prices ===

    async def _update_quotes(self, trading_pairs: List[str]):
        """
        One request for each 20 pairs, and one after the other, whoever asks. The timeout of each and the age of its prices
        count from its turn on. So none of them waits for the budget longer than the 2 seconds that it takes.

        Whoever waits looks again after each answer, and goes on at once if it has brought all that was missing. What is not
        older than the time between two polls is not asked for: if a poll comes a moment too early for that, the next one asks.

        An error takes the prices of its own request away and no others. But refused credentials are the same for all, so
        this call asks for nothing more then. Neither does it after a stop, also if it has only waited for its turn until then.
        """
        if self._awaits_trading_rules:
            return  # their answer brings the symbols too, and the budget for listing all instruments twice is too small
        size, problem, stops = CONSTANTS.WEBULL_MAX_SYMBOLS_PER_SNAPSHOT, None, self._stops
        for start in range(0, len(trading_pairs), size):
            batch = trading_pairs[start:start + size]
            while (due := [pair for pair in batch if self._is_quote_due(pair)]) and self._price_lock.locked():
                await self._price_answers.wait()
            self._drop_after_a_stop(stops)
            if not due:
                continue
            async with self._price_lock:
                try:
                    await super()._update_quotes(due)
                except PolledAuthError:
                    raise
                except Exception as error:
                    problem = problem or error
                finally:
                    self._price_answers.set()  # this wakes all who wait now. The next ones wait for the next answer
                    self._price_answers.clear()
            await asyncio.sleep(0)  # they have their turn before this call goes on
        if problem is not None:
            raise problem

    def _is_quote_due(self, trading_pair: str) -> bool:
        quote = self._last_good_quote(trading_pair)
        return quote is None or quote.age > self.QUOTE_POLL_INTERVAL

    async def _request_quotes(self, trading_pairs: List[str]) -> Dict[str, PolledBook]:
        """For 20 pairs at most: see _update_quotes. The read begins before the wait for the symbols."""
        stops = self._stops
        symbols = (await self.trading_pair_symbol_map()).inverse
        self._drop_after_a_stop(stops)  # one that came during its own request for them is only in the log
        pairs = {symbols[trading_pair]: trading_pair for trading_pair in trading_pairs if trading_pair in symbols}
        if not pairs:
            return {}
        names, books = list(pairs), {}
        answer = await self._signed_get(
            CONSTANTS.SNAPSHOTS_PATH_URL, symbols=",".join(names), category=CONSTANTS.WEBULL_CATEGORY)
        for row in _rows(answer):
            book = self._book(row) if row.get("symbol") in names else None
            if book is not None:
                books[pairs[row["symbol"]]] = book
        return books

    async def get_last_traded_prices(self, trading_pairs: List[str]) -> Dict[str, float]:
        """
        If one of them has no good price now, all are asked for that are not quite new: another one could get too old in the
        meantime. They are looked at together after the last answer. One that is too old by then is an error like a missing one.
        """
        if any(self._orderbook_ds.quote_to_show(trading_pair) is None for trading_pair in trading_pairs):
            await self._update_quotes(trading_pairs)
            self._orderbook_ds.update_books()  # no book must go on showing a quote that was too old
        return {trading_pair: self._last_price(trading_pair) for trading_pair in trading_pairs}

    async def _get_last_traded_price(self, trading_pair: str) -> float:
        """The base class would wait with a new request until the quote is too old by its own age."""
        return (await self.get_last_traded_prices([trading_pair]))[trading_pair]

    def _last_price(self, trading_pair: str) -> float:
        """The field price and nothing else: the middle of bid and ask is no trade. Not a number if a good quote lacks it."""
        quote = self._orderbook_ds.quote_to_show(trading_pair)
        if quote is None:
            raise PolledAnswerIncompleteError(f"There is no good price for {trading_pair}.")
        return float("nan") if quote.book.last_price is None else float(quote.book.last_price)

    @staticmethod
    def _book(row: Dict[str, Any]) -> Optional[PolledBook]:
        """None if a number is missing or the quote_time is too old. The price of the last trade can be missing."""
        try:
            last_price = _number(row, "price")
        except PolledAnswerIncompleteError:
            last_price = None
        try:
            book = PolledBook(
                bids=[(_number(row, "bid"), _number(row, "bid_size"))],
                asks=[(_number(row, "ask"), _number(row, "ask_size"))],
                last_price=last_price,
                exchange_time=float(_number(row, "quote_time")) / 1000,  # it comes in milliseconds
            )
        except PolledAnswerIncompleteError:
            return None
        return None if has_old_quote_time(book) else book

    # === Fees ===

    async def _update_trading_fees(self):
        """Webull has no request for them."""

    def _highest_cost(self, order: InFlightOrder, amount: Decimal) -> Decimal:
        """A buy takes all the money while nobody knows the fee. An error in here would take every available balance away."""
        try:
            return super()._highest_cost(order, amount)
        except Exception:  # the settings have no error of their own for that
            return CONSTANTS.WEBULL_COST_WITHOUT_FEE

    # === Orders ===

    def _check_funds(self, order_id: str, hold: Tuple[str, Decimal], not_counted: AbstractSet[str] = frozenset()):
        if self._is_usd_missing and hold[0] == CONSTANTS.WEBULL_CURRENCY:
            raise OrderNotSentError("The last request for the USD balance of Webull lacked cash_balance or buying_power.")
        if self._spending_limit and hold[0] == CONSTANTS.WEBULL_CURRENCY:
            # Called before saving and again by the connection just before sending, with the fee in the hold.
            if not self._are_balances_good:
                raise OrderNotSentError("A complete Webull balance is needed before buying.")
            # During a refresh the last complete list plus newly booked fills still covers our orders.
            if not self._history_complete:
                raise OrderNotSentError("A complete Webull order history is needed before buying.")
        super()._check_funds(order_id, hold, not_counted)
        # The first check precedes the normal save. If the source changes while the order waits
        # for the placing budget, save the new source before the request leaves.
        if hold[0] != CONSTANTS.WEBULL_CURRENCY or self._usable_usd is None:
            return
        if self._usable_usd.linked == (order_id in self._linked_buys):
            return
        if self._usable_usd.linked:
            self._linked_buys.add(order_id)
        else:
            self._linked_buys.discard(order_id)
        if order_id in self._waiting_to_be_sent and not self._commit_tracking_states():
            raise OrderNotSentError("The change in funding for the Webull buy could not be saved.")

    def _pause_linked_buys(self):
        now = time.monotonic()
        if now >= self._linked_buys_paused_until:
            self.logger().warning(
                "Webull refused a buy with linked money. Check buying power and orders in the Webull app. "
                "Linked buys are paused for ten minutes.")
        self._linked_buys_paused_until = now + CONSTANTS.WEBULL_LINKED_BUY_PAUSE

    def _check_price(self, trading_pair: str):
        """The quote_time can be too long ago before the quote itself is too old. The order book shows no price then either."""
        super()._check_price(trading_pair)
        if has_old_quote_time(self._last_good_quote(trading_pair).book):
            raise OrderNotSentError(
                f"The quote_time of the last price of {trading_pair} is more than {CONSTANTS.WEBULL_QUOTE_MAX_AGE} seconds "
                f"away from the time of this computer.")

    def _check_before_sending(self, request: RESTRequest):
        """
        An order can have waited for its budget over a stop of the network. It does not leave then, also if the network runs
        again by now: whoever has stopped it does not expect an order from before.
        """
        stops = _STOPS_AT_PLACING.get()
        if stops is not None and (stops != self._stops or not self._is_account_confirmed):
            raise OrderNotSentError("The network of the connector has stopped before the order was sent.")
        super()._check_before_sending(request)

    def _price_and_amount_to_send(self, trading_pair: str, order_type: OrderType, price: Decimal,
                                  amount: Decimal) -> Tuple[Decimal, Decimal]:
        price, amount = super()._price_and_amount_to_send(trading_pair, order_type, price, amount)
        max_value = self._trading_rules[trading_pair].max_order_value
        if price * amount > max_value:
            raise OrderNotSentError(f"The value {price * amount} is higher than the maximum value {max_value} of an order.")
        return price, amount

    @staticmethod
    def _symbol(trading_pair: str) -> str:
        """The rules make the pair from it, see _base_token. So it is known here also for a coin without a rule."""
        return trading_pair.replace("-", "")

    def _pair_of(self, symbol: Any, trading_pair: str) -> str:
        """
        This pair if the symbol is exactly its own. Another pair only if the symbol is written as in the documentation, in
        capital letters and digits. The empty text for any other one, because it can be this pair, only written badly.
        """
        if symbol == self._symbol(trading_pair):
            return trading_pair
        ending = CONSTANTS.WEBULL_CURRENCY
        is_another = isinstance(symbol, str) and re.fullmatch(rf"[A-Z0-9]+{ending}", symbol)
        return combine_to_hb_trading_pair(symbol[:-len(ending)], ending) if is_another else ""

    def _usable_id(self, text: Any) -> str:
        """
        What is an id at all is decided in the base class. But an id of an order goes into events and into the log. So here it
        also has to have the form of the documented ones, which are letters and digits, and nothing in it that may not be
        there. Any other one becomes the empty text: no id.
        """
        is_usable = (
            polled_exchange_base._is_exchange_order_id(text) and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", text)
            and not self._auth.has_secret(text))
        return text if is_usable else ""

    async def _send_order(self, order: InFlightOrder) -> str:
        """
        A good answer is only the first check of Webull (docs/webull/trade-api_faq.md, question 10). The order is open with
        the id in it, and a later read says what has become of it. Here an answer counts after a stop too: the order is there.

        So a good answer with the client order id of this order shows that Webull has it, as the answer to a read does. That
        is noted first, because it is so also if its exchange order id cannot be used and the outcome is unknown: as long as
        this process runs, such an order never ends as a missing one. An answer without that id, or with another one, notes
        nothing.

        Nothing else is asked for in here, so the account has to be known already. And whether a sell leaves enough of its coin
        is settled before: the reserve is held like an open sell, see _holds_of_today. The base class compares the order with
        all holds before it saves it, and once more right before the request leaves.
        """
        if not self._is_account_confirmed:
            raise OrderNotSentError("The crypto account is not confirmed since the last start, so no order is sent.")
        data = {"account_id": self._account_id, "new_orders": [{
            "combo_type": "NORMAL",
            "client_order_id": order.client_order_id,
            "symbol": self._symbol(order.trading_pair),
            "instrument_type": "CRYPTO",
            "market": "US",
            "order_type": "LIMIT",
            "limit_price": _plain_text(order.price),
            "quantity": _plain_text(order.amount),
            "side": order.trade_type.name,
            "time_in_force": "GTC",
            "entrust_type": "QTY",
        }]}
        context = _STOPS_AT_PLACING.set(self._stops)  # see _check_before_sending
        try:
            answer = await self._api_post(path_url=CONSTANTS.PLACE_ORDER_PATH_URL, data=data, is_auth_required=True)
        except PolledAuthError:
            self._note_refused_account()  # the signer can refuse here, before there is an HTTP status
            raise
        except PolledRefusalError as error:
            if order.client_order_id in self._linked_buys and self._is_place_refusal(error):
                self._pause_linked_buys()
            raise
        finally:
            _STOPS_AT_PLACING.reset(context)
        if not isinstance(answer, dict) or answer.get("client_order_id", order.client_order_id) != order.client_order_id:
            raise PolledAnswerIncompleteError("The answer to the placing is not about this order.")
        if "client_order_id" in answer:  # any other one than the right one has raised
            self._note_shown(self._snapshot_of(order.trading_pair, answer), order.client_order_id)
        return self._usable_id(answer.get("order_id"))  # without one the base class takes the outcome for unknown

    def _is_place_refusal(self, error: Exception) -> bool:
        """
        HTTP 429 is one, because then no part of the request is carried out (docs/webull/rate-limits.md). HTTP 401 is none:
        nobody has seen yet that Webull looks at the signature before anything else.
        """
        return isinstance(error, PolledRefusalError) and (
            error.status == 429 or (error.status == 417 and error.code in CONSTANTS.WEBULL_PLACE_REFUSAL_CODES))

    async def _send_cancel(self, order: InFlightOrder) -> bool:
        """
        Always by the client order id, so an order of unknown outcome can be cancelled too. The account never changes for this
        connector. So the one from before a stop is good enough, and a cancel can leave without another request.

        False only for the documented answer that there is no such order. The documentation does not say what the cancel of an
        order that has ended is answered, so that is an error like any other one: the next pass shows the end.

        A good answer with a usable exchange order id is a sign that Webull has an order, like the answer to a read. The rule of
        the base class for such an answer decides which order that is. That one never ends as a missing one then. Nothing else
        follows. Without such an id the answer notes nothing: an order that never arrived could not end any more otherwise.
        """
        account_id = self._account_id or await self._get_account_id()
        data = {"account_id": account_id, "client_order_id": order.client_order_id}
        try:
            answer = await self._api_post(path_url=CONSTANTS.CANCEL_ORDER_PATH_URL, data=data, is_auth_required=True)
        except PolledAuthError:
            if not self._is_cancel_refused:  # a local signing error, without a refusal of the right to cancel
                self._note_refused_account()
            raise
        except PolledRefusalError as error:
            if self._is_order_not_found_during_status_update_error(error):
                return False
            raise
        answer = answer if isinstance(answer, dict) else {}
        order_id = answer.get("order_id")
        its_id, known_id = self._usable_id(order_id), self._usable_id(order.exchange_order_id)
        if its_id:
            self._note_shown(self._snapshot_of(order.trading_pair, answer), order.client_order_id)
        # The documentation calls neither of the two ids required. So one of them has to be that of this order, and the other
        # one not that of another order. An exchange order id alone says nothing as long as nobody knows the one of the order.
        # But whether another order has it, open or ended, is known all the same. That goes by the text as it came: an order
        # from before a restart keeps its id, also if that is not usable any more because a new key or token is in it.
        is_named = "client_order_id" in answer or (known_id != "" and its_id == known_id)
        is_another = answer.get("client_order_id", order.client_order_id) != order.client_order_id or (
            known_id != "" and its_id not in ("", known_id))
        owners = self._owners_of_ids.get(order_id, set()) if isinstance(order_id, str) else set()
        is_of_another = bool(owners - {order.client_order_id})
        if is_another or is_of_another or not is_named:
            raise PolledAnswerIncompleteError("The answer to the cancel is not about this order.")
        return True

    async def _ask_until_a_stop(self, question: Awaitable[None]):
        """
        For each question about orders, about one of them or about all. It waits until those before it are done, and can have
        many reads. So what counts for all of it is how often the network had stopped when it began to wait.
        """
        context = _STOPS_AT_QUESTION.set(self._stops)
        try:
            await question
        finally:
            _STOPS_AT_QUESTION.reset(context)

    async def _read_and_use(self, order: InFlightOrder):
        await self._ask_until_a_stop(super()._read_and_use(order))

    async def _reconcile_orders(self):
        """After a stop it ends without an error: cancel_all, which asks for this too, has to give its results all the same."""
        try:
            await self._ask_until_a_stop(super()._reconcile_orders())
        except ConnectionError:
            self._note_incomplete_pass()

    def _use_reports(self, reports: List[Tuple[Optional[str], PolledOrderSnapshot]]) -> bool:
        """After a stop also what has come before it is not used. No missing order ends then either: that would come next."""
        self._drop_after_a_stop(_STOPS_AT_QUESTION.get())
        return super()._use_reports(reports)

    async def _request_order_snapshot(self, order: InFlightOrder) -> Optional[PolledOrderSnapshot]:
        """Always by the client order id: Webull does not find an order by its own one."""
        self._drop_after_a_stop(_STOPS_AT_QUESTION.get())
        account_id = await self._get_account_id()
        try:
            last_purchase = self._last_purchase
            answer = await self._signed_get(
                CONSTANTS.ORDER_PATH_URL, account_id=account_id, client_order_id=order.client_order_id)
            snapshot = self._snapshot_of(order.trading_pair, answer)
            if self._spending_limit and order.trade_type is TradeType.SELL and snapshot.state is not None:
                # A recognized state requires exactly one documented row. Keep the evidence with
                # this answer until the pass checks its identity, side, quantities and state.
                placed = _seconds(answer["orders"][0]["place_time_at"])
                self._sale_lookups[order.client_order_id] = _SaleLookup(snapshot, placed, last_purchase)
            return snapshot
        except PolledRefusalError as error:
            if self._is_order_not_found_during_status_update_error(error):
                return None
            raise

    async def _request_open_orders(self, trading_pair: str) -> List[Tuple[List[PolledOrderSnapshot], Optional[int]]]:
        """
        The list has the open orders of all pairs, and Webull says neither how many there are nor how many are on a page. The
        base class gives all pages together as long as one poll interval, and each page after the first one waits for the
        budget. So a list with more pages than fit into that is an error, never a part of it. So is one with a page without
        orders before the last page: its orders can be missing. Of the last page nothing would tell that.
        """
        if not re.fullmatch(rf"[^\s-]+-{CONSTANTS.WEBULL_CURRENCY}", trading_pair):
            raise PolledAnswerIncompleteError(f"Webull has only pairs with {CONSTANTS.WEBULL_CURRENCY}.")
        try:
            account_id = await self._get_account_id()
            pages = await self._read_pages(CONSTANTS.OPEN_ORDERS_PATH_URL, account_id=account_id)
        except PolledAnswerIncompleteError:
            raise
        except Exception as error:
            raise PolledAnswerIncompleteError(
                f"A request for the open orders has failed: {polled_exchange_base._safe_text(error)}") from None
        if not all(pages[:-1]):
            raise PolledAnswerIncompleteError("A page of the open orders of Webull before the last one is empty.")
        return [([order for group in page for order in self._orders_in(group, trading_pair)], None) for page in pages]

    def _orders_in(self, group: Dict[str, Any], trading_pair: str) -> List[PolledOrderSnapshot]:
        """
        Of one entry in the list of the open orders. An order that was placed alone is the only one in it. An entry without any
        would be an order that is open and that nobody sees, so it is an error.
        """
        rows = _rows_in(group, "orders")
        if not rows:
            raise PolledAnswerIncompleteError("An entry in the open orders of Webull has no order.")
        if len(rows) > 1:  # an id next to them says nothing about one of them
            group = {name: value for name, value in group.items() if name not in ("client_order_id", "order_id")}
        return [self._snapshot_of(trading_pair, {**group, "orders": [row]}) for row in rows]

    def _snapshot_of(self, trading_pair: str, answer: Any) -> PolledOrderSnapshot:
        """
        The base class uses it if it fits the order by its ids, its symbol and its side. One without the documented shape has no
        state, so it changes nothing. But it names the order that Webull has shown: an error would hide that, and the order could
        end later as one that Webull never had. The price is the average of all fills. Without a fill it can be missing.
        """
        answer = answer if isinstance(answer, dict) else {}
        listed = answer.get("orders") if isinstance(answer.get("orders"), list) else []
        rows = [row for row in listed if isinstance(row, dict) and row.keys() & {"client_order_id", "order_id"}]
        if not rows and not answer.get("client_order_id") and not answer.get("order_id"):
            raise PolledAnswerIncompleteError("The answer of Webull has no id of an order, so it shows none.")
        named = {self._usable_id(each.get("client_order_id")) for each in (answer, *rows)} - {""}
        client_order_id, row = named.pop() if len(named) == 1 else "", rows[0] if len(listed) == len(rows) == 1 else {}
        is_as_documented = (
            isinstance(answer.get("combo_type"), str)
            and all(isinstance(row.get(name), str) for name in CONSTANTS.WEBULL_REQUIRED_ORDER_FIELDS)
            and answer.get("client_order_id", client_order_id) == row["client_order_id"])
        filled = _number_or_nan(row, "filled_quantity")
        price = None if row.get("filled_price") is None else _number_or_nan(row, "filled_price")
        if (is_as_documented and row["status"] == "FILLED" and "filled_quantity" not in row
                and price is not None and price.is_finite() and price > 0):
            # The base can book a smaller total as a partial fill. Never infer even that much from a different quantity.
            order = self.in_flight_orders.get(client_order_id)
            total = _number_or_nan(row, "total_quantity")
            if order is not None and total == order.amount:
                filled = total
        return PolledOrderSnapshot(
            client_order_id=client_order_id,
            exchange_order_id=self._usable_id(row.get("order_id", answer.get("order_id"))),
            trading_pair=self._pair_of(row.get("symbol"), trading_pair),
            is_buy={"BUY": True, "SELL": False}.get(str(row.get("side"))),
            state=CONSTANTS.ORDER_STATE.get(row["status"]) if is_as_documented else None,
            cumulative_base=filled,
            cumulative_quote=None if price is None else _rounded(_EXACT.multiply(filled, price)),
            average_price=None if price is None else _rounded(price),
            cumulative_fee=_reported_fee(row),
            fee_token=CONSTANTS.WEBULL_CURRENCY,
            update_time=_seconds(row.get("filled_time_at")))

    def _is_order_not_found_during_status_update_error(self, status_update_exception: Exception) -> bool:
        return (
            isinstance(status_update_exception, PolledRefusalError)
            and status_update_exception.status == 417
            and status_update_exception.code == CONSTANTS.WEBULL_NOT_FOUND_CODE
            and status_update_exception.message == CONSTANTS.WEBULL_NOT_FOUND_MESSAGE)
