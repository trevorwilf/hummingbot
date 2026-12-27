import logging
from abc import ABC, abstractmethod
from decimal import Decimal
from typing import Dict, Optional

from hummingbot.logger import HummingbotLogger


class RateSourceBase(ABC):
    _logger: Optional[HummingbotLogger] = None

    # The order in which RateOracle.get_pair_rate looks while this source is in use. False: the stored prices come before
    # the order books of the registered connectors. True: the order books come first, and a pair that a registered
    # connector carries never gets a stored price, not even when its book has no price.
    ORDER_BOOKS_FIRST = False

    @property
    @abstractmethod
    def name(self) -> str:
        ...

    @classmethod
    def logger(cls) -> HummingbotLogger:
        if cls._logger is None:
            cls._logger = logging.getLogger(__name__)
        return cls._logger

    @abstractmethod
    async def get_prices(self, quote_token: Optional[str] = None) -> Dict[str, Decimal]:
        ...
