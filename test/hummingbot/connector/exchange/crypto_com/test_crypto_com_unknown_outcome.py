"""What proves that there is no order, and what happens to one if nobody can say whether the exchange has it.

An unknown answer never counts as not placed, cancelled or filled. Such an order is open and keeps what it holds, it is never
sent again, and the look-up by its client order id says what became of it.
"""

import asyncio
from decimal import Decimal
from test.hummingbot.connector.exchange.crypto_com.crypto_com_dialect import CryptoComDialect, CryptoComOrdersTestCase
from typing import List

from hummingbot.connector.exchange.crypto_com import crypto_com_constants as CONSTANTS
from hummingbot.connector.exchange.crypto_com.crypto_com_exchange import CryptoComExchange
from hummingbot.connector.utilities.polled_exchange import polled_constants
from hummingbot.connector.utilities.polled_exchange.polled_errors import (
    OrderNotSentError,
    PolledAnswerIncompleteError,
    PolledAuthError,
    PolledRefusalError,
)
from hummingbot.core.data_type.common import OrderType
from hummingbot.core.data_type.in_flight_order import InFlightOrder, OrderState

PLACE_PATH, ORDER_PATH = CryptoComDialect.PLACE_PATH, CryptoComDialect.ORDER_PATH
UNKNOWN = polled_constants.UNKNOWN_EXCHANGE_ORDER_ID

# docs/crypto_com/common_reference.md has these under "400 Bad Request", and each text names what is wrong with the order.
REFUSALS = {
    "208": "INSTRUMENT_NOT_TRADABLE", "209": "INVALID_INSTRUMENT", "213": "INVALID_ORDERQTY", "218": "INVALID_ORDTYPE",
    "220": "INVALID_SIDE", "221": "INVALID_TIF", "308": "INVALID_PRICE", "314": "EXCEEDS_MAX_ORDER_SIZE",
    "315": "FAR_AWAY_LIMIT_PRICE", "318": "EXCEEDS_MAX_ALLOWED_ORDERS"}

# The plan names these: whoever takes one of them for a refusal can lose an order that exists.
NAMED_AS_UNKNOWN = ("204", "205", "40006", "50001", "40801", "42901", "120009", "130008")


class UnknownOutcomeTestCase(CryptoComOrdersTestCase):
    def assert_nobody_knows(self, order: InFlightOrder):
        """It is open, it has been reported as created and as nothing else, and it was sent once."""
        order_id = order.client_order_id
        self.assertEqual((UNKNOWN, OrderState.OPEN), (order.exchange_order_id, order.current_state))
        self.assertIn(order_id, self.connector.in_flight_orders)
        self.assertIn(order_id, self.saved_orders())
        self.assertEqual(["BuyOrderCreatedEvent"], [
            type(event).__name__ for event in self.events if event.order_id == order_id])
        self.assert_sent_once(order_id)

    def assert_sent_once(self, order_id: str):
        self.assertEqual(1, [parameters["client_oid"] for parameters in self.parameters_of(PLACE_PATH)].count(order_id))

    def assert_found(self, order: InFlightOrder):
        """The look-up has shown it, and it was not sent again."""
        order_id = order.client_order_id
        self.assertEqual(self.stand_in.orders[order_id].exchange_order_id, order.exchange_order_id)
        self.assert_sent_once(order_id)

    async def place_with_error(self, status: int, code: str, is_carried_out: bool, **kwargs) -> InFlightOrder:
        self.stand_in.refuse_next(PLACE_PATH, status, code, is_carried_out=is_carried_out)
        return await self.place_order(**{"amount": "0.1", **kwargs})

    async def assert_unknown(self, *answers):
        """Whether the exchange has carried out the request or not: the answer is the same, so nobody can tell."""
        orders: List[InFlightOrder] = []
        for status, code in answers:
            for is_carried_out in (True, False):
                with self.subTest(status=status, code=code, is_carried_out=is_carried_out):
                    orders.append(await self.place_with_error(status, code, is_carried_out))
                    self.assert_nobody_knows(orders[-1])
        self.assertTrue(await self.read())
        for order in orders:
            if order.client_order_id in self.stand_in.orders:
                self.assert_found(order)
                self.assertIs(OrderState.OPEN, order.current_state)
            else:
                self.assert_nobody_knows(order)
        self.assertEqual(len(answers), len(self.stand_in.orders))


