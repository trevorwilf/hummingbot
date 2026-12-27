import asyncio
import math
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, List, NamedTuple, Optional, Tuple, Union

from hummingbot.connector.exchange.crypto_com import crypto_com_constants as CONSTANTS
from hummingbot.connector.utilities.polled_exchange.polled_errors import PolledAnswerIncompleteError, PolledRefusalError
from hummingbot.connector.utilities.polled_exchange.polled_order_book_data_source import (
    PolledBook,
    PolledOrderBookDataSource,
)


class SpotMarket(NamedTuple):
    """What the prices of a pair depend on. If one of the two changes, a price from before is no longer good."""
    symbol: str
    price_step: Decimal


def read_rows(answer: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The list `data` in the result of an answer."""
    result = answer.get("result")
    rows = result.get("data") if isinstance(result, dict) else None
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise PolledAnswerIncompleteError("The answer of the exchange lacks the list of its data.")
    return rows


def read_number(value: Any) -> Decimal:
    """The documentation shows each number as a text. One without quotes came as an int or as a Decimal."""
    number = None
    if isinstance(value, (str, int, Decimal)) and not isinstance(value, bool):
        try:
            number = Decimal(value)
        except InvalidOperation:
            pass
    if number is None or not number.is_finite():
        raise PolledAnswerIncompleteError("A number in the answer of the exchange is missing or cannot be read.")
    return number


def read_market_number(value: Any) -> Decimal:
    """
    For prices and amounts of the market. The order books of the bot count with floats, and there a number that is far too small
    would be zero, and one that is far too large would be infinite.
    """
    number = read_number(value)
    as_float = float(number)
    if math.isinf(as_float) or (as_float == 0 and number != 0):
        raise PolledAnswerIncompleteError("A number in the answer of the exchange is too small or too large for an order book.")
    return number


class CryptoComAPIOrderBookDataSource(PolledOrderBookDataSource):
    """Knows how to ask for the prices. When to ask, and how long a price is good, is the matter of the parent class."""

    _has_last_prices = True  # what the log says

    async def request_books(self, trading_pairs: List[str]) -> Dict[str, PolledBook]:
        """
        One request for each book and one for the last prices of all pairs, all side by side. So each price in a quote is as old
        as the quote says.

        A pair whose book fails or takes too long is left out, and the others keep theirs. If no book could be read, that is the
        error of the first one. The exchange gives no time with a book, so the books have none.

        A pair can get another symbol or price step while the answers are awaited. Its book is left out then, as it is the one of
        the old symbol, or was checked with the old step.

        The symbols are not asked for here, as the time for a poll is running already: see CryptoComExchange._update_quotes.
        """
        markets = self._connector.markets  # a change makes a new dictionary, so this one stays as it is
        known = [trading_pair for trading_pair in trading_pairs if trading_pair in markets]
        if not known:
            return {}
        symbols = [markets[trading_pair].symbol for trading_pair in known]
        last_prices, *answers = await asyncio.gather(
            self._request_last_prices(symbols), *(self._request_book(symbol) for symbol in symbols), return_exceptions=True)
        good = {pair: answer for pair, answer in zip(known, answers) if not isinstance(answer, BaseException)}
        if not good:
            raise answers[0]
        self._log_change_of_last_prices(last_prices)
        if isinstance(last_prices, BaseException):
            last_prices = {}
        books = {}
        for trading_pair, (bids, asks) in good.items():
            symbol, price_step = market = markets[trading_pair]
            book = PolledBook(bids=bids, asks=asks, last_price=last_prices.get(symbol))
            if self._connector.markets.get(trading_pair) == market and self._shows_its_best_prices(book, price_step):
                books[trading_pair] = book
        return books

    @staticmethod
    def _shows_its_best_prices(book: PolledBook, price_step: Decimal) -> bool:
        """
        The order book of the bot has each price as a float, and get_price rounds that down to the price step. For a price below
        the step this gives zero. For one with more digits than a float has, it can give the step below the right one.
        """
        if not book.is_good:
            return False
        best_prices = max(price for price, _ in book.bids), min(price for price, _ in book.asks)
        try:
            return all(0 < Decimal(str(float(price))) // price_step == price // price_step for price in best_prices)
        except ArithmeticError:
            return False  # more steps than a Decimal can count, and get_price would fail

    async def _ask(self, method: str, parameters: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
        return await asyncio.wait_for(
            self._connector._api_get(path_url=method, params=parameters), timeout=CONSTANTS.CRYPTO_COM_QUOTE_REQUEST_TIMEOUT)

    async def _request_book(self, symbol: str) -> List[List[Tuple[Decimal, Decimal]]]:
        """Bids and asks."""
        answer = await self._ask(
            CONSTANTS.BOOK_METHOD, {"instrument_name": symbol, "depth": str(CONSTANTS.CRYPTO_COM_BOOK_DEPTH)})
        rows = read_rows(answer)
        if len(rows) != 1 or answer["result"].get("instrument_name") != symbol:
            raise PolledAnswerIncompleteError("The answer is not the one order book that was asked for.")
        return [self._read_side(rows[0].get(side)) for side in ("bids", "asks")]

    @staticmethod
    def _read_side(levels: Any) -> List[Tuple[Decimal, Decimal]]:
        """A level is a list of price, quantity and number of orders."""
        if not isinstance(levels, list) or not all(isinstance(level, list) and len(level) >= 2 for level in levels):
            raise PolledAnswerIncompleteError("A side of the order book cannot be read.")
        return [(read_market_number(level[0]), read_market_number(level[1])) for level in levels]

    async def _request_last_prices(self, symbols: List[str]) -> Dict[str, Decimal]:
        """Without a parameter the exchange gives all instruments. One without a trade has null as its price."""
        last_prices = {}
        for row in read_rows(await self._ask(CONSTANTS.TICKERS_METHOD)):
            if row.get("i") in symbols:
                try:
                    last_prices[row["i"]] = read_market_number(row.get("a"))
                except PolledAnswerIncompleteError:
                    continue  # it says nothing about the other pairs
        return last_prices

    def _log_change_of_last_prices(self, last_prices: Union[Dict[str, Decimal], BaseException]):
        """The books are good without them. So it stops nothing, but nobody would see why there is no last price."""
        had_last_prices, self._has_last_prices = self._has_last_prices, not isinstance(last_prices, BaseException)
        if had_last_prices and not self._has_last_prices:
            has_safe_text = isinstance(last_prices, (PolledRefusalError, PolledAnswerIncompleteError))
            self.logger().warning(
                f"The last traded prices could not be read ({last_prices if has_safe_text else type(last_prices).__name__})."
                f" The order books go on without them. This is not logged again until it works.")
