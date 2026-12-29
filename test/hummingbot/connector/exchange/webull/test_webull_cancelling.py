"""How the connector for Webull cancels. Only an order that Webull itself calls cancelled is one. It talks to the stand-in."""

import asyncio
import json
import math
from decimal import Decimal
from test.hummingbot.connector.exchange.webull.test_webull_orders import (
    CANCELLED,
    COMPLETED,
    CREATED,
    FILL,
    PLACE,
    REPORTED,
)
from test.hummingbot.connector.exchange.webull.test_webull_rules_and_balances import ACCOUNTS, BUDGETS, ORDER
from test.hummingbot.connector.exchange.webull.test_webull_unknown_outcome import UNKNOWN, UnknownOutcomeTestCase
from test.hummingbot.connector.exchange.webull.webull_dialect import WebullDialect
from test.hummingbot.connector.utilities.polled_exchange.plain_polled_exchange import with_fingerprint
from typing import List
from unittest.mock import AsyncMock, patch

from hummingbot.connector.exchange.webull import webull_constants as CONSTANTS
from hummingbot.connector.utilities.polled_exchange import polled_constants
from hummingbot.connector.utilities.polled_exchange.polled_errors import PolledAnswerIncompleteError
from hummingbot.connector.utilities.polled_exchange.polled_exchange_base import PolledOrderTracker
from hummingbot.core.api_throttler.data_types import RateLimit
from hummingbot.core.data_type.cancellation_result import CancellationResult
from hummingbot.core.data_type.in_flight_order import InFlightOrder, OrderState

CANCEL, OPEN_ORDERS = WebullDialect.CANCEL_PATH, WebullDialect.OPEN_ORDERS_PATH