class TestRefusals(UnknownOutcomeTestCase):
    async def test_the_list_has_only_codes_that_refuse_the_order_itself(self):
        self.assertEqual(set(REFUSALS), CONSTANTS.CRYPTO_COM_PLACE_REFUSAL_CODES)
        self.assertEqual(REFUSALS, {code: CONSTANTS.CODE_NAMES[code] for code in REFUSALS})

    async def test_an_order_that_gets_a_listed_code_has_failed_and_is_not_looked_up(self):
        for code, name in REFUSALS.items():
            with self.subTest(code=code):
                self.events.clear()
                order = await self.place_with_error(400, code, is_carried_out=False)
                self.assertIs(OrderState.FAILED, order.current_state)
                failure, = self.events
                self.assertEqual(
                    ("PolledRefusalError", f"HTTP 400, code {code}: {name}"), (failure.error_type, failure.error_message))
                self.assertNotIn(order.client_order_id, self.connector.in_flight_orders)
                self.assertNotIn(order.client_order_id, self.saved_orders())
                self.assert_sent_once(order.client_order_id)
        self.assertTrue(await self.read())
        self.assertEqual([], self.stand_in.requests_for(ORDER_PATH))
        await self.connector._update_balances()
        self.assertEqual(Decimal(900), self.connector.get_available_balance("USD"))

    async def test_nothing_else_is_a_refusal(self):
        for error, is_refusal in (
            *((PolledRefusalError(400, code, ""), True) for code in REFUSALS),
            *((PolledRefusalError(status, "213", ""), False) for status in (200, 401, 408, 429, 500, 502, 503)),
            *((PolledRefusalError(400, code, ""), False) for code in (*NAMED_AS_UNKNOWN, "", "0", "2130", "40401", "40004")),
            (PolledAuthError("213"), False), (PolledAnswerIncompleteError("213"), False), (OrderNotSentError("213"), False),
            (asyncio.TimeoutError("213"), False), (ConnectionError("213"), False),
        ):
            with self.subTest(error=repr(error)):
                self.assertIs(is_refusal, self.connector._is_place_refusal(error))


class TestUnknownCodes(UnknownOutcomeTestCase):
    async def test_the_codes_that_the_plan_names(self):
        await self.assert_unknown(*((400, code) for code in NAMED_AS_UNKNOWN))

    async def test_a_code_that_is_not_listed(self):
        """Some of them sound like a refusal. The last ones are about the sender, and one is in no list at all."""
        await self.assert_unknown(*((400, code) for code in (
            "0", "202", "219", "223", "224", "306", "43005", "40001", "40003", "40004", "40102", "99999")),
            (401, "40101"), (401, "40103"), (401, "40104"), (200, "40401"))

    async def test_an_http_5xx_whatever_its_code_is(self):
        await self.assert_unknown(*((status, code) for status in (500, 502, 503, 504) for code in ("213", "50001")))

    async def test_a_listed_code_with_another_http_status_than_the_documented_one(self):
        await self.assert_unknown((200, "213"), (401, "213"), (408, "213"), (429, "213"))

    async def test_a_duplicate_id_is_unknown_and_the_look_up_resolves_it(self):
        order_id = self.start_order(amount="0.5")
        # The exchange has it already, as if the request had come twice.
        self.stand_in.place_order(order_id, self.SYMBOL, "BUY", "LIMIT", "99", "0.5")
        with self.assertLogs(level="WARNING") as logs:
            order = await self.outcome_of(order_id)
        self.assertIn("HTTP 400, code 204: DUPLICATE_CLORDID", "".join(logs.output))
        self.assert_nobody_knows(order)
        self.stand_in.fill(order_id, "0.5", 99, "0.1")
        self.assertTrue(await self.read())
        self.assert_found(order)
        self.assertIs(OrderState.FILLED, order.current_state)
        self.assertEqual([f"{order_id}-0.5"], [fill.exchange_trade_id for fill in self.fills])


