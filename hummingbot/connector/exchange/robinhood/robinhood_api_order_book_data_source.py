from typing import TYPE_CHECKING, Dict, List, Optional

from hummingbot.connector.utilities.polled_exchange.polled_errors import PolledDepthNotAvailableError
from hummingbot.connector.utilities.polled_exchange.polled_order_book_data_source import (
    PolledOrderBook,
    PolledOrderBookDataSource,
)

if TYPE_CHECKING:
    from hummingbot.connector.exchange.robinhood.robinhood_exchange import RobinhoodExchange


def refuse_depth(*_, **__):
    """Stands in place of each method that would answer from the amounts of a book. The ones here are placeholders."""
    raise PolledDepthNotAvailableError(
        "Robinhood tells the best bid and the best ask only. How much is on offer at these prices or behind them is not known.")


class RobinhoodOrderBook(PolledOrderBook):
    """One price on each side. It gives these two prices, and refuses each question about a volume."""

    get_price_for_volume = refuse_depth
    get_vwap_for_volume = refuse_depth
    get_price_for_quote_volume = refuse_depth
    get_quote_volume_for_base_amount = refuse_depth
    get_volume_for_price = refuse_depth
    get_quote_volume_for_price = refuse_depth
    simulate_buy = refuse_depth
    simulate_sell = refuse_depth


class RobinhoodAPIOrderBookDataSource(PolledOrderBookDataSource):
    """The prices themselves are asked for in RobinhoodExchange._request_quotes."""

    def __init__(self, trading_pairs: List[str], connector: "RobinhoodExchange"):
        super().__init__(trading_pairs, connector)
        self._order_book_create_function = RobinhoodOrderBook  # paper trading replaces it by one of its own

    async def get_last_traded_prices(self, trading_pairs: List[str], domain: Optional[str] = None) -> Dict[str, float]:
        """Robinhood tells no price of a trade, and the middle of bid and ask is none. Each pair gets a row all the same."""
        return {trading_pair: float("nan") for trading_pair in trading_pairs}
