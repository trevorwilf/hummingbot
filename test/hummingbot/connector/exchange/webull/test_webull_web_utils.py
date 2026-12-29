"""The address, the paths and the budgets of Webull, and what becomes of an answer that is an error."""

import asyncio
import copy
import json
import logging
import re
import unittest
from pathlib import Path
from test.hummingbot.connector.exchange.webull.test_webull_dialect import WebullStandInTestCase
from test.hummingbot.connector.exchange.webull.webull_dialect import WebullDialect
from typing import Any, Union
from urllib.parse import urlencode

import aiohttp
from setuptools import find_packages

from hummingbot.connector.exchange.webull import webull_constants as CONSTANTS, webull_web_utils as web_utils
from hummingbot.connector.exchange.webull.webull_auth import WebullAuth
from hummingbot.connector.exchange.webull.webull_exchange import WebullExchange
from hummingbot.connector.utilities.polled_exchange.polled_errors import PolledAnswerIncompleteError, PolledRefusalError
from hummingbot.core.api_throttler.async_throttler import AsyncThrottler
from hummingbot.core.api_throttler.data_types import RateLimit
from hummingbot.core.web_assistant.connections.data_types import RESTMethod

ORDER, CANCEL, PLACE = WebullDialect.ORDER_PATH, WebullDialect.CANCEL_PATH, WebullDialect.PLACE_PATH
OWN_TEXT = "The exchange answered with an error."


