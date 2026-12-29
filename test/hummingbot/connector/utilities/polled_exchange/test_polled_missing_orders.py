"""An order that the exchange says it does not have: what counts, what starts the count over, and which orders end."""

import asyncio
import math
import time
from dataclasses import replace
from decimal import Decimal
from test.hummingbot.connector.utilities.polled_exchange.plain_polled_exchange import (
    HeldCancels,
    PlainExchangeThatCannotSayNotFound,
    ReadingTestCase,
    trade_id_of,
    with_fingerprint,
)
from test.hummingbot.connector.utilities.polled_exchange.polled_stand_in import PlainDialect
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from hummingbot.connector.utilities.polled_exchange import polled_constants as CONSTANTS, polled_exchange_base
from hummingbot.connector.utilities.polled_exchange.polled_errors import PolledAuthError, PolledRefusalError
from hummingbot.connector.utilities.polled_exchange.polled_exchange_base import PolledOrderTracker
from hummingbot.core.data_type.in_flight_order import OrderState

UNKNOWN = CONSTANTS.UNKNOWN_EXCHANGE_ORDER_ID
ORDER_PATH, PLACE_PATH, CANCEL_PATH = PlainDialect.ORDER_PATH, PlainDialect.PLACE_PATH, PlainDialect.CANCEL_PATH


class MissingOrdersTestCase(ReadingTestCase):
    """
    Only a test moves the clock of the connector. So the waits are those of the specification, and nobody waits for them. The
    clock shows whole seconds at first, so that no difference is rounded.
    """

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.clock = float(math.ceil(time.monotonic()))
        self.sent_at = self.clock  # of the order that a test looks at
        self.patch(polled_exchange_base, "time", SimpleNamespace(monotonic=lambda: self.clock))
        self.process_not_found = self.patch(PolledOrderTracker, "process_order_not_found", AsyncMock())

    async def asyncTearDown(self):
        self.process_not_found.assert_not_awaited()
        self.assertEqual({}, self.connector._order_tracker.lost_orders)
        await super().asyncTearDown()

    async def place_without_arriving(self):
        """The stand-in drops the request, and the connector does not know that."""
        self.stand_in.drop_next_request(PLACE_PATH, is_closed=True)
        order = await self.place(amount="0.1")
        self.assertEqual((UNKNOWN, OrderState.OPEN), (order.exchange_order_id, order.current_state))
        self.assertNotIn(order.client_order_id, self.stand_in.orders)
        self.sent_at = self.clock
        return order

    async def place_hidden(self):
        """The exchange has the order, but the connector does not know that, and no read shows it."""
        order = await self.place_with_unknown_outcome(amount="0.1")
        self.stand_in.hide_order(order.client_order_id)
        self.sent_at = self.clock
        return order

    async def place_others(self):
        """One order that has ended and one that is open. The question about the first one has found it."""
        past = await self.place(amount="0.1")
        self.stand_in.end_order(past.client_order_id, PlainDialect.CANCELED)
        self.assertTrue(await self.read())
        self.assertEqual(OrderState.CANCELED, past.current_state)
        return await self.place(amount="0.1")

    def assert_open(self, order, state=OrderState.OPEN):
        """Also not about to end: the tracker reports an end a moment after the pass."""
        self.assertEqual((state, set()), (order.current_state, self.connector._refused_orders))
        self.assertIs(order, self.connector.in_flight_orders.get(order.client_order_id))
        self.assertIn(order.client_order_id, self.connector.tracking_states)

    async def passes_at(self, order, *seconds, state=OrderState.OPEN):
        """One pass at each of these times after the sending. The order stays open each time."""
        for each in seconds:
            self.clock = self.sent_at + each
            self.assertTrue(await self.read())
            self.assert_open(order, state)

    async def assert_ends_at(self, order, seconds):
        """By the pass at this time after the sending, with one error line. Gives that line."""
        self.clock = self.sent_at + seconds
        with self.assertLogs(self.connector.logger(), level="ERROR") as logs:
            self.assertTrue(await self.read())
        await self.until(lambda: not order.is_open, seconds=5)
        self.assertEqual(OrderState.FAILED, order.current_state)
        self.assertNotIn(order.client_order_id, self.connector.in_flight_orders)
        [line] = [record.getMessage() for record in logs.records]
        self.assertIn(order.client_order_id, line)
        return line

    async def assert_count_has_started_over(self, order):
        """Two misses before the last pass do not count any more: from now on it takes three new ones, over 300 seconds."""
        first = self.clock - self.sent_at + 10
        await self.passes_at(order, first, first + 150, first + 299.5)
        await self.assert_ends_at(order, first + 300)

    async def assert_never_ends(self, order):
        """
        For an hour the exchange says that it does not have this order. Another one that it has never shown ends meanwhile,
        by the same questions. This one is named, and stays as it is, with its hold. None of these answers ends that, only a
        balance can, see assert_hold_after_a_balance.
        """
        order_id, state = order.client_order_id, order.current_state
        hold = self.connector._holds.get(order_id)
        self.clock += 10
        never_shown = await self.place_without_arriving()
        await self.passes_at(never_shown, 300, 450)
        await self.assert_ends_at(never_shown, 600)
        self.assert_open(order, state)
        reads = self.reads_of(order_id)
        with self.assertLogs(self.connector.logger(), level="WARNING") as logs:
            await self.passes_at(order, *range(750, 3601, 150), state=state)
        self.assertEqual(reads + 20, self.reads_of(order_id))
        self.assertIn(f"does not show order {order_id}", "\n".join(logs.output))
        self.assertEqual(hold, self.connector._holds.get(order_id))
        self.assertNotIn(order_id, [failure.order_id for failure in self.failed.event_log])
        self.assertEqual(1, len(self.sent_orders(order_id)))
        await self.assert_hold_after_a_balance(order)
        self.assert_open(order, state)

    async def assert_hold_after_a_balance(self, order):
        """
        If the exchange order id is known, a balance that is asked for now has the order already. So the hold ends here,
        although the order goes on. Any other order keeps its hold: it stays saved and is taken off the available balance,
        whatever else the exchange has said about the order.
        """
        order_id = order.client_order_id
        hold = ("USD", Decimal("10.1")) if order.exchange_order_id == UNKNOWN else None
        await self.connector._update_balances()
        self.assertEqual(hold, self.connector._holds.get(order_id))
        saved = self.saved_orders()[order_id].get("polled_hold")
        self.assertEqual(hold, None if saved is None else (saved[0], Decimal(saved[1])))
        held = sum(amount for _, amount in self.connector._holds.values())
        self.assertEqual(Decimal(900) - held, self.connector.get_available_balance("USD"))

    def assert_only_asked_for(self, orders, since):
        """After so many requests there was one question about each of these orders, by its client order id, and no other."""
        self.assertCountEqual(
            [("GET", ORDER_PATH, f"client_order_id={order.client_order_id}") for order in orders],
            [(request.method, request.path, request.query) for request in self.stand_in.requests[since:]])

    def before_asking_for(self, order, set_up):
        """For a with block. This is done right before each question about the order, and not for another one."""
        request = self.connector._request_order_snapshot

        async def ask(asked_for):
            if asked_for is order:
                set_up()
            return await request(asked_for)

        return patch.object(self.connector, "_request_order_snapshot", ask)

    async def break_off_a_pass(self, at):
        """The pass waits for the answer about this order until its task is cancelled. Nothing that it has read is used."""
        request, waiting = self.connector._request_order_snapshot, []

        async def never_answer(asked_for):
            if asked_for is at:
                waiting.append(asked_for)
                await asyncio.Event().wait()
            return await request(asked_for)

        with patch.object(self.connector, "_request_order_snapshot", never_answer):
            passing = asyncio.ensure_future(self.connector._update_order_status())
            await self.until(lambda: waiting)
            passing.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await passing


