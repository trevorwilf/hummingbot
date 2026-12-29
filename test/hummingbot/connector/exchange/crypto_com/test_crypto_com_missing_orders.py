"""An order that the exchange says it does not have: when that ends the order, and when it does not.

The rule is the one of the shared base, which has its own tests. Here is what this connector gives to it: only one answer of the
exchange says that it does not have an order, and what the look at the order or the answer to its placing or its cancel says
about the order shows that it was there. A list shows nothing here, and none of this is saved.
"""

import asyncio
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
            (404, "40401"), (400, "40401"), (401, "40401"), (403, "40401"), (500, "40401"), (503, "40401"),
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
            # The documentation has a result only with the code for success.
            *((f"not found with the result {result!r}", lambda result=result: change(ORDER_PATH, result=result))
              for result in ([], {}, "ACTIVE", {"status": "ACTIVE"})),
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


class TestACancelThatIsUnderWay(MissingOrdersTestCase):
    """
    Its answer can still show the order. So until it is over no answer of not found counts for this order, and the order does not
    end by the ones that have counted before.
    """

    def hold_back_the_answers_to_cancels(self) -> List[asyncio.Event]:
        """The exchange gets each cancel at once. Its answer, whatever it is, arrives when the event with its number is set."""
        api_request, events = self.connector._api_request, []

        async def api_request_and_wait(path_url: str, **kwargs):
            if path_url != CONSTANTS.CANCEL_ORDER_METHOD:
                return await api_request(path_url, **kwargs)
            may_arrive = asyncio.Event()
            events.append(may_arrive)
            try:
                return await api_request(path_url, **kwargs)
            finally:
                await may_arrive.wait()

        self.patch(self.connector, "_api_request", api_request_and_wait)
        return events

    async def begin_to_cancel(self, order: InFlightOrder) -> asyncio.Future:
        """The exchange has the request when this returns."""
        before = len(self.stand_in.requests_for(CANCEL_PATH))
        cancelling = asyncio.ensure_future(self.cancel(order))
        await self.until(lambda: len(self.stand_in.requests_for(CANCEL_PATH)) > before)
        return cancelling

    async def place_hidden_with_a_fill(self) -> InFlightOrder:
        order = await self.place_hidden()
        self.stand_in.fill(order.client_order_id, "0.04", 99, "0.01")
        return order

    async def assert_goes_on_to_its_real_end(self, order: InFlightOrder, *failed_ids: str):
        """
        Whatever the looks say for an hour. If it had ended as a missing order, its fill would be lost. The others are the ones
        that have failed by then.
        """
        order_id = order.client_order_id
        self.assertEqual({}, dict(self.connector._cancels_under_way))
        self.assertNotIn(order_id, self.connector._misses)
        await self.passes_at(order, *AN_HOUR)
        self.assertEqual(self.hold, self.connector._holds[order_id][1])
        self.stand_in.hide_order(order_id, seconds=0)
        self.assertTrue(await self.read())
        self.assertIs(OrderState.CANCELED, order.current_state)
        self.assertEqual([(order_id, Decimal("0.04"))], [(fill.order_id, fill.amount) for fill in self.fills])
        self.assertEqual(list(failed_ids), self.failed_orders())

    async def test_the_cancel_of_one_order_does_not_put_off_the_end_of_another_one(self):
        """Otherwise a strategy that cancels often would keep an order that never arrived, and all that it holds, for ever."""
        await self.place_and_find()
        order, never_arrived = await self.place_hidden_with_a_fill(), await self.place_without_arriving()
        order_id, never_arrived_id = order.client_order_id, never_arrived.client_order_id
        await self.passes_at(never_arrived, 300)
        answers = self.hold_back_the_answers_to_cancels()
        cancelling = await self.begin_to_cancel(order)
        await self.passes_at(never_arrived, 450)
        self.assertEqual([1, 2], [len(self.connector._misses[each]) for each in (order_id, never_arrived_id)])
        await self.assert_ends_at(never_arrived, 600)
        self.assertFalse(cancelling.done())
        self.assert_open(order)
        self.assertEqual(1, len(self.connector._misses[order_id]))
        answers[0].set()
        self.assertFalse(await cancelling)
        await self.assert_goes_on_to_its_real_end(order, never_arrived_id)

    async def test_the_third_answer_does_not_count_while_a_cancel_is_under_way(self):
        await self.place_and_find()
        order = await self.place_hidden_with_a_fill()
        order_id = order.client_order_id
        await self.passes_at(order, 300, 450)
        answers = self.hold_back_the_answers_to_cancels()
        cancelling = await self.begin_to_cancel(order)
        await self.passes_at(order, 600, 740)
        self.assertEqual((False, 2), (cancelling.done(), len(self.connector._misses[order_id])))
        answers[0].set()
        self.assertFalse(await cancelling)
        self.assertEqual("CANCELED", self.stand_in.orders[order_id].state)
        await self.assert_goes_on_to_its_real_end(order)

    async def test_an_order_does_not_end_by_a_third_answer_that_came_before_its_cancel_began(self):
        """The answer has counted, and the pass still asks for another order when the cancel begins."""
        order = await self.place_hidden_with_a_fill()
        order_id, other_id = order.client_order_id, (await self.place_and_find()).client_order_id
        await self.passes_at(order, 300, 450)
        answers, cancels = self.hold_back_the_answers_to_cancels(), []

        def begin_to_cancel():
            self.assertEqual(3, len(self.connector._misses[order_id]))
            cancels.append(asyncio.ensure_future(self.cancel(order)))

        self.clock = self.sent_at + 600
        with self.before_asking_for({other_id: begin_to_cancel}):
            self.assertTrue(await self.read())
        self.assert_open(order)
        await self.until(lambda: self.stand_in.orders[order_id].state == "CANCELED")
        answers[0].set()
        self.assertFalse(await cancels[0])
        await self.assert_goes_on_to_its_real_end(order)

    async def test_the_end_of_one_cancel_is_not_the_end_of_another_one_for_the_same_order(self):
        """The first one gets the exchange order id, but late. The second one hears before that that nothing is left to cancel."""
        await self.place_and_find()
        order = await self.place_hidden_with_a_fill()
        await self.passes_at(order, 300, 450)
        answers = self.hold_back_the_answers_to_cancels()
        first = await self.begin_to_cancel(order)
        await self.until(lambda: self.stand_in.orders[order.client_order_id].state == "CANCELED")
        second = await self.begin_to_cancel(order)
        self.clock = self.sent_at + 600
        answers[1].set()
        self.assertFalse(await second)  # it has asked for the order after its cancel, and that was the third answer
        await self.passes_at(order, 610)
        self.assertEqual((False, 2), (first.done(), len(self.connector._misses[order.client_order_id])))
        answers[0].set()
        self.assertFalse(await first)
        await self.assert_goes_on_to_its_real_end(order)

    async def test_a_cancel_that_does_not_show_the_order_only_puts_off_its_end(self):
        """What had counted stays, and the next answer counts again. Otherwise an order that never arrived could stay for ever."""
        await self.place_and_find()
        answers = self.hold_back_the_answers_to_cancels()
        for status, code in (CryptoComDialect.NOT_FOUND, (503, "50001")):
            with self.subTest(status=status, code=code):
                order = await self.place_without_arriving()
                await self.passes_at(order, 300, 450)
                self.stand_in.refuse_next(CANCEL_PATH, status, code)
                cancelling = await self.begin_to_cancel(order)
                await self.passes_at(order, 600)
                self.assertEqual(2, len(self.connector._misses[order.client_order_id]))
                answers[-1].set()
                self.assertFalse(await cancelling)
                self.assert_open(order)
                await self.assert_ends_at(order, 610)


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

    async def test_an_order_that_only_a_list_shows_ends_like_one_that_never_arrived(self):
        """
        The list comes after two answers that have counted, and changes nothing about any order, whether it can be used or not.
        Only the look at the order decides. No pass asks for a list by itself.
        """
        found = await self.place_and_find()
        never_arrived = await self.place_without_arriving()
        orders = [await self.place_hidden() for _ in range(4)]
        await self.passes_at(never_arrived, 300, 450)

        def times_of_misses():
            return {order_id: tuple(misses) for order_id, misses in self.connector._misses.items()}

        self.assertEqual(
            {order.client_order_id: (self.sent_at + 300, self.sent_at + 450) for order in (never_arrived, *orders)},
            times_of_misses())
        for order, fault, error in zip(
                orders, (None, "a word that is not known", "another instrument", "an entry that is no object"),
                (None, None, "An order in the list does not say its pair", "The answer of the exchange lacks the list of its data")):
            with self.subTest(fault=fault):
                order_id = order.client_order_id
                before = order.to_json(), self.saved_orders(), times_of_misses(), set(self.connector._shown_orders)
                self.stand_in.hide_order(order_id, seconds=0)
                rows = [self.dialect.order_row(self.stand_in.orders[each.client_order_id]) for each in (found, order)]
                if fault == "a word that is not known":
                    rows[1]["status"] = "a new word"
                elif fault == "another instrument":
                    rows[0]["instrument_name"] = self.OTHER_SYMBOL
                elif fault == "an entry that is no object":
                    rows.append("a row")
                if fault is not None:
                    self.stand_in.change_next_answer(OPEN_ORDERS_PATH, result={"data": rows})
                if error is None:
                    self.assertEqual(
                        [found.client_order_id, order_id], await self.connector.open_order_ids_on_exchange(self.PAIR))
                else:
                    with self.assertRaises(PolledAnswerIncompleteError) as caught:
                        await self.connector.open_order_ids_on_exchange(self.PAIR)
                    self.assertIn(error, str(caught.exception))
                self.stand_in.hide_order(order_id)
                self.assertEqual(before, (
                    order.to_json(), self.saved_orders(), times_of_misses(), self.connector._shown_orders))
                self.assertEqual(UNKNOWN, order.exchange_order_id)
        await self.passes_at(never_arrived, 599.5)

        missing = [never_arrived, *orders]
        for order in missing:
            await self.assert_ends_at(order, 600)
        missing_ids = [order.client_order_id for order in missing]
        self.assertCountEqual(missing_ids, self.failed_orders())
        self.assertEqual({found.client_order_id}, set(self.connector.in_flight_orders))
        self.assertEqual(4, len(self.stand_in.requests_for(OPEN_ORDERS_PATH)))
        self.assert_only_these_were_sent(found.client_order_id, *missing_ids)

    async def test_a_confirmed_cancel_with_an_exchange_order_id_shows_the_order(self):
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
        await self.passes_at(order, *AN_HOUR)
        self.assertEqual([never_arrived_id], self.failed_orders())
        self.assertEqual(self.hold, self.connector._holds[order_id][1])
        self.stand_in.hide_order(order_id, seconds=0)
        self.assertTrue(await self.read())
        self.assertIs(OrderState.CANCELED, order.current_state)
        self.assertEqual([(order_id, Decimal("0.04"))], [(fill.order_id, fill.amount) for fill in self.fills])
        self.assert_only_these_were_sent(found_id, never_arrived_id, order_id)

    async def test_an_answer_to_a_cancel_shows_the_order_by_its_exchange_order_id_also_if_it_confirms_nothing(self):
        """
        The first ones have the exchange order id, but no client order id that can be read. So no cancel counts as accepted, but
        the exchange has the order, and a part of it has filled. The last two have the id of another order, one that is known
        here and one that is not. They show nothing about the order that was asked for and only start its count over, so an order
        that never arrived still ends.
        """
        found = await self.place_and_find()
        answers = []
        for named in ({}, {"client_oid": None}, {"client_oid": ""}, {"client_oid": 7}):
            order = await self.place_hidden()
            self.stand_in.fill(order.client_order_id, "0.04", 99, "0.01")
            answers.append((order, {**named, "order_id": self.stand_in.orders[order.client_order_id].exchange_order_id}))
        hidden = [order for order, _ in answers]
        for result in ({"order_id": found.exchange_order_id}, {"client_oid": "another", "order_id": "7"}):
            answers.append((await self.place_without_arriving(), result))
        never_arrived = [order for order, _ in answers[len(hidden):]]
        hidden_ids, never_arrived_ids = [[order.client_order_id for order in orders] for orders in (hidden, never_arrived)]

        await self.passes_at(found, 300, 450)
        for order, result in answers:
            with self.subTest(result=result):
                order_id = order.client_order_id
                self.assertEqual(2, len(self.connector._misses[order_id]))
                self.stand_in.change_next_answer(CANCEL_PATH, code=0, result=result)
                self.assertFalse(await self.cancel(order))
                self.assertEqual(frozenset(), self.connector.accepted_cancellations)
                self.assertNotIn(order_id, self.connector._misses)
                self.assertIs(order_id in hidden_ids, order_id in self.connector._shown_orders)
                self.assert_open(order)
                self.assertEqual((UNKNOWN, Decimal(0)), (order.exchange_order_id, order.executed_amount_base))
        self.assertEqual({"CANCELED"}, {self.stand_in.orders[order_id].state for order_id in hidden_ids})

        await self.passes_at(never_arrived[0], 600, 750, 899.5)
        for order in never_arrived:
            await self.assert_ends_at(order, 900)
        await self.passes_at(found, *range(1050, 3601, 150))
        self.assertCountEqual(never_arrived_ids, self.failed_orders())
        for order in hidden:
            self.assert_open(order)
            self.assertEqual(self.hold, self.connector._holds[order.client_order_id][1])
            self.stand_in.hide_order(order.client_order_id, seconds=0)
        self.assertTrue(await self.read())
        self.assertEqual({OrderState.CANCELED}, {order.current_state for order in hidden})
        self.assertCountEqual(
            [(order_id, Decimal("0.04")) for order_id in hidden_ids], [(fill.order_id, fill.amount) for fill in self.fills])
        self.assert_only_these_were_sent(found.client_order_id, *hidden_ids, *never_arrived_ids)

    async def place_hidden_with_result(self, change: Callable[[Dict[str, Any]], Any]) -> InFlightOrder:
        """The exchange carries out the placing and says success, but not with the result that it should have. No look shows it."""
        place = self.dialect._place

        def place_and_change(*args):
            status, answer = place(*args)
            return status, {**answer, "result": change(answer["result"])}

        with patch.object(self.dialect, "_place", place_and_change):
            order = await self.place_order(amount="0.1")
        self.stand_in.hide_order(order.client_order_id)
        return order

    async def test_an_answer_to_a_placing_shows_the_order_also_if_it_cannot_be_used(self):
        """
        The exchange has each of the first orders, and says so with one of the two ids at least. The other one is missing or
        wrong, so the outcome is unknown. A part of each has filled, and no look shows it for an hour: if it ended as a missing
        one, that fill would be lost. The answers after them say success too, but they name another order or none at all. They show
        nothing about the order that was placed, so one that never arrived still ends.
        """
        found = await self.place_and_find()
        hidden, never_arrived = [], []
        for change in (
            lambda ids: {"order_id": ids["order_id"]},
            *(lambda ids, value=value: {**ids, "client_oid": value} for value in (None, "", 7)),
            lambda ids: {"client_oid": ids["client_oid"]},
            *(lambda ids, value=value: {**ids, "order_id": value} for value in (None, "null", found.exchange_order_id)),
        ):
            hidden.append(await self.place_hidden_with_result(change))
            self.stand_in.fill(hidden[-1].client_order_id, "0.04", 99, "0.01")
        for result in ({"order_id": found.exchange_order_id}, {"client_oid": "another", "order_id": "7"}, {}, [], None):
            with patch.dict(self.dialect.results, {PLACE_PATH: result}):  # nothing is carried out
                never_arrived.append(await self.place_order(amount="0.1"))
        hidden_ids, never_arrived_ids = [[order.client_order_id for order in orders] for orders in (hidden, never_arrived)]
        self.assertEqual({found.client_order_id, *hidden_ids}, set(self.stand_in.orders))
        self.assertEqual({found.client_order_id, *hidden_ids}, self.connector._shown_orders)
        for order in (*hidden, *never_arrived):
            self.assert_open(order)
            self.assertEqual(UNKNOWN, order.exchange_order_id)

        self.sent_at = self.clock
        await self.passes_at(found, 300, 450, 599.5)
        self.assertEqual(dict.fromkeys(never_arrived_ids, 2), {
            order_id: len(misses) for order_id, misses in self.connector._misses.items()})
        for order in never_arrived:
            await self.assert_ends_at(order, 600)
        await self.passes_at(found, *AN_HOUR)
        self.assertCountEqual(never_arrived_ids, self.failed_orders())
        for order in hidden:
            self.assert_open(order)
            self.assertEqual((UNKNOWN, Decimal(0)), (order.exchange_order_id, order.executed_amount_base))
            self.assertEqual(self.hold, self.connector._holds[order.client_order_id][1])
            self.stand_in.hide_order(order.client_order_id, seconds=0)
        self.assertTrue(await self.read())
        for order in hidden:
            self.assert_open(order, OrderState.PARTIALLY_FILLED)
            self.assertEqual(self.stand_in.orders[order.client_order_id].exchange_order_id, order.exchange_order_id)
        self.assertCountEqual(
            [(order_id, Decimal("0.04")) for order_id in hidden_ids], [(fill.order_id, fill.amount) for fill in self.fills])
        self.assert_only_these_were_sent(found.client_order_id, *hidden_ids, *never_arrived_ids)

    async def test_after_a_restart_only_what_was_saved_says_that_an_order_was_shown(self):
        """
        No order here has an exchange order id or a fill that would say so, only a report that could not be used. That counts as
        long as the process runs, and is saved nowhere. After a restart these orders end after three answers in a row again.
        """
        found = await self.place_and_find()
        found_id, orders = found.client_order_id, []
        for report in ({"status": "a new word"}, {"cumulative_quantity": "abc"}, {"order_id": None}):
            order = await self.place_hidden()
            order_id = order.client_order_id
            orders.append(order)
            before = self.saved_orders()
            self.stand_in.hide_order(order_id, seconds=0)
            with self.before_asking_for({order_id: lambda: self.change_next_row(order, **report)}):
                self.assertFalse(await self.read())
            self.stand_in.hide_order(order_id)
            self.assertIn(order_id, self.connector._shown_orders)
            self.assertEqual((UNKNOWN, before), (order.exchange_order_id, self.saved_orders()))
        await self.passes_at(found, 300, 450, 600, *AN_HOUR)
        for order in orders:
            self.assert_open(order)
        self.assertEqual({}, self.connector._misses)

        await self.restart()
        self.sent_at, order_ids = self.clock, [order.client_order_id for order in orders]
        self.assertEqual({found_id, *order_ids}, set(self.connector.in_flight_orders))
        orders = [self.connector.in_flight_orders[order_id] for order_id in order_ids]
        for seconds in (10, 300, 450, 599.5):
            await self.passes_at(orders[0], seconds)
            for order in orders:
                self.assert_open(order)
        for order in orders:
            await self.assert_ends_at(order, 600)
        self.assertCountEqual(order_ids, self.failed_orders())
        self.assertEqual({found_id}, set(self.connector.in_flight_orders))
        self.assert_only_these_were_sent(found_id, *order_ids)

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
