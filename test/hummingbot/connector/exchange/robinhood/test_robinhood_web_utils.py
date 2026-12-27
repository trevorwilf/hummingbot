"""The constants, the addresses and what becomes of an answer with an error."""

import asyncio
import re
import unittest
from pathlib import Path
from test.hummingbot.connector.exchange.robinhood.robinhood_dialect import RobinhoodTestCase
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiohttp

from hummingbot.connector.exchange.robinhood import robinhood_constants as CONSTANTS, robinhood_web_utils as web_utils
from hummingbot.connector.utilities.polled_exchange.polled_errors import PolledRefusalError
from hummingbot.core.web_assistant.connections.data_types import RESTMethod
from hummingbot.logger.logger import HummingbotLogger

READS = (
    CONSTANTS.ACCOUNTS_PATH_URL, CONSTANTS.TRADING_PAIRS_PATH_URL, CONSTANTS.HOLDINGS_PATH_URL,
    CONSTANTS.BEST_BID_ASK_PATH_URL, CONSTANTS.ORDERS_PATH_URL)


class TestConstants(unittest.TestCase):
    def test_the_file_has_one_address_only(self):
        """The gate of the stack without a VPN lets through what stands in this file."""
        text = Path(CONSTANTS.__file__).read_text(encoding="utf-8")
        self.assertEqual(['"https://trading.robinhood.com"'], re.findall(r".\w+://[^\s\"']*.?", text))
        self.assertEqual(
            ["trading.robinhood.com"], re.findall(r"\b(?:[\w-]+\.)+(?:com|net|org|io|us|app|dev|co|trade)\b", text))
        self.assertEqual([], re.findall(r"\d+\.\d+\.\d+", text))
        self.assertEqual("https://trading.robinhood.com", CONSTANTS.REST_URL)

    def test_the_names_of_the_specification(self):
        self.assertEqual("robinhood", CONSTANTS.EXCHANGE_NAME)
        self.assertEqual((300, 60), (CONSTANTS.ROBINHOOD_LOOKUP_WINDOW, CONSTANTS.ROBINHOOD_UPDATE_OVERLAP))

    def test_the_addresses_of_the_requests(self):
        for path in (*READS, f"{CONSTANTS.ORDERS_PATH_URL}?symbol=A&symbol=B"):
            self.assertEqual(f"https://trading.robinhood.com{path}", web_utils.public_rest_url(path))
            self.assertEqual(f"https://trading.robinhood.com{path}", web_utils.private_rest_url(path, domain=""))


