"""What is signed, with which key and at which time. The stand-in checks it with its own code and the public key."""

import base64
import copy
import json
import logging
import math
import time
import traceback
from test.hummingbot.connector.exchange.robinhood.robinhood_dialect import RobinhoodDialect, RobinhoodTestCase
from test.hummingbot.connector.utilities.polled_exchange.polled_stand_in import StandInRequest
from types import SimpleNamespace
from unittest.mock import Mock

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from hummingbot.connector.exchange.robinhood import robinhood_auth, robinhood_constants as CONSTANTS, robinhood_web_utils
from hummingbot.connector.exchange.robinhood.robinhood_auth import RobinhoodAuth
from hummingbot.connector.utilities.polled_exchange.polled_errors import PolledAuthError, PolledRefusalError
from hummingbot.core.web_assistant.connections.data_types import RESTMethod, RESTRequest

# DOCUMENTATION EXAMPLE, docs/robinhood/api_docs_page.txt, "Example Signature". Robinhood prints these keys for everybody.
EXAMPLE_PRIVATE_KEY = "xQnTJVeQLmw1/Mg2YimEViSpw/SdJcgNXZ5kQkAXNPU="
EXAMPLE_PUBLIC_KEY = "jPItx4TLjcnSUnmnXQQyAKL4eJj3+oWNNMmmm2vATqk="
EXAMPLE_API_KEY = "rh-api-6148effc-c0b1-486c-8940-a1d099456be6"
EXAMPLE_PATH = "/api/v1/crypto/trading/orders/"
EXAMPLE_TIMESTAMP = 1698708981
EXAMPLE_BODY = {
    "client_order_id": "131de903-5a9c-4260-abc1-28d562a5dcf0",
    "side": "buy",
    "symbol": "BTC-USD",
    "type": "market",
    "market_order_config": {
        "asset_quantity": "0.1"
    },
}
EXAMPLE_SIGNATURE = "q/nEtxp/P2Or3hph3KejBqnw5o9qeuQ+hYRnB56FaHbjDsNUY9KhB1asMxohDnzdVFSD7StaTqjSd9U9HvaRAw=="


