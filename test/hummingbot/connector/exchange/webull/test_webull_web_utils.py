"""The address, the paths and the budgets of Webull, and what becomes of an answer that is an error."""

import asyncio
import json
import logging
import re
import unittest
from pathlib import Path
from test.hummingbot.connector.exchange.webull.test_webull_dialect import WebullStandInTestCase
from test.hummingbot.connector.exchange.webull.webull_dialect import WebullDialect
from typing import Union

import aiohttp

from hummingbot.connector.exchange.webull import webull_constants as CONSTANTS, webull_web_utils as web_utils
from hummingbot.connector.exchange.webull.webull_auth import WebullAuth
from hummingbot.connector.utilities.polled_exchange.polled_errors import PolledRefusalError

ORDER, CANCEL = WebullDialect.ORDER_PATH, WebullDialect.CANCEL_PATH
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
        throttler = web_utils.build_api_factory().throttler
        for path in WebullDialect.PATHS:
            self.assertEqual(path, throttler.get_related_limits(path)[0].limit_id)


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

    async def test_an_error_that_cannot_be_read_keeps_its_status_and_has_no_code(self):
        for content in (
            "", "<html>FAKE-DETAIL</html>", "null", "5", "[]", '"FAKE-DETAIL"', "{}", '{"code": "FAKE_DETAIL"}',
            '{"error_code": 5}', '{"error_code": null}', '{"error_code": ["FAKE_DETAIL"]}', '{"error_code": "key FAKE-DETAIL"}',
            '{"error_code": "FAKE-DETAIL"}', '{"error_code": "12345678"}', json.dumps({"error_code": "A" * 65}),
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
