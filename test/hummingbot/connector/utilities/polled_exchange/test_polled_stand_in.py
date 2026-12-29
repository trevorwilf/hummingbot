"""The stand-in exchange itself. The other tests believe what it says, so it has to do what its controls promise."""

import asyncio
import json
import time
from decimal import Decimal
from test.hummingbot.connector.utilities.polled_exchange import plain_polled_exchange
from test.hummingbot.connector.utilities.polled_exchange.plain_polled_exchange import PlainExchangeTestCase
from test.hummingbot.connector.utilities.polled_exchange.polled_stand_in import PlainDialect
from types import SimpleNamespace

import aiohttp

from hummingbot.core.web_assistant.connections.data_types import RESTMethod

PLACE, CANCEL, ORDER = PlainDialect.PLACE_PATH, PlainDialect.CANCEL_PATH, PlainDialect.ORDER_PATH
OPEN_ORDERS, PAST_ORDERS = PlainDialect.OPEN_ORDERS_PATH, PlainDialect.PAST_ORDERS_PATH


class StandInTestCase(PlainExchangeTestCase):
    async def ask(self, path, params=None, data=None):
        """A signed request on the way that the requests of a connector take: HTTP status, answer and headers."""
        assistant = await self.connector._web_assistants_factory.get_rest_assistant()
        response = await assistant.execute_request_and_get_response(
            url=self.stand_in.base_url + path, throttler_limit_id=path, params=params, data=data,
            method=RESTMethod.GET if data is None else RESTMethod.POST, is_auth_required=True, return_err=True)
        return response.status, await response.json(), response.headers

    async def place(self, client_order_id, amount="2", pair="COIN-USD"):
        return await self.ask(PLACE, data={
            "client_order_id": client_order_id, "pair": pair, "side": "buy", "type": "limit", "price": "100",
            "amount": amount})

    async def order(self, client_order_id):
        return (await self.ask(ORDER, {"client_order_id": client_order_id}))[1]

    async def assert_no_answer(self, request):
        with self.assertRaises(asyncio.TimeoutError):
            await asyncio.wait_for(request, timeout=1)


class TestSignatures(StandInTestCase):
    async def test_a_signed_request_is_answered(self):
        self.assertEqual(200, (await self.place("A"))[0])
        self.assertEqual(200, (await self.ask(ORDER, {"client_order_id": "A"}))[0])

    async def test_a_wrong_secret_is_refused_and_nothing_is_carried_out(self):
        self.stand_in.dialect.secret = "FAKE-SECRET-another-one"
        status, answer, _ = await self.place("A")
        self.assertEqual((401, "BAD_SIGNATURE"), (status, answer["code"]))
        self.assertEqual({}, self.stand_in.orders)

    async def test_each_signed_part_counts(self):
        await self.place("A")
        request = self.stand_in.requests[-1]
        is_signed = self.stand_in.dialect.is_signed
        self.assertTrue(is_signed(request))
        self.assertFalse(is_signed(request._replace(body=request.body.replace(b"100", b"101"))))
        self.assertFalse(is_signed(request._replace(target=request.target + "?a=b")))
        self.assertFalse(is_signed(request._replace(method="GET")))

    async def test_a_signature_from_another_time_is_refused(self):
        dialect = self.stand_in.dialect
        self.assertEqual(30, dialect.MAX_CLOCK_DIFFERENCE)
        for difference, status in ((-60, 401), (60, 401), (-10, 200), (10, 200)):
            with self.subTest(difference):
                # Only the signer has this clock. The one of the stand-in is right.
                self.patch(plain_polled_exchange, "time", SimpleNamespace(
                    time=lambda: time.time() + difference, monotonic=time.monotonic))
                self.assertEqual(status, (await self.place(f"A{difference}"))[0])
                self.assertEqual(status == 200, f"A{difference}" in self.stand_in.orders)
                # Nothing but the time was wrong with it.
                dialect.MAX_CLOCK_DIFFERENCE = 120
                self.assertTrue(dialect.is_signed(self.stand_in.requests[-1]))
                dialect.MAX_CLOCK_DIFFERENCE = 30


