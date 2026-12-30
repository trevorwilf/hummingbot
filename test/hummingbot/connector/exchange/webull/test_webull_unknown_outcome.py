"""What the connector for Webull makes of an order if nobody can say whether Webull has it. It talks to the stand-in exchange."""

import asyncio
import math
import time
from dataclasses import replace
from decimal import Decimal
from test.hummingbot.connector.exchange.webull.test_webull_orders import (
    CANCELLED,
    COMPLETED,
    CREATED,
    FAILURE,
    FILL,
    PLACE,
    REPORTED,
    WebullOrdersTestCase,
)
from test.hummingbot.connector.exchange.webull.test_webull_rules_and_balances import BALANCES, ORDER
from test.hummingbot.connector.exchange.webull.webull_dialect import WebullDialect
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from hummingbot.connector.exchange.webull import webull_constants as CONSTANTS
from hummingbot.connector.utilities.polled_exchange import (
    polled_constants,
    polled_exchange_base,
    polled_order_book_data_source,
)
from hummingbot.connector.utilities.polled_exchange.polled_errors import (
    PolledAnswerIncompleteError,
    PolledAuthError,
    PolledRefusalError,
)
from hummingbot.core.data_type.in_flight_order import InFlightOrder, OrderState

UNKNOWN = polled_constants.UNKNOWN_EXCHANGE_ORDER_ID
LISTED = ("OPENAPI_NO_NIGHT_TRADING_TIME", "TRADING_SESSION_MUST_BE_CORE")


class UnknownOutcomeTestCase(WebullOrdersTestCase):
    def assert_unknown(self, order: InFlightOrder, is_on_exchange: bool = True):
        """It is open, tracked and held, and was sent once."""
        order_id = order.client_order_id
        self.assertEqual((OrderState.OPEN, UNKNOWN), (order.current_state, order.exchange_order_id))
        self.assertIs(order, self.connector.in_flight_orders.get(order_id))
        self.assertIn(order_id, self.connector._holds)
        self.assertEqual([CREATED], self.names_of(order_id))
        self.assertEqual(1, len(self.sent_orders(order_id)))
        self.assertEqual(is_on_exchange, order_id in self.stand_in.orders)

    def assert_known(self, order: InFlightOrder):
        """It has the id that Webull has given it, and was not sent once more for that."""
        on_exchange = self.stand_in.orders[order.client_order_id]
        self.assertEqual((OrderState.OPEN, on_exchange.exchange_order_id), (order.current_state, order.exchange_order_id))
        self.assertEqual(1, len(self.sent_orders(order.client_order_id)))

    async def place_with_unknown_outcome(self, amount: str = "0.1") -> InFlightOrder:
        """Webull has the order, but the connector does not know that."""
        self.stand_in.refuse_next(PLACE, 503, "BUSY", is_carried_out=True)
        order = await self.place(amount=amount)
        self.assert_unknown(order)
        return order


class TestWhatIsARefusal(UnknownOutcomeTestCase):
    async def test_a_documented_refusal_fails_the_order(self):
        self.assertEqual(set(LISTED), CONSTANTS.WEBULL_PLACE_REFUSAL_CODES)
        for status, code in (*((417, code) for code in LISTED), (429, "TOO_MANY_REQUESTS"), (429, "")):
            with self.subTest(status=status, code=code):
                self.stand_in.refuse_next(PLACE, status, code)
                order = await self.place()
                order_id = order.client_order_id
                self.assertEqual((OrderState.FAILED, [FAILURE]), (order.current_state, self.names_of(order_id)))
                error_type, text = self.failure_of(order_id)
                self.assertEqual("PolledRefusalError", error_type)
                self.assertIn(f"HTTP {status}, code {code or 'not known'}", text)
                self.assertNotIn(order_id, self.connector.in_flight_orders)
                self.assertEqual(1, len(self.sent_orders(order_id)))
        self.assertTrue(await self.read())
        self.assertEqual(0, self.number_of_requests(ORDER))  # there is nothing to look up

    async def test_any_other_error_is_unknown_and_the_lookup_says_what_is_true(self):
        """A 417 with a code that is not listed among them, a listed code with another status, and every 5xx."""
        answers = [(417, code) for code in (
            "OPENAPI_DAY_BUYING_POWER_INSUFFICIENT", "OPENAPI_PARAM_ERR", "INVALID_PARAMETER", "SOMETHING_NEW", "", "a text")]
        answers += [(400, "BAD_REQUEST"), (403, "ACCOUNT_ACCESS_DENIED"), (404, "NOT_FOUND"), (409, "CONFLICT")]
        answers += [(status, LISTED[0]) for status in (400, 403, 500, 502, 503, 504)]
        orders = []
        for status, code in answers:
            for is_carried_out in (False, True):
                with self.subTest(status=status, code=code, is_carried_out=is_carried_out):
                    self.stand_in.refuse_next(PLACE, status, code, is_carried_out=is_carried_out)
                    orders.append(await self.place(amount="0.1"))
                    self.assert_unknown(orders[-1], is_on_exchange=is_carried_out)
                    if status == 403:
                        self.assertFalse(self.connector.status_dict["account_balance"])
                        await self.connector._update_balances()
        self.assertTrue(await self.read())
        for order in orders:
            if order.client_order_id in self.stand_in.orders:
                self.assert_known(order)
            else:
                self.assert_unknown(order, is_on_exchange=False)
        self.assertEqual(len(answers), len(self.stand_in.orders))

    async def test_a_refusal_that_was_cut_is_unknown_even_if_its_code_is_still_there(self):
        for code in LISTED:
            with self.subTest(code=code):
                self.stand_in.refuse_next(PLACE, 417, code, is_carried_out=True, is_cut=True)
                self.assert_unknown(await self.place(amount="0.1"))

    async def test_only_an_answer_of_webull_can_be_a_refusal(self):
        is_refusal = self.connector._is_place_refusal
        self.assertTrue(is_refusal(PolledRefusalError(417, LISTED[0], "made up")))
        self.assertTrue(is_refusal(PolledRefusalError(429, "", "made up")))
        for error in (
            PolledAuthError("made up"), PolledAnswerIncompleteError("made up"), asyncio.TimeoutError(), ConnectionError(),
            PolledRefusalError(401, LISTED[0], "made up"), PolledRefusalError(417, "", "made up"),
            PolledRefusalError(417, LISTED[0].lower(), "made up"),
        ):
            with self.subTest(error=repr(error)):
                self.assertFalse(is_refusal(error))

    async def test_an_order_that_never_left_fails(self):
        self.stand_in.stop()
        try:
            order = await self.place()
        finally:
            self.stand_in.start()
        self.assertEqual(OrderState.FAILED, order.current_state)
        self.assertEqual("NoConnectionError", self.failure_of(order.client_order_id)[0])
        self.assertEqual(0, self.number_of_requests(PLACE))
        self.assert_known(await self.place())


