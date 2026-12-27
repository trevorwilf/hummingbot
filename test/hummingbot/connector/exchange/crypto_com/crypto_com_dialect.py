"""How the Exchange of Crypto.com talks, for the stand-in exchange.

From the documentation (docs/crypto_com/common_reference.md): the addresses, the type of a request and its envelope, what is
signed, the form of an answer and of an error, the codes with their HTTP status, and the 60 seconds that a nonce can be off.
From docs/crypto_com/rest_*.txt: the fields of the instruments, the books, the tickers and the balances, and the four examples
below whose names begin with DOCUMENTED.

Made up: the keys, and the text of the error message, which has the key and an account in it, so that a test sees whether
somebody repeats it. That a private method has to be a POST is not written there either; it only shows a JSON body. Made up
are also all spot instruments, as the only example is a perpetual, the levels of a book below the best one, what a cursor looks
like, and an answer that lacks its list.

Of the methods for orders only the placing of an order and the look at one order are carried out, with the few fields that the
phases so far know. A test can give the result of any other method itself, see `results`.
"""

import asyncio
import hashlib
import hmac
import json
import re
import secrets
import time
from decimal import Decimal
from http.server import BaseHTTPRequestHandler
from test.hummingbot.connector.utilities.polled_exchange.polled_stand_in import (
    PolledStandIn,
    StandInQuote,
    StandInRequest,
)
from test.isolated_asyncio_wrapper_test_case import IsolatedAsyncioWrapperTestCase
from typing import Any, Callable, Dict, List, Tuple
from unittest.mock import AsyncMock, patch

import aiohttp

from hummingbot.connector.exchange.crypto_com import (
    crypto_com_constants as CONSTANTS,
    crypto_com_web_utils as web_utils,
)
from hummingbot.connector.exchange.crypto_com.crypto_com_auth import CryptoComAuth
from hummingbot.connector.exchange.crypto_com.crypto_com_exchange import CryptoComExchange
from hummingbot.core.api_throttler.data_types import RateLimit
from hummingbot.core.data_type.order_book_tracker import OrderBookTracker
from hummingbot.core.web_assistant.connections.connections_factory import ConnectionsFactory
from hummingbot.core.web_assistant.connections.data_types import RESTMethod

# The example of docs/crypto_com/rest_public-get-instruments.txt, and the only one: a perpetual.
DOCUMENTED_INSTRUMENT = {
    "symbol": "BTCUSD-PERP", "inst_type": "PERPETUAL_SWAP", "display_name": "BTCUSD Perpetual", "base_ccy": "BTC",
    "quote_ccy": "USD", "quote_decimals": "2", "quantity_decimals": "4", "price_tick_size": "0.5", "qty_tick_size": "0.0001",
    "max_leverage": "50", "tradable": True, "expiry_timestamp_ms": "1624012801123", "underlying_symbol": "BTCUSD-INDEX",
    "product_type": "DIGITAL_CURRENCIES"}

# The result in the example of docs/crypto_com/rest_public-get-book.txt.
DOCUMENTED_BOOK = {
    "depth": "10",
    "data": [{
        "asks": [
            ["50126.000000", "0.400000", "0"], ["50130.000000", "1.279000", "0"], ["50136.000000", "1.279000", "0"],
            ["50137.000000", "0.800000", "0"], ["50142.000000", "1.279000", "0"], ["50148.000000", "2.892900", "0"],
            ["50154.000000", "1.279000", "0"], ["50160.000000", "1.133000", "0"], ["50166.000000", "3.090700", "0"],
            ["50172.000000", "1.279000", "0"]],
        "bids": [
            ["50113.500000", "0.400000", "0"], ["50113.000000", "0.051800", "0"], ["50112.000000", "1.455300", "0"],
            ["50106.000000", "1.174800", "0"], ["50100.500000", "0.800000", "0"], ["50100.000000", "1.455300", "0"],
            ["50097.500000", "0.048000", "0"], ["50097.000000", "0.148000", "0"], ["50096.500000", "0.399200", "0"],
            ["50095.000000", "0.399200", "0"]]}],
    "instrument_name": "BTCUSD-PERP"}