class TestEvidence(StandInTestCase):
    async def test_every_request_is_kept_with_its_time(self):
        before = time.monotonic()
        await self.place("A")
        await self.ask(ORDER, {"client_order_id": "A"})
        placed, asked = self.stand_in.requests
        self.assertEqual(("POST", PLACE), (placed.method, placed.path))
        self.assertEqual("A", json.loads(placed.body)["client_order_id"])
        self.assertEqual(self.stand_in.dialect.key, placed.headers["X-Plain-Key"])
        self.assertEqual(("GET", ORDER, "client_order_id=A"), (asked.method, asked.path, asked.query))
        self.assertEqual(2, len(self.stand_in.moments))
        self.assertTrue(before <= self.stand_in.moments[0] <= self.stand_in.moments[1] <= time.monotonic())

    async def test_it_knows_what_no_log_line_may_contain(self):
        await self.ask(ORDER, {"client_order_id": "A"})
        dialect = self.stand_in.dialect
        signature = self.stand_in.requests[0].headers["X-Plain-Signature"]
        self.assertEqual(
            {dialect.key, dialect.secret, dialect.account, signature, "client_order_id=A"}, set(self.stand_in.secrets()))
        self.assertIn(dialect.key, dialect.refusal(400, "ANY")[1]["message"])


class TestFaults(StandInTestCase):
    async def test_a_refused_request_is_not_carried_out(self):
        self.stand_in.refuse_next(PLACE, 429, "TOO_MANY", retry_after="7")
        status, answer, headers = await self.place("A")
        self.assertEqual((429, "TOO_MANY", "7"), (status, answer["code"], headers["Retry-After"]))
        self.assertEqual({}, self.stand_in.orders)
        self.assertEqual(200, (await self.place("A"))[0])  # a fault is about one request

    async def test_a_refusal_can_break_off_in_the_middle_of_its_body(self):
        """The status and the headers arrive, and the body that they announce does not. The request came only once."""
        await self.place("A")
        self.stand_in.refuse_next(ORDER, 429, "TOO_MANY", retry_after="7", is_broken_off=True)
        async with aiohttp.ClientSession() as session:
            async with session.get(self.stand_in.base_url + ORDER) as response:
                self.assertEqual((429, "7"), (response.status, response.headers["Retry-After"]))
                with self.assertRaises(aiohttp.ClientPayloadError):
                    await response.read()
        self.assertEqual(1, len(self.stand_in.requests_for(ORDER)))
        self.assertEqual("open", (await self.order("A"))["state"])

    async def test_a_refusal_that_was_asked_for_comes_before_the_one_for_a_bad_signature(self):
        self.stand_in.dialect.secret = "FAKE-SECRET-another-one"
        self.stand_in.refuse_next(PLACE, 503, "BUSY")
        status, answer, _ = await self.place("A")
        self.assertEqual((503, "BUSY"), (status, answer["code"]))
        status, answer, _ = await self.place("A")
        self.assertEqual((401, "BAD_SIGNATURE"), (status, answer["code"]))
        # Without a good signature nothing is carried out, whatever a test asks for.
        self.stand_in.refuse_next(PLACE, 503, "BUSY", is_carried_out=True)
        self.assertEqual(401, (await self.place("A"))[0])
        self.assertEqual({}, self.stand_in.orders)

    async def test_an_error_can_hide_that_the_request_was_carried_out(self):
        self.stand_in.refuse_next(PLACE, 500, "INTERNAL", is_carried_out=True)
        self.assertEqual(500, (await self.place("A"))[0])
        self.assertEqual("open", (await self.order("A"))["state"])

    async def test_a_lost_answer_leaves_the_order(self):
        self.stand_in.lose_next_answer(PLACE)
        await self.assert_no_answer(self.place("A"))
        self.assertEqual(["A"], list(self.stand_in.orders))
        self.stand_in.lose_next_answer(PLACE, is_closed=True)
        with self.assertRaises(aiohttp.ClientError):
            await self.place("B")
        self.assertEqual(["A", "B"], list(self.stand_in.orders))
        # aiohttp repeats a GET whose connection breaks, but never a request that places an order.
        self.assertEqual(2, len(self.stand_in.requests_for(PLACE)))

    async def test_a_dropped_request_leaves_nothing_but_its_trace(self):
        self.stand_in.drop_next_request(PLACE)
        await self.assert_no_answer(self.place("A"))
        self.assertEqual({}, self.stand_in.orders)
        self.assertEqual(1, len(self.stand_in.requests_for(PLACE)))

    async def test_fields_of_an_answer_can_be_wrong(self):
        await self.place("A")
        self.stand_in.change_next_answer(ORDER, state="a new word", more=1)
        answer = await self.order("A")
        self.assertEqual(("a new word", 1, "A"), (answer["state"], answer["more"], answer["client_order_id"]))
        self.assertEqual("open", (await self.order("A"))["state"])

    async def test_a_fault_waits_for_its_own_path_and_method(self):
        self.stand_in.refuse_next(f"POST {ORDER}", 500, "NEVER")
        self.stand_in.refuse_next("/orders/{id}", 503, "ANY_ORDER_PATH")
        self.assertEqual(200, (await self.ask(PlainDialect.BALANCES_PATH))[0])
        self.assertEqual(503, (await self.ask(ORDER, {"client_order_id": "A"}))[0])
        self.assertEqual(404, (await self.ask(ORDER, {"client_order_id": "A"}))[0])

    async def test_a_list_can_lack_a_page_and_only_the_total_tells(self):
        for client_order_id in ("A", "B", "C"):
            await self.place(client_order_id)
        first = (await self.ask(OPEN_ORDERS))[1]
        second = (await self.ask(OPEN_ORDERS, {"start": first["next"]}))[1]
        self.assertEqual(["A", "B", "C"], [row["client_order_id"] for row in first["orders"] + second["orders"]])
        self.assertEqual((3, 3, None), (first["total"], second["total"], second["next"]))
        self.stand_in.truncate_next_list(OPEN_ORDERS)
        answer = (await self.ask(OPEN_ORDERS))[1]
        self.assertEqual(([], 3, None), (answer["orders"], answer["total"], answer["next"]))


