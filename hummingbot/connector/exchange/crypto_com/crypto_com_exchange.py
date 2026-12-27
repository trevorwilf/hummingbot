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
    read_number,
    read_rows,
)
from hummingbot.connector.exchange.crypto_com.crypto_com_auth import CryptoComAuth
from hummingbot.connector.trading_rule import TradingRule
from hummingbot.connector.utilities.polled_exchange.polled_constants import MIN_AMOUNT_STEP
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
        return CONSTANTS.TICKERS_METHOD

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

    # === Trading rules ===

    async def _make_trading_rules_request(self) -> List[Dict[str, Any]]:
        """
        The instruments of all pages. The documentation says that the value of `next_cursor` goes into the parameter `cursor` of
        the next request. If a page fails there is no list at all, as the pairs on it would seem to be gone.
        """
        instruments, parameters = [], None
        for _ in range(CONSTANTS.MAX_INSTRUMENT_PAGES):
            answer = await self._api_get(path_url=self.trading_rules_request_path, params=parameters)
            instruments.extend(read_rows(answer))
            cursor = answer["result"].get("next_cursor")
            if not cursor:
                return instruments
            parameters = {"cursor": str(cursor)}
        raise PolledAnswerIncompleteError("The list of the instruments does not end.")

    async def _make_trading_pairs_request(self) -> List[Dict[str, Any]]:
        return await self._make_trading_rules_request()

    async def _format_trading_rules(self, exchange_info_dict: List[Dict[str, Any]]) -> List[TradingRule]:
        return list(self._spot_rules(exchange_info_dict).values())

    def _initialize_trading_pair_symbols_from_exchange_info(self, exchange_info: List[Dict[str, Any]]):
        """The same pairs that have a trading rule, so no other instrument is ever asked for."""
        self._set_trading_pair_symbol_map(bidict({
            symbol: trading_pair for symbol, trading_pair in self._spot_rules(exchange_info)}))

    @staticmethod
    def _spot_rules(instruments: List[Dict[str, Any]]) -> Dict[Tuple[str, str], TradingRule]:
        """
        The rule of each instrument that is traded here, by its symbol and its trading pair: spot, tradable and against USD. A
        perpetual can be tradable and have the same two currencies, so the type decides. That the type of spot is CCY_PAIR is
        not in the documentation. If it is another one, there are no pairs.

        An instrument that cannot be read has no rule, and takes none from the others. Neither has a pair with two symbols or a
        symbol with two pairs: it is not clear which one is meant.
        """
        rules = {}
        for instrument in instruments:
            symbol, base, quote = (instrument.get(name) for name in ("symbol", "base_ccy", "quote_ccy"))
            if instrument.get("inst_type") != CONSTANTS.CRYPTO_COM_SPOT_INST_TYPE or instrument.get("tradable") is not True:
                continue
            if quote != CONSTANTS.QUOTE_CURRENCY or not all(isinstance(text, str) and text for text in (symbol, base)):
                continue
            trading_pair = combine_to_hb_trading_pair(base, quote)
            try:
                price_step = read_number(instrument.get("price_tick_size"))
                exchange_step = read_number(instrument.get("qty_tick_size"))
                if price_step <= 0 or exchange_step <= 0:
                    continue
                # The bot cannot count in finer steps than MIN_AMOUNT_STEP. One of the two steps has to be made of the other,
                # or an amount in steps of the bot would be none in steps of the exchange.
                amount_step = max(exchange_step, MIN_AMOUNT_STEP)
                if amount_step % min(exchange_step, MIN_AMOUNT_STEP) != 0:
                    continue
                rules[symbol, trading_pair] = TradingRule(
                    trading_pair,
                    min_order_size=amount_step,  # the documentation calls qty_tick_size the smallest quantity, too
                    min_price_increment=price_step,
                    min_base_amount_increment=amount_step,
                    supports_market_orders=False)
            except (ArithmeticError, ValueError, PolledAnswerIncompleteError):
                continue  # ValueError: a currency with a hyphen, at which the bot cuts the name of a pair
        symbols, pairs = Counter(symbol for symbol, _ in rules), Counter(pair for _, pair in rules)
        return {(symbol, pair): rule for (symbol, pair), rule in rules.items() if symbols[symbol] == pairs[pair] == 1}

    # === Prices and balances ===

    async def _request_quotes(self, trading_pairs: List[str]) -> Dict[str, PolledBook]:
        return await self._orderbook_ds.request_books(trading_pairs)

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