# The row in the example of docs/crypto_com/rest_public-get-tickers.txt.
DOCUMENTED_TICKER = {
    "h": "51790.00", "l": "47895.50", "a": "51174.500000", "i": "BTCUSD-PERP", "v": "879.5024", "vv": "26370000.12",
    "oi": "12345.12", "c": "0.03955106", "b": "51170.000000", "k": "51180.000000", "t": "1613580710768"}

# The row in the example of docs/crypto_com/rest_private-user-balance.txt.
DOCUMENTED_BALANCE = {
    "total_available_balance": "4721.05898582", "total_margin_balance": "7595.42571782",
    "total_initial_margin": "2874.36673202", "total_position_im": "486.31273202", "total_haircut": "2388.054",
    "total_maintenance_margin": "1437.18336601", "total_position_cost": "14517.54641301",
    "total_cash_balance": "7890.00320721", "total_collateral_value": "7651.18811483",
    "total_session_unrealized_pnl": "-55.76239701", "instrument_name": "USD", "total_session_realized_pnl": "0.00000000",
    "is_liquidating": False, "total_effective_leverage": "1.90401230", "position_limit": "3000000.00000000",
    "used_position_limit": "40674.69622001", "total_isolated_cash_balance": "0.00000000", "isolated_positions": [],
    "position_balances": [
        {
            "instrument_name": "CRO", "quantity": "24422.72427884", "market_value": "4776.107959969951",
            "collateral_eligible": True, "haircut": "0.5", "collateral_amount": "2388.053979984976",
            "max_withdrawal_balance": "24422.72427884", "reserved_qty": "0.00000000"},
        {
            "instrument_name": "USD", "quantity": "3113.50747209", "market_value": "3113.50747209",
            "collateral_eligible": True, "haircut": "0", "collateral_amount": "3113.50747209",
            "max_withdrawal_balance": "3113.50747209", "reserved_qty": "0.00000000"}]}


def spot_instrument(base: str, **changes) -> Dict[str, Any]:
    """
    Made up. The fields are the documented ones. That the type is CCY_PAIR for spot is not in the documentation, see C-2 in the
    list of the unproven points. A change to None leaves the field in the row, as null.
    """
    return {
        "symbol": f"{base}_USD", "inst_type": "CCY_PAIR", "display_name": f"{base}/USD", "base_ccy": base, "quote_ccy": "USD",
        "quote_decimals": 2, "quantity_decimals": 4, "price_tick_size": "0.01", "qty_tick_size": "0.0001", "max_leverage": "1",
        "tradable": True, "expiry_timestamp_ms": 0, **changes}


class CryptoComStandIn(PolledStandIn):
    """PolledStandIn cannot say where a redirect leads to, so the header for it is added here. No redirect is documented."""

    redirect_to = ""  # goes with every answer, and means something only with an HTTP status of 3xx, see refuse_next()

    def _handle(self, handler: BaseHTTPRequestHandler):
        if self.redirect_to:
            end_headers = handler.end_headers

            def end_headers_with_the_address():
                handler.send_header("Location", self.redirect_to)
                end_headers()

            handler.end_headers = end_headers_with_the_address
        super()._handle(handler)


