"""The constants, the addresses, how a request leaves and what becomes of its answer."""

import asyncio
import io
import json
import re
import time
import tokenize
import traceback
import unittest
from decimal import Decimal
from pathlib import Path
from test.hummingbot.connector.exchange.robinhood.robinhood_dialect import RobinhoodTestCase
from test.hummingbot.connector.utilities.polled_exchange import polled_stand_in
from types import SimpleNamespace
from typing import List
from unittest.mock import AsyncMock

import aiohttp

from hummingbot.connector.exchange.robinhood import robinhood_constants as CONSTANTS, robinhood_web_utils as web_utils
from hummingbot.connector.exchange.robinhood.robinhood_auth import RobinhoodAuth
from hummingbot.connector.utilities.polled_exchange.polled_errors import (
    PolledAnswerIncompleteError,
    PolledAuthError,
    PolledRefusalError,
)
from hummingbot.core.api_throttler import async_request_context_base, async_throttler
from hummingbot.core.web_assistant.connections.connections_factory import ConnectionsFactory
from hummingbot.core.web_assistant.connections.data_types import RESTMethod
from hummingbot.logger.logger import HummingbotLogger

READS = (
    CONSTANTS.ACCOUNTS_PATH_URL, CONSTANTS.TRADING_PAIRS_PATH_URL, CONSTANTS.HOLDINGS_PATH_URL,
    CONSTANTS.BEST_BID_ASK_PATH_URL, CONSTANTS.ORDERS_PATH_URL)


def addresses_in(source: str) -> List[str]:
    """
    What can be an address in the texts and comments of a program: a word with a point or a colon inside, or localhost. That
    is a name of a computer with any ending, an address of numbers in both notations, and all that has a scheme.
    """
    code = (tokenize.NAME, tokenize.OP, tokenize.NUMBER)
    said = " ".join(
        token.string for token in tokenize.generate_tokens(io.StringIO(source).readline) if token.type not in code)
    return [word for word in re.findall(r"[^\s\"']+", said) if re.search(r"[.:][\w\[/]|::|localhost", word, re.IGNORECASE)]


class TestConstants(unittest.TestCase):
    def test_the_setup_finds_the_connector(self):
        """It takes the folders that have this file. Without it an import still works in the source tree, and nowhere else."""
        self.assertTrue(Path(CONSTANTS.__file__).with_name("__init__.py").is_file())

    def test_the_file_has_one_address_only(self):
        """The gate of the stack without a VPN lets through what stands in this file."""
        text = Path(CONSTANTS.__file__).read_text(encoding="utf-8")
        self.assertEqual(['"https://trading.robinhood.com"'], re.findall(r".\w+://[^\s\"']*.?", text))
        self.assertEqual(
            ["trading.robinhood.com"], re.findall(r"\b(?:[\w-]+\.)+(?:com|net|org|io|us|app|dev|co|trade)\b", text))
        self.assertEqual([], re.findall(r"\d+\.\d+\.\d+", text))
        self.assertEqual("https://trading.robinhood.com", CONSTANTS.REST_URL)
        self.assertEqual([CONSTANTS.REST_URL], addresses_in(text))
        for another in (
            'A = "other.example.xyz"', "A = 'other.example'", 'A = "::1"', 'A = "[::1]:443"', 'A = "fe80::"', 'A = "10.0.0.1"',
            'A = "localhost"', 'A = f"other.example{EXCHANGE_NAME}"', "# other.example", 'A = "wss://other"',
        ):
            with self.subTest(another):  # the check would see it
                self.assertEqual(2, len(addresses_in(f"{text}\n{another}\n")))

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

    async def test_what_is_used_comes_back_after_a_minute_and_not_before(self):
        clock = SimpleNamespace(now=time.time())
        for module in (async_request_context_base, async_throttler):
            self.patch(module, "time", SimpleNamespace(time=lambda: clock.now))
        limits = {
            CONSTANTS.BEST_BID_ASK_PATH_URL: 40, CONSTANTS.PLACE_POOL: 20, CONSTANTS.CANCEL_ORDER_PATH_URL: 30}
        for limit_id, limit in limits.items():
            self.assertEqual(limit, await self.taken(limit_id))
        clock.now += 59
        for limit_id in (*limits, CONSTANTS.READ_POOL, CONSTANTS.ACCOUNT_POOL):
            self.assertEqual(0, await self.taken(limit_id), limit_id)
        clock.now += 5  # the throttler waits a little longer than the minute
        for limit_id, limit in limits.items():
            self.assertEqual(limit, await self.taken(limit_id))
        self.assertEqual({60}, {limit.time_interval for limit in CONSTANTS.RATE_LIMITS})


