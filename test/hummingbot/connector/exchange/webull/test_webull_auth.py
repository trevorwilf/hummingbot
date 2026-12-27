"""The signature of Webull: the example that the documentation prints, and what the stand-in exchange receives."""

import hashlib
import json
from email.message import Message
from test.hummingbot.connector.exchange.webull.test_webull_dialect import WebullStandInTestCase, clock_at
from test.hummingbot.connector.exchange.webull.webull_dialect import WebullDialect
from test.hummingbot.connector.utilities.polled_exchange.polled_stand_in import StandInRequest
from unittest.mock import Mock, patch
from urllib.parse import urlencode, urlsplit
from uuid import UUID

from hummingbot.connector.exchange.webull import webull_auth
from hummingbot.connector.exchange.webull.webull_auth import WebullAuth
from hummingbot.connector.utilities.polled_exchange.polled_errors import PolledAuthError
from hummingbot.core.web_assistant.connections.data_types import RESTMethod, RESTRequest, WSJSONRequest

ORDER, CANCEL = WebullDialect.ORDER_PATH, WebullDialect.CANCEL_PATH

# The key and the secret of this example are printed for everybody. They belong to no account of the owner.
EXAMPLE_APP_KEY = "776da210ab4a452795d74e726ebd74b6"  # DOCUMENTATION EXAMPLE, docs/webull/authentication_signature.md
EXAMPLE_APP_SECRET = "0f50a2e853334a9aae1a783bee120c1f"  # DOCUMENTATION EXAMPLE, docs/webull/authentication_signature.md
EXAMPLE_NONCE = "48ef5afed43d4d91ae514aaeafbc29ba"  # DOCUMENTATION EXAMPLE, docs/webull/authentication_signature.md
EXAMPLE_TIMESTAMP = "2022-01-04T03:55:31Z"  # DOCUMENTATION EXAMPLE, docs/webull/authentication_signature.md
EXAMPLE_MOMENT = 1641268531  # the same time in seconds since 1970
EXAMPLE_PATH = "/trade/place_order"  # DOCUMENTATION EXAMPLE, docs/webull/authentication_signature.md
# DOCUMENTATION EXAMPLE, docs/webull/authentication_signature.md. In another order here, because the signer has to sort.
EXAMPLE_QUERY = {"q1": "yyy", "a2": "123", "a1": "webull", "a3": "xxx"}
# DOCUMENTATION EXAMPLE, docs/webull/authentication_signature.md
EXAMPLE_BODY = '{"k1":123,"k2":"this is the api request body","k3":true,"k4":{"foo":[1,2]}}'
# DOCUMENTATION EXAMPLE, docs/webull/authentication_signature.md
EXAMPLE_BODY_HASH = "08B9F294222127D6BA471D2A53634393B4FB8E8F038B09183AF6B2164F610C08"
# DOCUMENTATION EXAMPLE, docs/webull/authentication_signature.md
EXAMPLE_SIGNATURE = "WmKFpDtQMSUhCYjmgA66EX5dQo+pS4qOwu3Kl0tb6KU="

HEADERS_OF_THE_GUIDE = {
    "x-app-key", "x-timestamp", "x-signature", "x-signature-algorithm", "x-signature-version", "x-signature-nonce", "x-version"}
HEADERS_OF_THE_WEB_LAYER = {
    "host", "accept", "accept-encoding", "user-agent", "content-type", "content-length"}


def as_received(request: RESTRequest, host: str) -> StandInRequest:
    """The request as a server gets it that is called by this name."""
    url, headers = urlsplit(request.url), Message()
    for name, value in {**request.headers, "Host": host}.items():
        headers[name] = value
    return StandInRequest(
        request.method.value, url.path, headers, (request.data or "").encode("utf-8"), f"{url.path}?{url.query}")


