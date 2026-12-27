import asyncio
import time
from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING, Any, ClassVar, Dict, List, Optional, Tuple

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
    # Two clocks that differ by no more seconds than this show the same time.
    SAME_TIME: ClassVar[float] = 1.0

    book: PolledBook
    asked_at: float  # of time.monotonic(), which no change of the clock moves
    age_when_asked: float  # by the time that the exchange gave
    exchange_clock: float  # what the clock of the exchange showed when it was asked, as far as it is known here
    prices_from: float  # the time that the exchange gave for the prices. Without one: its clock when it was asked
    update_id: int

    @classmethod
    def of_answer(cls, book: PolledBook, last_quote: Optional["PolledQuote"], asked_at: float, took: float,
                  clock: float) -> Optional["PolledQuote"]:
        """
        None if this good book does not replace the last good quote of its pair: it was asked for earlier, its prices are
        from an earlier time, or its time is so far ahead that it has to be wrong.

        The age is the time of the exchange now less the time that it gave for the prices. The clock of this computer
        alone does not tell the time of the exchange: set back, it would make old prices young. So the time that the last
        good quote showed goes on by time.monotonic(), however long that was ago, and the later one of the two counts.

        That time can be ahead: the clock was ahead and was put right, or the exchange once gave a wrong time. Later
        prices then look older than they are. This is only taken back while the clock and the exchange, which know nothing
        of each other, show the same time. It takes many answers in a row, 1 % of the time between them each. A silence
        shows nothing, so it counts for one answer at most.

        :param book: the good book of the answer
        :param last_quote: the last good quote of the pair, if there is one
        :param asked_at: when the exchange was asked, by time.monotonic()
        :param took: after how many seconds the answer came
        :param clock: what the clock of this computer showed when the exchange was asked
        """
        exchange_clock, passed = clock, 0.0
        if last_quote is not None:
            passed = asked_at - last_quote.asked_at
            if passed < 0:
                return None
            exchange_clock = last_quote.exchange_clock + passed
        age = 0.0
        if book.exchange_time is None:
            # Nobody says how old these prices are, so they count as new. What comes after them must not be from before.
            # The clock counts only without a last quote: if it is far ahead just now, no later prices would be taken.
            prices_from = exchange_clock if last_quote is None else max(exchange_clock, last_quote.prices_from)
        else:
            exchange_clock = max(clock, exchange_clock)
            prices_from = book.exchange_time
            # The prices are from before the answer. A time that is ahead by more than this, or that is no number, does
            # not count. What is ahead by less makes later prices look older, but they stay good for more than one poll.
            shown_at_least = prices_from - took
            if not shown_at_least <= exchange_clock + CONSTANTS.PRICE_MAX_AGE / 2:
                return None
            if shown_at_least - cls.SAME_TIME <= clock <= prices_from + cls.SAME_TIME:
                exchange_clock = max(clock, exchange_clock - 0.01 * min(passed, CONSTANTS.PRICE_MAX_AGE))
            exchange_clock = max(exchange_clock, shown_at_least)
            age = max(0.0, exchange_clock - prices_from)
            if last_quote is not None:
                if prices_from < last_quote.prices_from:
                    return None
                if prices_from == last_quote.prices_from:
                    # The same prices once more.
                    age = max(age, last_quote.age_at(asked_at))
        return cls(book=book, asked_at=asked_at, age_when_asked=age, exchange_clock=exchange_clock,
                   prices_from=prices_from, update_id=int(clock * 1e3))

    def age_at(self, moment: float) -> float:
        """The moment is one of time.monotonic()."""
        return moment - self.asked_at + self.age_when_asked

    @property
    def age(self) -> float:
        return self.age_at(time.monotonic())

    @property
    def is_old(self) -> bool:
        return self.age > CONSTANTS.PRICE_MAX_AGE


class PolledOrderBook(OrderBook):
    """
    The data source writes each snapshot into this book at once. The tracker gets the same snapshot over its queues and
    would write it a second time, maybe over a newer one: for a moment a price would be back that is too old, or whose pair
    has lost its trading rule. So what comes from the tracker changes nothing.
    """

    def restore_from_snapshot_and_diffs(self, snapshot: OrderBookMessage, diffs: List[OrderBookMessage]):
        pass