class TestTheFactory(RobinhoodTestCase):
    async def test_it_has_the_throttler_and_the_signer_of_the_connector(self):
        self.assertIs(self.throttler, self.factory.throttler)
        self.assertIs(self.auth, self.factory.auth)

    async def test_one_request_is_sent_and_none_for_the_time(self):
        answer = await self.ask(CONSTANTS.ACCOUNTS_PATH_URL)
        self.assertEqual(self.dialect.account, answer["results"][0]["account_number"])
        self.assertEqual([CONSTANTS.ACCOUNTS_PATH_URL], [request.target for request in self.stand_in.requests])
        self.assertFalse(hasattr(web_utils, "get_current_server_time"))

    async def ask_without_a_word_about_signing(self, path: str, factory=None, **kwargs):
        assistant = await (factory or self.factory).get_rest_assistant()
        return await assistant.execute_request(
            url=web_utils.public_rest_url(path), throttler_limit_id=CONSTANTS.ACCOUNT_POOL, **kwargs)

    async def test_each_request_is_signed_even_if_the_caller_does_not_ask_for_it(self):
        self.stand_in.set_quote("BTC-USD", 100, 101)
        path = f"{CONSTANTS.BEST_BID_ASK_PATH_URL}?symbol=BTC-USD"
        for kwargs in ({}, {"is_auth_required": False}):
            with self.subTest(kwargs):
                answer = await self.ask_without_a_word_about_signing(path, **kwargs)
                self.assertEqual(["BTC-USD"], [row["symbol"] for row in answer["results"]])
                self.assertTrue(self.dialect.is_signed(self.stand_in.requests[-1]))

    async def test_what_cannot_be_signed_is_not_sent_even_if_the_caller_does_not_ask_for_it(self):
        without_keys = web_utils.build_api_factory(self.throttler, RobinhoodAuth("", ""))
        with self.assertRaises(PolledAuthError):
            await self.ask_without_a_word_about_signing(CONSTANTS.ACCOUNTS_PATH_URL, factory=without_keys)
        with self.assertRaises(ValueError):
            await self.ask_without_a_word_about_signing(CONSTANTS.BEST_BID_ASK_PATH_URL, params={"symbol": "BTC-USD"})
        self.assertEqual([], self.stand_in.requests)

    async def test_the_session_of_the_other_connectors_is_not_used(self):
        """They follow redirects, and their answers have floats."""
        connections = web_utils.RobinhoodConnectionsFactory()
        self.assertIsNot(self.plain_factory._connections_factory, connections)
        self.assertIs(self.factory._connections_factory, connections)
        self.assertNotIsInstance(
            await self.plain_factory._connections_factory.get_rest_connection(), web_utils.RobinhoodConnection)

    async def test_it_does_not_matter_which_connector_of_the_bot_came_first(self):
        """The class for all connectors keeps its only instance in an attribute that the one of Robinhood could inherit."""
        for order in (
            (ConnectionsFactory, web_utils.RobinhoodConnectionsFactory),
            (web_utils.RobinhoodConnectionsFactory, ConnectionsFactory),
        ):
            with self.subTest([connections.__name__ for connections in order]):
                self.forget_connections()
                made = [connections() for connections in order]
                self.assertEqual(list(order), [type(connections) for connections in made])
                for connections, instance in zip(order, made):  # each still has one instance only
                    self.assertIs(instance, connections())


class TestRedirects(RobinhoodTestCase):
    def redirect_next(self, status: int) -> List[str]:
        """The next request is told to come again to the same address, and is not carried out. Gives the list of such requests."""
        redirected, handle = [], self.stand_in._handle

        def redirect(handler):
            handler.rfile.read(int(handler.headers.get("Content-Length") or 0))
            redirected.append(f"{handler.command} {handler.path}")
            self.stand_in._handle = handle
            handler.send_response(status)
            handler.send_header("Location", handler.path)
            handler.send_header("Content-Length", "0")
            handler.end_headers()

        self.stand_in._handle = redirect
        return redirected

    async def test_an_order_is_not_sent_again_to_where_a_redirect_points(self):
        for status in (301, 302, 303, 307, 308):
            with self.subTest(status):
                redirected = self.redirect_next(status)
                with self.assertRaises(PolledRefusalError) as caught:
                    await self.ask(self.orders_path(), data=self.order(), method=RESTMethod.POST)
                # Without a code it refuses nothing: whether there is an order now is not known.
                self.assertEqual((status, ""), (caught.exception.status, caught.exception.code))
                self.assertNotIn(self.dialect.account, str(caught.exception))
                self.assertEqual([f"POST {self.orders_path()}"], redirected)
                self.assertEqual(([], {}), (self.stand_in.requests, self.stand_in.orders))

    async def test_the_redirect_of_this_test_would_be_followed_by_the_other_connectors(self):
        """Otherwise the test above would show nothing."""
        redirected = self.redirect_next(307)
        await self.place()
        self.assertEqual((1, 1, 1), (len(redirected), len(self.stand_in.requests), len(self.stand_in.orders)))

    async def test_a_read_does_not_follow_a_redirect_either(self):
        redirected = self.redirect_next(302)
        with self.assertRaises(PolledRefusalError) as caught:
            await self.ask(CONSTANTS.ACCOUNTS_PATH_URL)
        self.assertEqual((302, ""), (caught.exception.status, caught.exception.code))
        self.assertEqual((1, []), (len(redirected), self.stand_in.requests))