class TestTheDocumentationExample(WebullStandInTestCase):
    async def test_documentation_example(self):
        """DOCUMENTATION EXAMPLE, docs/webull/authentication_signature.md: WebullAuth gives the printed signature."""
        request = RESTRequest(
            method=RESTMethod.POST, url="https://api.webull.com" + EXAMPLE_PATH, params=EXAMPLE_QUERY,
            data=json.dumps(json.loads(EXAMPLE_BODY)), headers={"Content-Type": "application/json"})
        self.assertNotEqual(EXAMPLE_BODY, request.data)  # with spaces, as the web layer writes it
        with patch.object(webull_auth, "time", clock_at(EXAMPLE_MOMENT)), \
                patch.object(webull_auth, "uuid4", return_value=UUID(EXAMPLE_NONCE)):
            request = await WebullAuth(EXAMPLE_APP_KEY, EXAMPLE_APP_SECRET).rest_authenticate(request)
        self.assertEqual({
            "Content-Type": "application/json",
            "x-app-key": EXAMPLE_APP_KEY,
            "x-timestamp": EXAMPLE_TIMESTAMP,
            "x-signature-version": "1.0",
            "x-signature-algorithm": "HMAC-SHA256",
            "x-signature-nonce": EXAMPLE_NONCE,
            "x-version": "v3",
            "x-signature": EXAMPLE_SIGNATURE,
        }, request.headers)
        self.assertEqual(EXAMPLE_BODY, request.data)
        self.assertEqual(EXAMPLE_BODY_HASH, hashlib.sha256(request.data.encode("utf-8")).hexdigest().upper())

    async def test_the_stand_in_expects_the_printed_signature_too(self):
        """DOCUMENTATION EXAMPLE, docs/webull/authentication_signature.md: the check of the stand-in, without the signer."""
        self.dialect.app_secret = EXAMPLE_APP_SECRET
        request = RESTRequest(
            method=RESTMethod.POST, url=f"https://api.webull.com{EXAMPLE_PATH}?{urlencode(EXAMPLE_QUERY)}", data=EXAMPLE_BODY,
            headers={
                "x-app-key": EXAMPLE_APP_KEY, "x-timestamp": EXAMPLE_TIMESTAMP, "x-signature-version": "1.0",
                "x-signature-algorithm": "HMAC-SHA256", "x-signature-nonce": EXAMPLE_NONCE})
        self.assertEqual(EXAMPLE_SIGNATURE, self.dialect.expected_signature(as_received(request, "api.webull.com")))


