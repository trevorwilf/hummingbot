"""What proves that there is no order, and what happens to one if nobody can say whether the exchange has it.

An unknown answer never counts as not placed, cancelled or filled. Such an order is open and keeps what it holds, it is never
sent again, and the look-up by its client order id says what became of it.
"""

import asyncio
import json
import time
from decimal import Decimal
from test.hummingbot.connector.exchange.crypto_com.crypto_com_dialect import CryptoComDialect, CryptoComOrdersTestCase
from types import SimpleNamespace
from typing import List

from hummingbot.connector.exchange.crypto_com import crypto_com_constants as CONSTANTS
from hummingbot.connector.exchange.crypto_com.crypto_com_exchange import CryptoComExchange
from hummingbot.connector.utilities.polled_exchange import (
    polled_constants,
    polled_exchange_base,
    polled_order_book_data_source,
)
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
        """
        Whether the exchange has carried out the request or not: the answer is the same, so nobody can tell. After HTTP 401 and
        403 no other order would be sent, until the balances can be read again.
        """
        orders: List[InFlightOrder] = []
        for status, code in answers:
            for is_carried_out in (True, False):
                with self.subTest(status=status, code=code, is_carried_out=is_carried_out):
                    orders.append(await self.place_with_error(status, code, is_carried_out))
                    self.assert_nobody_knows(orders[-1])
                    self.assertIs(status not in (401, 403), self.connector.status_dict["account_balance"])
                    await self.connector._update_balances()
                    self.assertTrue(self.connector.status_dict["account_balance"])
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