class _Lines(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self.lines = []

    def emit(self, record):
        self.lines.append(self.format(record))


class AuthTestCase(RobinhoodTestCase):
    def set_clock(self, now: float):
        """Only the signer has this clock. The one of the stand-in is right."""
        self.patch(robinhood_auth, "time", SimpleNamespace(time=lambda: now))

    @staticmethod
    async def error_of(request) -> Exception:
        try:
            await request
        except Exception as error:
            return error
        raise AssertionError("There was no error.")


class TestTheDocumentationExample(AuthTestCase):
    async def headers_for(self, body: str):
        self.set_clock(EXAMPLE_TIMESTAMP + 0.9)
        request = RESTRequest(method=RESTMethod.POST, url=CONSTANTS.REST_URL + EXAMPLE_PATH, data=body)
        signed = await RobinhoodAuth(EXAMPLE_API_KEY, EXAMPLE_PRIVATE_KEY).rest_authenticate(request)
        self.assertEqual(body, signed.data)
        return signed.headers

    async def test_the_documentation_example(self):
        """
        DOCUMENTATION EXAMPLE, docs/robinhood/api_docs_page.txt: the printed values give the printed signature.

        The printed signature belongs to a body in the notation of a Python dictionary, with single quotes, because the
        example puts the dictionary itself into the text that it signs. It does not belong to the JSON text that is printed
        next to it. So the body is built in that notation here. The connector signs and sends JSON text, as the sample
        program for version 2 does.
        """
        self.assertEqual(
            {"x-api-key": EXAMPLE_API_KEY, "x-timestamp": str(EXAMPLE_TIMESTAMP), "x-signature": EXAMPLE_SIGNATURE},
            await self.headers_for(str(EXAMPLE_BODY)))

    async def test_the_example_as_json_has_another_signature(self):
        """DOCUMENTATION EXAMPLE, docs/robinhood/api_docs_page.txt: the notation of the body makes the difference."""
        for body in (json.dumps(EXAMPLE_BODY), json.dumps(EXAMPLE_BODY, separators=(",", ":"))):
            self.assertNotEqual(EXAMPLE_SIGNATURE, (await self.headers_for(body))["x-signature"])

    async def test_the_check_of_the_stand_in_agrees_with_the_example(self):
        """DOCUMENTATION EXAMPLE, docs/robinhood/api_docs_page.txt: here nothing of the connector takes part."""
        self.dialect.key = EXAMPLE_API_KEY
        self.dialect.public_key = Ed25519PublicKey.from_public_bytes(base64.b64decode(EXAMPLE_PUBLIC_KEY))
        self.dialect.VALID_SECONDS = math.inf
        headers = {
            "x-api-key": EXAMPLE_API_KEY, "x-timestamp": str(EXAMPLE_TIMESTAMP), "x-signature": EXAMPLE_SIGNATURE}
        request = StandInRequest("POST", EXAMPLE_PATH, headers, str(EXAMPLE_BODY).encode("utf-8"), EXAMPLE_PATH)
        self.assertTrue(self.dialect.is_signed(request))
        self.assertFalse(self.dialect.is_signed(request._replace(body=json.dumps(EXAMPLE_BODY).encode("utf-8"))))


class TestTheWire(AuthTestCase):
    async def test_the_wire(self):
        """
        The stand-in checks the signature of the path, the query and the body with its own code, over the bytes that came: for
        a GET whose query has one key twice, and for a POST.
        """
        self.stand_in.set_quote("BTC-USD", 100, 101)
        self.stand_in.set_quote("ETH-USD", 5, 6)
        quotes_target = f"{CONSTANTS.BEST_BID_ASK_PATH_URL}?symbol=BTC-USD&symbol=ETH-USD"
        quotes = await self.ask(quotes_target)
        self.assertEqual(["BTC-USD", "ETH-USD"], [row["symbol"] for row in quotes["results"]])

        order, order_target = self.order(), f"{CONSTANTS.ORDERS_PATH_URL}?account_number={self.dialect.account}"
        await self.ask(order_target, data=order, method=RESTMethod.POST)
        self.assertEqual([order["client_order_id"]], list(self.stand_in.orders))

        asked, placed = self.stand_in.requests
        self.assertEqual(("GET", quotes_target, b""), (asked.method, asked.target, asked.body))
        self.assertEqual(("POST", order_target), (placed.method, placed.target))
        self.assertEqual(json.dumps(order).encode("utf-8"), placed.body)
        for request in (asked, placed):
            self.assertTrue(self.dialect.is_signed(request))

    async def test_a_request_with_another_part_is_refused(self):
        await self.place()
        request = self.stand_in.requests[-1]
        self.assertTrue(self.dialect.is_signed(request))
        another_time = copy.deepcopy(request.headers)
        another_time.replace_header("x-timestamp", str(int(request.headers["x-timestamp"]) - 1))
        for name, changed in (
            ("body", {"body": request.body.replace(b"0.5", b"5.0")}),
            ("no body", {"body": b""}),
            ("path", {"target": request.target.replace("/orders/", "/holdings/")}),
            ("query", {"target": request.target + "&symbol=BTC-USD"}),
            ("method", {"method": "GET"}),
            ("timestamp", {"headers": another_time}),
        ):
            with self.subTest(name):
                self.assertNotEqual(request, request._replace(**changed))
                self.assertFalse(self.dialect.is_signed(request._replace(**changed)))

    async def test_a_request_without_a_body_is_signed_without_one(self):
        order = await self.place()
        path = CONSTANTS.CANCEL_ORDER_PATH_URL.format(id=order["id"])
        answer = await self.ask(path, method=RESTMethod.POST)
        self.assertEqual("canceled", answer["state"])
        self.assertEqual(("POST", path, b""), (
            self.stand_in.requests[-1].method, self.stand_in.requests[-1].target, self.stand_in.requests[-1].body))

    async def test_a_query_that_aiohttp_writes_in_another_way_is_signed_as_it_is_sent(self):
        order = await self.place()
        written = f"{self.orders_path()}&created_at_start=2020-01-01T00%3A00%3A00Z&symbol=%42TC-USD"
        answer = await self.ask(written)
        self.assertEqual([order["id"]], [row["id"] for row in answer["results"]])
        # %42 is the letter B. If aiohttp left it, this test would show nothing.
        self.assertNotEqual(written, self.stand_in.requests[-1].target)

    async def test_a_signature_from_another_time_is_refused_and_nothing_is_carried_out(self):
        for difference, is_accepted in ((-60, False), (60, False), (-10, True), (10, True)):
            with self.subTest(difference):
                self.set_clock(time.time() + difference)
                order = self.order()
                request = self.ask(self.orders_path(), data=order, method=RESTMethod.POST)
                if is_accepted:
                    await request
                else:
                    error = await self.error_of(request)
                    self.assertIsInstance(error, PolledRefusalError)
                    self.assertEqual(401, error.status)
                self.assertEqual(is_accepted, order["client_order_id"] in self.stand_in.orders)

    async def test_another_private_key_is_refused(self):
        self.dialect.public_key = RobinhoodDialect().public_key
        error = await self.error_of(self.ask(self.orders_path(), data=self.order(), method=RESTMethod.POST))
        self.assertEqual((401, "client_error"), (error.status, error.code))
        self.assertEqual({}, self.stand_in.orders)


class TestTheSigner(AuthTestCase):
    def request(self, **kwargs) -> RESTRequest:
        return RESTRequest(method=RESTMethod.GET, url=CONSTANTS.REST_URL + CONSTANTS.ACCOUNTS_PATH_URL, **kwargs)

    async def test_the_timestamp_is_made_at_signing_in_whole_seconds(self):
        signed = []
        for now in (1000.9, 2000.1):
            self.set_clock(now)
            signed.append((await self.auth.rest_authenticate(self.request())).headers)
        self.assertEqual(["1000", "2000"], [headers["x-timestamp"] for headers in signed])
        self.assertNotEqual(signed[0]["x-signature"], signed[1]["x-signature"])

    async def test_the_other_headers_and_the_url_stay(self):
        request = await self.auth.rest_authenticate(self.request(headers={"Content-Type": "application/json"}))
        self.assertEqual({"Content-Type", "x-api-key", "x-signature", "x-timestamp"}, set(request.headers))
        self.assertEqual("application/json", request.headers["Content-Type"])
        self.assertEqual(CONSTANTS.REST_URL + CONSTANTS.ACCOUNTS_PATH_URL, request.url)

    async def test_an_empty_key_is_named_when_a_request_is_signed(self):
        key, private_key = self.dialect.key, self.dialect.private_key
        for api_key, secret, missing in (
            ("", private_key, ["robinhood_api_key"]), (key, "", ["robinhood_private_key"]), (key, " ", ["robinhood_private_key"]),
            ("", "", ["robinhood_api_key", "robinhood_private_key"]),
        ):
            with self.subTest(missing=missing):
                auth = RobinhoodAuth(api_key, secret)  # this alone is no error
                error = await self.error_of(auth.rest_authenticate(self.request()))
                self.assertIsInstance(error, PolledAuthError)
                self.assertEqual(
                    missing, [name for name in ("robinhood_api_key", "robinhood_private_key") if f"{name} is empty" in str(error)])
                self.assertNotIn(key, str(error))
                self.assertNotIn(private_key, str(error))

    async def test_with_an_empty_key_nothing_is_sent(self):
        factory = robinhood_web_utils.build_api_factory(self.throttler, RobinhoodAuth("", ""))
        error = await self.error_of(self.ask(CONSTANTS.ACCOUNTS_PATH_URL, factory=factory))
        self.assertIsInstance(error, PolledAuthError)
        self.assertEqual([], self.stand_in.requests)

    async def test_a_private_key_that_cannot_be_read_is_not_shown(self):
        for wrong in ("FAKE-no-base64!", "FAKEé", base64.b64encode(b"FAKE-too-short").decode(), base64.b64encode(b"FAKE" * 16).decode()):
            with self.subTest(wrong):
                error = await self.error_of(RobinhoodAuth(self.dialect.key, wrong).rest_authenticate(self.request()))
                self.assertIsInstance(error, PolledAuthError)
                self.assertIn("robinhood_private_key is not the base64 text of 32 bytes", str(error))
                self.assertNotIn(wrong, "".join(traceback.format_exception(error)))
                self.assertIsNone(error.__context__)

    async def test_blanks_around_the_keys_do_not_count(self):
        factory = robinhood_web_utils.build_api_factory(
            self.throttler, RobinhoodAuth(f" {self.dialect.key}\n", f"{self.dialect.private_key} \r\n"))
        answer = await self.ask(CONSTANTS.ACCOUNTS_PATH_URL, factory=factory)
        self.assertEqual(self.dialect.account, answer["results"][0]["account_number"])

    async def test_the_private_key_is_read_once_and_not_kept(self):
        decoder = self.patch(robinhood_auth, "base64", Mock(wraps=base64))
        reader = self.patch(robinhood_auth, "Ed25519PrivateKey", Mock(wraps=Ed25519PrivateKey))
        auth = RobinhoodAuth(self.dialect.key, self.dialect.private_key)
        factory = robinhood_web_utils.build_api_factory(self.throttler, auth)
        for _ in range(3):
            await self.ask(CONSTANTS.ACCOUNTS_PATH_URL, factory=factory)
        self.assertEqual(3, decoder.b64encode.call_count)  # one for each signature, so the signer does use this one
        decoder.b64decode.assert_called_once()
        reader.from_private_bytes.assert_called_once()
        # Neither the text nor its 32 bytes. The bytes of this key are letters, so they would show as they are.
        kept = repr(vars(auth))
        self.assertIn(self.dialect.key, kept)
        for secret in (self.dialect.private_key, base64.b64decode(self.dialect.private_key).decode("ascii")):
            self.assertNotIn(secret, kept)

    async def test_a_query_that_would_not_be_signed_is_an_error(self):
        error = await self.error_of(self.ask(CONSTANTS.BEST_BID_ASK_PATH_URL, params={"symbol": "BTC-USD"}))
        self.assertIsInstance(error, ValueError)
        self.assertNotIn("BTC-USD", str(error))
        self.assertEqual([], self.stand_in.requests)

    async def test_there_is_no_stream_to_sign_for(self):
        self.assertIsInstance(await self.error_of(self.auth.ws_authenticate(None)), NotImplementedError)


class TestSecrets(AuthTestCase):
    async def test_no_key_is_in_a_log_line_or_an_error(self):
        handler, root = _Lines(), logging.getLogger()
        self.addCleanup(root.setLevel, root.level)
        self.addCleanup(root.removeHandler, handler)
        root.addHandler(handler)
        root.setLevel(logging.DEBUG)
        root.debug("the first line")

        # The good key is read here too, while each log line is kept.
        self.auth = RobinhoodAuth(self.dialect.key, self.dialect.private_key)
        self.factory = robinhood_web_utils.build_api_factory(self.throttler, self.auth)
        order = self.order()
        await self.ask(self.orders_path(), data=order, method=RESTMethod.POST)
        self.assertIn(order["client_order_id"], self.stand_in.orders)
        errors = []
        self.stand_in.refuse_next(CONSTANTS.ORDERS_PATH_URL, 400, "validation_error")
        errors.append(await self.error_of(self.ask(self.orders_path(), data=self.order(), method=RESTMethod.POST)))
        self.dialect.public_key = RobinhoodDialect().public_key
        errors.append(await self.error_of(self.ask(self.orders_path(), return_err=True)))
        self.assertEqual([400, 401], [error.status for error in errors])
        broken_key = self.dialect.private_key[:-6]
        for keys in ((self.dialect.key, ""), ("", self.dialect.private_key), (self.dialect.key, broken_key)):
            factory = robinhood_web_utils.build_api_factory(self.throttler, RobinhoodAuth(*keys))
            errors.append(await self.error_of(self.ask(self.orders_path(), factory=factory)))
            self.assertIsInstance(errors[-1], PolledAuthError)

        texts = [*handler.lines, repr(self.auth), str(self.auth)]
        for error in errors:
            texts.extend(("".join(traceback.format_exception(error)), repr(error), repr(vars(error))))
        said = "\n".join(texts)
        self.assertIn("the first line", said)
        secrets = self.stand_in.secrets()
        # The keys, the account, a query and the signatures. The refusals of the stand-in do contain some of them.
        self.assertLessEqual({*self.dialect.secrets(), self.stand_in.requests[0].headers["x-signature"]}, set(secrets))
        self.assertIn(self.dialect.key, json.dumps(self.dialect.refusal(400, "validation_error")[1]))
        for secret in (*secrets, broken_key):
            self.assertNotIn(secret, said)