class CancellingTestCase(UnknownOutcomeTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.process_not_found = self.patch(PolledOrderTracker, "process_order_not_found", AsyncMock())

    async def asyncTearDown(self):
        self.process_not_found.assert_not_awaited()  # it would count towards losing the order
        await super().asyncTearDown()

    async def cancel(self, order: InFlightOrder):
        """The whole way that a cancel of a strategy takes. Gives the client order id if it is a success, and None if not."""
        return await self.connector._execute_cancel(order.trading_pair, order.client_order_id)

    def cancels(self) -> List[str]:
        """The client order id of each cancel that has arrived at the stand-in."""
        return [json.loads(request.body)["client_order_id"] for request in self.stand_in.requests_for(CANCEL)]

    def reads_of(self, order: InFlightOrder) -> int:
        return sum(request.parameters["client_order_id"] == order.client_order_id
                   for request in self.stand_in.requests_for(ORDER))

    def state_on_exchange(self, order: InFlightOrder) -> str:
        return self.stand_in.orders[order.client_order_id].state

    def assert_open(self, order: InFlightOrder, state: OrderState = OrderState.OPEN):
        self.assertEqual(state, order.current_state)
        self.assertIs(order, self.connector.in_flight_orders.get(order.client_order_id))

    async def assert_next_pass_ends(self, order: InFlightOrder, state: OrderState = OrderState.CANCELED):
        self.connector._no_orders_until = -math.inf  # as if the time to wait after an HTTP 429 were over
        self.assertTrue(await self.read())
        self.assertEqual(state, order.current_state)
        self.assertNotIn(order.client_order_id, self.connector.in_flight_orders)


class TestTheRequest(CancellingTestCase):
    async def test_it_has_the_account_and_the_client_order_id_and_the_order_ends_with_the_read_after_it(self):
        order = await self.place()
        order_id = order.client_order_id
        with self.assertNoLogs(self.connector.logger(), level="WARNING"):
            self.assertEqual(order_id, await self.cancel(order))
        [request] = self.stand_in.requests_for(CANCEL)
        expected = {"account_id": self.dialect.account_id, "client_order_id": order_id}
        self.assertEqual(json.dumps(expected, separators=(",", ":")).encode(), request.body)
        self.assertEqual(("POST", CANCEL), (request.method, request.target))
        self.assertTrue(self.dialect.is_signed(request))
        self.assertEqual((OrderState.CANCELED, [CREATED, CANCELLED]), (order.current_state, self.names_of(order_id)))
        self.assertEqual((1, {}), (self.reads_of(order), self.connector.in_flight_orders))
        self.assertIsNone(await self.cancel(order))  # it has ended, so nothing is sent any more
        self.assertEqual([order_id], self.cancels())

    async def test_an_order_with_the_id_unknown_is_cancelled_by_its_client_order_id(self):
        order = await self.place_with_unknown_outcome(amount="1")
        order_id = order.client_order_id
        self.stand_in.fill(order_id, "0.4", "100", fee="0.1")
        self.assertEqual(order_id, await self.cancel(order))
        self.assertEqual(
            (OrderState.CANCELED, self.stand_in.orders[order_id].exchange_order_id),
            (order.current_state, order.exchange_order_id))
        self.assertEqual([CREATED, FILL, CANCELLED], self.names_of(order_id))
        self.assertEqual([(Decimal("0.4"), Decimal(100))], self.fills_of(order))
        self.assertEqual([order_id], self.cancels())
        self.assertEqual([], [
            request for request in self.stand_in.requests if UNKNOWN in request.target or UNKNOWN.encode() in request.body])

    async def test_it_leaves_without_another_question_for_the_account_also_after_a_stop(self):
        """The account never changes for a connector. Only one that has never read it has to ask first."""
        for is_known, paths in ((True, [CANCEL, ACCOUNTS, ORDER]), (False, [ACCOUNTS, CANCEL, ORDER])):
            with self.subTest(is_known=is_known):
                await self.read_everything()
                order = await self.place(amount="0.1")
                await self.connector.stop_network()
                if not is_known:
                    self.connector._account_id = None
                asked = len(self.stand_in.requests)
                self.assertEqual(order.client_order_id, await self.cancel(order))
                self.assertEqual(paths, [request.path for request in self.stand_in.requests[asked:]])

    async def test_an_answer_is_good_if_it_names_the_order_by_one_of_the_two_ids(self):
        """The documentation calls neither of them required. What names no order, or another one, says nothing about this one."""
        order = await self.place()
        order_id, its_id = order.client_order_id, order.exchange_order_id
        for answer, is_good in (
            ({"client_order_id": order_id, "order_id": its_id}, True), ({"client_order_id": order_id}, True),
            ({"order_id": its_id}, True), ({}, False), ({"order_id": None}, False), ({"client_order_id": None}, False),
            ({"client_order_id": "another", "order_id": its_id}, False), ({"client_combo_order_id": "MADE-UP"}, False),
            ({"error_code": "SYSTEM_ERROR", "message": "made up"}, False), ([], False), (None, False), ("done", False),
            ({"order_id": "E-another"}, False), ({"client_order_id": order_id, "order_id": "E-another"}, False),
            ({"order_id": [its_id]}, False), ({"order_id": {"id": its_id}}, False), ({"order_id": 5}, False),
            ({"order_id": True}, False), ({"order_id": f" {its_id}"}, False), ({"order_id": UNKNOWN}, False),
        ):
            with self.subTest(answer=answer):
                post = self.patch(self.connector, "_api_post", AsyncMock(return_value=answer))
                if is_good:
                    self.assertIs(True, await self.connector._send_cancel(order))
                else:
                    with self.assertRaises(PolledAnswerIncompleteError):
                        await self.connector._send_cancel(order)
                post.assert_awaited_once()

    async def test_for_an_order_of_unknown_outcome_only_its_client_order_id_makes_an_answer_good(self):
        """
        Nobody can say whose an exchange order id alone is. But if it is not that of another order, Webull has answered a
        cancel of this one with it. So the order counts as shown, as after a read with such an answer, and stays open. Without
        a usable exchange order id no answer shows it, also a good one. With the one of another order no answer is good. If it
        has the client order id of this one all the same, that counts as shown, as after a read too.
        """
        other = await self.place(amount="0.1")
        for ids, is_good, is_shown in (
            ({"client_order_id": "{}", "order_id": "E-1"}, True, True), ({"client_order_id": "{}"}, True, False),
            ({"client_order_id": "{}", "order_id": None}, True, False),
            ({"client_order_id": "{}", "order_id": UNKNOWN}, True, False),
            ({"client_order_id": "{}", "order_id": other.exchange_order_id}, False, True),
            ({"order_id": "E-1"}, False, True), ({"order_id": ["E-1"]}, False, False), ({"order_id": UNKNOWN}, False, False),
            ({"order_id": " E-1"}, False, False), ({"order_id": "E-1 "}, False, False), ({"order_id": 5}, False, False),
            ({"order_id": other.exchange_order_id}, False, False), ({"order_id": None}, False, False), ({}, False, False),
            ({"client_order_id": "another", "order_id": "E-1"}, False, False),
        ):
            with self.subTest(ids=ids):
                order = await self.place_with_unknown_outcome()
                order_id = order.client_order_id
                answer = {name: order_id if value == "{}" else value for name, value in ids.items()}
                with patch.object(self.connector, "_api_post", AsyncMock(return_value=answer)):
                    self.assertIs(is_good, await self.connector._ask_to_cancel(order))
                self.assertEqual(is_good, order_id in self.connector.accepted_cancellations)
                self.assertEqual(is_shown, order_id in self.connector._shown_orders)
                self.assert_unknown(order)


class TestWhatIsNoSuccess(CancellingTestCase):
    async def test_a_cancel_whose_answer_is_lost_is_not_a_success_and_the_next_pass_decides(self):
        self.patch(polled_constants, "CANCEL_REQUEST_TIMEOUT", 0.5)
        for is_closed in (True, False):
            with self.subTest(is_closed=is_closed):
                order = await self.place(amount="0.5")
                order_id = order.client_order_id
                self.stand_in.lose_next_answer(CANCEL, is_closed=is_closed)
                with self.assertLogs(self.connector.logger(), level="WARNING") as logs:
                    self.assertIsNone(await self.cancel(order))
                self.assertIn(f"Nobody can say whether the cancel of order {order_id} has worked", "\n".join(logs.output))
                self.assertEqual("CANCELLED", self.state_on_exchange(order))
                self.assert_open(order)
                self.assertEqual((0, frozenset()), (self.reads_of(order), self.connector.accepted_cancellations))
                await self.assert_next_pass_ends(order)
                self.assertEqual([CREATED, CANCELLED], self.names_of(order_id))
                self.assertEqual(1, self.cancels().count(order_id))

    async def test_cancels_that_never_arrive_leave_the_order_open_however_many_there_are(self):
        """Hummingbot itself would call the order lost after the fourth one."""
        order = await self.place()
        for _ in range(5):
            self.stand_in.drop_next_request(CANCEL, is_closed=True)
            self.assertIsNone(await self.cancel(order))
            self.assert_open(order)
        self.assertTrue(await self.read())
        self.assert_open(order)
        self.assertEqual({}, self.connector._order_tracker.lost_orders)
        self.assertEqual(order.client_order_id, await self.cancel(order))

    async def test_no_error_is_a_success_or_changes_the_order(self):
        """Also if Webull has carried out the cancel. The next pass finds out."""
        refuse, change = self.stand_in.refuse_next, self.stand_in.change_next_answer
        for text, set_up, is_carried_out in (
            ("HTTP 500, code SYSTEM_ERROR", lambda: refuse(CANCEL, 500, "SYSTEM_ERROR", is_carried_out=True), True),
            ("HTTP 503, code BUSY", lambda: refuse(CANCEL, 503, "BUSY"), False),
            ("HTTP 429, code TOO_MANY_REQUESTS", lambda: refuse(CANCEL, 429, "TOO_MANY_REQUESTS", retry_after="60"), False),
            ("HTTP 403, code ACCOUNT_ACCESS_DENIED", lambda: refuse(CANCEL, 403, "ACCOUNT_ACCESS_DENIED"), False),
            ("HTTP 417, code SOMETHING_NEW", lambda: refuse(CANCEL, 417, "SOMETHING_NEW"), False),
            # The code for an order that is not present, but with another text.
            ("HTTP 417, code OPENAPI_PARAM_ERR", lambda: refuse(CANCEL, 417, "OPENAPI_PARAM_ERR"), False),
            ("HTTP 307", lambda: self.stand_in.redirect_next(CANCEL, 307), False),
            ("cannot be read", lambda: self.stand_in.cut_next_answer(CANCEL), True),
            ("not about this order", lambda: refuse(CANCEL, 200, "OK"), False),
            ("not about this order", lambda: change(CANCEL, client_order_id="another"), True),
            ("not about this order", lambda: change(CANCEL, order_id="E-another"), True),
        ):
            with self.subTest(text=text, is_carried_out=is_carried_out):
                order = await self.place(amount="0.1")
                before = self.what_is_known(order)
                set_up()
                with self.assertLogs(self.connector.logger(), level="WARNING") as logs:
                    self.assertIs(False, await self.connector._place_cancel(order.client_order_id, order))
                self.assertIn(text, "\n".join(logs.output))
                self.assertEqual(before, self.what_is_known(order))
                self.assertEqual((0, frozenset()), (self.reads_of(order), self.connector.accepted_cancellations))
                self.assertEqual(1, self.cancels().count(order.client_order_id))
                self.assertFalse(self.connector._has_to_wait)  # an HTTP 429 for a cancel puts off no read
                self.assertEqual(is_carried_out, self.state_on_exchange(order) == "CANCELLED")
                if is_carried_out:
                    await self.assert_next_pass_ends(order)
                else:
                    self.assertTrue(await self.read())
                    self.assert_open(order)
                    if "HTTP 403" in text:
                        await self.connector._update_balances()
                        self.assertIn("refuses the key", await self.refused_locally(amount="0.1"))
                        self.assertEqual(order.client_order_id, await self.cancel(order))

    async def test_an_answer_with_the_exchange_order_id_of_another_order_is_not_about_this_one(self):
        """
        Nobody knows the exchange order id of this one yet, but the other one has this id: it is open, or has ended. Webull has
        carried out the cancel, and the next pass finds that out.
        """
        for is_ended in (False, True):
            with self.subTest(is_ended=is_ended):
                other = await self.place(amount="0.1")
                if is_ended:
                    self.stand_in.end_order(other.client_order_id, "CANCELLED")
                    await self.assert_next_pass_ends(other)
                order = await self.place_with_unknown_outcome()
                self.stand_in.change_next_answer(CANCEL, order_id=other.exchange_order_id)
                with self.assertLogs(self.connector.logger(), level="WARNING") as logs:
                    self.assertIsNone(await self.cancel(order))
                self.assertIn("not about this order", "\n".join(logs.output))
                self.assertEqual((0, frozenset()), (self.reads_of(order), self.connector.accepted_cancellations))
                self.assert_unknown(order)
                self.assertEqual("CANCELLED", self.state_on_exchange(order))
                await self.assert_next_pass_ends(order)
                self.assertEqual([CREATED, CANCELLED], self.names_of(order.client_order_id))
                self.assertEqual(is_ended, other.is_done)

    async def test_so_it_is_also_if_that_id_came_back_with_its_order_and_is_not_usable_any_more(self):
        """
        The bot starts with another token, and that is in the id of the other order. So the connector takes the id for none in
        every answer. But the other order still has it. No log line may contain it now.
        """
        other, order_id = await self.place(amount="0.1"), (await self.place_with_unknown_outcome()).client_order_id
        self.dialect.access_token = id_of_other = other.exchange_order_id
        await self.start_anew()
        order = self.connector.in_flight_orders[order_id]
        self.assertEqual("", self.connector._usable_id(id_of_other))
        self.assertEqual({other.client_order_id}, self.connector._owners_of_ids[id_of_other])
        self.stand_in.change_next_answer(CANCEL, order_id=id_of_other)
        with self.assertLogs(self.connector.logger(), level="WARNING") as logs:
            self.assertIsNone(await self.cancel(order))
        text = "\n".join(logs.output)
        self.assertIn("not about this order", text)
        self.assertNotIn(id_of_other, text)
        self.assertEqual((0, frozenset()), (self.reads_of(order), self.connector.accepted_cancellations))
        self.assertNotIn(order_id, self.connector._shown_orders)
        self.assert_open(order)
        self.assertEqual((UNKNOWN, "CANCELLED"), (order.exchange_order_id, self.state_on_exchange(order)))
        await self.connector._read_and_use(order)  # the answer to this has its own id
        self.assertEqual(OrderState.CANCELED, order.current_state)

    async def test_of_two_orders_that_came_back_with_one_id_no_answer_with_it_is_about_either(self):
        """
        Nothing here saves them like that. Both are sound by their fingerprints, and one of the two ids is wrong. So an answer
        is not good even if both of its ids are those of the order.
        """
        first_id, second_id = [(await self.place(amount="0.1")).client_order_id for _ in range(2)]
        saved = self.connector.tracking_states
        shared_id = saved[first_id]["exchange_order_id"]
        self.connector = self.new_connector()
        self.connector.restore_tracking_states({
            **saved, second_id: with_fingerprint({**saved[second_id], "exchange_order_id": shared_id})})
        await self.read_everything()
        self.assertEqual({first_id, second_id}, self.connector._owners_of_ids[shared_id])
        for order_id in (first_id, second_id):
            order = self.connector.in_flight_orders[order_id]
            self.assertEqual(shared_id, order.exchange_order_id)
            for answer, is_good in (
                ({"client_order_id": order_id, "order_id": shared_id}, False), ({"order_id": shared_id}, False),
                ({"client_order_id": order_id}, True),
            ):
                with self.subTest(is_first=order_id == first_id, names=list(answer)):
                    with patch.object(self.connector, "_api_post", AsyncMock(return_value=answer)):
                        if is_good:
                            self.assertIs(True, await self.connector._send_cancel(order))
                        else:
                            with self.assertRaisesRegex(PolledAnswerIncompleteError, "not about this order"):
                                await self.connector._send_cancel(order)
        first = self.connector.in_flight_orders[first_id]
        with self.assertLogs(self.connector.logger(), level="WARNING") as logs:
            self.assertIsNone(await self.cancel(first))  # the stand-in answers with both ids of this order
        self.assertIn("not about this order", "\n".join(logs.output))
        self.assertEqual("CANCELLED", self.state_on_exchange(first))
        self.assertEqual((0, frozenset()), (self.reads_of(first), self.connector.accepted_cancellations))
        self.assert_open(first)

    async def test_refused_credentials_change_nothing_and_stop_new_orders(self):
        order = await self.place()
        before = self.what_is_known(order)
        self.stand_in.refuse_next(CANCEL, 401, "INVALID_TOKEN")
        self.assertIsNone(await self.cancel(order))
        self.assertEqual((before, 0), (self.what_is_known(order), self.reads_of(order)))
        self.assertFalse(self.connector.status_dict["account_balance"])
        self.assertIn("refuses the key or the signature", await self.refused_locally(amount="0.1"))
        await self.connector._update_balances()
        self.assertFalse(self.connector.status_dict["account_balance"])
        self.assertEqual(order.client_order_id, await self.cancel(order))  # a cancel is sent all the same
        await self.connector._update_balances()
        self.assertTrue(self.connector.status_dict["account_balance"])
        self.assert_known(await self.place(amount="0.1"))

    async def test_the_answer_that_there_is_no_such_order_ends_nothing(self):
        """The order never arrived. Webull says so to each cancel and to the question after it, and the money stays held."""
        self.stand_in.drop_next_request(PLACE, is_closed=True)
        order = await self.place()
        for number in range(1, 6):
            self.assertIsNone(await self.cancel(order))
            self.assert_unknown(order, is_on_exchange=False)
            self.assertEqual((number, number), (len(self.cancels()), self.reads_of(order)))
        self.assertEqual((frozenset(), {}), (self.connector.accepted_cancellations, self.connector._misses))
        await self.connector._update_balances()
        self.assertEqual([order.client_order_id], list(self.connector._holds))

    async def test_an_accepted_cancel_is_no_success_as_long_as_webull_shows_the_order_as_open(self):
        order = await self.place()
        order_id = order.client_order_id
        self.dialect.only_accepts_cancels_of.add(order_id)
        for _ in range(2):
            self.assertIsNone(await self.cancel(order))
            self.assert_open(order)
            self.assertEqual({order_id}, self.connector.accepted_cancellations)
        self.assertEqual([CREATED], self.names_of(order_id))
        self.stand_in.end_order(order_id, "CANCELLED")
        await self.assert_next_pass_ends(order)
        self.assertEqual(frozenset(), self.connector.accepted_cancellations)


class TestFillsAroundACancel(CancellingTestCase):
    async def test_a_cancel_of_an_order_that_has_filled_meanwhile_books_the_fill(self):
        """
        Nobody knows what Webull says to such a cancel. The stand-in refuses it with a code that is made up. So the cancel is no
        success, and the next pass brings the fill and the end.
        """
        order = await self.place()
        order_id = order.client_order_id
        self.stand_in.fill(order_id, "1", "100", fee="0.4")
        with self.assertLogs(self.connector.logger(), level="WARNING") as logs:
            self.assertIsNone(await self.cancel(order))
        self.assertIn("HTTP 417, code MADE_UP_ORDER_HAS_ENDED", "\n".join(logs.output))
        await self.assert_next_pass_ends(order, OrderState.FILLED)
        self.assertEqual([CREATED, FILL, COMPLETED], self.names_of(order_id))
        self.assertEqual(
            ([(Decimal(1), Decimal(100))], [(Decimal("0.4"), REPORTED)]), (self.fills_of(order), self.fees_of(order)))

    async def test_so_does_one_that_was_accepted_before_the_order_filled(self):
        order = await self.place()
        order_id, send_cancel = order.client_order_id, self.connector._send_cancel
        self.dialect.only_accepts_cancels_of.add(order_id)

        async def fill_after_the_answer(asked_for: InFlightOrder) -> bool:
            is_accepted = await send_cancel(asked_for)
            self.stand_in.fill(order_id, "1", "100", fee="0.4")
            return is_accepted

        self.patch(self.connector, "_send_cancel", fill_after_the_answer)
        self.assertIsNone(await self.cancel(order))
        self.assertEqual(
            (OrderState.FILLED, [CREATED, FILL, COMPLETED]), (order.current_state, self.names_of(order_id)))
        self.assertEqual(frozenset(), self.connector.accepted_cancellations)

    async def test_what_fills_between_a_cancel_that_got_lost_and_the_next_one_is_booked_once(self):
        """The connection of the first cancel ends at once, or it stays open without an answer until the time is over."""
        for is_closed in (True, False):
            with self.subTest(is_closed=is_closed):
                order = await self.place()
                order_id = order.client_order_id
                self.stand_in.fill(order_id, "0.4", "100", fee="0.1")
                self.assertTrue(await self.read())
                self.stand_in.drop_next_request(CANCEL, is_closed=is_closed)
                with self.assertLogs(self.connector.logger(), level="WARNING") as logs:
                    with patch.object(polled_constants, "CANCEL_REQUEST_TIMEOUT", 0.5):
                        self.assertIsNone(await self.cancel(order))
                self.assertEqual(not is_closed, "has worked (TimeoutError)" in "\n".join(logs.output))
                self.assert_open(order, OrderState.PARTIALLY_FILLED)
                self.assertEqual(
                    ("PARTIAL_FILLED", 1), (self.state_on_exchange(order), self.cancels().count(order_id)))
                self.stand_in.fill(order_id, "0.2", "100", fee="0.05")
                self.assertEqual(order_id, await self.cancel(order))
                self.assertTrue(await self.read())
                self.assertEqual([CREATED, FILL, FILL, CANCELLED], self.names_of(order_id))
                self.assertEqual(
                    [(Decimal("0.4"), Decimal(100)), (Decimal("0.2"), Decimal(100))], self.fills_of(order))
                self.assertEqual([(Decimal("0.1"), REPORTED), (Decimal("0.05"), REPORTED)], self.fees_of(order))
                self.assertEqual((OrderState.CANCELED, 2), (order.current_state, self.cancels().count(order_id)))
                self.assertEqual(1, len(self.sent_orders(order_id)))


class TestSeveralOrders(CancellingTestCase):
    async def test_cancel_all_sends_every_cancel_first_and_calls_only_that_cancelled_which_webull_calls_so(self):
        cancelled, still_open, filled, unknown = [
            await self.place(amount="0.5"), await self.place(amount="0.5"), await self.place(amount="0.5"),
            await self.place_with_unknown_outcome(amount="0.5")]
        self.stand_in.drop_next_request(PLACE, is_closed=True)
        never_arrived = await self.place(amount="0.5")
        orders = [cancelled, still_open, filled, unknown, never_arrived]
        self.dialect.only_accepts_cancels_of.add(still_open.client_order_id)
        self.stand_in.fill(filled.client_order_id, "0.5", "100", fee="0.1")
        asked = len(self.stand_in.requests)
        results = await self.connector.cancel_all(20)
        self.assertEqual([
            CancellationResult(cancelled.client_order_id, True),
            CancellationResult(still_open.client_order_id, False, accepted=True),
            CancellationResult(filled.client_order_id, False),
            CancellationResult(unknown.client_order_id, True),
            CancellationResult(never_arrived.client_order_id, False)], results)
        self.assertEqual([CANCEL] * 5 + [ORDER] * 5, [request.path for request in self.stand_in.requests[asked:]])
        self.assertCountEqual([order.client_order_id for order in orders], self.cancels())
        self.assertEqual(
            [OrderState.CANCELED, OrderState.OPEN, OrderState.FILLED, OrderState.CANCELED, OrderState.OPEN],
            [order.current_state for order in orders])
        self.assertEqual([CREATED, FILL, COMPLETED], self.names_of(filled.client_order_id))

    async def test_after_a_restart_the_orders_that_came_back_can_be_cancelled(self):
        """The exchange order id of one of them is not known."""
        order_ids = [
            (await self.place(amount="0.5")).client_order_id, (await self.place_with_unknown_outcome()).client_order_id]
        await self.start_anew()
        orders = [self.connector.in_flight_orders[order_id] for order_id in order_ids]
        self.assertEqual(UNKNOWN, orders[1].exchange_order_id)
        self.assertCountEqual(
            [CancellationResult(order_id, True) for order_id in order_ids], await self.connector.cancel_all(20))
        self.assertCountEqual(order_ids, self.cancels())
        self.assertEqual([[CANCELLED]] * 2, [self.names_of(order_id) for order_id in order_ids])
        self.assertEqual(({}, 2), (self.connector.in_flight_orders, self.number_of_requests(PLACE)))

    async def test_a_cancel_leaves_also_while_nothing_may_be_asked_about_orders(self):
        order = await self.place()
        self.stand_in.refuse_next(ORDER, 429, "TOO_MANY_REQUESTS", retry_after="60")
        self.assertFalse(await self.read())
        self.assertIsNone(await self.cancel(order))
        self.assertEqual(([order.client_order_id], 1), (self.cancels(), self.reads_of(order)))
        self.assertEqual("CANCELLED", self.state_on_exchange(order))
        self.assert_open(order)
        await self.assert_next_pass_ends(order)
        self.assertEqual([order.client_order_id], [sent["client_order_id"] for sent in self.sent_orders()])


class TestTheStartOfTheBot(CancellingTestCase):
    """It cancels all orders that came back before its clock runs. So nobody has read the account or anything else yet."""

    async def start_anew_without_reading(self, number: int) -> List[InFlightOrder]:
        """Gives this many orders as they come back. Each request that comes after this is one of the new connector."""
        for _ in range(number):
            await self.place(amount="0.5")
        with patch.object(self, "read_everything", AsyncMock()):
            await self.start_anew()
        self.stand_in.requests.clear()
        orders = list(self.connector.in_flight_orders.values())
        self.assertEqual((number, None), (len(orders), self.connector._account_id))
        return orders

    def paths(self) -> List[str]:
        return [request.path for request in self.stand_in.requests]

    async def test_all_cancels_share_one_question_for_the_account(self):
        """It has its real budget here. A second question would wait for 10 seconds, and its cancel would not leave."""
        self.patch(CONSTANTS, "RATE_LIMITS", [
            budget if budget.limit_id == ACCOUNTS else RateLimit(limit_id=budget.limit_id, limit=1000, time_interval=1)
            for budget in BUDGETS])
        self.patch(polled_constants, "CANCEL_REQUEST_TIMEOUT", 5.0)
        orders = await self.start_anew_without_reading(4)
        self.assertEqual(
            [CancellationResult(order.client_order_id, True) for order in orders], await self.connector.cancel_all(20))
        self.assertEqual([ACCOUNTS] + [CANCEL] * 4 + [ORDER] * 4, self.paths())
        self.assertCountEqual([order.client_order_id for order in orders], self.cancels())
        self.assertEqual({}, self.connector.in_flight_orders)

    async def test_after_an_error_the_next_cancel_asks_for_the_account_again(self):
        """Only the one that got the error does not leave."""
        orders = await self.start_anew_without_reading(3)
        self.stand_in.refuse_next(ACCOUNTS, 500, "SYSTEM_ERROR")
        results = await self.connector.cancel_all(20)
        self.assertCountEqual([False, True, True], [result.success for result in results])
        self.assertEqual([ACCOUNTS] * 2 + [CANCEL] * 2 + [ORDER] * 3, self.paths())
        [left] = [order for order in orders if order.client_order_id not in self.cancels()]
        self.assert_open(left)
        self.assertEqual("SUBMITTED", self.state_on_exchange(left))
        self.assertEqual(left.client_order_id, await self.cancel(left))

    async def test_a_cancel_that_waits_for_the_account_over_a_stop_asks_for_nothing_after_it(self):
        orders = await self.start_anew_without_reading(2)
        has_come, may_go_on = self.hold_back(ACCOUNTS, is_first_only=True)
        cancelling = [asyncio.ensure_future(self.connector._ask_to_cancel(order)) for order in orders]
        await asyncio.wait_for(has_come.wait(), timeout=20)
        await self.connector.stop_network()
        may_go_on.set()
        self.assertEqual([False] * 2, await asyncio.wait_for(asyncio.gather(*cancelling), timeout=20))
        self.assertEqual([ACCOUNTS], self.paths())
        for order in orders:
            self.assert_open(order)
        results = await self.connector.cancel_all(20)  # the next ones are not concerned
        self.assertEqual([True] * 2, [result.success for result in results])


class TestTheLog(CancellingTestCase):
    async def test_no_log_line_and_no_error_has_a_secret_a_query_or_the_text_of_an_answer(self):
        """For the cancels and for the list of the open orders. The errors of the stand-in have the key and the account in them."""
        order, errors = await self.place(), []
        with self.assertLogs(level=1) as logs:
            for status, code in (
                (500, "SYSTEM_ERROR"), (403, "ACCOUNT_ACCESS_DENIED"), (417, "SOMETHING_NEW"), (401, "INVALID_TOKEN"),
            ):
                for path in (CANCEL, OPEN_ORDERS):
                    self.stand_in.refuse_next(path, status, code)
                self.assertIsNone(await self.cancel(order))
                with self.assertRaises(PolledAnswerIncompleteError) as caught:
                    await self.connector.open_order_ids_on_exchange(self.PAIR)
                errors.append(f"{caught.exception!r} {caught.exception}")
            self.stand_in.cut_next_answer(CANCEL)
            self.assertIsNone(await self.cancel(order))
            await self.assert_next_pass_ends(order)
        for text in ("\n".join((*logs.output, *(str(event) for event in self.events))), "\n".join(errors)):
            for expected in (
                "HTTP 500, code SYSTEM_ERROR", "HTTP 403, code ACCOUNT_ACCESS_DENIED", "HTTP 417, code SOMETHING_NEW", "HTTP 401",
            ):
                self.assertIn(expected, text)
            for secret in (*self.stand_in.secrets(), "?account_id="):
                self.assertNotIn(secret, text)