class TestLostAnswers(UnknownOutcomeTestCase):
    async def test_an_answer_that_never_comes_or_cannot_be_read(self):
        """The exchange has each of these orders, and all of them have filled before anybody looks."""
        self.patch(polled_constants, "PLACE_ORDER_TIMEOUT", 1.0)
        orders = []
        for make_fault in (
            lambda: self.stand_in.lose_next_answer(PLACE_PATH),
            lambda: self.stand_in.lose_next_answer(PLACE_PATH, is_closed=True),
            lambda: self.stand_in.lose_next_answer(PLACE_PATH, has_headers=True),
            lambda: self.stand_in.cut_next_answer(PLACE_PATH),
        ):
            make_fault()
            orders.append(await self.place_order(amount="0.1"))
            self.assert_nobody_knows(orders[-1])
            self.stand_in.fill(orders[-1].client_order_id, "0.1", 98, "0.02")
        for _ in range(2):
            self.assertTrue(await self.read())
        for order in orders:
            self.assert_found(order)
            self.assertIs(OrderState.FILLED, order.current_state)
        self.assertEqual(
            [(order.client_order_id, Decimal("0.1"), Decimal(98)) for order in orders],
            [(fill.order_id, fill.amount, fill.price) for fill in self.fills])

    async def test_a_request_that_never_arrived_leaves_the_order_open_with_all_that_it_holds(self):
        """Nothing here proves that it will not come late. What ends such an order is not in this phase."""
        self.patch(polled_constants, "PLACE_ORDER_TIMEOUT", 1.0)
        self.stand_in.drop_next_request(PLACE_PATH)
        order = await self.place_order()
        self.assertEqual({}, self.stand_in.orders)
        with self.assertLogs(level="WARNING") as logs:
            for _ in range(5):
                self.assertTrue(await self.read())
        self.assertIn(f"The exchange does not show order {order.client_order_id}", "".join(logs.output))
        self.assert_nobody_knows(order)
        self.assertEqual([{"client_oid": order.client_order_id}] * 5, self.parameters_of(ORDER_PATH))
        await self.connector._update_balances()
        self.assertEqual(900 - 99 * (1 + self.TAKER_FEE), self.connector.get_available_balance("USD"))

    async def test_a_confirmation_that_is_not_about_the_order_or_lacks_its_id(self):
        orders = []
        for make_result in (
            lambda order_id: None, lambda order_id: [], lambda order_id: {}, lambda order_id: {"order_id": "7"},
            lambda order_id: {"client_oid": "another", "order_id": "7"}, lambda order_id: {"client_oid": order_id},
            *(lambda order_id, value=value: {"client_oid": order_id, "order_id": value}
              for value in (None, "", True, 7.5, [], UNKNOWN)),
        ):
            order_id = self.start_order(amount="0.1")
            with self.subTest(result=make_result(order_id)):
                self.stand_in.change_next_answer(PLACE_PATH, result=make_result(order_id))
                orders.append(await self.outcome_of(order_id))
                self.assert_nobody_knows(orders[-1])
        self.assertTrue(await self.read())
        for order in orders:
            self.assert_found(order)

    async def test_an_unknown_order_that_was_rejected_fails_when_the_look_up_says_so(self):
        order = await self.place_with_error(503, "50001", is_carried_out=True, price="101", order_type=OrderType.LIMIT_MAKER)
        self.assert_nobody_knows(order)
        self.assertTrue(await self.read())
        self.assertIs(OrderState.FAILED, order.current_state)
        self.assertEqual(["BuyOrderCreatedEvent", "MarketOrderFailureEvent"], self.event_names)
        self.assert_found(order)

    async def test_after_a_restart_known_and_unknown_orders_are_looked_up_by_their_client_order_id(self):
        known = (await self.place_order(amount="0.1")).client_order_id
        unknown = (await self.place_with_error(503, "50001", is_carried_out=True)).client_order_id
        await self.restart()
        orders = self.connector.in_flight_orders
        self.assertEqual({known, unknown}, set(orders))
        self.assertEqual(UNKNOWN, orders[unknown].exchange_order_id)
        for order_id in (known, unknown):
            self.stand_in.fill(order_id, "0.1", 99, "0.01")
        self.stand_in.requests.clear()
        self.assertTrue(await self.read())
        self.assertCountEqual([{"client_oid": known}, {"client_oid": unknown}], self.parameters_of(ORDER_PATH))
        self.assertEqual({known, unknown}, {fill.order_id for fill in self.fills})
        self.assertEqual({}, self.connector.in_flight_orders)
        self.assertEqual([], self.stand_in.requests_for(PLACE_PATH))


