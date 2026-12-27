import json
import re
from typing import Optional

from hummingbot.connector.exchange.webull import webull_constants as CONSTANTS
from hummingbot.connector.utilities.polled_exchange.polled_errors import PolledRefusalError
from hummingbot.core.api_throttler.async_throttler import AsyncThrottler
from hummingbot.core.web_assistant.auth import AuthBase
from hummingbot.core.web_assistant.connections.data_types import RESTResponse
from hummingbot.core.web_assistant.rest_post_processors import RESTPostProcessorBase
from hummingbot.core.web_assistant.web_assistants_factory import WebAssistantsFactory


def public_rest_url(path_url: str, domain: Optional[str] = None) -> str:
    """There is one address for everything, whatever the domain."""
    return CONSTANTS.REST_URL + path_url


def private_rest_url(path_url: str, domain: Optional[str] = None) -> str:
    return CONSTANTS.REST_URL + path_url


async def read_refusal(response: RESTResponse) -> PolledRefusalError:
    """
    The error for an answer that is one. Its text goes into logs, so it has nothing of the answer but the code, and that only in
    the form of the documented ones. The message of the exchange can name anything: only the documented one for an order that
    it does not have is passed on, because it alone tells that answer from other wrong parameters.
    """
    try:
        answer = json.loads(await response.text())
    except Exception:
        answer = None  # the HTTP status is known all the same
    if not isinstance(answer, dict):
        answer = {}
    code, message = answer.get("error_code"), answer.get("message")
    if not isinstance(code, str) or not re.fullmatch(r"[A-Z][A-Z0-9_]{0,63}", code):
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

    async def post_process(self, response: RESTResponse) -> RESTResponse:
        if 200 <= response.status < 300:
            return response
        raise await read_refusal(response)


def create_throttler() -> AsyncThrottler:
    return AsyncThrottler(CONSTANTS.RATE_LIMITS)


def build_api_factory(throttler: Optional[AsyncThrottler] = None, auth: Optional[AuthBase] = None) -> WebAssistantsFactory:
    return WebAssistantsFactory(
        throttler=throttler or create_throttler(), auth=auth, rest_post_processors=[ErrorAnswers()])
