"""How the Exchange of Crypto.com talks, for the stand-in exchange.

From the documentation (docs/crypto_com/common_reference.md): the addresses, the type of a request and its envelope, what is
signed, the form of an answer and of an error, the codes with their HTTP status, and the 60 seconds that a nonce can be off.

Made up: the keys, and the text of the error message, which has the key and an account in it, so that a test sees whether
somebody repeats it. That a private method has to be a POST is not written there either; it only shows a JSON body.

Of the methods only the placing of an order and the look at one order are carried out, with the few fields that this phase
knows. The phases that read more bring the documentation of those methods with them. Until then a test can give the result of
any other method itself, see `results`.
"""

import hashlib
import hmac
import json
import re
import secrets
import time
from http.server import BaseHTTPRequestHandler
from test.hummingbot.connector.utilities.polled_exchange.polled_stand_in import PolledStandIn, StandInRequest
from test.isolated_asyncio_wrapper_test_case import IsolatedAsyncioWrapperTestCase
from typing import Any, Dict, List, Tuple
from unittest.mock import patch

import aiohttp

from hummingbot.connector.exchange.crypto_com import (
    crypto_com_constants as CONSTANTS,
    crypto_com_web_utils as web_utils,
)
from hummingbot.connector.exchange.crypto_com.crypto_com_auth import CryptoComAuth
from hummingbot.core.web_assistant.connections.connections_factory import ConnectionsFactory
from hummingbot.core.web_assistant.connections.data_types import RESTMethod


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
    TICKERS_PATH = f"{ROOT}/public/get-tickers"

    # A partly filled order stays ACTIVE. Only its cumulative_quantity tells.
    OPEN, PARTIALLY_FILLED, FILLED, CANCELED = "ACTIVE", "ACTIVE", "FILLED", "CANCELED"

    # HTTP status and code, as the documentation lists them.
    NOT_FOUND = (200, "40401")
    DUPLICATE_ID = (400, "204")
    INVALID_QUANTITY = (400, "213")
    INVALID_PRICE = (400, "308")
    METHOD_NOT_FOUND = (400, "40002")
    INVALID_REQUEST = (400, "40003")
    MISSING_ARGUMENT = (400, "40004")
    INVALID_NONCE = (400, "40102")
    BAD_SIGNATURE = (401, "40101")

    SECRET_HEADERS = ()
    MAX_CLOCK_DIFFERENCE = 60
    WHOLE_NUMBER = re.compile(r"[0-9]{1,19}")  # an id goes up to 9,223,372,036,854,775,807

    def __init__(self):
        self.key = f"FAKE-KEY-{secrets.token_hex(8)}"
        self.secret = f"FAKE-SECRET-{secrets.token_hex(16)}"
        self.account = f"FAKE-ACCOUNT-{secrets.token_hex(4)}"
        self.results: Dict[str, Any] = {}  # by path: what a test wants as the result of a method that is not carried out here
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
        raise NotImplementedError("No list is known here yet. It comes with the phase that reads the lists.")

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
        return self.refusal(*self.METHOD_NOT_FOUND)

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
