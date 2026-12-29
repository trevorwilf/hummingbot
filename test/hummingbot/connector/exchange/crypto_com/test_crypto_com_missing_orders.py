"""An order that the exchange says it does not have: when that ends the order, and when it does not.

The rule is the one of the shared base, which has its own tests. Here is what this connector gives to it: only one answer of the
exchange says that it does not have an order, and whatever else says something about the order shows that it was there.
"""

import math
import time
from decimal import Decimal
from test.hummingbot.connector.exchange.crypto_com.crypto_com_dialect import CryptoComDialect, CryptoComOrdersTestCase
from types import SimpleNamespace
from typing import Any, Callable, Dict, List
from unittest.mock import patch

from hummingbot.connector.exchange.crypto_com import crypto_com_constants as CONSTANTS
from hummingbot.connector.utilities.polled_exchange import polled_constants, polled_exchange_base
from hummingbot.connector.utilities.polled_exchange.polled_errors import PolledAnswerIncompleteError, PolledRefusalError
from hummingbot.core.data_type.in_flight_order import InFlightOrder, OrderState

PLACE_PATH, ORDER_PATH = CryptoComDialect.PLACE_PATH, CryptoComDialect.ORDER_PATH
CANCEL_PATH, OPEN_ORDERS_PATH = CryptoComDialect.CANCEL_PATH, CryptoComDialect.OPEN_ORDERS_PATH
UNKNOWN = polled_constants.UNKNOWN_EXCHANGE_ORDER_ID
CREATED, FAILED = "BuyOrderCreatedEvent", "MarketOrderFailureEvent"
AN_HOUR = range(750, 3601, 150)  # of passes, from the first one after the end of an order that never arrived


class MissingOrdersTestCase(CryptoComOrdersTestCase):
    """
    Only a test moves the clock of the shared base, so the waits are the real ones and nobody waits for them. The clock shows
    whole seconds at first, so that no difference is rounded. Each order here is for 0.1 coins.
    """

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.clock = float(math.ceil(time.monotonic()))
        self.sent_at = self.clock  # of the order that a test looks at
        self.patch(polled_exchange_base, "time", SimpleNamespace(monotonic=lambda: self.clock))
        self.hold = 99 * Decimal("0.1") * (1 + self.TAKER_FEE)

    async def place_without_arriving(self) -> InFlightOrder:
        """The stand-in drops the request, and the connector does not know that."""
        self.stand_in.drop_next_request(PLACE_PATH, is_closed=True)
        order = await self.place_order(amount="0.1")
        self.assertEqual((UNKNOWN, OrderState.OPEN), (order.exchange_order_id, order.current_state))
        self.assertNotIn(order.client_order_id, self.stand_in.orders)
        self.sent_at = self.clock
        return order

    async def place_hidden(self) -> InFlightOrder:
        """The exchange has the order, but the connector does not know that, and no look shows it."""
        self.stand_in.refuse_next(PLACE_PATH, 503, "50001", is_carried_out=True)
        order = await self.place_order(amount="0.1")
        self.assertEqual((UNKNOWN, OrderState.OPEN), (order.exchange_order_id, order.current_state))
        self.stand_in.hide_order(order.client_order_id)
        self.sent_at = self.clock
        return order

    async def place_and_find(self) -> InFlightOrder:
        """An open order that a look has shown. So the shared base knows that this question can find an order."""
        order = await self.place_order(amount="0.1")
        self.assertTrue(await self.read())
        self.assertTrue(self.connector._has_found_an_order)
        return order

    def assert_open(self, order: InFlightOrder, state: OrderState = OrderState.OPEN):
        """Also not about to end: the tracker reports an end a moment after the pass."""
        self.assertEqual((state, set()), (order.current_state, self.connector._refused_orders))
        self.assertIs(order, self.connector.in_flight_orders.get(order.client_order_id))
        self.assertIn(order.client_order_id, self.saved_orders())

    async def passes_at(self, order: InFlightOrder, *seconds: float, state: OrderState = OrderState.OPEN):
        """One pass at each of these times after the sending. The order stays open each time."""
        for each in seconds:
            self.clock = self.sent_at + each
            self.assertTrue(await self.read())
            self.assert_open(order, state)

    async def assert_ends_at(self, order: InFlightOrder, seconds: float):
        self.clock = self.sent_at + seconds
        self.assertTrue(await self.read())
        await self.until(lambda: not order.is_open, seconds=5)
        self.assertIs(OrderState.FAILED, order.current_state)
        self.assertNotIn(order.client_order_id, self.connector.in_flight_orders)
        self.assertNotIn(order.client_order_id, self.saved_orders())

    def before_asking_for(self, set_ups: Dict[str, Callable[[], Any]]):
        """For a with block. By client order id: what is done right before each question about that order."""
        request = self.connector._request_order_snapshot

        async def ask(order: InFlightOrder):
            set_ups.get(order.client_order_id, lambda: None)()
            return await request(order)

        return patch.object(self.connector, "_request_order_snapshot", ask)

    def failed_orders(self) -> List[str]:
        return [event.order_id for event in self.events if type(event).__name__ == FAILED]


