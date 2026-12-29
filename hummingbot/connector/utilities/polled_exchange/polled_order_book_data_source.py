import asyncio
import time
from collections import Counter
from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Awaitable, Dict, Iterator, List, Optional, Tuple

import pandas as pd

from hummingbot.connector.utilities.polled_exchange import polled_constants as CONSTANTS
from hummingbot.connector.utilities.polled_exchange.polled_errors import (
    PolledAnswerIncompleteError,
    PolledAuthError,
    PolledRefusalError,
)
from hummingbot.core.data_type.order_book import OrderBook
from hummingbot.core.data_type.order_book_message import OrderBookMessage, OrderBookMessageType
from hummingbot.core.data_type.order_book_row import OrderBookRow
from hummingbot.core.data_type.order_book_tracker import OrderBookTracker
from hummingbot.core.data_type.order_book_tracker_data_source import OrderBookTrackerDataSource
from hummingbot.core.utils.async_utils import safe_ensure_future

if TYPE_CHECKING:
    from hummingbot.connector.utilities.polled_exchange.polled_exchange_base import PolledExchangeBase


def _is_positive(value: Any) -> bool:
    return isinstance(value, Decimal) and value.is_finite() and value > 0


@dataclass
class PolledBook:
    """
    What an exchange says about the prices of one pair.

    bids and asks are lists of price and amount. exchange_time is the time in seconds that the exchange gives for these
    prices. It only tells which of two answers has the older prices. It says nothing about their age here: an exchange
    class that finds them too old by the clock of this computer leaves the book out.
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
    """
    A good book, and when it was asked for. Its age counts from there, so it is never too low, and by time.monotonic(), so
    no change of the clock moves it.
    """
    book: PolledBook
    asked_at: float  # of time.monotonic()
    request: int  # the number of the request, from 1 on: time.monotonic() can give two requests the same time

    def may_replace(self, used: Optional["PolledQuote"]) -> bool:
        """
        False for the answer to an earlier request, and for prices that the exchange itself calls older. The same time once
        more is a fresh answer: the exchange confirms these prices now, and a quiet market is no outage.
        """
        if used is None:
            return True
        own_time, used_time = self.book.exchange_time, used.book.exchange_time
        is_older = own_time is not None and used_time is not None and own_time < used_time
        return self.request > used.request and not is_older

    @property
    def age(self) -> float:
        return time.monotonic() - self.asked_at

    @property
    def is_old(self) -> bool:
        return self.age > CONSTANTS.PRICE_MAX_AGE


class PolledOrderBook(OrderBook):
    """A book that knows the quote it shows. Once this is too old it gives no price, also to those who hold on to it."""

    quote: Optional[PolledQuote] = None

    @property
    def _is_too_old(self) -> bool:
        return self.quote is not None and self.quote.is_old

    @property
    def last_trade_price(self) -> float:
        return float("nan") if self._is_too_old else super().last_trade_price

    @last_trade_price.setter
    def last_trade_price(self, value: float):
        OrderBook.last_trade_price.__set__(self, value)

    def get_price(self, is_buy: bool) -> float:
        if self._is_too_old:
            raise EnvironmentError("The price in this order book is too old.")  # the same error as for an empty book
        return super().get_price(is_buy)

    # Everything else that a book tells is made of these two. They give lists, because the book can be emptied while
    # somebody goes through its rows.

    def bid_entries(self) -> Iterator[OrderBookRow]:
        return iter([] if self._is_too_old else list(super().bid_entries()))

    def ask_entries(self) -> Iterator[OrderBookRow]:
        return iter([] if self._is_too_old else list(super().ask_entries()))


class PolledOrderBookTracker(OrderBookTracker):
    """
    The connector, paper trading and all others get the books from here, each time they read a price. A price can have
    become too old since the last check. So each look at the books is a check too.
    """

    stops = 0  # how often it was stopped after a start

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.removals = Counter()  # how often each pair was removed

    @property
    def order_books(self) -> Dict[str, OrderBook]:
        self._data_source.update_books()
        return self._order_books

    @property
    def snapshot(self) -> Dict[str, Tuple[pd.DataFrame, pd.DataFrame]]:
        self._data_source.update_books()
        return super().snapshot

    def stop(self):
        if self._init_order_books_task is not None:  # each start begins with a stop, also the first one
            self.stops += 1
            # These additions end without a book now. Who asks after the next start must not wait for one of them.
            self._data_source._connector._pairs_being_added.clear()
        super().stop()

    def add_trading_pair(self, trading_pair: str) -> Awaitable[bool]:
        """
        False too if the tracker was stopped since the call, also if it runs again by now. Paper trading stops the tracker
        only, so nothing else ends an addition that waits for its first quote.

        And False if the pair was removed since the call: another addition can have been faster, and this one must not bring
        the pair back.

        Both are read right here and not in the coroutine: a task can be made of it that a stop comes before, or a removal.
        """
        return self._add_unless_void(trading_pair, self._stops_and_removals(trading_pair))

    def _stops_and_removals(self, trading_pair: str) -> Tuple[int, int]:
        """An addition of the pair is void as soon as this is not what it was at its call."""
        return self.stops, self.removals[trading_pair]

    async def remove_trading_pair(self, trading_pair: str) -> bool:
        """
        The connector removes a pair by this too, so everything that belongs to a removal is done here.

        While the first books are made, the start goes through the list of the pairs. It would skip another pair if this one
        left the list, and make a new book for this one if it waits for its price just then. So it has to be done first, or
        be stopped. From then on nothing is awaited here, as a start in between would go through the list again. That is why
        the task of the pair, for whose end the base class would wait, is taken from it.

        Each earlier addition of the pair is void in the same step in which the book goes. One through the connector ends at
        once and loses its entry. Otherwise a stop would put the pair into the list for the next start, and who asks from now
        on would wait for that addition.

        Nothing looks at the age of its price any more. So the book is emptied for those who still hold it.
        """
        while self._init_order_books_task is not None and not self.ready:  # it was started, also by paper trading
            await asyncio.sleep(0.1)
        order_book = self._order_books.get(trading_pair)
        tracking = self._tracking_tasks.pop(trading_pair, None)
        if tracking is not None:
            tracking.cancel()
        is_removed = await super().remove_trading_pair(trading_pair)
        if is_removed:
            self.removals[trading_pair] += 1
            connector = self._data_source._connector
            adding = connector._pairs_being_added.pop(trading_pair, None)
            if adding is not None:
                adding.cancel()
            connector._drop_quotes(trading_pair)
            self._data_source.empty_book(trading_pair, order_book)
        return is_removed

    async def _add_unless_void(self, trading_pair: str, at_call: Tuple[int, int]) -> bool:
        """
        Until the first quote has come nothing of the pair is put anywhere, not even into the list of the pairs: a start in
        between would make a book for it. Then all of it is done in one step, without awaiting anything.

        The book of a pair that was removed before is still empty then, as its quote counts only from this step on. The
        next look at the books puts it there.
        """
        if trading_pair in self._order_books:
            self.logger().warning(f"Trading pair {trading_pair} is already being tracked")
            return False
        while self._stops_and_removals(trading_pair) == at_call and not self.ready:
            await asyncio.sleep(0.1)  # wait_ready would go on waiting after a stop
        if self._stops_and_removals(trading_pair) != at_call:
            return False
        self.logger().info(f"Adding trading pair {trading_pair} to order book tracker...")
        try:
            order_book = await self._initial_order_book_for_trading_pair(trading_pair)
        except Exception:
            self.logger().exception(f"Error adding trading pair {trading_pair}")
            return False
        if self._stops_and_removals(trading_pair) != at_call:
            return False
        if trading_pair not in self._order_books:  # two can have asked for it at the same time
            self._data_source.add_trading_pair(trading_pair)  # the connector and the tracker have the same list
            self._order_books[trading_pair] = order_book
            self._tracking_message_queues[trading_pair] = asyncio.Queue()
            self._tracking_tasks[trading_pair] = safe_ensure_future(self._track_single_book(trading_pair))
            self.logger().info(f"Successfully added trading pair {trading_pair} to order book tracker")
        return True

    async def _track_single_book(self, trading_pair: str):
        """
        The data source writes each snapshot into the book at once. The same snapshot arrives here later, maybe after a
        newer one: for a moment a price would be back that is too old, or whose pair has lost its trading rule. So it is
        only taken out of the queue.
        """
        message_queue = self._tracking_message_queues[trading_pair]
        while True:
            await message_queue.get()


class PolledOrderBookDataSource(OrderBookTrackerDataSource):
    """Fills the order books by asking for the prices again and again. It opens no other connection."""

    # The longest time between two checks whether the books show what they have to, also while an answer is awaited. If a
    # price becomes too old before, the next check comes right then.
    AGE_CHECK_INTERVAL = 0.1

    def __init__(self, trading_pairs: List[str], connector: "PolledExchangeBase"):
        super().__init__(trading_pairs)
        self._order_book_create_function = PolledOrderBook  # paper trading replaces it by one of its own
        self._connector = connector
        self._is_failing = False
        # What was last written for each pair, None for no price, and into which book, None if there was none yet.
        self._shown: Dict[str, Tuple[Optional[PolledQuote], Optional[OrderBook]]] = {}
        self._had_price: Dict[str, bool] = {}  # what the log says of each pair
        self._output: Optional[asyncio.Queue] = None  # None: nobody listens, and no book may get a price
        self._age_check: Optional[asyncio.Task] = None  # the one of the last start

    @property
    def _order_books(self) -> Dict[str, OrderBook]:
        """Without the check of PolledOrderBookTracker, which is made in here."""
        return self._connector.order_book_tracker._order_books

    def update_books(self):
        """
        Puts a snapshot for each pair whose order book does not show what it has to: its price has become too old, a newer
        one came without a poll, its trading rule has gone or come back, or the tracker has another book for it now.
        """
        for trading_pair in list(self._trading_pairs):
            to_show = self.quote_to_show(trading_pair), self._order_books.get(trading_pair)
            if to_show != self._shown.get(trading_pair, (None, None)):
                self._put_snapshot(trading_pair)

    def stop_and_empty_books(self):
        """
        For the stop of the network: from then on nothing looks at the age of the prices. A task that is cancelled can still
        run once, so no snapshot is put any more until the next start.
        """
        self._output = None
        for trading_pair, order_book in self._order_books.items():
            self.empty_book(trading_pair, order_book)
            self._shown[trading_pair] = None, order_book

    def empty_book(self, trading_pair: str, order_book: Optional[OrderBook]):
        """
        Also the book that was last written for the pair. After a stop the tracker makes new ones, and nothing looks at the
        price in the one from before, which somebody can still hold.
        """
        for book in (order_book, self._shown.pop(trading_pair, (None, None))[1]):
            if book is not None:
                book.apply_snapshot([], [], book.snapshot_uid)
                book.last_trade_price = float("nan")

    async def get_last_traded_prices(self, trading_pairs: List[str], domain: Optional[str] = None) -> Dict[str, float]:
        """
        The order book tracker asks again at once for each pair that is missing here. So each pair gets a row, and
        nothing is requested.
        """
        return {trading_pair: self._last_price(trading_pair) for trading_pair in trading_pairs}

    async def get_new_order_book(self, trading_pair: str) -> OrderBook:
        order_book = await super().get_new_order_book(trading_pair)
        self._complete(order_book, trading_pair)
        return order_book

    def _complete(self, order_book: OrderBook, trading_pair: str):
        """A snapshot has neither the last price nor the age of its quote. So the book gets both here."""
        order_book.last_trade_price = self._last_price(trading_pair)
        if isinstance(order_book, PolledOrderBook):  # paper trading has books of its own class
            order_book.quote = self._connector._last_good_quote(trading_pair)

    async def listen_for_order_book_snapshots(self, ev_loop: asyncio.AbstractEventLoop, output: asyncio.Queue):
        # The tracker keeps its queue over a stop. What still waits there has the prices from before.
        while not output.empty():
            output.get_nowait()
        self._output = output
        age_check = self._age_check = asyncio.ensure_future(self._keep_books_updated())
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
            # Paper trading stops the tracker only. If that was for a new start, the next listener can be at work already.
            if self._age_check is age_check:
                self.stop_and_empty_books()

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
        For a new book of a pair. Without a price it is empty: the tracker does not try again after an error, and none of
        the other pairs would ever get a book.

        The tracker can have a book of this pair already, which must not go on showing a quote that was too old. So the
        snapshot is put for that one too.
        """
        quote = self._connector._last_good_quote(trading_pair)
        if quote is None or quote.is_old:
            await self._ask_for_quotes([trading_pair])
        self._put_snapshot(trading_pair)
        return self._snapshot_message(trading_pair)

    def quote_to_show(self, trading_pair: str) -> Optional[PolledQuote]:
        """The last good quote. None, so no price anywhere, if it is too old or its pair has no trading rule."""
        quote = self._connector._last_good_quote(trading_pair)
        return None if quote is None or quote.is_old or self._connector._lacks_trading_rule(trading_pair) else quote

    def _last_price(self, trading_pair: str) -> float:
        quote = self.quote_to_show(trading_pair)
        last_price = None if quote is None else quote.book.last_price
        return float("nan") if last_price is None else float(last_price)

    def _put_snapshot(self, trading_pair: str):
        """
        The book is written right here and not by the tracker, so a price that is too old goes at once. This also works
        before each pair has its first book.

        The pair can have been removed while an answer was awaited, or is only being added. Then there is nothing to put.
        """
        if self._output is None or trading_pair not in self._trading_pairs:
            return
        order_book = self._order_books.get(trading_pair)
        if order_book is not self._shown.get(trading_pair, (None, None))[1]:
            self.empty_book(trading_pair, None)
        # Before the message is made: the quote can become too old in between. Then the next look at it finds a difference.
        self._shown[trading_pair] = self.quote_to_show(trading_pair), order_book
        message = self._snapshot_message(trading_pair)
        self._log_change(trading_pair, len(message.bids) > 0)
        self._output.put_nowait(message)
        if order_book is not None:
            order_book.apply_snapshot(message.bids, message.asks, message.update_id)
            self._complete(order_book, trading_pair)

    async def _keep_books_updated(self):
        """A price can become too old while the next answer is awaited. So this does not wait for it."""
        while True:
            highest_age = max((quote.age for quote, _ in self._shown.values() if quote is not None), default=0.0)
            await self._sleep(min(self.AGE_CHECK_INTERVAL, max(0.001, CONSTANTS.PRICE_MAX_AGE - highest_age)))
            self.update_books()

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
        The quote to show, or an empty book. The update id is the request of the last good quote in both cases: for a
        controller each new id is a sign that the market data is alive.
        """
        last_quote, quote = self._connector._last_good_quote(trading_pair), self.quote_to_show(trading_pair)
        content = {
            "trading_pair": trading_pair,
            "update_id": 0 if last_quote is None else last_quote.request,
            "bids": [] if quote is None else quote.book.bids,
            "asks": [] if quote is None else quote.book.asks,
        }
        return OrderBookMessage(
            OrderBookMessageType.SNAPSHOT, content, timestamp=self._time() - (0 if quote is None else quote.age))

    def _log_change(self, trading_pair: str, has_price: bool):
        if self._connector._awaits_trading_rules:
            return  # each start begins like this
        had_price = self._had_price.get(trading_pair)
        self._had_price[trading_pair] = has_price
        if has_price and had_price is False:
            self.logger().info(f"{trading_pair} has a price again.")
        elif not has_price and had_price is not False:
            self.logger().warning(
                f"{trading_pair} has no price: the exchange no longer lists a trading rule for it, or gave no good price in"
                f" the last {CONSTANTS.PRICE_MAX_AGE} seconds.")
