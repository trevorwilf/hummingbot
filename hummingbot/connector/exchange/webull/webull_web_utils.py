import json
import re
from typing import Any, Callable, Dict, List, Optional, Tuple

import aiohttp

from hummingbot.connector.exchange.webull import webull_constants as CONSTANTS
from hummingbot.connector.exchange.webull.webull_auth import WebullAuth
from hummingbot.connector.utilities.polled_exchange.polled_errors import PolledRefusalError
from hummingbot.core.api_throttler.async_throttler import AsyncThrottler
from hummingbot.core.web_assistant.connections.connections_factory import ConnectionsFactory
from hummingbot.core.web_assistant.connections.data_types import RESTResponse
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

    def __init__(self, auth: Optional[WebullAuth] = None, on_refused_credentials: Optional[Callable[[], None]] = None):
        """:param on_refused_credentials: raises an error of its own for each HTTP 401"""
        self._auth = auth
        self._on_refused_credentials = on_refused_credentials

    async def post_process(self, response: RESTResponse) -> RESTResponse:
        if 200 <= response.status < 300:
            return response
        if response.status == 401 and self._on_refused_credentials is not None:
            response._aiohttp_response.close()  # nobody waits for the text, which can come late or never
            self._on_refused_credentials()
        raise await read_refusal(response, self._auth)


class SentOnceConnections(ConnectionsFactory):
    """
    If the connection of a read breaks, aiohttp sends it once more by itself: with the same nonce, and without asking the
    budget. The base class of the connector lets it. So Webull has a session of its own, which does not do that.
    """

    _instance = None  # without this line it would be the one that all other connectors share

    async def _get_shared_client(self) -> aiohttp.ClientSession:
        client = await super()._get_shared_client()
        client._retry_connection = False
        return client


def create_throttler() -> AsyncThrottler:
    return AsyncThrottler(CONSTANTS.RATE_LIMITS)


def build_api_factory(throttler: Optional[AsyncThrottler] = None, auth: Optional[WebullAuth] = None,
                      on_refused_credentials: Optional[Callable[[], None]] = None) -> WebAssistantsFactory:
    return WebAssistantsFactory(
        throttler=throttler or create_throttler(), auth=auth, connections_factory=SentOnceConnections(),
        rest_post_processors=[ErrorAnswers(auth, on_refused_credentials)])
