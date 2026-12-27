from decimal import Decimal
from typing import Dict, Optional

from hummingbot.connector.utils import combine_to_hb_trading_pair
from hummingbot.core.rate_oracle.sources.rate_source_base import RateSourceBase


class UsLocalRateSource(RateSourceBase):
    """
    A rate source that needs no network. Its only price is the quote token against itself, so that the oracle becomes
    ready without any request. Real rates come from the order books of the connectors of the bot, through
    RateOracle.get_pair_rate. The lookups that ask only the source (get_rate and rate_async) find no other rate here.

    RateOracle looks at the prices it has stored before it asks the order books. This source stores no price of a market,
    but it also never renews one that something else has stored: a caller of RateOracle.set_price, such as the rate task
    of MarketDataProvider, or another source that was in use earlier in the same process.
    """

    @property
    def name(self) -> str:
        return "us_local"

    async def get_prices(self, quote_token: Optional[str] = None) -> Dict[str, Decimal]:
        if not quote_token:
            return {}
        return {combine_to_hb_trading_pair(base=quote_token, quote=quote_token): Decimal("1")}
