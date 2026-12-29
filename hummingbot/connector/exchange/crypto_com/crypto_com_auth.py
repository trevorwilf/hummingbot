import hashlib
import hmac
import itertools
import json
import time
from contextvars import ContextVar
from decimal import Decimal
from typing import Any, Dict, Optional, Tuple

from hummingbot.connector.exchange.crypto_com import crypto_com_constants as CONSTANTS
from hummingbot.connector.utilities.polled_exchange.polled_errors import PolledAuthError
from hummingbot.core.web_assistant.auth import AuthBase
from hummingbot.core.web_assistant.connections.data_types import RESTRequest, WSRequest

# RESTAssistant signs and checks the answer in the same task. Concurrent requests share the signer, so only that
# task keeps the id and method it signed. Nothing else of the envelope is needed to check the answer.
SIGNED_REQUEST: ContextVar[Optional[Tuple[str, str]]] = ContextVar("crypto_com_signed_request", default=None)


class CryptoComAuth(AuthBase):
    """
    Puts the parameters of a private method into the signed envelope of docs/crypto_com/common_reference.md. Public methods
    have no envelope and do not come here.

    It can be built without keys, as the bot does to look at a connector. Then it signs nothing.
    """

    def __init__(self, api_key: str, secret_key: str):
        self._api_key = api_key
        self._secret_key = secret_key
        self._request_ids = itertools.count(1)

    async def rest_authenticate(self, request: RESTRequest) -> RESTRequest:
        root = f"{CONSTANTS.REST_URL}/"
        if not request.url.startswith(root):
            raise PolledAuthError("The request does not go to the address of the exchange, so it gets no key and no signature.")
        # The exchange wants all numbers as texts. A number that came as one becomes a plain text here, never 1E-7.
        parameters = json.loads(
            request.data or "{}", parse_int=str, parse_float=lambda number: f"{Decimal(number):f}")
        envelope = self.signed_envelope(request.url[len(root):], parameters)
        request.data = json.dumps(envelope)
        SIGNED_REQUEST.set((envelope["id"], envelope["method"]))
        return request

    async def ws_authenticate(self, request: WSRequest) -> WSRequest:
        raise NotImplementedError("This connector only asks. It opens no WebSocket.")

    def signed_envelope(self, method: str, parameters: Dict[str, Any]) -> Dict[str, Any]:
        """
        :param method: the method of the exchange, for example private/create-order
        :param parameters: its parameters, each of them a text or a list of texts
        """
        if not self._api_key or not self._secret_key:
            raise PolledAuthError("The API key or the secret key of crypto_com is empty, so nothing can be signed.")
        request_id = str(next(self._request_ids))
        nonce = str(time.time_ns() // 1_000_000)  # the exchange refuses one that is more than 60 seconds off
        signed = f"{method}{request_id}{self._api_key}{self._signed_text(parameters)}{nonce}"
        return {
            "id": request_id,
            "method": method,
            "api_key": self._api_key,
            "params": parameters,
            "nonce": nonce,
            "sig": hmac.new(self._secret_key.encode("utf-8"), signed.encode("utf-8"), hashlib.sha256).hexdigest(),
        }

    @classmethod
    def _signed_text(cls, value: Any) -> str:
        """
        Keys in their order, each with its value behind it, and the elements of a list one after another, all without any
        sign in between. This follows the JavaScript and the Java example. The one in Python looks for keys in each element
        of a list, and fails if the element is a text.
        """
        if isinstance(value, str):
            return value
        if isinstance(value, list):
            return "".join(cls._signed_text(element) for element in value)
        if isinstance(value, dict):
            return "".join(f"{key}{cls._signed_text(value[key])}" for key in sorted(value))
        # The examples write true and false in different ways, and this connector needs neither them nor null.
        raise TypeError("A parameter is neither a text nor a list of texts, so it is not signed.")
