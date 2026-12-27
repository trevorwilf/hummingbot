"""The signature and the envelope of a private request, without a server. The requests on the wire are in
test_crypto_com_dialect.py."""

import hashlib
import hmac
import json
from email.message import Message
from test.hummingbot.connector.exchange.crypto_com.crypto_com_dialect import CryptoComDialect
from test.hummingbot.connector.utilities.polled_exchange.polled_stand_in import StandInRequest
from test.isolated_asyncio_wrapper_test_case import IsolatedAsyncioWrapperTestCase
from types import SimpleNamespace
from unittest.mock import patch

from hummingbot.connector.exchange.crypto_com import crypto_com_auth, crypto_com_constants as CONSTANTS
from hummingbot.connector.exchange.crypto_com.crypto_com_auth import CryptoComAuth
from hummingbot.connector.utilities.polled_exchange.polled_errors import PolledAuthError
from hummingbot.core.web_assistant.connections.data_types import RESTMethod, RESTRequest

CREATE, DETAIL = CONSTANTS.CREATE_ORDER_METHOD, CONSTANTS.ORDER_DETAIL_METHOD


class CryptoComAuthTestCase(IsolatedAsyncioWrapperTestCase):
    def setUp(self):
        super().setUp()
        self.dialect = CryptoComDialect()  # it makes a key that is visibly not a real one
        self.auth = CryptoComAuth(self.dialect.key, self.dialect.secret)
        self.now_ms = 1587846358253
        clock = patch.object(crypto_com_auth, "time", SimpleNamespace(time_ns=lambda: self.now_ms * 1_000_000))
        clock.start()
        self.addCleanup(clock.stop)

    @staticmethod
    def request(method, parameters, url=None) -> RESTRequest:
        """As RESTAssistant hands it over: the parameters are a JSON text already."""
        return RESTRequest(
            method=RESTMethod.POST, url=url or f"{CONSTANTS.REST_URL}/{method}", headers={"Content-Type": "application/json"},
            data=None if parameters is None else json.dumps(parameters), is_auth_required=True, throttler_limit_id=method)

    async def envelope(self, method, parameters, auth=None):
        return json.loads((await (auth or self.auth).rest_authenticate(self.request(method, parameters))).data)

    def hash_of(self, text):
        return hmac.new(self.dialect.secret.encode("utf-8"), text.encode("utf-8"), hashlib.sha256).hexdigest()


class TestSignature(CryptoComAuthTestCase):
    async def test_the_signature_is_the_one_of_the_independent_check(self):
        """
        The documentation prints no expected signature, only programs that make one. So nothing here proves that the real
        exchange takes it. This compares with a check that was written a second time after the same description, with a key
        that is made up.
        """
        for method, parameters in (
            (DETAIL, {"order_id": "53287421324"}),
            (CREATE, {"side": "BUY", "instrument_name": "COIN_USD", "price": "0.24", "exec_inst": ["POST_ONLY"]}),
            (CONSTANTS.USER_BALANCE_METHOD, {}),
        ):
            with self.subTest(method=method):
                envelope = await self.envelope(method, parameters)
                self.assertEqual(self.dialect.signature(envelope), envelope["sig"])
                path = f"{CryptoComDialect.ROOT}/{method}"
                self.assertTrue(self.dialect.is_signed(
                    StandInRequest("POST", path, Message(), json.dumps(envelope).encode("utf-8"), path)))

    async def test_what_is_signed_is_method_id_key_parameters_and_nonce(self):
        envelope = await self.envelope(DETAIL, {"order_id": "53287421324"})
        self.assertEqual(
            self.hash_of(f"private/get-order-detail1{self.dialect.key}order_id532874213241587846358253"), envelope["sig"])

    async def test_a_list_gives_its_elements_one_after_another_and_in_its_own_order(self):
        envelope = await self.envelope(CREATE, {"exec_inst": ["POST_ONLY", "ANOTHER"], "client_oid": "A", "side": "BUY"})
        self.assertEqual(["POST_ONLY", "ANOTHER"], envelope["params"]["exec_inst"])
        self.assertEqual(self.hash_of(
            f"private/create-order1{self.dialect.key}client_oidAexec_instPOST_ONLYANOTHERsideBUY1587846358253"), envelope["sig"])

    async def test_an_empty_list_gives_its_name_only(self):
        envelope = await self.envelope(CREATE, {"exec_inst": [], "side": "BUY"})
        self.assertEqual(
            self.hash_of(f"private/create-order1{self.dialect.key}exec_instsideBUY1587846358253"), envelope["sig"])

    async def test_the_parameters_are_signed_in_the_order_of_their_keys(self):
        one = await self.envelope(CREATE, {"b": "2", "a": "1", "c": "3"}, CryptoComAuth(self.dialect.key, self.dialect.secret))
        other = await self.envelope(CREATE, {"c": "3", "b": "2", "a": "1"}, CryptoComAuth(self.dialect.key, self.dialect.secret))
        self.assertEqual(one["sig"], other["sig"])
        self.assertEqual(self.hash_of(f"private/create-order1{self.dialect.key}a1b2c31587846358253"), one["sig"])

    async def test_a_parameter_that_is_no_text_and_no_list_is_not_signed(self):
        for value in (None, True, float("nan"), ["POST_ONLY", None]):
            with self.subTest(value=value), self.assertRaises(TypeError):
                await self.envelope(CREATE, {"side": value})