class TestTheEndOfAMissingOrder(MissingOrdersTestCase):
    async def test_a_dropped_order_ends_after_three_clear_answers_and_not_before_both_waits_have_passed(self):
        self.assertEqual(
            (3, 300.0, 150.0), (CONSTANTS.MISSING_ORDER_MIN_MISSES, CONSTANTS.MISSING_ORDER_MIN_SECONDS,
                                CONSTANTS.MISSING_ORDER_CHECK_INTERVAL))
        order = await self.place_without_arriving()
        order_id = order.client_order_id
        other = await self.place_others()
        for seconds, misses in ((10, 0), (299.5, 0), (300, 1), (310, 1), (449.5, 1), (450, 2), (599.5, 2)):
            with self.subTest(seconds=seconds):
                requests = len(self.stand_in.requests)
                await self.passes_at(order, seconds)
                self.assertEqual(misses, len(self.connector._misses.get(order_id, [])))
                self.assert_only_asked_for([order, other], since=requests)
        self.assertIn(order_id, self.connector._holds)
        requests = len(self.stand_in.requests)
        line = await self.assert_ends_at(order, 600)
        self.assert_only_asked_for([order, other], since=requests)  # nothing else confirms the end
        self.assertIn("The exchange does not know the order. It has said so 3 times in a row, over 300 seconds", line)
        [failure] = self.failed.event_log
        self.assertEqual((order_id, "PolledOrderMissingError"), (failure.order_id, failure.error_type))
        self.assertIn("The exchange does not know the order", failure.error_message)
        self.assertEqual(1, len(self.sent_orders(order_id)))
        # The end is saved, and the next balance ends the hold.
        self.assertNotIn(order_id, self.saved_orders())
        await self.connector._update_balances()
        self.assertNotIn(order_id, self.connector._holds)
        await self.restart()
        self.assertNotIn(order_id, self.connector.in_flight_orders)

    async def test_neither_many_misses_in_a_short_time_nor_two_over_a_long_time_are_enough(self):
        self.patch(CONSTANTS, "MISSING_ORDER_CHECK_INTERVAL", 50.0)
        many = await self.place_without_arriving()
        await self.place_others()
        await self.passes_at(many, 300, 350, 400, 450, 500, 550, 599.5)
        await self.assert_ends_at(many, 600)
        two = await self.place_without_arriving()
        await self.passes_at(two, 300, 1300)
        await self.assert_ends_at(two, 1350)

    async def test_the_first_wait_counts_from_the_sending(self):
        """The order waits for the rate limit before that, and its error comes long after that. Neither of them counts."""
        await self.place_others()
        waiting, may_go_on = self.hold_the_rate_limit()
        send_order = self.connector._send_order

        async def send_and_wait(order):
            try:
                return await send_order(order)
            except Exception:
                self.clock += 200
                raise

        self.patch(self.connector, "_send_order", send_and_wait)
        self.stand_in.drop_next_request(PLACE_PATH, is_closed=True)
        order_id = self.start_order(amount="0.1")
        await self.until(lambda: waiting)
        self.clock += 1000
        self.sent_at = self.clock
        may_go_on.set()
        order = await self.outcome_of(order_id)
        self.assertEqual((UNKNOWN, self.sent_at + 200), (order.exchange_order_id, self.clock))
        for seconds, misses in ((200, 0), (299.5, 0), (300, 1), (449.5, 1), (450, 2), (599.5, 2)):
            with self.subTest(seconds=seconds):
                await self.passes_at(order, seconds)
                self.assertEqual(misses, len(self.connector._misses.get(order_id, [])))
        await self.assert_ends_at(order, 600)

    async def test_nothing_counts_while_the_placing_is_under_way_however_long_that_takes(self):
        await self.place_others()
        send_order, may_arrive = self.connector._send_order, asyncio.Event()

        async def send(order):
            try:
                return await send_order(order)
            except Exception:
                self.answered.append(order.client_order_id)
                await may_arrive.wait()
                raise

        self.patch(self.connector, "_send_order", send)
        self.stand_in.drop_next_request(PLACE_PATH, is_closed=True)
        self.sent_at = self.clock
        order_id = self.start_order(amount="0.1")
        await self.until(lambda: self.answered)
        for _ in range(4):
            self.clock += 250
            self.assertTrue(await self.read())
        self.assertEqual((0, {}), (self.reads_of(order_id), self.connector._misses))
        may_arrive.set()
        order = await self.outcome_of(order_id)
        await self.passes_at(order, 1000, 1150, 1299.5)
        await self.assert_ends_at(order, 1300)

    async def test_an_answer_that_takes_long_makes_no_wait_shorter(self):
        """Each question has to be asked late enough. A miss counts from its answer, which takes 18 seconds here at first."""
        order = await self.place_without_arriving()
        await self.place_others()
        request = self.connector._request_order_snapshot

        async def answer_slowly(asked_for):
            snapshot = await request(asked_for)
            self.clock += 18 if asked_for is order else 0
            return snapshot

        with patch.object(self.connector, "_request_order_snapshot", answer_slowly):
            await self.passes_at(order, 299.5)  # the answer comes after 317.5 seconds, but it was asked for too early
            self.assertEqual({}, self.connector._misses)
            await self.passes_at(order, 320)  # and this one after 338
        await self.passes_at(order, 470, 487.5, 488, 620, 637.5)
        await self.assert_ends_at(order, 638)

    async def test_each_missing_order_has_its_own_count(self):
        first = await self.place_without_arriving()
        await self.place_others()
        first_sent_at = self.sent_at
        self.clock += 200
        second = await self.place_without_arriving()
        second_sent_at, self.sent_at = self.sent_at, first_sent_at
        await self.passes_at(first, 300, 450, 500)
        await self.assert_ends_at(first, 600)
        self.sent_at = second_sent_at
        await self.passes_at(second, 400, 450, 599.5)  # its first miss was 300 seconds after its own sending
        self.assertEqual([first.client_order_id], [failure.order_id for failure in self.failed.event_log])
        await self.assert_ends_at(second, 600)

    async def test_whoever_asks_the_answer_counts_but_only_a_pass_ends_the_order(self):
        await self.place_others()
        for is_cancel in (False, True):
            with self.subTest(is_cancel=is_cancel):
                order = await self.place_without_arriving()
                for seconds in (300, 450, 600, 750):
                    self.clock = self.sent_at + seconds
                    if is_cancel:
                        self.assertIs(False, await self.connector._place_cancel(order.client_order_id, order))
                    else:
                        self.assertEqual(OrderState.OPEN, (await self.connector._request_order_status(order)).new_state)
                    await asyncio.sleep(0.01)
                    self.assert_open(order)
                await self.assert_ends_at(order, 760)

    async def test_an_end_that_could_not_be_saved_is_saved_by_the_next_pass(self):
        order = await self.place_without_arriving()
        await self.place_others()
        await self.passes_at(order, 300, 450)
        with self.without_saves():
            await self.assert_ends_at(order, 600)
            self.assertIn(order.client_order_id, self.saved_orders())
        self.assertTrue(await self.read())
        self.assertNotIn(order.client_order_id, self.saved_orders())


