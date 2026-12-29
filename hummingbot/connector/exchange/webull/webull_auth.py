import base64
import hashlib
import hmac
import json
import time
from typing import Dict, List, Optional, Set, Tuple
from urllib.parse import parse_qsl, quote, urlencode, urlsplit
from uuid import uuid4

from hummingbot.connector.utilities.polled_exchange.polled_errors import PolledAuthError
from hummingbot.core.web_assistant.auth import AuthBase
from hummingbot.core.web_assistant.connections.data_types import RESTRequest, WSRequest


class WebullAuth(AuthBase):
    """
    Signs each request as docs/webull/authentication_signature.md describes, with HMAC-SHA256 and the headers of that guide only.
    The header tables of the reference pages differ from it and are not used: they list the app secret as a header. The secret
    is the key of the signature and is never sent.
    """

    def __init__(self, app_key: str, app_secret: str, access_token: Optional[str] = None):
        """
        :param app_key: the setting webull_app_key. Without it nothing can be signed, but the object can be built
        :param app_secret: the setting webull_app_secret, the same holds for it
        :param access_token: the setting webull_access_token, empty unless the owner uses two-factor authentication
        """
        self._app_key = app_key
        self._app_secret = app_secret
        self._access_token = access_token
        self._account_ids: Set[str] = set()  # the ones that a request was about, for has_secret

    async def rest_authenticate(self, request: RESTRequest) -> RESTRequest:
        for setting, value in (("webull_app_key", self._app_key), ("webull_app_secret", self._app_secret)):
            if not value:
                raise PolledAuthError(f"The setting {setting} is empty. Without it no request can be signed.")

        if request.params:
            # The query is signed, so it is written here and not by aiohttp.
            request.url += ("&" if "?" in request.url else "?") + urlencode(request.params)
            request.params = None
        body = None
        if request.data:
            # The exchange checks the signature over the bytes that it gets. So the text without spaces is the one that is sent.
            body = json.loads(request.data)
            request.data = json.dumps(body, separators=(",", ":"))

        url = urlsplit(request.url)
        headers = {
            "x-app-key": self._app_key,
            "x-timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time())),
            "x-signature-version": "1.0",
            "x-signature-algorithm": "HMAC-SHA256",
            "x-signature-nonce": uuid4().hex,
        }
        # aiohttp writes the header Host, from the same URL.
        host = url.hostname if url.port in (None, 443) else f"{url.hostname}:{url.port}"
        query = parse_qsl(url.query, keep_blank_values=True)
        # Known before the answer comes, which can name it.
        account_ids = [value for name, value in query if name == "account_id"]
        if isinstance(body, dict):
            account_ids.append(body.get("account_id"))
        self._account_ids.update(str(account_id) for account_id in account_ids if account_id)
        signed_headers = {**headers, "host": host}
        if any(name in signed_headers for name, _ in query):
            # The guide does not say in which order the two values are signed.
            raise ValueError("A parameter of the query has the name of a signed header.")
        headers["x-signature"] = self._signature(url.path, [*query, *signed_headers.items()], request.data)
        # These two are not signed.
        headers["x-version"] = "v3"
        if self._access_token:
            headers["x-access-token"] = self._access_token
        # Of the headers that the request already had only this one is sent: no secret, no old token and no other host.
        content_type = {name: value for name, value in (request.headers or {}).items() if name.lower() == "content-type"}
        request.headers = {**content_type, **headers}
        return request

    def has_secret(self, text: str) -> bool:
        """
        Whether the key, the secret, the token or the account of any request that was signed here is in the text, in small or in
        capital letters.
        """
        values = (self._app_key, self._app_secret, self._access_token, *self._account_ids)
        return any(value and value.upper() in text.upper() for value in values)

    async def ws_authenticate(self, request: WSRequest) -> WSRequest:
        raise NotImplementedError("Webull is only asked. The connector opens no stream.")

    def _signature(self, path: str, parameters: List[Tuple[str, str]], body: Optional[str]) -> str:
        """
        :param parameters: names and values of the query and of the signed headers, not encoded
        :param body: the text that is sent
        """
        values: Dict[str, str] = {}
        for name, value in parameters:
            # A name that comes more than once is one entry with all its values.
            values[name] = f"{values[name]}&{value}" if name in values else value
        parts = [path, *(f"{name}={values[name]}" for name in sorted(values))]
        if body:
            parts.append(hashlib.sha256(body.encode("utf-8")).hexdigest().upper())
        encoded = quote("&".join(parts), safe="")
        digest = hmac.new(f"{self._app_secret}&".encode("utf-8"), encoded.encode("utf-8"), hashlib.sha256).digest()
        return base64.b64encode(digest).decode("ascii")
