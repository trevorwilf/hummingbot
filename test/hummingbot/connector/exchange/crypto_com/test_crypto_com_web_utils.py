"""The constants, the addresses, and what becomes of an answer that is not a success."""

import json
import logging
import re
import unittest
from pathlib import Path
from test.hummingbot.connector.exchange.crypto_com.crypto_com_dialect import CryptoComDialect, CryptoComStandInTestCase
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiohttp

from hummingbot.connector.exchange.crypto_com import (
    crypto_com_constants as CONSTANTS,
    crypto_com_web_utils as web_utils,
)
from hummingbot.connector.exchange.crypto_com.crypto_com_auth import CryptoComAuth
from hummingbot.connector.utilities.polled_exchange.polled_errors import (
    PolledAnswerIncompleteError,
    PolledAuthError,
    PolledRefusalError,
)
from hummingbot.core.data_type.in_flight_order import OrderState
from hummingbot.core.web_assistant.web_assistants_factory import WebAssistantsFactory

CREATE, DETAIL = CONSTANTS.CREATE_ORDER_METHOD, CONSTANTS.ORDER_DETAIL_METHOD
PLACE_PATH, ORDER_PATH = CryptoComDialect.PLACE_PATH, CryptoComDialect.ORDER_PATH


class TestConstants(unittest.TestCase):
    def test_the_file_has_one_address_only(self):
        text = Path(CONSTANTS.__file__).read_text(encoding="utf-8")
        self.assertIn('\nREST_URL = "https://api.crypto.com/exchange/v1"\n', text)
        self.assertEqual(["https://api.crypto.com/exchange/v1"], re.findall(r"\w+://[^\"'\s]+", text))
        self.assertEqual(["api.crypto.com"], re.findall(r"[\w-]+\.crypto\.com", text, re.IGNORECASE))
        self.assertNotRegex(text, r"(?i)uat|sandbox|stream|3ona|exchange-developer")

    def test_the_methods_are_the_twelve_of_the_specification(self):
        methods = [value for name, value in vars(CONSTANTS).items() if name.endswith("_METHOD")]
        self.assertEqual(sorted((
            "private/create-order", "private/cancel-order", "private/get-order-detail", "private/get-open-orders",
            "private/get-order-history", "private/user-balance", "private/get-fee-rate", "private/get-instrument-fee-rate",
            "public/get-instruments", "public/get-book", "public/get-tickers", "private/get-trades")), sorted(methods))

    def test_the_other_values_are_the_ones_of_the_specification(self):
        self.assertEqual("crypto_com", CONSTANTS.EXCHANGE_NAME)
        self.assertEqual("CCY_PAIR", CONSTANTS.CRYPTO_COM_SPOT_INST_TYPE)
        self.assertEqual((2.0, 20), (CONSTANTS.CRYPTO_COM_BOOK_POLL_INTERVAL, CONSTANTS.CRYPTO_COM_BOOK_DEPTH))
        self.assertEqual((100, 60), (CONSTANTS.CRYPTO_COM_HISTORY_LIMIT, CONSTANTS.CRYPTO_COM_HISTORY_MARGIN))
        self.assertEqual("40401", CONSTANTS.CRYPTO_COM_NOT_FOUND_CODE)
        self.assertEqual({
            "PENDING": OrderState.OPEN, "NEW": OrderState.OPEN, "ACTIVE": OrderState.OPEN, "FILLED": OrderState.FILLED,
            "CANCELED": OrderState.CANCELED, "EXPIRED": OrderState.CANCELED, "REJECTED": OrderState.FAILED,
        }, CONSTANTS.ORDER_STATE)

    def test_the_budgets_are_the_ones_of_the_specification(self):
        self.assertEqual({
            "private/get-order-detail": (10, 1), "private/create-order": (5, 1), "private/cancel-order": (5, 1),
            "private/get-open-orders": (1, 1), "private/user-balance": (1, 1), "private/get-order-history": (1, 2),
            "public/get-instruments": (10, 1), "public/get-book": (10, 1), "public/get-tickers": (10, 1),
        }, {limit.limit_id: (limit.limit, limit.time_interval) for limit in CONSTANTS.RATE_LIMITS})
        self.assertEqual([], [limit.limit_id for limit in CONSTANTS.RATE_LIMITS if limit.linked_limits or limit.weight != 1])

    def test_no_budget_is_above_what_the_documentation_allows(self):
        documented = {
            "private/create-order": (15, 0.1), "private/cancel-order": (15, 0.1), "private/get-order-detail": (30, 0.1),
            "private/get-order-history": (1, 1), "private/get-open-orders": (3, 0.1), "private/user-balance": (3, 0.1),
            "public/get-instruments": (100, 1), "public/get-book": (100, 1), "public/get-tickers": (100, 1)}
        for limit in CONSTANTS.RATE_LIMITS:
            with self.subTest(method=limit.limit_id):
                requests, seconds = documented[limit.limit_id]
                # All of a budget can go out at once. So it has to fit into the shortest time that the exchange looks at.
                self.assertGreaterEqual(limit.time_interval, seconds)
                self.assertLessEqual(limit.limit, requests)

    def test_no_code_that_leaves_an_order_possible_counts_as_a_refusal(self):
        refusals = CONSTANTS.CRYPTO_COM_PLACE_REFUSAL_CODES
        for code in ("0", "204", "205", "224", "40006", "40401", "40801", "42901", "43012", "50001", "120009", "130008"):
            with self.subTest(code=code):
                self.assertNotIn(code, refusals)
        self.assertEqual(set(), refusals - set(CONSTANTS.CODE_NAMES))