class TestOnTheWire(WebullStandInTestCase):
    async def test_wire_get_with_query_and_post_with_body(self):
        """The stand-in checks each signature with its own code, over the host, path, query and body bytes that it received."""
        self.assertEqual("A", (await self.ask(ORDER, params=self.ids))["client_order_id"])
        self.assertEqual("A", (await self.ask(CANCEL, data=self.ids))["client_order_id"])
        self.assertEqual("CANCELLED", self.stand_in.orders["A"].state)
        asked, cancelled = self.stand_in.requests
        self.assertEqual(("GET", ORDER, urlencode(self.ids), b""), (asked.method, asked.path, asked.query, asked.body))
        body = f'{{"account_id":"{self.dialect.account_id}","client_order_id":"A"}}'.encode("utf-8")
        self.assertEqual(("POST", CANCEL, "", body), (cancelled.method, cancelled.path, cancelled.query, cancelled.body))
        for request in (asked, cancelled):
            self.assertEqual(self.stand_in.base_url, "http://" + request.headers["Host"])
            self.assertEqual(self.dialect.expected_signature(request), request.headers["x-signature"])

    async def test_a_wrong_secret_is_refused_and_nothing_is_carried_out(self):
        auth = WebullAuth(self.dialect.app_key, "FAKE-SECRET-another-one")
        error = await self.refused(CANCEL, data=self.ids, auth=auth)
        self.assertEqual((401, "INVALID_TOKEN"), (error.status, error.code))
        self.assertEqual("SUBMITTED", self.stand_in.orders["A"].state)

    async def test_a_query_with_signs_and_letters_that_are_encoded_on_the_way(self):
        """What is signed is not encoded. So it does not matter how the web layer writes it, as long as it means the same."""
        note = "a b+c&d=e/f:g%h;i?j,k*~'()\u00fc"
        await self.ask(ORDER, params={**self.ids, "note": note, "empty": "", "number": 20})
        self.assertEqual(note, self.stand_in.requests[0].parameters["note"])
        self.assertIn("empty=", self.stand_in.requests[0].query)

    async def test_a_body_with_signs_and_letters_that_are_escaped(self):
        await self.ask(CANCEL, data={**self.ids, "note": "a b, c: \"d\" <&> \u00fc", "numbers": [1, 0.1, None, True]})
        sent = json.loads(self.stand_in.requests[0].body)
        self.assertEqual(("a b, c: \"d\" <&> \u00fc", [1, 0.1, None, True]), (sent["note"], sent["numbers"]))

    async def test_a_name_that_comes_twice_in_the_query_is_signed_once_with_both_values(self):
        request = await self.signed(f"{ORDER}?{urlencode(self.ids)}&name=1&name=2")
        self.assertEqual(200, (await self.send(request))[0])
        self.assertTrue(self.stand_in.requests[0].query.endswith("&name=1&name=2"))

    async def test_parameters_are_added_to_a_query_that_the_address_already_has(self):
        path = f"{ORDER}?{urlencode({'account_id': self.dialect.account_id})}"
        answer = await self.ask(path, params={"client_order_id": "A", "note": "a&b=c?d"})
        self.assertEqual("A", answer["client_order_id"])
        self.assertEqual({**self.ids, "note": "a&b=c?d"}, self.stand_in.requests[0].parameters)

    async def test_a_query_parameter_with_the_name_of_a_signed_header_is_not_sent(self):
        for name in self.dialect.SIGNED_HEADERS:
            with self.subTest(name=name):
                with self.assertRaises(ValueError) as caught:
                    await self.ask(ORDER, params={**self.ids, name: "FAKE-value"})
                self.assertNotIn("FAKE-value", str(caught.exception))
        self.assertEqual([], self.stand_in.requests)

    async def test_only_the_headers_of_the_guide_are_sent_and_the_secret_nowhere(self):
        await self.ask(ORDER, params=self.ids)
        await self.ask(CANCEL, data=self.ids)
        for request in self.stand_in.requests:
            names = [name.lower() for name in request.headers.keys()]
            self.assertEqual(sorted(HEADERS_OF_THE_GUIDE), sorted(set(names) - HEADERS_OF_THE_WEB_LAYER))
            self.assertEqual(len(names), len(set(names)))
            everything = f"{request.headers.items()} {request.target} {request.body}"
            self.assertIn(self.dialect.app_key, everything)
            self.assertNotIn(self.dialect.app_secret, everything)

    async def test_a_header_that_the_request_brings_along_is_not_sent(self):
        """All of them are there before the request is signed, as if a caller had given them."""
        brought = {
            "x-app-secret": self.dialect.app_secret, "X-Access-Token": "FAKE-TOKEN-old", "Host": "another.invalid",
            "X-Signature": "FAKE-signature", "x-note": "FAKE-note"}
        with_token = WebullAuth(self.dialect.app_key, self.dialect.app_secret, "FAKE-TOKEN-1")
        await self.ask(ORDER, params=self.ids, headers=brought)
        await self.ask(CANCEL, data=self.ids, headers=brought)
        await self.ask(ORDER, params=self.ids, headers=brought, auth=with_token)
        tokens = [request.headers.get_all("x-access-token") for request in self.stand_in.requests]
        self.assertEqual([None, None, ["FAKE-TOKEN-1"]], tokens)
        for request in self.stand_in.requests:
            names = [name.lower() for name in request.headers.keys()]
            self.assertEqual(HEADERS_OF_THE_GUIDE, set(names) - HEADERS_OF_THE_WEB_LAYER - {"x-access-token"})
            self.assertEqual(len(names), len(set(names)))
            self.assertEqual(self.stand_in.base_url, "http://" + request.headers["Host"])
            for value in brought.values():
                self.assertNotIn(value, str(request.headers.items()))

    async def test_with_an_empty_token_no_token_header_is_sent(self):
        key, secret = self.dialect.app_key, self.dialect.app_secret
        for auth in (WebullAuth(key, secret), WebullAuth(key, secret, ""), WebullAuth(key, secret, None)):
            await self.ask(ORDER, params=self.ids, auth=auth)
            self.assertNotIn("x-access-token", self.stand_in.requests[-1].headers)
        self.assertEqual(3, len(self.stand_in.requests))

    async def test_a_token_is_sent_in_its_header_and_is_not_signed(self):
        auth = WebullAuth(self.dialect.app_key, self.dialect.app_secret, "FAKE-TOKEN-1")
        await self.ask(CANCEL, data=self.ids, auth=auth)
        request = self.stand_in.requests[0]
        self.assertEqual("FAKE-TOKEN-1", request.headers["x-access-token"])
        self.assertNotIn("x-access-token", self.dialect.SIGNED_HEADERS)
        self.assertEqual(self.dialect.expected_signature(request), request.headers["x-signature"])
        self.assertEqual([CANCEL], [request.path for request in self.stand_in.requests])  # it asks for no token


