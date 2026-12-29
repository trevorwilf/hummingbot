import asyncio
import math
import time
from decimal import ROUND_CEILING, Decimal, InvalidOperation
from typing import Any, Awaitable, Dict, List, Optional, Tuple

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
    PolledAnswerIncompleteError,
    PolledAuthError,
    PolledRefusalError,
)
from hummingbot.connector.utilities.polled_exchange.polled_exchange_base import PolledExchangeBase
from hummingbot.connector.utilities.polled_exchange.polled_order_book_data_source import PolledBook
from hummingbot.connector.utils import combine_to_hb_trading_pair
from hummingbot.core.api_throttler.data_types import RateLimit
from hummingbot.core.data_type.common import OrderType, TradeType
from hummingbot.core.data_type.in_flight_order import InFlightOrder
from hummingbot.core.data_type.order_book_tracker_data_source import OrderBookTrackerDataSource
from hummingbot.core.data_type.trade_fee import AddedToCostTradeFee, TradeFeeBase
from hummingbot.core.network_iterator import NetworkStatus
from hummingbot.core.web_assistant.auth import AuthBase
from hummingbot.core.web_assistant.web_assistants_factory import WebAssistantsFactory


def _rows(rows: Any) -> List[Dict[str, Any]]:
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise PolledAnswerIncompleteError("The answer of Webull does not have the list that it has to have.")
    return rows


def _rows_in(answer: Any, name: str) -> List[Dict[str, Any]]:
    return _rows(answer.get(name) if isinstance(answer, dict) else None)


def _number(row: Dict[str, Any], name: str) -> Decimal:
    """
    The documentation shows each number as a text. One with decimals that is no text has been rounded by the web layer
    before it gets here, so it is not taken.
    """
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


class WebullTradingRule(TradingRule):
    """The base class has no place for the largest value of an order."""

    def __init__(self, trading_pair: str, max_order_value: Decimal, **kwargs):
        super().__init__(trading_pair, **kwargs)
        self.max_order_value = max_order_value


class _PriceLookup:
    """Up to 20 pairs whose prices somebody waits for, and how that ended: see WebullExchange._wait_for_prices."""

    def __init__(self, pairs: List[str]):
        self.pairs = pairs
        self.over = asyncio.get_running_loop().create_future()  # its result is the error, None if there was none

    def end(self, error: Optional[BaseException]):
        if not self.over.done():
            self.over.set_result(error)


