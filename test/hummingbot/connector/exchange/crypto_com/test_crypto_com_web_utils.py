"""The constants, the addresses, and what becomes of an answer that is not a success."""

import asyncio
import json
import logging
import math
import re
import traceback
import unittest
from collections import Counter
from decimal import Decimal
from pathlib import Path
from test.hummingbot.connector.exchange.crypto_com.crypto_com_dialect import CryptoComDialect, CryptoComStandInTestCase
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import aiohttp
from setuptools import find_packages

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
from hummingbot.core.api_throttler import async_request_context_base, async_throttler
from hummingbot.core.api_throttler.async_throttler import AsyncThrottler
from hummingbot.core.data_type.in_flight_order import OrderState
from hummingbot.core.web_assistant.connections.data_types import RESTResponse
from hummingbot.core.web_assistant.web_assistants_factory import WebAssistantsFactory

CREATE, DETAIL = CONSTANTS.CREATE_ORDER_METHOD, CONSTANTS.ORDER_DETAIL_METHOD
PLACE_PATH, ORDER_PATH = CryptoComDialect.PLACE_PATH, CryptoComDialect.ORDER_PATH

# All codes that docs/crypto_com/common_reference.md has under HTTP 500, and 50001, which it has under HTTP 400.
CODES_OF_HTTP_500 = set("""
    201 203 205 206 210 211 212 214 215 216 217 219 301 302 303 304 305 306 307 309 310 311 312 313 316 317 320 321 406 407 409
    410 411 412 415 501 604 605 606 613 614 615 616 617 618 619 620 43003 43004 43005 50001 120009 130008""".split())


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
        self.assertEqual(set(), refusals & CODES_OF_HTTP_500)
        self.assertEqual(set(), refusals - set(CONSTANTS.CODE_NAMES))

    def test_the_setup_finds_the_connector(self):
        """From the source everything can be imported without this file too. Only the installed package would lack the connector."""
        folder = Path(CONSTANTS.__file__).parent
        self.assertTrue((folder / "__init__.py").is_file())
        packages = find_packages(str(folder.parents[3]), include=["hummingbot", "hummingbot.*"])  # as in setup.py
        self.assertIn("hummingbot.connector.exchange.crypto_com", packages)


class TestAddresses(unittest.TestCase):
    def test_a_method_is_the_end_of_its_address(self):
        self.assertEqual("https://api.crypto.com/exchange/v1/private/create-order", web_utils.private_rest_url(CREATE))
        self.assertEqual(
            "https://api.crypto.com/exchange/v1/public/get-book", web_utils.public_rest_url(CONSTANTS.BOOK_METHOD, domain="any"))


