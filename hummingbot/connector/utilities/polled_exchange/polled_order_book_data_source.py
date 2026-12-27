import asyncio
import time
from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Set, Tuple

from hummingbot.connector.utilities.polled_exchange import polled_constants as CONSTANTS
from hummingbot.connector.utilities.polled_exchange.polled_errors import (
    PolledAnswerIncompleteError,
    PolledAuthError,
    PolledRefusalError,
)
from hummingbot.core.data_type.order_book import OrderBook
from hummingbot.core.data_type.order_book_message import OrderBookMessage, OrderBookMessageType
from hummingbot.core.data_type.order_book_tracker_data_source import OrderBookTrackerDataSource

if TYPE_CHECKING:
    from hummingbot.connector.utilities.polled_exchange.polled_exchange_base import PolledExchangeBase


def _is_positive(value: Any) -> bool:
    return isinstance(value, Decimal) and value.is_finite() and value > 0


def empty_order_book(order_book: OrderBook):
    """No price at all. An empty snapshot alone would leave the last trade price."""
    order_book.apply_snapshot([], [], order_book.snapshot_uid)
    order_book.last_trade_price = float("nan")


@dataclass
class PolledBook:
    """
    What an exchange says about the prices of one pair.

    bids and asks are lists of price and amount. exchange_time is the time in seconds that the exchange gives for these
    prices. It counts towards their age, so an exchange class that judges it by a rule of its own leaves it out.
    """
    bids: List[Tuple[Decimal, Decimal]]
    asks: List[Tuple[Decimal, Decimal]]
    last_price: Optional[Decimal] = None
    exchange_time: Optional[float] = None

    def __post_init__(self):
        if not _is_positive(self.last_price):
            self.last_price = None

    @property
    def is_good(self) -> bool:
        """Both sides have a price, each number is above zero, and the best bid is not above the best ask."""
        if not self.bids or not self.asks:
            return False
        if not all(_is_positive(value) for row in (*self.bids, *self.asks) for value in row):
            return False
        return self._best_bid <= self._best_ask

    @property
    def price(self) -> Decimal:
        """The last price if the exchange gave one, otherwise the middle of bid and ask. Only for a good book."""
        return self.last_price or (self._best_bid + self._best_ask) / 2

    @property
    def _best_bid(self) -> Decimal:
        return max(price for price, _ in self.bids)

    @property
    def _best_ask(self) -> Decimal:
        return min(price for price, _ in self.asks)


@dataclass(frozen=True)
class PolledQuote:
    """A good book with its age. The age counts from the moment it was asked for, so it is never too low."""
    book: PolledBook
    asked_at: float  # of time.monotonic(), which no change of the clock moves
    age_when_asked: float  # by the time that the exchange gave
    update_id: int

    def age_at(self, moment: float) -> float:
        """The moment is one of time.monotonic()."""
        return moment - self.asked_at + self.age_when_asked

    @property
    def age(self) -> float:
        return self.age_at(time.monotonic())

    @property
    def is_old(self) -> bool:
        return self.age > CONSTANTS.PRICE_MAX_AGE