class TestTheAnswerToThePlacing(UnknownOutcomeTestCase):
    async def test_a_lost_answer_is_resolved_by_the_lookup_by_client_order_id(self):
        self.patch(polled_constants, "PLACE_ORDER_TIMEOUT", 1.0)
        for fault in ({}, {"is_closed": True}, {"has_headers": True}, {"has_headers": True, "is_closed": True}):
            with self.subTest(**fault):
                self.stand_in.lose_next_answer(PLACE, **fault)
                order = await self.place(amount="0.1")
                self.assert_unknown(order)
                self.assertTrue(await self.read())
                self.assert_known(order)
                asked_for = [request.parameters["client_order_id"] for request in self.stand_in.requests_for(ORDER)]
                self.assertIn(order.client_order_id, asked_for)
                self.assertNotIn(UNKNOWN, asked_for)

    async def test_what_has_become_of_the_order_before_the_lookup_is_reported_in_full(self):
        for filled, end, state, names in (
            ("0.1", None, OrderState.FILLED, [CREATED, FILL, COMPLETED]),
            ("0.04", WebullDialect.CANCELED, OrderState.CANCELED, [CREATED, FILL, CANCELLED]),
            (None, WebullDialect.CANCELED, OrderState.CANCELED, [CREATED, CANCELLED]),
            (None, WebullDialect.FAILED, OrderState.FAILED, [CREATED, FAILURE]),
        ):
            with self.subTest(filled=filled, end=end):
                order = await self.place_with_unknown_outcome()
                order_id = order.client_order_id
                if filled is not None:
                    self.stand_in.fill(order_id, filled, "100", fee="0.1")
                if end is not None:
                    self.stand_in.end_order(order_id, end)
                self.assertTrue(await self.read())
                self.assertEqual((state, names), (order.current_state, self.names_of(order_id)))
                self.assertNotIn(order_id, self.connector.in_flight_orders)
                self.assertEqual(1, len(self.sent_orders(order_id)))

    async def test_a_good_status_without_a_usable_id_is_unknown(self):
        for changes in (
            {"order_id": None}, {"order_id": ""}, {"order_id": 7}, {"order_id": UNKNOWN}, {"client_order_id": "another"},
            {"client_order_id": None}, None,
            {"order_id": " MADE-UP-1"}, {"order_id": "MADE-UP-1 "},  # without the blank it would be one
        ):
            with self.subTest(changes=changes):
                if changes is None:
                    self.stand_in.cut_next_answer(PLACE)
                else:
                    self.stand_in.change_next_answer(PLACE, **changes)
                order = await self.place(amount="0.1")
                self.assert_unknown(order)
                self.assertTrue(await self.read())
                self.assert_known(order)

    async def test_the_answer_need_not_repeat_the_client_order_id(self):
        """The documentation does not call any of its fields required."""
        with patch.object(WebullDialect, "_order_row", staticmethod(lambda order: {"order_id": order.exchange_order_id})):
            self.assert_known(await self.place())

    async def test_the_answer_counts_also_after_a_stop(self):
        """The result of a read is dropped then. But this order is there."""
        post, has_come, may_go_on = self.connector._api_post, asyncio.Event(), asyncio.Event()

        async def post_and_wait(**kwargs):
            answer = await post(**kwargs)
            has_come.set()
            await may_go_on.wait()
            return answer

        self.patch(self.connector, "_api_post", post_and_wait)
        order_id = self.start_order()
        await asyncio.wait_for(has_come.wait(), timeout=20)
        await self.connector.stop_network()
        may_go_on.set()
        self.assert_known(await self.outcome_of(order_id))

    async def test_refused_credentials_leave_the_order_unknown_and_stop_new_orders(self):
        for is_carried_out in (False, True):
            with self.subTest(is_carried_out=is_carried_out):
                self.stand_in.refuse_next(PLACE, 401, "INVALID_TOKEN", is_carried_out=is_carried_out)
                order = await self.place(amount="0.1")
                self.assert_unknown(order, is_on_exchange=is_carried_out)
                self.assertFalse(self.connector.status_dict["account_balance"])
                self.assertIn("refuses the key or the signature", await self.refused_locally(amount="0.1"))
                await self.connector._update_balances()
                self.assertTrue(self.connector.status_dict["account_balance"])
                self.assert_known(await self.place(amount="0.1"))
                self.assert_unknown(order, is_on_exchange=is_carried_out)


