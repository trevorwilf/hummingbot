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
class ExchangeClock:
    """
    What is known of the clock of the exchange, as the seconds that it is ahead of time.monotonic(). That number stays the
    same, whatever is done to the clock of this computer and however long the exchange is silent.

    Two say how late it is: the clock of this computer, and the times that the exchange gives for its prices, which are
    from before its answer. The later one counts, and goes on counting. A clock that is set back would otherwise make old
    prices young.

    What both have said is not taken back, also if the clock is set back by just as much as the prices lag behind. What
    only one of them has said can be wrong: the clock was ahead and was put right, or the exchange once gave a wrong time.
    It makes later prices look older than they are, or keeps them away. So it is taken back after the two have shown the
    same time for TAKEN_BACK_AFTER seconds, also if none of these prices could be used.

    What this cannot see: the clock is behind and the prices lag by just as much, for that long, and never before have the
    two agreed on a later time. A connector that starts at that moment would not see it either. And if both go back
    together by less than SAME_TIME, or as slowly as MAX_DRIFT, that looks like a time.monotonic() that runs too fast.
    """
    # Two that differ by no more seconds than this show the same time.
    SAME_TIME: ClassVar[float] = 1.0
    TAKEN_BACK_AFTER: ClassVar[float] = 300.0
    # By how much time.monotonic() can run too fast, in seconds per second. Real ones stay far below this.
    MAX_DRIFT: ClassVar[float] = 0.001

    asked_at: float  # of time.monotonic(), for the last answer with a time
    proven: float  # both have said that it is at least this far ahead
    claimed: float  # the furthest that one of them has said, never less than proven
    same_time_for: float = 0.0  # how long the two have shown the same time, while that was less than claimed

    @classmethod
    def after_answer(cls, known: Optional["ExchangeClock"], exchange_time: Optional[float], asked_at: float,
                     took: float, clock: float) -> Optional["ExchangeClock"]:
        """
        None if the time that the exchange gave is no number, or so far ahead that it has to be wrong.

        :param known: what was known before, if anything was
        :param exchange_time: the time that the exchange gave for its prices, if it gave one
        :param asked_at: when the exchange was asked, by time.monotonic()
        :param took: after how many seconds the answer came
        :param clock: what the clock of this computer showed when the exchange was asked
        """
        by_computer = clock - asked_at
        if exchange_time is None:
            # Such an answer cannot show that the clock is wrong. So the clock counts only if nothing else is known.
            return known or cls(asked_at=asked_at, proven=float("-inf"), claimed=by_computer)
        known = known or cls(asked_at=asked_at, proven=float("-inf"), claimed=float("-inf"))
        by_exchange = exchange_time - took - asked_at
        # What is ahead by less than this makes later prices look older, but they stay good for more than one poll.
        if not by_exchange <= max(by_computer, known.claimed) + CONSTANTS.PRICE_MAX_AGE / 2:
            return None

        # A silence shows nothing, so it counts for one answer at most.
        passed = max(0.0, min(asked_at - known.asked_at, CONSTANTS.PRICE_MAX_AGE))
        proven = max(known.proven, min(by_computer, by_exchange))
        if abs(by_computer - by_exchange) <= cls.SAME_TIME and proven <= by_computer + cls.SAME_TIME:
            # time.monotonic() does not run exactly like the other two. In weeks this adds up to more than PRICE_MAX_AGE,
            # but from one answer to the next it is little. A clock that is set back by more does not get here, and one
            # that goes back step by step while the prices lag more and more is soon too far away.
            proven = max(by_computer, by_exchange, proven - cls.MAX_DRIFT * passed)

        same_time_for, claimed = known.same_time_for, max(known.claimed, proven)
        if by_exchange > by_computer + cls.SAME_TIME:
            same_time_for = 0.0  # the clock of this computer is behind
        elif clock <= exchange_time + cls.SAME_TIME:
            same_time_for += passed
        if same_time_for >= cls.TAKEN_BACK_AFTER:
            claimed, same_time_for = proven, 0.0
        said = by_exchange
        if clock - exchange_time <= CONSTANTS.PRICE_MAX_AGE:
            # By a clock that is further ahead these prices are too old. They are not used, and the clock is not kept.
            said = max(by_exchange, by_computer)
        if said >= claimed:
            claimed, same_time_for = said, 0.0
        return cls(asked_at=max(known.asked_at, asked_at), proven=proven, claimed=claimed, same_time_for=same_time_for)

    def at(self, moment: float) -> float:
        """What the clock of the exchange shows. The moment is one of time.monotonic()."""
        return self.claimed + moment