class TestCheckAnswer(unittest.TestCase):
    @staticmethod
    def check_code(status, answer):
        """For the checks of the code itself, the answer belongs to the signed request."""
        return web_utils.check_answer(status, {"id": 1, "method": CREATE, **answer}, request=("1", CREATE))

    def test_the_signed_request_is_matched_before_its_answer_is_used(self):
        for status, code, method in (
            (200, 0, CREATE), (400, 213, CREATE), (200, 40401, DETAIL), (200, 40101, DETAIL), (200, 42901, DETAIL),
        ):
            request = ("1", method)
            with self.assertRaises(PolledAnswerIncompleteError):
                web_utils.check_answer(status, {"id": 1, "method": method, "code": code})
            for fields in (
                {"method": method}, {"id": 1}, {}, {"id": 1, "method": None}, {"id": 1, "method": method.upper()},
                {"id": "1", "method": CONSTANTS.CANCEL_ORDER_METHOD}, {"id": 1, "method": ["wrong"]},
                *({"id": value, "method": method} for value in (2, "2", -1, "01", True, Decimal("1.0"), None, [], {})),
            ):
                with self.subTest(code=code, fields=fields), self.assertRaises(PolledAnswerIncompleteError) as caught:
                    web_utils.check_answer(status, {"code": code, **fields}, request=request)
                self.assertEqual("The id or method of the answer does not match the signed request.", str(caught.exception))
            for value in (1, "1"):
                answer = {"id": value, "method": method, "code": code}
                if code == 0:
                    self.assertIsNone(web_utils.check_answer(status, answer, request=request))
                else:
                    with self.assertRaises(PolledRefusalError) as caught:
                        web_utils.check_answer(status, answer, request=request)
                    self.assertEqual((status, str(code)), (caught.exception.status, caught.exception.code))

    def test_a_missing_or_unreadable_code_does_not_hide_a_mismatched_answer(self):
        for status in (200, 400):
            for fields in ({"id": 2, "method": CREATE}, {"id": 1, "method": DETAIL, "code": None}):
                with self.subTest(status=status, fields=fields):
                    with self.assertRaisesRegex(PolledAnswerIncompleteError, "does not match the signed request"):
                        web_utils.check_answer(status, fields, request=("1", CREATE))

    def test_the_code_for_success_can_be_a_number_or_a_text(self):
        for code in (0, "0"):
            with self.subTest(code=code):
                self.assertIsNone(self.check_code(200, {"code": code, "result": {}}))

    def test_each_other_code_is_a_refusal_with_status_code_and_the_documented_name(self):
        for status, code, name in (
            (200, 40401, "NOT_FOUND"), (400, 204, "DUPLICATE_CLORDID"), (401, 40101, "UNAUTHORIZED"),
            (429, 42901, "TOO_MANY_REQUESTS"), (500, 306, "INSUFFICIENT_AVAILABLE_BALANCE"),
        ):
            for given in (code, str(code)):
                with self.subTest(code=given), self.assertRaises(PolledRefusalError) as caught:
                    self.check_code(status, {"code": given, "message": "FAKE-KEY", "original": "FAKE-SIGNATURE"})
                error = caught.exception
                self.assertEqual((status, str(code), name), (error.status, error.code, error.message))
                self.assertEqual(f"HTTP {status}, code {code}: {name}", str(error))

    def test_a_code_that_nobody_knows_is_a_refusal_too_and_its_message_is_not_repeated(self):
        for code in (99999, "-1", "00"):
            with self.subTest(code=code), self.assertRaises(PolledRefusalError) as caught:
                self.check_code(200, {"code": code, "message": "FAKE-KEY"})
            self.assertEqual(str(code), caught.exception.code)
            self.assertNotIn("FAKE-KEY", str(caught.exception))

    def test_a_code_can_have_as_many_digits_as_an_int(self):
        for code in (1000000000, "1000000000", 2147483647, -2147483648):
            for status in (200, 400):
                with self.subTest(code=code, status=status), self.assertRaises(PolledRefusalError) as caught:
                    self.check_code(status, {"code": code})
                self.assertEqual((status, str(code)), (caught.exception.status, caught.exception.code))
        # A longer one is no int. It can be anything, so no text has it.
        with self.assertRaises(PolledAnswerIncompleteError) as caught:
            self.check_code(200, {"code": "12345678901"})
        self.assertNotIn("12345678901", str(caught.exception))

    def test_a_success_with_the_http_status_of_an_error_is_none(self):
        for status in (400, 500):
            for code in (0, "0"):
                with self.subTest(status=status, code=code), self.assertRaises(PolledAnswerIncompleteError) as caught:
                    self.check_code(status, {"code": code, "result": {}})
                self.assertIn(str(status), str(caught.exception))

    def test_an_error_that_can_end_an_order_counts_only_without_a_result(self):
        """Only a matching answer can prove a refusal. Even then the code cannot come with a result."""
        for status, code, method, other in (
            (200, 40401, DETAIL, CONSTANTS.CANCEL_ORDER_METHOD), (400, 213, CREATE, DETAIL), (400, "308", CREATE, DETAIL),
        ):
            for named in ({}, {"method": None}, {"method": method}, {"method": other}, {"method": "FAKE-ID"}):
                for more, is_documented in (
                    ({}, True), ({"result": None}, True), ({"result": {"client_oid": "FAKE-ID"}}, False),
                    ({"result": {}}, False), ({"result": []}, False), ({"result": "FAKE-ID"}, False),
                ):
                    matches = named.get("method") == method
                    expected = PolledRefusalError if matches and is_documented else PolledAnswerIncompleteError
                    with self.subTest(code=code, named=named, more=more), self.assertRaises(expected) as caught:
                        web_utils.check_answer(status, {"id": 1, "code": code, **named, **more}, request=("1", method))
                    if matches:
                        self.assertIn(str(code), str(caught.exception))
                    else:
                        self.assertIn("does not match the signed request", str(caught.exception))
                        self.assertNotIn(str(code), str(caught.exception))
                    self.assertNotIn("FAKE-ID", str(caught.exception))

    def test_an_error_that_ends_no_order_keeps_its_meaning_whatever_comes_with_it(self):
        """
        Otherwise nobody would wait after too many requests, or stop new orders after a refusal of the key. The codes from the
        second line on would end an order with their documented HTTP status, or say success. With another status they do not.
        """
        for status, code in (
            (400, "42901"), (401, "40101"), (400, "204"), (500, "50001"),
            (401, "40401"), (401, "213"), (401, "0"), (429, "40401"), (429, "213"), (500, "40401"), (500, "213"),
            (400, "40401"), (404, "40401"), (200, "213"), (403, "40401"), (403, "213"), (403, "0"),
        ):
            with self.subTest(status=status, code=code), self.assertRaises(PolledRefusalError) as caught:
                self.check_code(status, {"code": code, "method": CREATE, "result": {}})
            self.assertEqual((status, code), (caught.exception.status, caught.exception.code))

    def test_only_a_signed_request_can_have_a_key_that_is_refused(self):
        """For a public method HTTP 403 has no meaning of its own, and no error says anything about a key."""
        no_name = "The exchange answered with an error that has no name here."
        the_key = "The exchange refuses the key, the signature, the internet address or the kind of user."
        for status in (401, 403):
            for code, is_signed, message in (
                ("40103", False, "IP_ILLEGAL"), ("40103", True, "IP_ILLEGAL"), ("99999", False, no_name),
                ("99999", True, the_key),
            ):
                with self.subTest(status=status, code=code, is_signed=is_signed):
                    with self.assertRaises(PolledRefusalError) as caught:
                        web_utils.check_answer(status, {"code": code}, is_signed)
                    error = caught.exception
                    self.assertEqual((status, code, message), (error.status, error.code, error.message))
        for status, is_signed, expected in (
            (401, False, PolledRefusalError), (401, True, PolledRefusalError), (403, False, PolledAnswerIncompleteError),
            (403, True, PolledRefusalError),
        ):
            with self.subTest(status=status, is_signed=is_signed), self.assertRaises(expected):
                web_utils.check_answer(status, {"code": "0", "result": {}}, is_signed)


