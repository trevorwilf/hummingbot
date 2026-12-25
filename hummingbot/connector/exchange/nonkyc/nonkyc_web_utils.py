import asyncio
import json
import logging
import math
import time
from email.utils import parsedate_to_datetime
from typing import Any, Callable, Mapping, Optional

import hummingbot.connector.exchange.nonkyc.nonkyc_constants as CONSTANTS
from hummingbot.connector.time_synchronizer import TimeSynchronizer
from hummingbot.connector.utils import TimeSynchronizerRESTPreProcessor
from hummingbot.core.api_throttler.async_throttler import AsyncThrottler
from hummingbot.core.web_assistant.auth import AuthBase
from hummingbot.core.web_assistant.connections.data_types import RESTMethod, RESTRequest, RESTResponse
from hummingbot.core.web_assistant.rest_post_processors import RESTPostProcessorBase
from hummingbot.core.web_assistant.rest_pre_processors import RESTPreProcessorBase
from hummingbot.core.web_assistant.web_assistants_factory import WebAssistantsFactory


def read_error_code(answer: Any) -> Optional[str]:
    """
    Returns the code of the error that the exchange has answered with, None if there is none that can be read.

    :param answer: the answer, its text, or the error that RESTAssistant raises for an HTTP status of 400 or more
    """
    if isinstance(answer, Exception):
        answer = str(answer).partition(" Error: ")[2]
    if isinstance(answer, str):
        try:
            answer = json.loads(answer)
        except ValueError:
            return None
    error = answer.get("error", answer) if isinstance(answer, dict) else None
    code = error.get("code") if isinstance(error, dict) else None
    return str(code) if isinstance(code, (int, str)) and not isinstance(code, bool) else None


def read_retry_after(headers: Optional[Mapping[str, str]]) -> float:
    """Returns the seconds that the header `Retry-After` asks to wait, zero if it is missing or cannot be read. It is a
    number of seconds or a date."""
    value = (headers or {}).get("Retry-After")
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        try:
            seconds = parsedate_to_datetime(value).timestamp() - time.time()
        except (AttributeError, IndexError, OverflowError, TypeError, ValueError):
            return 0.0
    return max(seconds, 0.0) if math.isfinite(seconds) else 0.0


class RequestNotSentError(IOError):
    """A request that was held back here, so the exchange has never seen it."""