class WebullExchange(PolledExchangeBase):
    """
    Crypto on the spot market of Webull. This phase reads the account, the trading rules, the balances and the prices. It
    has no request that places, looks up or cancels an order.
    """

    ORDER_POLL_INTERVAL = 5.0
    ORDER_BOOK_IS_BEST_PRICES_ONLY = True
    MARKET_DATA_NEEDS_KEYS = True
    ONLY_NOT_FOUND_LOSES_AN_ORDER = True
    RECOGNIZES_NOT_FOUND_ORDERS = True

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
        self._account_checked_at: Optional[float] = None  # when the network check confirmed it, by time.monotonic()
        self._refusals = 0  # of the credentials, counted without trading only: see _refuse_credentials
        self._refusals_over = 0  # how many of them there were when the last good prices or rules were asked for
        # What the next stop of the network ends, and whether it goes on if that is the first start: see _read_until_a_stop.
        self._reads: Dict[asyncio.Task, bool] = {}
        self._has_balances_of_this_start = False  # whether they could be read since the last stop. Each start begins with one
        self._filled_in_balances: Dict[str, Decimal] = {}  # what the last balances know of each open sell: see _read_balances
        self._is_starting = False
        self._price_lookups: List[_PriceLookup] = []  # of all who wait for prices now, and of nobody else
        self._asking_for_prices: Optional[asyncio.Task] = None  # the request that is under way, or was last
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
        is_account_good = self._is_account_confirmed and self._refusals == self._refusals_over
        status["account_balance"] = status["account_balance"] and is_account_good
        return status

    def _is_user_stream_initialized(self) -> bool:
        """The balances from before the last start do not count here: they can be wrong by now."""
        has_balances = self._has_balances_of_this_start or not self.is_trading_required
        return has_balances and super()._is_user_stream_initialized()

    def supported_order_types(self) -> List[OrderType]:
        return [OrderType.LIMIT]

    def _create_web_assistants_factory(self) -> WebAssistantsFactory:
        return webull_web_utils.build_api_factory(self._throttler, self._auth, self._refuse_credentials)

    def _create_order_book_data_source(self) -> OrderBookTrackerDataSource:
        return WebullAPIOrderBookDataSource(trading_pairs=self._trading_pairs, connector=self)

    # === Start and stop ===

    async def start_network(self):
        """
        Each start needs the list of the accounts anew. Only the one that the network check has read right before is good
        enough, and for one start: the budget has no second request then. Any other one from before does not count.
        """
        checked_at, self._account_checked_at = self._account_checked_at, None
        is_just_checked = checked_at is not None and time.monotonic() - checked_at < self.check_network_interval
        self._is_starting = True
        try:
            await super().start_network()  # it begins with a stop
        finally:
            self._is_starting = False
        self._is_account_confirmed = is_just_checked

    async def stop_network(self):
        """
        The next start has to read the account and the balances again: the ones from before can be wrong by then. So whoever
        still reads one of them gets an error: see _read_until_a_stop.

        Whoever still waits for prices, or for the symbols that they need, gets one too, and nothing more is sent for them:
        see _wait_for_prices. That is so without a start before too, because both can be asked for without one. Only the stop
        that a start begins with does not end these, if the network was not running.
        """
        is_first_start = self._is_starting and not self._has_tracker_started
        if not is_first_start:
            for lookup in self._price_lookups:
                lookup.end(ConnectionError("The network of the connector has stopped."))
            if self._asking_for_prices is not None:
                self._asking_for_prices.cancel()  # maybe it has not been sent yet, because it waits for the budget
        for task, goes_on_at_first_start in list(self._reads.items()):
            if not (is_first_start and goes_on_at_first_start):
                del self._reads[task]
                task.cancel()
        await super().stop_network()
        self._is_account_confirmed, self._account_checked_at = False, None
        self._has_balances_of_this_start = False
        self._balances_asked_at = -math.inf  # maybe that request was ended here. Who asks next does not wait for the interval

    async def _read_until_a_stop(self, reading: Awaitable[Any], goes_on_at_first_start: bool = False) -> Any:
        """
        For all but the prices. The next stop of the network ends this, also the one that each start begins with. What has not
        been sent by then never is, also if it only waits for the budget, or for another one who asks for the same. An answer
        that was asked for before counts for nobody: it can be wrong by the next start, and can come after it.

        :param goes_on_at_first_start: that stop does not end it, if the network was not running
        """
        task = asyncio.ensure_future(reading)
        self._reads[task] = goes_on_at_first_start
        try:
            await asyncio.wait({task})
            if task not in self._reads:
                raise ConnectionError("The network of the connector has stopped.")
            return task.result()
        finally:
            self._reads.pop(task, None)
            task.cancel()  # changes nothing if it is over. If it is not, the one who waits here gives up

    # === Requests ===

    def _refuse_credentials(self):
        """
        For each HTTP 401, whatever was asked for: the documentation gives it for nothing else. The base class ends the refusal
        with the next good balances. Without trading nobody asks for them, so there good prices or good rules end it.
        """
        if self.is_trading_required:
            self._note_refused_account()
        else:
            self._refusals += 1
        raise PolledAuthError(CONSTANTS.WEBULL_REFUSED_CREDENTIALS_MESSAGE)

    def _note_good_credentials(self, refusals: int):
        """:param refusals: how many there were when the good answer was asked for. It says nothing about a later one"""
        self._refusals_over = max(self._refusals_over, refusals)

    async def _signed_get(self, path_url: str, **params: str) -> Any:
        return await self._api_get(path_url=path_url, params=params, is_auth_required=True)

    # === The account ===

    async def _make_network_check_request(self):
        """
        Without exactly one crypto account the network does not start. check_network drops the error, so the log says here
        why, once for each reason.

        While the network runs, the list does not matter: a stop would only end the polls for the account in use.
        """
        is_running = self.network_status is NetworkStatus.CONNECTED
        try:
            accounts = await self._read_until_a_stop(self._signed_get(self.check_network_request_path))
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
            self._confirm_account(await self._read_until_a_stop(self._signed_get(self.check_network_request_path)))
        return self._account_id

    def _confirm_account(self, accounts: Any):
        """
        Raises if the list does not have exactly one crypto account, or if that is not the one from before. The account that
        was found first stays the one of this connector: its orders are there.
        """
        self._is_account_confirmed, self._account_checked_at = False, None
        account_id = self._only_crypto_account(accounts)
        if self._account_id not in (None, account_id):
            raise PolledAnswerIncompleteError(
                "Webull lists another crypto account than the one that this connector has worked with since it was made.")
        self._account_id, self._is_account_confirmed = account_id, True

    @staticmethod
    def _only_crypto_account(accounts: Any) -> str:
        ids = [row.get("account_id") for row in _rows(accounts)
               if row.get("account_class") == CONSTANTS.WEBULL_ACCOUNT_CLASS]
        if len(ids) != 1:
            raise PolledAnswerIncompleteError(
                f"The app key has to give access to exactly one crypto account, and Webull lists {len(ids)}.")
        if not isinstance(ids[0], str) or not ids[0]:
            raise PolledAnswerIncompleteError("The crypto account in the answer of Webull has no account_id.")
        return ids[0]

    # === Trading rules ===

    async def _update_trading_rules(self):
        """
        The account comes first at each start. Without trading nobody asks for the balances, and the market data provider
        starts a connector without a network check. So it is read here if nobody has confirmed it yet.
        """
        await self._get_account_id()
        await self._read_until_a_stop(super()._update_trading_rules())

    async def _make_trading_rules_request(self) -> Dict[str, WebullTradingRule]:
        """
        Asks for all pages, and gives the trading rule of each symbol that can be traded. If a page is missing it raises, so
        the rules from before stay. By the documentation only an answer without the key is the last page. A key that is
        there and says nothing, also a null, can be a mistake in the middle of the list.
        """
        rows: List[Dict[str, Any]] = []
        params = {"category": CONSTANTS.WEBULL_CATEGORY}
        keys, refusals = set(), self._refusals
        while True:
            answer = await self._signed_get(self.trading_rules_request_path, **params)
            rows += _rows_in(answer, "data")
            if "pagination_key" not in answer:
                rules = self._rules_by_symbol(rows)
                if rules:
                    self._note_good_credentials(refusals)
                return rules
            key = answer["pagination_key"]
            if not isinstance(key, str) or not key or key in keys:
                raise PolledAnswerIncompleteError(
                    "The pagination_key in the instruments of Webull is no text, is empty or came before.")
            keys.add(key)
            params["pagination_key"] = key

    async def _make_trading_pairs_request(self) -> Dict[str, WebullTradingRule]:
        return await self._make_trading_rules_request()

    async def _format_trading_rules(self, exchange_info_dict: Dict[str, WebullTradingRule]) -> List[TradingRule]:
        return list(exchange_info_dict.values())

    async def trading_pair_symbol_map(self):
        """The prices need the symbols. So like a request for prices this goes on at the first start of the network."""
        symbols = super().trading_pair_symbol_map()
        if self.trading_pair_symbol_map_ready():
            return await symbols
        return await self._read_until_a_stop(symbols, goes_on_at_first_start=True)

    async def _initialize_trading_pair_symbol_map(self):
        """
        For whoever needs the symbols before the rules were read. The base class only logs an error and goes on without them.
        But refused credentials are the same for all requests. So that error goes on to whoever asked: see _update_quotes.
        If the rules have come in the meantime their symbols stay, because they belong together.
        """
        try:
            instruments = await self._make_trading_pairs_request()
            if not self.trading_pair_symbol_map_ready():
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
        """
        A stop of the network also ends whoever waits here for the request of another one. The base class looks at its end
        whether one more hold can end by now. It does not count the task that has asked, but that is another one in there. So
        this looks once more.
        """
        await self._read_until_a_stop(super()._update_balances())
        self._ask_for_balances_if_a_hold_can_end()

    async def _read_balances(self) -> Dict[str, Tuple[Decimal, Decimal]]:
        """
        The answer can be from any moment since it was asked for. So only the fills that were known before are in it for sure:
        what an open sell has sold since then is still held. See _holds_of_today.
        """
        filled = {order_id: order.executed_amount_base for order_id, order in self._order_tracker.active_orders.items()
                  if order.trade_type is TradeType.SELL}
        balances = await super()._read_balances()
        self._filled_in_balances, self._has_balances_of_this_start = filled, True
        return balances

    async def _request_balances(self) -> Dict[str, Tuple[Decimal, Decimal]]:
        """The positions say nothing about open sells or the reserve. So all of a coin counts as available here."""
        account_id = await self._get_account_id()
        answer = await self._signed_get(CONSTANTS.BALANCES_PATH_URL, account_id=account_id)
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

    def _missing_hold(self, order: InFlightOrder) -> Dict[str, Tuple[str, Decimal]]:
        """
        For an order that the base class has made no hold for, because it was not placed here. The balances never know a sell,
        and need not know an order without an exchange order id. One that was refused holds nothing. Nobody has looked at the
        numbers of such an order: with a hold that is no number nothing could be counted any more, so it gets none.
        """
        order_id = order.client_order_id
        is_unknown = order.exchange_order_id in (None, "", polled_constants.UNKNOWN_EXCHANGE_ORDER_ID)
        if (order_id in self._holds or order_id in self._refused_orders
                or not (is_unknown or order.trade_type is TradeType.SELL)):
            return {}
        hold = self._new_hold(order)
        return {order_id: hold} if hold[1].is_finite() else {}

    def _enter_exchange_order_id(self, client_order_id: str, exchange_order_id: Any):
        """From now on the balances can know the order, but only the next ones do for sure. Until then its hold is kept."""
        order = self._order_tracker.active_orders.get(client_order_id)
        if order is not None:
            self._holds.update(self._missing_hold(order))
        super()._enter_exchange_order_id(client_order_id, exchange_order_id)

    def _note_end(self, order: InFlightOrder):
        """The same goes for its end: see _orders_whose_hold_can_end."""
        self._holds.update(self._missing_hold(order))
        super()._note_end(order)

    def _highest_cost(self, order: InFlightOrder, amount: Decimal) -> Decimal:
        """
        As long as nobody knows the fee, see _get_fee, nobody knows what a buy can cost. It counts as more than all there is
        then: the order is kept, nothing else can be bought, and no new buy is sent.
        """
        try:
            return super()._highest_cost(order, amount)
        except Exception:
            available = self._available_on_exchange.get(order.quote_asset, s_decimal_0)
            return order.price * amount + max(s_decimal_0, available)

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
        An open sell holds what the last balances still have of it, wherever the order comes from. No hold is below zero,
        whatever the amount of its order is: it would add to what is available. And a part of each coin has to stay unsold,
        which changes with its best bid. So that is in here too, under a name that is the id of no order.
        """
        holds = super()._holds_of_today
        for order in self._order_tracker.active_orders.values():
            holds.update(self._missing_hold(order))
        holds = {
            order_id: (token, max(s_decimal_0, amount - self._filled_in_balances.get(order_id, s_decimal_0)))
            for order_id, (token, amount) in holds.items()}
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
        One request for each 20 pairs, and each has its own timeout and its own age. An error takes the prices of its own
        request away and no others. But refused credentials are the same for all, so nothing more is asked then.
        """
        if self._awaits_trading_rules:
            # Their answer brings the symbols too. Asking for these here would list all instruments twice at each start, and
            # the budget for that is small.
            return
        size, problem = CONSTANTS.WEBULL_MAX_SYMBOLS_PER_SNAPSHOT, None
        lookups = [_PriceLookup(trading_pairs[start:start + size]) for start in range(0, len(trading_pairs), size)]
        self._price_lookups += lookups
        try:
            for lookup in lookups:
                try:
                    await self._wait_for_prices(lookup)
                except PolledAuthError:
                    raise
                except Exception as error:
                    problem = problem or error
        finally:  # also if the one who asked gives up: from then on no request has these pairs because of them
            for lookup in lookups:
                self._price_lookups.remove(lookup)
        if problem is not None:
            raise problem

    async def _wait_for_prices(self, lookup: _PriceLookup):
        """
        Each request is put together at the moment of its turn: the pairs of the one whose turn it is, and those of all others
        who wait then, as long as there is room. So many who ask for one pair each at the same time need one request for each
        20 of them, and nothing is asked for that nobody waits for.

        If the one whose turn it is gives up, the request ends, and the next one who waits makes a new one. A stop of the
        network ends all lookups, and no request is made for one that has ended.

        The budget gives one request every 2 seconds, and the timeout of the base class counts from its start on. With one
        after the other none of them ever waits for the budget longer than that, however many there are. But whoever has an
        answer goes on at once, and does not wait for the request that comes next.
        """
        await asyncio.sleep(0)  # all who ask at this same moment are in the list then
        while not lookup.over.done():
            asking = self._asking_for_prices
            if asking is not None and not asking.done():
                await asyncio.wait({lookup.over, asking}, return_when=asyncio.FIRST_COMPLETED)
                continue
            pairs, answered = dict.fromkeys(lookup.pairs), [lookup]
            for other in self._price_lookups:  # this one is in the list too, which changes nothing
                together = {**pairs, **dict.fromkeys(other.pairs)}
                if not other.over.done() and len(together) <= CONSTANTS.WEBULL_MAX_SYMBOLS_PER_SNAPSHOT:
                    pairs = together
                    answered.append(other)
            asking = self._asking_for_prices = asyncio.ensure_future(self._ask_for_prices(list(pairs), answered))
            try:
                await asyncio.wait({asking})
            finally:
                asking.cancel()  # changes nothing if it is over. If it is not, the one who waits here gives up
        if lookup.over.result() is not None:
            raise lookup.over.result()

    async def _ask_for_prices(self, trading_pairs: List[str], answered: List[_PriceLookup]):
        """
        One request. It ends the lookups that it was for before it is over itself, so nobody can put them into the next one
        in between. If it is given up it ends none: those who still wait need another one.
        """
        error = None
        try:
            await super()._update_quotes(trading_pairs)
        except Exception as problem:
            error = problem
        # Refused credentials are the same for all who wait, also for the ones whose pairs did not fit in.
        for lookup in self._price_lookups if isinstance(error, PolledAuthError) else answered:
            lookup.end(error)

    async def _request_quotes(self, trading_pairs: List[str]) -> Dict[str, PolledBook]:
        """For 20 pairs at most: see _update_quotes."""
        symbols = (await self.trading_pair_symbol_map()).inverse
        pairs = {symbols[trading_pair]: trading_pair for trading_pair in trading_pairs if trading_pair in symbols}
        if not pairs:
            return {}
        names, books, refusals = list(pairs), {}, self._refusals
        answer = await self._signed_get(
            CONSTANTS.SNAPSHOTS_PATH_URL, symbols=",".join(names), category=CONSTANTS.WEBULL_CATEGORY)
        for row in _rows(answer):
            book = self._book(row) if row.get("symbol") in names else None
            if book is not None:
                books[pairs[row["symbol"]]] = book
        if any(book.is_good for book in books.values()):
            self._note_good_credentials(refusals)
        return books

    async def get_last_traded_prices(self, trading_pairs: List[str]) -> Dict[str, float]:
        """
        If one of them has no good price now, all are asked for: another one could get too old in the meantime. They are looked
        at together after the last answer, and not each one after its own. So if there are so many that the first ones are too
        old by then, this is an error like each price that is missing.
        """
        if any(self._orderbook_ds.quote_to_show(trading_pair) is None for trading_pair in trading_pairs):
            await self._update_quotes(trading_pairs)
            self._orderbook_ds.update_books()  # no book must go on showing a quote that was too old
        return {trading_pair: self._last_price(trading_pair) for trading_pair in trading_pairs}

    async def _get_last_traded_price(self, trading_pair: str) -> float:
        """The base class would wait with a new request until the quote is too old by its own age."""
        return (await self.get_last_traded_prices([trading_pair]))[trading_pair]

    def _last_price(self, trading_pair: str) -> float:
        """
        The field price and nothing else: the middle of bid and ask is no trade. Not a number if a good quote comes without
        it.
        """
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

    def _get_fee(self,
                 base_currency: str,
                 quote_currency: str,
                 order_type: OrderType,
                 order_side: TradeType,
                 amount: Decimal,
                 price: Decimal = s_decimal_NaN,
                 is_maker: Optional[bool] = None) -> TradeFeeBase:
        """
        An estimate, because Webull publishes no figure. It comes from the settings of the exchange, which the last phase
        adds. Until then this raises: a fee that is not known is not zero.
        """
        return AddedToCostTradeFee(percent=self.estimate_fee_pct(bool(is_maker)))

    # === Orders: a later phase. Until then the base class sends nothing, and no order changes its state ===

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
