import asyncio
import math
import time
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlencode

from bidict import bidict

from hummingbot.connector.constants import s_decimal_0, s_decimal_NaN
from hummingbot.connector.exchange.robinhood import robinhood_constants as CONSTANTS, robinhood_web_utils as web_utils
from hummingbot.connector.exchange.robinhood.robinhood_api_order_book_data_source import (
    RobinhoodAPIOrderBookDataSource,
    refuse_depth,
)
from hummingbot.connector.exchange.robinhood.robinhood_auth import RobinhoodAuth
from hummingbot.connector.trading_rule import TradingRule
from hummingbot.connector.utilities.polled_exchange import polled_constants as POLLED_CONSTANTS
from hummingbot.connector.utilities.polled_exchange.polled_errors import (
    OrderNotSentError,
    PolledAnswerIncompleteError,
    PolledAuthError,
    PolledRefusalError,
)
from hummingbot.connector.utilities.polled_exchange.polled_exchange_base import PolledExchangeBase
from hummingbot.connector.utilities.polled_exchange.polled_order_book_data_source import PolledBook
from hummingbot.core.api_throttler.data_types import RateLimit
from hummingbot.core.data_type.common import OrderType, TradeType
from hummingbot.core.data_type.in_flight_order import InFlightOrder, OrderState, OrderUpdate, TradeUpdate
from hummingbot.core.data_type.order_book_tracker_data_source import OrderBookTrackerDataSource
from hummingbot.core.data_type.trade_fee import TradeFeeBase
from hummingbot.core.utils.async_utils import safe_ensure_future
from hummingbot.core.web_assistant.auth import AuthBase
from hummingbot.core.web_assistant.connections.data_types import RESTMethod, RESTResponse
from hummingbot.core.web_assistant.rest_post_processors import RESTPostProcessorBase
from hummingbot.core.web_assistant.web_assistants_factory import WebAssistantsFactory

KEY_REFUSED_STATUSES = (401, 403)  # the key or the signature


class RefusedReads(RESTPostProcessorBase):
    """
    Ends a read whose key or signature was refused as soon as the status is there. The text of the error comes after that. If
    it is late, the read would be given up while it waits, and look like one that got no answer at all.

    Only for reads: they need nothing but the status. What the refusal of an order proves depends on its text.
    """

    async def post_process(self, response: RESTResponse) -> RESTResponse:
        if response.method is not RESTMethod.GET or response.status not in KEY_REFUSED_STATUSES:
            return response
        response._aiohttp_response.close()  # if the text is still missing, no other request may get this connection
        raise PolledRefusalError(response.status, "", web_utils.ERROR_STATUS_TEXTS[response.status])