class TestTheConstants(unittest.TestCase):
    def test_the_constants_file_contains_one_address_only(self):
        path = Path(CONSTANTS.__file__)
        text = path.read_text(encoding="utf-8")
        self.assertIn('\nREST_URL = "https://api.webull.com"\n', text)
        self.assertEqual(["https://"], re.findall(r"\w+://", text))
        self.assertEqual(["api.webull.com"], re.findall(r"(?i)\b(?:[a-z0-9-]+\.)+(?:com|net|org|io|us|hk|cn)\b", text))
        others = [other for other in path.parent.glob("*.py") if other != path]
        self.assertIn("webull_auth.py", [other.name for other in others])
        for other in others:
            self.assertNotIn("://", other.read_text(encoding="utf-8"), other.name)

    def test_the_setup_finds_the_connector(self):
        """Without __init__.py everything here would still work, and only the installed package would lack the connector."""
        folder = Path(CONSTANTS.__file__).resolve().parent
        self.assertTrue((folder / "__init__.py").is_file())
        packages = find_packages(str(folder.parents[3]), include=["hummingbot", "hummingbot.*"])  # as setup.py asks
        self.assertIn("hummingbot.connector.exchange.webull", packages)

    def test_the_urls_begin_with_the_address(self):
        for rest_url in (web_utils.public_rest_url, web_utils.private_rest_url):
            self.assertEqual("https://api.webull.com/trading/orders/get", rest_url(ORDER))
            self.assertEqual("https://api.webull.com/trading/orders/get", rest_url(ORDER, domain="anything"))

    def test_the_paths_are_the_eleven_of_the_plan(self):
        paths = {name: value for name, value in vars(CONSTANTS).items() if name.endswith("_PATH_URL")}
        self.assertEqual({
            "ACCOUNTS_PATH_URL": "/trading/accounts/list",
            "BALANCES_PATH_URL": "/trading/assets/balances/get",
            "POSITIONS_PATH_URL": "/trading/assets/positions/list",
            "PLACE_ORDER_PATH_URL": "/trading/orders/place",
            "CANCEL_ORDER_PATH_URL": "/trading/orders/cancel",
            "ORDER_PATH_URL": "/trading/orders/get",
            "OPEN_ORDERS_PATH_URL": "/trading/orders/open-orders/list",
            "PAST_ORDERS_PATH_URL": "/trading/orders/historical-orders/list",
            "INSTRUMENTS_PATH_URL": "/trading/instruments/crypto/profiles/list",
            "SNAPSHOTS_PATH_URL": "/market-data/crypto/snapshots/list",
            "BARS_PATH_URL": "/market-data/crypto/bars/list",
        }, paths)
        self.assertEqual(set(WebullDialect.PATHS), set(paths.values()) - {CONSTANTS.BARS_PATH_URL})

    def test_each_budget_is_in_a_short_window_and_below_the_documented_limit(self):
        documented = {  # number and seconds, for production (docs/webull/rate-limits.md)
            CONSTANTS.ACCOUNTS_PATH_URL: (10, 30), CONSTANTS.BALANCES_PATH_URL: (2, 2), CONSTANTS.POSITIONS_PATH_URL: (2, 2),
            CONSTANTS.ORDER_PATH_URL: (2, 2), CONSTANTS.OPEN_ORDERS_PATH_URL: (2, 2), CONSTANTS.PAST_ORDERS_PATH_URL: (2, 2),
            CONSTANTS.SNAPSHOTS_PATH_URL: (1, 1),  # by its own page, which is less than the 300 a minute of the table
            CONSTANTS.INSTRUMENTS_PATH_URL: (60, 60), CONSTANTS.PLACE_ORDER_PATH_URL: (600, 60),
            CONSTANTS.CANCEL_ORDER_PATH_URL: (600, 60),
        }
        budgets = {limit.limit_id: (limit.limit, limit.time_interval) for limit in CONSTANTS.RATE_LIMITS}
        self.assertEqual({
            CONSTANTS.ACCOUNTS_PATH_URL: (1, 10), CONSTANTS.BALANCES_PATH_URL: (1, 2), CONSTANTS.POSITIONS_PATH_URL: (1, 2),
            CONSTANTS.ORDER_PATH_URL: (1, 2), CONSTANTS.OPEN_ORDERS_PATH_URL: (1, 2), CONSTANTS.PAST_ORDERS_PATH_URL: (1, 2),
            CONSTANTS.SNAPSHOTS_PATH_URL: (1, 2), CONSTANTS.INSTRUMENTS_PATH_URL: (6, 60),
            CONSTANTS.PLACE_ORDER_PATH_URL: (60, 60), CONSTANTS.CANCEL_ORDER_PATH_URL: (60, 60),
        }, budgets)
        self.assertEqual(len(budgets), len(CONSTANTS.RATE_LIMITS))
        for path, (number, seconds) in budgets.items():
            most, window = documented[path]
            windows = max(1, -(-window // seconds))  # how many of our windows begin in one of the exchange
            self.assertLessEqual(number * windows, most, path)

    def test_the_exchange_counts_each_path_for_itself(self):
        self.assertEqual([[]] * 10, [limit.linked_limits for limit in CONSTANTS.RATE_LIMITS])
        self.assertEqual([1] * 10, [limit.weight for limit in CONSTANTS.RATE_LIMITS])
        throttler = AsyncThrottler(CONSTANTS.RATE_LIMITS)
        for path in WebullDialect.PATHS:
            self.assertEqual(path, throttler.get_related_limits(path)[0].limit_id)


class TestTheBudgets(WebullStandInTestCase):
    """With the throttler that the connector gets. The other tests ask without waiting."""

    async def test_each_budget_is_used_up_after_its_number_of_requests_and_leaves_the_others(self):
        throttler = self.factory_of_a_connector().throttler
        # The one for cancels comes last: nothing that was asked for before may have used any of it.
        for limit in sorted(CONSTANTS.RATE_LIMITS, key=lambda limit: limit.limit_id == CANCEL):
            with self.subTest(path=limit.limit_id):
                for _ in range(limit.limit):
                    self.assertTrue(throttler.execute_task(limit.limit_id).within_capacity())
                    async with throttler.execute_task(limit.limit_id):
                        pass
                self.assertFalse(throttler.execute_task(limit.limit_id).within_capacity())

    async def test_a_read_waits_for_its_budget_and_a_cancel_does_not_wait_for_the_read(self):
        limits = copy.deepcopy(CONSTANTS.RATE_LIMITS)
        for limit in limits:
            limit.time_interval /= 2  # one second for a read
        self.patch(CONSTANTS, "RATE_LIMITS", limits)
        factory = self.factory_of_a_connector()

        async def ask(path: str, method: RESTMethod, **sent):
            assistant = await factory.get_rest_assistant()
            return await assistant.execute_request(
                url=web_utils.private_rest_url(path), throttler_limit_id=path, method=method, is_auth_required=True, **sent)

        self.stand_in.lose_next_answer(ORDER, is_closed=True)
        with self.assertRaises(aiohttp.ClientError):
            await ask(ORDER, RESTMethod.GET, params=self.ids)  # it counts, although no answer came
        waiting = asyncio.create_task(ask(ORDER, RESTMethod.GET, params=self.ids))
        await ask(CANCEL, RESTMethod.POST, data=self.ids)
        self.assertFalse(waiting.done())
        self.assertEqual("A", (await waiting)["client_order_id"])
        self.assertEqual([ORDER, CANCEL, ORDER], [request.path for request in self.stand_in.requests])
        self.assertGreater(self.stand_in.moments[2] - self.stand_in.moments[0], 0.5)


class TestEachRequestIsSentOnce(WebullStandInTestCase):
    """
    The requests of the connector itself. The base class puts its own connections in there, which follow no redirect. They use
    the session of Webull, which repeats nothing.
    """

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.patch(CONSTANTS, "RATE_LIMITS", [
            RateLimit(limit_id=path, limit=1000, time_interval=1) for path in WebullDialect.PATHS])
        self.connector = WebullExchange(self.dialect.app_key, self.dialect.app_secret)

    async def request(self, path: str, **sent) -> Any:
        method = RESTMethod.POST if "data" in sent else RESTMethod.GET
        return await self.connector._api_request(path, method=method, is_auth_required=True, **sent)

    async def test_a_redirect_is_an_error_and_is_not_followed(self):
        for status in (301, 302, 303, 307, 308):
            for path, sent in (
                (CANCEL, {"data": self.ids}), (WebullDialect.PLACE_PATH, {"data": self.ids}), (ORDER, {"params": self.ids}),
            ):
                with self.subTest(status=status, path=path):
                    self.stand_in.requests.clear()
                    self.stand_in.redirect_next(path, status)
                    with self.assertRaisesRegex(PolledAnswerIncompleteError, f"another address .HTTP {status}"):
                        await self.request(path, **sent)
                    self.assertEqual([path], [request.path for request in self.stand_in.requests])
        self.assertEqual("SUBMITTED", self.stand_in.orders["A"].state)

        # Without the connector aiohttp goes on by itself.
        self.stand_in.requests.clear()
        self.stand_in.redirect_next(CANCEL, 307)
        self.assertEqual(200, (await self.send(await self.signed(CANCEL, data=self.ids)))[0])
        self.assertEqual(["POST", "POST"], [request.method for request in self.stand_in.requests])
        self.assertEqual("CANCELLED", self.stand_in.orders["A"].state)

    async def test_a_redirected_post_is_sent_once_also_if_somebody_takes_the_factory_out_of_the_connector(self):
        """There is no other factory that signs requests. This one gives each request a connection that follows nothing."""
        self.assertFalse(hasattr(web_utils, "build_api_factory"))
        order = {
            "combo_type": "NORMAL", "client_order_id": "B", "symbol": "BTCUSD", "instrument_type": "CRYPTO", "market": "US",
            "order_type": "LIMIT", "limit_price": "100", "quantity": "1", "side": "BUY", "time_in_force": "GTC",
            "entrust_type": "QTY"}

        async def place() -> Any:
            assistant = await self.connector._web_assistants_factory.get_rest_assistant()
            return await assistant.execute_request(
                url=web_utils.private_rest_url(PLACE), throttler_limit_id=PLACE, method=RESTMethod.POST, is_auth_required=True,
                data={"account_id": self.dialect.account_id, "new_orders": [order]})

        for status in (307, 308):
            with self.subTest(status=status):
                self.stand_in.requests.clear()
                self.stand_in.redirect_next(PLACE, status)
                with self.assertRaisesRegex(PolledAnswerIncompleteError, f"another address .HTTP {status}"):
                    await place()
                self.assertEqual([("POST", PLACE)], [(sent.method, sent.path) for sent in self.stand_in.requests])
                self.assertNotIn("B", self.stand_in.orders)
        self.assertEqual("B", (await place())["client_order_id"])  # nothing but the redirect was wrong

    async def test_a_request_whose_connection_breaks_is_an_error_and_is_not_repeated(self):
        """aiohttp would repeat a read by itself: the same request, with the same nonce and without asking the budget."""
        nonces = []
        for path, sent in ((ORDER, {"params": self.ids}), (CANCEL, {"data": self.ids})):
            for make_fault in (self.stand_in.drop_next_request, self.stand_in.lose_next_answer):
                with self.subTest(path=path, fault=make_fault.__name__):
                    self.stand_in.requests.clear()
                    make_fault(path, is_closed=True)
                    with self.assertRaises(ConnectionError):
                        await self.request(path, **sent)
                    self.assertEqual([path], [request.path for request in self.stand_in.requests])
                    nonces.append(self.stand_in.requests[0].headers["x-signature-nonce"])
        self.stand_in.requests.clear()
        self.assertEqual("A", (await self.request(ORDER, params=self.ids))["client_order_id"])  # the next request goes on
        nonces.append(self.stand_in.requests[0].headers["x-signature-nonce"])
        self.assertEqual((5, 5), (len(nonces), len(set(nonces))))

        # A session of aiohttp that nobody has told anything else asks a second time.
        self.stand_in.requests.clear()
        self.stand_in.lose_next_answer(ORDER, is_closed=True)
        self.assertEqual(200, (await self.send(await self.signed(ORDER, params=self.ids)))[0])
        repeated = [request.headers["x-signature-nonce"] for request in self.stand_in.requests]
        self.assertEqual((2, 1), (len(repeated), len(set(repeated))))


class Answer:
    """An answer with any text, for what the stand-in never says. Instead of a text it can be an error while it is read."""

    def __init__(self, status: int, content: Union[str, Exception]):
        self.status = status
        self._content = content

    async def text(self) -> str:
        if isinstance(self._content, Exception):
            raise self._content
        return self._content


class TestErrorAnswers(WebullStandInTestCase):
    async def error_of(self, answer: Answer) -> PolledRefusalError:
        with self.assertRaises(PolledRefusalError) as caught:
            await web_utils.ErrorAnswers().post_process(answer)
        return caught.exception

    async def test_every_error_answer_becomes_a_refusal_and_is_not_repeated(self):
        for status, code in (
            (400, "BAD_REQUEST"), (401, "INVALID_TOKEN"), (403, "ACCOUNT_ACCESS_DENIED"), (404, "NOT_FOUND"),
            (417, "OPENAPI_DAY_BUYING_POWER_INSUFFICIENT"), (417, "OPENAPI_PARAM_ERR"), (429, "TOO_MANY_REQUESTS"),
            (500, "INTERNAL_ERROR"), (503, "BUSY"),
        ):
            for is_returned in (False, True):
                with self.subTest(status=status, code=code, return_err=is_returned):
                    self.stand_in.requests.clear()
                    self.stand_in.refuse_next(CANCEL, status, code)
                    error = await self.refused(CANCEL, data=self.ids, return_err=is_returned)
                    self.assertEqual((status, code, OWN_TEXT), (error.status, error.code, error.message))
                    self.assertEqual(f"HTTP {status}, code {code}: {OWN_TEXT}", str(error))
                    self.assertEqual(1, len(self.stand_in.requests))
        self.assertEqual("SUBMITTED", self.stand_in.orders["A"].state)

    async def test_an_order_that_is_not_present_is_told_by_the_documented_text(self):
        not_present = (417, CONSTANTS.WEBULL_NOT_FOUND_CODE, CONSTANTS.WEBULL_NOT_FOUND_MESSAGE)
        self.assertEqual((417, "OPENAPI_PARAM_ERR", "Order not present."), not_present)
        ids = {**self.ids, "client_order_id": "never placed"}
        for error in (await self.refused(ORDER, params=ids), await self.refused(CANCEL, data=ids)):
            self.assertEqual(not_present, (error.status, error.code, error.message))

    async def test_what_only_looks_like_it_is_not_that_answer(self):
        self.stand_in.hide_order("A")
        for change in (
            {"message": "The parameter account_id is wrong."}, {"message": "order not present"}, {"message": None},
            {"message": ["Order not present."]}, {"error_code": "ANOTHER_CODE"}, {"error_code": None},
        ):
            with self.subTest(change=change):
                self.stand_in.change_next_answer(ORDER, **change)
                error = await self.refused(ORDER, params=self.ids)
                self.assertEqual((417, OWN_TEXT), (error.status, error.message))
        body = json.dumps({"error_code": "OPENAPI_PARAM_ERR", "message": "Order not present."})
        self.assertEqual("Order not present.", (await self.error_of(Answer(417, body))).message)
        for status in (400, 404, 500):
            self.assertEqual(OWN_TEXT, (await self.error_of(Answer(status, body))).message)

    async def test_an_answer_with_a_field_that_comes_twice_is_not_that_answer(self):
        """The last one of the two would count. Each of these would then say that the order is not present."""
        for body in (
            '{"error_code": "OPENAPI_PARAM_ERR", "message": "The account_id is wrong.", "message": "Order not present."}',
            '{"error_code": "ANOTHER_CODE", "error_code": "OPENAPI_PARAM_ERR", "message": "Order not present."}',
        ):
            with self.subTest(body=body):
                last_ones = json.loads(body)
                self.assertEqual(("OPENAPI_PARAM_ERR", "Order not present."), (last_ones["error_code"], last_ones["message"]))
                error = await self.error_of(Answer(417, body))
                self.assertEqual((417, "", OWN_TEXT), (error.status, error.code, error.message))

    async def test_an_error_that_cannot_be_read_keeps_its_status_and_has_no_code(self):
        for content in (
            "", "<html>FAKE-DETAIL</html>", "null", "5", "[]", '"FAKE-DETAIL"', "{}", '{"code": "FAKE_DETAIL"}',
            '{"error_code": 5}', '{"error_code": null}', '{"error_code": ["FAKE_DETAIL"]}', '{"error_code": "key FAKE-DETAIL"}',
            '{"error_code": "FAKE-DETAIL"}', '{"error_code": "12345678"}', json.dumps({"error_code": "A" * 65}),
            '{"error_code": "FAKE_ACCOUNT_12345678"}', '{"error_code": "BUSY", "error_code": "BUSY"}',
            aiohttp.ClientPayloadError("FAKE-DETAIL"), asyncio.TimeoutError("FAKE-DETAIL"),
        ):
            with self.subTest(content=content):
                error = await self.error_of(Answer(502, content))
                self.assertEqual((502, "", OWN_TEXT), (error.status, error.code, error.message))
                self.assertEqual(f"HTTP 502, code not known: {OWN_TEXT}", str(error))
                self.assertEqual((None, None), (error.__cause__, error.__context__))

    async def test_only_a_status_of_success_is_no_error(self):
        for status in (200, 201, 204):
            answer = Answer(status, "{}")
            self.assertIs(answer, await web_utils.ErrorAnswers().post_process(answer))
        for status in (300, 304, 400, 417, 429, 500, 599):
            self.assertEqual(status, (await self.error_of(Answer(status, "{}"))).status)

    async def test_a_code_with_a_secret_in_it_is_not_passed_on(self):
        """All but the last one have the form of a code."""
        key, secret, token = "FAKE_KEY_OF_LETTERS", "FAKE_SECRET_OF_LETTERS", "FAKE_TOKEN_OF_LETTERS"
        auth = WebullAuth(key, secret, token.lower())
        for code in (key, secret, token, f"NO_{token}_HERE", "FAKE_ACCOUNT_12345678"):
            with self.subTest(code=code):
                self.stand_in.refuse_next(CANCEL, 401, code)
                error = await self.refused(CANCEL, data=self.ids, auth=auth)
                self.assertEqual((401, "", OWN_TEXT), (error.status, error.code, error.message))
                self.assertNotIn(code, f"{error!r} {error}")
        self.stand_in.refuse_next(CANCEL, 401, "INVALID_TOKEN")
        self.assertEqual("INVALID_TOKEN", (await self.refused(CANCEL, data=self.ids, auth=auth)).code)

    async def test_a_code_with_the_account_of_a_request_in_it_is_not_passed_on(self):
        """The account has letters and underscores only here. So the code that names it has the form of a documented one."""
        async def code_of_the_error(answered: str, path: str, auth: WebullAuth, **sent) -> str:
            self.stand_in.refuse_next(path.partition("?")[0], 403, answered)
            error = await self.refused(path, auth=auth, **sent)
            self.assertEqual((403, OWN_TEXT), (error.status, error.message))
            self.assertEqual(f"HTTP 403, code {error.code or 'not known'}: {OWN_TEXT}", str(error))
            return error.code

        for account in ("FAKE_ACCOUNT", "fake_account"):
            ids = {**self.ids, "account_id": account}
            for path, sent in (
                (ORDER, {"params": ids}), (CANCEL, {"data": ids}), (f"{ORDER}?{urlencode(ids)}", {}),
            ):
                with self.subTest(account=account, path=path):
                    auth = WebullAuth(self.dialect.app_key, self.dialect.app_secret)
                    # This request is about another account. It shows that nothing but the account keeps the code back.
                    self.assertEqual("FAKE_ACCOUNT", await code_of_the_error("FAKE_ACCOUNT", ORDER, auth, params=self.ids))
                    for code in ("FAKE_ACCOUNT", "NO_FAKE_ACCOUNT_HERE"):
                        self.assertEqual("", await code_of_the_error(code, path, auth, **sent))
                    # A later request that does not name the account can be answered with it too.
                    self.assertEqual("", await code_of_the_error("FAKE_ACCOUNT", WebullDialect.ACCOUNTS_PATH, auth))
                    self.assertEqual(
                        "ACCOUNT_ACCESS_DENIED", await code_of_the_error("ACCOUNT_ACCESS_DENIED", path, auth, **sent))

    async def test_no_log_line_and_no_error_text_has_a_secret(self):
        """The errors of the stand-in have the key and the account in their text."""
        self.dialect.access_token = "FAKE-TOKEN-1"
        key, secret = self.dialect.app_key, self.dialect.app_secret
        auth, wrong_auth = WebullAuth(key, secret, "FAKE-TOKEN-1"), WebullAuth(key, "FAKE-SECRET-wrong", "FAKE-TOKEN-1")
        with self.assertLogs(level="DEBUG") as logs:
            logging.getLogger().debug("assertLogs fails without any line.")
            self.stand_in.refuse_next(CANCEL, 500, "INTERNAL_ERROR")
            errors = [
                await self.refused(CANCEL, data=self.ids, auth=auth),
                await self.refused(CANCEL, data=self.ids, auth=wrong_auth),
                await self.refused(ORDER, params={**self.ids, "client_order_id": "never placed"}, auth=auth),
                await self.refused(WebullDialect.SNAPSHOTS_PATH, params=self.ids, auth=auth),
            ]
        self.assertEqual([500, 401, 417, 501], [error.status for error in errors])
        texts = [*logs.output, *(f"{error!r} {error}" for error in errors)]
        values = [*self.stand_in.secrets(), "FAKE-SECRET-wrong"]
        for value in (key, secret, self.dialect.account_id, "FAKE-TOKEN-1", self.stand_in.requests[1].headers["x-signature"]):
            self.assertIn(value, values)
        for text in texts:
            for value in values:
                self.assertNotIn(value, text)
