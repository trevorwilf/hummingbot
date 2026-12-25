"""The requests that the owner's tools send to NonKYC, with the facts of upgrade/NONKYC_CONTRACT.md.

The key and its secret come from NONKYC_API_KEY and NONKYC_API_SECRET in the environment, and from nowhere else. A tool
that uses this may only run in a container that shares the network of the VPN container. No proxy setting and no
redirect is followed, so a signed request goes to the exchange or nowhere.
"""

import http.client
import json
import os
import re
import time
import urllib.error
import urllib.request
from decimal import Decimal, InvalidOperation

from tool_output import ToolError  # the first one, because it lets Python find the code of the bot

# isort: split
from aiohttp.http import SERVER_SOFTWARE

from hummingbot.connector.exchange.nonkyc import nonkyc_constants as CONSTANTS
from hummingbot.connector.exchange.nonkyc.nonkyc_auth import NonkycAuth
from hummingbot.connector.exchange.nonkyc.nonkyc_web_utils import read_error_code, read_retry_after

BASE_URL = CONSTANTS.REST_URL + CONSTANTS.API_VERSION
TIMEOUT = 30  # seconds
ORDERS_LIMIT = 3000  # the most that /account/orders accepts; it cannot be paged
TRADES_LIMIT = CONSTANTS.ACCOUNT_TRADES_PAGE_LIMIT
MOST_PAGES = 200


class NoAnswerError(ToolError):
    """It is not known whether the exchange has received the request."""

    def __init__(self):
        super().__init__("the exchange gave no answer that can be read")