class TestAddresses(unittest.TestCase):
    def test_a_method_is_the_end_of_its_address(self):
        self.assertEqual("https://api.crypto.com/exchange/v1/private/create-order", web_utils.private_rest_url(CREATE))
        self.assertEqual(
            "https://api.crypto.com/exchange/v1/public/get-book", web_utils.public_rest_url(CONSTANTS.BOOK_METHOD, domain="any"))


class TestCheckAnswer(unittest.TestCase):
    def test_the_code_for_success_can_be_a_number_or_a_text(self):
        for code in (0, "0"):
            with self.subTest(code=code):
                self.assertIsNone(web_utils.check_answer(200, {"code": code, "result": {}}))

    def test_each_other_code_is_a_refusal_with_status_code_and_the_documented_name(self):
        for status, code, name in (
            (200, 40401, "NOT_FOUND"), (400, 204, "DUPLICATE_CLORDID"), (401, 40101, "UNAUTHORIZED"),
            (429, 42901, "TOO_MANY_REQUESTS"), (500, 306, "INSUFFICIENT_AVAILABLE_BALANCE"),
        ):
            for given in (code, str(code)):
                with self.subTest(code=given), self.assertRaises(PolledRefusalError) as caught:
                    web_utils.check_answer(status, {"code": given, "message": "FAKE-KEY", "original": "FAKE-SIGNATURE"})
                error = caught.exception
                self.assertEqual((status, str(code), name), (error.status, error.code, error.message))
                self.assertEqual(f"HTTP {status}, code {code}: {name}", str(error))

    def test_a_code_that_nobody_knows_is_a_refusal_too_and_its_message_is_not_repeated(self):
        for code in (99999, "-1", "00"):
            with self.subTest(code=code), self.assertRaises(PolledRefusalError) as caught:
                web_utils.check_answer(200, {"code": code, "message": "FAKE-KEY"})
            self.assertEqual(str(code), caught.exception.code)
            self.assertNotIn("FAKE-KEY", str(caught.exception))

    def test_a_success_with_the_http_status_of_an_error_is_none(self):
        for status in (400, 500):
            for code in (0, "0"):
                with self.subTest(status=status, code=code), self.assertRaises(PolledAnswerIncompleteError) as caught:
                    web_utils.check_answer(status, {"code": code, "result": {}})
                self.assertIn(str(status), str(caught.exception))


class TestAnswerThatCannotBeRead(CryptoComStandInTestCase):
    async def error_of(self, status, **text) -> Exception:
        response = SimpleNamespace(status=status, text=AsyncMock(**text))
        with self.assertRaises((PolledAnswerIncompleteError, PolledRefusalError)) as caught:
            await web_utils.CryptoComAnswerCheck().post_process(response)
        return caught.exception

    async def test_nothing_is_concluded_from_it_and_nothing_of_it_is_kept(self):
        undecodable = UnicodeDecodeError("utf-8", b"FAKE-KEY\xff", 8, 9, "invalid start byte")
        for text in (
            {"return_value": "<html>FAKE-KEY</html>"}, {"return_value": ""}, {"return_value": '["FAKE-KEY"]'},
            {"return_value": '{"message": "FAKE-KEY"}'}, {"return_value": '{"code": "FAKE-KEY"}'},
            {"return_value": '{"code": null}'}, {"return_value": '{"code": false}'}, {"return_value": '{"code": 0.0}'},
            {"side_effect": undecodable},
        ):
            with self.subTest(text=text):
                error = await self.error_of(200, **text)
                self.assertIsInstance(error, PolledAnswerIncompleteError)
                refusal = await self.error_of(502, **text)
                self.assertIsInstance(refusal, PolledRefusalError)
                self.assertEqual((502, ""), (refusal.status, refusal.code))
                for each in (error, refusal):
                    self.assertNotIn("FAKE-KEY", repr(vars(each)) + repr(each))
                    self.assertIsNone(each.__context__)  # the error of the parser has the whole text