class TestThePartsOfASignature(WebullStandInTestCase):
    async def test_the_host_is_signed_with_its_port_unless_that_is_443(self):
        for base_url, host in (
            ("https://api.webull.com", "api.webull.com"), ("https://api.webull.com:443", "api.webull.com"),
            ("https://api.webull.com:8443", "api.webull.com:8443"), ("http://127.0.0.1:8080", "127.0.0.1:8080"),
        ):
            with self.subTest(base_url=base_url):
                request = await self.signed(ORDER, params=self.ids, base_url=base_url)
                signature = request.headers["x-signature"]
                self.assertEqual(self.dialect.expected_signature(as_received(request, host)), signature)
                self.assertNotEqual(self.dialect.expected_signature(as_received(request, "another.invalid")), signature)

    async def test_a_request_without_a_body_is_not_parsed(self):
        for data in (None, ""):
            with patch.object(webull_auth, "json", Mock()) as parser:
                request = await self.auth.rest_authenticate(RESTRequest(
                    method=RESTMethod.GET, url=self.stand_in.base_url + ORDER, params=self.ids, data=data))
            self.assertEqual([], parser.mock_calls)
            self.assertEqual(data, request.data)
            self.assertEqual(200, (await self.send(request))[0])

    async def test_a_body_that_is_no_object_is_signed_too(self):
        request = await self.signed(CANCEL, data=[1, "account_id"])
        self.assertEqual('[1,"account_id"]', request.data)
        host = urlsplit(self.stand_in.base_url).netloc
        self.assertEqual(self.dialect.expected_signature(as_received(request, host)), request.headers["x-signature"])

    async def test_the_time_is_the_one_of_utc_in_the_form_of_the_guide(self):
        with patch.object(webull_auth, "time", clock_at(EXAMPLE_MOMENT + 0.999)):
            request = await self.signed(ORDER)
        self.assertEqual(EXAMPLE_TIMESTAMP, request.headers["x-timestamp"])

    async def test_each_request_has_a_nonce_of_its_own(self):
        nonces = {(await self.signed(ORDER, params=self.ids)).headers["x-signature-nonce"] for _ in range(20)}
        self.assertEqual(20, len(nonces))

    async def test_the_content_type_that_the_request_already_had_stays(self):
        request = await self.signed(CANCEL, data=self.ids)
        self.assertEqual("application/json", request.headers["Content-Type"])
        self.assertEqual({"Content-Type"} | HEADERS_OF_THE_GUIDE, set(request.headers))


class TestWithoutKeys(WebullStandInTestCase):
    async def test_an_empty_key_is_named_and_nothing_is_sent(self):
        key, secret, token = self.dialect.app_key, self.dialect.app_secret, "FAKE-TOKEN-1"
        for auth, setting in (
            (WebullAuth("", secret, token), "webull_app_key"), (WebullAuth(None, secret, token), "webull_app_key"),
            (WebullAuth(key, "", token), "webull_app_secret"), (WebullAuth(key, None, token), "webull_app_secret"),
            (WebullAuth("", ""), "webull_app_key"),
        ):
            with self.subTest(setting=setting):
                with self.assertRaises(PolledAuthError) as caught:
                    await self.ask(CANCEL, data=self.ids, auth=auth)
                text = f"{caught.exception!r} {caught.exception}"
                self.assertIn(setting, text)
                for value in (key, secret, token, self.dialect.account_id):
                    self.assertNotIn(value, text)
        self.assertEqual([], self.stand_in.requests)

    async def test_there_is_no_stream_to_sign_for(self):
        with self.assertRaises(NotImplementedError):
            await self.auth.ws_authenticate(WSJSONRequest(payload={}))