class RequestGate(RESTPreProcessorBase, RESTPostProcessorBase):
    """
    Holds requests back while the exchange asks for a pause (upgrade/NONKYC_CONTRACT.md, "Limits"). It sees every request
    before it is sent, and every answer.

    After HTTP 429 with `Retry-After` the requests wait that long.

    After code 1034, on REST or at the login, the API key is blocked. For five minutes nothing is sent but cancellations,
    and one request per minute for the status of an order. Other requests that need the key fail as not sent, public ones
    wait until the five minutes are over.

    Three requests never wait, they fail as not sent. The price of a creation would be old after the wait. The offset of
    the clock is measured by how long the request for the time takes. The network check must have an answer soon.

    A creation has waited for the rate limit when it comes here. If the connector has stopped the creation of orders in
    that time, it fails as not sent, too.
    """

    _NEVER_SENT_LATE = (CONSTANTS.CREATE_ORDER_PATH_URL, CONSTANTS.SERVER_TIME_PATH_URL, CONSTANTS.PING_PATH_URL)

    def __init__(self, clock: Callable[[], float] = time.monotonic,
                 is_creation_stopped: Callable[[], bool] = lambda: False):
        """
        :param is_creation_stopped: says whether the connector allows no new order at this moment
        """
        self._clock = clock
        self._is_creation_stopped = is_creation_stopped
        self._paused_until = 0.0
        self._key_blocked_until = 0.0
        self._next_status_request = 0.0

    @property
    def _seconds_paused(self) -> float:
        return self._paused_until - self._clock()

    @property
    def seconds_key_blocked(self) -> float:
        return max(self._key_blocked_until - self._clock(), 0.0)

    @property
    def is_key_blocked(self) -> bool:
        return self.seconds_key_blocked > 0

    @property
    def is_closed(self) -> bool:
        """True while the exchange asks for a pause of either kind."""
        return self._seconds_paused > 0 or self.is_key_blocked

    @property
    def may_ask_for_an_order(self) -> bool:
        return not self.is_key_blocked or self._clock() >= self._next_status_request

    def block_key(self):
        """To be called when the exchange has answered with code 1034."""
        if not self.is_key_blocked:
            self._next_status_request = self._clock() + CONSTANTS.KEY_BLOCKED_STATUS_INTERVAL
        self._key_blocked_until = self._clock() + CONSTANTS.KEY_BLOCKED_PAUSE
        logging.getLogger(__name__).error(
            f"NonKYC has blocked the API key for a while (code {CONSTANTS.KEY_BLOCKED_ERROR_CODE}). For "
            f"{CONSTANTS.KEY_BLOCKED_PAUSE} seconds only cancellations are sent, and one request per minute for the "
            f"status of an order.")

    async def pre_process(self, request: RESTRequest) -> RESTRequest:
        while (seconds := self._seconds_to_wait(request)) > 0:
            if request.throttler_limit_id in self._NEVER_SENT_LATE:
                reason = "HTTP 429" if self._seconds_paused > 0 else f"code {CONSTANTS.KEY_BLOCKED_ERROR_CODE}"
                raise RequestNotSentError(
                    f"{request.throttler_limit_id} was not requested: the exchange has asked for a pause ({reason}).")
            await asyncio.sleep(seconds)
        if request.is_auth_required and self.is_key_blocked and not self._is_sent_with_a_blocked_key(request):
            raise RequestNotSentError(
                f"{request.throttler_limit_id} was not requested: the exchange has blocked the API key for a while "
                f"(code {CONSTANTS.KEY_BLOCKED_ERROR_CODE}).")
        if request.throttler_limit_id == CONSTANTS.CREATE_ORDER_PATH_URL and self._is_creation_stopped():
            raise RequestNotSentError(
                f"{request.throttler_limit_id} was not requested: the creation of orders was stopped while it waited, "
                f"until the balances and the orders of the account are known again.")
        return request

    def _seconds_to_wait(self, request: RESTRequest) -> float:
        # A request that needs the blocked key does not wait for its end, see pre_process.
        return max(self._seconds_paused, 0.0 if request.is_auth_required else self.seconds_key_blocked)

    def _is_sent_with_a_blocked_key(self, request: RESTRequest) -> bool:
        if request.throttler_limit_id == CONSTANTS.ORDER_WITH_TRADES_PATH_URL and self.may_ask_for_an_order:
            self._next_status_request = self._clock() + CONSTANTS.KEY_BLOCKED_STATUS_INTERVAL
            return True
        return request.throttler_limit_id in (CONSTANTS.CANCEL_ORDER_PATH_URL, CONSTANTS.CANCEL_ALL_ORDERS_PATH_URL)

    async def post_process(self, response: RESTResponse) -> RESTResponse:
        if response.status == 429:
            seconds = read_retry_after(response.headers)
            if seconds > 0:
                self._paused_until = max(self._paused_until, self._clock() + seconds)
                logging.getLogger(__name__).warning(
                    f"NonKYC has received too many requests (HTTP 429). The next ones wait for {seconds:.0f} seconds.")
        try:
            text = await response.text()  # it stays in the response, whoever has sent the request can still read it
        except Exception as read_error:
            if response.status < 400:
                raise
            # The status is known all the same, and HTTP 401 is a refusal without any text.
            raise self._error_of_answer(
                response, f"the text cannot be read ({type(read_error).__name__})") from read_error
        may_have_code = response.status >= 400 or CONSTANTS.KEY_BLOCKED_ERROR_CODE in text
        error_code = read_error_code(text) if may_have_code else None
        if error_code == CONSTANTS.KEY_BLOCKED_ERROR_CODE:
            self.block_key()
        if response.status >= 400 and error_code is not None and "<html" in text:
            raise self._error_of_answer(response, text)  # RESTAssistant leaves such a text out, and the code with it
        return response

    @staticmethod
    def _error_of_answer(response: RESTResponse, text: str) -> IOError:
        """The error that RESTAssistant raises for an HTTP status of 400 or more."""
        return IOError(f"Error executing request {response.method.name} {response.url}. HTTP status is "
                       f"{response.status}. Error: {text}")


