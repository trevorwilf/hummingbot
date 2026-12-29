"""The stand-in exchange in the dialect of Webull. The tests of the connector believe what it says, so it has to refuse what the
documentation says is refused."""

import copy
import dataclasses
import json
import secrets
import time
from test.hummingbot.connector.exchange.webull.webull_dialect import WebullDialect
from test.hummingbot.connector.utilities.polled_exchange.polled_stand_in import PolledStandIn
from test.isolated_asyncio_wrapper_test_case import IsolatedAsyncioWrapperTestCase
from types import SimpleNamespace
from typing import Any, Dict, Optional, Tuple
from unittest.mock import patch

import aiohttp

from hummingbot.connector.exchange.webull import (
    webull_auth,
    webull_constants as CONSTANTS,
    webull_web_utils as web_utils,
)
from hummingbot.connector.exchange.webull.webull_auth import WebullAuth
from hummingbot.connector.exchange.webull.webull_exchange import WebullExchange
from hummingbot.connector.utilities.polled_exchange.polled_errors import PolledRefusalError
from hummingbot.core.api_throttler.data_types import RateLimit
from hummingbot.core.data_type.in_flight_order import OrderState
from hummingbot.core.web_assistant.connections.data_types import RESTMethod, RESTRequest
from hummingbot.core.web_assistant.web_assistants_factory import WebAssistantsFactory

ORDER, CANCEL, OPEN_ORDERS = WebullDialect.ORDER_PATH, WebullDialect.CANCEL_PATH, WebullDialect.OPEN_ORDERS_PATH


def clock_at(moment: float) -> SimpleNamespace:
    """What the signer uses of the module time, with a clock that stands still."""
    return SimpleNamespace(time=lambda: moment, gmtime=time.gmtime, strftime=time.strftime)