class TestWhatStartsTheCountOver(MissingOrdersTestCase):
    async def test_a_read_that_fails_and_an_answer_that_cannot_be_read(self):
        """When the third miss is due, and also soon after the second one, when no answer would have been a miss."""
        def close_the_connection():
            for _ in range(2):  # aiohttp itself asks a second time
                self.stand_in.drop_next_request(ORDER_PATH, is_closed=True)

        await self.place_others()
        refuse = self.stand_in.refuse_next
        for name, set_up in (
                ("an error of the server", lambda: refuse(ORDER_PATH, 500, "INTERNAL")),
                ("one with the code for not found", lambda: refuse(ORDER_PATH, 500, PlainDialect.NOT_FOUND[1])),
                ("too many requests", lambda: refuse(ORDER_PATH, 429, "TOO_MANY")),
                ("the key is refused", lambda: refuse(ORDER_PATH, *PlainDialect.BAD_SIGNATURE)),
                ("another HTTP 404", lambda: refuse(ORDER_PATH, 404, "SOMETHING_ELSE")),
                ("half of the answer that it does not have the order", lambda: self.stand_in.cut_next_answer(ORDER_PATH)),
                ("a good status, but no report", lambda: refuse(ORDER_PATH, 200, "OK")),
                ("a good status, but half an answer", lambda: refuse(ORDER_PATH, 200, "OK", is_cut=True)),
                ("no connection", close_the_connection)):
            for seconds in (460, 600):
                with self.subTest(name, seconds=seconds):
                    order = await self.place_without_arriving()
                    await self.passes_at(order, 300, 450)
                    self.clock = self.sent_at + seconds
                    with (self.before_asking_for(order, set_up),
                          self.assertLogs(self.connector.logger(), level="WARNING") as logs):
                        self.assertFalse(await self.read())
                    self.assertIn(f"Order {order.client_order_id} could not be read", "\n".join(logs.output))
                    self.assert_open(order)
                    await self.assert_count_has_started_over(order)
                    # So a refusal of the key does not keep the next order from leaving.
                    await self.connector._update_balances()

    async def test_a_report_that_names_another_order(self):
        """
        It shows that one, and nothing of the order that was asked for. So that one can still end, and its hold too. The other
        order is an open one, one that has ended, or one of somebody else, which the connector does not know.
        """
        await self.place_others()
        still_open, ended = await self.place(amount="0.1"), await self.place(amount="0.1")
        self.stand_in.end_order(ended.client_order_id, PlainDialect.CANCELED)
        self.assertTrue(await self.read())
        self.assertEqual((OrderState.OPEN, OrderState.CANCELED), (still_open.current_state, ended.current_state))
        foreign = self.stand_in.place_order("of-somebody-else", self.PAIR, "buy", "limit", "100", "0.1")
        self.assertNotIn(foreign.client_order_id, self.connector._order_tracker.all_orders)
        request = self.connector._request_order_snapshot
        for name, named, changes in (
                ("open", still_open, {}), ("open", still_open, {"client_order_id": None}),
                ("open", still_open, {"client_order_id": " "}),
                ("ended", ended, {}), ("ended", ended, {"client_order_id": None}),
                ("ended", ended, {"client_order_id": " "}),
                ("of somebody else", foreign, {}), ("of somebody else", foreign, {"exchange_order_id": None})):
            with self.subTest(name, **changes):
                order = await self.place_without_arriving()
                await self.passes_at(order, 300, 450)
                self.clock = self.sent_at + 460

                async def answer_about_the_named_one(asked_for):
                    if asked_for is order:
                        return replace(await request(named), **changes)
                    return await request(asked_for)

                with patch.object(self.connector, "_request_order_snapshot", answer_about_the_named_one):
                    self.assertFalse(await self.read())
                self.assert_open(order)
                self.assertIn(order.client_order_id, self.connector._holds)
                await self.assert_count_has_started_over(order)
                await self.connector._update_balances()
                self.assertNotIn(order.client_order_id, self.connector._holds)
        self.assert_open(still_open)

    async def test_a_pass_that_is_broken_off_while_it_asks_for_the_order(self):
        await self.place_others()
        order = await self.place_without_arriving()
        await self.passes_at(order, 300, 450)
        self.clock = self.sent_at + 600
        await self.break_off_a_pass(at=order)
        self.assert_open(order)
        await self.assert_count_has_started_over(order)

    async def test_not_a_pass_that_is_broken_off_after_the_order_was_answered(self):
        """That was the third clear answer. The pass did not come to the end of the order any more, so the next one does."""
        await self.place_others()
        order = await self.place_without_arriving()
        last = await self.place(amount="0.1")
        await self.passes_at(order, 300, 450)
        self.clock = self.sent_at + 600
        await self.break_off_a_pass(at=last)
        self.assert_open(order)
        await self.assert_ends_at(order, 610)

    async def test_a_restart(self):
        order_id = (await self.place_without_arriving()).client_order_id
        await self.place_others()
        await self.passes_at(self.connector.in_flight_orders[order_id], 300, 450)
        await self.restart()
        order, self.sent_at = self.connector.in_flight_orders[order_id], self.clock
        await self.passes_at(order, 10, 150, 299.5, 300, 450, 599.5)
        await self.assert_ends_at(order, 600)
        self.assertEqual(1, len(self.sent_orders(order_id)))


