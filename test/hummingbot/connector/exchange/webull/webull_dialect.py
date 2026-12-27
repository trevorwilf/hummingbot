"""How Webull talks, for the stand-in exchange. It uses nothing of the connector: the paths, the words and the check of the
signature stand here once more, so that a mistake in the connector is noticed.

From the documentation (docs/webull) are the paths, the words for the states, the signature, HTTP 401 for refused credentials,
the code INVALID_TOKEN for a wrong signature, the answers "Order not present." and "Invalid account or insufficient
permissions", and that an order is looked up and cancelled by account_id and client_order_id.

Made up are the keys and the account of each test, the text of every other error, how far the clock may be off, and what a
cancel of an order that has ended is answered.

Not here yet are the other paths, among them the one that places an order, and all fields of the answers about an order but its
two ids: the pages that describe them were not part of the phase that made this file. A request for one of these paths gets
HTTP 501 with a made-up code. A test puts an order into the stand-in with place_order.
"""

import base64
import calendar
import hashlib
import hmac
import json
import secrets
import time
from test.hummingbot.connector.utilities.polled_exchange.polled_stand_in import (
    PolledStandIn,
    StandInOrder,
    StandInRequest,
)
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qsl, quote


class WebullDialect:
    ACCOUNTS_PATH = "/trading/accounts/list"
    BALANCES_PATH = "/trading/assets/balances/get"
    POSITIONS_PATH = "/trading/assets/positions/list"
    PLACE_PATH = "/trading/orders/place"
    CANCEL_PATH = "/trading/orders/cancel"
    ORDER_PATH = "/trading/orders/get"
    OPEN_ORDERS_PATH = "/trading/orders/open-orders/list"
    PAST_ORDERS_PATH = "/trading/orders/historical-orders/list"
    INSTRUMENTS_PATH = "/trading/instruments/crypto/profiles/list"
    SNAPSHOTS_PATH = "/market-data/crypto/snapshots/list"
    PATHS = (
        ACCOUNTS_PATH, BALANCES_PATH, POSITIONS_PATH, PLACE_PATH, CANCEL_PATH, ORDER_PATH, OPEN_ORDERS_PATH, PAST_ORDERS_PATH,
        INSTRUMENTS_PATH, SNAPSHOTS_PATH)

    PENDING, OPEN, PARTIALLY_FILLED = "PENDING", "SUBMITTED", "PARTIAL_FILLED"
    FILLED, CANCELED, FAILED = "FILLED", "CANCELLED", "FAILED"

    BAD_SIGNATURE = (401, "INVALID_TOKEN")
    NOT_FOUND = (417, "OPENAPI_PARAM_ERR", "Order not present.")
    NO_ACCESS = (403, "ACCOUNT_ACCESS_DENIED", "Invalid account or insufficient permissions")
    HAS_ENDED = (417, "MADE_UP_ORDER_HAS_ENDED")
    NOT_IN_THIS_DIALECT = (501, "MADE_UP_NOT_IN_THIS_DIALECT")

    SECRET_HEADERS = ("x-app-key", "x-signature", "x-access-token")
    SIGNED_HEADERS = (
        "host", "x-app-key", "x-signature-algorithm", "x-signature-nonce", "x-signature-version", "x-timestamp")
    FIXED_HEADERS = {"x-signature-algorithm": "HMAC-SHA256", "x-signature-version": "1.0", "x-version": "v3"}
    TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
    MAX_CLOCK_DIFFERENCE = 300

    def __init__(self):
        self.app_key = f"FAKE-KEY-{secrets.token_hex(8)}"
        self.app_secret = f"FAKE-SECRET-{secrets.token_hex(16)}"
        self.account_id = f"FAKE-ACCOUNT-{secrets.token_hex(4)}"
        self.access_token = ""  # a test that sets it has two-factor authentication: each request needs the token then

    def is_signed(self, request: StandInRequest) -> bool:
        """
        A nonce that comes twice is not refused here: nobody knows what Webull says to that. A test that needs to know whether a
        request was repeated looks at the requests that came.
        """
        headers = request.headers
        if "x-app-secret" in headers or any(self.app_secret in value for value in headers.values()):
            return False
        if self.access_token and headers.get("x-access-token") != self.access_token:
            return False
        if request.method == "POST" and headers.get_content_type() != "application/json":
            return False
        return (
            headers.get("x-app-key") == self.app_key
            and all(headers.get(name) == value for name, value in self.FIXED_HEADERS.items())
            and bool(headers.get("x-signature-nonce"))
            and self._is_recent(headers.get("x-timestamp", ""))
            and headers.get("x-signature") == self.expected_signature(request)
        )

    def expected_signature(self, request: StandInRequest) -> str:
        """
        Over the bytes that came. Written from docs/webull/authentication_signature.md, not from the signer. The guide does not
        say how a header and a parameter of the query with the same name are joined. The connector sends no such request.
        """
        fields = [(name, request.headers.get(name, "")) for name in self.SIGNED_HEADERS]
        fields += parse_qsl(request.query, keep_blank_values=True)
        merged = [
            name + "=" + "&".join(value for other, value in fields if other == name) for name in sorted(dict(fields))]
        text = request.path + "&" + "&".join(merged)
        if request.body:
            text += "&" + hashlib.sha256(request.body).hexdigest().upper()
        key = (self.app_secret + "&").encode("utf-8")
        return base64.b64encode(hmac.digest(key, quote(text, safe="").encode("ascii"), "sha256")).decode("ascii")

    def refusal(self, status: int, code: str, message: Optional[str] = None) -> Tuple[int, Dict[str, str]]:
        """Without a documented message the text is made up, and has what no log line may contain."""
        return status, {
            "error_code": code, "message": message or f"key {self.app_key} of account {self.account_id} is refused"}

    @staticmethod
    def truncated(answer: Any) -> Any:
        raise NotImplementedError("The lists of Webull are not in this dialect yet.")

    def secrets(self) -> List[str]:
        return [self.app_key, self.app_secret, self.account_id, self.access_token]

    def answer(self, stand_in: PolledStandIn, request: StandInRequest) -> Tuple[int, Any]:
        route = (request.method, request.path)
        if route == ("GET", self.ORDER_PATH):
            sent = request.parameters
        elif route == ("POST", self.CANCEL_PATH):
            sent = json.loads(request.body)
        else:
            return self.refusal(*self.NOT_IN_THIS_DIALECT)
        if sent.get("account_id") != self.account_id:
            return self.refusal(*self.NO_ACCESS)
        # By the id of the client only: with the order_id of the exchange the answer is "Order not present." too.
        order = stand_in.orders.get(sent.get("client_order_id"))
        if request.path == self.ORDER_PATH:
            if order is None or stand_in.is_hidden(order):
                return self.refusal(*self.NOT_FOUND)
            return 200, self._order_row(order)
        if order is None:
            return self.refusal(*self.NOT_FOUND)
        if order.is_ended:
            return self.refusal(*self.HAS_ENDED)
        stand_in.end_order(order.client_order_id, self.CANCELED)
        return 200, self._order_row(order)

    def _is_recent(self, text: str) -> bool:
        try:
            sent_at = time.strptime(text, self.TIME_FORMAT)
        except ValueError:
            return False
        # strptime also takes numbers without their leading zero.
        is_in_the_form = time.strftime(self.TIME_FORMAT, sent_at) == text
        return is_in_the_form and abs(calendar.timegm(sent_at) - time.time()) <= self.MAX_CLOCK_DIFFERENCE

    @staticmethod
    def _order_row(order: StandInOrder) -> Dict[str, str]:
        return {"client_order_id": order.client_order_id, "order_id": order.exchange_order_id}
