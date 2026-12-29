import asyncio
import math
import re
import uuid
from dataclasses import dataclass, replace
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


class RefusedReads(RESTPostProcessorBase):
    """
    Ends a read whose key or signature was refused as soon as the status is there. The body of the error comes after that. If
    it is late, the read would be given up while it waits, and look like one that got no answer at all.

    Only for reads: they need nothing but the status. What the refusal of an order proves depends on the form of its body.
    """

    async def post_process(self, response: RESTResponse) -> RESTResponse:
        if response.method is not RESTMethod.GET or response.status not in KEY_REFUSED_STATUSES:
            return response
        response._aiohttp_response.close()  # if the text is still missing, no other request may get this connection
        raise PolledRefusalError(response.status, "", web_utils.ERROR_STATUS_TEXTS[response.status])


@dataclass(frozen=True)
class RobinhoodOrderSnapshot(PolledOrderSnapshot):
    """
    said_value is the value of the fills by the report itself, if cumulative_quote is the booked one in its place and the two
    differ by more than 0.01 percent, else None. Only the log needs it.
    """
    said_value: Optional[Decimal] = None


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
        self._orders_with_two_values = set()  # client order ids that the log has named since the start: see _check_snapshot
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
        factory._rest_post_processors.insert(0, RefusedReads())  # before the one that waits for the body of an error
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
        self._orders_of_unknown_account |= set(saved_states) - known
        if any(self._is_open_buy(order) for order_id, order in self.in_flight_orders.items()
               if order_id in self._orders_of_unknown_account):
            self.logger().info(
                "The USD total of Robinhood leaves out what the open buy orders from before this start hold: nothing shows yet"
                " that they belong to the account of this key.")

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
        Only with one of the listed statuses and the documented form of an error, which gives it a code: see ErrorAnswers.

        What the error says in words does not count. The base class sends each order once and follows no redirect, so also an
        answer that this order exists already cannot be about one of this bot that is on the exchange. The one exception is an
        error whose attr is client_order_id: nobody can say then what became of the order, and it is looked up.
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
        reports = [self._with_booked_value(self._snapshot_of(row)) for row in rows]
        # A list can show an order twice, and one row is used then. So each of the two has the value that the log has to name.
        said = {report.exchange_order_id: report.said_value for report in reports if report.said_value is not None}
        return [replace(report, said_value=said.get(report.exchange_order_id)) for report in reports]

    def _apply_snapshot(self, order: InFlightOrder, snapshot: PolledOrderSnapshot):
        """
        A report that is used also shows that the order belongs to this account, for the USD total: see restore_tracking_states.
        One that is not used shows nothing.
        """
        super()._apply_snapshot(order, snapshot)
        self._orders_of_unknown_account.discard(order.client_order_id)

    def _with_booked_value(self, snapshot: PolledOrderSnapshot) -> PolledOrderSnapshot:
        """
        The filled amount decides whether there is something new. If it is the one that is booked, the report gets the booked
        value and no price: the average is a rounded number, and the base class would not use an end with another value. If it is
        more, the value is that of the executions, or without it the average price times the filled amount, and never below the
        booked one. The base class still books no fill that is worth nothing, so a report whose value has not risen is not used,
        and the order stays open.

        This comes before any two reports are compared. A list can show an order twice, as when a new one moves its pages while
        they are read, and prices that say nothing new must not make the two rows contradict each other. The list of the changes
        also shows an order for a while after its end, and what is booked counts then too.

        The average price is one of all executions. If the filled amount is too old and lacks some of them, what is new can get
        a price by it that the limit of the order does not allow. Such a report gets a NaN as its value, so it is not used, and
        the order stays open until a later one. The limit has 0.01 percent of room, because the average is a rounded number: a
        fill at the limit itself must not keep the order open for ever. Any other NaN stays one: see _value_of_executions.
        """
        order_id, value = snapshot.client_order_id, snapshot.cumulative_quote
        if order_id is None:  # the base class goes by the exchange order id then
            order_id = next(iter(self._owners_of_ids.get(snapshot.exchange_order_id, ())), None)
        ended, order = self._ended_orders.get(order_id), self._order_tracker.active_orders.get(order_id)
        kept = self._booked_reports.get(order_id) if ended is None else ended.report
        filled, is_by_average = snapshot.cumulative_base, value is None
        if is_by_average:
            by_average = self._rounded(_EXACT.multiply(snapshot.average_price, filled))
            value = None if by_average.is_nan() else by_average
        snapshot = replace(snapshot, cumulative_quote=value, average_price=self._rounded(snapshot.average_price))
        if kept is None or (value is not None and value.is_nan()):
            return snapshot
        if filled == kept.base:
            is_another = value is not None and abs(value - kept.quote) > kept.quote / 10000  # by more than 0.01 percent
            return replace(
                snapshot, cumulative_quote=kept.quote, average_price=None, said_value=value if is_another else None)
        if value is None:
            return snapshot
        if is_by_average and order is not None:
            with localcontext(_EXACT):
                at_limit = order.price * (filled - kept.base)
                above = value - kept.quote - at_limit
                if (above if order.trade_type is TradeType.BUY else -above) > at_limit / 10000:
                    return replace(snapshot, cumulative_quote=s_decimal_NaN)
        return replace(snapshot, cumulative_quote=max(value, kept.quote))

    def _check_snapshot(self, order: Any, snapshot: RobinhoodOrderSnapshot, kept: Any):
        """
        The base class asks here whether a report fits the order, also after the end of that. Only one that is used can use up
        the line about another value for the booked amount: there is one for each order, until the next start of the bot. A
        report that calls the order filled with less than its amount gets through here, and the base class refuses it later.
        """
        super()._check_snapshot(order, snapshot, kept)
        order_id = order.client_order_id
        lacks_fills = snapshot.state is OrderState.FILLED and snapshot.cumulative_base != order.amount
        if snapshot.said_value is None or lacks_fills or order_id in self._orders_with_two_values:
            return
        self._orders_with_two_values.add(order_id)
        self.logger().warning(
            f"The fills of order {order_id} are booked with a value of {kept.quote} USD. By a later report about the same"
            f" filled amount it is {snapshot.said_value} USD. What is booked stays.")

    def _snapshot_of(self, row: Dict[str, Any]) -> PolledOrderSnapshot:
        """
        Never raises, whatever a field has in it: the row can be one of somebody else, and must not spoil the others. The value
        is only that of the executions here, and the average price has each of its digits: see _with_booked_value.
        """
        filled = self._decimal(row.get("filled_asset_quantity"))
        return RobinhoodOrderSnapshot(
            client_order_id=self._order_id(row.get("client_order_id")), exchange_order_id=self._order_id(row.get("id")),
            trading_pair=row.get("symbol"), is_buy={"buy": True, "sell": False}.get(str(row.get("side"))),
            state=CONSTANTS.ORDER_STATE.get(str(row.get("state"))),
            cumulative_base=filled, cumulative_quote=self._value_of_executions(row, filled),
            average_price=self._price(row.get("average_price")),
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

    def _value_of_executions(self, row: Dict[str, Any], filled: Decimal) -> Optional[Decimal]:
        """
        What all fills are worth without the fee, if the executions add up to the filled amount exactly. Each one counts as often
        as it is in the list. None if they do not, or if one has no price that can be read.

        If they have more than the filled amount, that one is too old, and the order could end without its last fill. So the
        value is a NaN, the report is not used, and the order stays open until a later one. An execution without a price has
        filled all the same, and one whose amount cannot be read has filled something.

        The filled amount is documented as a double, and the executions are texts. A sum with more digits than a double has
        never fits then, and the average says the value. If the double is below the sum, that goes for an open order only.
        Nobody can tell it from an amount that is too old by its last digit, so an end with it is not used.
        """
        is_open = CONSTANTS.ORDER_STATE.get(str(row.get("state"))) in (OrderState.OPEN, OrderState.PARTIALLY_FILLED)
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
            said, has = float(filled), float(listed)
            if has > said or (has == said and lacks_amount) or (listed > filled and not is_open):
                return s_decimal_NaN
            return self._rounded(value) if listed == filled and not lacks_price else None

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