class WebullStandInTestCase(IsolatedAsyncioWrapperTestCase):
    """A stand-in for Webull that has the order A, and requests to it."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.dialect = WebullDialect()
        self.stand_in = PolledStandIn(self.dialect)
        self.stand_in.start()
        self.addCleanup(self.stand_in.stop)
        self.patch(CONSTANTS, "REST_URL", self.stand_in.base_url)
        # Another test can have left its session behind, which belongs to an event loop that no longer runs.
        self.patch(web_utils.SentOnceConnections, "_instance", None)
        self.auth = WebullAuth(self.dialect.app_key, self.dialect.app_secret)
        self.stand_in.place_order("A", "BTC-USD", "BUY", "LIMIT", "100", "2")
        self.ids = {"account_id": self.dialect.account_id, "client_order_id": "A"}

    async def asyncTearDown(self):
        await web_utils.SentOnceConnections().close()
        await super().asyncTearDown()

    def patch(self, target, attribute: str, *args, **kwargs):
        patcher = patch.object(target, attribute, *args, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def factory_of_a_connector(self, auth: Optional[WebullAuth] = None) -> WebAssistantsFactory:
        """
        Nothing else makes one that signs requests. Two parts of it are replaced: a test can bring its own signer, and an HTTP
        401 keeps the code that Webull gives, where the connector has one error for all of them.
        """
        factory = WebullExchange(self.dialect.app_key, self.dialect.app_secret)._web_assistants_factory
        auth = auth or self.auth
        factory._auth, factory._rest_post_processors = auth, [web_utils.ErrorAnswers(auth)]
        return factory

    async def ask(self, path: str, params: Optional[Dict[str, Any]] = None, data: Optional[Dict[str, Any]] = None,
                  auth: Optional[WebullAuth] = None, **kwargs) -> Any:
        """A request on the way that the requests of the connector take, without the wait for the budgets."""
        with patch.object(CONSTANTS, "RATE_LIMITS", [RateLimit(limit_id=path, limit=1000, time_interval=1)]):
            factory = self.factory_of_a_connector(auth)
        assistant = await factory.get_rest_assistant()
        return await assistant.execute_request(
            url=web_utils.private_rest_url(path), throttler_limit_id=path, params=params, data=data,
            method=RESTMethod.GET if data is None else RESTMethod.POST, is_auth_required=True, **kwargs)

    async def refused(self, *args, **kwargs) -> PolledRefusalError:
        with self.assertRaises(PolledRefusalError) as caught:
            await self.ask(*args, **kwargs)
        return caught.exception

    async def signed(self, path: str, params: Optional[Dict[str, Any]] = None, data: Optional[Dict[str, Any]] = None,
                     base_url: Optional[str] = None) -> RESTRequest:
        """A signed request that a test can change before it is sent."""
        return await self.auth.rest_authenticate(RESTRequest(
            method=RESTMethod.GET if data is None else RESTMethod.POST, url=(base_url or self.stand_in.base_url) + path,
            params=params, data=None if data is None else json.dumps(data), headers={"Content-Type": "application/json"}))

    async def send(self, request: RESTRequest) -> Tuple[int, Any]:
        """Sends it as it is, and gives HTTP status and answer."""
        async with aiohttp.ClientSession() as session:
            async with session.request(
                    request.method.value, request.url, data=request.data, headers=request.headers) as response:
                return response.status, await response.json()

    async def assert_refused_as_not_signed(self, request: RESTRequest):
        status, answer = await self.send(request)
        self.assertEqual((401, "INVALID_TOKEN"), (status, answer["error_code"]))
        self.assertEqual("SUBMITTED", self.stand_in.orders["A"].state)


class TestTheCheckOfTheSignature(WebullStandInTestCase):
    async def test_a_body_sent_with_other_spacing_than_the_signed_one_is_refused(self):
        request = await self.signed(CANCEL, data=self.ids)
        spaced = json.dumps(json.loads(request.data))
        self.assertNotEqual(spaced, request.data)
        await self.assert_refused_as_not_signed(dataclasses.replace(request, data=spaced))
        self.assertEqual(200, (await self.send(request))[0])  # nothing but the spaces was wrong

    async def test_a_wrong_host_in_the_signature_is_refused(self):
        for base_url in ("https://api.webull.com", "http://127.0.0.1", "http://localhost:1"):
            with self.subTest(signed_for=base_url):
                request = await self.signed(ORDER, params=self.ids, base_url=base_url)
                request.url = request.url.replace(base_url, self.stand_in.base_url)
                await self.assert_refused_as_not_signed(request)
        self.assertEqual(200, (await self.send(await self.signed(ORDER, params=self.ids)))[0])

    async def test_a_request_with_the_app_secret_in_a_header_is_refused(self):
        for name, value in (
            ("x-app-secret", self.dialect.app_secret), ("x-note", f"it is {self.dialect.app_secret}."),
            ("X-App-Secret", "FAKE-something-else"),
        ):
            with self.subTest(header=name):
                request = await self.signed(CANCEL, data=self.ids)
                request.headers[name] = value
                await self.assert_refused_as_not_signed(request)
        request = await self.signed(CANCEL, data=self.ids)
        request.headers["x-note"] = "it is not here"
        self.assertEqual(200, (await self.send(request))[0])

    async def test_each_signed_part_counts(self):
        await self.ask(ORDER, params=self.ids)
        await self.ask(CANCEL, data=self.ids)
        asked, cancelled = self.stand_in.requests
        is_signed = self.dialect.is_signed
        self.assertTrue(is_signed(asked))
        self.assertTrue(is_signed(cancelled))
        self.assertFalse(is_signed(asked._replace(path=CANCEL)))
        self.assertFalse(is_signed(asked._replace(target=asked.target + "B")))
        self.assertFalse(is_signed(asked._replace(target=asked.target + "&more=")))
        self.assertFalse(is_signed(cancelled._replace(body=cancelled.body.replace(b'"A"', b'"B"'))))
        self.assertFalse(is_signed(cancelled._replace(body=b"")))

    async def test_each_header_of_the_guide_counts(self):
        await self.ask(ORDER, params=self.ids)
        asked = self.stand_in.requests[0]
        a_little_earlier = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 30))
        for name, value in (
            ("host", "api.webull.com"), ("x-app-key", "FAKE-KEY-another-one"), ("x-timestamp", a_little_earlier),
            ("x-signature", "AAAA"), ("x-signature-algorithm", "HMAC-SHA1"), ("x-signature-version", "2.0"),
            ("x-signature-nonce", "another one"), ("x-version", "v2"),
        ):
            with self.subTest(header=name):
                changed, missing = copy.deepcopy(asked.headers), copy.deepcopy(asked.headers)
                changed.replace_header(name, value)
                del missing[name]
                self.assertFalse(self.dialect.is_signed(asked._replace(headers=changed)))
                self.assertFalse(self.dialect.is_signed(asked._replace(headers=missing)))
        self.assertTrue(self.dialect.is_signed(asked))

    async def test_a_time_that_is_far_off_or_in_another_form_is_refused(self):
        self.assertEqual(300, self.dialect.MAX_CLOCK_DIFFERENCE)
        for difference, status in ((-400, 401), (400, 401), (-200, 200), (200, 200)):
            with self.subTest(difference=difference), patch.object(webull_auth, "time", clock_at(time.time() + difference)):
                self.assertEqual(status, (await self.send(await self.signed(ORDER, params=self.ids)))[0])
        for form in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S+00:00", "%Y-%m-%dT%H:%M:%S.000Z"):
            clock = clock_at(time.time())
            clock.strftime = lambda _, moment: time.strftime(form, moment)
            with self.subTest(form=form), patch.object(webull_auth, "time", clock):
                await self.assert_refused_as_not_signed(await self.signed(ORDER, params=self.ids))

    async def test_a_post_has_to_say_that_it_is_json(self):
        request = await self.signed(CANCEL, data=self.ids)
        request.headers["Content-Type"] = "application/x-www-form-urlencoded"
        await self.assert_refused_as_not_signed(request)

    async def test_with_two_factor_authentication_each_request_needs_the_token(self):
        self.dialect.access_token = f"FAKE-TOKEN-{secrets.token_hex(8)}"
        key, secret = self.dialect.app_key, self.dialect.app_secret
        for auth in (WebullAuth(key, secret), WebullAuth(key, secret, "FAKE-TOKEN-another-one")):
            self.assertEqual(401, (await self.refused(ORDER, params=self.ids, auth=auth)).status)
        answer = await self.ask(ORDER, params=self.ids, auth=WebullAuth(key, secret, self.dialect.access_token))
        self.assertEqual("A", answer["client_order_id"])


class TestTheAnswers(WebullStandInTestCase):
    NOT_PRESENT = (417, {"error_code": "OPENAPI_PARAM_ERR", "message": "Order not present."})

    async def test_an_order_is_found_by_its_client_order_id_only(self):
        order_id = self.stand_in.orders["A"].exchange_order_id
        status, answer = await self.send(await self.signed(ORDER, params=self.ids))
        self.assertEqual((200, {"client_order_id": "A", "order_id": order_id}), (status, answer))
        for client_order_id in ("never placed", order_id):
            ids = {**self.ids, "client_order_id": client_order_id}
            self.assertEqual(self.NOT_PRESENT, await self.send(await self.signed(ORDER, params=ids)))
            self.assertEqual(self.NOT_PRESENT, await self.send(await self.signed(CANCEL, data=ids)))

    async def test_a_hidden_order_is_not_present_but_goes_on(self):
        self.stand_in.hide_order("A")
        self.assertEqual(self.NOT_PRESENT, await self.send(await self.signed(ORDER, params=self.ids)))
        self.assertEqual("SUBMITTED", self.stand_in.orders["A"].state)

    async def test_another_account_has_no_access(self):
        ids = {**self.ids, "account_id": "FAKE-ACCOUNT-another-one"}
        expected = (403, {
            "error_code": "ACCOUNT_ACCESS_DENIED", "message": "Invalid account or insufficient permissions"})
        self.assertEqual(expected, await self.send(await self.signed(ORDER, params=ids)))
        self.assertEqual(expected, await self.send(await self.signed(CANCEL, data=ids)))
        self.assertEqual("SUBMITTED", self.stand_in.orders["A"].state)

    async def test_a_cancel_ends_an_open_order_once(self):
        self.assertEqual(200, (await self.send(await self.signed(CANCEL, data=self.ids)))[0])
        self.assertEqual("CANCELLED", self.stand_in.orders["A"].state)
        status, answer = await self.send(await self.signed(CANCEL, data=self.ids))
        self.assertEqual((417, "MADE_UP_ORDER_HAS_ENDED"), (status, answer["error_code"]))

    async def test_the_list_of_the_open_orders_has_pages_and_the_documented_fields(self):
        """Each entry is what the question for this one order gives. Only the last page has no key for the next one."""
        for number in range(4):
            self.stand_in.place_order(f"B{number}", "ETH-USD", "SELL", "LIMIT", "5", "1")
        self.stand_in.end_order("B0", "CANCELLED")
        self.stand_in.hide_order("B1")
        self.dialect.order_page_size, account = 2, {"account_id": self.dialect.account_id}
        status, first = await self.send(await self.signed(OPEN_ORDERS, params=account))
        self.assertEqual((200, {"data", "pagination_key"}), (status, set(first)))
        self.assertEqual(["A", "B2"], [group["client_order_id"] for group in first["data"]])
        self.assertEqual(
            ({"client_order_id", "combo_order_id", "combo_type", "orders"}, "BTCUSD", "SUBMITTED"),
            (set(first["data"][0]), first["data"][0]["orders"][0]["symbol"], first["data"][0]["orders"][0]["status"]))
        self.assertEqual(self.dialect.order_detail(self.stand_in.orders["A"]), first["data"][0])
        params = {**account, "pagination_key": first["pagination_key"]}
        status, last = await self.send(await self.signed(OPEN_ORDERS, params=params))
        self.assertEqual((200, {"data"}, ["B3"]), (status, set(last), [group["client_order_id"] for group in last["data"]]))
        for change, expected in (({"pagination_key": "another"}, 417), ({"account_id": "FAKE-ACCOUNT-another-one"}, 403)):
            self.assertEqual(expected, (await self.send(await self.signed(OPEN_ORDERS, params={**params, **change})))[0])

    async def test_the_words_for_the_states_are_the_ones_that_the_connector_knows(self):
        self.stand_in.fill("A", 1, 100)
        self.assertEqual("PARTIAL_FILLED", self.stand_in.orders["A"].state)
        self.stand_in.fill("A", 1, 100)
        self.assertEqual("FILLED", self.stand_in.orders["A"].state)
        dialect = self.dialect
        self.assertEqual({
            dialect.PENDING: OrderState.OPEN, dialect.OPEN: OrderState.OPEN,
            dialect.PARTIALLY_FILLED: OrderState.PARTIALLY_FILLED, dialect.FILLED: OrderState.FILLED,
            dialect.CANCELED: OrderState.CANCELED, dialect.FAILED: OrderState.FAILED,
        }, CONSTANTS.ORDER_STATE)

    async def test_a_path_that_is_not_here_yet_says_so(self):
        for path in set(self.dialect.PATHS) - {ORDER, CANCEL}:
            with self.subTest(path=path):
                status, answer = await self.send(await self.signed(path, params=self.ids))
                self.assertEqual((501, "MADE_UP_NOT_IN_THIS_DIALECT"), (status, answer["error_code"]))

    async def test_it_knows_what_no_log_line_may_contain(self):
        self.dialect.access_token = "FAKE-TOKEN-1"
        auth = WebullAuth(self.dialect.app_key, self.dialect.app_secret, "FAKE-TOKEN-1")
        await self.ask(ORDER, params=self.ids, auth=auth)
        request = self.stand_in.requests[0]
        self.assertEqual(
            {self.dialect.app_key, self.dialect.app_secret, self.dialect.account_id, "FAKE-TOKEN-1",
             request.headers["x-signature"], request.query}, set(self.stand_in.secrets()))
        made_up_text = self.dialect.refusal(400, "ANY")[1]["message"]
        self.assertIn(self.dialect.app_key, made_up_text)
        self.assertIn(self.dialect.account_id, made_up_text)