class TestAnswerThatCannotBeRead(CryptoComStandInTestCase):
    async def error_of(self, status, **text) -> Exception:
        response = RESTResponse(SimpleNamespace(status=status, method="POST", text=AsyncMock(**text)))
        with self.assertRaises((PolledAnswerIncompleteError, PolledRefusalError)) as caught:
            await web_utils.CryptoComAnswerCheck().post_process(response)
        return caught.exception

    async def test_nobody_reads_the_body_if_the_status_says_that_the_key_is_refused(self):
        """The key goes with each POST and with no GET. So the answer to a GET is read, whatever its status is."""
        for method, status, is_read in (
            ("POST", 401, False), ("POST", 403, False), ("POST", 400, True), ("POST", 404, True), ("POST", 500, True),
            ("GET", 401, True), ("GET", 403, True), ("GET", 500, True),
        ):
            with self.subTest(method=method, status=status):
                if method == "POST":
                    web_utils.SIGNED_REQUEST.set(("1", CREATE))
                answer = SimpleNamespace(
                    status=status, method=method, close=Mock(),
                    text=AsyncMock(return_value=json.dumps({"id": 1, "method": CREATE, "code": 40101})))
                with self.assertRaises(PolledRefusalError) as caught:
                    await web_utils.CryptoComAnswerCheck().post_process(RESTResponse(answer))
                self.assertEqual((status, "40101" if is_read else ""), (caught.exception.status, caught.exception.code))
                self.assertEqual((is_read, not is_read), (answer.text.called, answer.close.called))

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
    def factory_without_this_connector(self) -> WebAssistantsFactory:
        """What the web layer does by itself. A test needs it to show that it can fail."""
        return WebAssistantsFactory(
            throttler=AsyncThrottler(CONSTANTS.RATE_LIMITS), auth=CryptoComAuth(self.dialect.key, self.dialect.secret))

    async def test_a_fraction_is_not_rounded_on_its_way(self):
        self.dialect.results[CryptoComDialect.BALANCES_PATH] = {"available": 0.1}
        available = (await self.ask(CONSTANTS.USER_BALANCE_METHOD))["result"]["available"]
        self.assertEqual((Decimal, Decimal("0.1")), (type(available), available))
        # The stand-in cannot write more digits than a float has, so this text does not come from it.
        web_utils.SIGNED_REQUEST.set(("1", CONSTANTS.USER_BALANCE_METHOD))
        text = '{"id": 1, "method": "private/user-balance", "code": 0, "result": {"available": 0.99999999999999999}}'
        self.assertEqual(1, json.loads(text)["result"]["available"])  # a float is more than there is
        response = RESTResponse(SimpleNamespace(status=200, method="POST", text=AsyncMock(return_value=text)))
        answer = await (await web_utils.CryptoComAnswerCheck().post_process(response)).json()
        self.assertEqual(Decimal("0.99999999999999999"), answer["result"]["available"])

    async def test_without_this_connector_a_redirect_would_place_the_order_with_a_second_request(self):
        """So the two tests below look at one that somebody can follow."""
        self.stand_in.redirect_next(PLACE_PATH, 307)
        await self.place("A", factory=self.factory_without_this_connector())
        self.assertEqual(["POST", "POST"], [request.method for request in self.stand_in.requests_for(PLACE_PATH)])
        self.assertEqual(["A"], list(self.stand_in.orders))

    async def place_and_learn_nothing(self):
        asked = len(self.stand_in.requests)
        with self.assertRaises(PolledAnswerIncompleteError):
            await self.place("A")
        self.assertEqual(asked + 1, len(self.stand_in.requests))
        self.assertEqual({}, self.stand_in.orders)

    async def test_a_redirect_is_not_followed(self):
        for status in (301, 302, 303, 307, 308):
            with self.subTest(status=status):
                self.stand_in.redirect_next(PLACE_PATH, status)
                await self.place_and_learn_nothing()

    async def test_a_redirect_says_nothing_whatever_its_code_is(self):
        for code in ("0", "213"):  # a success, and a refusal that would prove that there is no order
            with self.subTest(code=code):
                self.stand_in.refuse_next(PLACE_PATH, 307, code)
                await self.place_and_learn_nothing()

    async def test_an_http_500_is_never_a_refusal_because_the_order_can_exist(self):
        for code in ("306", "309", "312", "313", "321", "415", "43005"):
            with self.subTest(code=code):
                self.stand_in.refuse_next(PLACE_PATH, 500, code, is_carried_out=True)
                with self.assertRaises(PolledRefusalError) as caught:
                    # Each with a budget of its own, so that none has to wait.
                    await self.place(f"A{code}", factory=self.new_factory())
                self.assertEqual((500, code), (caught.exception.status, caught.exception.code))
                self.assertIn(f"A{code}", self.stand_in.orders)
                self.assertNotIn(caught.exception.code, CONSTANTS.CRYPTO_COM_PLACE_REFUSAL_CODES)

    async def test_the_code_0_is_a_success_as_number_and_as_text(self):
        await self.place("A")
        for code in (0, "0"):
            with self.subTest(code=code):
                self.stand_in.change_next_answer(ORDER_PATH, code=code)
                answer = await self.ask(DETAIL, {"client_oid": "A"})
                self.assertIs(type(code), type(answer["code"]))
                self.assertEqual("A", answer["result"]["client_oid"])

    async def test_concurrent_signed_requests_each_have_their_own_answer(self):
        self.dialect.results[CryptoComDialect.BALANCES_PATH] = {}
        answers = await asyncio.gather(self.place("A"), self.place("B"), self.ask(CONSTANTS.USER_BALANCE_METHOD))
        sent = [json.loads(request.body) for request in self.stand_in.requests]
        self.assertEqual(3, len({request["id"] for request in sent}))
        self.assertCountEqual(
            [(request["id"], request["method"], request["params"].get("client_oid")) for request in sent],
            [(str(answer["id"]), answer["method"], answer["result"].get("client_oid")) for answer in answers])

    async def test_public_answers_are_not_compared_with_a_signed_request(self):
        self.stand_in.drop_next_request(PLACE_PATH, is_closed=True)
        with self.assertRaises(aiohttp.ClientError):
            await self.place("A")
        self.stand_in.change_next_answer(CryptoComDialect.TICKERS_PATH, id=-1, method=None)
        self.assertEqual(0, (await self.ask(CONSTANTS.TICKERS_METHOD))["code"])
        self.assertEqual("B", (await self.place("B"))["result"]["client_oid"])

    async def test_an_error_leaves_no_key_and_no_signature_in_any_log_line_or_error_text(self):
        # With HTTP 401 and 403 nobody reads the body, so the error does not have the code.
        for status, code, known_code in (
            (401, "40101", ""), (403, "40101", ""), (429, "42901", "42901"), (500, "50001", "50001"), (200, "40401", "40401"),
        ):
            with self.subTest(status=status, code=code):
                self.stand_in.refuse_next(PLACE_PATH, status, code)
                with self.assertLogs(level="DEBUG") as logs:
                    with self.assertRaises(PolledRefusalError) as caught:
                        await self.place("A")
                    error = caught.exception
                    # This is how the loops of the base class log an error.
                    logging.getLogger("crypto_com_test").warning(f"It failed. Error: {error}", exc_info=error)
                self.assertEqual((status, known_code), (error.status, error.code))
                self.assertIsNone(error.__context__)
                kept = "\n".join((*logs.output, str(error), repr(error), repr(vars(error))))
                known = self.stand_in.secrets()
                self.assertIn(json.loads(self.stand_in.requests[-1].body)["sig"], known)
                self.assertEqual([], [secret for secret in known if secret in kept])

    async def test_the_error_of_a_public_method_keeps_its_code_also_with_http_401_and_403(self):
        """Nobody has sent a key there, so the status alone does not say what is wrong."""
        path, method = CryptoComDialect.TICKERS_PATH, CONSTANTS.TICKERS_METHOD
        for status in (401, 403):
            with self.subTest(status=status):
                self.stand_in.refuse_next(path, status, "40103")
                with self.assertRaises(PolledRefusalError) as caught:
                    await self.ask(method)
                self.assertEqual(f"HTTP {status}, code 40103: IP_ILLEGAL", str(caught.exception))
                self.stand_in.refuse_next(path, status, "40103", is_broken_off=True)
                with self.assertRaises(aiohttp.ClientError):  # what has arrived says nothing
                    await self.ask(method)
        self.stand_in.refuse_next(path, 403, "0")
        with self.assertRaises(PolledAnswerIncompleteError):
            await self.ask(method)

    async def test_without_the_check_the_web_layer_would_repeat_key_and_signature(self):
        """So the test above looks at an answer that has them, and it can fail."""
        self.stand_in.refuse_next(PLACE_PATH, 401, "40101")
        with self.assertRaises(IOError) as caught:
            await self.ask(CREATE, {"client_oid": "A"}, factory=self.factory_without_this_connector())
        self.assertIn(self.dialect.key, str(caught.exception))
        self.assertIn(json.loads(self.stand_in.requests[-1].body)["sig"], str(caught.exception))

    async def test_the_traceback_of_an_error_does_not_lead_to_the_answer(self):
        """
        assertRaises takes the traceback away, so the error is caught by hand. The account is in the text of the answer and
        never in a request: the web layer itself keeps the request that it sent, and that one has key and signature too.
        """
        self.stand_in.refuse_next(PLACE_PATH, 401, "40101")
        self.stand_in.refuse_next(PLACE_PATH, 200, "40401")
        self.stand_in.change_next_answer(PLACE_PATH, code=None, message=self.dialect.account)
        self.stand_in.change_next_answer(PLACE_PATH, id=self.dialect.account, method=self.dialect.key)
        for expected in (PolledRefusalError, PolledRefusalError, PolledAnswerIncompleteError, PolledAnswerIncompleteError):
            caught = None
            try:
                await self.place("A")
            except (PolledRefusalError, PolledAnswerIncompleteError) as error:
                caught = error
            with self.subTest(expected=expected):
                self.assertIs(expected, type(caught))
                frames = {
                    frame.f_code.co_name: dict(frame.f_locals) for frame, _ in traceback.walk_tb(caught.__traceback__)
                    if frame.f_globals["__name__"].startswith("hummingbot.")}
                self.assertIn("check_answer", frames)
                # The frames do keep what they had, so there is something to look at.
                self.assertIsInstance(frames["post_process"]["response"], RESTResponse)
                self.assertIsInstance(frames["call"]["resp"], RESTResponse)
                for function, values in frames.items():
                    for name, value in values.items():
                        with self.subTest(function=function, name=name):
                            if isinstance(value, RESTResponse):
                                self.assertIsNone(value._aiohttp_response)
                            else:
                                self.assertNotIn(self.dialect.account, repr(value))

    async def test_an_answer_that_is_lost_is_not_a_refusal(self):
        self.stand_in.lose_next_answer(PLACE_PATH, is_closed=True)
        with self.assertRaises(aiohttp.ClientError):
            await self.place("A")
        self.assertEqual(["A"], list(self.stand_in.orders))
        self.assertEqual(1, len(self.stand_in.requests_for(PLACE_PATH)))