class TestAnswersToOtherRequests(UnknownOutcomeTestCase):
    def assert_mismatch_logged_once(self, logs, order_id):
        line, = logs.output
        self.assertIn(order_id, line)
        self.assertIn("The id or method of the answer does not match the signed request.", line)
        self.assertNotIn("private/", line)
        self.assertNotIn("code 213", line)
        self.assertNotIn("code 40401", line)
        self.assertEqual([], [secret for secret in self.stand_in.secrets() if secret in line])

    async def test_a_balance_answer_for_an_earlier_request_stops_a_waiting_order(self):
        path = CryptoComDialect.BALANCES_PATH
        earlier_id = json.loads(self.stand_in.requests_for(path)[-1].body)["id"]
        throttler = self.connector.throttler
        limit, _ = throttler.get_related_limits(CONSTANTS.CREATE_ORDER_METHOD)
        limit.limit, limit.time_interval = 1, 60
        async with throttler.execute_task(limit_id=CONSTANTS.CREATE_ORDER_METHOD):
            pass  # use the budget for placing, leaving the budget for balances available
        budget = self.patch(throttler, "execute_task", wraps=throttler.execute_task)
        order_id = self.start_order()
        await self.until(lambda: budget.called)
        budget.assert_called_once_with(limit_id=CONSTANTS.CREATE_ORDER_METHOD)
        self.assertIn(order_id, self.saved_orders())
        self.stand_in.set_balance("USD", 2000, 1800)
        self.stand_in.change_next_answer(path, id=earlier_id)
        with self.assertRaisesRegex(PolledAnswerIncompleteError, "does not match the signed request"):
            await self.connector._update_balances()
        self.assertNotEqual(earlier_id, json.loads(self.stand_in.requests_for(path)[-1].body)["id"])
        self.assertEqual(Decimal(1000), self.connector.get_balance("USD"))
        throttler._task_logs.clear()  # the budget is available again
        self.assertIs(OrderState.FAILED, (await self.outcome_of(order_id)).current_state)
        failure, = self.events
        self.assertEqual((order_id, "OrderNotSentError"), (failure.order_id, failure.error_type))
        self.assertIn("last request for the balances has failed", failure.error_message)
        self.assertNotIn(order_id, self.saved_orders())
        self.assertEqual([], self.stand_in.requests_for(PLACE_PATH))

    async def test_neither_a_refusal_nor_a_confirmation_for_another_request_decides_the_placing(self):
        orders = []
        for change in ({"id": 999999}, {"method": CONSTANTS.ORDER_DETAIL_METHOD}):
            for refusal in (True, False):
                with self.subTest(change=change, refusal=refusal):
                    if refusal:
                        self.dialect.more_in_refusals = change
                        self.stand_in.refuse_next(PLACE_PATH, *CryptoComDialect.INVALID_QUANTITY, is_carried_out=True)
                    else:
                        self.stand_in.change_next_answer(PLACE_PATH, **change, message=self.dialect.account)
                    with self.assertLogs(self.connector.logger(), level="WARNING") as logs:
                        order = await self.place_order(amount="0.1")
                    self.assert_mismatch_logged_once(logs, order.client_order_id)
                    self.assert_nobody_knows(order)
                    self.assertNotIn(order.client_order_id, self.connector._shown_orders)
                    orders.append(order)
        await self.connector._update_balances()
        self.assertEqual(900 - len(orders) * Decimal("9.9") * (1 + self.TAKER_FEE), self.connector.get_available_balance("USD"))
        self.assertTrue(await self.read())
        self.assertCountEqual([{"client_oid": order.client_order_id} for order in orders], self.parameters_of(ORDER_PATH))
        for order in orders:
            self.assert_found(order)
        self.assert_only_these_were_sent(*(order.client_order_id for order in orders))

    async def test_a_refusal_and_a_not_found_without_the_id_or_method_prove_nothing(self):
        """Made-up omissions. The stand-in carries out the order despite the error and hides it for one look-up."""
        self.patch(polled_constants, "MISSING_ORDER_MIN_SECONDS", 0.0)
        first = await self.place_order(amount="0.1")
        self.stand_in.end_order(first.client_order_id, CryptoComDialect.EXPIRED)
        self.assertTrue(await self.read())
        self.assertTrue(self.connector._has_found_an_order)  # a matching not-found answer would count now
        refusal = self.dialect.refusal

        def incomplete_refusal(status, code):
            status, answer = refusal(status, code)
            for name in missing:
                del answer[name]
            return status, answer

        self.patch(self.dialect, "refusal", incomplete_refusal)
        for missing in (("id",), ("method",), ("id", "method")):
            with self.subTest(missing=missing):
                with self.assertLogs(self.connector.logger(), level="WARNING") as logs:
                    order = await self.place_with_error(*CryptoComDialect.INVALID_QUANTITY, is_carried_out=True)
                order_id = order.client_order_id
                self.assert_mismatch_logged_once(logs, order_id)
                self.assert_nobody_knows(order)
                self.stand_in.hide_order(order_id)
                with self.assertLogs(self.connector.logger(), level="WARNING") as logs:
                    self.assertFalse(await self.read())
                self.assert_mismatch_logged_once(logs, order_id)
                self.assertNotIn(order_id, self.connector._misses)
                self.assertIn(order_id, self.connector._holds)
                self.assert_nobody_knows(order)
                self.stand_in.hide_order(order_id, seconds=0)
                self.assertTrue(await self.read())
                self.assert_found(order)
                self.assertEqual(2, self.parameters_of(ORDER_PATH).count({"client_oid": order_id}))

    async def test_not_found_for_another_request_breaks_a_run_of_two_misses(self):
        self.patch(polled_constants, "MISSING_ORDER_MIN_SECONDS", 0.0)
        self.patch(polled_constants, "MISSING_ORDER_CHECK_INTERVAL", 0.0)
        first = await self.place_order(amount="0.1")
        self.stand_in.end_order(first.client_order_id, CryptoComDialect.EXPIRED)
        self.assertTrue(await self.read())  # the look-up can find an order
        self.assertIs(OrderState.CANCELED, first.current_state)
        order = await self.place_with_error(503, "50001", is_carried_out=True)
        order_id = order.client_order_id
        self.stand_in.hide_order(order_id)
        for change in ({"id": 999999}, {"method": CONSTANTS.CANCEL_ORDER_METHOD}):
            with self.subTest(change=change):
                for _ in range(2):
                    self.assertTrue(await self.read())
                self.assertEqual(2, len(self.connector._misses[order_id]))
                self.stand_in.change_next_answer(ORDER_PATH, **change)
                with self.assertLogs(self.connector.logger(), level="WARNING") as logs:
                    self.assertFalse(await self.read())
                self.assert_mismatch_logged_once(logs, order_id)
                self.assertNotIn(order_id, self.connector._misses)
                self.assertNotIn(order_id, self.connector._refused_orders)
                self.assert_nobody_knows(order)
        self.stand_in.hide_order(order_id, seconds=0)
        self.assertTrue(await self.read())
        self.assert_found(order)
        self.assert_only_these_were_sent(first.client_order_id, order_id)

    async def test_a_fill_in_the_wrong_answer_is_booked_only_on_the_next_good_look_up(self):
        order = await self.place_with_error(503, "50001", is_carried_out=True)
        order_id = order.client_order_id
        self.stand_in.fill(order_id, "0.1", 99, "0.01")
        for change in ({"id": self.dialect.account}, {"method": self.dialect.key}):
            self.stand_in.change_next_answer(ORDER_PATH, **change)
            with self.assertLogs(self.connector.logger(), level="WARNING") as logs:
                self.assertFalse(await self.read())
            self.assert_mismatch_logged_once(logs, order_id)
            self.assert_nobody_knows(order)
            self.assertNotIn(order_id, self.connector._shown_orders)
            self.assertEqual([], self.fills)
        self.assertTrue(await self.read())
        self.assertEqual([{"client_oid": order_id}] * 3, self.parameters_of(ORDER_PATH))
        self.assertEqual((OrderState.FILLED, 1), (order.current_state, len(self.fills)))
        self.assert_found(order)

    async def test_a_confirmation_for_another_request_does_not_confirm_a_cancel(self):
        for change in ({"id": 999999}, {"method": CONSTANTS.CREATE_ORDER_METHOD}):
            with self.subTest(change=change):
                order = await self.place_order(amount="0.1")
                order_id = order.client_order_id
                self.stand_in.change_next_answer(CryptoComDialect.CANCEL_PATH, **change)
                with self.assertLogs(self.connector.logger(), level="WARNING") as logs:
                    self.assertFalse(await self.cancel(order))
                self.assert_mismatch_logged_once(logs, order_id)
                self.assertIs(OrderState.OPEN, order.current_state)
                self.assertNotIn(order_id, self.connector.accepted_cancellations)
                self.assertNotIn({"client_oid": order_id}, self.parameters_of(ORDER_PATH))
                self.assertTrue(await self.read())
                self.assertIs(OrderState.CANCELED, order.current_state)
                self.assert_sent_once(order_id)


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
        await self.assert_unknown((200, "213"), (401, "213"), (403, "213"), (408, "213"), (429, "213"))

    async def test_a_listed_code_that_comes_with_an_order(self):
        """Made up. The documentation has a result only with a success, so nobody knows which of the two is right."""
        refusal = self.dialect.refusal

        def refusal_with_an_order(status, code):
            status, answer = refusal(status, code)
            return status, {**answer, "result": {"order_id": "7"}} if code in REFUSALS else answer

        self.patch(self.dialect, "refusal", refusal_with_an_order)
        await self.assert_unknown((400, "213"), (400, "308"))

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
        """Nothing here proves that it will not come late. What ends such an order is in test_crypto_com_missing_orders.py."""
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
            # The documentation has a whole number of 64 bits. With another text as its id no look-up would fit the order.
            *(lambda order_id, value=value: {"client_oid": order_id, "order_id": value}
              for value in (None, "", True, 7.5, [], UNKNOWN, "null", "E-1", "0", 0, "-7", "7.0", "1e5", " 7", "7" * 20,
                            2 ** 63, str(2 ** 63), "9" * 19)),
        ):
            order_id = self.start_order(amount="0.1")
            with self.subTest(result=make_result(order_id)):
                self.stand_in.change_next_answer(PLACE_PATH, result=make_result(order_id))
                orders.append(await self.outcome_of(order_id))
                self.assert_nobody_knows(orders[-1])
        self.assertTrue(await self.read())
        for order in orders:
            self.assert_found(order)

    async def test_a_look_up_without_an_id_that_can_be_right_leaves_the_order_unknown(self):
        """The order would keep the wrong id, and no later report would fit it. The last one here is the largest there can be."""
        order = await self.place_with_error(503, "50001", is_carried_out=True)
        right_id = self.stand_in.orders[order.client_order_id].exchange_order_id
        for value in (2 ** 63, str(2 ** 63), "9" * 19, "7" * 20, "null", None, f" {right_id}", f"{right_id}\n"):
            with self.subTest(value=value):
                self.change_next_row(order, order_id=value)
                self.assertFalse(await self.read())
                self.assert_nobody_knows(order)
        self.stand_in.orders[order.client_order_id].exchange_order_id = str(2 ** 63 - 1)
        self.stand_in.fill(order.client_order_id, "0.1", 99, "0.01")
        self.assertTrue(await self.read())
        self.assert_found(order)
        self.assertIs(OrderState.FILLED, order.current_state)

    async def test_an_unknown_order_that_was_rejected_fails_when_the_look_up_says_so(self):
        order = await self.place_with_error(503, "50001", is_carried_out=True, price="101", order_type=OrderType.LIMIT_MAKER)
        self.assert_nobody_knows(order)
        self.assertTrue(await self.read())
        self.assertIs(OrderState.FAILED, order.current_state)
        self.assertEqual(["BuyOrderCreatedEvent", "MarketOrderFailureEvent"], self.event_names)
        self.assert_found(order)

    async def test_a_report_about_another_instrument_does_not_end_an_unknown_order(self):
        order = await self.place_with_error(503, "50001", is_carried_out=True)
        for symbol in ("BTCUSD-PERP", "COIN_USDT", self.OTHER_SYMBOL):
            for changes in ({"status": "REJECTED"}, {
                    "status": "FILLED", "cumulative_quantity": "0.1", "cumulative_value": "9.9", "avg_price": "99"}):
                with self.subTest(symbol=symbol, changes=changes):
                    self.change_next_row(order, instrument_name=symbol, **changes)
                    self.assertFalse(await self.read())
                    self.assert_nobody_knows(order)
        self.assertTrue(await self.read())
        self.assert_found(order)

    async def test_after_a_restart_known_and_unknown_orders_are_looked_up_by_their_client_order_id(self):
        known = (await self.place_order(amount="0.1")).client_order_id
        unknown = (await self.place_with_error(503, "50001", is_carried_out=True)).client_order_id
        self.assertEqual([], self.parameters_of(ORDER_PATH))
        await self.restart()
        orders = self.connector.in_flight_orders
        self.assertEqual({known, unknown}, set(orders))
        self.assertEqual(UNKNOWN, orders[unknown].exchange_order_id)
        for order_id in (known, unknown):
            self.stand_in.fill(order_id, "0.1", 99, "0.01")
        self.assertTrue(await self.read())
        self.assertCountEqual([{"client_oid": known}, {"client_oid": unknown}], self.parameters_of(ORDER_PATH))
        self.assertCountEqual([known, unknown], [fill.order_id for fill in self.fills])
        self.assertEqual({}, self.connector.in_flight_orders)
        self.assertTrue(await self.read())
        self.assertEqual(2, len(self.fills))
        self.assert_only_these_were_sent(known, unknown)  # by all requests, also those of the restart

    async def test_after_a_restart_no_new_order_is_sent_before_each_one_that_came_back_was_looked_up(self):
        """An error is no look-up, also if it has the code for not found. The documented answer of not found is one."""
        known = (await self.place_order(amount="0.1")).client_order_id
        self.stand_in.drop_next_request(PLACE_PATH, is_closed=True)
        never_arrived = (await self.place_order(amount="0.1")).client_order_id
        await self.restart()

        async def assert_refused(left: int):
            refused = await self.place_order(amount="0.1")
            self.assertIs(OrderState.FAILED, refused.current_state)
            self.assertIn(f"That is still to come for {left} of them", self.events[-1].error_message)
            self.assert_only_these_were_sent(known, never_arrived)

        await assert_refused(left=2)
        for status, code in ((500, "50001"), (404, "40401")):
            with self.subTest(status=status, code=code):
                self.stand_in.refuse_next(ORDER_PATH, status, code)  # for the first order, which is the known one
                self.assertFalse(await self.read())
                await assert_refused(left=1)
        self.assertTrue(await self.read())
        new = await self.place_order(amount="0.1")
        self.assertIs(OrderState.OPEN, new.current_state)
        self.assertEqual(UNKNOWN, self.connector.in_flight_orders[never_arrived].exchange_order_id)
        self.assert_only_these_were_sent(known, never_arrived, new.client_order_id)