class TestLimits(RobinhoodTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.patch(HummingbotLogger, "notify")  # it would start the application to show that a limit is reached

    async def taken(self, limit_id: str) -> int:
        """How many more requests may be sent at once."""
        count = 0
        while self.throttler.execute_task(limit_id).within_capacity():
            await self.throttler.execute_task(limit_id).acquire()
            count += 1
        return count

    async def test_reads_and_placing_leave_room_for_cancels(self):
        self.assertEqual(40, await self.taken(CONSTANTS.BEST_BID_ASK_PATH_URL))
        self.assertEqual([0] * len(READS), [await self.taken(path) for path in READS])  # they share one pool
        self.assertEqual(20, await self.taken(CONSTANTS.PLACE_POOL))
        self.assertEqual(30, await self.taken(CONSTANTS.CANCEL_ORDER_PATH_URL))
        self.assertEqual(0, await self.taken(CONSTANTS.ACCOUNT_POOL))

    async def test_all_together_stay_under_the_documented_limit(self):
        self.assertEqual(90, await self.taken(CONSTANTS.CANCEL_ORDER_PATH_URL))
        for limit_id in (*READS, CONSTANTS.PLACE_POOL):
            self.assertEqual(0, await self.taken(limit_id), limit_id)

    async def test_every_read_counts_in_the_read_pool(self):
        for path in READS:
            await self.throttler.execute_task(path).acquire()
        self.assertEqual(40 - len(READS), await self.taken(CONSTANTS.READ_POOL))


class TestTheFactory(RobinhoodTestCase):
    async def test_it_has_the_throttler_and_the_signer_of_the_connector(self):
        self.assertIs(self.throttler, self.factory.throttler)
        self.assertIs(self.auth, self.factory.auth)

    async def test_one_request_is_sent_and_none_for_the_time(self):
        answer = await self.ask(CONSTANTS.ACCOUNTS_PATH_URL)
        self.assertEqual(self.dialect.account, answer["results"][0]["account_number"])
        self.assertEqual([CONSTANTS.ACCOUNTS_PATH_URL], [request.target for request in self.stand_in.requests])
        self.assertFalse(hasattr(web_utils, "get_current_server_time"))


class TestErrorAnswers(RobinhoodTestCase):
    async def refusal_of(self, request) -> PolledRefusalError:
        with self.assertRaises(PolledRefusalError) as caught:
            await request
        return caught.exception

    async def test_each_documented_error(self):
        for status, code, message in (
            (400, "validation_error", "Bad request"), (400, "client_error", "Bad request"), (401, "client_error", "Unauthorized"),
            (403, "client_error", "Forbidden"), (404, "client_error", "Not found"), (422, "client_error", "Unprocessable entity"),
            (429, "client_error", "Too many requests"), (500, "server_error", "Internal server error"),
            (503, "server_error", "Service unavailable"),
        ):
            for method in (RESTMethod.GET, RESTMethod.POST):
                with self.subTest(status=status, code=code, method=method):
                    self.stand_in.refuse_next(CONSTANTS.ORDERS_PATH_URL, status, code)
                    data = self.order() if method == RESTMethod.POST else None
                    error = await self.refusal_of(self.ask(self.orders_path(), data=data, method=method))
                    self.assertEqual((status, code, message), (error.status, error.code, error.message))
                    self.assertEqual(f"HTTP {status}, code {code}: {message}", str(error))
        self.assertEqual({}, self.stand_in.orders)

    async def test_a_caller_who_wants_to_see_errors_gets_the_same_one(self):
        self.stand_in.refuse_next(CONSTANTS.ACCOUNTS_PATH_URL, 403, "client_error")
        error = await self.refusal_of(self.ask(CONSTANTS.ACCOUNTS_PATH_URL, return_err=True))
        self.assertEqual((403, "client_error"), (error.status, error.code))

    async def test_a_status_and_a_type_that_are_not_documented(self):
        self.stand_in.refuse_next(CONSTANTS.ACCOUNTS_PATH_URL, 418, "a new type")
        error = await self.refusal_of(self.ask(CONSTANTS.ACCOUNTS_PATH_URL))
        self.assertEqual((418, "", "The documentation does not name this status"), (error.status, error.code, error.message))

    async def test_an_answer_of_another_form_has_no_code(self):
        """Something between here and Robinhood can answer too. That must not look like a refusal by Robinhood."""
        (processor,) = self.factory._rest_post_processors
        for text in (
            "<html>FAKE-DETAIL</html>", "", "[]", '"client_error"', '{"type": "client_error"}', '{"errors": []}',
            '{"type": "client_error", "errors": "FAKE-DETAIL"}', '{"type": ["client_error"], "errors": []}',
        ):
            with self.subTest(text):
                response = SimpleNamespace(status=400, text=AsyncMock(return_value=text))
                error = await self.refusal_of(processor.post_process(response))
                self.assertEqual((400, "", "Bad request"), (error.status, error.code, error.message))
                self.assertIsNone(error.__context__)  # the error of the JSON parser has the whole text

    async def test_the_status_counts_even_if_the_answer_breaks_off(self):
        (processor,) = self.factory._rest_post_processors
        for problem in (
            aiohttp.ClientPayloadError("FAKE-DETAIL"), ConnectionResetError("FAKE-DETAIL"), asyncio.TimeoutError(),
            UnicodeDecodeError("utf-8", b"FAKE-DETAIL", 0, 1, "FAKE-DETAIL"),
        ):
            with self.subTest(type(problem).__name__):
                response = SimpleNamespace(status=503, text=AsyncMock(side_effect=problem))
                error = await self.refusal_of(processor.post_process(response))
                self.assertEqual((503, ""), (error.status, error.code))
                self.assertIsNone(error.__context__)

    async def test_a_good_answer_is_left_alone(self):
        (processor,) = self.factory._rest_post_processors
        response = SimpleNamespace(status=201, text=AsyncMock(side_effect=AssertionError("nobody has to read it here")))
        self.assertIs(response, await processor.post_process(response))
