import asyncio
import re
from collections import Counter
from dataclasses import replace
from decimal import ROUND_FLOOR, Context, Decimal
from typing import Any, Dict, List, Optional, Set, Tuple

from bidict import bidict

from hummingbot.connector.constants import s_decimal_NaN
from hummingbot.connector.exchange.crypto_com import (
    crypto_com_constants as CONSTANTS,
    crypto_com_web_utils as web_utils,
)
from hummingbot.connector.exchange.crypto_com.crypto_com_api_order_book_data_source import (
    CryptoComAPIOrderBookDataSource,
    SpotMarket,
    read_market_number,
    read_number,
    read_rows,
)
from hummingbot.connector.exchange.crypto_com.crypto_com_auth import CryptoComAuth
from hummingbot.connector.trading_rule import TradingRule
from hummingbot.connector.utilities.polled_exchange.polled_errors import (
    OrderNotSentError,
    PolledAnswerIncompleteError,
    PolledAuthError,
    PolledRefusalError,
)
from hummingbot.connector.utilities.polled_exchange.polled_exchange_base import (
    _EXACT,
    _PLACING,
    PolledExchangeBase,
    PolledOrderSnapshot,
    _BookedReport,
    _has_few_digits,
    _is_number,
)
from hummingbot.connector.utilities.polled_exchange.polled_order_book_data_source import (
    PolledBook,
    PolledQuote,
    _is_positive,
)
from hummingbot.connector.utils import combine_to_hb_trading_pair
from hummingbot.core.api_throttler.data_types import RateLimit
from hummingbot.core.data_type.common import OrderType, TradeType
from hummingbot.core.data_type.in_flight_order import InFlightOrder, OrderState, TradeUpdate
from hummingbot.core.data_type.order_book_tracker_data_source import OrderBookTrackerDataSource
from hummingbot.core.data_type.trade_fee import TradeFeeBase
from hummingbot.core.utils.estimate_fee import build_trade_fee
from hummingbot.core.web_assistant.auth import AuthBase
from hummingbot.core.web_assistant.connections.data_types import RESTRequest
from hummingbot.core.web_assistant.web_assistants_factory import WebAssistantsFactory