class TestLookUpThatFails(UnknownOutcomeTestCase):
    async def test_only_the_documented_answer_says_that_an_order_is_not_shown(self):
        order = await self.place_order()
        self.stand_in.refuse_next(ORDER_PATH, *CryptoComDialect.NOT_FOUND)
        self.assertIsNone(await self.connector._request_order_snapshot(order))
        for status, code in (
            (404, "40401"), (400, "40401"), (500, "40401"), (200, "316"), (400, "212"), (400, "40001"), (500, "50001"),
            (408, "40801"), (200, "99999"),
        ):
            with self.subTest(status=status, code=code):
                self.stand_in.refuse_next(ORDER_PATH, status, code)
                with self.assertRaises(PolledRefusalError) as caught:
                    await self.connector._request_order_snapshot(order)
                self.assertEqual((status, code), (caught.exception.status, caught.exception.code))
                self.stand_in.refuse_next(ORDER_PATH, status, code)
                self.assertFalse(await self.read())
                self.assertIs(OrderState.OPEN, order.current_state)

    async def test_after_too_many_requests_nobody_asks_for_a_while(self):
        self.patch(CryptoComExchange, "ORDER_POLL_INTERVAL", 2.0)
        order = await self.place_order()
        for status in (429, 400):  # the code says it, too
            with self.subTest(status=status):
                asked = len(self.stand_in.requests_for(ORDER_PATH))
                self.stand_in.refuse_next(ORDER_PATH, status, CONSTANTS.TOO_MANY_REQUESTS_CODE)
                for _ in range(3):
                    self.assertFalse(await self.read())
                self.assertEqual(asked + 1, len(self.stand_in.requests_for(ORDER_PATH)))
                self.assertIs(OrderState.OPEN, order.current_state)
                await self.until(lambda: not self.connector._has_to_wait)
                self.assertTrue(await self.read())

    async def test_while_the_key_is_refused_no_order_changes_and_no_new_one_is_sent(self):
        order = await self.place_order(amount="0.1")
        for status, code in ((401, "40101"), (400, "40102"), (401, "40103"), (401, "40104"), (401, "99999")):
            with self.subTest(status=status, code=code):
                self.stand_in.refuse_next(ORDER_PATH, status, code)
                self.assertFalse(await self.read())
                self.assertIs(OrderState.OPEN, order.current_state)
                self.assertFalse(self.connector.status_dict["account_balance"])
                refused = await self.place_order(amount="0.1")
                self.assertIs(OrderState.FAILED, refused.current_state)
                self.assertEqual("OrderNotSentError", self.events[-1].error_type)
                await self.connector._update_balances()
                self.assertTrue(self.connector.status_dict["account_balance"])
        self.assertEqual(1, len(self.stand_in.requests_for(PLACE_PATH)))
        self.assertTrue(await self.read())

    async def test_an_exchange_that_does_not_answer_changes_nothing_until_it_does(self):
        self.patch(CryptoComExchange, "ORDER_POLL_INTERVAL", 0.5)
        order = await self.place_with_error(503, "50001", is_carried_out=True)
        self.stand_in.drop_next_request(ORDER_PATH)
        self.assertFalse(await self.read())
        self.assert_nobody_knows(order)
        self.patch(CryptoComExchange, "ORDER_POLL_INTERVAL", 5.0)
        self.assertTrue(await self.read())
        self.assert_found(order)


class TestLogs(UnknownOutcomeTestCase):
    async def test_no_log_line_and_no_event_has_a_key_an_account_or_a_signature(self):
        """The error answers of the stand-in repeat the request with all of it, as the documentation has it."""
        with self.assertLogs(level="DEBUG") as logs:
            order = await self.place_order(amount="0.1")
            await self.place_with_error(400, "213", is_carried_out=False)
            for status, code in ((400, "204"), (401, "40101"), (503, "50001"), (429, "42901")):
                await self.place_with_error(status, code, is_carried_out=True)
            self.stand_in.fill(order.client_order_id, "0.05", 99, "-0.01")
            for status, code in ((200, "40401"), (500, "50001"), (401, "40101")):
                self.stand_in.refuse_next(ORDER_PATH, status, code)
            self.stand_in.change_next_answer(ORDER_PATH, result=None, message=self.dialect.account)
            await self.read()
            await self.read()
        self.assertEqual(6, len(self.stand_in.requests_for(PLACE_PATH)))
        self.assertGreaterEqual(len(self.stand_in.requests_for(ORDER_PATH)), 6)
        said = "\n".join([*logs.output, *map(repr, self.events)])
        self.assertIn("HTTP 503, code 50001: ERR_INTERNAL", said)
        self.assertEqual([], [secret for secret in self.stand_in.secrets() if secret in said])