class TestTheEnd(MissingOrdersTestCase):
    async def test_a_dropped_order_ends_only_after_three_answers_in_a_row_over_the_two_waits(self):
        self.assertEqual(
            (3, 300.0, 150.0),
            (polled_constants.MISSING_ORDER_MIN_MISSES, polled_constants.MISSING_ORDER_MIN_SECONDS,
             polled_constants.MISSING_ORDER_CHECK_INTERVAL))
        found = await self.place_and_find()
        order = await self.place_without_arriving()
        order_id, found_id = order.client_order_id, found.client_order_id
        before = len(self.stand_in.requests)
        for seconds, misses in ((10, 0), (299.5, 0), (300, 1), (310, 1), (449.5, 1), (450, 2), (599.5, 2)):
            with self.subTest(seconds=seconds):
                await self.passes_at(order, seconds)
                self.assertEqual(misses, len(self.connector._misses.get(order_id, [])))
        await self.assert_ends_at(order, 600)
        failure = self.events[-1]
        self.assertEqual(
            (FAILED, order_id, "PolledOrderMissingError"), (self.event_names[-1], failure.order_id, failure.error_type))
        # Nothing but the look at each order was asked for: no list, no history and no trades.
        self.assertEqual({("POST", ORDER_PATH)}, {(each.method, each.path) for each in self.stand_in.requests[before:]})
        self.assertEqual(self.hold, self.connector._holds[order_id][1])
        await self.connector._update_balances()
        self.assertEqual(({}, Decimal(900)), (self.connector._holds, self.connector.get_available_balance("USD")))
        # It is over for good, and is never sent again.
        for has_restart in (False, True):
            with self.subTest(has_restart=has_restart):
                if has_restart:
                    await self.restart()
                self.assertTrue(await self.read())
                self.assertEqual({found_id}, set(self.connector.in_flight_orders))
                self.assertEqual({found_id}, set(self.saved_orders()))
                self.assert_only_these_were_sent(found_id, order_id)

    async def test_no_answer_counts_as_long_as_the_question_has_found_no_order(self):
        """The question itself can be wrong then."""
        order = await self.place_without_arriving()
        await self.passes_at(order, *range(300, 1501, 300))
        self.assertEqual({}, self.connector._misses)
        await self.place_order(amount="0.1")
        await self.passes_at(order, 1510)  # it finds the other one
        await self.passes_at(order, 1520, 1670, 1819.5)
        await self.assert_ends_at(order, 1820)

    async def test_a_restart_starts_the_count_over(self):
        order_id = (await self.place_without_arriving()).client_order_id
        found_id = (await self.place_and_find()).client_order_id
        await self.passes_at(self.connector.in_flight_orders[order_id], 300, 450)
        await self.restart()
        order, self.sent_at = self.connector.in_flight_orders[order_id], self.clock
        await self.passes_at(order, 10, 150, 299.5, 300, 450, 599.5)
        await self.assert_ends_at(order, 600)
        self.assertEqual([order_id], self.failed_orders())
        self.assert_only_these_were_sent(order_id, found_id)


