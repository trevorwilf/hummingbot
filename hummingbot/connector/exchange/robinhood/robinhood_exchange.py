import asyncio
import math
import re
import uuid
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Context, Decimal, InvalidOperation, localcontext
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlencode

from bidict import bidict

from hummingbot.connector.constants import s_decimal_NaN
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
from hummingbot.connector.utilities.polled_exchange.polled_exchange_base import PolledExchangeBase, PolledOrderSnapshot
from hummingbot.connector.utilities.polled_exchange.polled_order_book_data_source import PolledBook
from hummingbot.core.api_throttler.data_types import RateLimit
from hummingbot.core.data_type.common import OrderType, TradeType
from hummingbot.core.data_type.in_flight_order import InFlightOrder, OrderState
from hummingbot.core.data_type.order_book_tracker_data_source import OrderBookTrackerDataSource
from hummingbot.core.data_type.trade_fee import TradeFeeBase
from hummingbot.core.utils.async_utils import safe_ensure_future
from hummingbot.core.web_assistant.auth import AuthBase
from hummingbot.core.web_assistant.connections.data_types import RESTMethod, RESTResponse
from hummingbot.core.web_assistant.rest_post_processors import RESTPostProcessorBase
from hummingbot.core.web_assistant.web_assistants_factory import WebAssistantsFactory

KEY_REFUSED_STATUSES = (401, 403)  # the key or the signature

# For products and sums of the numbers of an answer. Decimal counts with 28 digits otherwise, and rounds what has more. Nothing
# raises in here: what cannot be worked out is no finite number, and the base class uses no report with one.
_EXACT = Context(prec=60, traps=[])

_UUID = re.compile("[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")  # the documented form of both ids of an order

# What an error can say if there is an order with this id already, in words with one space between them.
#
# A request that places an order has one id or reference only, that of the order. So an error about one is about that, whatever
# it says of it, unless it names one of the things in the first line, which have one of their own.
_NOT_OF_THE_ORDER = "".join(f"(?<!{name} )" for name in ("account", "key", "user", "tax", "pair", "symbol", "asset"))
_ITS_ID = re.compile(
    rf"duplicat|idempoten|\bunique\b|{_NOT_OF_THE_ORDER}\b(order)?(id|identifier|uuid|reference)s?\b(?! (price|rate)\b)",
    re.IGNORECASE)
# Without an id it has to name what was sent, or nothing at all as in "Already exists", and to say that this is there. One about
# something else that is there already is a refusal, as a restriction, or a limit or another property of an order.
_WHAT_WAS_SENT = re.compile(
    r"^((this|that|it|has|is|was|been) )*(already|previously|exists)\b"
    r"|\b(order|request|transaction|submission|record|entry|object|resource)\b"
    r"(?! (limit|restriction|type|size|value|amount|quantity|price|count|volume|rate|quota|book)\b)", re.IGNORECASE)
_IS_THERE = re.compile(r"\b(already|previously|exists)\b", re.IGNORECASE)


class OrderErrorAnswers(web_utils.ErrorAnswers):
    """
    Also knows an error that says in other words than "client order id" that the id is taken, as "Duplicate order ID". The
    documentation has no text for that. An order with this id can exist then, so nothing is refused: see
    RobinhoodClientOrderIdError.

    This can only go by the words, and leans to one side. An error that names the order and says "already" of something else
    leaves the order open, with its hold, and the log names it until the owner has looked. The other way round an order that
    exists would count as failed. That is still so for an error that means a taken id and has none of these words.
    """

    @staticmethod
    def _names_client_order_id(item: Dict[str, Any]) -> bool:
        attr, detail = (" ".join(re.findall(r"[^\W_]+", text)) for text in (item["attr"] or "", item["detail"]))
        return (
            web_utils.ErrorAnswers._names_client_order_id(item)
            or any(_ITS_ID.search(words) is not None for words in (attr, detail))
            or (_WHAT_WAS_SENT.search(detail) is not None and _IS_THERE.search(detail) is not None))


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