class TestOrders(StandInTestCase):
    async def test_a_client_order_id_is_taken_once(self):
        self.assertEqual(200, (await self.place("A", amount="2"))[0])
        status, answer, _ = await self.place("A", amount="1")
        self.assertEqual((409, "DUPLICATE_ID"), (status, answer["code"]))
        self.assertEqual(Decimal(2), self.stand_in.orders["A"].amount)

    async def test_only_plain_numbers_and_known_pairs_are_taken(self):
        self.assertEqual("NOT_A_PLAIN_NUMBER", (await self.place("A", amount="1E-7"))[1]["code"])
        self.assertEqual("NOT_A_PLAIN_NUMBER", (await self.place("A", amount=2))[1]["code"])
        self.assertEqual("UNKNOWN_PAIR", (await self.place("A", pair="NO-USD"))[1]["code"])
        self.assertEqual({}, self.stand_in.orders)

    async def test_fills_add_up_to_running_totals(self):
        await self.place("A")
        answer = await self.order("A")
        self.assertEqual(("0", None, None), (answer["filled_amount"], answer["average_price"], answer["fee"]))
        self.stand_in.fill("A", "0.5", 100)
        answer = await self.order("A")
        self.assertEqual(("partially_filled", "0.5", None), (answer["state"], answer["filled_amount"], answer["fee"]))
        self.stand_in.fill("A", "1.5", 96)
        answer = await self.order("A")
        self.assertEqual("filled", answer["state"])
        self.assertEqual((Decimal(2), Decimal(97)), (Decimal(answer["filled_amount"]), Decimal(answer["average_price"])))
        with self.assertRaises(ValueError):
            self.stand_in.fill("A", "0.1", 96)

    async def test_the_average_price_has_no_more_digits_than_a_connector_uses(self):
        """
        That is 27 in all, and here eight decimal places. Decimal cannot write each of these with eight places. The first two
        lie next to the middle between two such numbers, by less than the 27th digit can say: one above it, and one below.
        """
        for number, (fills, average) in enumerate((
                ((("1.999999989999999999", "1"), ("0.00000001", "2")), "1.00000001"),
                ((("3.999999990000000001", "1"), ("0.00000001", "7")), "1.00000001"),
                ((("1", "1E+20"),), "100000000000000000000"),
                ((("1", "1E+20"), ("2", "0.5")), "33333333333333333333.6666667"),
                ((("1", "1E+26"),), "100000000000000000000000000"),
                ((("1", "100"), ("2", "99.5")), "99.66666667"),
                ((("0.5", "99.99999999"),), "99.99999999")), start=1):
            with self.subTest(fills=fills):
                await self.place(str(number), amount="5")
                for amount, price in fills:
                    self.stand_in.fill(str(number), amount, price)
                shown = (await self.order(str(number)))["average_price"]
                self.assertRegex(shown, r"^\d+(\.\d+)?$")
                self.assertEqual(Decimal(average), Decimal(shown))

    async def test_the_fee_is_the_sum_of_all_fills_or_not_known(self):
        for client_order_id, fees, expected in (
            ("A", ("0.1", "0.3"), ("0.1", "0.4")), ("B", (0, "0.3"), ("0", "0.3")),
            ("C", (None, "0.3"), (None, None)), ("D", ("0.1", None), ("0.1", None)),
            ("E", ("0.1", None, "0.3"), ("0.1", None, None)),
        ):
            with self.subTest(fees=fees):
                await self.place(client_order_id)
                shown = []
                for fee in fees:
                    self.stand_in.fill(client_order_id, "0.5", 100, fee=fee)
                    shown.append((await self.order(client_order_id))["fee"])
                self.assertEqual(expected, tuple(shown))

    async def test_an_order_can_end_by_itself_and_keeps_its_fills(self):
        await self.place("A")
        self.stand_in.fill("A", "0.5", 100)
        self.stand_in.end_order("A", "expired")
        answer = await self.order("A")
        self.assertEqual(("expired", "0.5"), (answer["state"], answer["filled_amount"]))
        self.assertEqual([], (await self.ask(OPEN_ORDERS))[1]["orders"])
        self.assertEqual(["A"], [row["client_order_id"] for row in (await self.ask(PAST_ORDERS))[1]["orders"]])

    async def test_a_cancel_ends_an_open_order_only(self):
        await self.place("A")
        self.assertEqual(200, (await self.ask(CANCEL, data={"client_order_id": "A"}))[0])
        self.assertEqual("canceled", (await self.order("A"))["state"])
        for client_order_id in ("A", "never placed"):
            self.assertEqual(404, (await self.ask(CANCEL, data={"client_order_id": client_order_id}))[0])

    async def test_no_read_shows_a_hidden_order(self):
        self.stand_in.hide_order("A")
        await self.place("A")
        self.assertEqual("ORDER_NOT_FOUND", (await self.order("A"))["code"])
        for path in (OPEN_ORDERS, PAST_ORDERS):
            self.assertEqual(0, (await self.ask(path))[1]["total"])
        self.assertEqual("open", self.stand_in.orders["A"].state)

    async def test_an_order_can_be_hidden_for_a_time(self):
        await self.place("A")
        self.stand_in.hide_order("A", seconds=0.5)
        self.assertEqual("ORDER_NOT_FOUND", (await self.order("A"))["code"])
        await asyncio.sleep(0.6)
        self.assertEqual("open", (await self.order("A"))["state"])