class TestTheLookup(UnknownOutcomeTestCase):
    async def test_an_order_that_webull_does_not_show_stays_open_and_held(self):
        """Also after a restart. Nothing sends it again."""
        self.stand_in.drop_next_request(PLACE, is_closed=True)
        order = await self.place()
        with self.assertLogs(self.connector.logger(), level="WARNING") as logs:
            for _ in range(5):
                self.assertTrue(await self.read())
                await self.connector._update_balances()
                self.assert_unknown(order, is_on_exchange=False)
        self.assertEqual(1, sum("does not show order" in line for line in logs.output))
        await self.start_anew()
        restored = self.connector.in_flight_orders[order.client_order_id]
        self.assertTrue(await self.read())
        self.assertEqual((OrderState.OPEN, UNKNOWN), (restored.current_state, restored.exchange_order_id))
        self.assertIn(order.client_order_id, self.connector._holds)
        self.assertEqual(1, self.number_of_requests(PLACE))

    async def test_an_order_that_webull_shows_only_later_gets_its_id_then(self):
        order = await self.place_with_unknown_outcome()
        self.stand_in.hide_order(order.client_order_id)
        self.assertTrue(await self.read())
        self.assert_unknown(order)
        self.stand_in.hide_order(order.client_order_id, seconds=0)
        self.assertTrue(await self.read())
        self.assert_known(order)

    async def test_an_open_order_that_webull_no_longer_shows_keeps_its_state(self):
        order = await self.place()
        self.stand_in.fill(order.client_order_id, "0.4", "100", fee="0.1")
        self.assertTrue(await self.read())
        before = self.what_is_known(order)
        self.stand_in.hide_order(order.client_order_id)
        for _ in range(5):
            self.assertTrue(await self.read())
        self.assertEqual(before, self.what_is_known(order))
        self.assertEqual(OrderState.PARTIALLY_FILLED, order.current_state)

    async def test_an_unknown_order_is_resolved_after_a_restart(self):
        order_id = (await self.place_with_unknown_outcome()).client_order_id
        self.stand_in.fill(order_id, "0.04", "100", fee="0.1")
        await self.start_anew()
        order = self.connector.in_flight_orders[order_id]
        self.assertEqual(UNKNOWN, order.exchange_order_id)
        self.assertTrue(await self.read())
        self.assertEqual(
            (OrderState.PARTIALLY_FILLED, self.stand_in.orders[order_id].exchange_order_id),
            (order.current_state, order.exchange_order_id))
        self.assertEqual(([FILL], 1), (self.names_of(order_id), self.number_of_requests(PLACE)))

    async def test_after_a_restart_no_new_order_is_accepted_before_each_one_was_looked_up_once(self):
        """
        Webull has one of the two orders, and never got the other one. The report about the first one is an answer, and so is
        the documented one that there is no such order. An error is none. That one would come for a wrong id too, so each
        pass has to ask for exactly these two.
        """
        shown = (await self.place_with_unknown_outcome()).client_order_id
        self.stand_in.drop_next_request(PLACE, is_closed=True)
        order = await self.place(amount="0.1")
        self.assert_unknown(order, is_on_exchange=False)
        missing = order.client_order_id
        await self.start_anew()
        restored = {order_id: self.connector.in_flight_orders[order_id] for order_id in (shown, missing)}

        async def read_both() -> bool:
            asked = self.number_of_requests(ORDER)
            is_complete = await self.read()
            self.assertCountEqual([shown, missing], [
                request.parameters["client_order_id"] for request in self.stand_in.requests_for(ORDER)[asked:]])
            return is_complete

        for errors, left in ((2, 2), (1, 1)):
            for _ in range(errors):
                self.stand_in.refuse_next(ORDER, 500, "SYSTEM_ERROR")
            self.assertFalse(await read_both())
            self.assertIn(f"That is still to come for {left} of them.", await self.refused_locally(amount="0.1"))
        self.assertEqual({shown, missing}, set(self.connector._holds))
        self.assertTrue(await read_both())
        self.assert_known(restored[shown])
        self.assertEqual(
            (OrderState.OPEN, UNKNOWN), (restored[missing].current_state, restored[missing].exchange_order_id))
        self.assert_known(await self.place(amount="0.1"))
        await self.connector._update_balances()  # they end each hold of an order whose outcome is known by now
        self.assertEqual({missing}, set(self.connector._holds))
        self.assertEqual([1, 1], [len(self.sent_orders(order_id)) for order_id in (shown, missing)])

    async def test_a_question_that_waits_for_its_turn_over_a_stop_asks_for_nothing_and_changes_nothing(self):
        """
        Two ask about the same order, which came back with the start and has filled in part. The network stops when the first
        answer is there. The second question has not even been sent by then.
        """
        order_id = (await self.place_with_unknown_outcome()).client_order_id
        self.stand_in.fill(order_id, "0.04", "100", fee="0.1")
        for name in ("_request_order_status", "_all_trade_updates_for_order"):
            with self.subTest(name=name):
                await self.start_anew()
                order = self.connector.in_flight_orders[order_id]
                has_come, may_go_on = self.hold_back(ORDER, is_first_only=True)
                asking = [asyncio.ensure_future(getattr(self.connector, name)(order)) for _ in range(2)]
                await asyncio.wait_for(has_come.wait(), timeout=20)
                await self.connector.stop_network()
                before, asked = self.what_is_known(order), len(self.stand_in.requests)
                may_go_on.set()
                results = await asyncio.wait_for(asyncio.gather(*asking, return_exceptions=True), timeout=20)
                self.assertEqual([ConnectionError] * 2, [type(result) for result in results])
                self.assertEqual(asked, len(self.stand_in.requests))
                self.assertEqual(before, self.what_is_known(order))
                self.assertIn("That is still to come for 1 of them.", await self.refused_locally(amount="0.1"))
        self.assertTrue(await self.read())  # the next one who asks is not concerned
        self.assertEqual((OrderState.PARTIALLY_FILLED, [FILL]), (order.current_state, self.names_of(order_id)))

    async def test_a_pass_that_a_stop_comes_into_uses_nothing_and_asks_for_nothing_more(self):
        """
        The answer about the first of three orders is there, and the one about the second is under way. cancel_all has asked
        for the pass, and gets its results without an error.
        """
        orders = [await self.place(amount="0.1") for _ in range(3)]
        for order in orders:
            self.stand_in.fill(order.client_order_id, "0.04", "100", fee="0.1")
        before = [self.what_is_known(order) for order in orders]
        self.assertFalse(self.connector._has_read_failed)
        ask, has_come, may_go_on = self.connector._api_get, asyncio.Event(), asyncio.Event()

        async def ask_and_hold_the_second_answer(**kwargs):
            answer = await ask(**kwargs)
            if self.number_of_requests(ORDER) == 2:
                has_come.set()
                await may_go_on.wait()
            return answer

        self.patch(self.connector, "_api_get", ask_and_hold_the_second_answer)
        self.patch(self.connector, "_send_cancel", AsyncMock(return_value=False))  # there is nothing to cancel, it says
        cancelling = asyncio.ensure_future(self.connector.cancel_all(60))
        await asyncio.wait_for(has_come.wait(), timeout=20)
        await self.connector.stop_network()
        asked = len(self.stand_in.requests)
        may_go_on.set()
        results = await asyncio.wait_for(cancelling, timeout=20)
        self.assertEqual([False] * 3, [result.success for result in results])
        self.assertEqual(asked, len(self.stand_in.requests))
        self.assertEqual(before, [self.what_is_known(order) for order in orders])
        self.assertTrue(self.connector._has_read_failed)
        self.assertTrue(await self.read())
        for order in orders:
            self.assertEqual([CREATED, FILL], self.names_of(order.client_order_id))

    async def test_only_the_documented_answer_says_that_there_is_no_such_order(self):
        is_not_found = self.connector._is_order_not_found_during_status_update_error
        code, message = CONSTANTS.WEBULL_NOT_FOUND_CODE, CONSTANTS.WEBULL_NOT_FOUND_MESSAGE
        self.assertTrue(is_not_found(PolledRefusalError(417, code, message)))
        for error in (
            PolledRefusalError(404, code, message), PolledRefusalError(500, code, message),
            PolledRefusalError(417, "INVALID_PARAMETER", message), PolledRefusalError(417, code, "Order not present"),
            PolledRefusalError(417, code, "The exchange answered with an error."), PolledAuthError(message),
            PolledAnswerIncompleteError(message), ConnectionError(message), asyncio.TimeoutError(),
        ):
            with self.subTest(error=repr(error)):
                self.assertFalse(is_not_found(error))

    async def test_every_other_error_of_a_lookup_is_raised_and_changes_nothing(self):
        order = await self.place_with_unknown_outcome()
        before = self.what_is_known(order)
        for status, code in (
            (417, CONSTANTS.WEBULL_NOT_FOUND_CODE), (417, "INVALID_PARAMETER"), (400, "BAD_REQUEST"),
            (403, "ACCOUNT_ACCESS_DENIED"), (404, "NOT_FOUND"), (500, "SYSTEM_ERROR"), (503, "BUSY"),
        ):
            with self.subTest(status=status, code=code):
                self.stand_in.refuse_next(ORDER, status, code)
                with self.assertRaises(PolledRefusalError) as caught:
                    await self.connector._request_order_snapshot(order)
                self.assertEqual((status, code), (caught.exception.status, caught.exception.code))
                self.stand_in.refuse_next(ORDER, status, code)
                self.assertFalse(await self.read())
                self.assertEqual(before, self.what_is_known(order))
        self.stand_in.hide_order(order.client_order_id)
        self.assertIsNone(await self.connector._request_order_snapshot(order))
        self.assertEqual(before, self.what_is_known(order))

    async def test_an_answer_that_is_not_used_books_nothing_and_takes_no_fee_from_the_next_one(self):
        """All of them have the fill and its fee. If one of them counted, neither would be new in the good answer."""
        order = await self.place_with_unknown_outcome(amount="1")
        self.stand_in.fill(order.client_order_id, "1", "100", fee="0.4")
        before, its_id = self.what_is_known(order), self.stand_in.orders[order.client_order_id].exchange_order_id
        for changes in (
            {"order_id": UNKNOWN}, {"order_id": None}, {"status": "NEW"}, {"side": "SELL"}, {"symbol": "ETHUSD"},
            {"client_order_id": "another"}, {"filled_price": None}, {"filled_quantity": "1.1"},
            {"order_id": f" {its_id}"}, {"order_id": f"{its_id} "},
        ):
            with self.subTest(changes=changes):
                self.change_row(order, **changes)
                self.assertFalse(await self.read())
                self.assertEqual(before, self.what_is_known(order))
        # The base class refuses such an id only after it has seen the fill. So once more without the pass around it.
        report = await self.connector._request_order_snapshot(order)
        with self.assertRaises(PolledAnswerIncompleteError):
            self.connector._apply_snapshot(order, replace(report, exchange_order_id=UNKNOWN))
        self.assertEqual(before, self.what_is_known(order))
        self.assertTrue(await self.read())
        self.assertEqual((OrderState.FILLED, [(Decimal("0.4"), REPORTED)]), (order.current_state, self.fees_of(order)))
        self.assertEqual((its_id, 1), (order.exchange_order_id, len(self.sent_orders(order.client_order_id))))

    async def test_a_whole_answer_about_another_order_books_and_ends_nothing(self):
        """
        Both client order ids in it name that one, and its exchange order id is a new one. Everything else fits the order that
        was asked for, which stays unknown until there is an answer about itself.
        """
        order, another = await self.place_with_unknown_outcome(amount="1"), "f" * 32
        self.stand_in.fill(order.client_order_id, "1", "100", fee="0.4")
        before = self.what_is_known(order)
        for changes in ({}, {"status": "FAILED", "filled_quantity": "0", "filled_price": None}):
            with self.subTest(changes=changes):
                row = self.row_of(order, client_order_id=another, order_id="E-another", **changes)
                self.stand_in.change_next_answer(ORDER, client_order_id=another, orders=[row])
                self.assertFalse(await self.read())
                self.assertEqual(before, self.what_is_known(order))
                self.assert_unknown(order)
        self.assertTrue(await self.read())
        self.assertEqual(
            (OrderState.FILLED, self.stand_in.orders[order.client_order_id].exchange_order_id),
            (order.current_state, order.exchange_order_id))
        self.assertEqual([(Decimal("0.4"), REPORTED)], self.fees_of(order))

    async def test_refused_credentials_during_a_read_change_no_order(self):
        """One is partly filled, one is unknown and one is open. No new order is accepted until the balances can be read."""
        partly_filled = await self.place(amount="0.5")
        self.stand_in.fill(partly_filled.client_order_id, "0.1", "100", fee="0.1")
        self.assertTrue(await self.read())
        unknown = await self.place_with_unknown_outcome()
        orders = [partly_filled, unknown, await self.place(amount="0.1")]
        before, asked = [self.what_is_known(order) for order in orders], self.number_of_requests(ORDER)
        for _ in orders:
            self.stand_in.refuse_next(ORDER, 401, "INVALID_TOKEN")
        self.assertFalse(await self.read())
        self.assertEqual(asked + 3, self.number_of_requests(ORDER))
        self.assertEqual(before, [self.what_is_known(order) for order in orders])
        self.assertFalse(self.connector.status_dict["account_balance"])
        self.assertIn("refuses the key or the signature", await self.refused_locally(amount="0.1"))
        await self.connector._update_balances()
        self.assertTrue(await self.read())
        self.assert_known(unknown)
        self.assert_known(await self.place(amount="0.1"))

    async def test_too_many_requests_during_a_read_change_no_order_and_end_the_pass(self):
        orders = [await self.place(amount="0.1") for _ in range(3)]
        before = [self.what_is_known(order) for order in orders]
        self.stand_in.refuse_next(ORDER, 429, "TOO_MANY_REQUESTS")
        for _ in range(2):  # the second pass comes too early to ask at all
            self.assertFalse(await self.read())
            self.assertEqual(1, self.number_of_requests(ORDER))
            self.assertEqual(before, [self.what_is_known(order) for order in orders])
        self.connector._no_orders_until = -math.inf  # as if the time to wait were over
        self.assertTrue(await self.read())
        self.assertEqual(4, self.number_of_requests(ORDER))