class TestWhatIsNoMiss(MissingOrdersTestCase):
    async def assert_count_starts_over_after(self, set_up: Callable[[], Any]):
        """Two answers have counted, and the third one is due. This one comes in its place."""
        order = await self.place_without_arriving()
        order_id = order.client_order_id
        await self.passes_at(order, 300, 450)
        self.assertEqual(2, len(self.connector._misses[order_id]))
        self.clock = self.sent_at + 600
        with self.before_asking_for({order_id: set_up}):
            self.assertFalse(await self.read())
        self.assert_open(order)
        self.assertNotIn(order_id, self.connector._misses)
        self.assertEqual(self.hold, self.connector._holds[order_id][1])
        await self.passes_at(order, 610, 760, 909.5)
        await self.assert_ends_at(order, 910)
        await self.connector._update_balances()  # so that a refusal of the key does not keep the next order from leaving

    async def test_no_other_code_and_no_other_status(self):
        await self.place_and_find()
        for status, code in (
            # The right code, but not as it is documented.
            (404, "40401"), (400, "40401"), (401, "40401"), (500, "40401"), (503, "40401"),
            (200, "316"), (500, "316"), (400, "212"), (200, "99999"), (500, "50001"), (502, "50001"), (408, "40801"),
            (429, "42901"), (400, "42901"), (401, "40101"), (400, "40102"),
        ):
            with self.subTest(status=status, code=code):
                await self.assert_count_starts_over_after(lambda: self.stand_in.refuse_next(ORDER_PATH, status, code))

    async def test_no_answer_of_another_shape_and_no_answer_at_all(self):
        """In the first ones the exchange has answered that it does not have the order, but not all of that arrives."""
        change = self.stand_in.change_next_answer
        await self.place_and_find()
        for name, set_up in (
            ("half of it", lambda: self.stand_in.cut_next_answer(ORDER_PATH)),
            ("no code", lambda: change(ORDER_PATH, code=None)), ("no number as its code", lambda: change(ORDER_PATH, code="abc")),
            ("success without a result", lambda: change(ORDER_PATH, code=0)),
            *((f"success with the result {result!r}", lambda result=result: change(ORDER_PATH, code=0, result=result))
              for result in (None, [], {}, "40401", {"code": 40401}, {"status": "CANCELED"})),
            # The documentation has a result only with the code for success, and the method is the one that was asked.
            *((f"not found with the result {result!r}", lambda result=result: change(ORDER_PATH, result=result))
              for result in ([], {}, "ACTIVE", {"status": "ACTIVE"})),
            ("not found for another method", lambda: change(ORDER_PATH, method=CONSTANTS.CANCEL_ORDER_METHOD)),
            ("no connection", lambda: self.stand_in.drop_next_request(ORDER_PATH, is_closed=True)),
        ):
            with self.subTest(name):
                await self.assert_count_starts_over_after(set_up)

    async def test_the_right_code_next_to_the_order_itself_is_no_miss(self):
        """The third answer has the code for not found, and with it the order as it is. One of the two is wrong."""
        found = await self.place_and_find()
        order = await self.place_hidden()
        order_id = order.client_order_id
        await self.passes_at(order, 300, 450)
        self.assertEqual(2, len(self.connector._misses[order_id]))

        def show_with_the_wrong_code():
            self.stand_in.hide_order(order_id, seconds=0)
            self.stand_in.change_next_answer(ORDER_PATH, code=int(CONSTANTS.CRYPTO_COM_NOT_FOUND_CODE))

        self.clock = self.sent_at + 600
        with self.before_asking_for({order_id: show_with_the_wrong_code}):
            self.assertFalse(await self.read())
        self.assert_open(order)
        self.assertNotIn(order_id, self.connector._misses)
        self.assertEqual(self.hold, self.connector._holds[order_id][1])
        self.stand_in.fill(order_id, "0.1", 98, "0.01")
        self.assertTrue(await self.read())
        self.assertEqual((OrderState.FILLED, 1), (order.current_state, len(self.fills)))
        self.assertEqual([], self.failed_orders())
        self.assert_only_these_were_sent(found.client_order_id, order_id)

    async def test_only_the_code_that_the_constant_names_means_not_found(self):
        order = await self.place_order()
        for named, other in (("40401", "316"), ("316", "40401")):
            with self.subTest(named=named), patch.object(CONSTANTS, "CRYPTO_COM_NOT_FOUND_CODE", named):
                self.stand_in.refuse_next(ORDER_PATH, 200, named)
                self.assertIsNone(await self.connector._request_order_snapshot(order))
                self.stand_in.refuse_next(ORDER_PATH, 200, other)
                with self.assertRaises(PolledRefusalError):
                    await self.connector._request_order_snapshot(order)