class RobinhoodExchange(PolledExchangeBase):
    """
    The crypto account of Robinhood, over version 2 of its Crypto Trading API. Built from the documentation, nothing was tried
    with an account.

    It has the account, the trading rules, the balances and the prices. Orders are not built yet: each one is refused here.
    """

    ORDER_BOOK_IS_BEST_PRICES_ONLY = True
    MARKET_DATA_NEEDS_KEYS = True
    # Robinhood has lists of orders only, and no answer that says "not found". So no order ends because it is not shown.
    ONLY_NOT_FOUND_LOSES_AN_ORDER = True
    RECOGNIZES_NOT_FOUND_ORDERS = False

    web_utils = web_utils

    get_price_for_volume = refuse_depth
    get_vwap_for_volume = refuse_depth
    get_price_for_quote_volume = refuse_depth
    get_quote_volume_for_base_amount = refuse_depth
    get_volume_for_price = refuse_depth
    get_quote_volume_for_price = refuse_depth

    def __init__(self,
                 robinhood_api_key: str,
                 robinhood_private_key: str,
                 balance_asset_limit: Optional[Dict[str, Dict[str, Decimal]]] = None,
                 rate_limits_share_pct: Decimal = Decimal("100"),
                 trading_pairs: Optional[List[str]] = None,
                 trading_required: bool = True):
        self._signer = RobinhoodAuth(robinhood_api_key, robinhood_private_key)  # the keys are kept nowhere else
        self._trading_pairs = trading_pairs or []
        self._trading_required = trading_required
        # The one that the balances are of, and no other one after it. In memory only: no log line, error or event may have it.
        self._account_number: Optional[str] = None
        self._balances_asked_at = -math.inf  # the last time with a good answer, by time.monotonic()
        self._balances_lock = asyncio.Lock()
        self._network_stops = 0  # how many there were. Each start begins with one.
        # Those that refused the key or the signature, and could not be read since. Each with the number of its last refusal.
        self._refused_paths: Dict[str, int] = {}
        self._refusals = 0  # how many there were
        self._orders_of_unknown_account = set()  # their client order ids: see restore_tracking_states
        self._network_problem = ""  # what the log says already
        self._has_logged_estimate = False
        super().__init__(balance_asset_limit, rate_limits_share_pct)

    # === What the base class wants to know ===

    @property
    def name(self) -> str:
        return CONSTANTS.EXCHANGE_NAME

    @property
    def authenticator(self) -> AuthBase:
        return self._signer

    @property
    def rate_limits_rules(self) -> List[RateLimit]:
        return CONSTANTS.RATE_LIMITS

    @property
    def domain(self) -> str:
        return ""

    @property
    def client_order_id_max_length(self) -> int:
        return 36

    @property
    def trading_rules_request_path(self) -> str:
        return CONSTANTS.TRADING_PAIRS_PATH_URL

    @property
    def trading_pairs_request_path(self) -> str:
        return CONSTANTS.TRADING_PAIRS_PATH_URL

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

    def supported_order_types(self) -> List[OrderType]:
        return [OrderType.LIMIT]

    def _is_order_not_found_during_status_update_error(self, status_update_exception: Exception) -> bool:
        return False

    def _is_order_not_found_during_cancelation_error(self, cancelation_exception: Exception) -> bool:
        return False

    def _create_web_assistants_factory(self) -> WebAssistantsFactory:
        factory = web_utils.build_api_factory(throttler=self._throttler, auth=self._auth)
        factory._rest_post_processors.insert(0, RefusedReads())  # before the one that waits for the text of an error
        return factory

    def _create_order_book_data_source(self) -> OrderBookTrackerDataSource:
        return RobinhoodAPIOrderBookDataSource(trading_pairs=self._trading_pairs, connector=self)

    # === Start and stop ===

    @property
    def status_dict(self) -> Dict[str, bool]:
        status = super().status_dict
        status["account_balance"] = status["account_balance"] and not self._refused_paths
        return status

    def _is_user_stream_initialized(self) -> bool:
        """Also without trading: each start needs one good answer about the account first."""
        return self._has_read_balances

    async def start_network(self):
        """Without trading nothing else reads the account. The stop of the network ends this task as it ends the usual one."""
        await super().start_network()
        if not self.is_trading_required:
            self._status_polling_task = safe_ensure_future(self._read_the_account_once())

    async def stop_network(self):
        """
        What the account was like before says nothing about the next start. So that has to look at it again. The count is for a
        read that is under way now: see _update_balances.
        """
        await super().stop_network()
        self._network_stops += 1
        self._has_read_balances = False
        self._balances_asked_at = -math.inf

    async def _read_the_account_once(self):
        """The reason for each failure is logged where the balances are read."""
        while not self._has_read_balances:
            await self._update_all_balances()
            if not self._has_read_balances:
                await self._sleep(self.ORDER_POLL_INTERVAL)

    def restore_tracking_states(self, saved_states: Dict[str, Any]):
        """
        The number of the account is not saved, so nothing tells whose orders these are: the key can be one of another account
        by now. They are tracked as always, but the USD total leaves them out. Only a list of orders of this account that shows
        such an order can prove that it belongs here. The part that reads orders has to take it out of
        _orders_of_unknown_account then. As long as there is no such part the total stays too low, and never gets too high.
        """
        started_here = set(self._order_tracker.all_updatable_orders) - self._orders_of_unknown_account
        super().restore_tracking_states(saved_states)
        self._orders_of_unknown_account.update(set(saved_states) - started_here)
        if any(self._is_open_buy(order) for order_id, order in self.in_flight_orders.items()
               if order_id in self._orders_of_unknown_account):
            self.logger().info(
                "The USD total of Robinhood leaves out what the open buy orders from before this start hold: nothing shows yet"
                " that they belong to the account of this key.")

    # === Requests ===

    async def _signed_get(self, path_url: str, query: str = "") -> Any:
        """
        If Robinhood refuses the key or the signature, the connector is not ready until this path could be read again. That
        another path still can says nothing about this one. An answer alone is not enough, and one with the documented form
        neither: only who has found in it what was asked for calls _forget_refusals.

        :param query: with its question mark. It stands in the URL, because it is signed too.
        """
        try:
            return await self._api_get(path_url=path_url + query, limit_id=path_url, is_auth_required=True)
        except PolledRefusalError as error:
            if error.status not in KEY_REFUSED_STATUSES:
                raise
            self._refusals += 1
            self._refused_paths[path_url] = self._refusals
            raise PolledAuthError(f"Robinhood refused the key or the signature ({error}).") from None

    def _forget_refusals(self, refused_before: Dict[str, int], *path_urls: str):
        """
        For a read that has found what it asked for. Another request can have been refused while it was under way. That is newer
        than what this read shows, so it stays.

        :param refused_before: a copy of _refused_paths from before the first request of the read
        """
        for path_url in path_urls:
            if self._refused_paths.get(path_url) == refused_before.get(path_url):
                self._refused_paths.pop(path_url, None)

    async def _request_page(self, path_url: str, parameters: Dict[str, Any]) -> Dict[str, Any]:
        """
        :param parameters: a list as a value gives its name once for each of its items
        """
        answer = await self._signed_get(path_url, f"?{urlencode(parameters, doseq=True)}" if parameters else "")
        rows = answer.get("results") if isinstance(answer, dict) else None
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise PolledAnswerIncompleteError("An answer of Robinhood does not have the documented form.")
        return answer

    async def _request_all_rows(self, path_url: str, **parameters: str) -> List[Dict[str, Any]]:
        """
        The rows of all pages of a list. Only the cursor is taken from the address of the next page: so no answer decides where
        a signed request goes.

        The list ends where the documentation says so, with null. Anything else that names no page, also a missing field, can
        hide that rows are missing.
        """
        rows, cursors = [], set()
        while True:
            answer = await self._request_page(path_url, parameters)
            rows.extend(answer["results"])
            next_page = answer.get("next", "")
            if next_page is None:
                return rows
            query = next_page.partition("?")[2] if isinstance(next_page, str) else ""
            cursor = parse_qs(query).get("cursor", [""])[-1]
            if not cursor or cursor in cursors:
                raise PolledAnswerIncompleteError("A list of Robinhood does not tell where it goes on.")
            cursors.add(cursor)
            parameters["cursor"] = cursor

    @staticmethod
    def _decimal(value: Any) -> Decimal:
        """NaN for everything that is no number. Whoever uses it has to look for that."""
        try:
            return Decimal(str(value))
        except InvalidOperation:
            return s_decimal_NaN

    @classmethod
    def _price(cls, value: Any) -> Decimal:
        """
        A price with each digit that came: rounded to a float, a bid above the ask could look the same as the ask. NaN if it is
        no price, or if an order book, which has floats, would have zero or infinity for it.
        """
        price = cls._decimal(value)
        return price if price.is_finite() and 0 < float(price) < math.inf else s_decimal_NaN

    async def _make_network_check_request(self):
        """
        Without this request nothing else starts, and check_network drops its error. So the reason is logged here, once until
        it is another one. What the accounts are like is looked at where the balances are read. So a good answer here does not
        give the readiness back after a refusal: the next balances do, and each start reads them.
        """
        try:
            await self._request_all_rows(self.check_network_request_path)
        except (PolledAuthError, PolledRefusalError, PolledAnswerIncompleteError) as error:
            if str(error) != self._network_problem:
                self.logger().warning(f"The network check of Robinhood failed: {error}")
            self._network_problem = str(error)
            raise
        self._network_problem = ""

    async def _make_trading_rules_request(self) -> List[Dict[str, Any]]:
        return await self._request_pairs(self.trading_rules_request_path)

    async def _make_trading_pairs_request(self) -> List[Dict[str, Any]]:
        return await self._request_pairs(self.trading_pairs_request_path)

    async def _request_pairs(self, path_url: str) -> List[Dict[str, Any]]:
        """After a refusal the list has to give a trading rule for a pair of this bot, or any rule if the bot has no pair."""
        refused_before = dict(self._refused_paths)
        rows = await self._request_all_rows(path_url)
        with_rule = {
            trading_pair for trading_pair, row in self._tradable_rows(rows).items()
            if self._trading_rule(trading_pair, row) is not None}
        if with_rule.intersection(self._trading_pairs or with_rule):
            self._forget_refusals(refused_before, path_url)
        return rows

    # === Trading rules ===

    @staticmethod
    def _tradable_rows(rows: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
        """The pairs against USD that the API can trade. The name that Robinhood has for them is the one of the bot too."""
        return {
            row["symbol"]: row for row in rows
            if row.get("is_api_tradable") is True and row.get("quote_code") == "USD"
            and row.get("symbol") == f"{row.get('asset_code')}-USD"}

    def _initialize_trading_pair_symbols_from_exchange_info(self, exchange_info: List[Dict[str, Any]]):
        self._set_trading_pair_symbol_map(bidict({symbol: symbol for symbol in self._tradable_rows(exchange_info)}))

    async def _format_trading_rules(self, exchange_info_dict: List[Dict[str, Any]]) -> List[TradingRule]:
        rules = []
        for trading_pair, row in self._tradable_rows(exchange_info_dict).items():
            rule = self._trading_rule(trading_pair, row)
            if rule is not None:
                rules.append(rule)
            elif trading_pair in self._trading_pairs:
                self.logger().warning(f"{trading_pair} gets no trading rule: its steps or its limits cannot be used.")
        return rules

    def _trading_rule(self, trading_pair: str, row: Dict[str, Any]) -> Optional[TradingRule]:
        """None if one of the four numbers cannot be used."""
        asset_increment, price_step, max_amount, min_value = (
            self._decimal(row.get(name))
            for name in ("asset_increment", "quote_increment", "max_order_size", "min_order_amount"))
        if not all(number.is_finite() for number in (asset_increment, price_step, max_amount, min_value)):
            return None
        if min(asset_increment, price_step, max_amount) <= 0 or min_value < 0:
            return None
        if price_step < Decimal("1E-18"):  # finer than documented, and get_price could fail at the rounding to such a step
            return None
        amount_step = self._amount_step(asset_increment)
        if amount_step is None:
            return None
        return TradingRule(
            trading_pair,
            min_order_size=amount_step,
            max_order_size=max_amount,
            min_price_increment=price_step,
            min_base_amount_increment=amount_step,
            min_notional_size=min_value,  # in USD
            supports_market_orders=False,
        )

    @staticmethod
    def _amount_step(exchange_step: Decimal) -> Optional[Decimal]:
        """
        The step of the exchange, but never a finer one than the order tracker can count in. None if one of the two steps does
        not divide the other: then an amount can fit one of them and not the other.
        """
        finer, coarser = sorted((exchange_step, POLLED_CONSTANTS.MIN_AMOUNT_STEP))
        try:
            return coarser if coarser % finer == 0 else None
        except InvalidOperation:  # so far apart that Decimal cannot tell
            return None

    # === Balances ===

    async def _update_all_balances(self):
        """
        The base class wants this at each poll of the orders. Here it takes two of the 40 reads of a minute, so it is done every
        30 seconds, and after an error at the next poll. The polls do not come at the very second, hence the half interval.
        """
        age = time.monotonic() - self._balances_asked_at
        if age > POLLED_CONSTANTS.BALANCE_POLL_INTERVAL - self.ORDER_POLL_INTERVAL / 2:
            await super()._update_all_balances()

    async def _update_balances(self):
        """
        One read at a time, because others than the poll can ask too. Of two reads the earlier one could be over last. Then its
        older balances would count, and so would an account that the later one has found to be refused.

        A stop of the network does not end the read of such another one. If it is over only after that, its balances are taken,
        but it does not count for the next start: that has to look at the account itself, and at its first poll.
        """
        async with self._balances_lock:
            asked_at, stops = time.monotonic(), self._network_stops
            await super()._update_balances()
            # Nothing is awaited between the good answer and this, so nobody sees the connector ready in between.
            if self._network_stops == stops:
                self._balances_asked_at = asked_at
            else:
                self._has_read_balances = False

    async def _request_account(self) -> Dict[str, Any]:
        """
        The one account of this key. PolledAuthError if there is none that can be used: the connector is not ready then, and the
        base class logs the reason.
        """
        accounts = await self._request_all_rows(CONSTANTS.ACCOUNTS_PATH_URL)
        if len(accounts) != 1:
            raise PolledAuthError(f"Robinhood shows {len(accounts)} accounts for this key. There has to be exactly one.")
        account = accounts[0]
        if account.get("is_api_tradable") is not True:
            raise PolledAuthError("Robinhood says that the account of this key cannot be traded through the API.")
        if account.get("buying_power_currency") != "USD":
            raise PolledAuthError("The buying power of the account at Robinhood is not in USD.")
        account_number = account.get("account_number")
        if not isinstance(account_number, str) or not account_number:
            raise PolledAnswerIncompleteError("Robinhood does not tell the number of the account.")
        return account

    def _coins(self, holdings: List[Dict[str, Any]], account_number: str) -> Dict[str, Tuple[Decimal, Decimal]]:
        """The total and the available amount of each coin. If one row cannot be right, none of them is taken."""
        coins = {}
        for row in holdings:
            token = row.get("asset_code")
            if not isinstance(token, str) or not token:
                raise PolledAnswerIncompleteError("A holding at Robinhood has no name.")
            if row.get("account_number") != account_number:
                raise PolledAnswerIncompleteError("A holding at Robinhood is not one of this account.")
            total, available = (
                self._decimal(row.get(name)) for name in ("total_quantity", "quantity_available_for_trading"))
            if not total.is_finite() or not available.is_finite() or not 0 <= available <= total:
                raise PolledAnswerIncompleteError("The amounts of a holding at Robinhood cannot be right.")
            if token in coins:
                raise PolledAnswerIncompleteError("Robinhood shows a holding twice.")
            coins[token] = total, available
        return coins

    @staticmethod
    def _is_open_buy(order: InFlightOrder) -> bool:
        """Not while its placing is under way: its money can still be in the buying power, and would count twice."""
        return order.trade_type is TradeType.BUY and order.current_state in (OrderState.OPEN, OrderState.PARTIALLY_FILLED)

    async def _request_balances(self) -> Dict[str, Tuple[Decimal, Decimal]]:
        """
        Robinhood tells the USD that can be spent, and not those that open orders hold. So the total is an estimate: what the
        open buy orders can still cost is added, with the fee at the standard rate.

        Only an order counts that was open before the first request and still is after the last one, with what it lacks then. The
        money of another one can be in the buying power or in a coin already, so the total would be too high. A fill that the
        bot has not read yet still counts as open money, until it is read.

        All orders that were started in here belong to the account of the first good answer. So another account is refused for as
        long as this connector exists, also after a stop: its money would be added up with the orders of the first one. Orders
        from before the start of the bot do not count: see restore_tracking_states.
        """
        refused_before = dict(self._refused_paths)
        open_buys = [
            order for order_id, order in self.in_flight_orders.items()
            if self._is_open_buy(order) and order_id not in self._orders_of_unknown_account]
        account = await self._request_account()
        account_number = account["account_number"]
        holdings = await self._request_all_rows(CONSTANTS.HOLDINGS_PATH_URL, account_number=account_number)

        # From here on nothing is awaited, so neither an order nor the account changes in between.
        if self._account_number not in (None, account_number):
            raise PolledAuthError(
                "Robinhood shows another account for this key than before. The orders of this bot belong to the earlier one."
                " Make sure that none of them is open there before the bot is started again with the other account.")
        balances = self._coins(holdings, account_number)
        buying_power = self._decimal(account.get("buying_power"))
        if not buying_power.is_finite():
            raise PolledAnswerIncompleteError("The buying power of the account at Robinhood is not a number.")
        held = sum(
            (order.price * (order.amount - order.executed_amount_base) for order in open_buys if self._is_open_buy(order)),
            s_decimal_0) * (1 + CONSTANTS.DEFAULT_FEES.taker_percent_fee_decimal)
        if held and not self._has_logged_estimate:
            self._has_logged_estimate = True
            self.logger().info(
                "The USD total of Robinhood is an estimate while buy orders are open: the buying power, and for each of these"
                " orders its price times the amount that is not filled, with the fee at the standard rate.")
        balances["USD"] = (buying_power + held, buying_power)
        # Neither of the two before all of the balances are good.
        self._account_number = account_number
        self._forget_refusals(refused_before, CONSTANTS.ACCOUNTS_PATH_URL, CONSTANTS.HOLDINGS_PATH_URL)
        return balances

    # === Prices ===

    async def _update_quotes(self, trading_pairs: List[str]):
        """
        After a refusal one of the prices that came now has to be one that the bot can use, as quote_to_show says. While the
        trading rules are not there yet none is, so then a later poll gives the readiness back.
        """
        refused_before, request = dict(self._refused_paths), self._quote_requests + 1  # the base class counts it so
        await super()._update_quotes(trading_pairs)
        quotes = [self._orderbook_ds.quote_to_show(trading_pair) for trading_pair in trading_pairs]
        if any(quote is not None and quote.request == request for quote in quotes):
            self._forget_refusals(refused_before, CONSTANTS.BEST_BID_ASK_PATH_URL)

    async def _request_quotes(self, trading_pairs: List[str]) -> Dict[str, PolledBook]:
        """
        One request for all pairs. The answer has neither a time nor an amount.

        Robinhood refuses the whole request if it does not trade one of the pairs. So only those of the last list of pairs are
        asked for. If one of them stops being traded, no pair has a price until that list is read again, within 30 minutes.
        """
        symbols = (await self.trading_pair_symbol_map()).inverse
        known = {symbols[trading_pair]: trading_pair for trading_pair in trading_pairs if trading_pair in symbols}
        if not known:
            return {}
        answer = await self._request_page(CONSTANTS.BEST_BID_ASK_PATH_URL, {"symbol": list(known)})
        return {
            known[row["symbol"]]: PolledBook(
                bids=[(self._price(row.get("bid")), POLLED_CONSTANTS.BEST_PRICES_LEVEL_AMOUNT)],
                asks=[(self._price(row.get("ask")), POLLED_CONSTANTS.BEST_PRICES_LEVEL_AMOUNT)],
            ) for row in answer["results"] if isinstance(row.get("symbol"), str) and row["symbol"] in known}

    async def _get_last_traded_price(self, trading_pair: str) -> float:
        """Robinhood tells no price of a trade, and the middle of bid and ask is none. So it is not known for any pair."""
        return float("nan")

    # === Fees ===

    async def _update_trading_fees(self):
        """There is nothing to ask for yet: DEFAULT_FEES counts for each pair."""

    def _get_fee(self,
                 base_currency: str,
                 quote_currency: str,
                 order_type: OrderType,
                 order_side: TradeType,
                 amount: Decimal,
                 price: Decimal = s_decimal_NaN,
                 is_maker: Optional[bool] = None) -> TradeFeeBase:
        """An estimate at the standard rate, also for an order that rests: see DEFAULT_FEES."""
        return TradeFeeBase.new_spot_fee(
            fee_schema=CONSTANTS.DEFAULT_FEES, trade_type=order_side,
            percent=CONSTANTS.DEFAULT_FEES.taker_percent_fee_decimal)

    # === Orders: not built yet ===

    async def _create_order(self,
                            trade_type: TradeType,
                            order_id: str,
                            trading_pair: str,
                            amount: Decimal,
                            order_type: OrderType,
                            price: Optional[Decimal] = None,
                            **kwargs):
        """
        The base class starts to track an order before it calculates its value. If that fails, for example because the pair has
        no price now, nobody would ever end the order, although nothing was sent. So an order whose numbers cannot be used
        fails here, before that. This never ends an order that could have been sent.
        """
        problem = self._problem_of_order(trading_pair, amount, order_type, price)
        if problem is None:
            await super()._create_order(
                trade_type=trade_type, order_id=order_id, trading_pair=trading_pair, amount=amount, order_type=order_type,
                price=price, **kwargs)
            return
        # Never with its amount. The tracker compares that with the fills, of which there are none: this fails if it is no number,
        # and takes the order for filled if it is so small that a float has zero for it.
        self.start_tracking_order(
            order_id=order_id, exchange_order_id=None, trading_pair=trading_pair, trade_type=trade_type, price=price,
            amount=s_decimal_0, order_type=order_type, **kwargs)
        self._update_order_after_failure(
            order_id=order_id, trading_pair=trading_pair, exception=OrderNotSentError(problem))

    def _problem_of_order(
            self, trading_pair: str, amount: Decimal, order_type: OrderType, price: Optional[Decimal]) -> Optional[str]:
        """None if the base class can go on with it. That one also refuses what is below the smallest amount or value."""
        if order_type not in self.supported_order_types():
            # The words of the base class. The position executor knows them, and does not try again.
            return f"{order_type} is not in the list of supported order types. Nothing was sent."
        if trading_pair not in self._trading_rules:
            return f"{trading_pair} has no trading rule. Nothing was sent."
        try:
            price = self.quantize_order_price(trading_pair, s_decimal_NaN if price is None else price)
            amount = self.quantize_order_amount(trading_pair, amount)
        except InvalidOperation:  # no number, or so far from its step that Decimal cannot tell
            price = s_decimal_NaN
        if price.is_finite() and price > 0 and amount.is_finite() and amount >= 0:
            return None
        return "The price or the amount cannot be used, or the price is zero in the steps of the pair. Nothing was sent."

    async def _place_order(self,
                           order_id: str,
                           trading_pair: str,
                           amount: Decimal,
                           trade_type: TradeType,
                           order_type: OrderType,
                           price: Decimal,
                           **kwargs) -> Tuple[str, float]:
        raise OrderNotSentError("This connector for Robinhood cannot place orders yet. Nothing was sent.")

    async def _place_cancel(self, order_id: str, tracked_order: InFlightOrder):
        raise NotImplementedError

    async def _all_trade_updates_for_order(self, order: InFlightOrder) -> List[TradeUpdate]:
        raise NotImplementedError

    async def _request_order_status(self, tracked_order: InFlightOrder) -> OrderUpdate:
        raise NotImplementedError
