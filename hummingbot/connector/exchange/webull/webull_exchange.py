import asyncio
import time
from decimal import ROUND_CEILING, Decimal, InvalidOperation
from typing import Any, Dict, List, Optional, Set, Tuple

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
from hummingbot.connector.utilities.polled_exchange.polled_exchange_base import PolledExchangeBase
from hummingbot.connector.utilities.polled_exchange.polled_order_book_data_source import PolledBook
from hummingbot.connector.utils import combine_to_hb_trading_pair
from hummingbot.core.api_throttler.data_types import RateLimit
from hummingbot.core.data_type.common import OrderType, TradeType
from hummingbot.core.data_type.in_flight_order import InFlightOrder, OrderUpdate, TradeUpdate
from hummingbot.core.data_type.order_book_tracker_data_source import OrderBookTrackerDataSource
from hummingbot.core.data_type.trade_fee import AddedToCostTradeFee, TradeFeeBase
from hummingbot.core.event.events import MarketEvent, MarketOrderFailureEvent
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
    """The symbol without its ending, which is the field currency. Empty if the symbol does not end like this."""
    symbol, currency = row.get("symbol"), row.get("currency")
    if not isinstance(symbol, str) or not isinstance(currency, str) or not currency or not symbol.endswith(currency):
        return ""
    return symbol[:-len(currency)]


class WebullTradingRule(TradingRule):
    """The base class has no place for the largest value of an order."""

    def __init__(self, trading_pair: str, max_order_value: Decimal, **kwargs):
        super().__init__(trading_pair, **kwargs)
        self.max_order_value = max_order_value