class TestGoodAnswers(RobinhoodTestCase):
    async def test_a_number_keeps_each_digit(self):
        """The stand-in writes floats, so the long numbers are put into the text that it sends."""
        numbers = {"FAKE-LONG": "123456789.123456789012345678", "FAKE-SMALL": "1.2E-17", "FAKE-WHOLE": "101"}

        def dumps(answer) -> str:
            text = json.dumps(answer)
            for name, number in numbers.items():
                text = text.replace(f'"{name}"', number)
            return text

        self.patch(polled_stand_in, "json", SimpleNamespace(dumps=dumps, loads=json.loads))
        self.stand_in.change_next_answer(CONSTANTS.ORDERS_PATH_URL, **{name[5:].lower(): name for name in numbers})
        answer = await self.ask(self.orders_path(), data=self.order(), method=RESTMethod.POST)
        self.assertEqual(Decimal("123456789.123456789012345678"), answer["long"])
        self.assertEqual(Decimal("1.2E-17"), answer["small"])
        self.assertEqual(101, answer["whole"])
        self.assertEqual({"long": Decimal, "small": Decimal, "whole": int}, {
            name: type(answer[name]) for name in ("long", "small", "whole")})
        self.assertNotEqual(answer["long"], Decimal(str(float(answer["long"]))))  # a float would not have kept it

    async def test_an_answer_that_cannot_be_read_is_not_shown(self):
        for text in ("<html>FAKE-DETAIL</html>", "", '{"detail": "FAKE-DETAIL"'):
            with self.subTest(text):
                response = web_utils.RobinhoodResponse(SimpleNamespace(text=AsyncMock(return_value=text)))
                with self.assertRaises(PolledAnswerIncompleteError) as caught:
                    await response.json()
                self.assertIsNone(caught.exception.__context__)
                self.assertNotIn("FAKE-DETAIL", str(caught.exception))
                self.assertNotIn("FAKE-DETAIL", "".join(traceback.format_exception(caught.exception)))


