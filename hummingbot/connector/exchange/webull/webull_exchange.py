import asyncio
import json
import math
import re
import time
from contextvars import ContextVar
from dataclasses import replace
from datetime import datetime
from decimal import ROUND_CEILING, Context, Decimal, InvalidOperation
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

from bidict import bidict

from hummingbot.connector.constants import s_decimal_0, s_decimal_NaN
from hummingbot.connector.exchange.webull import webull_constants as CONSTANTS, webull_web_utils
from hummingbot.connector.exchange.webull.webull_api_order_book_data_source import (
    WebullAPIOrderBookDataSource,
    has_old_quote_time,
    refuse_depth,
)
from hummingbot.connector.exchange.webull.webull_auth import WebullAuth
from hummingbot.connector.trading_rule import TradingRule
from hummingbot.connector.utilities.polled_exchange import polled_constants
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
from hummingbot.core.data_type.in_flight_order import InFlightOrder, TradeUpdate
from hummingbot.core.data_type.order_book_tracker_data_source import OrderBookTrackerDataSource
from hummingbot.core.data_type.trade_fee import AddedToCostTradeFee, TradeFeeBase
from hummingbot.core.network_iterator import NetworkStatus
from hummingbot.core.web_assistant.auth import AuthBase
from hummingbot.core.web_assistant.connections.data_types import RESTRequest, RESTResponse
from hummingbot.core.web_assistant.rest_post_processors import RESTPostProcessorBase
from hummingbot.core.web_assistant.web_assistants_factory import WebAssistantsFactory

# Decimal counts with 28 digits otherwise. An amount and a price of Webull can have more than that together.
_EXACT = Context(prec=60)
_LAST_DECIMAL_PLACE = Decimal("1E-18")  # the base class uses no report about an order that has more of them

# How often the network had stopped when the order was placed that this task sends. None in every other task.
_STOPS_AT_PLACING: ContextVar[Optional[int]] = ContextVar("stops_at_placing", default=None)


def _rows(rows: Any) -> List[Dict[str, Any]]:
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise PolledAnswerIncompleteError("The answer of Webull does not have the list that it has to have.")
    return rows


def _rows_in(answer: Any, name: str) -> List[Dict[str, Any]]:
    return _rows(answer.get(name) if isinstance(answer, dict) else None)


