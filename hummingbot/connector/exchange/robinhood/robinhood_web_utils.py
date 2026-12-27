import json
import re
from decimal import Decimal
from typing import Any, Dict, List, Optional, Tuple

import aiohttp

import hummingbot.connector.exchange.robinhood.robinhood_constants as CONSTANTS
from hummingbot.connector.utilities.polled_exchange.polled_errors import PolledAnswerIncompleteError, PolledRefusalError
from hummingbot.core.api_throttler.async_throttler_base import AsyncThrottlerBase
from hummingbot.core.web_assistant.auth import AuthBase
from hummingbot.core.web_assistant.connections.connections_factory import ConnectionsFactory
from hummingbot.core.web_assistant.connections.data_types import RESTRequest, RESTResponse
from hummingbot.core.web_assistant.connections.rest_connection import RESTConnection
from hummingbot.core.web_assistant.rest_post_processors import RESTPostProcessorBase
from hummingbot.core.web_assistant.rest_pre_processors import RESTPreProcessorBase
from hummingbot.core.web_assistant.web_assistants_factory import WebAssistantsFactory

# From the documentation, "Error Responses". Its table gives client_error to 4XX without 400, but the definition of the
# requests shows it for 400 too.
ERROR_TYPE_STATUSES = {
    "validation_error": range(400, 401),
    "client_error": range(400, 500),
    "server_error": range(500, 600),
}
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


class RobinhoodClientOrderIdError(PolledRefusalError):
    """
    A documented error that names client_order_id, as its field or in its text. An order with this id can exist already, so
    this never proves that an order was not placed: its outcome stays unknown, and the order is looked up.
    """


class RobinhoodResponse(RESTResponse):
    async def json(self) -> Any:
        """The numbers are Decimal, with each digit that came. A float would drop some of a long amount."""
        try:
            return json.loads(await self.text(), parse_float=Decimal)
        except ValueError:
            pass  # that error has the whole answer, so it must not become the context of the next one
        raise PolledAnswerIncompleteError("The answer of Robinhood cannot be read.")


class RobinhoodConnection(RESTConnection):
    async def call(self, request: RESTRequest) -> RobinhoodResponse:
        """
        Sends the request once. aiohttp would follow a redirect by itself, and send an order a second time with that. The
        documentation names no redirect.
        """
        return RobinhoodResponse(await self._client_session.request(
            method=request.method.value,
            url=request.url,
            params=request.params,
            data=request.data,
            headers=request.headers,
            allow_redirects=False,
        ))


class RobinhoodConnectionsFactory(ConnectionsFactory):
    _instance = None  # the class above keeps its only instance under this name, and would give out that one here

    async def get_rest_connection(self) -> RobinhoodConnection:
        return RobinhoodConnection(aiohttp_client_session=await self._get_shared_client())


class SignedRequests(RESTPreProcessorBase):
    """Robinhood wants a signature for each request, also for prices. So none leaves without one, whatever the caller says."""

    async def pre_process(self, request: RESTRequest) -> RESTRequest:
        request.is_auth_required = True
        return request


class ErrorAnswers(RESTPostProcessorBase):
    """
    Turns each answer that is no success into a PolledRefusalError. RESTAssistant would otherwise raise an error with the URL
    and the whole answer in its text, and take a redirect for a success.

    The code of the error is the documented type, and empty if the answer does not have the documented form. So an error
    without a code comes from something that does not talk as the documentation says, and refuses nothing.
    """

    async def post_process(self, response: RESTResponse) -> RESTResponse:
        if 200 <= response.status < 300:
            return response
        code, items = await self._documented_error(response)
        message = ERROR_STATUS_TEXTS.get(response.status, "The documentation does not name this status")
        if any(self._names_client_order_id(item) for item in items):
            raise RobinhoodClientOrderIdError(response.status, code, f"{message}, the answer names client_order_id")
        raise PolledRefusalError(response.status, code, message)

    @classmethod
    async def _documented_error(cls, response: RESTResponse) -> Tuple[str, List[Dict[str, Any]]]:
        """The type of the error and its items. Without the documented form there is no type and no item."""
        try:
            answer = json.loads(await response.text())
        except (aiohttp.ClientError, OSError, ValueError):
            return "", []  # the status is known all the same
        if not isinstance(answer, dict):
            return "", []
        code, errors = answer.get("type"), answer.get("errors")
        if not isinstance(code, str) or response.status not in ERROR_TYPE_STATUSES.get(code, ()):
            return "", []
        if not isinstance(errors, list) or not errors or not all(cls._is_documented_item(code, item) for item in errors):
            return "", []
        return code, errors

    @staticmethod
    def _names_client_order_id(item: Dict[str, Any]) -> bool:
        """
        In the field, or only in the text: a client_error has no field, and an error about several fields together is one of
        non_field_errors. The text is looked at here and goes nowhere.
        """
        said = f"{item['attr'] or ''} {item['detail']}"
        return re.search(r"client[\W_]*order[\W_]*id", said, re.IGNORECASE) is not None

    @staticmethod
    def _is_documented_item(code: str, item: Any) -> bool:
        """
        Both fields have to be there. The detail is a text. The attr of a validation_error names a field or is
        non_field_errors, and that of each other type is null. An empty text says nothing: nobody could tell then whether the
        error is about the client order id.
        """
        if not isinstance(item, dict) or not {"detail", "attr"} <= set(item):
            return False
        detail, attr = item["detail"], item["attr"]
        if not isinstance(detail, str) or not detail.strip():
            return False
        if code == "validation_error":
            return isinstance(attr, str) and bool(attr.strip())
        return attr is None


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
    return WebAssistantsFactory(
        throttler=throttler,
        auth=auth,
        rest_pre_processors=[SignedRequests()],
        rest_post_processors=[ErrorAnswers()],
        connections_factory=RobinhoodConnectionsFactory(),
    )
