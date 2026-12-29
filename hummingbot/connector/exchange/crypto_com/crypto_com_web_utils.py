import json
import re
from decimal import Decimal, InvalidOperation
from typing import Any, Optional, Tuple

from hummingbot.connector.exchange.crypto_com import crypto_com_constants as CONSTANTS
from hummingbot.connector.exchange.crypto_com.crypto_com_auth import SIGNED_REQUEST
from hummingbot.connector.utilities.polled_exchange.polled_errors import PolledAnswerIncompleteError, PolledRefusalError
from hummingbot.core.web_assistant.connections.data_types import RESTMethod, RESTRequest, RESTResponse
from hummingbot.core.web_assistant.rest_post_processors import RESTPostProcessorBase
from hummingbot.core.web_assistant.rest_pre_processors import RESTPreProcessorBase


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


def check_answer(status: int, answer: Any, is_signed: bool = True, request: Optional[Tuple[str, str]] = None):
    """
    Returns if the answer says success, and raises otherwise. The error has nothing of the answer but its code: the message can
    say anything, and the field `original` repeats the request with key and signature.

    By some codes the exchange says that it does not have an order: the one for not found, and those that refuse a placing.
    They can end an order. The documentation has a result only next to the code for success, so nothing is concluded from one of
    these codes that comes with a result. A field that is missing or null says nothing.
    They can do that only with the HTTP status that the documentation has for them. With any other one the status keeps its own
    meaning, whatever comes with it: HTTP 401 stops all new orders, also if the code next to it is the one for success.

    :param status: the HTTP status. It is 200 for some errors, too
    :param answer: the answer as it was parsed, None if it cannot be parsed, or if nobody has read it
    :param is_signed: whether the request had a key and a signature. Only then does HTTP 403 mean by itself what HTTP 401 does,
        and only then can the error say that the key is refused
    :param request: the id and method signed for this request. The id goes out as text and can come back as a whole number.
    """
    code, is_http_error = read_code(answer), status >= 400
    is_refused_by_status = is_signed and status in CONSTANTS.AUTH_REFUSAL_STATUSES
    # Even an unreadable code can come in an answer to another request. Keep the status-only handling of a broken
    # response with no envelope, and of HTTP 401 and 403, whose bodies are never read for a signed request.
    has_identity = isinstance(answer, dict) and ("id" in answer or "method" in answer)
    if is_signed and not is_refused_by_status and (code or has_identity):
        if (request is None or type(answer.get("id")) not in (int, str)
                or str(answer["id"]) != request[0] or answer.get("method") != request[1]):
            del answer, code
            raise PolledAnswerIncompleteError("The id or method of the answer does not match the signed request.")
    can_end_an_order = (status == 200 and code == CONSTANTS.CRYPTO_COM_NOT_FOUND_CODE) or (
        status == 400 and code in CONSTANTS.CRYPTO_COM_PLACE_REFUSAL_CODES)
    is_contradiction = can_end_an_order and answer.get("result") is not None
    del answer  # the traceback of an error leads to what this function still holds
    if is_contradiction:
        raise PolledAnswerIncompleteError(
            f"The exchange answered with HTTP {status} and code {code}, and with a result, which does not go with this code.")
    if code == CONSTANTS.SUCCESS_CODE and status != 401 and not is_refused_by_status:
        if is_http_error:
            raise PolledAnswerIncompleteError(f"The exchange answered with HTTP {status} and with the code for success.")
        return
    if not code and not is_http_error:
        raise PolledAnswerIncompleteError("The answer of the exchange has no code that can be read.")
    unnamed = "The exchange answered with an error that has no name here."
    if is_refused_by_status:
        unnamed = "The exchange refuses the key, the signature, the internet address or the kind of user."
    raise PolledRefusalError(status, code, CONSTANTS.CODE_NAMES.get(code, unnamed))


class CryptoComResponse(RESTResponse):
    """Its fractions are Decimals, made of the text that came. A float in between can be more than what the exchange said."""

    async def json(self) -> Any:
        return json.loads(await self.text(), parse_float=Decimal)


class CryptoComContentType(RESTPreProcessorBase):
    """The exchange wants JSON as the type of every request. RESTAssistant gives a GET, so each public method, another one."""

    async def pre_process(self, request: RESTRequest) -> RESTRequest:
        SIGNED_REQUEST.set(None)  # a previous connection error can have left the task without an answer to check
        request.headers = {**(request.headers or {}), "Content-Type": "application/json"}
        return request


class CryptoComAnswerCheck(RESTPostProcessorBase):
    """
    Looks at each answer before anybody else does. RESTAssistant would put the whole text of an answer with an HTTP status of
    400 or more into its error, and would take an error with HTTP 200 for a success. The shared base makes the connections, so
    this is also where an answer becomes one that is read with Decimals.

    With HTTP 401 and 403 for a signed request the status says it all, and it is here as soon as the headers are. The body can
    break off, come late or never come, so nobody waits for it. The price for that is that the error does not have the code of
    the exchange. The answer to a public method is read as with any other status: its code says what is wrong.
    """

    async def post_process(self, response: RESTResponse) -> RESTResponse:
        checked, answer = CryptoComResponse(response._aiohttp_response), None
        is_signed = checked.method is RESTMethod.POST  # that is how each private method is asked, and no public one
        request = SIGNED_REQUEST.get() if is_signed else None
        if is_signed:
            SIGNED_REQUEST.set(None)
        if is_signed and checked.status in CONSTANTS.AUTH_REFUSAL_STATUSES:
            checked._aiohttp_response.close()  # with the rest of the answer
        else:
            try:
                answer = await checked.json()  # the text stays in the response, so it can be read again
            except (InvalidOperation, LookupError, ValueError):  # the first one: a number that is too large for a Decimal
                pass
        # Not in the except clause: the error for a text that cannot be parsed has the whole text, and would be kept.
        try:
            check_answer(checked.status, answer, is_signed, request)
        except (PolledAnswerIncompleteError, PolledRefusalError):
            # The traceback of the error leads to this function and to the ones that wait for it. All of them have the response,
            # and that has the text with the field `original`. So the response loses it here.
            answer = checked._aiohttp_response = response._aiohttp_response = None
            raise
        return checked