class CryptoComDialect:
    """
    Make it with new_stand_in(). The key and the signature of this exchange are in the body of a request and not in its headers,
    and an error answer repeats the request. So this dialect has to see the requests that the stand-in keeps, also the ones
    that are refused before anybody looks at their signature. PolledStandIn does not pass them on.
    """

    ROOT = "/exchange/v1"
    PLACE_PATH = f"{ROOT}/private/create-order"
    ORDER_PATH = f"{ROOT}/private/get-order-detail"
    BALANCES_PATH = f"{ROOT}/private/user-balance"
    INSTRUMENTS_PATH = f"{ROOT}/public/get-instruments"
    BOOK_PATH = f"{ROOT}/public/get-book"
    TICKERS_PATH = f"{ROOT}/public/get-tickers"

    # A partly filled order stays ACTIVE. Only its cumulative_quantity tells.
    OPEN, PARTIALLY_FILLED, FILLED, CANCELED = "ACTIVE", "ACTIVE", "FILLED", "CANCELED"

    # HTTP status and code, as the documentation lists them.
    NOT_FOUND = (200, "40401")
    DUPLICATE_ID = (400, "204")
    INVALID_INSTRUMENT = (400, "209")
    INVALID_QUANTITY = (400, "213")
    INVALID_PRICE = (400, "308")
    METHOD_NOT_FOUND = (400, "40002")
    INVALID_REQUEST = (400, "40003")
    MISSING_ARGUMENT = (400, "40004")
    INVALID_NONCE = (400, "40102")
    BAD_SIGNATURE = (401, "40101")

    SECRET_HEADERS = ()
    MAX_CLOCK_DIFFERENCE = 60
    MAX_DEPTH = 50
    WHOLE_NUMBER = re.compile(r"[0-9]{1,19}")  # an id goes up to 9,223,372,036,854,775,807

    def __init__(self):
        self.key = f"FAKE-KEY-{secrets.token_hex(8)}"
        self.secret = f"FAKE-SECRET-{secrets.token_hex(16)}"
        self.account = f"FAKE-ACCOUNT-{secrets.token_hex(4)}"
        self.results: Dict[str, Any] = {}  # by path: what a test wants as the result of a method, whatever is known here
        self.instruments: List[Dict[str, Any]] = []
        self.page_size = 1000  # how many instruments one answer has
        self.requests: List[StandInRequest] = []

    @classmethod
    def new_stand_in(cls) -> CryptoComStandIn:
        stand_in = CryptoComStandIn(cls())
        stand_in.dialect.requests = stand_in.requests  # the same list: the last one is the request that is being answered
        return stand_in

    # -- The signature, written without a look at the connector ---------------------

    def signature(self, envelope: Dict[str, Any]) -> str:
        """What `sig` has to be. Raises KeyError or TypeError if the envelope lacks a part."""
        parts = [envelope["method"], envelope["id"], envelope["api_key"]]
        parameters = envelope["params"]
        for name in sorted(parameters):
            parts.append(name)
            parts.extend(parameters[name] if isinstance(parameters[name], list) else [parameters[name]])
        parts.append(envelope["nonce"])
        code = hmac.new(self.secret.encode("utf-8"), digestmod=hashlib.sha256)
        for part in parts:
            code.update(str(part).encode("utf-8"))
        return code.hexdigest()

    def is_signed(self, request: StandInRequest) -> bool:
        if self._method(request).startswith("public/"):
            return True
        envelope = self._envelope(request)
        try:
            return (envelope["method"], envelope["api_key"], envelope["sig"]) == (
                self._method(request), self.key, self.signature(envelope))
        except (KeyError, TypeError):
            return False

    def _method(self, request: StandInRequest) -> str:
        return request.path.removeprefix(f"{self.ROOT}/")

    @staticmethod
    def _envelope(request: StandInRequest) -> Dict[str, Any]:
        try:
            envelope = json.loads(request.body)
        except ValueError:
            return {}
        return envelope if isinstance(envelope, dict) else {}

    # -- Answers --------------------------------------------------------------------

    def _id_of(self, envelope: Dict[str, Any]) -> int:
        """The documentation has -1 for an id that is missing. One that cannot be read is treated the same here."""
        text = str(envelope.get("id"))
        return int(text) if self.WHOLE_NUMBER.fullmatch(text) else -1

    def refusal(self, status: int, code: str) -> Tuple[int, Dict[str, Any]]:
        """The field `original` is the request as a text, with key and signature: that is how the exchange does it."""
        request = self.requests[-1]
        envelope = self._envelope(request)
        return status, {
            "id": self._id_of(envelope),
            "method": envelope.get("method", "ERROR"),
            "code": int(code),
            "message": f"key {self.key} of account {self.account} is refused",
            "original": request.body.decode("utf-8") or request.target,
        }

    @staticmethod
    def truncated(answer: Dict[str, Any]) -> Dict[str, Any]:
        """
        Made up: the list is missing altogether. The documentation has nothing that says how many rows there should be, so nobody
        could tell an empty list from a complete one.
        """
        return {**answer, "result": {name: value for name, value in answer["result"].items() if name != "data"}}

    def secrets(self) -> List[str]:
        """With the signature of each request that came. Empty texts are left out by the stand-in."""
        return [self.key, self.secret, self.account, *(self._envelope(request).get("sig", "") for request in self.requests)]

    def answer(self, stand_in: PolledStandIn, request: StandInRequest) -> Tuple[int, Any]:
        envelope = self._envelope(request)
        if not request.headers.get("Content-Type", "").startswith("application/json"):
            return self.refusal(*self.INVALID_REQUEST)
        if self._method(request).startswith("private/"):
            if request.method != "POST" or not self._has_texts_only(envelope):
                return self.refusal(*self.INVALID_REQUEST)
            # In whole milliseconds: with fractions of seconds the limit itself would be a matter of rounding.
            if abs(int(envelope["nonce"]) - time.time_ns() // 1_000_000) > self.MAX_CLOCK_DIFFERENCE * 1000:
                return self.refusal(*self.INVALID_NONCE)
        elif request.method != "GET":
            return self.refusal(*self.INVALID_REQUEST)
        if request.path in self.results:
            return self._success(request, self.results[request.path])
        if request.path == self.PLACE_PATH:
            return self._place(stand_in, request, envelope["params"])
        if request.path == self.ORDER_PATH:
            parameters = envelope["params"]
            order = stand_in.find_order(parameters.get("client_oid") or parameters.get("order_id", ""))
            if order is None or stand_in.is_hidden(order):
                return self.refusal(*self.NOT_FOUND)
            return self._success(request, {
                "order_id": order.exchange_order_id, "client_oid": order.client_order_id, "status": order.state,
                "cumulative_quantity": f"{order.filled_base:f}"})
        if request.path == self.INSTRUMENTS_PATH:
            return self._instruments(request)
        if request.path == self.BOOK_PATH:
            return self._book(stand_in, request)
        if request.path == self.TICKERS_PATH:
            return self._success(request, {
                "data": [self._ticker(symbol, quote) for symbol, quote in stand_in.quotes.items()
                         if request.parameters.get("instrument_name", symbol) == symbol]})
        if request.path == self.BALANCES_PATH and stand_in.balances:  # a test has to say first what the account has
            return self._success(request, {"data": [self._balance(stand_in)]})
        return self.refusal(*self.METHOD_NOT_FOUND)

    def _instruments(self, request: StandInRequest) -> Tuple[int, Any]:
        """A cursor is the number of the next row here. The documentation does not say what it looks like."""
        start = int(request.parameters.get("cursor", "0"))
        end = start + self.page_size
        more = {"next_cursor": str(end)} if end < len(self.instruments) else {}
        return self._success(request, {"data": self.instruments[start:end], **more})

    def _book(self, stand_in: PolledStandIn, request: StandInRequest) -> Tuple[int, Any]:
        """The best level is the quote of the stand-in. Each further one is a thousandth away from it, with one more coin."""
        symbol, depth = (request.parameters.get(name, "") for name in ("instrument_name", "depth"))
        if not symbol or not re.fullmatch(r"[0-9]{1,2}", depth) or not 1 <= int(depth) <= self.MAX_DEPTH:
            return self.refusal(*self.MISSING_ARGUMENT)
        if symbol not in stand_in.quotes:
            return self.refusal(*self.INVALID_INSTRUMENT)
        quote, steps = stand_in.quotes[symbol], [Decimal(level) / 1000 for level in range(int(depth))]
        return self._success(request, {
            "depth": depth,
            "data": [{
                "asks": [[f"{quote.ask * (1 + step):f}", str(level), "1"] for level, step in enumerate(steps, start=1)],
                "bids": [[f"{quote.bid * (1 - step):f}", str(level), "1"] for level, step in enumerate(steps, start=1)]}],
            "instrument_name": symbol})

    @staticmethod
    def _ticker(symbol: str, quote: StandInQuote) -> Dict[str, Any]:
        """Without a trade the documentation has null for the prices of trades."""
        last = None if quote.last is None else f"{quote.last:f}"
        return {
            **DOCUMENTED_TICKER, "i": symbol, "h": last, "l": last, "a": last, "c": None if last is None else "0",
            "b": f"{quote.bid:f}", "k": f"{quote.ask:f}", "t": str(time.time_ns() // 1_000_000)}

    @staticmethod
    def _balance(stand_in: PolledStandIn) -> Dict[str, Any]:
        """All that is not about these tokens is the documented example, so none of it fits to them."""
        return {**DOCUMENTED_BALANCE, "position_balances": [
            {**DOCUMENTED_BALANCE["position_balances"][0], "instrument_name": token, "quantity": f"{total:f}",
             "reserved_qty": f"{total - available:f}"}
            for token, (total, available) in stand_in.balances.items()]}

    def _has_texts_only(self, envelope: Dict[str, Any]) -> bool:
        """The documentation: all numbers must be strings."""
        numbers = [envelope["id"], envelope["nonce"]]
        if not isinstance(envelope["params"], dict) or not all(isinstance(number, str) for number in numbers):
            return False
        values = []
        for value in envelope["params"].values():
            values.extend(value if isinstance(value, list) else [value])
        return all(isinstance(value, str) for value in values) and all(map(self.WHOLE_NUMBER.fullmatch, numbers))

    def _place(self, stand_in: PolledStandIn, request: StandInRequest, parameters: Dict[str, Any]) -> Tuple[int, Any]:
        names = ("client_oid", "instrument_name", "side", "type", "price", "quantity")
        if not all(parameters.get(name) for name in names):
            return self.refusal(*self.MISSING_ARGUMENT)
        for name, error in (("price", self.INVALID_PRICE), ("quantity", self.INVALID_QUANTITY)):
            if not re.fullmatch(r"\d+(\.\d+)?", parameters[name]):
                return self.refusal(*error)
        order = stand_in.place_order(*(parameters[name] for name in names))
        if order is None:
            return self.refusal(*self.DUPLICATE_ID)
        return self._success(request, {"order_id": order.exchange_order_id, "client_oid": order.client_order_id})

    def _success(self, request: StandInRequest, result: Any) -> Tuple[int, Dict[str, Any]]:
        return 200, {
            "id": self._id_of(self._envelope(request)), "method": self._method(request), "code": 0, "result": result}


class CryptoComStandInTestCase(IsolatedAsyncioWrapperTestCase):
    """A stand-in exchange, and requests to it on the way that the ones of the connector take."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.stand_in = CryptoComDialect.new_stand_in()
        self.dialect = self.stand_in.dialect
        self.stand_in.start()
        self.addCleanup(self.stand_in.stop)
        self.patch(CONSTANTS, "REST_URL", self.stand_in.base_url + CryptoComDialect.ROOT)
        # Another test can have left its session behind, which belongs to an event loop that no longer runs.
        self.patch(ConnectionsFactory, "_instance", None)
        self.patch(web_utils.CryptoComConnectionsFactory, "_instance", None)
        self.factory = web_utils.build_api_factory(auth=CryptoComAuth(self.dialect.key, self.dialect.secret))

    async def asyncTearDown(self):
        await self.factory.close()
        await ConnectionsFactory().close()  # of a test that shows what the web layer does without this connector
        await super().asyncTearDown()

    def patch(self, target, attribute: str, *args, **kwargs):
        patcher = patch.object(target, attribute, *args, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    async def ask(self, method: str, parameters: Dict[str, Any] = None, factory=None) -> Dict[str, Any]:
        """A private method with its parameters in the body, a public one with them in the query."""
        is_private = method.startswith("private/")
        assistant = await (factory or self.factory).get_rest_assistant()
        return await assistant.execute_request(
            url=(web_utils.private_rest_url if is_private else web_utils.public_rest_url)(method),
            throttler_limit_id=method,
            method=RESTMethod.POST if is_private else RESTMethod.GET,
            params=None if is_private else parameters,
            data=(parameters or {}) if is_private else None,
            is_auth_required=is_private)

    async def place(self, client_order_id: str, factory=None, **changes) -> Dict[str, Any]:
        return await self.ask(CONSTANTS.CREATE_ORDER_METHOD, {
            "client_oid": client_order_id, "instrument_name": "COIN_USD", "side": "BUY", "type": "LIMIT", "price": "100",
            "quantity": "2", **changes}, factory=factory)

    async def send_as_it_is(self, path: str, envelope: Any) -> Tuple[int, Dict[str, Any]]:
        """Not through the connector: any body, and the answer as it came."""
        url, headers = self.stand_in.base_url + path, {"Content-Type": "application/json"}
        async with aiohttp.ClientSession(headers=headers) as session:
            async with session.post(url, data=json.dumps(envelope)) as answer:
                return answer.status, await answer.json()


class CryptoComExchangeTestCase(CryptoComStandInTestCase):
    """The connector itself, and a stand-in exchange with two spot instruments and some money. All of these are made up."""

    PAIR, OTHER_PAIR = "COIN-USD", "OTHER-USD"
    SYMBOL, OTHER_SYMBOL = "COIN_USD", "OTHER_USD"

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.dialect.instruments = [spot_instrument("COIN"), spot_instrument("OTHER")]
        self.stand_in.set_quote(self.SYMBOL, 100, 101, last="100.25")
        self.stand_in.set_quote(self.OTHER_SYMBOL, 5, 6, last="5.25")
        self.stand_in.set_balance("USD", 1000, 900)
        self.stand_in.set_balance("COIN", 3, 2)
        # The budgets have their own tests. Here no request waits for one.
        self.patch(CONSTANTS, "RATE_LIMITS", [
            RateLimit(limit_id=limit.limit_id, limit=1000, time_interval=1) for limit in CONSTANTS.RATE_LIMITS])
        self.patch(OrderBookTracker, "_sleep", AsyncMock())
        self.now = 1_000_000.0
        self.connector = self.new_connector([self.PAIR, self.OTHER_PAIR])

    async def asyncTearDown(self):
        await self.connector.stop_network()
        await super().asyncTearDown()

    def new_connector(self, trading_pairs: List[str], **kwargs) -> CryptoComExchange:
        keys = {"crypto_com_api_key": self.dialect.key, "crypto_com_secret_key": self.dialect.secret}
        return CryptoComExchange(**{**keys, "trading_pairs": trading_pairs, **kwargs})

    async def until(self, condition: Callable[[], Any], seconds: float = 20):
        end = time.monotonic() + seconds
        while not condition():
            self.assertLess(time.monotonic(), end, "It never happened.")
            await asyncio.sleep(0.01)

    async def one_status_pass(self):
        """The clock of the bot moves on by one interval, and the connector asks for everything once."""
        notifier = self.connector._poll_notifier
        self.now += self.connector.ORDER_POLL_INTERVAL
        self.connector.tick(self.now)
        await self.until(lambda: self.connector._poll_notifier is not notifier)

    async def start_until_ready(self):
        await self.connector.start_network()
        await self.one_status_pass()
        await self.until(lambda: self.connector.ready)