class TestAnOrderThatWasShown(MissingOrdersTestCase):
    """The exchange had it. So it does not end because the exchange says later that it does not have it."""

    async def test_one_that_was_acknowledged_with_an_exchange_order_id(self):
        await self.place_others()
        order = await self.place(amount="0.1")
        order_id = order.client_order_id
        self.assertEqual(self.stand_in.orders[order_id].exchange_order_id, order.exchange_order_id)
        self.assertIn(order_id, self.connector._holds)
        self.stand_in.hide_order(order_id)
        await self.assert_never_ends(order)
        self.stand_in.fill(order_id, "0.1", "100", fee="0.01")
        self.stand_in.hide_order(order_id, seconds=0)
        self.assertTrue(await self.read())
        self.assertEqual(
            (OrderState.FILLED, [trade_id_of(order_id, Decimal("0.1"))]), (order.current_state, list(order.order_fills)))

    async def test_one_about_which_there_was_one_report_whether_it_could_be_used_or_not(self):
        """
        The two misses before the report do not count any more, and there are no new ones. In the last two cases the report
        names no order at all, so it can only be about the one that was asked for.
        """
        await self.place_others()
        change = self.stand_in.change_next_answer
        for changes, is_usable in (
                ({}, True), ({"state": "a new word"}, False), ({"state": ["open"]}, False), ({"side": {"buy": 1}}, False),
                ({"pair": self.OTHER_PAIR}, False), ({"filled_amount": True}, False),
                ({"filled_amount": "no number"}, False), ({"filled_value": "no number"}, False),
                ({"client_order_id": None, "order_id": None}, False), ({"client_order_id": [], "order_id": []}, False)):
            with self.subTest(**changes):
                order = await self.place_hidden()
                order_id = order.client_order_id
                await self.passes_at(order, 300, 450)
                self.assertEqual([order_id], list(self.connector._misses))
                self.clock = self.sent_at + 460
                self.stand_in.hide_order(order_id, seconds=0)
                with self.before_asking_for(order, lambda: change(ORDER_PATH, **changes)):
                    self.assertEqual(is_usable, await self.read())
                self.stand_in.hide_order(order_id)
                self.assertEqual({}, self.connector._misses)
                self.assertEqual(is_usable, order.exchange_order_id != UNKNOWN)
                self.assertIn(order_id, self.connector._holds)
                await self.assert_never_ends(order)

    async def test_one_whose_only_report_has_nothing_but_one_of_its_ids(self):
        await self.place_others()
        whole_row = self.stand_in.dialect._order_row
        for name in ("client_order_id", "order_id"):
            with self.subTest(name):
                order = await self.place_hidden()
                order_id = order.client_order_id
                await self.passes_at(order, 300, 450)
                self.clock = self.sent_at + 460
                self.stand_in.hide_order(order_id, seconds=0)
                with patch.object(self.stand_in.dialect, "_order_row", lambda shown: {name: whole_row(shown)[name]}):
                    self.assertFalse(await self.read())
                self.stand_in.hide_order(order_id)
                self.assertEqual(({}, UNKNOWN), (self.connector._misses, order.exchange_order_id))
                await self.assert_never_ends(order)

    async def test_one_whose_only_report_has_a_client_order_id_that_is_the_id_of_no_order(self):
        """
        It is blank, or the text for an unknown id, or has a blank at one of its ends. That names no other order. The report
        has the right exchange order id too, but the connector does not know that one yet.
        """
        await self.place_others()
        change = self.stand_in.change_next_answer
        for text in (" ", "\t\n", "\u00a0", UNKNOWN, " {}", "{}\n"):
            with self.subTest(repr(text)):
                order = await self.place_hidden()
                order_id = order.client_order_id
                await self.passes_at(order, 300, 450)
                self.clock = self.sent_at + 460
                self.stand_in.hide_order(order_id, seconds=0)
                with self.before_asking_for(order, lambda: change(ORDER_PATH, client_order_id=text.format(order_id))):
                    self.assertFalse(await self.read())
                self.stand_in.hide_order(order_id)
                self.assertEqual(({}, UNKNOWN), (self.connector._misses, order.exchange_order_id))
                await self.assert_never_ends(order)

    async def test_one_that_somebody_else_has_asked_for(self):
        await self.place_others()
        order = await self.place_hidden()
        await self.passes_at(order, 300, 450)
        self.clock = self.sent_at + 460
        self.stand_in.hide_order(order.client_order_id, seconds=0)
        self.assertEqual(OrderState.OPEN, (await self.connector._request_order_status(order)).new_state)
        self.stand_in.hide_order(order.client_order_id)
        await self.assert_never_ends(order)

    async def test_one_that_is_named_only_in_the_pass_that_would_have_ended_it(self):
        """
        By a report that cannot be used, the answer to the question about another order. Or by an update of the tracker that
        brings its exchange order id. Both come after its own third miss.
        """
        await self.place_others()
        for name in ("answer", "update"):
            with self.subTest(name):
                order = await self.place_hidden()
                order_id = order.client_order_id
                exchange_order_id = self.stand_in.orders[order_id].exchange_order_id
                last, misses = await self.place(amount="0.1"), []
                await self.passes_at(order, 300, 450)
                self.clock = self.sent_at + 600

                def name_it():
                    misses.append(len(self.connector._misses[order_id]))
                    if name == "answer":
                        self.stand_in.change_next_answer(ORDER_PATH, client_order_id=order_id)
                    else:
                        asyncio.ensure_future(self.update(order_id, OrderState.OPEN, exchange_order_id))

                with self.before_asking_for(last, name_it):
                    self.assertEqual(name == "update", await self.read())
                self.assertEqual([3], misses)
                self.assert_open(order)
                self.assertEqual(name == "update", order.exchange_order_id == exchange_order_id)
                await self.assert_never_ends(order)

    async def test_the_row_of_a_list_counts_only_by_what_is_entered_from_it(self):
        """
        An order that only a list shows is no sighting. So a row that cannot be used neither starts the count over nor keeps
        the order: the next clear answer to the question about the order is its third one. A row that is used brings the
        exchange order id, and such an order never ends as a missing one.
        """
        await self.place_others()
        for changes, is_usable in (({"state": "a new word"}, False), ({}, True)):
            with self.subTest(**changes):
                order = await self.place_hidden()
                shown = self.stand_in.orders[order.client_order_id]
                await self.passes_at(order, 300, 450)
                self.clock = self.sent_at + 600
                snapshot = self.connector._snapshot_of({**self.stand_in.dialect._order_row(shown), **changes})
                with patch.object(self.connector, "_request_changed_snapshots", AsyncMock(return_value=[snapshot])):
                    self.assertEqual(is_usable, await self.read())
                self.assert_open(order)
                self.assertEqual(shown.exchange_order_id if is_usable else UNKNOWN, order.exchange_order_id)
                if is_usable:
                    await self.assert_never_ends(order)
                else:
                    await self.assert_ends_at(order, 610)

    async def test_after_a_restart_each_sign_that_was_saved_with_the_order_is_enough(self):
        """Each time the order comes back with one of the signs only. Without any of them it ends."""
        order_id = (await self.place(amount="0.1")).client_order_id
        self.stand_in.fill(order_id, "0.05", "100", fee="0.01")
        self.assertTrue(await self.read())
        self.stand_in.hide_order(order_id)
        saved = self.saved_orders()[order_id]
        without = {"exchange_order_id": UNKNOWN, "executed_amount_base": "0", "executed_amount_quote": "0",
                   "order_fills": {}, "polled_report": ["0", "0", {}]}

        async def come_back_with(**signs):
            await self.restart_with({order_id: with_fingerprint({**saved, **without, **signs})})
            self.assertEqual({}, self.connector._damaged_orders)
            self.sent_at = self.clock
            await self.place_others()
            return self.connector.in_flight_orders[order_id]

        for sign in ("exchange_order_id", "executed_amount_base", "order_fills", "polled_report"):
            with self.subTest(sign):
                self.assertNotEqual(without[sign], saved[sign])
                await self.assert_never_ends(await come_back_with(**{sign: saved[sign]}))
        for report in (["0.05", "0", {}], ["0", "5", {}], ["0", "0", {"USD": "0.01"}], ["0", "0", {"USD": "-0.01"}]):
            with self.subTest(report=report):  # each part of the kept report on its own
                await self.assert_never_ends(await come_back_with(polled_report=report))
        order = await come_back_with()
        await self.passes_at(order, 300, 450, 599.5, state=order.current_state)
        await self.assert_ends_at(order, 600)

    async def test_one_with_a_fill_goes_on_when_the_exchange_shows_it_again(self):
        await self.place_others()
        order = await self.place(amount="0.1")
        order_id = order.client_order_id
        self.stand_in.fill(order_id, "0.05", "100", fee="0.01")
        self.assertTrue(await self.read())
        self.stand_in.hide_order(order_id)
        self.assertEqual(OrderState.PARTIALLY_FILLED, order.current_state)
        await self.assert_never_ends(order)
        self.stand_in.fill(order_id, "0.05", "100", fee="0.01")
        self.stand_in.hide_order(order_id, seconds=0)
        self.assertTrue(await self.read())
        self.assertEqual(
            (OrderState.FILLED, [trade_id_of(order_id, Decimal(filled)) for filled in ("0.05", "0.1")]),
            (order.current_state, list(order.order_fills)))

    async def test_one_that_a_pass_has_read_before_it_was_broken_off(self):
        """Nothing of the report is used. But there was one, so the order stays open until the exchange shows it again."""
        await self.place_others()
        for filled, state in ((None, OrderState.OPEN), ("0.05", OrderState.PARTIALLY_FILLED)):
            with self.subTest(filled=filled):
                order = await self.place_hidden()
                order_id = order.client_order_id
                last = await self.place(amount="0.1")
                await self.passes_at(order, 300, 450)
                self.clock = self.sent_at + 460
                if filled is not None:
                    self.stand_in.fill(order_id, filled, "100", fee="0.01")
                self.stand_in.hide_order(order_id, seconds=0)
                reads = self.reads_of(order_id)
                await self.break_off_a_pass(at=last)
                self.assertEqual(reads + 1, self.reads_of(order_id))
                self.stand_in.hide_order(order_id)
                self.assertEqual((UNKNOWN, {}), (order.exchange_order_id, order.order_fills))
                await self.assert_never_ends(order)
                self.assertEqual({}, order.order_fills)
                self.stand_in.hide_order(order_id, seconds=0)
                self.assertTrue(await self.read())
                fills = [] if filled is None else [trade_id_of(order_id, Decimal(filled))]
                self.assertEqual((state, fills), (order.current_state, list(order.order_fills)))