class TestAnswersOnTheWire(CryptoComStandInTestCase):
    async def test_the_code_0_is_a_success_as_number_and_as_text(self):
        await self.place("A")
        for code in (0, "0"):
            with self.subTest(code=code):
                self.stand_in.change_next_answer(ORDER_PATH, code=code)
                answer = await self.ask(DETAIL, {"client_oid": "A"})
                self.assertIs(type(code), type(answer["code"]))
                self.assertEqual("A", answer["result"]["client_oid"])

    async def test_an_error_leaves_no_key_and_no_signature_in_any_log_line_or_error_text(self):
        for status, code in ((401, "40101"), (429, "42901"), (500, "50001"), (200, "40401")):
            with self.subTest(code=code):
                self.stand_in.refuse_next(PLACE_PATH, status, code)
                with self.assertLogs(level="DEBUG") as logs:
                    with self.assertRaises(PolledRefusalError) as caught:
                        await self.place("A")
                    error = caught.exception
                    # This is how the loops of the base class log an error.
                    logging.getLogger("crypto_com_test").warning(f"It failed. Error: {error}", exc_info=error)
                self.assertEqual((status, code), (error.status, error.code))
                self.assertIsNone(error.__context__)
                kept = "\n".join((*logs.output, str(error), repr(error), repr(vars(error))))
                known = self.stand_in.secrets()
                self.assertIn(json.loads(self.stand_in.requests[-1].body)["sig"], known)
                self.assertEqual([], [secret for secret in known if secret in kept])

    async def test_without_the_check_the_web_layer_would_repeat_key_and_signature(self):
        """So the test above looks at an answer that has them, and it can fail."""
        unchecked = WebAssistantsFactory(
            throttler=web_utils.create_throttler(), auth=CryptoComAuth(self.dialect.key, self.dialect.secret))
        self.stand_in.refuse_next(PLACE_PATH, 401, "40101")
        with self.assertRaises(IOError) as caught:
            await self.ask(CREATE, {"client_oid": "A"}, factory=unchecked)
        self.assertIn(self.dialect.key, str(caught.exception))
        self.assertIn(json.loads(self.stand_in.requests[-1].body)["sig"], str(caught.exception))

    async def test_an_answer_that_is_lost_is_not_a_refusal(self):
        self.stand_in.lose_next_answer(PLACE_PATH, is_closed=True)
        with self.assertRaises(aiohttp.ClientError):
            await self.place("A")
        self.assertEqual(["A"], list(self.stand_in.orders))
        self.assertEqual(1, len(self.stand_in.requests_for(PLACE_PATH)))


class TestRequestsOnTheWire(CryptoComStandInTestCase):
    async def test_a_public_method_needs_no_keys_and_sends_none(self):
        self.dialect.results[CryptoComDialect.TICKERS_PATH] = {"made up": "by this test"}
        for auth in (CryptoComAuth("", ""), CryptoComAuth(self.dialect.key, self.dialect.secret)):
            answer = await self.ask(
                CONSTANTS.TICKERS_METHOD, {"instrument_name": "COIN_USD"}, factory=web_utils.build_api_factory(auth=auth))
            self.assertEqual({"made up": "by this test"}, answer["result"])
            request = self.stand_in.requests[-1]
            self.assertEqual(("GET", "instrument_name=COIN_USD", b""), (request.method, request.query, request.body))
            self.assertNotIn(self.dialect.key, str(request.headers))

    async def test_every_request_says_that_it_is_json(self):
        self.dialect.results[CryptoComDialect.TICKERS_PATH] = {}
        await self.ask(CONSTANTS.TICKERS_METHOD)
        await self.place("A")
        self.assertEqual(["application/json"] * 2, [request.headers["Content-Type"] for request in self.stand_in.requests])

    async def test_without_keys_no_private_request_leaves(self):
        with self.assertRaises(PolledAuthError):
            await self.ask(
                CONSTANTS.USER_BALANCE_METHOD, factory=web_utils.build_api_factory(auth=CryptoComAuth("", "")))
        self.assertEqual([], self.stand_in.requests)

    async def test_a_method_that_this_connector_does_not_call_does_not_leave_either(self):
        for method in (CONSTANTS.TRADES_METHOD, CONSTANTS.FEE_RATE_METHOD, CONSTANTS.INSTRUMENT_FEE_RATE_METHOD):
            with self.subTest(method=method), self.assertRaises(Exception):
                await self.ask(method)
        self.assertEqual([], self.stand_in.requests)