class TestRequestsOnTheWire(CryptoComStandInTestCase):
    async def test_a_public_method_needs_no_keys_and_sends_none(self):
        self.dialect.results[CryptoComDialect.TICKERS_PATH] = {"made up": "by this test"}
        for factory in (self.new_factory(crypto_com_api_key="", crypto_com_secret_key=""), self.factory):
            answer = await self.ask(CONSTANTS.TICKERS_METHOD, {"instrument_name": "COIN_USD"}, factory=factory)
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
        for empty in (("crypto_com_api_key", "crypto_com_secret_key"), ("crypto_com_api_key",), ("crypto_com_secret_key",)):
            with self.subTest(empty=empty), self.assertRaises(PolledAuthError):
                await self.ask(CONSTANTS.USER_BALANCE_METHOD, factory=self.new_factory(**dict.fromkeys(empty, "")))
        self.assertEqual([], self.stand_in.requests)

    async def test_a_method_that_this_connector_does_not_call_does_not_leave_either(self):
        for method in (CONSTANTS.TRADES_METHOD, CONSTANTS.FEE_RATE_METHOD, CONSTANTS.INSTRUMENT_FEE_RATE_METHOD):
            with self.subTest(method=method), self.assertRaises(Exception):
                await self.ask(method)
        self.assertEqual([], self.stand_in.requests)