def public_rest_url(path_url: str, domain: str = CONSTANTS.DEFAULT_DOMAIN) -> str:
    """
    Creates a full URL for provided public REST endpoint
    :param path_url: a public REST endpoint
    :param domain: the Nonkyc domain to connect to 
    :return: the full URL to the endpoint
    """
    return CONSTANTS.REST_URL + CONSTANTS.API_VERSION + path_url


def private_rest_url(path_url: str, domain: str = CONSTANTS.DEFAULT_DOMAIN) -> str:
    """
    Creates a full URL for provided private REST endpoint
    :param path_url: a private REST endpoint
    :param domain: the Nonkyc domain to connect to 
    :return: the full URL to the endpoint
    """
    return CONSTANTS.REST_URL + CONSTANTS.API_VERSION + path_url


def build_api_factory(
        throttler: Optional[AsyncThrottler] = None,
        time_synchronizer: Optional[TimeSynchronizer] = None,
        domain: str = CONSTANTS.DEFAULT_DOMAIN,
        time_provider: Optional[Callable] = None,
        auth: Optional[AuthBase] = None,
        request_gate: Optional[RequestGate] = None, ) -> WebAssistantsFactory:
    throttler = throttler or create_throttler()
    request_gate = request_gate or RequestGate()
    time_synchronizer = time_synchronizer or TimeSynchronizer()
    time_provider = time_provider or (lambda: get_current_server_time(
        throttler=throttler,
        domain=domain,
        request_gate=request_gate,
    ))
    api_factory = WebAssistantsFactory(
        throttler=throttler,
        auth=auth,
        rest_pre_processors=[
            TimeSynchronizerRESTPreProcessor(synchronizer=time_synchronizer, time_provider=time_provider),
            request_gate,  # the last one: the request is signed after it has waited
        ],
        rest_post_processors=[request_gate])
    return api_factory


def build_api_factory_without_time_synchronizer_pre_processor(
        throttler: AsyncThrottler, request_gate: Optional[RequestGate] = None) -> WebAssistantsFactory:
    gates = [] if request_gate is None else [request_gate]
    api_factory = WebAssistantsFactory(throttler=throttler, rest_pre_processors=gates, rest_post_processors=gates)
    return api_factory


def create_throttler() -> AsyncThrottler:
    return AsyncThrottler(CONSTANTS.RATE_LIMITS)


async def get_current_server_time(
        throttler: Optional[AsyncThrottler] = None,
        domain: str = CONSTANTS.DEFAULT_DOMAIN,
        request_gate: Optional[RequestGate] = None,
) -> float:
    throttler = throttler or create_throttler()
    api_factory = build_api_factory_without_time_synchronizer_pre_processor(
        throttler=throttler, request_gate=request_gate)
    rest_assistant = await api_factory.get_rest_assistant()
    response = await rest_assistant.execute_request(
        url=public_rest_url(path_url=CONSTANTS.SERVER_TIME_PATH_URL),
        method=RESTMethod.GET,
        throttler_limit_id=CONSTANTS.SERVER_TIME_PATH_URL,
    )
    # Return milliseconds directly -- DO NOT divide by 1000.
    # TimeSynchronizer expects milliseconds from the time provider.
    return float(response["serverTime"])
