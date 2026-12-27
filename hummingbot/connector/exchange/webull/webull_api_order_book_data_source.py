"""The order books of Webull. They have the best bid and the best ask of each pair, and nothing behind them."""
import time
from typing import TYPE_CHECKING, List, Optional

from hummingbot.connector.exchange.webull import webull_constants as CONSTANTS
from hummingbot.connector.utilities.polled_exchange.polled_errors import PolledDepthNotAvailableError
from hummingbot.connector.utilities.polled_exchange.polled_order_book_data_source import (
    PolledBook,
    PolledOrderBook,
    PolledOrderBookDataSource,
    PolledQuote,
)

if TYPE_CHECKING:
    from hummingbot.connector.exchange.webull.webull_exchange import WebullExchange


def has_old_quote_time(book: PolledBook) -> bool:
    """
    Whether the quote_time of these prices is too long ago by the clock of this computer. So it is if the time is as far
    ahead: one of the two clocks is wrong then, and nobody knows how old the prices are.
    """
    return abs(time.time() - book.exchange_time) > CONSTANTS.WEBULL_QUOTE_MAX_AGE


def refuse_depth(*args, **kwargs):
    """Takes the place of each method that answers a question about a volume, here and in the connector."""
    raise PolledDepthNotAvailableError(
        "Webull gives the best bid and the best ask only. What a larger amount would cost is not known.")


class WebullOrderBook(PolledOrderBook):
    @property
    def _is_too_old(self) -> bool:
        return super()._is_too_old or (self.quote is not None and has_old_quote_time(self.quote.book))

    get_price_for_volume = refuse_depth
    get_vwap_for_volume = refuse_depth
    get_price_for_quote_volume = refuse_depth
    get_quote_volume_for_base_amount = refuse_depth
    get_volume_for_price = refuse_depth
    get_quote_volume_for_price = refuse_depth
    simulate_buy = refuse_depth
    simulate_sell = refuse_depth


class WebullAPIOrderBookDataSource(PolledOrderBookDataSource):
    def __init__(self, trading_pairs: List[str], connector: "WebullExchange"):
        super().__init__(trading_pairs, connector)
        self._order_book_create_function = WebullOrderBook  # paper trading replaces it by one of its own

    def quote_to_show(self, trading_pair: str) -> Optional[PolledQuote]:
        """The quote_time of a quote can become too old while the quote is shown, before its own age is too high."""
        quote = super().quote_to_show(trading_pair)
        return None if quote is None or has_old_quote_time(quote.book) else quote
