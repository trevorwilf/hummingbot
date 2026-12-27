import json
import re
from typing import Any, Optional

from hummingbot.connector.exchange.crypto_com import crypto_com_constants as CONSTANTS
from hummingbot.connector.utilities.polled_exchange.polled_errors import PolledAnswerIncompleteError, PolledRefusalError
from hummingbot.core.api_throttler.async_throttler import AsyncThrottler
from hummingbot.core.web_assistant.auth import AuthBase
from hummingbot.core.web_assistant.connections.data_types import RESTRequest, RESTResponse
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
    # It goes into error texts, so nothing but a short number passes.
    return str(code) if re.fullmatch(r"-?[0-9]{1,9}", str(code)) else ""


def check_answer(status: int, answer: Any):
    """
    Returns if the answer says success, and raises otherwise. The error has nothing of the answer but its code: the message can
    say anything, and the field `original` repeats the request with key and signature.

    :param status: the HTTP status. It is 200 for some errors, too
    :param answer: the answer as it was parsed, None if it cannot be parsed
    """
    code, is_http_error = read_code(answer), status >= 400
    if code == CONSTANTS.SUCCESS_CODE:
        if is_http_error:
            raise PolledAnswerIncompleteError(f"The exchange answered with HTTP {status} and with the code for success.")
        return
    if not code and not is_http_error:
        raise PolledAnswerIncompleteError("The answer of the exchange has no code that can be read.")
    message = CONSTANTS.CODE_NAMES.get(code, "The exchange answered with an error that has no name here.")
    raise PolledRefusalError(status, code, message)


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
            answer = json.loads(await response.text())  # the text stays in the response, so it can be read again
        except (LookupError, ValueError):
            answer = None
        # Not in the except clause: the error for a text that cannot be parsed has the whole text, and would be kept.
        check_answer(response.status, answer)
        return response


def create_throttler() -> AsyncThrottler:
    return AsyncThrottler(CONSTANTS.RATE_LIMITS)


def build_api_factory(throttler: Optional[AsyncThrottler] = None, auth: Optional[AuthBase] = None) -> WebAssistantsFactory:
    return WebAssistantsFactory(
        throttler=throttler or create_throttler(),
        auth=auth,
        rest_pre_processors=[CryptoComContentType()],
        rest_post_processors=[CryptoComAnswerCheck()])