class TestErrorAnswers(RobinhoodTestCase):
    async def refusal_of(self, request) -> PolledRefusalError:
        with self.assertRaises(PolledRefusalError) as caught:
            await request
        return caught.exception

    async def refusal_for(self, status: int, answer) -> PolledRefusalError:
        """The error for an answer that the stand-in does not give."""
        (processor,) = self.factory._rest_post_processors
        response = SimpleNamespace(status=status, text=AsyncMock(return_value=json.dumps(answer)))
        return await self.refusal_of(processor.post_process(response))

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

    async def test_a_list_of_errors_that_is_not_as_documented_has_no_code(self):
        good = {"detail": "FAKE-DETAIL", "attr": "symbol"}
        for errors in (
            [], [None], ["FAKE-DETAIL"], [[]], [{}], [{"attr": "symbol"}], [{"detail": None, "attr": "symbol"}],
            [{"detail": "FAKE-DETAIL", "attr": 1}], [good, None], {"detail": "FAKE-DETAIL"}, None,
            [{"detail": "FAKE-DETAIL"}], [{"detail": "FAKE-DETAIL", "attr": None}],  # which field, a validation_error has to say
        ):
            with self.subTest(errors):
                error = await self.refusal_for(400, {"type": "validation_error", "errors": errors})
                self.assertEqual((400, "", "Bad request"), (error.status, error.code, error.message))
        error = await self.refusal_for(400, {"type": "validation_error", "errors": [good]})
        self.assertEqual("validation_error", error.code)

    async def test_the_fields_of_an_error_have_to_fit_its_type(self):
        """Only a validation_error names a field. For the other types attr is there and null."""
        named, not_named = {"detail": "FAKE-DETAIL", "attr": "symbol"}, {"detail": "FAKE-DETAIL", "attr": None}
        no_field = {"detail": "FAKE-DETAIL", "attr": "non_field_errors"}
        never = (
            {"detail": "FAKE-DETAIL"}, {"attr": None}, {"attr": "symbol"}, {"detail": "FAKE-DETAIL", "attr": ""},
            {"detail": "FAKE-DETAIL", "attr": " "}, {"detail": "FAKE-DETAIL", "attr": 0}, {"detail": "FAKE-DETAIL", "attr": False},
            {"detail": "FAKE-DETAIL", "attr": []}, {"detail": "", "attr": None}, {"detail": " ", "attr": "symbol"},
        )
        for status, code, good, bad in (
            (400, "validation_error", (named, no_field), (not_named, *never)),
            (400, "client_error", (not_named,), (named, no_field, *never)),
            (422, "client_error", (not_named,), (named, no_field, *never)),
            (503, "server_error", (not_named,), (named, no_field, *never)),
        ):
            for errors, is_documented in (
                *(([item], True) for item in good), *(([item], False) for item in bad),
                *(([good[0], item], False) for item in bad),  # one wrong item is enough
            ):
                with self.subTest(status=status, code=code, errors=errors):
                    error = await self.refusal_for(status, {"type": code, "errors": errors})
                    self.assertIs(PolledRefusalError, type(error))
                    self.assertEqual((status, code if is_documented else ""), (error.status, error.code))

    async def test_a_type_belongs_to_its_documented_statuses_only(self):
        for status, code, is_documented in (
            (400, "validation_error", True), (401, "validation_error", False), (422, "validation_error", False),
            (500, "validation_error", False), (400, "client_error", True), (499, "client_error", True),
            (500, "client_error", False), (400, "server_error", False), (403, "server_error", False), (503, "server_error", True),
        ):
            with self.subTest(status=status, code=code):
                attr = "symbol" if code == "validation_error" else None
                error = await self.refusal_for(status, {"type": code, "errors": [{"detail": "FAKE-DETAIL", "attr": attr}]})
                self.assertEqual((status, code if is_documented else ""), (error.status, error.code))

    async def test_a_client_order_id_that_is_taken_is_told_from_an_order_that_is_refused(self):
        """The first one can mean that the order exists. So it must not look like a proof that it was not placed."""
        order = self.order()
        await self.ask(self.orders_path(), data=order, method=RESTMethod.POST)
        error = await self.refusal_of(self.ask(self.orders_path(), data=order, method=RESTMethod.POST))
        self.assertIs(web_utils.RobinhoodClientOrderIdError, type(error))
        self.assertEqual("HTTP 400, code validation_error: Bad request, the answer names client_order_id", str(error))
        self.assertNotIn(order["client_order_id"], repr(vars(error)))
        self.assertEqual([order["client_order_id"]], list(self.stand_in.orders))

        wrong = self.order(symbol="NO-USD")
        error = await self.refusal_of(self.ask(self.orders_path(), data=wrong, method=RESTMethod.POST))
        self.assertIs(PolledRefusalError, type(error))
        self.assertEqual((400, "validation_error"), (error.status, error.code))

    async def test_the_client_order_id_is_seen_among_other_errors_and_in_each_type(self):
        for status, code, *errors in (
            (400, "validation_error", ("FAKE-DETAIL", "symbol"), ("FAKE-DETAIL", "client_order_id")),
            (400, "client_error", ("FAKE-DETAIL", None), ("FAKE-DETAIL client_order_id", None)),
            (409, "client_error", ("FAKE-DETAIL", None), ("FAKE-DETAIL client_order_id", None)),
            (500, "server_error", ("FAKE-DETAIL", None), ("FAKE-DETAIL client_order_id", None)),
        ):
            with self.subTest(status=status, code=code):
                errors = [{"detail": detail, "attr": attr} for detail, attr in errors]
                error = await self.refusal_for(status, {"type": code, "errors": errors})
                self.assertIs(web_utils.RobinhoodClientOrderIdError, type(error))
                self.assertEqual((status, code), (error.status, error.code))
                self.assertNotIn("FAKE-DETAIL", repr(vars(error)))

    async def test_the_client_order_id_is_seen_if_only_the_text_of_the_error_names_it(self):
        """A client_error has no field by the documentation, and an error about several fields is one of non_field_errors."""
        for code, attr, detail, is_named in (
            ("client_error", None, "FAKE-DETAIL: this client_order_id exists.", True),
            ("client_error", None, "FAKE-DETAIL: Client order ID already used", True),
            ("validation_error", "non_field_errors", "FAKE-DETAIL: account, clientOrderId must be unique.", True),
            ("client_error", None, "FAKE-DETAIL: this order of the client has no id.", False),
            ("validation_error", "non_field_errors", "FAKE-DETAIL: not enough buying power.", False),
        ):
            with self.subTest(detail):
                error = await self.refusal_for(400, {"type": code, "errors": [{"detail": detail, "attr": attr}]})
                self.assertIs(web_utils.RobinhoodClientOrderIdError if is_named else PolledRefusalError, type(error))
                self.assertEqual((400, code), (error.status, error.code))
                self.assertNotIn("FAKE-DETAIL", f"{error} {vars(error)!r}")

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
