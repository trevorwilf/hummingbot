import asyncio
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING, Dict, Iterator, List, Optional, Tuple

import pandas as pd

from hummingbot.connector.utilities.polled_exchange.polled_errors import PolledDepthNotAvailableError
from hummingbot.connector.utilities.polled_exchange.polled_order_book_data_source import (
    PolledOrderBook,
    PolledOrderBookDataSource,
    PolledQuote,
)
from hummingbot.core.data_type.order_book_message import OrderBookMessage
from hummingbot.core.data_type.order_book_row import OrderBookRow

if TYPE_CHECKING:
    from hummingbot.connector.exchange.robinhood.robinhood_exchange import RobinhoodExchange


def refuse_depth(*_, **__):
    """Stands in place of all that would answer from the amounts of a book. The ones here are placeholders."""
    raise PolledDepthNotAvailableError(
        "Robinhood tells the best bid and the best ask only. How much is on offer at these prices or behind them is not known.")


class RobinhoodOrderBookRow(OrderBookRow):
    """
    A row of the book. What saves a row as it is, like the recorder of market data, gets the price, and None for the amount.
    But nobody can ask for the amount, and not for the price either: who goes through the rows up to a price adds up amounts.
    The price alone is in get_price.
    """

    price = amount = property(refuse_depth)


class RobinhoodOrderBook(PolledOrderBook):
    """
    One price on each side. It gives these two prices, and refuses each question about a volume.

    Compiled code calls c_get_vwap_for_volume and its like, past the methods below. But all of these go through the rows from
    bid_entries or ask_entries, and ask the first one for its price or its amount. So they are refused there. Without a row
    they would answer that nothing is on offer, which nobody knows either. So an empty side is refused as a whole.
    """

    get_price_for_volume = refuse_depth
    get_vwap_for_volume = refuse_depth
    get_price_for_quote_volume = refuse_depth
    get_quote_volume_for_base_amount = refuse_depth
    get_volume_for_price = refuse_depth
    get_quote_volume_for_price = refuse_depth
    simulate_buy = refuse_depth
    simulate_sell = refuse_depth

    def bid_entries(self) -> Iterator[OrderBookRow]:
        return self._guarded(super().bid_entries())

    def ask_entries(self) -> Iterator[OrderBookRow]:
        return self._guarded(super().ask_entries())

    @staticmethod
    def _guarded(entries: Iterator[OrderBookRow]) -> Iterator[OrderBookRow]:
        rows = [RobinhoodOrderBookRow(row.price, None, row.update_id) for row in entries]
        if not rows:
            refuse_depth()
        return iter(rows)

    @property
    def snapshot(self) -> Tuple[pd.DataFrame, pd.DataFrame]:
        """
        What the client shows. The amount is NaN, because the placeholder would look like a volume on offer. An empty side is an
        empty table here, as in each other book.
        """
        sides = super().bid_entries(), super().ask_entries()
        bids, asks = (
            pd.DataFrame(
                data=[(row.price, float("nan"), row.update_id) for row in rows], columns=OrderBookRow._fields, dtype="float64")
            for rows in sides)
        return bids, asks


class RobinhoodAPIOrderBookDataSource(PolledOrderBookDataSource):
    """The prices themselves are asked for in RobinhoodExchange._request_quotes."""

    def __init__(self, trading_pairs: List[str], connector: "RobinhoodExchange"):
        super().__init__(trading_pairs, connector)
        self._order_book_create_function = RobinhoodOrderBook  # paper trading replaces it by one of its own
        self._end_of_poll = asyncio.Event()  # of the one that is under way, or else of the next one
        self._has_polled = False  # since the start

    def stop_and_empty_books(self):
        super().stop_and_empty_books()
        self._has_polled = False

    async def get_last_traded_prices(self, trading_pairs: List[str], domain: Optional[str] = None) -> Dict[str, float]:
        """Robinhood tells no price of a trade, and the middle of bid and ask is none. Each pair gets a row all the same."""
        return {trading_pair: float("nan") for trading_pair in trading_pairs}

    def quote_to_show(self, trading_pair: str) -> Optional[PolledQuote]:
        """
        None too if get_price would tell another price than the one that came, rounded down to the step of the pair. It rounds
        what the book keeps, a float, and that can be a little higher or lower: a bid just below a step would get to that step.
        A price below the first step would be zero, and one very far above it an error.

        Paper trading reads no trading rules, and rounds by steps of its own.
        """
        quote, rule = super().quote_to_show(trading_pair), self._connector.trading_rules.get(trading_pair)
        if quote is None or rule is None:
            return quote
        step = rule.min_price_increment
        try:
            is_told_right = all(
                price // step == Decimal(str(float(price))) // step >= 1
                for price in (quote.book.bids[0][0], quote.book.asks[0][0]))
        except InvalidOperation:  # so far above the step that Decimal cannot tell
            is_told_right = False
        return quote if is_told_right else None

    async def _ask_for_quotes(self, trading_pairs: List[str]):
        await super()._ask_for_quotes(trading_pairs)
        self._has_polled = True
        end_of_poll, self._end_of_poll = self._end_of_poll, asyncio.Event()
        end_of_poll.set()

    async def _order_book_snapshot(self, trading_pair: str) -> OrderBookMessage:
        """
        Each poll asks for all pairs with one request. So a new book without a price waits for the end of a poll, and does not
        ask for its own pair. If there is no price then either, the book is empty and one of the next polls fills it.

        The tracker makes the first books one after the other. The first poll has asked for all of them, so one wait is enough
        for a start. With one for each pair that has no price it would take as many polls as there are such pairs.
        """
        if not self._connector._has_tracker_started or trading_pair not in self._trading_pairs:
            return await super()._order_book_snapshot(trading_pair)  # no poll has this pair
        quote = self._connector._last_good_quote(trading_pair)
        is_asked_for = self._has_polled and not self._connector.order_book_tracker.ready
        if (quote is None or quote.is_old) and not is_asked_for:
            await self._end_of_poll.wait()
        self._put_snapshot(trading_pair)
        return self._snapshot_message(trading_pair)