class TestAnOrderThatWasShown(MissingOrdersTestCase):
    """The exchange had it. So it does not end because the exchange says later that it does not have it."""

    async def test_one_look_is_enough_whether_its_report_can_be_used_or_not(self):
        """
        Each order gets one report, after two answers that have counted. Then all of them are hidden again for an hour. One more
        order has never arrived, and ends meanwhile by the same questions.
        """
        found = await self.place_and_find()
        never_arrived = await self.place_without_arriving()
        reports, orders, set_ups = [
            {}, {"status": "a new word"}, {"status": None}, {"cumulative_quantity": "abc"}, {"cumulative_quantity": None},
            {"cumulative_value": "abc"}, {"avg_price": "abc"}, {"instrument_name": "FAR_USD"}, {"side": None},
            {"order_id": None}, {"order_id": "abc"}, "client_oid", "order_id", "neither",
        ], [], {}
        for report in reports:
            order = await self.place_hidden()
            order_id = order.client_order_id
            orders.append(order)
            only_ids = {
                "client_oid": {"client_oid": order_id}, "order_id": {"order_id": self.stand_in.orders[order_id].exchange_order_id},
                "neither": {"client_oid": None, "order_id": None}}

            def show(order=order, report=report, only_ids=only_ids):
                self.stand_in.hide_order(order.client_order_id, seconds=0)
                if isinstance(report, str):  # the answer has nothing but this
                    self.stand_in.change_next_answer(ORDER_PATH, result=only_ids[report])
                else:
                    self.change_next_row(order, **report)

            set_ups[order_id] = show
        for seconds in (300, 450):
            await self.passes_at(never_arrived, seconds)
        self.assertEqual({2}, {len(self.connector._misses[order_id]) for order_id in set_ups})
        self.clock = self.sent_at + 460
        with self.before_asking_for(set_ups):
            self.assertFalse(await self.read())
        for order_id in set_ups:
            self.stand_in.hide_order(order_id)
        self.assertEqual([never_arrived.client_order_id], list(self.connector._misses))
        self.assertEqual(
            [True] + [False] * (len(reports) - 1), [order.exchange_order_id != UNKNOWN for order in orders])

        await self.assert_ends_at(never_arrived, 600)
        for seconds in AN_HOUR:
            await self.passes_at(found, seconds)
        for order, report in zip(orders, reports):
            with self.subTest(report=report):
                self.assert_open(order)
                self.assertEqual(self.hold, self.connector._holds[order.client_order_id][1])
        self.assertEqual([never_arrived.client_order_id], self.failed_orders())
        # Only the first report could be used. So a balance that comes after it has what the exchange reserves for that order.
        await self.connector._update_balances()
        self.assertEqual(900 - (len(orders) - 1) * self.hold, self.connector.get_available_balance("USD"))
        self.assertEqual({order.client_order_id for order in orders[1:]}, set(self.connector._holds))
        self.assert_only_these_were_sent(
            found.client_order_id, never_arrived.client_order_id, *(order.client_order_id for order in orders))

        # Once the exchange shows them again they go on as if nothing had been.
        for order in orders:
            self.stand_in.hide_order(order.client_order_id, seconds=0)
            self.stand_in.fill(order.client_order_id, "0.1", 98, "0.01")
        self.assertTrue(await self.read())
        self.assertEqual({OrderState.FILLED}, {order.current_state for order in orders})
        self.assertEqual({(Decimal("0.1"), Decimal(98))}, {(fill.amount, fill.price) for fill in self.fills})
        self.assertEqual(len(orders), len(self.fills))

    async def test_the_list_of_the_open_orders_shows_an_order_too_also_if_the_list_cannot_be_used(self):
        """It comes after two answers that have counted. Nothing of it is booked, and no pass asks for a list by itself."""
        found = await self.place_and_find()
        never_arrived = await self.place_without_arriving()
        orders = [await self.place_hidden() for _ in range(2)]
        for order in orders:
            self.stand_in.fill(order.client_order_id, "0.04", 99, "0.01")
        await self.passes_at(never_arrived, 300, 450)
        for order, is_usable in zip(orders, (True, False)):
            order_id = order.client_order_id
            self.assertEqual(2, len(self.connector._misses[order_id]))
            self.stand_in.hide_order(order_id, seconds=0)
            if is_usable:
                snapshots = await self.connector._request_open_orders(self.PAIR)
                self.assertEqual([found.client_order_id, order_id], [snapshot.client_order_id for snapshot in snapshots])
            else:
                rows = [self.dialect.order_row(self.stand_in.orders[each.client_order_id]) for each in (order, found)]
                rows[1]["status"] = "a new word"
                self.stand_in.change_next_answer(OPEN_ORDERS_PATH, result={"data": rows})
                with self.assertRaises(PolledAnswerIncompleteError):
                    await self.connector._request_open_orders(self.PAIR)
            self.stand_in.hide_order(order_id)
            self.assertNotIn(order_id, self.connector._misses)
            self.assertEqual((UNKNOWN, Decimal(0)), (order.exchange_order_id, order.executed_amount_base))
        self.assertEqual([never_arrived.client_order_id], list(self.connector._misses))

        await self.assert_ends_at(never_arrived, 600)
        for seconds in AN_HOUR:
            await self.passes_at(found, seconds)
        for order in orders:
            self.assert_open(order)
            self.assertEqual(self.hold, self.connector._holds[order.client_order_id][1])
        self.assertEqual([never_arrived.client_order_id], self.failed_orders())
        self.assertEqual(2, len(self.stand_in.requests_for(OPEN_ORDERS_PATH)))
        self.assert_only_these_were_sent(
            found.client_order_id, never_arrived.client_order_id, *(order.client_order_id for order in orders))
        for order in orders:
            self.stand_in.hide_order(order.client_order_id, seconds=0)
        self.assertTrue(await self.read())
        self.assertEqual({OrderState.PARTIALLY_FILLED}, {order.current_state for order in orders})
        self.assertEqual([Decimal("0.04")] * 2, [fill.amount for fill in self.fills])

    async def test_a_confirmed_cancel_with_an_exchange_order_id_shows_the_order_also_after_a_restart(self):
        """
        The exchange has cancelled an order that no look shows, and part of it had filled before. If the order ended as a missing
        one, that fill would be lost. A confirmation without the id says only that a request has arrived, so the order that never
        did ends all the same.
        """
        found_id = (await self.place_and_find()).client_order_id
        never_arrived, order = await self.place_without_arriving(), await self.place_hidden()
        never_arrived_id, order_id = never_arrived.client_order_id, order.client_order_id
        self.stand_in.fill(order_id, "0.04", 99, "0.01")
        await self.passes_at(order, 300, 450)
        self.stand_in.change_next_answer(CANCEL_PATH, code=0, result={"client_oid": never_arrived_id})
        for each, misses in ((never_arrived, 2), (order, 0)):
            self.assertEqual(2, len(self.connector._misses[each.client_order_id]))
            self.assertFalse(await self.cancel(each))
            self.assertIn(each.client_order_id, self.connector.accepted_cancellations)
            self.assertEqual(misses, len(self.connector._misses.get(each.client_order_id, [])))
            self.assert_open(each)
        self.assertEqual("CANCELED", self.stand_in.orders[order_id].state)
        self.assertEqual((UNKNOWN, Decimal(0)), (order.exchange_order_id, order.executed_amount_base))
        await self.assert_ends_at(never_arrived, 600)
        self.assertEqual([never_arrived_id], self.failed_orders())

        await self.restart()
        self.sent_at, order = self.clock, self.connector.in_flight_orders[order_id]
        await self.passes_at(order, 10, 300, 450, 600, *AN_HOUR)
        self.assertEqual(([], self.hold), (self.events, self.connector._holds[order_id][1]))
        self.stand_in.hide_order(order_id, seconds=0)
        self.assertTrue(await self.read())
        self.assertIs(OrderState.CANCELED, order.current_state)
        self.assertEqual([(order_id, Decimal("0.04"))], [(fill.order_id, fill.amount) for fill in self.fills])
        self.assert_only_these_were_sent(found_id, never_arrived_id, order_id)

    async def test_a_restart_does_not_forget_that_an_order_was_shown(self):
        """
        No order here has an exchange order id or a fill that would say so, only a report that could not be used or a list. The
        second restart gets what the first one has saved again.
        """
        found_id = (await self.place_and_find()).client_order_id
        never_arrived_id = (await self.place_without_arriving()).client_order_id
        shown_ids = []
        for report in ({"status": "a new word"}, {"cumulative_quantity": "abc"}, {"order_id": None}, None):
            order = await self.place_hidden()
            order_id = order.client_order_id
            shown_ids.append(order_id)
            self.stand_in.hide_order(order_id, seconds=0)
            if report is None:
                await self.connector._request_open_orders(self.PAIR)
            else:
                with self.before_asking_for({order_id: lambda: self.change_next_row(order, **report)}):
                    self.assertFalse(await self.read())
            self.stand_in.hide_order(order_id)
            self.assertEqual((UNKNOWN, OrderState.OPEN), (order.exchange_order_id, order.current_state))
        await self.restart()
        self.assertTrue(self.connector._commit_tracking_states())
        await self.restart()

        self.sent_at = self.clock
        orders = dict(self.connector.in_flight_orders)
        self.assertEqual({found_id, never_arrived_id, *shown_ids}, set(orders))
        self.assertEqual({}, self.connector._misses)
        await self.passes_at(orders[never_arrived_id], 10, 300, 450, 599.5)
        await self.assert_ends_at(orders[never_arrived_id], 600)
        for seconds in AN_HOUR:
            await self.passes_at(orders[found_id], seconds)
        for order_id in shown_ids:
            with self.subTest(order_id=order_id):
                self.assert_open(orders[order_id])
                self.assertEqual(UNKNOWN, orders[order_id].exchange_order_id)
                self.assertEqual(self.hold, self.connector._holds[order_id][1])
        self.assertEqual([never_arrived_id], self.failed_orders())
        self.assert_only_these_were_sent(found_id, never_arrived_id, *shown_ids)

    async def test_one_that_was_confirmed_with_its_id_and_is_never_shown_stays_open_with_its_hold(self):
        found = await self.place_and_find()
        never_arrived = await self.place_without_arriving()
        order = await self.place_order(amount="0.1")
        order_id = order.client_order_id
        self.assertEqual(self.stand_in.orders[order_id].exchange_order_id, order.exchange_order_id)
        self.stand_in.hide_order(order_id)
        await self.passes_at(order, 300, 450)
        await self.assert_ends_at(never_arrived, 600)
        with self.assertLogs(self.connector.logger(), level="WARNING") as logs:
            await self.passes_at(order, *AN_HOUR)
        self.assertIn(f"The exchange does not show order {order_id}", "\n".join(logs.output))
        await self.connector._update_balances()
        self.assertEqual([order_id], list(self.connector._holds))
        self.assertEqual(900 - self.hold, self.connector.get_available_balance("USD"))
        self.assertEqual([never_arrived.client_order_id], self.failed_orders())
        self.assert_only_these_were_sent(found.client_order_id, never_arrived.client_order_id, order_id)

    async def test_one_with_a_fill_goes_on_when_the_exchange_shows_it_again_also_after_a_restart(self):
        never_arrived = await self.place_without_arriving()
        order_id = (await self.place_and_find()).client_order_id
        found = await self.place_order(amount="0.1")
        self.stand_in.fill(order_id, "0.04", 99, "0.01")
        self.assertTrue(await self.read())
        self.stand_in.hide_order(order_id)
        await self.passes_at(found, 300, 450)
        await self.assert_ends_at(never_arrived, 600)
        await self.restart()
        self.sent_at = self.clock
        order = self.connector.in_flight_orders[order_id]
        await self.passes_at(order, 10, 300, 450, 600, *AN_HOUR, state=OrderState.PARTIALLY_FILLED)
        self.assertEqual([], self.events)
        self.stand_in.hide_order(order_id, seconds=0)
        self.stand_in.fill(order_id, "0.06", 98, "0.01")
        self.assertTrue(await self.read())
        self.assertIs(OrderState.FILLED, order.current_state)
        self.assertEqual([(Decimal("0.06"), Decimal(98))], [(fill.amount, fill.price) for fill in self.fills])
        self.assert_only_these_were_sent(never_arrived.client_order_id, order_id, found.client_order_id)
