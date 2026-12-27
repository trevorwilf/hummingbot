import base64
import time
from typing import Dict, Optional

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from yarl import URL

from hummingbot.connector.utilities.polled_exchange.polled_errors import PolledAuthError
from hummingbot.core.web_assistant.auth import AuthBase
from hummingbot.core.web_assistant.connections.data_types import RESTRequest, WSRequest


class RobinhoodAuth(AuthBase):
    """
    Signs each request with Ed25519, as the sample program of the documentation does (docs/robinhood/api_docs_page.txt).

    It can be built without keys, or with a private key that cannot be read. Only signing fails then, so the connector can be
    created and says that it is not ready.
    """

    def __init__(self, api_key: str, private_key: str):
        """
        :param api_key: the setting robinhood_api_key
        :param private_key: the setting robinhood_private_key, the base64 text of 32 bytes. It is read here and not kept.
        """
        self._api_key = api_key.strip()
        self._private_key = self._read_private_key(private_key)
        problems = []
        if not self._api_key:
            problems.append("the setting robinhood_api_key is empty")
        if not private_key.strip():
            problems.append("the setting robinhood_private_key is empty")
        elif self._private_key is None:
            problems.append("the setting robinhood_private_key is not the base64 text of 32 bytes")
        self._problems = " and ".join(problems)

    async def rest_authenticate(self, request: RESTRequest) -> RESTRequest:
        if self._problems:
            raise PolledAuthError(f"No request to Robinhood can be signed: {self._problems}.")
        if request.params:
            raise ValueError("The query has to stand in the URL. What stands in params would be sent without being signed.")
        # Not the text of the URL, but what aiohttp makes of it and sends. It can write a character in another way.
        path = URL(request.url).raw_path_qs
        request.headers = {
            **(request.headers or {}), **self._signed_headers(path, request.method.value, request.data or "")}
        return request

    async def ws_authenticate(self, request: WSRequest) -> WSRequest:
        raise NotImplementedError("Robinhood is only asked. There is no stream.")

    def _signed_headers(self, path: str, method: str, body: str) -> Dict[str, str]:
        """
        :param path: the path with its query
        :param body: the very text that is sent, empty for a request without a body
        """
        timestamp = str(int(time.time()))  # Robinhood takes it for 30 seconds
        signature = self._private_key.sign(f"{self._api_key}{timestamp}{path}{method}{body}".encode("utf-8"))
        return {
            "x-api-key": self._api_key,
            "x-signature": base64.b64encode(signature).decode("ascii"),
            "x-timestamp": timestamp,
        }

    @staticmethod
    def _read_private_key(text: str) -> Optional[Ed25519PrivateKey]:
        try:
            return Ed25519PrivateKey.from_private_bytes(base64.b64decode(text.strip(), validate=True))
        except ValueError:
            return None  # the error is dropped here, so that no later one can refer to it