def _number(row: Dict[str, Any], name: str) -> Decimal:
    """The numbers come as texts. One with decimals that is none was rounded by the web layer before, so it is not taken."""
    value = row.get(name)
    if isinstance(value, (str, int)) and not isinstance(value, bool):
        try:
            number = Decimal(value)
        except InvalidOperation:
            number = s_decimal_NaN
        if number.is_finite():
            return number
    raise PolledAnswerIncompleteError(f"The field {name} in the answer of Webull is missing or is not a number.")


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
    The commission and all fees that Webull calls actual, for everything that has filled. None if one of them is there without
    such a number, or if all of them together are not above zero: that is no fee that anybody knows, and never one of zero.

    Rounded like the value of the fills. Otherwise a small fee with many digits would keep the fill from ever being booked.
    """
    commission, fees = row.get("commission"), row.get("fees")
    try:
        parts = [_number(part, "actual_commission") for part in _rows([] if commission is None else [commission])]
        parts += [_number(part, "actual_value") for part in _rows([] if fees is None else fees)]
    except PolledAnswerIncompleteError:
        return None  # only the fee is missing. The amounts and the state in the same answer count all the same
    total = _rounded(sum(parts, s_decimal_0))
    return total if total > 0 else None


class OrderAnswersWithoutDoubles(RESTPostProcessorBase):
    """
    Of two fields with the same name the last one would count, and nobody would see the other one: an answer that calls an
    order SUBMITTED and FAILED would end it. So a good answer about an order that has one twice is not used at all.
    """

    async def post_process(self, response: RESTResponse) -> RESTResponse:
        if urlsplit(response.url).path in (CONSTANTS.PLACE_ORDER_PATH_URL, CONSTANTS.ORDER_PATH_URL):
            try:
                json.loads(await response.text(), object_pairs_hook=webull_web_utils._fields_that_come_once)
            except ValueError:
                raise PolledAnswerIncompleteError(
                    "An answer of Webull about an order cannot be read, or has a field twice.") from None
        return response


class WebullTradingRule(TradingRule):
    """The base class has no place for the largest value of an order."""

    def __init__(self, trading_pair: str, max_order_value: Decimal, **kwargs):
        super().__init__(trading_pair, **kwargs)
        self.max_order_value = max_order_value


class WebullExchange(PolledExchangeBase):
    """
    Crypto on the spot market of Webull. It reads the account, the trading rules, the balances and the prices, places limit
    orders and looks them up. It has no request that cancels one yet.
    """

    ORDER_POLL_INTERVAL = 5.0
    ORDER_BOOK_IS_BEST_PRICES_ONLY = True
    MARKET_DATA_NEEDS_KEYS = True
    ONLY_NOT_FOUND_LOSES_AN_ORDER = True
    RECOGNIZES_NOT_FOUND_ORDERS = True
    # The highest total of the fees that Webull has said of an open order is saved with the order, under this key.
    _FEE_TOTAL_STATE_KEY = "webull_fee_total"

    web_utils = webull_web_utils

    get_vwap_for_volume = refuse_depth
    get_price_for_volume = refuse_depth
    get_price_for_quote_volume = refuse_depth
    get_quote_volume_for_base_amount = refuse_depth
    get_volume_for_price = refuse_depth
    get_quote_volume_for_price = refuse_depth

    def __init__(self,
                 webull_app_key: str,
                 webull_app_secret: str,
                 webull_access_token: Optional[str] = None,
                 balance_asset_limit: Optional[Dict[str, Dict[str, Decimal]]] = None,
                 rate_limits_share_pct: Decimal = Decimal("100"),
                 trading_pairs: Optional[List[str]] = None,
                 trading_required: bool = True):
        self._app_key = webull_app_key
        self._app_secret = webull_app_secret
        self._access_token = webull_access_token
        self._trading_pairs = trading_pairs or []
        self._trading_required = trading_required
        self._account_id: Optional[str] = None  # in memory only, and in no text
        self._is_account_confirmed = False  # since the last start, or right before it
        self._account_checked_at = -math.inf  # when the network check confirmed it, by time.monotonic()
        self._stops = 0  # of the network. Each start begins with one too. See _drop_after_a_stop
        self._price_lock = asyncio.Lock()  # one request for prices at a time, see _update_quotes
        self._price_answers = asyncio.Event()  # set for a moment at the end of each of them, for those who wait
        self._balances_turn, self._symbols_turn = asyncio.Lock(), asyncio.Lock()  # see _update_balances
        self._filled_in_balances: Dict[str, Decimal] = {}  # what the last balances know of each sell: see _request_balances
        self._filled_before_request: Dict[str, Decimal] = {}  # the same for the last request, whatever comes of it
        self._fee_totals: Dict[str, Decimal] = {}  # the highest one that Webull has said of each open order: see _new_fill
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
    def is_cancel_request_in_exchange_synchronous(self) -> bool:
        return True

    @property
    def is_trading_required(self) -> bool:
        return self._trading_required

    @property
    def status_dict(self) -> Dict[str, bool]:
        status = super().status_dict
        status["account_balance"] = status["account_balance"] and self._is_account_confirmed
        return status

    def supported_order_types(self) -> List[OrderType]:
        return [OrderType.LIMIT]

    def _create_web_assistants_factory(self) -> WebAssistantsFactory:
        factory = webull_web_utils.build_api_factory(self._throttler, self._auth, self._refuse_credentials)
        factory._rest_post_processors.append(OrderAnswersWithoutDoubles())  # after the one that raises for each error
        return factory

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
        await super().stop_network()

    # === Requests ===

    @staticmethod
    def _refuse_credentials():
        """For each HTTP 401, whatever was asked for: the documentation gives it for nothing else."""
        raise PolledAuthError(CONSTANTS.WEBULL_REFUSED_CREDENTIALS_MESSAGE)

    def _drop_after_a_stop(self, stops: int):
        """
        The one place where the result of a read is dropped, also a refusal: what was asked for before a stop counts for nobody
        after it. The base class ends its own reads at a stop. One of somebody else goes on, also if it waits for its budget.
        """
        if stops != self._stops:
            raise ConnectionError("The network of the connector has stopped since this was asked for.")

    async def _signed_get(self, path_url: str, **params: str) -> Any:
        """Every read goes through here. The base class ends a refusal with the next good balances, and only so."""
        stops = self._stops
        try:
            answer = await self._api_get(path_url=path_url, params=params, is_auth_required=True)
        except PolledAuthError:
            self._drop_after_a_stop(stops)
            self._note_refused_account()
            raise
        self._drop_after_a_stop(stops)
        return answer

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
        """The network check has confirmed it already, unless nobody has made one right before the start."""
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
        """
        Asks for all pages. If one is missing it raises, so the rules from before stay. By the documentation only an answer
        without the key is the last page. A key that is there and says nothing, also a null, can be a mistake in the middle.
        """
        rows: List[Dict[str, Any]] = []
        params, keys = {"category": CONSTANTS.WEBULL_CATEGORY}, set()
        while True:
            answer = await self._signed_get(self.trading_rules_request_path, **params)
            rows += _rows_in(answer, "data")
            if "pagination_key" not in answer:
                return self._rules_by_symbol(rows)
            key = answer["pagination_key"]
            if not isinstance(key, str) or not key or key in keys:
                raise PolledAnswerIncompleteError(
                    "The pagination_key in the instruments of Webull is no text, is empty or came before.")
            keys.add(key)
            params["pagination_key"] = key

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
        cash, frozen, buying_power = (
            _number(currencies[0], name) for name in ("cash_balance", "frozen_amount", "buying_power"))
        if frozen < 0:  # it would add to the cash that is there
            raise PolledAnswerIncompleteError("The frozen_amount in the balances of Webull is below zero.")
        balances = {CONSTANTS.WEBULL_CURRENCY: (cash, min(cash - frozen, buying_power))}
        for row in positions:
            # Of a coin without its type or its name an amount would be missing in the balances, and nobody would notice.
            if row.get("instrument_type") in CONSTANTS.WEBULL_OTHER_POSITION_TYPES:
                continue
            token = _base_token(row)
            if row.get("instrument_type") != CONSTANTS.WEBULL_POSITION_TYPE or not token or token in balances:
                raise PolledAnswerIncompleteError(
                    "A position of Webull has no known type or no name of a coin, or its coin comes twice.")
            quantity = _number(row, "quantity")
            balances[token] = quantity, quantity
        return balances

    async def _read_balances(self) -> Dict[str, Tuple[Decimal, Decimal]]:
        balances = await super()._read_balances()
        self._filled_in_balances = self._filled_before_request  # in the step in which the base class takes the balances
        return balances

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
        for token, quantity in self._available_on_exchange.items():
            if token != CONSTANTS.WEBULL_CURRENCY:
                holds[f"reserve of {token}"] = token, self._reserve(token, quantity)
        return holds

    def _reserve(self, token: str, quantity: Decimal) -> Decimal:
        """All of the coin if nobody can say how much it is, because there is no trading rule or no good price now."""
        trading_pair = combine_to_hb_trading_pair(token, CONSTANTS.WEBULL_CURRENCY)
        rule, quote = self._trading_rules.get(trading_pair), self._orderbook_ds.quote_to_show(trading_pair)
        if rule is None or quote is None:
            return quantity
        best_bid, step = quote.book.bids[0][0], rule.min_base_amount_increment
        reserve = (CONSTANTS.WEBULL_MIN_REMAINING_USD + CONSTANTS.WEBULL_RESIDUAL_MARGIN) / best_bid
        return (reserve / step).to_integral_value(rounding=ROUND_CEILING) * step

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

    def _get_fee(self, base_currency: str, quote_currency: str, order_type: OrderType, order_side: TradeType,
                 amount: Decimal, price: Decimal = s_decimal_NaN, is_maker: Optional[bool] = None) -> TradeFeeBase:
        """
        An estimate, because Webull publishes no figure. It comes from the settings of the exchange, which the last phase
        adds. Until then this raises: a fee that is not known is not zero.
        """
        return AddedToCostTradeFee(percent=self.estimate_fee_pct(bool(is_maker)))

    def _highest_cost(self, order: InFlightOrder, amount: Decimal) -> Decimal:
        """A buy takes all the money while nobody knows the fee. An error in here would take every available balance away."""
        try:
            return super()._highest_cost(order, amount)
        except Exception:  # the settings have no error of their own for that
            return CONSTANTS.WEBULL_COST_WITHOUT_FEE

    def _new_fill(self, order: InFlightOrder, snapshot: PolledOrderSnapshot, kept: Any) -> Optional[TradeUpdate]:
        """
        This looks at each report about an open order, also at one without a new fill. A fill costs something. So if the
        total of the fees is not higher than Webull has said before, this fill is not in it yet, and gets the estimate. If
        it is higher, the fee of the fill is what the total has more than what is booked. That is below zero if an estimate
        before was too high by more than that: then the fees of the order are what Webull says again.

        What Webull has said is noted apart from what is booked, which has the estimates in it too. Only a report that is
        used may change it. The last thing for which the base class can refuse one is its exchange order id, right after
        this. So the id is entered here already, and only then the total is noted.

        The base class says so in the log for an estimate only.
        """
        order_id = order.client_order_id
        has_risen = snapshot.names_fee and snapshot.cumulative_fee > self._fee_totals.get(order_id, s_decimal_0)
        fill = super()._new_fill(order, snapshot if has_risen else replace(snapshot, cumulative_fee=None), kept)
        self._enter_exchange_order_id(order_id, snapshot.exchange_order_id)
        if has_risen:
            self._fee_totals[order_id] = snapshot.cumulative_fee
            if fill is None:
                self._commit_tracking_states()  # with a fill the recorder saves the order when it hears of the fill
        if fill is not None and fill.source_channel == self._FILL_SOURCE:
            self.logger().info(f"Fill {fill.trade_id} has the fee that Webull reports.")
        return fill

    def _note_end(self, order: InFlightOrder):
        super()._note_end(order)
        self._fee_totals.pop(order.client_order_id, None)

    def _to_save(self, order_id: str, order: Dict[str, Any], *args, **kwargs) -> Dict[str, Any]:
        """With what Webull has said of its fees. The fingerprint covers that too."""
        if order_id in self._fee_totals:
            order = {**order, self._FEE_TOTAL_STATE_KEY: str(self._fee_totals[order_id])}
        return super()._to_save(order_id, order, *args, **kwargs)

    def _bring_back(self, order_id: str, saved_order: Any) -> bool:
        """The fingerprint of a sound order matches. So the text of the total is the one that was written here."""
        is_sound = super()._bring_back(order_id, saved_order)
        if is_sound and order_id in self._order_tracker.active_orders and self._FEE_TOTAL_STATE_KEY in saved_order:
            self._fee_totals[order_id] = Decimal(saved_order[self._FEE_TOTAL_STATE_KEY])
        return is_sound

    # === Orders. Cancelling is a later phase ===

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
    def _symbol(order: InFlightOrder) -> str:
        """The rules make the pair from it, see _base_token. So it is known here also for a coin without a rule."""
        return f"{order.base_asset}{order.quote_asset}"

    def _order_id(self, answer: Dict[str, Any]) -> str:
        """
        The one that Webull has given the order. It goes into events and into the log. So it has to have the form of the
        documented ones, which are letters and digits, and nothing in it that may not be there. Nor may it be the text that
        stands for an unknown one. The error does not name it.
        """
        order_id = answer.get("order_id")
        if (not isinstance(order_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", order_id)
                or order_id == polled_constants.UNKNOWN_EXCHANGE_ORDER_ID or self._auth.has_secret(order_id)):
            raise PolledAnswerIncompleteError("The answer of Webull has no order_id that can be used.")
        return order_id

    async def _send_order(self, order: InFlightOrder) -> str:
        """
        A good answer is only the first check of Webull (docs/webull/trade-api_faq.md, question 10). The order is open with
        the id in it, and a later read says what has become of it. Here an answer counts after a stop too: the order is there.

        Nothing else is asked for in here, so the account has to be known already. And whether a sell leaves enough of its coin
        is settled before: the reserve is held like an open sell, see _holds_of_today. The base class compares the order with
        all holds before it saves it, and once more right before the request leaves.
        """
        if not self._is_account_confirmed:
            raise OrderNotSentError("The crypto account is not confirmed since the last start, so no order is sent.")
        data = {"account_id": self._account_id, "new_orders": [{
            "combo_type": "NORMAL",
            "client_order_id": order.client_order_id,
            "symbol": self._symbol(order),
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
            self._note_refused_account()  # the base class does that for a read only
            raise
        finally:
            _STOPS_AT_PLACING.reset(context)
        if not isinstance(answer, dict) or answer.get("client_order_id", order.client_order_id) != order.client_order_id:
            raise PolledAnswerIncompleteError("The answer to the placing is not about this order.")
        return self._order_id(answer)

    def _is_place_refusal(self, error: Exception) -> bool:
        """
        HTTP 429 is one, because then no part of the request is carried out (docs/webull/rate-limits.md). HTTP 401 is none:
        nobody has seen yet that Webull looks at the signature before anything else.
        """
        return isinstance(error, PolledRefusalError) and (
            error.status == 429 or (error.status == 417 and error.code in CONSTANTS.WEBULL_PLACE_REFUSAL_CODES))

    async def _request_order_snapshot(self, order: InFlightOrder) -> Optional[PolledOrderSnapshot]:
        """Always by the client order id: Webull does not find an order by its own one."""
        account_id = await self._get_account_id()
        try:
            answer = await self._signed_get(
                CONSTANTS.ORDER_PATH_URL, account_id=account_id, client_order_id=order.client_order_id)
        except PolledRefusalError as error:
            if self._is_order_not_found_during_status_update_error(error):
                return None
            raise
        rows = _rows_in(answer, "orders")
        if len(rows) != 1:
            raise PolledAnswerIncompleteError(f"The answer about one order has {len(rows)} of them.")
        if (answer.get("client_order_id", order.client_order_id) != order.client_order_id
                or answer.get("combo_type") != "NORMAL"):
            raise PolledAnswerIncompleteError("The answer is not about this order, or not about a single one.")
        return self._snapshot_of(order, rows[0])

    def _snapshot_of(self, order: InFlightOrder, row: Dict[str, Any]) -> PolledOrderSnapshot:
        """
        Webull says the average price of all fills, and not their value. Without a fill it can be missing. If it is missing
        with one, or if anything else in here does not fit the order, the base class uses nothing of the answer.

        What it has no place for is compared here with what _send_order has sent: without a fill nothing else would show that
        the answer is about another order. So is the client order id, which the base class would name in the log as it came.
        Of these fields only the instrument_type can be missing by the documentation. The limit_price is not compared: it can
        be changed on Webull (docs/webull/trade-api_faq.md, question 15), and the fills of the order count all the same.
        """
        if row.get("client_order_id") != order.client_order_id or _number(row, "total_quantity") != order.amount:
            raise PolledAnswerIncompleteError("The answer has another client order id or another amount than the order.")
        kind = row.get("order_type"), row.get("time_in_force"), row.get("entrust_type")
        if row.get("instrument_type") not in (None, "CRYPTO") or kind != ("LIMIT", "GTC", "QTY"):
            raise PolledAnswerIncompleteError("The answer has another type of instrument or of order than the order.")
        filled = _number(row, "filled_quantity")
        price = None if row.get("filled_price") is None else _number(row, "filled_price")
        return PolledOrderSnapshot(
            client_order_id=order.client_order_id,
            exchange_order_id=self._order_id(row),
            trading_pair=order.trading_pair if row.get("symbol") == self._symbol(order) else "",
            is_buy={"BUY": True, "SELL": False}.get(str(row.get("side"))),
            state=CONSTANTS.ORDER_STATE.get(str(row.get("status"))),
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

    def _is_order_not_found_during_cancelation_error(self, cancelation_exception: Exception) -> bool:
        return False  # such an answer to a cancel says nothing about the end of the order

    async def _place_cancel(self, order_id: str, tracked_order: InFlightOrder):
        raise NotImplementedError("This connector cannot cancel orders yet.")
