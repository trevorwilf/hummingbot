"""The errors of the exchanges that are only asked. Their texts go into logs and events, so whoever raises one of them never
puts a URL query, a header or the body of an answer into it."""
from typing import Any


class OrderNotSentError(Exception):
    """The order was refused here, before any request left. The exchange knows nothing of it."""


class PolledAuthError(Exception):
    """The exchange refused the signature, the key or the token. That says nothing about any order."""


class PolledAnswerIncompleteError(Exception):
    """The answer cannot be read, has a code that is not listed, or lacks a part. Nothing may be concluded from it."""


class PolledDepthNotAvailableError(Exception):
    """The order book has the best prices only, and somebody asked for its depth."""


class PolledRefusalError(Exception):
    """The exchange answered with an error. Only the list of the exchange class says whether that refuses an order."""

    def __init__(self, status: int, code: str, message: str):
        """
        :param status: the HTTP status
        :param code: the code of the exchange as text, empty if it is not known
        :param message: a short text of our own or from the documentation, never the text of the answer
        """
        super().__init__(f"HTTP {status}, code {code or 'not known'}: {message}")
        self.status = status
        self.code = code
        self.message = message


class PolledOrderMissingError(Exception):
    """The exchange does not have the order, by the written rule for missing orders."""


def raise_if_best_prices_only(connector: Any):
    """
    For each question about the depth of an order book, before anybody reads the book. In a book that has the best prices only
    the amounts are placeholders, and an answer that is worked out from them would look like a real one.

    Every connector can be asked. One that says nothing about its order books has their depth.
    """
    if getattr(connector, "ORDER_BOOK_IS_BEST_PRICES_ONLY", False) is True:
        raise PolledDepthNotAvailableError(
            f"The order books of {connector.name} have the best bid and the best ask only, so they say nothing about volumes.")