class TestEnvelope(CryptoComAuthTestCase):
    async def test_it_has_the_parts_of_the_documentation(self):
        envelope = await self.envelope(DETAIL, {"client_oid": "A"})
        self.assertEqual({"id", "method", "api_key", "params", "nonce", "sig"}, set(envelope))
        self.assertEqual(
            ("1", DETAIL, self.dialect.key, {"client_oid": "A"}, "1587846358253"),
            tuple(envelope[name] for name in ("id", "method", "api_key", "params", "nonce")))
        self.assertNotIn(self.dialect.secret, json.dumps(envelope))

    async def test_all_numbers_are_sent_as_plain_texts(self):
        envelope = await self.envelope(
            CREATE, {"limit": 100, "price": 0.1, "small": 1e-07, "large": 1e16, "text": "1.0", "list": [2, 0.5]})
        self.assertEqual(
            {"limit": "100", "price": "0.1", "small": "0.0000001", "large": "10000000000000000", "text": "1.0",
             "list": ["2", "0.5"]}, envelope["params"])
        self.assertEqual((str, str), (type(envelope["id"]), type(envelope["nonce"])))
        self.assertEqual(self.dialect.signature(envelope), envelope["sig"])

    async def test_a_method_without_parameters_has_empty_ones(self):
        for parameters in (None, {}):
            with self.subTest(parameters=parameters):
                self.assertEqual({}, (await self.envelope(CONSTANTS.USER_BALANCE_METHOD, parameters))["params"])

    async def test_the_nonce_is_made_when_the_request_is_signed(self):
        request = self.request(DETAIL, {"client_oid": "A"})
        self.now_ms += 5000  # the request has waited for the rate limit
        envelope = json.loads((await self.auth.rest_authenticate(request)).data)
        self.assertEqual("1587846363253", envelope["nonce"])

    async def test_each_request_has_an_id_of_its_own(self):
        envelopes = [await self.envelope(DETAIL, {"client_oid": "A"}) for _ in range(3)]
        self.assertEqual(["1", "2", "3"], [envelope["id"] for envelope in envelopes])
        self.assertEqual(3, len({envelope["sig"] for envelope in envelopes}))

    async def test_only_the_body_of_the_request_changes(self):
        request = await self.auth.rest_authenticate(self.request(DETAIL, {"client_oid": "A"}))
        self.assertEqual(
            (f"{CONSTANTS.REST_URL}/{DETAIL}", None, {"Content-Type": "application/json"}),
            (request.url, request.params, request.headers))


class TestWhatIsNotSigned(CryptoComAuthTestCase):
    async def test_it_can_be_built_with_empty_keys_but_signs_nothing(self):
        for key, secret in (("", ""), (self.dialect.key, ""), ("", self.dialect.secret)):
            with self.subTest(has_key=bool(key), has_secret=bool(secret)):
                auth = CryptoComAuth(key, secret)
                request = self.request(DETAIL, {"client_oid": "A"})
                with self.assertRaises(PolledAuthError) as caught:
                    await auth.rest_authenticate(request)
                self.assertEqual('{"client_oid": "A"}', request.data)
                self.assertNotIn(self.dialect.key, str(caught.exception))
                self.assertNotIn(self.dialect.secret, str(caught.exception))

    async def test_another_address_gets_no_key_and_no_signature(self):
        for url in ("https://another-exchange.invalid/exchange/v1/private/create-order",
                    f"{CONSTANTS.REST_URL}.another-exchange.invalid/private/create-order"):
            with self.subTest(url=url):
                request = self.request(CREATE, {"side": "BUY"}, url=url)
                with self.assertRaises(PolledAuthError):
                    await self.auth.rest_authenticate(request)
                self.assertEqual('{"side": "BUY"}', request.data)

    async def test_there_is_no_login_for_a_websocket(self):
        with self.assertRaises(NotImplementedError):
            await self.auth.ws_authenticate(None)