class TestHolds(UnknownOutcomeTestCase):
    async def test_pending_keeps_the_hold_through_balance_reads_and_a_restart(self):
        order = await self.place_with_error(503, "50001", True, amount="5")
        order_id = order.client_order_id
        self.assert_nobody_knows(order)
        left = 900 - 5 * 99 * (1 + self.TAKER_FEE)
        self.stand_in.orders[order_id].state = "PENDING"
        for restart in (False, True):
            if restart:
                await self.restart()
                order = self.connector.in_flight_orders[order_id]
            self.assertTrue(await self.read())
            self.assert_found(order)
            self.assertIs(OrderState.OPEN, order.current_state)
            await self.connector._update_balances()
            self.assertIn("polled_hold", self.saved_orders()[order_id])
            self.assertEqual(left, self.connector.get_available_balance("USD"))
            self.assertIs(OrderState.FAILED, (await self.place_order(amount="5")).current_state)
        self.stand_in.orders[order_id].state = "NEW"
        self.assertTrue(await self.read())
        self.assertEqual(left, self.connector.get_available_balance("USD"))
        self.stand_in.set_balance("USD", 1000, 400)
        await self.connector._update_balances()
        self.assertEqual(Decimal(400), self.connector.get_available_balance("USD"))
        self.assertNotIn("polled_hold", self.saved_orders()[order_id])
        self.assert_only_these_were_sent(order_id)

    async def test_active_or_an_end_also_allows_the_next_balance_to_release_a_pending_hold(self):
        for status in ("ACTIVE", "REJECTED"):
            with self.subTest(status=status):
                order = await self.place_order()
                order_id = order.client_order_id
                self.stand_in.orders[order_id].state = "PENDING"
                self.assertTrue(await self.read())
                await self.connector._update_balances()
                self.assertIn(order_id, self.connector._holds)
                self.stand_in.orders[order_id].state = status
                self.assertTrue(await self.read())
                self.assertIn(order_id, self.connector._holds)
                await self.connector._update_balances()
                self.assertNotIn(order_id, self.connector._holds)
                self.assertIs(OrderState.OPEN if status == "ACTIVE" else OrderState.FAILED, order.current_state)
                self.assert_sent_once(order_id)

    async def test_a_confirmed_order_keeps_its_hold_until_a_look_up_has_shown_it(self):
        """
        The confirmation says only that the request has arrived. Until the exchange has taken the order its balance is the one
        from before, and a second order could be placed with the same money.
        """
        order_id = (await self.place_order(amount="5")).client_order_id
        self.stand_in.hide_order(order_id)
        left = 900 - 5 * 99 * (1 + self.TAKER_FEE)
        for has_restart in (False, True):
            with self.subTest(has_restart=has_restart):
                if has_restart:
                    await self.restart()
                order = self.connector.in_flight_orders[order_id]
                self.assertEqual(self.stand_in.orders[order_id].exchange_order_id, order.exchange_order_id)
                for _ in range(2):
                    self.assertTrue(await self.read())
                    await self.connector._update_balances()
                    self.assertEqual(left, self.connector.get_available_balance("USD"))
                refused = await self.place_order(amount="5")
                self.assertIs(OrderState.FAILED, refused.current_state)
                self.assertIn("The available balance of USD is lower", self.events[-1].error_message)
        self.stand_in.hide_order(order_id, seconds=0)  # from now on it is shown
        self.assertTrue(await self.read())
        self.assertEqual(left, self.connector.get_available_balance("USD"))  # the last balance is from before that
        self.stand_in.set_balance("USD", 1000, 400)
        await self.connector._update_balances()
        self.assertEqual(Decimal(400), self.connector.get_available_balance("USD"))
        self.assert_only_these_were_sent(order_id)

    async def test_a_report_that_cannot_be_used_does_not_end_the_hold_of_a_confirmed_order(self):
        """It shows that the exchange has the order, so the order never ends as a missing one. It says nothing about the money."""
        order = await self.place_order(amount="5")
        left = 900 - 5 * 99 * (1 + self.TAKER_FEE)
        for changes in ({"status": "DONE"}, {"cumulative_quantity": "abc"}, {"instrument_name": self.OTHER_SYMBOL}):
            with self.subTest(changes=changes):
                self.connector._shown_orders.clear()  # the answer to the placing or the report before has shown it already
                self.change_next_row(order, **changes)
                self.assertFalse(await self.read())
                self.assertIn(order.client_order_id, self.connector._shown_orders)
                await self.connector._update_balances()
                self.assertEqual(left, self.connector.get_available_balance("USD"))
        self.assertTrue(await self.read())
        self.stand_in.set_balance("USD", 1000, 400)
        await self.connector._update_balances()
        self.assertEqual(Decimal(400), self.connector.get_available_balance("USD"))

    async def test_the_look_up_that_shows_an_order_leads_to_a_new_balance_without_another_pass(self):
        await self.start_until_ready()
        order_id = (await self.place_order(amount="5")).client_order_id
        self.assertIn(order_id, self.connector._holds)
        self.stand_in.set_balance("USD", 1000, 400)
        self.assertTrue(await self.read())
        await self.until(lambda: not self.connector._holds, seconds=5)
        self.assertEqual(Decimal(400), self.connector.get_available_balance("USD"))


