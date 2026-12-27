import asyncio
import time
from collections import Counter
from decimal import ROUND_FLOOR, Context, Decimal
from typing import Any, Dict, List, Optional, Tuple

from bidict import bidict

from hummingbot.connector.constants import s_decimal_NaN
from hummingbot.connector.exchange.crypto_com import (
    crypto_com_constants as CONSTANTS,
    crypto_com_web_utils as web_utils,
)
from hummingbot.connector.exchange.crypto_com.crypto_com_api_order_book_data_source import (
    CryptoComAPIOrderBookDataSource,
    SpotMarket,
    read_number,
    read_rows,
)
from hummingbot.connector.exchange.crypto_com.crypto_com_auth import CryptoComAuth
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
from hummingbot.connector.utils import combine_to_hb_trading_pair
from hummingbot.core.api_throttler.data_types import RateLimit
from hummingbot.core.data_type.common import OrderType, TradeType
from hummingbot.core.data_type.in_flight_order import InFlightOrder, OrderUpdate, TradeUpdate
from hummingbot.core.data_type.order_book_tracker_data_source import OrderBookTrackerDataSource
from hummingbot.core.data_type.trade_fee import TradeFeeBase
from hummingbot.core.web_assistant.auth import AuthBase
from hummingbot.core.web_assistant.web_assistants_factory import WebAssistantsFactory


class CryptoComExchange(PolledExchangeBase):
    """
    The Exchange of Crypto.com, spot against USD only. Built from its documentation; nobody has called this interface yet.

    So far it knows the trading rules, the balances and the prices. It places no orders.
    """

    ORDER_POLL_INTERVAL = 5.0
    QUOTE_POLL_INTERVAL = CONSTANTS.CRYPTO_COM_BOOK_POLL_INTERVAL
    ONLY_NOT_FOUND_LOSES_AN_ORDER = True
    RECOGNIZES_NOT_FOUND_ORDERS = True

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
        # One read at a time of each. The last one that was sent is then the last one that is taken, whatever takes how long.
        self._instruments_lock = asyncio.Lock()
        self._balances_lock = asyncio.Lock()
        self._balances_asked_at: Optional[float] = None  # by time.monotonic(), None if the last read failed or there was none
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
        return web_utils.build_api_factory(throttler=self._throttler, auth=self._auth)

    def _create_order_book_data_source(self) -> OrderBookTrackerDataSource:
        return CryptoComAPIOrderBookDataSource(trading_pairs=self._trading_pairs, connector=self)

    async def _make_network_check_request(self):
        """
        A fresh order book shows that the exchange answers, so nothing is asked then. A check that fails stops the network and
        empties all books: one method that fails alone must not do that while the books still come.
        """
        if all(quote.is_old for quote in self._last_quotes.values()):  # also if there is none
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
        The same pairs that have a trading rule, so no other instrument is ever asked for. A pair that is gone or has another
        symbol or price step now loses its price: it was the one of the old symbol, or was checked with the old step.
        """
        markets = {
            rule.trading_pair: SpotMarket(symbol, rule.min_price_increment)
            for symbol, rule in self._spot_rules(exchange_info).items()}
        for trading_pair, market in self.markets.items():
            if markets.get(trading_pair) != market:
                self._last_quotes.pop(trading_pair, None)
        self.markets = markets
        self._set_trading_pair_symbol_map(bidict({market.symbol: pair for pair, market in markets.items()}))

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

    @staticmethod
    def _spot_rule(instrument: Dict[str, Any]) -> Optional[TradingRule]:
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
            exchange_step = read_number(instrument.get("qty_tick_size"))
            if price_step <= 0 or exchange_step <= 0:
                return None
            # The bot cannot count in finer steps than MIN_AMOUNT_STEP. One of the two steps has to be made of the other, or an
            # amount in steps of the bot would be none in steps of the exchange.
            amount_step = max(exchange_step, POLLED_CONSTANTS.MIN_AMOUNT_STEP)
            if amount_step % min(exchange_step, POLLED_CONSTANTS.MIN_AMOUNT_STEP) != 0:
                return None
            return TradingRule(
                combine_to_hb_trading_pair(base, quote),
                min_order_size=amount_step,  # the documentation calls qty_tick_size the smallest quantity, too
                min_price_increment=price_step,
                min_base_amount_increment=amount_step,
                supports_market_orders=False)
        except (ArithmeticError, ValueError, PolledAnswerIncompleteError):
            return None  # ValueError: a currency with a hyphen, at which the bot cuts the name of a pair

    # === Prices and balances ===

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

    async def _update_all_balances(self):
        """
        The status loop comes here each time it looks at the orders. The balances are due every BALANCE_POLL_INTERVAL seconds
        only, or right away if the last read failed. The passes of the loop are never exactly one interval apart, so half of one
        too early is in time.

        If somebody else is reading them, this pass leaves it at that: the look at the orders must not wait for others. If that
        read fails, the next pass asks.
        """
        if self._balances_lock.locked():
            return
        if self._balances_asked_at is not None:
            age = time.monotonic() - self._balances_asked_at
            if age + self.ORDER_POLL_INTERVAL / 2 < POLLED_CONSTANTS.BALANCE_POLL_INTERVAL:
                return
        await super()._update_all_balances()

    async def _update_balances(self):
        """Always asks, after a read that is under way. Only the status loop waits until the balances are due."""
        async with self._balances_lock:
            asked_at, self._balances_asked_at = time.monotonic(), None
            await super()._update_balances()
            self._balances_asked_at = asked_at

    async def _request_balances(self) -> Dict[str, Tuple[Decimal, Decimal]]:
        """
        From `position_balances` only. The amounts next to it, like total_available_balance, are about margin, and
        `isolated_positions` about derivatives.
        """
        try:
            answer = await self._api_post(path_url=CONSTANTS.USER_BALANCE_METHOD, data={}, is_auth_required=True)
        except PolledRefusalError as error:
            if error.status == 401 or error.code in CONSTANTS.AUTH_REFUSAL_CODES:
                raise PolledAuthError(f"The exchange does not let this key read the account ({error}).") from None
            raise
        rows = read_rows(answer)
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
                if not isinstance(token, str) or not token or token in balances or reserved < 0:
                    raise PolledAnswerIncompleteError("An entry in the answer about the balances is not clear.")
                # More digits than a Decimal keeps are cut off, so that it is never more than there is.
                balances[token] = total, Context(rounding=ROUND_FLOOR).subtract(total, reserved)
        return balances

    # === Not here yet: orders and fees. Nothing below sends a request. ===

    async def _place_order(self,
                           order_id: str,
                           trading_pair: str,
                           amount: Decimal,
                           trade_type: TradeType,
                           order_type: OrderType,
                           price: Decimal,
                           **kwargs) -> Tuple[str, float]:
        raise OrderNotSentError("This connector cannot place orders yet.")

    async def _place_cancel(self, order_id: str, tracked_order: InFlightOrder) -> bool:
        raise NotImplementedError

    async def _all_trade_updates_for_order(self, order: InFlightOrder) -> List[TradeUpdate]:
        raise NotImplementedError

    async def _request_order_status(self, tracked_order: InFlightOrder) -> OrderUpdate:
        raise NotImplementedError

    def _get_fee(self,
                 base_currency: str,
                 quote_currency: str,
                 order_type: OrderType,
                 order_side: TradeType,
                 amount: Decimal,
                 price: Decimal = s_decimal_NaN,
                 is_maker: Optional[bool] = None) -> TradeFeeBase:
        raise NotImplementedError

    async def _update_trading_fees(self):
        """The two methods of the exchange for the fees are not called."""
