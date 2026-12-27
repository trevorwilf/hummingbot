import json
import re
from decimal import Decimal, InvalidOperation
from typing import Any, Optional

from hummingbot.connector.exchange.crypto_com import crypto_com_constants as CONSTANTS
from hummingbot.connector.exchange.crypto_com.crypto_com_auth import CryptoComAuth
from hummingbot.connector.utilities.polled_exchange.polled_errors import PolledAnswerIncompleteError, PolledRefusalError
from hummingbot.core.api_throttler.async_throttler import AsyncThrottler
from hummingbot.core.web_assistant.auth import AuthBase
from hummingbot.core.web_assistant.connections.connections_factory import ConnectionsFactory
from hummingbot.core.web_assistant.connections.data_types import RESTRequest, RESTResponse
from hummingbot.core.web_assistant.connections.rest_connection import RESTConnection
from hummingbot.core.web_assistant.rest_post_processors import RESTPostProcessorBase
from hummingbot.core.web_assistant.rest_pre_processors import RESTPreProcessorBase
from hummingbot.core.web_assistant.web_assistants_factory import WebAssistantsFactory


def public_rest_url(path_url: str, domain: Optional[str] = None) -> str:
    """
    :param path_url: a method of the exchange, for example public/get-book
    :param domain: not used, there is one address only
    """
    return f"{CONSTANTS.REST_URL}/{path_url}"


def private_rest_url(path_url: str, domain: Optional[str] = None) -> str:
    return public_rest_url(path_url, domain)


def read_code(answer: Any) -> str:
    """The code of an answer as text, so that 0 and "0" are the same. Empty if there is none that can be read."""
    code = answer.get("code") if isinstance(answer, dict) else None
    if isinstance(code, bool) or not isinstance(code, (int, str)):
        return ""
    # It goes into error texts, so nothing but a number passes. The documentation calls it an int, which has up to 10 digits.
    return str(code) if re.fullmatch(r"-?[0-9]{1,10}", str(code)) else ""


def check_answer(status: int, answer: Any):
    """
    Returns if the answer says success, and raises otherwise. The error has nothing of the answer but its code: the message can
    say anything, and the field `original` repeats the request with key and signature.

    :param status: the HTTP status. It is 200 for some errors, too
    :param answer: the answer as it was parsed, None if it cannot be parsed
    """
    code, is_http_error = read_code(answer), status >= 400
    del answer  # the traceback of an error leads to what this function still holds
    if 300 <= status < 400:
        # Whatever else it says: the method was not answered, so nothing is known about an order that it was to place.
        raise PolledAnswerIncompleteError(f"The exchange answered with HTTP {status}, a redirect. It was not followed.")
    if code == CONSTANTS.SUCCESS_CODE:
        if is_http_error:
            raise PolledAnswerIncompleteError(f"The exchange answered with HTTP {status} and with the code for success.")
        return
    if not code and not is_http_error:
        raise PolledAnswerIncompleteError("The answer of the exchange has no code that can be read.")
    message = CONSTANTS.CODE_NAMES.get(code, "The exchange answered with an error that has no name here.")
    raise PolledRefusalError(status, code, message)


class CryptoComResponse(RESTResponse):
    """Its fractions are Decimals, made of the text that came. A float in between can be more than what the exchange said."""

    async def json(self) -> Any:
        return json.loads(await self.text(), parse_float=Decimal)


class CryptoComConnection(RESTConnection):
    """
    Follows no redirect. aiohttp does so unless it is told otherwise: it would send a signed request a second time, also one
    that places an order, and to whatever address the answer names.
    """

    async def call(self, request: RESTRequest) -> RESTResponse:
        return CryptoComResponse(await self._client_session.request(
            method=request.method.value,
            url=request.url,
            params=request.params,
            data=request.data,
            headers=request.headers,
            allow_redirects=False,
        ))


class CryptoComConnectionsFactory(ConnectionsFactory):
    """One session for all requests of this connector, as the parent class has one for the other connectors."""

    _instance = None  # its own: __new__ would otherwise give the object of the parent class, which follows redirects

    async def get_rest_connection(self) -> RESTConnection:
        return CryptoComConnection(aiohttp_client_session=await self._get_shared_client())


class CryptoComContentType(RESTPreProcessorBase):
    """The exchange wants JSON as the type of every request. RESTAssistant gives a GET, so each public method, another one."""

    async def pre_process(self, request: RESTRequest) -> RESTRequest:
        request.headers = {**(request.headers or {}), "Content-Type": "application/json"}
        return request


class CryptoComAnswerCheck(RESTPostProcessorBase):
    """
    Looks at each answer before anybody else does. RESTAssistant would put the whole text of an answer with an HTTP status of
    400 or more into its error, and would take an error with HTTP 200 for a success.
    """

    async def post_process(self, response: RESTResponse) -> RESTResponse:
        try:
            answer = await response.json()  # the text stays in the response, so it can be read again
        except (InvalidOperation, LookupError, ValueError):  # the first one: a number that is too large for a Decimal
            answer = None
        # Not in the except clause: the error for a text that cannot be parsed has the whole text, and would be kept.
        try:
            check_answer(response.status, answer)
        except (PolledAnswerIncompleteError, PolledRefusalError):
            # The traceback of the error leads to this function and to the ones that wait for it. All of them have the response,
            # and that has the text with the field `original`. So the response loses it here.
            answer = response._aiohttp_response = None
            raise
        return response


def create_throttler() -> AsyncThrottler:
    return AsyncThrottler(CONSTANTS.RATE_LIMITS)


def build_api_factory(throttler: Optional[AsyncThrottler] = None, auth: Optional[AuthBase] = None) -> WebAssistantsFactory:
    """Without `auth` a private method fails here, as with empty keys. RESTAssistant alone would send it without a signature."""
    return WebAssistantsFactory(
        throttler=throttler or create_throttler(),
        auth=auth or CryptoComAuth("", ""),
        rest_pre_processors=[CryptoComContentType()],
        rest_post_processors=[CryptoComAnswerCheck()],
        connections_factory=CryptoComConnectionsFactory())
