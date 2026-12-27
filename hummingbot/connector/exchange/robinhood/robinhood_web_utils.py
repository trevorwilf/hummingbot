import json
from typing import Optional

import aiohttp

import hummingbot.connector.exchange.robinhood.robinhood_constants as CONSTANTS
from hummingbot.connector.utilities.polled_exchange.polled_errors import PolledRefusalError
from hummingbot.core.api_throttler.async_throttler_base import AsyncThrottlerBase
from hummingbot.core.web_assistant.auth import AuthBase
from hummingbot.core.web_assistant.connections.data_types import RESTResponse
from hummingbot.core.web_assistant.rest_post_processors import RESTPostProcessorBase
from hummingbot.core.web_assistant.web_assistants_factory import WebAssistantsFactory

# From the documentation, "Error Responses".
ERROR_TYPES = ("validation_error", "client_error", "server_error")
ERROR_STATUS_TEXTS = {
    400: "Bad request",
    401: "Unauthorized",
    403: "Forbidden",
    404: "Not found",
    405: "Method not allowed",
    406: "Not acceptable",
    415: "Unsupported media type",
    422: "Unprocessable entity",
    429: "Too many requests",
    500: "Internal server error",
    503: "Service unavailable",
}


class ErrorAnswers(RESTPostProcessorBase):
    """
    Turns each answer with an HTTP status of 400 or more into a PolledRefusalError. RESTAssistant would otherwise raise an error
    with the URL and the whole answer in its text.

    The code of the error is the documented type, and empty if the answer does not have the documented form. So an error
    without a code comes from something that does not talk as the documentation says, and refuses nothing.
    """

    async def post_process(self, response: RESTResponse) -> RESTResponse:
        if response.status < 400:
            return response
        code = await self._documented_type(response)
        raise PolledRefusalError(
            response.status, code, ERROR_STATUS_TEXTS.get(response.status, "The documentation does not name this status"))

    @staticmethod
    async def _documented_type(response: RESTResponse) -> str:
        try:
            answer = json.loads(await response.text())
        except (aiohttp.ClientError, OSError, ValueError):
            return ""  # the status is known all the same
        if not isinstance(answer, dict) or not isinstance(answer.get("errors"), list):
            return ""
        return answer["type"] if answer.get("type") in ERROR_TYPES else ""


def public_rest_url(path_url: str, domain: Optional[str] = None) -> str:
    """
    :param path_url: a path of robinhood_constants, with its query if it has one
    :param domain: not used, there is one address only
    """
    return CONSTANTS.REST_URL + path_url


def private_rest_url(path_url: str, domain: Optional[str] = None) -> str:
    return public_rest_url(path_url, domain)


def build_api_factory(throttler: AsyncThrottlerBase, auth: AuthBase) -> WebAssistantsFactory:
    """
    Robinhood has no request for its time, so requests are signed with the clock of this computer.

    :param throttler: the one of the connector, so that all its requests count together
    """
    return WebAssistantsFactory(throttler=throttler, auth=auth, rest_post_processors=[ErrorAnswers()])