class MissingOrderTestCase(UnknownOutcomeTestCase):
    """The rule for missing orders is one of the base class. Only a test moves its clock, so nobody waits for the 600 seconds."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.clock = float(math.ceil(time.monotonic()))  # whole seconds, so that no difference is rounded
        self.patch(polled_exchange_base, "time", SimpleNamespace(monotonic=lambda: self.clock))

    async def place_without_arriving(self) -> InFlightOrder:
        self.stand_in.drop_next_request(PLACE, is_closed=True)
        order = await self.place(amount="0.1")
        self.assert_unknown(order, is_on_exchange=False)
        return order

    def misses_of(self, order_id: str) -> int:
        return len(self.connector._misses.get(order_id, []))

    async def find_an_order(self):
        """The question has found one from then on. It has ended, so the next question is about another order."""
        found = await self.place(amount="0.1")
        self.stand_in.end_order(found.client_order_id, self.dialect.CANCELED)
        self.assertTrue(await self.read())
        self.assertEqual((OrderState.CANCELED, True), (found.current_state, self.connector._has_found_an_order))

    async def assert_failed_as_missing(self, order: InFlightOrder):
        """The tracker reports the end a moment after the pass."""
        order_id = order.client_order_id
        await self.until(lambda: order_id not in self.connector.in_flight_orders)
        self.assertEqual((OrderState.FAILED, [CREATED, FAILURE]), (order.current_state, self.names_of(order_id)))
        self.assertEqual("PolledOrderMissingError", self.failure_of(order_id)[0])
        self.assertEqual(1, len(self.sent_orders(order_id)))

    async def passes_at(self, sent_at: float, *seconds: float):
        """One pass at each of these times after the sending. Each question is answered, also by that there is no such order."""
        for each in seconds:
            self.clock = sent_at + each
            self.assertTrue(await self.read())

    async def assert_ends_only_by_three_new_answers(self, order: InFlightOrder, sent_at: float):
        """The last pass was 600 seconds after the sending, and the misses before it do not count any more."""
        await self.passes_at(sent_at, 610, 760, 909.5)
        self.assert_unknown(order, is_on_exchange=False)
        await self.passes_at(sent_at, 910)
        await self.assert_failed_as_missing(order)
        await self.connector._update_balances()
        self.assertNotIn(order.client_order_id, self.connector._holds)


class TestAnOrderThatWebullDoesNotHave(MissingOrderTestCase):
    async def test_an_order_that_never_arrived_fails_after_three_clear_answers_and_not_before(self):
        """The same question has found another order. Without that it would prove nothing, however often it is asked."""
        order = await self.place_without_arriving()
        other, sent_at = await self.place(amount="0.1"), self.clock
        for seconds in (10, 300, 450, 599.5, 600):
            with self.subTest(seconds=seconds):
                self.assert_unknown(order, is_on_exchange=False)
                self.clock, asked = sent_at + seconds, len(self.stand_in.requests)
                self.assertTrue(await self.read())
                self.assertEqual([ORDER, ORDER], [request.path for request in self.stand_in.requests[asked:]])
        await self.assert_failed_as_missing(order)
        self.assert_known(other)
        await self.connector._update_balances()
        self.assertEqual({}, self.connector._holds)

    async def test_an_order_that_webull_has_shown_once_never_ends_like_that_whatever_was_wrong_with_the_answer(self):
        """The answer could not be used, but Webull has the order. One that never arrived ends by the same questions."""
        orders = []
        for changes in (
            {"status": "NEW"}, {"filled_quantity": None}, {"filled_price": "some"}, {"order_id": None},
            {"filled_quantity": "1E+50", "filled_price": "1E+50"}, {"client_order_id": None}, {"side": None},
            {"symbol": None}, {"total_quantity": None}, {"orders": []}, {"orders": None}, {"client_order_id": UNKNOWN},
            # These have a field for an id, but nothing in it names an order. So they are about the one that was asked for.
            {"client_order_id": UNKNOWN, "orders": []},
            {"client_order_id": None, "orders": [{"client_order_id": None, "order_id": None}]},
            # Here the one id stands next to the rows, and no order that is known has it.
            {"client_order_id": None, "order_id": "MADE-UP-1", "orders": []},
            {"client_order_id": None, "order_id": "MADE-UP-2", "orders": [{"symbol": "BTCUSD"}]},
        ):
            with self.subTest(changes=changes):
                order = await self.place_with_unknown_outcome()
                if "orders" in changes:
                    self.stand_in.change_next_answer(ORDER, **changes)
                else:
                    self.change_row(order, **changes)
                with self.assertRaises(PolledAnswerIncompleteError):
                    await self.connector._request_order_status(order)
                self.assert_unknown(order)
                self.stand_in.hide_order(order.client_order_id)
                orders.append((changes, order))
        never_arrived = await self.place_without_arriving()
        other, sent_at = await self.place(amount="0.1"), self.clock
        for seconds in (10, 300, 450, 600, 750, 900):
            self.clock = sent_at + seconds
            self.assertTrue(await self.read())
            if seconds >= 600:
                await self.assert_failed_as_missing(never_arrived)
            for changes, order in orders:
                with self.subTest(seconds=seconds, changes=changes):
                    self.assert_unknown(order)
        self.assert_known(other)

    async def test_a_good_answer_to_a_placing_with_the_client_order_id_shows_the_order_also_if_its_other_id_is_not_usable(self):
        """
        Webull has each of the first orders, but no read shows it for an hour. If it ended as a missing one, the fill that comes
        later would be lost. The answers after them are good too, but have another client order id or none. They show nothing
        about the order that was placed, so one that never arrived ends by the same reads.
        """
        other = await self.place(amount="0.1")
        named, never_arrived = [], []
        for order_id in (None, "", 7, UNKNOWN, " MADE-UP-1", self.dialect.app_key, other.exchange_order_id):
            self.stand_in.change_next_answer(PLACE, order_id=order_id)
            named.append(await self.place(amount="0.1"))
        with patch.object(
                WebullDialect, "_order_row", staticmethod(lambda order: {"client_order_id": order.client_order_id})):
            named.append(await self.place(amount="0.1"))
        for answer in (
            {}, [], {"client_order_id": None}, {"client_order_id": "another"}, {"order_id": other.exchange_order_id},
            {"client_order_id": "another", "order_id": "MADE-UP-2"},
        ):
            with patch.object(self.dialect, "_place", lambda *_: (200, answer)):  # nothing is carried out
                never_arrived.append(await self.place(amount="0.1"))
        sent_at, named_ids = self.clock, [order.client_order_id for order in named]
        self.assertEqual({other.client_order_id, *named_ids}, self.connector._shown_orders)
        for order_id in named_ids:
            self.stand_in.hide_order(order_id)

        await self.passes_at(sent_at, 10, 300, 450, 599.5)
        self.assertEqual(
            [0] * len(named) + [2] * len(never_arrived),
            [self.misses_of(order.client_order_id) for order in (*named, *never_arrived)])
        for order in never_arrived:
            self.assert_unknown(order, is_on_exchange=False)
        await self.passes_at(sent_at, 600)
        for order in never_arrived:
            await self.assert_failed_as_missing(order)
        await self.passes_at(sent_at, *range(750, 3601, 150))
        for order in named:
            self.assert_unknown(order)
            self.stand_in.fill(order.client_order_id, "0.04", "100", fee="0.1")
            self.stand_in.hide_order(order.client_order_id, seconds=0)
        self.assertTrue(await self.read())
        for order in named:
            order_id = order.client_order_id
            self.assertEqual(
                (OrderState.PARTIALLY_FILLED, self.stand_in.orders[order_id].exchange_order_id, [CREATED, FILL]),
                (order.current_state, order.exchange_order_id, self.names_of(order_id)))
            self.assertEqual([(Decimal("0.04"), Decimal(100))], self.fills_of(order))
        self.assert_known(other)

    async def test_a_good_answer_to_a_placing_that_names_another_open_order_shows_neither_of_them(self):
        """
        The other one never arrived, and two answers have counted for it. It keeps them, and the third one ends it. The one
        that was placed ends too, by three answers of its own.
        """
        await self.find_an_order()
        for order_id in ({}, {"order_id": None}, {"order_id": "MADE-UP-1"}):
            with self.subTest(answer=order_id):
                named, sent_at = await self.place_without_arriving(), self.clock
                await self.passes_at(sent_at, 300, 450)
                answer = {"client_order_id": named.client_order_id, **order_id}
                with patch.object(self.dialect, "_place", lambda *_: (200, answer)):  # nothing is carried out
                    placed = await self.place(amount="0.1")
                self.assert_unknown(placed, is_on_exchange=False)
                self.assertEqual((2, set()), (self.misses_of(named.client_order_id), self.connector._shown_orders))
                await self.passes_at(sent_at, 600)
                await self.assert_failed_as_missing(named)
                await self.passes_at(sent_at, 750, 900, 1049.5)
                self.assert_unknown(placed, is_on_exchange=False)
                await self.passes_at(sent_at, 1050)
                await self.assert_failed_as_missing(placed)

    async def test_a_good_status_without_any_order_starts_the_count_over_and_shows_nothing(self):
        """
        It has no id of an order, wherever its text stands. So it is no sign that Webull has this one, which would hold its
        money for ever otherwise.
        """
        await self.place(amount="0.1")
        error = {"error_code": "SYSTEM_ERROR", "message": "made up"}
        for answer in (
            error, {}, [], {"combo_type": "NORMAL", "orders": []},
            {"client_order_id": None, "combo_type": "NORMAL", "orders": [{}]}, {"orders": [error]},
            {"combo_type": "NORMAL", "orders": [error, error]}, {"orders": [{"symbol": "BTCUSD", "status": "FAILED"}]},
        ):
            with self.subTest(answer=answer):
                order, sent_at = await self.place_without_arriving(), self.clock
                await self.passes_at(sent_at, 10, 300, 450)
                self.clock = sent_at + 600
                with patch.object(self.dialect, "refusal", lambda *_: (200, answer)):  # instead of not found
                    self.assertFalse(await self.read())
                self.assert_unknown(order, is_on_exchange=False)
                await self.assert_ends_only_by_three_new_answers(order, sent_at)

    async def test_an_incomplete_answer_shows_the_order_that_it_names_and_not_the_one_that_was_asked_for(self):
        """
        It comes in the pass that would have ended the order that it names, after the third miss of that one. The first id
        stands next to the row and the second one in it, {} for the right one. Without a second one there is no row.
        """
        await self.place(amount="0.1")
        detail = self.dialect.order_detail
        for ids in (("{}",), ("{}", None), ("{}", UNKNOWN), (UNKNOWN, "{}")):
            with self.subTest(ids=ids):
                named, asked_for = [await self.place_with_unknown_outcome() for _ in range(2)]
                sent_at, misses = self.clock, []
                for order in (named, asked_for):
                    self.stand_in.hide_order(order.client_order_id)
                await self.passes_at(sent_at, 10, 300, 450)
                next_to_the_row, *in_the_row = [each and each.format(named.client_order_id) for each in ids]
                answer = {
                    "client_order_id": next_to_the_row, "combo_type": "NORMAL",
                    "orders": [self.row_of(named, client_order_id=each) for each in in_the_row]}

                def answer_about_the_named_one(order):
                    if order.client_order_id != asked_for.client_order_id:
                        return detail(order)
                    misses.append(len(self.connector._misses.get(named.client_order_id, [])))
                    return answer

                self.clock = sent_at + 600
                self.stand_in.hide_order(asked_for.client_order_id, seconds=0)
                with patch.object(self.dialect, "order_detail", answer_about_the_named_one):
                    self.assertFalse(await self.read())
                self.stand_in.hide_order(asked_for.client_order_id)
                self.assertEqual([3], misses)
                await self.passes_at(sent_at, 750, 900, 1049.5)
                self.assert_unknown(asked_for)
                await self.passes_at(sent_at, 1050)
                await self.assert_failed_as_missing(asked_for)
                self.assert_unknown(named)

    async def test_an_answer_with_only_the_exchange_order_id_of_another_order_shows_that_one(self):
        """The other one is open. So the one that was asked for was not shown, and can still end as one that never arrived."""
        order = await self.place_without_arriving()
        other, sent_at = await self.place(amount="0.1"), self.clock
        await self.passes_at(sent_at, 10, 300, 450)
        self.clock = sent_at + 600
        with patch.object(self.dialect, "refusal", lambda *_: (200, {"order_id": other.exchange_order_id})):
            self.assertFalse(await self.read())
        self.assert_unknown(order, is_on_exchange=False)
        await self.assert_ends_only_by_three_new_answers(order, sent_at)
        self.assert_known(other)

    async def test_no_missing_order_ends_in_a_pass_that_a_stop_comes_into(self):
        """The third clear answer is there. The one about the other order is under way when the network stops."""
        order = await self.place_without_arriving()
        other, sent_at = await self.place(amount="0.1"), self.clock
        await self.passes_at(sent_at, 10, 300, 450)
        has_come, may_go_on = self.hold_back(ORDER)  # good answers only, so not the one that there is no such order
        self.clock = sent_at + 600
        reading = asyncio.ensure_future(self.read())
        await asyncio.wait_for(has_come.wait(), timeout=20)
        self.assertEqual(3, len(self.connector._misses[order.client_order_id]))
        await self.connector.stop_network()
        may_go_on.set()
        self.assertFalse(await asyncio.wait_for(reading, timeout=20))
        self.assertEqual(set(), self.connector._refused_orders)
        self.assert_unknown(order, is_on_exchange=False)
        await self.passes_at(sent_at, 610)  # the three answers still count
        await self.assert_failed_as_missing(order)
        self.assert_known(other)

    async def test_an_answer_of_not_found_that_comes_after_a_stop_is_no_miss(self):
        """Somebody outside the network asks. The third answer is under way when the network stops."""
        order = await self.place_without_arriving()
        other, sent_at = await self.place(amount="0.1"), self.clock
        await self.passes_at(sent_at, 10, 300, 450)
        ask, has_come, may_go_on = self.connector._api_get, asyncio.Event(), asyncio.Event()

        async def ask_and_hold_a_refusal(**kwargs):
            try:
                return await ask(**kwargs)
            except PolledRefusalError:
                has_come.set()
                await may_go_on.wait()
                raise

        self.clock = sent_at + 600
        with patch.object(self.connector, "_api_get", ask_and_hold_a_refusal):
            reading = asyncio.ensure_future(self.read())
            await asyncio.wait_for(has_come.wait(), timeout=20)
            await self.connector.stop_network()
            may_go_on.set()
            self.assertFalse(await asyncio.wait_for(reading, timeout=20))
        self.assert_unknown(order, is_on_exchange=False)
        await self.assert_ends_only_by_three_new_answers(order, sent_at)
        self.assert_known(other)


class TestARestartAndALongOutage(UnknownOutcomeTestCase):
    async def one_pass(self):
        """What the loop does at each poll: it asks for the balances and for each order."""
        await self.connector._status_polling_loop_fetch_updates()

    async def test_an_open_and_an_unknown_order_come_through_a_restart_and_an_hour_without_an_answer(self):
        """
        One is partly filled, and nobody knows whether Webull has the other one. After the restart no answer comes for an
        hour. In that time the first one fills further, and the other one fills in part and is cancelled. Then all answers
        come at once. At the end there is one more restart.
        """
        passed = [0.0]  # seconds that only the connector has seen
        clock = SimpleNamespace(monotonic=lambda: time.monotonic() + passed[0])
        for module in (polled_exchange_base, polled_order_book_data_source):
            self.patch(module, "time", clock)

        open_id = (await self.place(price="120")).client_order_id
        self.stand_in.fill(open_id, "0.4", "100", fee="0.1")
        self.assertTrue(await self.read())
        unknown_id = (await self.place_with_unknown_outcome()).client_order_id
        await self.start_anew()
        orders = [self.connector.in_flight_orders[order_id] for order_id in (open_id, unknown_id)]
        self.assertEqual(
            [(OrderState.PARTIALLY_FILLED, self.stand_in.orders[open_id].exchange_order_id), (OrderState.OPEN, UNKNOWN)],
            [(order.current_state, order.exchange_order_id) for order in orders])
        self.assertEqual({unknown_id}, set(self.connector._holds))
        await self.one_pass_without_an_answer(orders)
        self.stand_in.fill(open_id, "0.4", "90", fee="0.1")
        self.stand_in.fill(unknown_id, "0.04", "100", fee="0.1")
        self.stand_in.end_order(unknown_id, self.dialect.CANCELED)
        while passed[0] < 3600:
            passed[0] += 300
            await self.one_pass_without_an_answer(orders)
        self.assertIn("looked up once. That is still to come for 2 of them.", await self.refused_locally(amount="0.1"))

        for _ in range(3):  # the first one brings everything, and the others nothing more
            await self.one_pass()
            self.assertFalse(self.connector.is_balance_settling)
            self.assertEqual(
                [(OrderState.PARTIALLY_FILLED, [FILL]), (OrderState.CANCELED, [FILL, CANCELLED])],
                [(order.current_state, self.names_of(order.client_order_id)) for order in orders])
            self.assertEqual(
                [[(Decimal("0.4"), Decimal(100)), (Decimal("0.4"), Decimal(90))], [(Decimal("0.04"), Decimal(100))]],
                [self.fills_of(order) for order in orders])
        self.assertEqual(self.stand_in.orders[unknown_id].exchange_order_id, orders[1].exchange_order_id)
        self.assertEqual({}, self.connector._holds)  # its outcome was known before the second pass
        # Both are looked up by now. But no pass asks for the prices, so the last one is an hour old.
        self.assertIn("There is no good price", await self.refused_locally(amount="0.1"))

        await self.start_anew()
        self.assertEqual([open_id], list(self.connector.in_flight_orders))
        order = self.connector.in_flight_orders[open_id]
        await self.one_pass()
        self.assertEqual(([], 2), (self.names_of(open_id), len(order.order_fills)))
        self.stand_in.fill(open_id, "0.2", "100", fee="0.1")
        await self.one_pass()
        self.assertEqual((OrderState.FILLED, [FILL, COMPLETED]), (order.current_state, self.names_of(open_id)))
        self.assertEqual((Decimal("0.2"), Decimal(100)), self.fills_of(order)[-1])
        self.assertEqual([(Decimal("0.1"), REPORTED)] * 3, self.fees_of(order))
        self.assertEqual([open_id, unknown_id], [sent["client_order_id"] for sent in self.sent_orders()])

    async def one_pass_without_an_answer(self, orders):
        """Each request of the pass reaches the stand-in, and changes nothing here."""
        before = [self.what_is_known(order) for order in orders]
        asked = self.number_of_requests(ORDER), self.number_of_requests(BALANCES)
        self.stand_in.drop_next_request(BALANCES, is_closed=True)
        for _ in orders:
            self.stand_in.drop_next_request(ORDER, is_closed=True)
        await self.one_pass()
        self.assertEqual((asked[0] + len(orders), asked[1] + 1), (
            self.number_of_requests(ORDER), self.number_of_requests(BALANCES)))
        self.assertEqual(before, [self.what_is_known(order) for order in orders])
        self.assertTrue(self.connector.is_balance_settling)


class TestTheLog(UnknownOutcomeTestCase):
    async def test_an_id_in_a_good_answer_that_has_a_secret_or_is_no_id_is_not_taken_and_not_named(self):
        """The order stays as it is until an answer has an id that can be used."""
        account_id, app_key = self.dialect.account_id, self.dialect.app_key
        ids = [
            account_id, f"E-{account_id}-1", account_id.lower(), app_key, app_key.upper(), self.dialect.app_secret,
            f"/orders?account_id={account_id}", "made/up?name=value", "MADE UP TEXT", "MADE-UP-LINE\n", "MADE-UP-" + "9" * 64]
        with self.assertLogs(level=1) as logs:
            for text in ids:
                with self.subTest(text=text):
                    self.stand_in.change_next_answer(PLACE, order_id=text)
                    order = await self.place(amount="0.1")
                    self.assert_unknown(order)
                    for name in ("order_id", "client_order_id"):
                        self.change_row(order, **{name: text})
                        self.assertFalse(await self.read())
                        self.assert_unknown(order)
                    self.assertTrue(await self.read())
                    self.assert_known(order)
                    self.change_row(order, order_id=text)  # now it would be a second one
                    self.assertFalse(await self.read())
                    self.assert_known(order)
                    self.stand_in.end_order(order.client_order_id, self.dialect.CANCELED)
                    self.assertTrue(await self.read())
        text = "\n".join((*logs.output, *(str(event) for event in self.events)))
        self.assertIn("The answer does not say the exchange order id", text)
        for value in (*ids, *self.stand_in.secrets()):
            self.assertNotIn(value.strip().lower(), text.lower())

    async def test_no_log_line_and_no_event_has_a_secret_a_query_or_the_text_of_an_answer(self):
        """The errors of the stand-in have the key and the account in their text."""
        with self.assertLogs(level=1) as logs:
            for status, code in (
                (417, LISTED[0]), (417, "SOMETHING_NEW"), (401, "INVALID_TOKEN"), (429, "TOO_MANY_REQUESTS"), (503, "BUSY"),
            ):
                self.stand_in.refuse_next(PLACE, status, code, is_carried_out=status == 503)
                await self.place(amount="0.1")
                await self.connector._update_balances()  # after the 401 they make the credentials good again
            self.stand_in.cut_next_answer(PLACE)
            filled = await self.place(amount="0.1")
            self.stand_in.fill(filled.client_order_id, "0.05", "100", fee="0.1")
            for status, code in ((403, "ACCOUNT_ACCESS_DENIED"), (500, "SYSTEM_ERROR"), (401, "INVALID_TOKEN")):
                self.stand_in.refuse_next(ORDER, status, code)
                await self.read()
            await self.read()
        self.assertEqual([CREATED, FILL], self.names_of(filled.client_order_id))
        text = "\n".join((*logs.output, *(str(event) for event in self.events)))
        for expected in (
            f"HTTP 417, code {LISTED[0]}", "HTTP 417, code SOMETHING_NEW", "HTTP 401", "HTTP 503, code BUSY",
            "HTTP 403, code ACCOUNT_ACCESS_DENIED", "HTTP 500, code SYSTEM_ERROR", "does not show order",
        ):
            self.assertIn(expected, text)
        secrets = self.stand_in.secrets()
        self.assertIn(self.dialect.account_id, secrets)
        for secret in (*secrets, "?account_id="):
            self.assertNotIn(secret, text)
