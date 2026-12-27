import asyncio
import re
import time
import uuid
from abc import abstractmethod
from decimal import Decimal
from typing import Any, Dict, List, Optional, Tuple

import aiohttp

from hummingbot.connector.constants import s_decimal_NaN
from hummingbot.connector.exchange_py_base import ExchangePyBase
from hummingbot.connector.utilities.polled_exchange import polled_constants as CONSTANTS
from hummingbot.connector.utilities.polled_exchange.polled_errors import (
    PolledAnswerIncompleteError,
    PolledAuthError,
    PolledRefusalError,
)
from hummingbot.connector.utilities.polled_exchange.polled_order_book_data_source import PolledBook, PolledQuote
from hummingbot.core.data_type.common import OrderType, TradeType
from hummingbot.core.utils.async_utils import safe_ensure_future


class PolledExchangeBase(ExchangePyBase):
    """An exchange that is only asked, never listened to: no stream for the prices, and none for the account."""

    ORDER_POLL_INTERVAL = CONSTANTS.ORDER_POLL_INTERVAL
    QUOTE_POLL_INTERVAL = CONSTANTS.QUOTE_POLL_INTERVAL
    # True: the order books have the best bid and the best ask only, with an amount that says nothing.
    ORDER_BOOK_IS_BEST_PRICES_ONLY = False
    # True: without keys there are no prices either.
    MARKET_DATA_NEEDS_KEYS = False
    # True: an order can be cancelled before its exchange order id is known.
    CAN_CANCEL_BY_CLIENT_ORDER_ID = False

    def __init__(self,
                 balance_asset_limit: Optional[Dict[str, Dict[str, Decimal]]] = None,
                 rate_limits_share_pct: Decimal = Decimal("100")):
        self._last_quotes: Dict[str, PolledQuote] = {}  # each price of a pair comes from the one quote it has here
        self._has_read_balances = False
        self._is_account_refused = False
        self._has_read_rules = False
        self._pairs_being_added: Dict[str, asyncio.Task] = {}
        super().__init__(balance_asset_limit, rate_limits_share_pct)

    # === What each exchange fills in ===

    def _new_client_order_id(self) -> str:
        return uuid.uuid4().hex

    @abstractmethod
    async def _request_quotes(self, trading_pairs: List[str]) -> Dict[str, PolledBook]:
        """
        Asks the exchange for the prices of these pairs. A pair that the exchange does not know or gives no prices for is
        left out, so that the others keep theirs. So is one whose prices the exchange class itself finds too old.
        """
        raise NotImplementedError

    @abstractmethod
    async def _request_balances(self) -> Dict[str, Tuple[Decimal, Decimal]]:
        """
        Asks the exchange for the total and the available amount of each token. Raises PolledAuthError if the exchange
        refuses the signature, the key or the token: the connector is not ready then until the account can be read again.
        """
        raise NotImplementedError

    # === Start and stop ===

    @property
    def status_dict(self) -> Dict[str, bool]:
        status = super().status_dict
        status["account_balance"] = status["account_balance"] and not self._is_account_refused
        # Also without trading: get_price rounds to the price step of the pair, and fails without the rules.
        status["trading_rule_initialized"] = len(self._trading_rules) > 0
        return status

    async def start_network(self):
        await super().start_network()
        if not self.is_trading_required:
            self._trading_rules_polling_task = safe_ensure_future(self._trading_rules_polling_loop())

    async def stop_network(self):
        for adding in self._pairs_being_added.values():
            adding.cancel()
        await super().stop_network()
        self._orderbook_ds.stop_and_empty_books()

    async def add_trading_pair(self, trading_pair: str) -> bool:
        """
        False too if the network stops while the first prices are awaited. The tracker would otherwise start a task for the
        pair after the stop, which nothing ends. After the next start the pair gets its book together with the others.

        Whoever asks for a pair that is just being added waits for the same task and gets the same answer. Two of them would
        each start a task for the pair, and only the later one could be ended again. So the task also goes on if one of those
        who wait for it is cancelled.
        """
        while trading_pair not in self.order_books and not self.order_book_tracker.ready:
            await self.order_book_tracker.wait_ready()
        adding = self._pairs_being_added.get(trading_pair)
        if adding is None:
            adding = asyncio.ensure_future(super().add_trading_pair(trading_pair))
            self._pairs_being_added[trading_pair] = adding
            adding.add_done_callback(lambda _: self._pairs_being_added.pop(trading_pair, None))
        await asyncio.wait({adding})
        return not adding.cancelled() and adding.result()

    async def remove_trading_pair(self, trading_pair: str) -> bool:
        """Nothing looks at the age of its price any more. So the book is emptied for those who still hold it."""
        order_book = self.order_books.get(trading_pair)
        is_removed = await super().remove_trading_pair(trading_pair)
        if is_removed:
            self._last_quotes.pop(trading_pair, None)
            self._orderbook_ds.empty_book(order_book)
        return is_removed

    async def _update_trading_rules(self):
        try:
            await super()._update_trading_rules()
            self._has_read_rules = True
        finally:
            # A pair can have lost its rule or got it back. Its price goes or comes in the same step.
            self._orderbook_ds.update_books()

    @property
    def _awaits_trading_rules(self) -> bool:
        """True from the start of the network until the trading rules could be read once."""
        return self._trading_rules_polling_task is not None and not self._has_read_rules

    def _lacks_trading_rule(self, trading_pair: str) -> bool:
        """
        True if the pair has no trading rule, or none yet. Its order book is empty then: get_price rounds each price to the
        price step of the pair, and fails without the rule.

        False as long as nobody asks for the rules. Paper trading starts the order book tracker and nothing else of the
        connector, and it rounds by steps of its own.
        """
        return (self._has_read_rules or self._awaits_trading_rules) and trading_pair not in self._trading_rules

    # === No stream, no time of the exchange ===

    @property
    def client_order_id_prefix(self) -> str:
        return ""

    def _create_user_stream_tracker(self):
        return None

    def _create_user_stream_tracker_task(self):
        return None

    def _create_user_stream_data_source(self):
        return None

    async def _user_stream_event_listener(self):
        await asyncio.Event().wait()

    def _is_user_stream_initialized(self) -> bool:
        """There is no stream to wait for. The first answer about the balances shows that the account can be read."""
        return self._has_read_balances or not self.is_trading_required

    def _get_poll_interval(self, timestamp: float) -> float:
        return self.ORDER_POLL_INTERVAL

    async def _update_time_synchronizer(self, pass_on_non_cancelled_error: bool = False):
        pass

    def _is_request_exception_related_to_time_synchronizer(self, request_exception: Exception) -> bool:
        # True would send the request a second time, also one that places an order.
        return False

    # === Orders placing ===

    def buy(self,
            trading_pair: str,
            amount: Decimal,
            order_type: OrderType = OrderType.LIMIT,
            price: Decimal = s_decimal_NaN,
            **kwargs) -> str:
        return self._start_order(TradeType.BUY, trading_pair, amount, order_type, price, **kwargs)

    def sell(self,
             trading_pair: str,
             amount: Decimal,
             order_type: OrderType = OrderType.LIMIT,
             price: Decimal = s_decimal_NaN,
             **kwargs) -> str:
        return self._start_order(TradeType.SELL, trading_pair, amount, order_type, price, **kwargs)

    def _start_order(self, trade_type: TradeType, trading_pair: str, amount: Decimal, order_type: OrderType,
                     price: Decimal, **kwargs) -> str:
        order_id = self._new_client_order_id()
        safe_ensure_future(self._create_order(
            trade_type=trade_type,
            order_id=order_id,
            trading_pair=trading_pair,
            amount=amount,
            order_type=order_type,
            price=price,
            **kwargs))
        return order_id

    # === Prices ===

    def _last_good_quote(self, trading_pair: str) -> Optional[PolledQuote]:
        """It can be too old: see PolledQuote.is_old."""
        return self._last_quotes.get(trading_pair)

    async def _update_quotes(self, trading_pairs: List[str]):
        """
        Asks once. The last good quote of a pair stays, with its age, if the answer comes too late, is not good or may not
        replace it. A pair that was removed while the answer was awaited gets none.
        """
        asked_at, listed = time.monotonic(), set(self.trading_pairs)
        books = await asyncio.wait_for(self._request_quotes(trading_pairs), timeout=CONSTANTS.QUOTE_REQUEST_TIMEOUT)
        removed = listed.difference(self.trading_pairs)
        for trading_pair in trading_pairs:
            book = books.get(trading_pair)
            if trading_pair in removed or book is None or not book.is_good:
                continue
            quote = PolledQuote(book, asked_at)
            if quote.may_replace(self._last_quotes.get(trading_pair)):
                self._last_quotes[trading_pair] = quote

    async def _get_last_traded_price(self, trading_pair: str) -> float:
        quote = self._last_good_quote(trading_pair)
        if quote is None or quote.is_old:
            await self._update_quotes([trading_pair])
            self._orderbook_ds.update_books()  # the book must not go on showing the quote that was too old
            quote = self._last_good_quote(trading_pair)
        if quote is None or quote.is_old:
            raise PolledAnswerIncompleteError(f"The exchange gave no good price for {trading_pair}.")
        return float(quote.book.price)

    # === Requests ===

    async def _update_balances(self):
        try:
            # The loop that asks for the orders waits for this too. So it has to be over before the next poll is due.
            balances = await asyncio.wait_for(self._request_balances(), timeout=self.ORDER_POLL_INTERVAL / 2)
        except PolledAuthError:
            self._is_account_refused = True
            raise
        except asyncio.TimeoutError as error:
            raise self._without_details(error) from None
        if not all(isinstance(amount, Decimal) and amount.is_finite() for row in balances.values() for amount in row):
            raise PolledAnswerIncompleteError("An amount in the answer about the balances is not a number.")
        self._account_balances = {token: total for token, (total, _) in balances.items()}
        self._account_available_balances = {token: available for token, (_, available) in balances.items()}
        self._has_read_balances = True
        self._is_account_refused = False

    async def _api_request(self, path_url: str, *args, **kwargs) -> Dict[str, Any]:
        """
        The web layer puts the URL with its query and the body of the answer into its errors, and the loops of the base
        class log them. So each of them is replaced here by one that says what happened without these.
        """
        try:
            return await super()._api_request(path_url, *args, **kwargs)
        except (IOError, aiohttp.ClientError, ValueError) as error:
            raise self._without_details(error) from None

    @staticmethod
    def _without_details(error: Exception) -> Exception:
        if isinstance(error, asyncio.TimeoutError):
            return asyncio.TimeoutError("The exchange did not answer in time.")
        status = re.search(r"HTTP status is (\d+)", str(error))
        if status is not None:
            return PolledRefusalError(int(status[1]), "", "The exchange answered with an error.")
        if isinstance(error, (aiohttp.ContentTypeError, ValueError)):
            return PolledAnswerIncompleteError("The answer of the exchange cannot be read.")
        return ConnectionError(f"The connection to the exchange failed ({type(error).__name__}).")