class TestACancelThatIsUnderWay(HeldCancels, MissingOrdersTestCase):
    """
    Its answer can still show the order. So until it is over no answer of not found counts for this order, and the order does
    not end by the ones that have counted before.
    """

    def cancels_under_way(self):
        return dict(self.connector._cancels_under_way)

    async def place_hidden_with_a_fill(self):
        order = await self.place_hidden()
        self.stand_in.fill(order.client_order_id, "0.05", "100", fee="0.01")
        return order

    async def assert_goes_on_to_its_real_end(self, order):
        """The answer to a cancel has shown it. If it had ended as a missing order, its fill would be lost."""
        order_id = order.client_order_id
        self.assertEqual(({}, {}), (self.cancels_under_way(), self.connector._misses))
        await self.assert_never_ends(order)
        self.stand_in.hide_order(order_id, seconds=0)
        self.assertTrue(await self.read())
        self.assertEqual(
            (OrderState.CANCELED, [trade_id_of(order_id, Decimal("0.05"))]), (order.current_state, list(order.order_fills)))

    async def test_the_third_answer_does_not_count_while_a_cancel_waits(self):
        await self.place_others()
        order = await self.place_hidden_with_a_fill()
        await self.passes_at(order, 300, 450)
        order_id, answers = order.client_order_id, self.hold_back_the_answers_to_cancels()
        cancelling, reads = await self.begin_to_cancel(order), self.reads_of(order_id)
        await self.passes_at(order, 600, 750)
        self.assertEqual(reads + 2, self.reads_of(order_id))  # each pass has asked for it, and was told not found
        self.assertEqual((False, 2), (cancelling.done(), len(self.connector._misses[order_id])))
        answers[0].set()
        self.assertIsNone(await cancelling)
        await self.assert_goes_on_to_its_real_end(order)

    async def test_nor_while_a_cancel_has_not_even_left(self):
        """
        It waits for the rate limit, and the exchange carries it out as soon as it has come. The cancels of cancel_all do not
        go through _place_cancel as a single one does.
        """
        other = await self.place_others()
        self.report(other.client_order_id, PlainDialect.CANCELED)  # so cancel_all finds only the order of this test
        for name, cancel in (
                ("a single one", lambda order_id: self.connector._execute_cancel(self.PAIR, order_id)),
                ("one of cancel_all", lambda _: self.connector.cancel_all(20))):
            with self.subTest(name):
                order = await self.place_hidden_with_a_fill()
                order_id = order.client_order_id
                await self.passes_at(order, 300, 450)
                waiting, may_go_on = self.hold_the_rate_limit(CANCEL_PATH)
                sent, reads = len(self.stand_in.requests_for(CANCEL_PATH)), self.reads_of(order_id)
                cancelling = asyncio.ensure_future(cancel(order_id))
                await self.until(lambda: waiting)
                await self.passes_at(order, 600, 750)
                self.assertEqual((False, 1), (cancelling.done(), len(waiting)))
                self.assertEqual(
                    (sent, reads + 2), (len(self.stand_in.requests_for(CANCEL_PATH)), self.reads_of(order_id)))
                self.assertEqual(2, len(self.connector._misses[order_id]))
                may_go_on.set()
                await cancelling
                self.assertEqual(PlainDialect.CANCELED, self.stand_in.orders[order_id].state)
                await self.assert_goes_on_to_its_real_end(order)

    async def test_a_report_about_the_order_is_used_at_once_although_a_cancel_waits(self):
        """Only the answers of not found do not count meanwhile. A fill and an end do not wait for the answer to the cancel."""
        order = await self.place_hidden_with_a_fill()
        order_id, answers = order.client_order_id, self.hold_back_the_answers_to_cancels()
        cancelling = await self.begin_to_cancel(order)
        await self.until(lambda: self.stand_in.orders[order_id].state == PlainDialect.CANCELED)
        self.stand_in.hide_order(order_id, seconds=0)
        self.assertTrue(await self.read())
        self.assertEqual((False, OrderState.CANCELED), (cancelling.done(), order.current_state))
        self.assertEqual([trade_id_of(order_id, Decimal("0.05"))], list(order.order_fills))
        answers[0].set()
        self.assertEqual(order_id, await cancelling)
        self.assertEqual({}, self.cancels_under_way())

    async def test_nor_does_the_order_end_by_a_third_answer_that_came_before_the_cancel_began(self):
        """The answer has counted, and the pass still asks for another order when the cancel begins."""
        await self.place_others()
        order = await self.place_hidden_with_a_fill()
        order_id, last = order.client_order_id, await self.place(amount="0.1")
        await self.passes_at(order, 300, 450)
        answers, cancels = self.hold_back_the_answers_to_cancels(), []

        def begin_to_cancel():
            self.assertEqual(3, len(self.connector._misses[order_id]))
            cancels.append(asyncio.ensure_future(self.connector._execute_cancel(self.PAIR, order_id)))

        self.clock = self.sent_at + 600
        with self.before_asking_for(last, begin_to_cancel):
            self.assertTrue(await self.read())
        self.assert_open(order)
        await self.until(lambda: self.stand_in.orders[order_id].state == PlainDialect.CANCELED)
        answers[0].set()
        self.assertIsNone(await cancels[0])
        await self.assert_goes_on_to_its_real_end(order)

    async def test_the_end_of_one_cancel_is_not_the_end_of_another_one_for_the_same_order(self):
        """The first one has worked, but its answer comes late. The second one is over before that, and shows nothing."""
        await self.place_others()
        answers = self.hold_back_the_answers_to_cancels()
        for name, set_up in (
                ("nothing is left to cancel", lambda: None),
                ("an error", lambda: self.stand_in.refuse_next(CANCEL_PATH, 500, "INTERNAL"))):
            with self.subTest(name):
                order = await self.place_hidden_with_a_fill()
                order_id = order.client_order_id
                await self.passes_at(order, 300, 450)
                first = await self.begin_to_cancel(order)
                set_up()
                second = await self.begin_to_cancel(order)
                self.assertEqual({order_id: 2}, self.cancels_under_way())
                self.clock = self.sent_at + 600
                answers[-1].set()
                self.assertIsNone(await second)
                self.assertEqual({order_id: 1}, self.cancels_under_way())
                await self.passes_at(order, 610)
                self.assertEqual((False, 2), (first.done(), len(self.connector._misses[order_id])))
                answers[-2].set()
                self.assertIsNone(await first)
                await self.assert_goes_on_to_its_real_end(order)

    async def test_a_cancel_that_fails_or_does_not_show_the_order_only_puts_off_its_end(self):
        """What had counted stays, and the next answer counts again. Otherwise an order that never arrived could stay for ever."""
        await self.place_others()
        answers, refuse = self.hold_back_the_answers_to_cancels(), self.stand_in.refuse_next
        for name, set_up in (
                ("nothing to cancel", lambda: None),
                ("an error", lambda: refuse(CANCEL_PATH, 500, "INTERNAL")),
                ("no answer", lambda: self.stand_in.drop_next_request(CANCEL_PATH, is_closed=True)),
                ("a good status, but no answer to a cancel", lambda: refuse(CANCEL_PATH, 200, "OK"))):
            with self.subTest(name):
                order = await self.place_without_arriving()
                await self.passes_at(order, 300, 450)
                set_up()
                cancelling = await self.begin_to_cancel(order)
                await self.passes_at(order, 600)
                self.assertEqual(2, len(self.connector._misses[order.client_order_id]))
                answers[-1].set()
                self.assertIsNone(await cancelling)
                self.assertEqual({}, self.cancels_under_way())
                self.assert_open(order)
                await self.assert_ends_at(order, 610)

    async def test_a_cancel_that_is_given_up_is_over_too(self):
        """After its time limit, or because its own task is cancelled. Otherwise the order could never end any more."""
        await self.place_others()
        for time_limit in (0.5, 15.0):
            with self.subTest(time_limit=time_limit):
                order = await self.place_without_arriving()
                await self.passes_at(order, 300, 450)
                self.stand_in.drop_next_request(CANCEL_PATH)
                with patch.object(CONSTANTS, "CANCEL_REQUEST_TIMEOUT", time_limit):
                    cancelling = await self.begin_to_cancel(order)
                    if time_limit < 1:
                        self.assertIsNone(await cancelling)
                    else:
                        self.assertEqual({order.client_order_id: 1}, self.cancels_under_way())
                        cancelling.cancel()
                        with self.assertRaises(asyncio.CancelledError):
                            await cancelling
                self.assertEqual({}, self.cancels_under_way())
                self.assert_open(order)
                await self.assert_ends_at(order, 600)