class PolledOrderBookDataSource(OrderBookTrackerDataSource):
    """Fills the order books by asking for the prices again and again. It opens no other connection."""

    # How often it is checked whether a price has become too old, also while an answer is awaited.
    AGE_CHECK_INTERVAL = 0.5

    def __init__(self, trading_pairs: List[str], connector: "PolledExchangeBase"):
        super().__init__(trading_pairs)
        self._order_book_create_function = PolledOrderBook  # paper trading replaces it by one of its own
        self._connector = connector
        self._is_failing = False
        self._shown_quotes: Dict[str, Optional[PolledQuote]] = {}  # by the last snapshot of each pair, None: no price
        self._had_price: Dict[str, bool] = {}  # what the log says of each pair
        self._output: Optional[asyncio.Queue] = None  # None: nobody listens, and no book may get a price

    def update_books(self):
        """
        Puts a snapshot for each pair whose order book does not show what it has to: its price has become too old, a newer
        one came without a poll, or its trading rule has gone or come back.
        """
        for trading_pair in list(self._trading_pairs):
            if self._quote_to_show(trading_pair) is not self._shown_quotes.get(trading_pair):
                self._put_snapshot(trading_pair)

    def stop_and_empty_books(self):
        """
        For the stop of the network: from then on nothing looks at the age of the prices. A task that is cancelled can still
        run once, so no snapshot is put any more until the next start.
        """
        self._output = None
        for order_book in self._connector.order_books.values():
            order_book.apply_snapshot([], [], order_book.snapshot_uid)
            order_book.last_trade_price = float("nan")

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
        age_check = asyncio.ensure_future(self._keep_books_updated())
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
            # The tracker reads its queue only when each pair has its first book. In the books of paper trading an older
            # snapshot that waits there would then replace this one, so this one has to come after it.
            self._output.put_nowait(message)
        return message

    def _quote_to_show(self, trading_pair: str) -> Optional[PolledQuote]:
        """The last good quote. None, so that the order book is empty, if it is too old or its pair has no trading rule."""
        quote = self._connector._last_good_quote(trading_pair)
        return None if quote is None or quote.is_old or self._connector._lacks_trading_rule(trading_pair) else quote

    def _last_price(self, trading_pair: str) -> float:
        quote = self._quote_to_show(trading_pair)
        last_price = None if quote is None else quote.book.last_price
        return float("nan") if last_price is None else float(last_price)

    def _put_snapshot(self, trading_pair: str):
        """
        The tracker would apply a snapshot later, and before each pair has its first book not at all. It also leaves the
        last trade price as it is. So the book is written right here, and a price that is too old goes at once.
        """
        if self._output is None:
            return
        message = self._snapshot_message(trading_pair)
        self._output.put_nowait(message)
        order_book = self._connector.order_books.get(trading_pair)
        if order_book is not None:
            order_book.apply_snapshot(message.bids, message.asks, message.update_id)
            order_book.last_trade_price = self._last_price(trading_pair)

    async def _keep_books_updated(self):
        """A price can become too old while the next answer is awaited. So this does not wait for it."""
        while True:
            await self._sleep(self.AGE_CHECK_INTERVAL)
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
        The quote to show, or an empty book. The update id is the one of the last good quote in both cases: for a
        controller each new id is a sign that the market data is alive.
        """
        last_quote, quote = self._connector._last_good_quote(trading_pair), self._quote_to_show(trading_pair)
        self._log_change(trading_pair, quote is not None)
        self._shown_quotes[trading_pair] = quote
        content = {
            "trading_pair": trading_pair,
            "update_id": 0 if last_quote is None else last_quote.update_id,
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
                f"{trading_pair} has no price: the exchange no longer lists a trading rule for it, or there is no good quote"
                f" from the last {CONSTANTS.PRICE_MAX_AGE} seconds, by the clock of this computer and the time that the"
                f" exchange gives.")