class CryptoComExchange(PolledExchangeBase):
    """
    The Exchange of Crypto.com, spot against USD only. Built from its documentation; nobody has called this interface yet.

    It knows the trading rules, the balances and the prices, places and cancels limit orders, and reads what becomes of them.
    """

    ORDER_POLL_INTERVAL = 5.0
    QUOTE_POLL_INTERVAL = CONSTANTS.CRYPTO_COM_BOOK_POLL_INTERVAL
    CAN_CANCEL_BY_CLIENT_ORDER_ID = True
    ONLY_NOT_FOUND_LOSES_AN_ORDER = True
    RECOGNIZES_NOT_FOUND_ORDERS = True
    # What only this connector has to know of an order is saved with the order itself, under this key. See _to_save.
    _ORDER_STATE_KEY = "crypto_com_order"

    web_utils = web_utils

    def __init__(self,
                 crypto_com_api_key: str,
                 crypto_com_secret_key: str,
                 balance_asset_limit: Optional[Dict[str, Dict[str, Decimal]]] = None,
                 rate_limits_share_pct: Decimal = Decimal("100"),
                 trading_pairs: Optional[List[str]] = None,
                 trading_required: bool = True):
        self._api_key = crypto_com_api_key
        self._secret_key = crypto_com_secret_key
        self._trading_pairs = [] if trading_pairs is None else trading_pairs
        self._trading_required = trading_required
        self.markets: Dict[str, SpotMarket] = {}  # of each pair that has a trading rule
        # One read at a time. The last one that was sent is then the last one that is taken, whatever takes how long.
        self._instruments_lock = asyncio.Lock()
        # Three by client order id, until the order ends. The first two are saved with it: the symbol that it was sent for, and
        # of its fees the token, the total that the exchange had named with the last fill, and the sizes of all changes of
        # that total added up. The last one has the orders about which a look-up has given a report that could be used, since
        # the start. For the shared base an order is shown by any report: see its _shown_orders.
        self._sent_symbols: Dict[str, str] = {}
        self._fee_totals: Dict[str, Tuple[str, Decimal, Decimal]] = {}
        self._looked_up_orders: Set[str] = set()
        self._cancels_under_way: Counter = Counter()  # by client order id: how many of them right now, see _was_shown
        super().__init__(balance_asset_limit, rate_limits_share_pct)

    @property
    def name(self) -> str:
        return CONSTANTS.EXCHANGE_NAME

    @property
    def authenticator(self) -> AuthBase:
        return CryptoComAuth(self._api_key, self._secret_key)

    @property
    def rate_limits_rules(self) -> List[RateLimit]:
        return CONSTANTS.RATE_LIMITS

    @property
    def domain(self) -> str:
        return ""  # there is one address only

    @property
    def client_order_id_max_length(self) -> int:
        return CONSTANTS.MAX_CLIENT_ORDER_ID_LENGTH

    @property
    def trading_rules_request_path(self) -> str:
        return CONSTANTS.INSTRUMENTS_METHOD

    @property
    def trading_pairs_request_path(self) -> str:
        return CONSTANTS.INSTRUMENTS_METHOD

    @property
    def check_network_request_path(self) -> str:
        """Without the instruments nothing works. The last prices of the tickers can be missing."""
        return CONSTANTS.INSTRUMENTS_METHOD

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
        return [OrderType.LIMIT, OrderType.LIMIT_MAKER]

    def _is_order_not_found_during_status_update_error(self, status_update_exception: Exception) -> bool:
        """Only the answer that the documentation has for it: the code 40401, which comes with HTTP 200."""
        return isinstance(status_update_exception, PolledRefusalError) and (
            (status_update_exception.status, status_update_exception.code) == (200, CONSTANTS.CRYPTO_COM_NOT_FOUND_CODE))

    def _is_order_not_found_during_cancelation_error(self, cancelation_exception: Exception) -> bool:
        return False  # whatever a cancel is answered, only a look at the order says how it ended

    def _create_web_assistants_factory(self) -> WebAssistantsFactory:
        """Nothing else makes one: the shared base puts its connections into this one, and only those follow no redirect."""
        return WebAssistantsFactory(
            throttler=self._throttler, auth=self._auth, rest_pre_processors=[web_utils.CryptoComContentType()],
            rest_post_processors=[web_utils.CryptoComAnswerCheck()])

    def _create_order_book_data_source(self) -> OrderBookTrackerDataSource:
        return CryptoComAPIOrderBookDataSource(trading_pairs=self._trading_pairs, connector=self)

    async def _make_network_check_request(self):
        """
        A fresh order book shows that the exchange answers, so nothing is asked then. A check that fails stops the network and
        empties all books: one method that fails alone must not do that while the books still come.
        """
        quotes = [self._last_good_quote(trading_pair) for trading_pair in self.markets]  # also of a pair that nobody polls
        if all(quote is None or quote.is_old for quote in quotes):  # also if there is no pair
            await super()._make_network_check_request()

    # === Trading rules ===

    async def _update_trading_rules(self):
        async with self._instruments_lock:
            await super()._update_trading_rules()

    async def _initialize_trading_pair_symbol_map(self):
        """
        At a start the prices need the symbols while the loop for the rules begins, too. Whoever waits here for that loop can
        have the symbols by then. Another list would at best be the same one, and otherwise not fit to the rules.
        """
        async with self._instruments_lock:
            if not self.trading_pair_symbol_map_ready():
                await super()._initialize_trading_pair_symbol_map()

    async def _make_trading_rules_request(self) -> List[Dict[str, Any]]:
        """
        The instruments of all pages. The documentation says that the value of `next_cursor` goes into the parameter `cursor` of
        the next request, and that it is a text. If a page fails there is no list at all, as the pairs on it would seem to be
        gone. The same goes for a cursor that is no text: it does not say whether there is another page.
        """
        instruments, parameters = [], None
        for _ in range(CONSTANTS.MAX_INSTRUMENT_PAGES):
            answer = await asyncio.wait_for(
                self._api_get(path_url=self.trading_rules_request_path, params=parameters),
                timeout=CONSTANTS.CRYPTO_COM_INSTRUMENTS_REQUEST_TIMEOUT)
            instruments.extend(read_rows(answer))
            cursor = answer["result"].get("next_cursor")
            if cursor is None or cursor == "":
                return instruments
            if not isinstance(cursor, str):
                raise PolledAnswerIncompleteError("The list of the instruments does not say whether it goes on.")
            parameters = {"cursor": cursor}
        raise PolledAnswerIncompleteError("The list of the instruments does not end.")

    async def _make_trading_pairs_request(self) -> List[Dict[str, Any]]:
        return await self._make_trading_rules_request()

    async def _format_trading_rules(self, exchange_info_dict: List[Dict[str, Any]]) -> List[TradingRule]:
        return list(self._spot_rules(exchange_info_dict).values())

    def _initialize_trading_pair_symbols_from_exchange_info(self, exchange_info: List[Dict[str, Any]]):
        """
        The same pairs that have a trading rule, so no other instrument is ever asked for.

        A pair keeps its SpotMarket only if nothing about it has changed since the last list. After a change it has a new one for
        good. So no price from before is ever shown again, also if an earlier rule comes back, and also if the request for that
        price is still under way by then.
        """
        markets = {}
        for symbol, rule in self._spot_rules(exchange_info).items():
            known, market = self.markets.get(rule.trading_pair), SpotMarket(symbol, rule.min_price_increment)
            markets[rule.trading_pair] = known if known == market else market
        self.markets = markets
        self._set_trading_pair_symbol_map(bidict({market.symbol: pair for pair, market in self.markets.items()}))

    @classmethod
    def _spot_rules(cls, instruments: List[Dict[str, Any]]) -> Dict[str, TradingRule]:
        """
        The rule of each instrument that is traded here, by its symbol.

        One that has no rule takes none from the others. But a pair with two symbols has none, as it is not clear which one is
        meant. Neither has a symbol whose rows say different things, for example that it is tradable and that it is not. Two
        pages of the list can overlap, so the same row twice is fine.
        """
        rules = {}
        for instrument in instruments:
            symbol = instrument.get("symbol")
            if isinstance(symbol, str) and symbol:
                rule = cls._spot_rule(instrument)
                meaning = rule and (rule.trading_pair, rule.min_price_increment, rule.min_base_amount_increment)
                rules[symbol, meaning] = rule
        meanings = Counter(symbol for symbol, _ in rules)
        symbols = Counter(rule.trading_pair for rule in rules.values() if rule is not None)
        return {
            symbol: rule for (symbol, _), rule in rules.items()
            if rule is not None and meanings[symbol] == symbols[rule.trading_pair] == 1}

    @classmethod
    def _spot_rule(cls, instrument: Dict[str, Any]) -> Optional[TradingRule]:
        """
        None if the instrument is not traded here or cannot be read. It has to be spot, tradable and against USD. A perpetual can
        be tradable and have the same two currencies, so the type decides. That the type of spot is CCY_PAIR is not in the
        documentation. If it is another one, there are no pairs.
        """
        base, quote = instrument.get("base_ccy"), instrument.get("quote_ccy")
        if instrument.get("inst_type") != CONSTANTS.CRYPTO_COM_SPOT_INST_TYPE or instrument.get("tradable") is not True:
            return None
        if quote != CONSTANTS.QUOTE_CURRENCY or not isinstance(base, str) or not base:
            return None
        try:
            price_step = read_number(instrument.get("price_tick_size"))
            # As a market number, because the shared base makes a fraction of it. One like 1E-999999999 would take for ever.
            amount_step = cls._amount_step(read_market_number(instrument.get("qty_tick_size")))
            if price_step <= 0 or amount_step is None:
                return None
            return TradingRule(
                combine_to_hb_trading_pair(base, quote),
                min_order_size=amount_step,  # the documentation calls qty_tick_size the smallest quantity, too
                min_price_increment=price_step,
                min_base_amount_increment=amount_step,
                supports_market_orders=False)
        except (ValueError, PolledAnswerIncompleteError):
            return None  # ValueError: a currency with a hyphen, at which the bot cuts the name of a pair

    # === Prices and balances ===

    def _last_good_quote(self, trading_pair: str) -> Optional[PolledQuote]:
        """
        None, too, if the pair is gone or its symbol or price step has changed since the price was asked for: it is the one of
        the old symbol, or was checked with the old step. Not by ==: after a change there and back the two are equal, but not
        the same one. See _initialize_trading_pair_symbols_from_exchange_info.
        """
        quote = super()._last_good_quote(trading_pair)
        return quote if quote is not None and quote.book.market is self.markets.get(trading_pair) else None

    async def _update_quotes(self, trading_pairs: List[str]):
        """
        Without the symbols nothing can be asked, so the first poll gets them before its time begins to run. In that time a slow
        list of the instruments would leave too little for a book without an answer, and the prices of all pairs would be lost
        with it. If the symbols cannot be read, that is logged, and the poll asks for nothing.
        """
        await self.trading_pair_symbol_map()
        await super()._update_quotes(trading_pairs)

    async def _request_quotes(self, trading_pairs: List[str]) -> Dict[str, PolledBook]:
        return await self._orderbook_ds.request_books(trading_pairs)

    async def get_last_traded_prices(self, trading_pairs: List[str]) -> Dict[str, float]:
        """
        One poll for all pairs without a fresh quote. The base class would make one for each of them, and each poll asks for the
        last prices of all pairs. A pair without a good price is left out. If no pair has one, that is an error.
        """
        quotes = {trading_pair: self._last_good_quote(trading_pair) for trading_pair in trading_pairs}
        to_ask = [trading_pair for trading_pair, quote in quotes.items() if quote is None or quote.is_old]
        if to_ask:
            try:
                await self._update_quotes(to_ask)
            except Exception:
                if len(to_ask) == len(quotes):
                    raise
            finally:
                self._orderbook_ds.update_books()  # the books must not go on showing a quote that was too old
        quotes = {trading_pair: self._orderbook_ds.quote_to_show(trading_pair) for trading_pair in quotes}
        prices = {trading_pair: float(quote.book.price) for trading_pair, quote in quotes.items() if quote is not None}
        if quotes and not prices:
            raise PolledAnswerIncompleteError(f"There is no good price for {', '.join(quotes)}.")
        return prices

    async def _request_balances(self) -> Dict[str, Tuple[Decimal, Decimal]]:
        """
        From `position_balances` only. The amounts next to it, like total_available_balance, are about margin, and
        `isolated_positions` about derivatives.
        """
        rows = read_rows(await self._read_account(CONSTANTS.USER_BALANCE_METHOD, {}))
        if not rows:  # also an account without money has its row
            raise PolledAnswerIncompleteError("The answer about the balances has no account.")
        balances = {}
        for row in rows:
            positions = row.get("position_balances")
            if not isinstance(positions, list) or not all(isinstance(position, dict) for position in positions):
                raise PolledAnswerIncompleteError("The answer about the balances lacks the list of the tokens.")
            for position in positions:
                token = position.get("instrument_name")
                total, reserved = read_number(position.get("quantity")), read_number(position.get("reserved_qty"))
                # A reserved amount below zero is looked for here: the rounding below can hide it from the shared base.
                if not isinstance(token, str) or not token or token in balances or reserved < 0:
                    raise PolledAnswerIncompleteError("An entry in the answer about the balances is not clear.")
                # More digits than a Decimal keeps are cut off, so that it is never more than there is.
                balances[token] = total, Context(rounding=ROUND_FLOOR).subtract(total, reserved)
        return balances

    async def _api_post(self, *args, **kwargs):
        """
        Every signed request comes through here, and nothing else does. HTTP 401 and 403 say by themselves that the exchange
        refuses the key, so from then on no new order is sent until the balances can be read again. The error stays as it is:
        it says nothing about an order that was being placed or cancelled.
        """
        try:
            return await super()._api_post(*args, **kwargs)
        except PolledRefusalError as error:
            if error.status in CONSTANTS.AUTH_REFUSAL_STATUSES:
                self._note_refused_account()
            raise

    async def _read_account(self, method: str, parameters: Dict[str, str]) -> Dict[str, Any]:
        """
        For the methods that only read. The placing and the cancel of an order do not go through here: their errors have
        another meaning.
        """
        try:
            return await self._api_post(path_url=method, data=parameters, is_auth_required=True)
        except PolledRefusalError as error:
            if error.status in CONSTANTS.AUTH_REFUSAL_STATUSES or error.code in CONSTANTS.AUTH_REFUSAL_CODES:
                raise PolledAuthError(f"The exchange does not let this key read the account ({error}).") from None
            if error.code == CONSTANTS.TOO_MANY_REQUESTS_CODE:  # the shared base knows it by the HTTP status only
                raise PolledRefusalError(429, error.code, error.message) from None
            raise

    # === Orders ===

    async def _place_order(self, order_id: str, trading_pair: str, *args, **kwargs) -> Tuple[str, float]:
        """
        Notes the symbol before the shared base saves the order. So a report about another instrument is known as one, also
        after a restart, and also if the pair has another symbol by then or is no longer traded.
        """
        market = self.markets.get(trading_pair)
        if market is None:
            raise OrderNotSentError(f"The symbol of {trading_pair} is not known.")
        self._sent_symbols[order_id] = market.symbol
        return await super()._place_order(order_id, trading_pair, *args, **kwargs)

    def _check_before_sending(self, request: RESTRequest):
        """
        The request of an order has its symbol since before the wait for the rate limit. If the pair has another one by now,
        the price and the steps that the shared base checks here are the ones of another instrument, so nothing is sent.
        Nor is an order that has left the tracker in that time: nobody would look after it.
        """
        placing = _PLACING.get()
        if placing is not None and not placing.has_left:
            order, market = placing.order, self.markets.get(placing.order.trading_pair)
            symbol = self._sent_symbols.get(order.client_order_id)
            if symbol is None:
                raise OrderNotSentError("The order has ended before it was sent.")
            if market is None or market.symbol != symbol:
                raise OrderNotSentError(f"The symbol of {order.trading_pair} has changed since the order was started.")
        super()._check_before_sending(request)

    def _to_save(self, order_id: str, order: Dict[str, Any], hold: Optional[Tuple[str, Decimal]],
                 report: Optional[_BookedReport] = None) -> Dict[str, Any]:
        """
        The fingerprint of the shared base covers what is added here, too.

        The fees go only with a booked report. While the first report with a fill is applied, the order can be saved before
        that fill is booked: at once with its exchange order id, and with its creation. The total of that report counts for
        nothing then, as after a restart the fill is still to come, and by then the exchange can name another total.
        """
        fees = None if report is None else self._fee_totals.get(order_id)
        state = [self._sent_symbols.get(order_id), None if fees is None else [fees[0], str(fees[1]), str(fees[2])]]
        return super()._to_save(order_id, {**order, self._ORDER_STATE_KEY: state}, hold, report)

    def _bring_back(self, order_id: str, saved_order: Any) -> bool:
        """
        An order that lacks what _to_save adds is damaged, like any other one that cannot be read. One that has ended is sound,
        but is not tracked again, so nothing is kept of it here.
        """
        try:
            symbol, fees = saved_order[self._ORDER_STATE_KEY]
            fees = None if fees is None else (fees[0], Decimal(fees[1]), Decimal(fees[2]))
        except Exception:
            return False
        if not super()._bring_back(order_id, saved_order):
            return False
        if order_id in self._order_tracker.active_orders:
            self._sent_symbols[order_id] = symbol
            if fees is not None:
                self._fee_totals[order_id] = fees
        return True

    def _note_end(self, order: InFlightOrder):
        """
        Every order that ends comes through here once, whatever ends it, also one that was never sent.

        One can leave the tracker while it is open, although the exchange does not have it for certain: its request still waits
        and is never sent now, see _check_before_sending, or it was refused and the tracker has not reported that yet. The
        tracker saves nothing for an order that has left. So that is done here, or a restart would bring it back with its hold.
        """
        order_id = order.client_order_id
        is_open_nowhere = order.is_open and order_id in self._waiting_to_be_sent | self._refused_orders
        super()._note_end(order)
        self._sent_symbols.pop(order_id, None)
        self._fee_totals.pop(order_id, None)
        self._looked_up_orders.discard(order_id)
        if is_open_nowhere:
            self._commit_tracking_states()

    async def _send_order(self, order: InFlightOrder) -> Optional[str]:
        """
        The answer confirms only that the request has arrived. Whether the exchange takes the order is what the look-up says: one
        that is post-only and would take liquidity ends there as REJECTED.

        Every order says SPOT for `spot_margin`, so that none can borrow. No other field about margin is ever sent.
        """
        try:
            # What a sell order holds does not depend on the fee, so such an order comes this far without one.
            self.get_fee(order.base_asset, order.quote_asset, order.order_type, order.trade_type, order.amount, order.price,
                         is_maker=False)
        except Exception as error:
            raise OrderNotSentError(f"The bot has no fee for {self.name} ({type(error).__name__}).") from None
        if self._default_fee_percent is None:
            raise OrderNotSentError(
                f"Without DEFAULT_FEES for {self.name} a fill whose fee the exchange does not name could not be booked.")
        parameters = {
            "instrument_name": self._sent_symbols[order.client_order_id],
            "side": order.trade_type.name,
            "type": "LIMIT",
            "price": f"{order.price:f}",
            "quantity": f"{order.amount:f}",
            "client_oid": order.client_order_id,
            "time_in_force": "GOOD_TILL_CANCEL",
            "spot_margin": "SPOT",
        }
        if order.order_type is OrderType.LIMIT_MAKER:
            parameters["exec_inst"] = ["POST_ONLY"]
        try:
            answer = await self._api_post(path_url=CONSTANTS.CREATE_ORDER_METHOD, data=parameters, is_auth_required=True)
        except PolledAuthError as error:
            # Only our own signer raises this one, before the request leaves. What the exchange says is a PolledRefusalError.
            raise OrderNotSentError(str(error)) from None
        result = answer.get("result")
        if not isinstance(result, dict) or result.get("client_oid") != order.client_order_id:
            raise PolledAnswerIncompleteError("The answer to the placing is not about this order.")
        return self._exchange_order_id_in(result)

    def _is_place_refusal(self, error: Exception) -> bool:
        """
        The documentation has all codes of the list with HTTP 400. One that comes with another status is not the answer that is
        described there, so it proves nothing, and the order is looked up.
        """
        return (isinstance(error, PolledRefusalError) and error.status == 400
                and error.code in CONSTANTS.CRYPTO_COM_PLACE_REFUSAL_CODES)

    async def _request_order_snapshot(self, order: InFlightOrder) -> Optional[PolledOrderSnapshot]:
        """
        Always by the client order id: it is known from the start, whatever became of the answer to the placing.

        None only for the one answer by which the exchange says that it does not have the order. By the rule of the shared base
        for missing orders some of them can end the order.
        """
        symbol = self._sent_symbols.get(order.client_order_id)  # now: it is gone if the order ends while this waits
        try:
            answer = await self._read_account(CONSTANTS.ORDER_DETAIL_METHOD, {"client_oid": order.client_order_id})
        except PolledRefusalError as error:
            if self._is_order_not_found_during_status_update_error(error):
                return None
            raise
        row = answer.get("result")
        if not isinstance(row, dict) or not ("client_oid" in row or "order_id" in row):
            raise PolledAnswerIncompleteError("The answer about the order lacks the order.")
        return self._snapshot_of(order.trading_pair, symbol, row)

    def _snapshot_of(self, trading_pair: str, symbol: Optional[str], row: Dict[str, Any]) -> PolledOrderSnapshot:
        """
        Without the filled amount nothing can be said. A new fill needs the value of all fills, too: a report that lacks it is
        not used, and the order is asked for again. The average price is no substitute. It is the one of all fills together, so
        it is not the price of the last one, and it can be rounded. It only shows a contradiction if nothing has filled.

        The instrument has to be the one that the order was sent for, whatever symbol its pair has by now.

        The fee is as the exchange names it, with its sign. If it or its token is missing or cannot be read, a new fill has an
        estimate. See _apply_snapshot.

        No part of the row raises an error here. The report cannot be used then, but it still shows that the exchange has the
        order, and the shared base has to hear of that: such an order never ends because it is missing later.

        :param symbol: the one that the order was sent for
        """
        def text(name: str) -> str:
            value = row.get(name)
            return value if isinstance(value, str) else ""

        filled, average_price = self._number_in(row, "cumulative_quantity"), self._number_in(row, "avg_price")
        if _is_positive(filled) and _is_number(average_price):
            average_price = None
        is_its_instrument = text("instrument_name") == symbol
        fee_token = text("fee_instrument_name")
        return PolledOrderSnapshot(
            client_order_id=row.get("client_oid"),
            exchange_order_id=self._exchange_order_id_in(row),
            trading_pair=trading_pair if is_its_instrument else "",
            is_buy={"BUY": True, "SELL": False}.get(text("side")),
            state=CONSTANTS.ORDER_STATE.get(text("status")),
            cumulative_base=filled,
            cumulative_quote=self._number_in(row, "cumulative_value"),
            average_price=average_price,
            cumulative_fee=self._number_in(row, "cumulative_fee"),
            fee_token=fee_token if re.fullmatch(CONSTANTS.CURRENCY_PATTERN, fee_token) else None,
            update_time=self._seconds(row.get("update_time")))

    def _apply_snapshot(self, order: InFlightOrder, snapshot: PolledOrderSnapshot):
        """
        The fee of a fill is the size of the change of the total that the exchange names. Nobody has seen yet whether a fee that
        the account pays comes with a minus, or whether that total can fall. The shared base takes the difference of two totals
        with its sign. So it gets one that only rises: the sizes of all changes added up. With that its own sums stay right,
        also after a fill with an estimate.

        The log has the total as it came, once for each fill that is booked, for whoever wants to find out what the sign means.

        The shared base does not look at an average price that is no number, if it does not need one.
        """
        if snapshot.average_price is not None and not _is_number(snapshot.average_price):
            raise PolledAnswerIncompleteError("The average price of the fills is not a number.")
        order_id, fills = order.client_order_id, len(order.order_fills)
        before, named = self._fee_totals.get(order_id), snapshot.cumulative_fee
        if snapshot.names_fee and _has_few_digits(named):  # the shared base refuses a report with any other number
            is_same_token = before is not None and before[0] == snapshot.fee_token
            last, sizes = before[1:] if is_same_token else (Decimal(0), Decimal(0))
            sizes = _EXACT.add(sizes, _EXACT.subtract(named, last).copy_abs())
            # Before the fill is booked, because the recorder saves the order in the same step. Until then it is not saved, see
            # _to_save.
            self._fee_totals[order_id] = snapshot.fee_token, named, sizes
            snapshot = replace(snapshot, cumulative_fee=sizes)
        try:
            super()._apply_snapshot(order, snapshot)
            if order_id in self._order_tracker.active_orders:
                self._looked_up_orders.add(order_id)
        finally:
            if len(order.order_fills) > fills:
                if snapshot.names_fee:
                    self.logger().info(
                        f"Order {order_id}: for the {snapshot.cumulative_base} that have filled so far the exchange reports a "
                        f"fee of {named:f} {snapshot.fee_token}. What its sign means is not proven, so the size of each "
                        f"change is booked.")
            elif before is not None and order_id in self._order_tracker.active_orders:
                self._fee_totals[order_id] = before  # a total that changes without a fill counts with the next one
            else:
                self._fee_totals.pop(order_id, None)
        self._ask_for_balances_if_a_hold_can_end()

    def _is_outcome_known(self, order_id: str) -> bool:
        """
        The answer to the placing has the exchange order id, but says only that the request has arrived. A balance from right
        after it can still lack what the exchange reserves for the order. So the order keeps its hold until a look-up has shown
        it with a report that can be used, or until it has ended.
        """
        is_looked_up = order_id in self._looked_up_orders or order_id not in self._order_tracker.active_orders
        return is_looked_up and super()._is_outcome_known(order_id)

    @staticmethod
    def _exchange_order_id_in(row: Dict[str, Any]) -> Optional[str]:
        """
        The documentation calls it a whole number of 64 bits, and its examples have it as a text. None for anything else: an
        order keeps the first id that it gets, so with a wrong one no later report about it could be used.
        """
        order_id = row.get("order_id")
        text = str(order_id) if type(order_id) in (int, str) else ""
        is_id = re.fullmatch(CONSTANTS.ORDER_ID_PATTERN, text) is not None and int(text) <= CONSTANTS.MAX_ORDER_ID
        return text if is_id else None

    def _belong_to_two_orders(self, client_order_id: str, exchange_order_id: str) -> bool:
        """
        Whether an answer cannot be right that has these two as the ids of one order: the order has another exchange order id, or
        another order has this one. For an order without a known id only the second one can show it. See _register_order.
        """
        known = self._ids_of_orders.get(client_order_id, exchange_order_id)
        return known != exchange_order_id or not self._owners_of_ids.get(exchange_order_id, set()) <= {client_order_id}

    @staticmethod
    def _number_in(row: Dict[str, Any], name: str) -> Optional[Decimal]:
        """None if the row does not say it, and a NaN if that cannot be read."""
        try:
            return None if row.get(name) is None else read_number(row[name])
        except PolledAnswerIncompleteError:
            return Decimal("NaN")

    @staticmethod
    def _seconds(milliseconds: Any) -> Optional[float]:
        """None if it does not say a time. The shared base takes the time of the look-up then."""
        try:
            return float(read_number(milliseconds)) / 1000 or None
        except PolledAnswerIncompleteError:
            return None

    def _new_fill(self, order: InFlightOrder, *args) -> Optional[TradeUpdate]:
        """A post-only order takes no liquidity, so its fills are the ones of a maker. The shared base has no word for that."""
        fill = super()._new_fill(order, *args)
        if fill is not None and order.order_type is OrderType.LIMIT_MAKER:
            fill = fill._replace(is_taker=False)
        return fill

    async def _ask_to_cancel(self, order: InFlightOrder) -> bool:
        """Every cancel comes through here. The same order can have more than one under way, so they are counted."""
        order_id = order.client_order_id
        self._cancels_under_way[order_id] += 1
        try:
            return await super()._ask_to_cancel(order)
        finally:
            self._cancels_under_way -= Counter([order_id])  # this also takes out what has come down to zero

    def _was_shown(self, order: InFlightOrder) -> bool:
        """
        Also True as long as a cancel of the order is under way. The shared base asks this before it counts an answer of not
        found, and once more before it ends the order by the rule for missing orders. The answer to the cancel can still show
        the order, see _send_cancel, and after such an end that would be too late.

        What was counted before stays. If the cancel does not show the order, the next status pass goes on from there.
        """
        return order.client_order_id in self._cancels_under_way or super()._was_shown(order)

    async def _send_cancel(self, order: InFlightOrder) -> bool:
        """
        By the client order id, so also if the exchange order id is not known. The answer confirms only that the request has
        arrived. What became of the order is what the look at it says that the shared base takes next. It takes one, too, if
        the answer says that there is nothing to cancel: the order can have filled meanwhile.

        But an answer with an exchange order id shows that the exchange has the order, and it can have filled before the cancel.
        So as long as this process runs, such an order never ends as a missing one, see _note_shown of the shared base. Nothing
        else is taken from the answer, not even that id.
        """
        try:
            answer = await self._api_post(
                path_url=CONSTANTS.CANCEL_ORDER_METHOD, data={"client_oid": order.client_order_id}, is_auth_required=True)
        except PolledRefusalError as error:
            if (error.status, error.code) in CONSTANTS.NOTHING_TO_CANCEL:
                return False
            raise
        result = answer.get("result")
        if not isinstance(result, dict) or result.get("client_oid") != order.client_order_id:
            raise PolledAnswerIncompleteError("The answer to the cancel is not about this order.")
        named = self._exchange_order_id_in(result)
        if named is not None:
            self._note_shown(self._snapshot_of(order.trading_pair, None, result))
        if result.get("order_id") is not None and (
                named is None or self._belong_to_two_orders(order.client_order_id, named)):
            raise PolledAnswerIncompleteError("The answer to the cancel has another exchange order id than the order.")
        return True

    async def _request_open_orders(self, trading_pair: str) -> List[PolledOrderSnapshot]:
        """
        All open orders of the account for the instrument of this pair, also the ones that somebody else has placed. The
        documentation has no pages for this list, and nothing that says how many orders there are.

        Raises if any entry cannot be read, or is not about an open order of this instrument. Whoever asks wants to know that
        nothing is left open, so a list that may lack an order is worse than none. An error is no empty list either. The same
        goes if the pair has got another symbol: the list is about one instrument, and an order of the pair that was sent for
        the other one is not in it.

        Nothing of the list is booked, and it changes nothing about an order. An order that only a list shows does not count as
        shown: the rule for missing orders goes by the look at that order alone.
        """
        await self.trading_pair_symbol_map()  # somebody can ask before the trading rules were read
        market = self.markets.get(trading_pair)
        if market is None:
            raise PolledAnswerIncompleteError(
                f"The symbol of {trading_pair} is not known, so nobody can ask for its open orders.")
        try:
            answer = await self._read_account(CONSTANTS.OPEN_ORDERS_METHOD, {"instrument_name": market.symbol})
        except PolledAuthError:
            self._note_refused_account()  # as the shared base does for the look at one order: no new order is sent then
            raise
        rows = read_rows(answer)
        orders = [self._snapshot_of(trading_pair, market.symbol, row) for row in rows]
        if not all(map(self._is_open_order, rows, orders)):
            raise PolledAnswerIncompleteError("An entry in the list of the open orders cannot be read, or cannot be right.")
        if len({order.exchange_order_id for order in orders}) < len(orders):
            raise PolledAnswerIncompleteError("The list of the open orders has the same order twice.")
        # Now and not before the request: the symbol can have changed since then.
        symbols = {self._sent_symbols.get(order_id, market.symbol) for order_id, order
                   in self._order_tracker.active_orders.items() if order.trading_pair == trading_pair}
        if trading_pair not in self.markets or symbols | {self.markets[trading_pair].symbol} != {market.symbol}:
            raise PolledAnswerIncompleteError(
                f"The symbol of {trading_pair} has changed, so the list of its open orders can lack one.")
        return orders

    def _is_open_order(self, row: Dict[str, Any], snapshot: PolledOrderSnapshot) -> bool:
        """
        Whether an entry in the list of the open orders is about one, can be read, and can be right.

        The amount and the filled amount have to be there, and not more can have filled than the amount. The value and the average
        price of the fills can be missing. If there is one, it is above zero if something has filled, and zero if nothing has. The
        numbers come from the row: the snapshot has no amount, and lacks an average price that nobody needs for a booking.

        An entry about an order of this connector also has to fit to what is known of that order.
        """
        amount, filled = self._number_in(row, "quantity"), snapshot.cumulative_base
        if (snapshot.exchange_order_id is None or snapshot.trading_pair == "" or snapshot.is_buy is None
                or snapshot.state is not OrderState.OPEN or not _is_positive(amount) or not _is_number(filled)
                or not 0 <= filled <= amount):
            return False
        for number in (self._number_in(row, "cumulative_value"), self._number_in(row, "avg_price")):
            if number is not None and not (_is_positive(number) if filled > 0 else number == 0):
                return False
        order_id = snapshot.client_order_id
        if order_id is not None and self._belong_to_two_orders(order_id, snapshot.exchange_order_id):
            return False
        order = self._order_tracker.active_orders.get(order_id)
        return order is None or (filled <= order.amount and snapshot.is_buy is (order.trade_type is TradeType.BUY))

    # === Fees ===

    def _get_fee(self,
                 base_currency: str,
                 quote_currency: str,
                 order_type: OrderType,
                 order_side: TradeType,
                 amount: Decimal,
                 price: Decimal = s_decimal_NaN,
                 is_maker: Optional[bool] = None) -> TradeFeeBase:
        """
        The percentages that are set in the bot for this exchange, and not the ones of the account. The bot has none as long as
        the file with the settings of this connector is not here, which comes in a later phase.
        """
        if is_maker is None:
            is_maker = order_type is OrderType.LIMIT_MAKER
        try:
            return build_trade_fee(
                self.name, is_maker, base_currency=base_currency, quote_currency=quote_currency, order_type=order_type,
                order_side=order_side, amount=amount, price=price)
        except Exception as error:
            raise NotImplementedError(f"The bot has no fees for {self.name} ({type(error).__name__}).") from None

    async def _update_trading_fees(self):
        """The two methods of the exchange for the fees are not called."""