class TestWhatIsNoMiss(MissingOrdersTestCase):
    async def test_while_the_question_has_found_no_other_order(self):
        """The question itself can be wrong then. As soon as it has found another order, the misses count."""
        order = await self.place_without_arriving()
        await self.passes_at(order, *range(150, 3601, 150))
        await self.place(amount="0.1")
        await self.passes_at(order, 3610)  # it finds the other one
        await self.passes_at(order, 3620, 3770, 3919.5)
        await self.assert_ends_at(order, 3920)

    async def test_an_answer_that_cannot_be_used_does_not_show_that_the_question_finds_orders(self):
        """Also if it repeats the client order id that was asked for."""
        order, other = await self.place_without_arriving(), await self.place(amount="0.1")
        change = self.stand_in.change_next_answer
        for changes in ({"client_order_id": "of-somebody-else"}, {"client_order_id": None, "order_id": None},
                        {"order_id": "E-other"}, {"pair": self.OTHER_PAIR}, {"side": "sell"}, {"state": "a new word"}):
            with self.subTest(**changes), self.before_asking_for(other, lambda: change(ORDER_PATH, **changes)):
                self.clock += 300
                for _ in range(3):
                    self.clock += 150
                    self.assertFalse(await self.read())
                    self.assert_open(order)
                self.assertEqual({}, self.connector._misses)

    async def test_a_report_from_a_list_does_not_show_it_either(self):
        order, other = await self.place_without_arriving(), await self.place(amount="0.1")
        snapshot = self.connector._snapshot_of(
            self.stand_in.dialect._order_row(self.stand_in.orders[other.client_order_id]))
        with patch.object(self.connector, "_request_changed_snapshots", AsyncMock(return_value=[snapshot])):
            await self.passes_at(order, 300, 450, 600, 750)
        self.assertEqual((0, {}), (self.reads_of(other.client_order_id), self.connector._misses))
        await self.passes_at(order, 760)  # now the question finds the other one
        await self.passes_at(order, 770, 920, 1069.5)
        await self.assert_ends_at(order, 1070)

    async def test_an_answer_with_the_exchange_order_id_alone_does_show_it(self):
        """Every answer about the other order lacks the client order id, and is used all the same."""
        order, other = await self.place_without_arriving(), await self.place(amount="0.1")
        change = self.stand_in.change_next_answer
        with self.before_asking_for(other, lambda: change(ORDER_PATH, client_order_id=None)):
            await self.passes_at(order, 10, 300, 450, 599.5)
            await self.assert_ends_at(order, 600)

    async def test_an_error_that_somebody_hands_to_the_inherited_method(self):
        order = await self.place_without_arriving()
        not_found = PolledRefusalError(*PlainDialect.NOT_FOUND, "made up")
        self.assertTrue(self.connector._is_order_not_found_during_status_update_error(not_found))
        for error in (not_found, PolledRefusalError(404, "SOMETHING_ELSE", "made up"), PolledAuthError("made up"),
                      TimeoutError("a secret"), IOError("a secret")):
            with self.subTest(repr(error)):
                self.assertEqual(
                    error is not_found, self.connector._is_order_not_found_during_status_update_error(error))
                for _ in range(self.connector._order_tracker.lost_order_count_limit + 2):
                    with self.assertLogs(self.connector.logger(), level="WARNING") as logs:
                        await self.connector._handle_update_error_for_active_order(order, error)
                    [line] = [record.getMessage() for record in logs.records]
                    self.assertIn(order.client_order_id, line)
                    self.assertNotIn("a secret", line)
                    self.assert_open(order)

    async def test_an_order_that_leaves_the_tracker_while_it_is_asked_for_leaves_nothing_behind(self):
        await self.place_others()
        order = await self.place_without_arriving()
        order_id = order.client_order_id
        await self.passes_at(order, 300)
        self.assertEqual([order_id], list(self.connector._misses))
        self.clock, reads = self.sent_at + 450, self.reads_of(order_id)
        with self.before_asking_for(order, lambda: self.connector.stop_tracking_order(order_id)):
            self.assertTrue(await self.read())
        self.assertEqual(reads + 1, self.reads_of(order_id))
        self.assertEqual(({}, []), (self.connector._misses, self.failed.event_log))
        self.assertNotIn(order_id, self.connector._sent_at)