class _ValueByAverage(Decimal):
    """
    What the fills of an order are worth by their average price, because the executions did not say it. It is a number like any
    other. The base class keeps the one that it was given with the last fill, so what is booked still shows where it comes from,
    until a report with all executions has confirmed it: see _apply_snapshot.
    """


class RobinhoodExchange(PolledExchangeBase):
    """
    The crypto account of Robinhood, over version 2 of its Crypto Trading API. Built from the documentation, nothing was tried
    with an account.

    It has the account, the trading rules, the balances, the prices, and limit orders with their states and fills. It cannot
    cancel an order yet.
    """

    ORDER_BOOK_IS_BEST_PRICES_ONLY = True
    MARKET_DATA_NEEDS_KEYS = True
    # Robinhood has no question for one order by its client order id, only lists. So it cannot say "not found", and no order ends
    # because it is not shown.
    ONLY_NOT_FOUND_LOSES_AN_ORDER = True
    RECOGNIZES_NOT_FOUND_ORDERS = False
    ORDER_POLL_INTERVAL = 10.0

    _VALUE_BY_AVERAGE_STATE_KEY = "robinhood_value_by_average"  # in a saved order, see _ValueByAverage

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
        self._answered_account: Optional[str] = None  # that of the answer that is being read: see _read_balances
        self._starts = 0  # of the network, how many there were
        self._good_start: Optional[int] = None  # the last one in which the balances were asked for with a good answer
        self._orders_of_unknown_account = set()  # their client order ids: see restore_tracking_states
        self._network_problem = ""  # what the log says already
        self._has_logged_estimate = False
        self._account_task: Optional[asyncio.Task] = None  # only without trading: see start_network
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
        # First the one that does not wait for the text of an error. The second one is that of web_utils, and knows a little more.
        factory._rest_post_processors = [RefusedReads(), OrderErrorAnswers()]
        return factory

    def _create_order_book_data_source(self) -> OrderBookTrackerDataSource:
        return RobinhoodAPIOrderBookDataSource(trading_pairs=self._trading_pairs, connector=self)

    # === Start and stop ===

    def _is_user_stream_initialized(self) -> bool:
        """
        Each start needs one good answer about the account first, also without trading: what the account was like before says
        nothing about now, and without a key there are no prices either.
        """
        return self._good_start == self._starts and super()._is_user_stream_initialized()

    async def start_network(self):
        """Without trading there is no status pass. So a task of its own looks after the account then."""
        self._starts += 1
        await super().start_network()
        if not self.is_trading_required:
            self._account_task = safe_ensure_future(self._look_after_the_account())

    async def stop_network(self):
        if self._account_task is not None:
            self._account_task.cancel()
            self._account_task = None
        await super().stop_network()

    async def _look_after_the_account(self):
        """
        Asks for the balances until the account is good, and again after a refusal of the key: only the balances take that
        back. The reason for each failure is logged where they are read.
        """
        while True:
            status = self.status_dict
            if not (status["account_balance"] and status["user_stream_initialized"]):
                await self._update_all_balances()
            await self._sleep(self.ORDER_POLL_INTERVAL)

    def restore_tracking_states(self, saved_states: Dict[str, Any]):
        """
        The number of the account is not saved, so nothing tells whose orders these are: the key can be one of another account
        by now. They are tracked as always, but the USD total leaves them out until a list of orders of this account has a report
        about them that is used: see _apply_snapshot. Until then the total is too low, and never too high.
        """
        known = set(self.in_flight_orders)
        super().restore_tracking_states(saved_states)
        for order_id in set(self.in_flight_orders) - known:
            if saved_states.get(order_id, {}).get(self._VALUE_BY_AVERAGE_STATE_KEY):
                report = self._booked_reports[order_id]
                self._booked_reports[order_id] = report._replace(quote=_ValueByAverage(report.quote))
        self._orders_of_unknown_account |= set(saved_states) - known
        if any(self._is_open_buy(order) for order_id, order in self.in_flight_orders.items()
               if order_id in self._orders_of_unknown_account):
            self.logger().info(
                "The USD total of Robinhood leaves out what the open buy orders from before this start hold: nothing shows yet"
                " that they belong to the account of this key.")

    def _to_save(self, order_id: str, order: Dict[str, Any], *args) -> Dict[str, Any]:
        """Also whether the booked value of its fills is one by the average price: the text of the number does not show it."""
        report = self._booked_reports.get(order_id)
        if report is not None and isinstance(report.quote, _ValueByAverage):
            order = {**order, self._VALUE_BY_AVERAGE_STATE_KEY: True}
        return super()._to_save(order_id, order, *args)

    # === Requests ===

    async def _signed_get(self, path_url: str, query: str = "") -> Any:
        """
        If Robinhood refuses the key or the signature of any read, the connector is not ready until the balances could be read
        again. The base class sees to that, but by itself it hears only of the balances and of the orders.

        :param query: with its question mark. It stands in the URL, because it is signed too.
        """
        try:
            return await self._api_get(path_url=path_url + query, limit_id=path_url, is_auth_required=True)
        except PolledRefusalError as error:
            if error.status not in KEY_REFUSED_STATUSES:
                raise
            self._note_refused_account()
            raise PolledAuthError(f"Robinhood refused the key or the signature ({error}).") from None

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
        """NaN for everything that is no finite number. Whoever uses it has to look for that."""
        try:
            number = Decimal(str(value))
        except InvalidOperation:
            return s_decimal_NaN
        return number if number.is_finite() else s_decimal_NaN

    @classmethod
    def _price(cls, value: Any) -> Decimal:
        """
        A price with each digit that came: rounded to a float, a bid above the ask could look the same as the ask. NaN if it is
        no price, or if an order book, which has floats, would have zero or infinity for it.
        """
        price = cls._decimal(value)
        return price if 0 < float(price) < math.inf else s_decimal_NaN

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
        return await self._request_all_rows(self.trading_rules_request_path)

    async def _make_trading_pairs_request(self) -> List[Dict[str, Any]]:
        return await self._request_all_rows(self.trading_pairs_request_path)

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
        amount_step = self._amount_step(self._decimal(row.get("asset_increment")))
        price_step, max_amount, min_value = numbers = [
            self._decimal(row.get(name)) for name in ("quote_increment", "max_order_size", "min_order_amount")]
        if amount_step is None or not all(number.is_finite() for number in numbers) or max_amount <= 0 or min_value < 0:
            return None
        if price_step < Decimal("1E-18"):  # finer than documented, and get_price could fail at the rounding to such a step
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

    # === Balances ===

    async def _read_balances(self) -> Dict[str, Tuple[Decimal, Decimal]]:
        """
        Only an answer that the base class finds good decides which account this connector belongs to, and counts for a start.
        That is the start in which it was asked for: a stop of the network does not end the read of somebody else than the poll.
        And only the total of such an answer is one that the log has to call an estimate.
        """
        start = self._starts
        balances = await super()._read_balances()
        self._account_number, self._good_start = self._answered_account, start
        total, buying_power = balances["USD"]
        if total != buying_power and not self._has_logged_estimate:
            self._has_logged_estimate = True
            self.logger().info(
                "The USD total of Robinhood is an estimate while buy orders are open: the buying power, and for each of these"
                " orders its price times the amount that is not filled, with the fee at the standard rate.")
        return balances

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
        """
        The total and the available amount of each coin. If one row cannot be right, none of them is taken. The base class
        looks whether the amounts are numbers, and whether more is available than there is.

        USD is no coin: the account tells the buying power. A row for it would be replaced by that before the base class sees it.
        """
        coins = {}
        for row in holdings:
            token = row.get("asset_code")
            if not isinstance(token, str) or not token:
                raise PolledAnswerIncompleteError("A holding at Robinhood has no name.")
            if token == "USD":
                raise PolledAnswerIncompleteError("Robinhood shows USD among the coins, and not only as buying power.")
            if row.get("account_number") != account_number:
                raise PolledAnswerIncompleteError("A holding at Robinhood is not one of this account.")
            amounts = tuple(self._decimal(row.get(name)) for name in ("total_quantity", "quantity_available_for_trading"))
            if any(amount.is_finite() and amount < 0 for amount in amounts):
                raise PolledAnswerIncompleteError("An amount of a holding at Robinhood is below zero.")
            if token in coins:
                raise PolledAnswerIncompleteError("Robinhood shows a holding twice.")
            coins[token] = amounts
        return coins

    @staticmethod
    def _is_open_buy(order: InFlightOrder) -> bool:
        """
        Only one that Robinhood has named. While its placing is under way, or if nobody can say whether it has arrived, its money
        can still be in the buying power, and would count twice.
        """
        return (
            order.trade_type is TradeType.BUY and order.current_state in (OrderState.OPEN, OrderState.PARTIALLY_FILLED)
            and order.exchange_order_id not in (None, "", POLLED_CONSTANTS.UNKNOWN_EXCHANGE_ORDER_ID))

    async def _request_balances(self) -> Dict[str, Tuple[Decimal, Decimal]]:
        """
        Robinhood tells the USD that can be spent, and not those that open orders hold. So the total is an estimate: what the
        open buy orders can still cost is added, with the fee at the standard rate.

        Only an order counts that was open before the first request and still is after the last one, with what it lacks then. The
        money of another one can be in the buying power or in a coin already, so the total would be too high. A fill that the
        bot has not read yet still counts as open money, until it is read.

        All orders that were started in here belong to the account of the first good answer. So another account is refused for as
        long as this connector exists, also after a stop: its money would be added up with the orders of the first one. Orders
        from before the start of the bot count as soon as a report of this account about them was used: see _apply_snapshot.
        """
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
        held = sum(
            self._highest_cost(order, order.amount - order.executed_amount_base)
            for order in open_buys if self._is_open_buy(order))
        balances["USD"] = (buying_power + held, buying_power)
        self._answered_account = account_number
        return balances

    # === Prices ===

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

    # === Placing ===

    def _new_client_order_id(self) -> str:
        return str(uuid.uuid4())

    async def _send_order(self, order: InFlightOrder) -> str:
        """
        The definition calls the two amounts numbers, the sample program sends texts. So they leave as texts, each digit written
        out. If that is wrong, Robinhood refuses the order with HTTP 400 and has not placed it.

        The first exchange order id stays for good. So it is taken only from an answer that says in each part that it is about
        this order. Otherwise the outcome is unknown, and the order is looked up.
        """
        if self._account_number is None:
            raise OrderNotSentError("The account of this key at Robinhood is not known yet.")
        account = {"account_number": self._account_number}
        identity = {
            "client_order_id": order.client_order_id, "side": order.trade_type.name.lower(), "symbol": order.trading_pair}
        answer = await self._api_post(
            path_url=f"{CONSTANTS.ORDERS_PATH_URL}?{urlencode(account)}", limit_id=CONSTANTS.PLACE_POOL, is_auth_required=True,
            data={
                **identity,
                "type": "limit",
                "limit_order_config": {
                    "asset_quantity": f"{order.amount:f}",
                    "limit_price": f"{order.price:f}",
                    "time_in_force": "gtc",
                },
            })
        said = answer if isinstance(answer, dict) else {}
        said = {**said, "client_order_id": self._order_id(said.get("client_order_id"))}
        if any(said.get(name) != value for name, value in {**account, **identity}.items()):
            raise PolledAnswerIncompleteError("The answer to the placing is not about this order.")
        return self._order_id(said.get("id"))  # the base class takes None and the empty text for no id

    def _is_place_refusal(self, error: Exception) -> bool:
        """
        Only with one of the listed statuses and the documented form of an error, which gives it a code: see ErrorAnswers. An error
        about the client order id is none, because an order with this id can exist already: see OrderErrorAnswers.
        """
        return (
            isinstance(error, PolledRefusalError) and not isinstance(error, web_utils.RobinhoodClientOrderIdError)
            and error.status in CONSTANTS.PLACE_REFUSAL_STATUSES and error.code != "")

    # === Status and fills ===

    async def _request_order_snapshot(self, order: InFlightOrder) -> Optional[PolledOrderSnapshot]:
        """
        Reads the list from around the time at which the order was sent, however long ago that is, and looks for its client order
        id. None only if all pages could be read and none has it. That does not prove that there is no such order.

        The base class sees only what is returned here. So this also looks whether another row has the exchange order id of the
        order: one of the two rows is wrong then, and nobody knows which.
        """
        sent_at, window, order_id = order.creation_timestamp, CONSTANTS.ROBINHOOD_LOOKUP_WINDOW, order.client_order_id
        listed = await self._request_orders(
            symbol=order.trading_pair, created_at_start=self._time_text(sent_at - window),
            created_at_end=self._time_text(sent_at + window))
        ids = {order.exchange_order_id, *(row.exchange_order_id for row in listed if row.client_order_id == order_id)}
        ids -= {None, ""}
        about = [row for row in listed if row.client_order_id == order_id or row.exchange_order_id in ids]
        if not all(row.client_order_id == order_id and row.says_the_same_as(about[0]) for row in about):
            raise PolledAnswerIncompleteError(
                "A list of Robinhood says two different things about the order, or has its exchange order id for another one too.")
        return about[0] if about else None

    async def _request_changed_snapshots(self, since: float) -> List[PolledOrderSnapshot]:
        """In whatever state they are, so an order that has ended is in the list too."""
        return await self._request_orders(updated_at_start=self._time_text(since - CONSTANTS.ROBINHOOD_UPDATE_OVERLAP))

    async def _request_orders(self, **parameters: str) -> List[PolledOrderSnapshot]:
        """
        All pages of the list of orders. The balances tell which account it is. The first status pass asks for them at the same
        time, so here it mostly waits for that answer only, and sends no request of its own.
        """
        if self._account_number is None:
            await self._update_balances()
        account_number = self._account_number
        rows = await self._request_all_rows(CONSTANTS.ORDERS_PATH_URL, account_number=account_number, **parameters)
        if any(row.get("account_number") != account_number for row in rows):
            raise PolledAnswerIncompleteError("An order at Robinhood is not one of this account.")
        return [self._snapshot_of(row) for row in rows]

    def _apply_snapshot(self, order: InFlightOrder, snapshot: PolledOrderSnapshot):
        """
        The average price is documented as a double. So a value by it can differ from the one of the executions in the last
        digits. The base class does not use a report with another value for the same filled amount, and an order could never end
        after its executions were missing once. So if one of the two values is by the average, and they differ by no more than a
        double does, the booked one stays. Two values that are both from executions have to be equal.

        So the first value from executions takes the place of one by the average, once its report was used. Each later one is
        compared with that. The trade that is booked stays as it is, so the trades of an order can differ from its total value
        by as much as the average did.

        A report that is used also shows that the order belongs to this account, for the USD total: see restore_tracking_states.
        One that is not used shows nothing, and changes nothing here.
        """
        order_id, value = order.client_order_id, snapshot.cumulative_quote
        kept, is_exact_now = self._booked_reports.get(order_id), False
        if (kept is not None and kept.base == snapshot.cumulative_base and None not in (value, kept.quote)
                and any(isinstance(number, _ValueByAverage) for number in (value, kept.quote))
                and math.isclose(value, kept.quote, rel_tol=1E-12)):
            snapshot = replace(snapshot, cumulative_quote=kept.quote)
            is_exact_now = not isinstance(value, _ValueByAverage)
        super()._apply_snapshot(order, snapshot)
        self._orders_of_unknown_account.discard(order_id)
        if is_exact_now and order_id in self._booked_reports:  # it is not in there any more if the order has ended
            self._booked_reports[order_id] = kept._replace(quote=value)
            self._commit_tracking_states()  # nothing has filled, so nobody else would save it

    def _snapshot_of(self, row: Dict[str, Any]) -> PolledOrderSnapshot:
        """Never raises, whatever a field has in it: the row can be one of somebody else, and must not spoil the others."""
        filled = self._decimal(row.get("filled_asset_quantity"))
        average_price = self._price(row.get("average_price"))
        return PolledOrderSnapshot(
            client_order_id=self._order_id(row.get("client_order_id")), exchange_order_id=self._order_id(row.get("id")),
            trading_pair=row.get("symbol"), is_buy={"buy": True, "sell": False}.get(str(row.get("side"))),
            state=CONSTANTS.ORDER_STATE.get(str(row.get("state"))),
            cumulative_base=filled, cumulative_quote=self._value_of_fills(row, filled, average_price),
            average_price=self._rounded(average_price),
            cumulative_fee=self._rounded(self._decimal(row.get("fee_charged"))), fee_token="USD",
            update_time=self._seconds(row.get("updated_at")))

    @staticmethod
    def _order_id(value: Any) -> Optional[str]:
        """
        Both ids of an order are documented as UUIDs. Anything else in their place can be the number of the account too. It becomes
        the empty text, the id of no order, so it gets into no saved order, no event and no log line.

        Capital and small letters are the same in a UUID, but ids are compared as texts from here on. So all are in small ones,
        as those that this connector makes. Otherwise one exchange order id could stand for two orders, and nobody would see it.
        """
        if value is None:
            return None
        return value.lower() if isinstance(value, str) and _UUID.fullmatch(value) else ""

    def _value_of_fills(self, row: Dict[str, Any], filled: Decimal, average_price: Decimal) -> Optional[Decimal]:
        """
        What all fills are worth without the fee: the sum over the executions. If some are missing it is the average price times
        the filled amount, and None without that.
        """
        value = self._value_of_executions(row, filled)
        if value is not None:
            return value
        by_average = self._rounded(_EXACT.multiply(average_price, filled))
        return None if by_average.is_nan() else _ValueByAverage(by_average)

    def _value_of_executions(self, row: Dict[str, Any], filled: Decimal) -> Optional[Decimal]:
        """
        Each execution counts as often as it is in the list. None if they do not reach the filled amount, or if one has no price.

        If they have more than the filled amount, that one is too old, and the order could end without its last fill. So the
        value is a NaN then, and the report is not used. An execution without a price has filled all the same, and one whose
        amount cannot be read has filled something.

        The two amounts are compared digit by digit, although the filled one is documented as a double and the executions are
        texts. A sum with more digits than a double has never fits then. If the double is above it, the average says the value.
        If it is below, nobody can tell it from an amount that is too old: the report is not used, and the order stays open.
        """
        executions = row.get("executions")
        listed, value, lacks_amount, lacks_price = Decimal(0), Decimal(0), False, False
        with localcontext(_EXACT):
            for execution in executions if isinstance(executions, list) else ():
                parts = execution if isinstance(execution, dict) else {}
                price, quantity = (self._decimal(parts.get(name)) for name in ("effective_price", "quantity"))
                if quantity.is_nan() or quantity < 0:
                    lacks_amount = True
                elif quantity > 0:
                    listed, lacks_price = listed + quantity, lacks_price or price.is_nan() or price <= 0
                    value += price * quantity
            is_reached = filled == listed
            if (lacks_amount if is_reached else listed > filled):
                return s_decimal_NaN
            return self._rounded(value) if is_reached and not lacks_price else None

    @staticmethod
    def _rounded(number: Decimal) -> Decimal:
        """
        With 18 decimal places and 27 digits at most, because the base class uses no report with a number that has more. A product
        has that easily, and so has a double close to zero. What is no finite number, or is too large, stays that.
        """
        if not number.is_finite():
            return number
        places = min(18, 27 - max(1, number.adjusted() + 1))
        return number if -number.as_tuple().exponent <= places else number.quantize(Decimal(1).scaleb(-places), context=_EXACT)

    @staticmethod
    def _time_text(moment: float) -> str:
        """As in the sample program, in whole seconds."""
        return datetime.fromtimestamp(max(moment, 0), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    @staticmethod
    def _seconds(time_text: Any) -> Optional[float]:
        """None if it is no time with its zone. The base class takes the time of this computer then."""
        try:
            moment = datetime.fromisoformat(time_text)
        except (TypeError, ValueError):
            return None
        return None if moment.tzinfo is None else moment.timestamp()

    # === Cancelling: not built yet ===

    async def _place_cancel(self, order_id: str, tracked_order: InFlightOrder):
        raise NotImplementedError
