from decimal import Decimal
from typing import Dict, Optional

from hummingbot.connector.utils import combine_to_hb_trading_pair
from hummingbot.core.rate_oracle.sources.rate_source_base import RateSourceBase


class UsLocalRateSource(RateSourceBase):
    """
    A rate source that needs no network. Its only price is the quote token against itself, so that the oracle becomes
    ready without any request. Real rates come from the order books of the connectors of the bot, through
    RateOracle.get_pair_rate. The lookups that ask only the source (get_rate and rate_async) find no other rate here.

    With this source RateOracle.get_pair_rate asks the order books before the prices it has stored. This source stores no
    price of a market and never renews one that something else has stored: a caller of RateOracle.set_price, such as the
    rate task of MarketDataProvider, or another source that was in use earlier in the same process. Such a price is not
    used for a pair that a registered connector carries. If the book of that pair has no price, the pair has no rate.
    Gateway has no order books, so with this source the oracle has no rate for the trading pairs of a registered Gateway
    connector, unless the book of another connector gives one.

    Deliberately not handled: a stored price of a pair that no registered connector carries is still used, and it has no
    age, so it stays when its updates stop.
    """
    ORDER_BOOKS_FIRST = True

    @property
    def name(self) -> str:
        return "us_local"

    async def get_prices(self, quote_token: Optional[str] = None) -> Dict[str, Decimal]:
        if not quote_token:
            return {}
        return {combine_to_hb_trading_pair(base=quote_token, quote=quote_token): Decimal("1")}