@dataclass(frozen=True)
class PolledQuote:
    """A good book with its age. The age counts from the moment it was asked for, so it is never too low."""
    book: PolledBook
    asked_at: float  # of time.monotonic(), which no change of the clock moves
    age_when_asked: float  # by the time that the exchange gave
    prices_from: float  # the last time that the exchange gave, by this book or by one before it
    update_id: int

    @classmethod
    def of_answer(cls, book: PolledBook, last_quote: Optional["PolledQuote"], exchange_clock: ExchangeClock,
                  asked_at: float, clock: float) -> Optional["PolledQuote"]:
        """
        None if this good book does not replace the last good quote of its pair: it was asked for earlier, or its prices are
        from an earlier time.

        :param book: the good book of the answer
        :param last_quote: the last good quote of the pair, if there is one
        :param exchange_clock: what is known of the clock of the exchange after this answer
        :param asked_at: when the exchange was asked, by time.monotonic()
        :param clock: what the clock of this computer showed when the exchange was asked
        """
        prices_from = float("-inf")
        if last_quote is not None:
            if asked_at < last_quote.asked_at:
                return None
            prices_from = last_quote.prices_from
        age = 0.0  # without a time nobody says how old the prices are, so they count as new
        if book.exchange_time is not None:
            if last_quote is not None and last_quote.book.exchange_time is None:
                # What comes after prices without a time must not be from before them. When that was is worked out only
                # here, by what is known now: the clock of this computer can have been wrong then.
                prices_from = max(prices_from, exchange_clock.at(last_quote.asked_at))
            if book.exchange_time < prices_from:
                return None
            age = max(0.0, exchange_clock.at(asked_at) - book.exchange_time, clock - book.exchange_time)
            if last_quote is not None and book.exchange_time == last_quote.prices_from:
                # The same prices once more.
                age = max(age, last_quote.age_at(asked_at))
            prices_from = book.exchange_time
        return cls(
            book=book, asked_at=asked_at, age_when_asked=age, prices_from=prices_from, update_id=int(clock * 1e3))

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
        self._shown_in: Dict[str, Optional[OrderBook]] = {}  # the book it was written into, None: there was none yet
        self._had_price: Dict[str, bool] = {}  # what the log says of each pair
        self._output: Optional[asyncio.Queue] = None  # None: nobody listens, and no book may get a price

    def update_books(self):
        """
        Puts a snapshot for each pair whose order book does not show what it has to: its price has become too old, a newer
        one came without a poll, its trading rule has gone or come back, or the tracker has another book for it now.
        """
        for trading_pair in list(self._trading_pairs):
            if (self._quote_to_show(trading_pair) is not self._shown_quotes.get(trading_pair)
                    or self._connector.order_books.get(trading_pair) is not self._shown_in.get(trading_pair)):
                self._put_snapshot(trading_pair)

    def stop_and_empty_books(self):
        """
        For the stop of the network: from then on nothing looks at the age of the prices. A task that is cancelled can still
        run once, so no snapshot is put any more until the next start.
        """
        self._output = None
        self._shown_quotes.clear()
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
        For a new book of a pair. Without a price it is empty: the tracker does not try again after an error, and none of
        the other pairs would ever get a book.

        The tracker can have a book of this pair already, which must not go on showing a quote that was too old. So the
        snapshot is put for that one too. It is also needed for the first book: the tracker reads its queue only when each
        pair has one. In the books of paper trading an older snapshot that waits there would then replace this one.
        """
        quote = self._connector._last_good_quote(trading_pair)
        if quote is None or quote.is_old:
            await self._ask_for_quotes([trading_pair])
        self._put_snapshot(trading_pair)
        return self._snapshot_message(trading_pair)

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
        order_book = self._connector.order_books.get(trading_pair)
        # Before the message is made: the quote can become too old in between. Then the next look at it finds a difference.
        self._shown_quotes[trading_pair] = self._quote_to_show(trading_pair)
        self._shown_in[trading_pair] = order_book
        message = self._snapshot_message(trading_pair)
        self._output.put_nowait(message)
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