class TestPricesBalancesAndTheServer(StandInTestCase):
    async def test_quotes_and_balances_are_plain_texts(self):
        self.stand_in.set_quote("COIN-USD", "0.00000012", "0.00000013", age_seconds=40, last="0.000000125")
        self.stand_in.set_balance("COIN", "1E-7", 0)
        row = (await self.ask(PlainDialect.QUOTES_PATH, {"pairs": "COIN-USD,NO-USD"}))[1]["quotes"][0]
        self.assertEqual(("0.00000012", "0.00000013", "0.000000125"), (row["bid"], row["ask"], row["last"]))
        self.assertAlmostEqual(time.time() - 40, row["time"], delta=5)
        balances = (await self.ask(PlainDialect.BALANCES_PATH))[1]["balances"]
        self.assertIn({"token": "COIN", "total": "0.0000001", "available": "0"}, balances)

    async def test_it_listens_on_this_computer_only(self):
        self.assertRegex(self.stand_in.base_url, r"\Ahttp://127\.0\.0\.1:\d+\Z")
        self.assertEqual("127.0.0.1", self.stand_in._server.server_address[0])

    async def test_it_comes_back_at_the_same_address_with_what_it_knew(self):
        await self.place("A")
        address = self.stand_in.base_url
        self.stand_in.stop()
        self.stand_in.stop()
        self.stand_in.start()
        self.assertEqual(address, self.stand_in.base_url)
        self.assertEqual("open", (await self.order("A"))["state"])