class PolledOrderBookDataSource(OrderBookTrackerDataSource):
    """Fills the order books by asking for the prices again and again. It opens no other connection."""

    # How often it is checked whether a price has become too old, also while an answer is awaited.
    AGE_CHECK_INTERVAL = 0.5

    def __init__(self, trading_pairs: List[str], connector: "PolledExchangeBase"):
        super().__init__(trading_pairs)
        self._connector = connector
        self._is_failing = False
        self._pairs_without_price: Set[str] = set()  # by the last snapshot of each
        self._output: Optional[asyncio.Queue] = None

    async def get_last_traded_prices(self, trading_pairs: List[str], domain: Optional[str] = None) -> Dict[str, float]:
        """
        The order book tracker asks again at once for each pair that is missing here. So each pair gets a row, and
        nothing is requested.
        """
        return {trading_pair: self._last_price(trading_pair) for trading_pair in trading_pairs}

    async def listen_for_order_book_snapshots(self, ev_loop: asyncio.AbstractEventLoop, output: asyncio.Queue):
        # The tracker keeps its queue over a stop. What still waits there has the prices from before.
        while not output.empty():
            output.get_nowait()
        self._output = output
        age_check = asyncio.ensure_future(self._empty_old_books())
        try:
            while True:
                started_at = time.monotonic()
                trading_pairs = list(self._trading_pairs)
                if trading_pairs:
                    await self._ask_for_quotes(trading_pairs)
                for trading_pair in trading_pairs:
                    self._put_snapshot(trading_pair)
                passed = time.monotonic() - started_at
                await self._sleep(max(0.0, self._connector.QUOTE_POLL_INTERVAL - passed))
        finally:
            age_check.cancel()

    async def listen_for_subscriptions(self):
        await asyncio.Event().wait()

    async def listen_for_order_book_diffs(self, ev_loop: asyncio.AbstractEventLoop, output: asyncio.Queue):
        await asyncio.Event().wait()

    async def listen_for_trades(self, ev_loop: asyncio.AbstractEventLoop, output: asyncio.Queue):
        await asyncio.Event().wait()

    async def subscribe_to_trading_pair(self, trading_pair: str) -> bool:
        self.add_trading_pair(trading_pair)
        return True

    async def unsubscribe_from_trading_pair(self, trading_pair: str) -> bool:
        self.remove_trading_pair(trading_pair)
        return True

    async def _order_book_snapshot(self, trading_pair: str) -> OrderBookMessage:
        """
        The first book of a pair. Without a price it is empty: the tracker does not try again after an error, and none of
        the other pairs would ever get a book.
        """
        quote = self._connector._last_good_quote(trading_pair)
        if quote is None or quote.is_old:
            await self._ask_for_quotes([trading_pair])
        message = self._snapshot_message(trading_pair)
        if self._output is not None:
            # The tracker reads its queue only when each pair has its first book. An older snapshot that waits there would
            # then replace this one, so this one has to come after it.
            self._output.put_nowait(message)
        return message

    def _last_price(self, trading_pair: str) -> float:
        quote = self._connector._last_good_quote(trading_pair)
        last_price = None if quote is None or quote.is_old else quote.book.last_price
        return float("nan") if last_price is None else float(last_price)

    def _put_snapshot(self, trading_pair: str):
        """
        The tracker applies a snapshot later, and before each pair has its first book not at all. It also leaves the last
        trade price as it is. So this is set right here, and a price that is too old goes at once.
        """
        message = self._snapshot_message(trading_pair)
        self._output.put_nowait(message)
        order_book = self._connector.order_books.get(trading_pair)
        if order_book is None:
            return
        if message.content["bids"]:
            order_book.last_trade_price = self._last_price(trading_pair)
        else:
            empty_order_book(order_book)

    async def _empty_old_books(self):
        """A price can become too old while the next answer is awaited. So this does not wait for it."""
        while True:
            await self._sleep(self.AGE_CHECK_INTERVAL)
            for trading_pair in list(self._trading_pairs):
                quote = self._connector._last_good_quote(trading_pair)
                if quote is not None and quote.is_old and trading_pair not in self._pairs_without_price:
                    self._put_snapshot(trading_pair)

    async def _ask_for_quotes(self, trading_pairs: List[str]):
        try:
            await self._connector._update_quotes(trading_pairs)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            if not self._is_failing:
                has_safe_text = isinstance(error, (PolledRefusalError, PolledAuthError, PolledAnswerIncompleteError))
                self.logger().warning(
                    f"The prices could not be read ({error if has_safe_text else type(error).__name__}). They are asked for"
                    f" every {self._connector.QUOTE_POLL_INTERVAL} seconds. This is not logged again until it works.")
            self._is_failing = True
        else:
            self._is_failing = False

    def _snapshot_message(self, trading_pair: str) -> OrderBookMessage:
        """
        The last good quote, or an empty book if it is too old. The update id is the one of the quote in both cases: for a
        controller each new id is a sign that the market data is alive.
        """
        quote = self._connector._last_good_quote(trading_pair)
        has_price = quote is not None and not quote.is_old
        self._log_change(trading_pair, has_price)
        content = {
            "trading_pair": trading_pair,
            "update_id": 0 if quote is None else quote.update_id,
            "bids": quote.book.bids if has_price else [],
            "asks": quote.book.asks if has_price else [],
        }
        return OrderBookMessage(
            OrderBookMessageType.SNAPSHOT, content, timestamp=self._time() - (quote.age if has_price else 0))

    def _log_change(self, trading_pair: str, has_price: bool):
        if has_price and trading_pair in self._pairs_without_price:
            self._pairs_without_price.remove(trading_pair)
            self.logger().info(f"{trading_pair} has a price again.")
        elif not has_price and trading_pair not in self._pairs_without_price:
            self._pairs_without_price.add(trading_pair)
            self.logger().warning(
                f"{trading_pair} has no price: there is no good quote from the last {CONSTANTS.PRICE_MAX_AGE} seconds, by"
                f" the clock of this computer and the time that the exchange gives.")
