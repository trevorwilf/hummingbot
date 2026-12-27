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
        self._refused_paths: Set[str] = set()  # the ones that refused the credentials and could not be read since
        self._snapshot_answers = 0  # how many good answers about the prices there were
        self._before_reserve: Dict[str, Decimal] = {}  # what could be sold of each coin if nothing had to be left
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
        """It begins with a stop, which must not take back what the network check has found right before."""
        is_account_confirmed = self._is_account_confirmed
        await super().start_network()
        self._is_account_confirmed = is_account_confirmed

    async def stop_network(self):
        """The next start has to read the account and the balances again: the ones from before can be wrong by then."""
        await super().stop_network()
        self._is_account_confirmed = False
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
        except (PolledAuthError, PolledAnswerIncompleteError) as error:
            if str(error) != self._logged_problem:
                self._logged_problem = str(error)
                self.logger().error(f"The connector does not start. {error}")
            raise
        self._logged_problem = ""

    async def _get_account_id(self) -> str:
        """The network check has confirmed it already, unless nobody has made one."""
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
        self._is_account_confirmed = False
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
        the rules from before stay. Only a missing key or a null says that a page is the last one.
        """
        rows: List[Dict[str, Any]] = []
        params = {"category": CONSTANTS.WEBULL_CATEGORY}
        keys = set()
        while True:
            answer = await self._signed_get(self.trading_rules_request_path, **params)
            rows += _rows_in(answer, "data")
            key = answer.get("pagination_key")
            if key is None:
                self._refused_paths.discard(self.trading_rules_request_path)
                return self._rules_by_symbol(rows)
            if not isinstance(key, str) or not key or key in keys:
                raise PolledAnswerIncompleteError(
                    "The key for the next page of the instruments of Webull cannot be used, or came before.")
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
        A sell can be filled, or a new one be placed, while the answers are on their way. So both the sells from before and
        the ones from after count, each with the larger amount: what is left of an order only becomes less.
        """
        open_sells_before = self._open_sells()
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

        open_sells, before_reserve = {**self._open_sells(), **open_sells_before}, {}
        for row in positions:
            # Of a coin without its type or its name an amount would be missing in the balances, and nobody would notice.
            if row.get("instrument_type") in CONSTANTS.WEBULL_OTHER_POSITION_TYPES:
                continue
            token = _base_token(row)
            if row.get("instrument_type") != CONSTANTS.WEBULL_POSITION_TYPE or not token or token in balances:
                raise PolledAnswerIncompleteError(
                    "A position of Webull has no known type or no name of a coin, or its coin comes twice.")
            quantity = _number(row, "quantity")
            in_orders = sum((amount for base, amount in open_sells.values() if base == token), s_decimal_0)
            before_reserve[token] = quantity - in_orders
            balances[token] = quantity, self._sellable(token, before_reserve[token])
        self._before_reserve = before_reserve
        # The account could be read, so the credentials are good. A path that nobody asks regularly, like the ones for the
        # orders, would keep its refusal for ever otherwise. The prices and the rules are asked for again anyway.
        self._refused_paths &= {CONSTANTS.SNAPSHOTS_PATH_URL, CONSTANTS.INSTRUMENTS_PATH_URL}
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
        The best bid falls or gets too old between two answers about the balances, and more has to be left then. So the
        reserve is the one of this moment each time somebody asks what is available.
        """
        for token, amount in self._before_reserve.items():
            self._account_available_balances[token] = self._sellable(token, amount)

    def _open_sells(self) -> Dict[str, Tuple[str, Decimal]]:
        """The coin and what is left of each sell that this connector tracks, also of one that it thinks is lost."""
        return {
            order_id: (order.base_asset, order.amount - order.executed_amount_base)
            for order_id, order in self._order_tracker.all_updatable_orders.items() if order.trade_type is TradeType.SELL}

    def _sellable(self, token: str, amount: Decimal) -> Decimal:
        """
        The amount less the reserve that has to stay unsold. Nothing if the reserve is not known, because the coin has no
        trading rule or no good price now.
        """
        trading_pair = combine_to_hb_trading_pair(token, CONSTANTS.WEBULL_CURRENCY)
        rule, quote = self._trading_rules.get(trading_pair), self._orderbook_ds.quote_to_show(trading_pair)
        if rule is None or quote is None:
            return s_decimal_0
        best_bid, step = quote.book.bids[0][0], rule.min_base_amount_increment
        reserve = (CONSTANTS.WEBULL_MIN_REMAINING_USD + CONSTANTS.WEBULL_RESIDUAL_MARGIN) / best_bid
        reserve = (reserve / step).to_integral_value(rounding=ROUND_CEILING) * step
        return max(s_decimal_0, amount - reserve)

    # === Prices ===

    async def _update_quotes(self, trading_pairs: List[str]):
        """
        One request for each 20 pairs, and each has its own timeout and its own age. The budget gives one every 2 seconds, so
        four of them would never fit into the time that the base class has for one. An error takes the prices of its own
        request away and no others. But refused credentials are the same for all, so nothing more is asked then.
        """
        if self._awaits_trading_rules:
            # Their answer brings the symbols too. Asking for these here would list all instruments twice at each start, and
            # the budget for that is small.
            return
        size, problem, answers_before = CONSTANTS.WEBULL_MAX_SYMBOLS_PER_SNAPSHOT, None, self._snapshot_answers
        for start in range(0, len(trading_pairs), size):
            try:
                await super()._update_quotes(trading_pairs[start:start + size])
            except PolledAuthError:
                raise
            except Exception as error:
                problem = problem or error
        if problem is not None:
            raise problem
        if self._snapshot_answers > answers_before:  # nothing is asked if Webull lists none of the pairs
            self._refused_paths.discard(CONSTANTS.SNAPSHOTS_PATH_URL)

    async def _request_quotes(self, trading_pairs: List[str]) -> Dict[str, PolledBook]:
        """For 20 pairs at most: see _update_quotes."""
        symbols = (await self.trading_pair_symbol_map()).inverse
        pairs = {symbols[trading_pair]: trading_pair for trading_pair in trading_pairs if trading_pair in symbols}
        if not pairs:
            return {}
        names, books = list(pairs), {}
        rows = _rows(await self._signed_get(
            CONSTANTS.SNAPSHOTS_PATH_URL, symbols=",".join(names), category=CONSTANTS.WEBULL_CATEGORY))
        self._snapshot_answers += 1
        for row in rows:
            book = self._book(row)
            if row.get("symbol") in names and book is not None:
                books[pairs[row["symbol"]]] = book
        return books

    async def _get_last_traded_price(self, trading_pair: str) -> float:
        """
        The field price and nothing else: the middle of bid and ask is no trade. Not a number if a good quote comes without
        it. The base class would also wait with a new request until the quote is too old by its own age.
        """
        if self._orderbook_ds.quote_to_show(trading_pair) is None:
            await self._update_quotes([trading_pair])
            self._orderbook_ds.update_books()  # the book must not go on showing the quote that was too old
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