class RefusedError(ToolError):
    """The exchange has answered with an error. Its text is left out, only the numbers are kept."""

    def __init__(self, status, code, names_an_order=False):
        # The code comes from the server, so it is only used if it is a number.
        self.code = code if code is not None and re.fullmatch(r"\d{1,6}", code) else None
        self.status = status
        self.names_an_order = names_an_order
        super().__init__(f"the exchange answered with an error, HTTP {status}, code {self.code or 'unknown'}")

    @property
    def says_order_is_unknown(self):
        return self.status == 400 and self.code == str(CONSTANTS.UNKNOWN_ORDER_ERROR_CODE)

    @property
    def says_order_was_not_created(self):
        """The same rule as in the connector, see _is_creation_outcome_unknown and _is_rejection there. An answer with
        HTTP 5xx is no refusal, whatever its code says: it has placed orders all the same. An answer that has the id of
        an order next to its error is none either."""
        return not self.names_an_order and (self.status == 401 or (
            self.status // 100 in (2, 4) and self.code in CONSTANTS.CREATION_REFUSAL_ERROR_CODES))

    @property
    def says_request_was_wrong(self):
        """The exchange can block a key that keeps sending such requests. HTTP 5xx and 429 only say that it was the
        wrong moment."""
        return self.status < 500 and self.status != 429


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_):
        return None


class _ExchangeClock:
    """The time of the exchange. The signature needs it, and the clock of the NAS can be wrong."""

    offset = 0.0

    def time(self):
        return time.time() + self.offset


class NonkycAccount:
    def __init__(self):
        key, secret = os.environ.get("NONKYC_API_KEY"), os.environ.get("NONKYC_API_SECRET")
        if not key or not secret:
            raise ToolError("NONKYC_API_KEY and NONKYC_API_SECRET have to be set in the environment")
        self._clock = _ExchangeClock()
        self._clock_is_set = False
        self._auth = NonkycAuth(api_key=key, secret_key=secret, time_provider=self._clock)
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
        self._paused_until = 0.0

    @property
    def seconds_paused(self):
        """How long the exchange still wants no request, after HTTP 429 with `Retry-After`. Most tools end with such an
        error anyway. One that goes on has to wait."""
        return max(self._paused_until - time.monotonic(), 0.0)

    # -- Reading ------------------------------------------------------------------

    def orders(self, status):
        """The orders of the whole account. A list of ORDERS_LIMIT orders may be incomplete."""
        query = {"status": status, "limit": ORDERS_LIMIT}
        return _rows(self._signed("GET", CONSTANTS.ACCOUNT_ORDERS_PATH_URL, query=query))

    def trades(self, since_ms):
        """Every trade of the whole account since that time, each one once."""
        found = {}
        for number in range(MOST_PAGES):
            query = {"since": since_ms, "limit": TRADES_LIMIT, "skip": number * TRADES_LIMIT}
            page = _rows(self._signed("GET", CONSTANTS.ACCOUNT_TRADES_PATH_URL, query=query))
            # A new trade goes to the top and pushes the others down, so a page can repeat rows of the one before it.
            found.update((text_of(row, "id"), row) for row in page)
            if len(page) < TRADES_LIMIT:
                return list(found.values())
        raise ToolError("there are too many trades since that time")

    def order(self, order_id):
        """One order with all its trades, by the id of the exchange or the client id. None if the exchange has none."""
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", order_id):
            raise ToolError("an order has an id that cannot be asked for")
        try:
            answer = self._signed("GET", f"{CONSTANTS.ORDER_WITH_TRADES_PATH_URL}/{order_id}")
        except RefusedError as error:
            if error.says_order_is_unknown:
                return None
            raise
        if not isinstance(answer, dict) or not isinstance(answer.get("isActive"), bool):
            raise NoAnswerError()
        _rows(answer.get("trades"))
        return answer

    def market(self, symbol):
        """The rules of one market."""
        rows = _rows(self._send("GET", CONSTANTS.MARKETS_INFO_PATH_URL))
        market = next((row for row in rows if row.get("symbol") == symbol), None)
        if market is None:
            raise ToolError("the exchange does not have this pair")
        return market

    def best_price(self, symbol, side):
        """The best price of the order book: the lowest one of the "asks" or the highest one of the "bids"."""
        answer = self._send("GET", CONSTANTS.MARKET_ORDERBOOK_PATH_URL, query={"symbol": symbol, "limit": 10})
        levels = _rows(answer.get(side) if isinstance(answer, dict) else None)
        prices = [number_of(level, "price") for level in levels]
        if not prices or min(prices) <= 0:
            raise ToolError("the order book has no price")
        return min(prices) if side == "asks" else max(prices)

    # -- Orders -------------------------------------------------------------------

    def create_limit_order(self, symbol, side, quantity, price, client_id):
        body = {
            "symbol": symbol, "side": side, "quantity": f"{quantity:f}", "type": "limit", "userProvidedId": client_id,
            "price": f"{price:f}",
        }
        self._signed("POST", CONSTANTS.CREATE_ORDER_PATH_URL, body=body)

    def cancel_order(self, client_id):
        """Asks for the end of this one order. Returns whether the exchange has confirmed that. Only another look at the
        order tells how much of it has filled. The exchange also takes its own id of the order. But that comes from an
        answer, and a wrong one would name the order of somebody else. The tools never cancel by symbol."""
        answer = self._signed("POST", CONSTANTS.CANCEL_ORDER_PATH_URL, body={"id": client_id})
        return isinstance(answer, dict) and answer.get("success") is True

    # -- Transport ----------------------------------------------------------------

    def _signed(self, method, path, query=None, body=None):
        if not self._clock_is_set:
            before = time.time()
            answer = self._send("GET", CONSTANTS.SERVER_TIME_PATH_URL)
            server_time = number_of(answer if isinstance(answer, dict) else {}, "serverTime") / 1000
            self._clock.offset = float(server_time) - (before + time.time()) / 2
            self._clock_is_set = True
        return self._send(method, path, query=query, body=body, sign=True)

    def _send(self, method, path, query=None, body=None, sign=False):
        url = BASE_URL + path
        if query:
            # Not encoded, because the exchange checks the signature against what it receives (see NonkycAuth).
            url += "?" + "&".join(f"{name}={value}" for name, value in sorted(query.items()))
        text = "" if body is None else json.dumps(body, separators=(",", ":"))
        headers = {"User-Agent": SERVER_SOFTWARE, "Accept": "application/json"}
        if text:
            headers["Content-Type"] = "application/json"
        if sign:
            headers.update(self._auth.header_for_authentication(url + text))
        request = urllib.request.Request(url, data=text.encode("utf-8") or None, headers=headers, method=method)
        try:
            try:
                with self._opener.open(request, timeout=TIMEOUT) as answer:
                    status, received = answer.status, answer.read()
            except urllib.error.HTTPError as error:
                with error:
                    if error.code == 429:
                        self._paused_until = time.monotonic() + read_retry_after(error.headers)
                    status, received = error.code, error.read()
        except (OSError, http.client.HTTPException):
            raise NoAnswerError() from None
        try:
            answer = json.loads(received.decode("utf-8", errors="replace"), parse_float=Decimal)
        except ValueError:
            answer = None
        fields = answer if isinstance(answer, dict) else {}
        if status >= 300 or fields.get("error"):  # an error can also come with HTTP 200
            raise RefusedError(status, read_error_code(answer), names_an_order=bool(fields.get("id")))
        if answer is None:
            raise NoAnswerError()
        return answer


def _rows(answer):
    if not isinstance(answer, list) or not all(isinstance(row, dict) for row in answer):
        raise NoAnswerError()
    return answer


def text_of(row, name):
    value = row.get(name)
    if not isinstance(value, (str, int)) or isinstance(value, bool) or not str(value).strip():
        raise NoAnswerError()
    return str(value)


def number_of(row, name):
    """An amount, a price or a time of a row. A tool that cannot read one must not go on with a guess."""
    try:
        value = Decimal(str(row[name]))
    except (KeyError, InvalidOperation):
        raise NoAnswerError() from None
    if not value.is_finite() or value < 0:
        raise NoAnswerError()
    return value


def alternate_fee_asset_of(trade):
    """The asset that the fee of a trade was paid in, if it is not the quote asset. None if it is. If there is such an
    asset, `alternateFee` is the amount and `fee` does not count. Every trade has the two fields. If one is missing, if
    the asset is no name (the same rule as in the connector), or if there is an amount without an asset or the other way
    round, it is not known what was paid. That is not zero."""
    if "alternateFeeAsset" not in trade or "alternateFee" not in trade:
        raise NoAnswerError()
    asset = trade["alternateFeeAsset"]
    has_asset = asset not in (None, "")
    if has_asset and not (isinstance(asset, str) and asset.strip()):
        raise NoAnswerError()
    has_amount = trade["alternateFee"] not in (None, "") and number_of(trade, "alternateFee") > 0
    if has_asset != has_amount:
        raise NoAnswerError()
    return asset.strip() if has_asset else None


def pair_of(row):
    """The pair of an order or a trade in the form of the bot. An order of a list has a symbol, a trade has a market."""
    market = row.get("market")
    return text_of(market if isinstance(market, dict) else row, "symbol").replace("/", "-")


def symbol_of(pair):
    return pair.replace("-", "/")