class TestAnExchangeThatCannotSayNotFound(MissingOrdersTestCase):
    CONNECTOR = PlainExchangeThatCannotSayNotFound

    async def test_an_order_that_is_hidden_for_an_hour_is_still_tracked_with_its_hold(self):
        """It is named once per interval of 300 seconds. The other order never arrived, and that makes no difference."""
        self.assertFalse(self.connector.RECOGNIZES_NOT_FOUND_ORDERS)
        hidden = await self.place_hidden()
        never_arrived = await self.place_without_arriving()
        await self.place_others()
        orders = {order.client_order_id: order for order in (hidden, never_arrived)}
        with self.assertLogs(self.connector.logger(), level="WARNING") as logs:
            await self.passes_at(hidden, *range(150, 3601, 150))
        lines = [record.getMessage() for record in logs.records]
        self.assertEqual(24, len(lines))
        await self.connector._update_balances()
        self.assertEqual(set(orders), set(self.connector._holds))
        for order_id, order in orders.items():
            self.assertEqual(12, len([line for line in lines if f"does not show order {order_id}" in line]))
            self.assert_open(order)
            self.assertIn(order_id, self.saved_orders())
            self.assertEqual(1, len(self.sent_orders(order_id)))
        self.assertEqual([], self.failed.event_log)
        self.stand_in.hide_order(hidden.client_order_id, seconds=0)
        self.assertTrue(await self.read())
        self.assertEqual(self.stand_in.orders[hidden.client_order_id].exchange_order_id, hidden.exchange_order_id)