class TestBudgetsOnTheWire(CryptoComStandInTestCase):
    """The clock of the budgets stands still until a test moves it. So a budget that is used up stays so."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.now = 1_000_000.0
        for module in (async_request_context_base, async_throttler):
            self.patch(module, "time", SimpleNamespace(time=lambda: self.now))
        # The throttler tells the window of the bot about a budget that is used up. There is no window here.
        self.patch(async_request_context_base.AsyncRequestContextBase, "_last_max_cap_warning_ts", math.inf)
        for limit in CONSTANTS.RATE_LIMITS:
            self.dialect.results[f"{CryptoComDialect.ROOT}/{limit.limit_id}"] = {"made up": "by this test"}

    def sent(self):
        return dict(Counter(request.path.removeprefix(f"{CryptoComDialect.ROOT}/") for request in self.stand_in.requests))

    async def assert_held_back(self, requests):
        done, _ = await asyncio.wait(requests, timeout=0.2)  # a request to this computer takes a few milliseconds
        self.assertEqual(set(), done)

    async def test_a_used_up_budget_holds_back_its_own_method_and_never_a_cancel(self):
        cancel = CONSTANTS.CANCEL_ORDER_METHOD
        others = {limit.limit_id: limit.limit for limit in CONSTANTS.RATE_LIMITS
                  if limit.limit_id.startswith("private/") and limit.limit_id != cancel}
        for method, number in others.items():
            for _ in range(number):
                await asyncio.wait_for(self.ask(method), timeout=5)
        held_back = [asyncio.ensure_future(self.ask(method)) for method in others]
        await self.assert_held_back(held_back)
        for _ in range(5):
            await asyncio.wait_for(self.ask(cancel), timeout=5)
        self.assertEqual({**others, cancel: 5}, self.sent())
        self.now += 3  # longer than any of the intervals
        await asyncio.wait_for(asyncio.gather(*held_back), timeout=5)
        self.assertEqual({**{method: number + 1 for method, number in others.items()}, cancel: 5}, self.sent())

    async def test_the_budgets_are_the_ones_of_the_throttler_that_the_connector_shows(self):
        """Others can share it. So what they use up counts for the requests of this connector, and for no other one."""
        balance, connector = CONSTANTS.USER_BALANCE_METHOD, self.new_connector([])
        async with connector.throttler.execute_task(limit_id=balance):
            pass
        held_back = asyncio.ensure_future(self.ask(balance, factory=connector._web_assistants_factory))
        await self.assert_held_back([held_back])
        self.assertEqual({}, self.sent())
        await asyncio.wait_for(self.ask(balance), timeout=5)  # through another connector
        self.assertEqual({balance: 1}, self.sent())
        self.now += 3
        await asyncio.wait_for(held_back, timeout=5)
        self.assertEqual({balance: 2}, self.sent())