class TestLongOutage(UnknownOutcomeTestCase):
    PASSES, SECONDS = 12, 300  # one hour, in which each pass asks for the balances and for every order

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.moment = time.monotonic()  # it stands still from here on, unless this test moves it
        for module in (polled_exchange_base, polled_order_book_data_source):
            self.patch(module, "time", SimpleNamespace(monotonic=lambda: self.moment))

    async def one_pass(self) -> bool:
        """What the loop does in each pass. True if everything could be read."""
        self.moment += self.SECONDS
        self.now += self.SECONDS
        self.connector._set_current_timestamp(self.now)
        await self.connector._status_polling_loop_fetch_updates()
        return not self.connector.is_balance_settling

    def events_of(self, order: InFlightOrder) -> List[str]:
        return [type(event).__name__ for event in self.events if event.order_id == order.client_order_id]

    async def test_after_an_hour_without_an_answer_all_orders_are_brought_up_to_date_at_once(self):
        """
        All that the exchange has. The one that never arrived is still open then: an hour without an answer says nothing about
        it. It ends when the exchange has said three times in a row that it does not have it, and not before.
        """
        filled, expired, rejected, resting = [await self.place_order(amount="0.5") for _ in range(4)]
        self.stand_in.fill(expired.client_order_id, "0.2", 99, "0.01")
        self.assertEqual([True, True], [await self.one_pass() for _ in range(2)])  # the second balance ends the holds
        # The exchange goes silent while two orders are being placed. It has got the first one of them only.
        await self.connector._update_quotes([self.PAIR])
        self.stand_in.lose_next_answer(PLACE_PATH, is_closed=True)
        lost = await self.place_order(amount="0.5")
        self.stand_in.drop_next_request(PLACE_PATH, is_closed=True)
        never_arrived = await self.place_order(amount="0.5")
        orders = [filled, expired, rejected, resting, lost, never_arrived]
        order_ids = [order.client_order_id for order in orders]
        hold = 99 * Decimal("0.5") * (1 + self.TAKER_FEE)

        before, asked = [order.to_json() for order in orders], len(self.parameters_of(ORDER_PATH))
        for number in range(self.PASSES):
            if number == 5:
                self.stand_in.fill(filled.client_order_id, "0.2", 98, "0.01")
                self.stand_in.fill(filled.client_order_id, "0.3", 99, "0.02")
                self.stand_in.fill(expired.client_order_id, "0.1", 98, "0.02")
                self.stand_in.end_order(expired.client_order_id, CryptoComDialect.EXPIRED)
                self.stand_in.end_order(rejected.client_order_id, CryptoComDialect.REJECTED)
                self.stand_in.fill(lost.client_order_id, "0.5", 97, "0.03")
            self.stand_in.drop_next_request(CryptoComDialect.BALANCES_PATH, is_closed=True)
            for _ in orders:
                self.stand_in.drop_next_request(ORDER_PATH, is_closed=True)
            self.assertFalse(await self.one_pass())
            self.assertEqual(before, [order.to_json() for order in orders])
            self.assertEqual(900 - 2 * hold, self.connector.get_available_balance("USD"))
        self.assertEqual(self.PASSES * order_ids, [
            parameters["client_oid"] for parameters in self.parameters_of(ORDER_PATH)[asked:]])
        self.assertEqual(set(order_ids), set(self.saved_orders()))
        # The prices are an hour old, too, so nothing new is sent.
        refused = await self.place_order(amount="0.1")
        self.assertIs(OrderState.FAILED, refused.current_state)
        self.assertIn("There is no good price of COIN-USD", self.events[-1].error_message)

        self.stand_in.set_balance("USD", 1000, 700)
        created, booked, failed = "BuyOrderCreatedEvent", "OrderFilledEvent", "MarketOrderFailureEvent"
        still_open, has_failed = (OrderState.OPEN, [created]), (OrderState.FAILED, [created, failed])
        # The first pass does it all for the orders that the exchange has, and nothing comes twice. What an order holds goes with
        # the first balance that is asked for after its outcome is known. For the last order the third answer comes in pass 3.
        for never_arrived_is, held in ((still_open, 2 * hold), (still_open, hold), (has_failed, hold), (has_failed, 0)):
            self.assertTrue(await self.one_pass())
            if never_arrived_is is still_open:
                self.assert_nobody_knows(never_arrived)
            else:
                await self.until(lambda: not never_arrived.is_open, seconds=5)  # the tracker reports it a moment later
            self.assertEqual([
                (OrderState.FILLED, [created, booked, "BuyOrderCompletedEvent"]),
                (OrderState.CANCELED, [created, booked, booked, "OrderCancelledEvent"]),
                has_failed, still_open, (OrderState.FILLED, [created, booked, "BuyOrderCompletedEvent"]), never_arrived_is,
            ], [(order.current_state, self.events_of(order)) for order in orders])
            self.assertEqual(700 - held, self.connector.get_available_balance("USD"))
        self.assertEqual({
            filled.client_order_id: [(Decimal("0.5"), Decimal("98.6"), Decimal("0.03"))],
            expired.client_order_id: [
                (Decimal("0.2"), Decimal(99), Decimal("0.01")), (Decimal("0.1"), Decimal(98), Decimal("0.02"))],
            lost.client_order_id: [(Decimal("0.5"), Decimal(97), Decimal("0.03"))],
        }, {
            order.client_order_id: [
                (fill.fill_base_amount, fill.fill_price, fill.fee.flat_fees[0].amount) for fill in order.order_fills.values()]
            for order in orders if order.order_fills})
        self.assertEqual("PolledOrderMissingError", next(
            event for event in self.events
            if type(event).__name__ == failed and event.order_id == never_arrived.client_order_id).error_type)
        self.assertEqual({resting.client_order_id}, set(self.connector.in_flight_orders))
        self.assertEqual({resting.client_order_id}, set(self.saved_orders()))
        self.assert_only_these_were_sent(*order_ids)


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
                await self.connector._update_balances()  # after HTTP 401 the next order would not be sent otherwise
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
