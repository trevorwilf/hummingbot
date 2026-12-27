import json
import re
from typing import Any, Dict, List, Optional, Tuple

from hummingbot.connector.exchange.webull import webull_constants as CONSTANTS
from hummingbot.connector.exchange.webull.webull_auth import WebullAuth
from hummingbot.connector.utilities.polled_exchange.polled_errors import PolledRefusalError
from hummingbot.core.api_throttler.async_throttler import AsyncThrottler
from hummingbot.core.web_assistant.connections.connections_factory import ConnectionsFactory
from hummingbot.core.web_assistant.connections.data_types import RESTRequest, RESTResponse
from hummingbot.core.web_assistant.connections.rest_connection import RESTConnection
from hummingbot.core.web_assistant.rest_post_processors import RESTPostProcessorBase
from hummingbot.core.web_assistant.web_assistants_factory import WebAssistantsFactory


def public_rest_url(path_url: str, domain: Optional[str] = None) -> str:
    """There is one address for everything, whatever the domain."""
    return CONSTANTS.REST_URL + path_url


def private_rest_url(path_url: str, domain: Optional[str] = None) -> str:
    return CONSTANTS.REST_URL + path_url


def _fields_that_come_once(fields: List[Tuple[str, Any]]) -> Dict[str, Any]:
    """Without this the last one of two fields with the same name would count, and nobody would see the other one."""
    answer = dict(fields)
    if len(answer) != len(fields):
        raise ValueError("A field comes twice.")
    return answer


async def read_refusal(response: RESTResponse, auth: Optional[WebullAuth] = None) -> PolledRefusalError:
    """
    The error for an answer that is one. Its text goes into logs, so it has nothing of the answer but the code. That has to have
    the form of the documented ones, which are capital letters and underscores: a number can be the one of an account. It is
    left out too if the key, the secret, the token or the account that a request was about is in it, because these can have the
    same form. The message of the exchange can name anything: only the documented one for an order that it does not have is
    passed on, because it alone tells that answer from other wrong parameters.
    """
    try:
        answer = json.loads(await response.text(), object_pairs_hook=_fields_that_come_once)
    except Exception:
        answer = None  # the HTTP status is known all the same
    if not isinstance(answer, dict):
        answer = {}
    code, message = answer.get("error_code"), answer.get("message")
    if not isinstance(code, str) or not re.fullmatch(r"[A-Z][A-Z_]{0,63}", code) or (auth and auth.has_secret(code)):
        code = ""
    not_found = (417, CONSTANTS.WEBULL_NOT_FOUND_CODE, CONSTANTS.WEBULL_NOT_FOUND_MESSAGE)
    if (response.status, code, message) != not_found:
        message = "The exchange answered with an error."
    return PolledRefusalError(response.status, code, message)


class ErrorAnswers(RESTPostProcessorBase):
    """
    Raises a PolledRefusalError for each answer that is an error. It comes before the web layer, whose own error would have the
    body of the answer in its text.
    """

    def __init__(self, auth: Optional[WebullAuth] = None):
        self._auth = auth

    async def post_process(self, response: RESTResponse) -> RESTResponse:
        if 200 <= response.status < 300:
            return response
        raise await read_refusal(response, self._auth)


def _send_once():
    """
    For one request. aiohttp calls this each time it sends the request. It would repeat a GET whose connection breaks, with the
    same nonce and without asking the budgets. The second time it gets the error of the first one instead.
    """
    failure: Optional[Exception] = None

    async def send(request, handler):
        nonlocal failure
        if failure is not None:
            raise failure
        try:
            return await handler(request)
        except Exception as error:
            failure = error
            raise

    return send


class SentOnceConnection(RESTConnection):
    """
    What is signed once is sent once. A redirect is an answer like any other, and an error: aiohttp would follow it with the same
    headers and body, and so place an order again.
    """

    async def call(self, request: RESTRequest) -> RESTResponse:
        return await self._build_resp(await self._client_session.request(
            method=request.method.value, url=request.url, params=request.params, data=request.data, headers=request.headers,
            allow_redirects=False, middlewares=(_send_once(),)))


class SentOnceConnections:
    """Takes the place of the ConnectionsFactory, over the same session. Other exchanges keep their connections as they are."""

    async def get_rest_connection(self) -> RESTConnection:
        return SentOnceConnection(await ConnectionsFactory()._get_shared_client())

    async def close(self):
        await ConnectionsFactory().close()


def create_throttler() -> AsyncThrottler:
    return AsyncThrottler(CONSTANTS.RATE_LIMITS)


def build_api_factory(throttler: Optional[AsyncThrottler] = None, auth: Optional[WebullAuth] = None) -> WebAssistantsFactory:
    return WebAssistantsFactory(
        throttler=throttler or create_throttler(), auth=auth, rest_post_processors=[ErrorAnswers(auth)],
        connections_factory=SentOnceConnections())