class _PriceLookup:
    """Up to 20 pairs whose prices somebody waits for, and how that ended: see WebullExchange._wait_for_prices."""

    def __init__(self, pairs: List[str]):
        self.pairs = pairs
        self.is_over = False
        self.error: Optional[Exception] = None

    def end(self, error: Optional[Exception]):
        self.is_over, self.error = True, error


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
        self._refused_paths: Set[str] = set()  # the ones that refused the credentials and could not be read since
        self._pairs_to_read_again: Set[str] = set()  # the ones that no answer has named since the prices were refused
        # The coin and the amount of each sell that the balances do not show: see _hold_open_sells.
        self._held_sells: Dict[str, Tuple[str, Decimal]] = {}
        self._is_starting = False
        self._price_lookups: List[_PriceLookup] = []  # of all who wait for prices now, and of nobody else
        self._turn_to_ask_for_prices = asyncio.Lock()
        self._asking_for_prices: Optional[asyncio.Task] = None  # the request whose turn it is, or was last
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
        status["account_balance"] = (
            status["account_balance"] and self._is_account_confirmed and not self._refused_paths)
        return status

    def supported_order_types(self) -> List[OrderType]:
        return [OrderType.LIMIT]

    def _create_web_assistants_factory(self) -> WebAssistantsFactory:
        return webull_web_utils.build_api_factory(throttler=self._throttler, auth=self._auth)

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
        The next start has to read the account and the balances again: the ones from before can be wrong by then.

        Whoever still waits for prices gets an error, and nothing more is sent for them: see _wait_for_prices. That is so
        without a start before too, because prices can be asked for without one. Only the stop that a start begins with ends
        nothing, if the network was not running.
        """
        if self._has_tracker_started or not self._is_starting:
            for lookup in self._price_lookups:
                lookup.end(ConnectionError("The network of the connector has stopped."))
            if self._asking_for_prices is not None:
                self._asking_for_prices.cancel()  # maybe it has not been sent yet, because it waits for the budget
        await super().stop_network()
        self._is_account_confirmed, self._account_checked_at = False, None
        self._has_read_balances = False

    # === Requests ===

    async def _api_request(self, path_url: str, *args, **kwargs) -> Any:
        """
        Each HTTP 401 is about the credentials: the documentation gives it for nothing else. The connector is not ready
        until the same path could be read again, with all its pages or symbols. So whoever reads them ends the refusal and
        not this method. For a path that nobody asks regularly see _request_balances.
        """
        try:
            return await super()._api_request(path_url, *args, **kwargs)
        except PolledRefusalError as error:
            if error.status != 401:
                raise
            self._refused_paths.add(path_url)
            raise PolledAuthError(CONSTANTS.WEBULL_REFUSED_CREDENTIALS_MESSAGE) from None

    async def _signed_get(self, path_url: str, **params: str) -> Any:
        return await self._api_get(path_url=path_url, params=params, is_auth_required=True)

    # === The account ===

    async def _make_network_check_request(self):
        """
        Without exactly one crypto account the network does not start. check_network drops the error, so the log says here
        why, once for each reason.

        While the network runs, the list does not matter: a stop would only end the polls for the account in use.
        """
        try:
            accounts = await self._list_accounts()
            if self.network_status is not NetworkStatus.CONNECTED:  # if this check is good, a start comes next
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
            self._confirm_account(await self._list_accounts())
        return self._account_id

    async def _list_accounts(self) -> Any:
        accounts = await self._signed_get(self.check_network_request_path)
        self._refused_paths.discard(self.check_network_request_path)
        return accounts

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
        await super()._update_trading_rules()

    async def _make_trading_rules_request(self) -> Dict[str, WebullTradingRule]:
        """
        Asks for all pages, and gives the trading rule of each symbol that can be traded. If a page is missing it raises, so
        the rules from before stay. By the documentation only an answer without the key is the last page. A key that is
        there and says nothing, also a null, can be a mistake in the middle of the list.
        """
        rows: List[Dict[str, Any]] = []
        params = {"category": CONSTANTS.WEBULL_CATEGORY}
        keys = set()
        while True:
            answer = await self._signed_get(self.trading_rules_request_path, **params)
            rows += _rows_in(answer, "data")
            if "pagination_key" not in answer:
                self._refused_paths.discard(self.trading_rules_request_path)
                return self._rules_by_symbol(rows)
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
        amount_step = max(lot_size, polled_constants.MIN_AMOUNT_STEP)
        if amount_step % min(lot_size, polled_constants.MIN_AMOUNT_STEP) != 0:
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

    async def _request_balances(self) -> Dict[str, Tuple[Decimal, Decimal]]:
        """
        The answer can be from any moment since it was asked for. So a sell that has ended or was filled since then still
        counts with all that it had left before, and so does each one that was tracked since. Only what was known before the
        question is in the answer for sure: see _hold_open_sells.
        """
        open_sells, refused_before = self._open_sells(), set(self._refused_paths)
        ended_before = self._held_sells.keys() - open_sells.keys()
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
        balances = {CONSTANTS.WEBULL_CURRENCY: (cash, min(cash - frozen, buying_power))}

        held_sells = {order_id: sell for order_id, sell in self._held_sells.items() if order_id not in ended_before}
        held_sells.update(open_sells)
        for row in positions:
            # Of a coin without its type or its name an amount would be missing in the balances, and nobody would notice.
            if row.get("instrument_type") in CONSTANTS.WEBULL_OTHER_POSITION_TYPES:
                continue
            token = _base_token(row)
            if row.get("instrument_type") != CONSTANTS.WEBULL_POSITION_TYPE or not token or token in balances:
                raise PolledAnswerIncompleteError(
                    "A position of Webull has no known type or no name of a coin, or its coin comes twice.")
            quantity = _number(row, "quantity")
            balances[token] = quantity, self._sellable(token, quantity, held_sells)
        self._held_sells = held_sells
        # The account could be read, so the credentials are good. A path that nobody asks regularly, like the ones for the
        # orders, would keep its refusal for ever otherwise. The prices and the rules are asked for again anyway. A refusal
        # that came during this request stays until the next one: this answer can be from before it.
        self._refused_paths -= refused_before - {CONSTANTS.SNAPSHOTS_PATH_URL, CONSTANTS.INSTRUMENTS_PATH_URL}
        return balances

    def get_available_balance(self, currency: str) -> Decimal:
        self._take_reserves_off_again()
        return super().get_available_balance(currency)

    @property
    def available_balances(self) -> Dict[str, Decimal]:
        self._take_reserves_off_again()
        return super().available_balances

    def _take_reserves_off_again(self):
        """
        Between two answers about the balances the best bid falls or gets too old, so that more has to be left, and new sells
        are tracked. So both are the ones of this moment each time somebody asks what is available.
        """
        for token, quantity in self._account_balances.items():
            if token != CONSTANTS.WEBULL_CURRENCY:
                self._account_available_balances[token] = self._sellable(token, quantity, self._held_sells)

    def start_tracking_order(self, *args, **kwargs):
        super().start_tracking_order(*args, **kwargs)
        self._hold_open_sells()

    def restore_tracking_states(self, saved_states: Dict[str, Any]):
        super().restore_tracking_states(saved_states)
        self._hold_open_sells()

    def _hold_open_sells(self):
        """
        The balances do not show what is in orders. So each sell takes its amount off from the moment that it is tracked, and
        not only from the next answer on. It does so until an answer that was asked for after its end, however it ended: the
        amount from the last answer can still have the coins in it that this order has sold.
        """
        for order_id, sell in self._open_sells().items():
            self._held_sells.setdefault(order_id, sell)

    def _open_sells(self) -> Dict[str, Tuple[str, Decimal]]:
        """
        The coin and what is left of each sell that this connector tracks, also of one that it thinks is lost. Only a number
        above zero counts: a sell with more fills than its amount would add to what is available.
        """
        sells = {
            order_id: (order.base_asset, order.amount - order.executed_amount_base)
            for order_id, order in self._order_tracker.all_updatable_orders.items() if order.trade_type is TradeType.SELL}
        return {order_id: (token, left) for order_id, (token, left) in sells.items() if left.is_finite() and left > 0}

    def _sellable(self, token: str, quantity: Decimal, held_sells: Dict[str, Tuple[str, Decimal]]) -> Decimal:
        """
        The quantity less what is in sells and less the reserve that has to stay unsold. Nothing if the reserve is not known,
        because the coin has no trading rule or no good price now.
        """
        trading_pair = combine_to_hb_trading_pair(token, CONSTANTS.WEBULL_CURRENCY)
        rule, quote = self._trading_rules.get(trading_pair), self._orderbook_ds.quote_to_show(trading_pair)
        if rule is None or quote is None:
            return s_decimal_0
        best_bid, step = quote.book.bids[0][0], rule.min_base_amount_increment
        reserve = (CONSTANTS.WEBULL_MIN_REMAINING_USD + CONSTANTS.WEBULL_RESIDUAL_MARGIN) / best_bid
        reserve = (reserve / step).to_integral_value(rounding=ROUND_CEILING) * step
        in_orders = sum((amount for base, amount in held_sells.values() if base == token), s_decimal_0)
        return max(s_decimal_0, quantity - in_orders - reserve)

    # === Prices ===

    async def _update_quotes(self, trading_pairs: List[str]):
        """
        One request for each 20 pairs, and each has its own timeout and its own age. An error takes the prices of its own
        request away and no others. But refused credentials are the same for all, so nothing more is asked then, and all of
        these pairs have to be read again: see _request_quotes.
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
                    self._pairs_to_read_again.update(trading_pairs)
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
        after the other none of them ever waits for the budget longer than that, however many there are.
        """
        await asyncio.sleep(0)  # all who ask at this same moment are in the list then
        async with self._turn_to_ask_for_prices:
            if not lookup.is_over:
                pairs, answered = dict.fromkeys(lookup.pairs), [lookup]
                for other in self._price_lookups:
                    together = {**pairs, **dict.fromkeys(other.pairs)}
                    if (other is not lookup and not other.is_over
                            and len(together) <= CONSTANTS.WEBULL_MAX_SYMBOLS_PER_SNAPSHOT):
                        pairs = together
                        answered.append(other)
                asking = self._asking_for_prices = asyncio.ensure_future(super()._update_quotes(list(pairs)))
                try:
                    await asyncio.wait({asking})
                finally:
                    asking.cancel()  # changes nothing if it is over. If it is not, the one who waits here gives up
                if asking.cancelled():
                    error = ConnectionError("The network of the connector has stopped.")
                else:
                    error = asking.exception()
                for one in answered:
                    one.end(error)
        if lookup.error is not None:
            raise lookup.error

    async def _request_quotes(self, trading_pairs: List[str]) -> Dict[str, PolledBook]:
        """
        For 20 pairs at most: see _update_quotes.

        A refusal of the credentials ends when each pair that somebody asked for then has had a row in an answer since, in one
        request or in more. An answer without its row does not count, but one whose prices are not good does: Webull has let us
        read it. The polls ask for all of them: see WebullAPIOrderBookDataSource. A pair that Webull no longer lists does not
        count, because no request can name it. One that it lists and never gives a row for keeps the connector not ready.
        """
        symbols = (await self.trading_pair_symbol_map()).inverse
        pairs = {symbols[trading_pair]: trading_pair for trading_pair in trading_pairs if trading_pair in symbols}
        if not pairs:
            return {}
        names, books = list(pairs), {}
        try:
            answer = await self._signed_get(
                CONSTANTS.SNAPSHOTS_PATH_URL, symbols=",".join(names), category=CONSTANTS.WEBULL_CATEGORY)
        except PolledAuthError:
            self._pairs_to_read_again.update(pairs.values())  # here, because who asked for them can have given up by now
            raise
        rows = [row for row in _rows(answer) if row.get("symbol") in names]
        self._pairs_to_read_again.difference_update(pairs[row["symbol"]] for row in rows)
        if rows and not any(trading_pair in symbols for trading_pair in self._pairs_to_read_again):
            self._pairs_to_read_again.clear()
            self._refused_paths.discard(CONSTANTS.SNAPSHOTS_PATH_URL)
        for row in rows:
            book = self._book(row)
            if book is not None:
                books[pairs[row["symbol"]]] = book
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

    # === Orders: a later phase. Until then nothing is sent, and no order changes its state ===

    async def _create_order(self,
                            trade_type: TradeType,
                            order_id: str,
                            trading_pair: str,
                            amount: Decimal,
                            order_type: OrderType,
                            price: Optional[Decimal] = None,
                            **kwargs):
        """
        The base class tracks an order before it looks at its numbers. One with a negative amount would be reported as filled
        then, and one whose amount or price is no number would stay tracked for ever. So an order like this fails here, with
        the same event as any other one that is refused, and is never tracked or saved.
        """
        problem = self._problem_of_order(trading_pair, amount, order_type, price)
        if problem is None:
            await super()._create_order(
                trade_type=trade_type, order_id=order_id, trading_pair=trading_pair, amount=amount, order_type=order_type,
                price=price, **kwargs)
            return
        self._pending_order_provenance.pop(order_id, None)  # nothing else would take it out
        self.logger().warning(f"The order {order_id} was refused here, and nothing was sent. {problem}")
        self.trigger_event(MarketEvent.OrderFailure, MarketOrderFailureEvent(
            timestamp=self.current_timestamp, order_id=order_id, order_type=order_type, error_message=problem,
            error_type=OrderNotSentError.__name__))

    def _problem_of_order(self, trading_pair: str, amount: Decimal, order_type: OrderType,
                          price: Optional[Decimal]) -> Optional[str]:
        """
        Everything that the base class would stumble over. It refuses an amount or a value that is too low by itself, zero too.
        Two of the texts are the ones of the base class: the position executor does not try again after these.
        """
        rule = self._trading_rules.get(trading_pair)
        if rule is None:
            return f"There is no trading rule for the pair {trading_pair}."
        if order_type not in self.supported_order_types():
            return f"{order_type} is not in the list of supported order types."
        try:
            amount_in_steps = self.quantize_order_amount(trading_pair, amount)
            price_in_steps = self.quantize_order_price(trading_pair, price)
            is_usable = amount_in_steps.is_finite() and price_in_steps.is_finite() and price_in_steps > 0
        except (ArithmeticError, AttributeError, TypeError):  # too many digits, or something that is no Decimal
            is_usable = False
        if not is_usable:
            return f"The amount {amount} or the price {price} cannot be used for an order of {trading_pair}."
        if amount_in_steps < 0:
            return f"Order amount {amount} is lower than minimum order size {rule.min_order_size} for the pair {trading_pair}."
        return None

    def _is_order_not_found_during_status_update_error(self, status_update_exception: Exception) -> bool:
        return (
            isinstance(status_update_exception, PolledRefusalError)
            and status_update_exception.status == 417
            and status_update_exception.code == CONSTANTS.WEBULL_NOT_FOUND_CODE
            and status_update_exception.message == CONSTANTS.WEBULL_NOT_FOUND_MESSAGE)

    def _is_order_not_found_during_cancelation_error(self, cancelation_exception: Exception) -> bool:
        return False  # such an answer to a cancel says nothing about the end of the order

    async def _place_order(self, order_id: str, trading_pair: str, amount: Decimal, trade_type: TradeType,
                           order_type: OrderType, price: Decimal, **kwargs) -> Tuple[str, float]:
        raise OrderNotSentError("This connector cannot place orders yet. Nothing was sent.")

    async def _place_cancel(self, order_id: str, tracked_order: InFlightOrder):
        raise NotImplementedError("This connector cannot cancel orders yet.")

    async def _all_trade_updates_for_order(self, order: InFlightOrder) -> List[TradeUpdate]:
        raise NotImplementedError("This connector cannot look up orders yet.")

    async def _request_order_status(self, tracked_order: InFlightOrder) -> OrderUpdate:
        raise NotImplementedError("This connector cannot look up orders yet.")
