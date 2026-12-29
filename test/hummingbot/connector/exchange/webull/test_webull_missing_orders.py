"""When the connector for Webull gives up an order that Webull does not have, and what it says about all open orders. Both are
separate: no list decides whether an order is missing. It talks to the stand-in exchange."""

import asyncio
import time
from decimal import Decimal
from test.hummingbot.connector.exchange.webull.test_webull_orders import CANCELLED, CREATED, FAILURE, FILL, PLACE
from test.hummingbot.connector.exchange.webull.test_webull_rules_and_balances import ORDER
from test.hummingbot.connector.exchange.webull.test_webull_unknown_outcome import (
    UNKNOWN,
    MissingOrderTestCase,
    UnknownOutcomeTestCase,
)
from test.hummingbot.connector.exchange.webull.webull_dialect import WebullDialect
from test.hummingbot.connector.utilities.polled_exchange.plain_polled_exchange import HeldCancels
from test.hummingbot.connector.utilities.polled_exchange.polled_stand_in import StandInOrder
from typing import Any, Callable, Dict, List, Optional
from unittest.mock import patch

from hummingbot.connector.exchange.webull.webull_exchange import WebullExchange
from hummingbot.connector.utilities.polled_exchange.polled_errors import PolledAnswerIncompleteError
from hummingbot.core.data_type.in_flight_order import InFlightOrder, OrderState

CANCEL, OPEN_ORDERS = WebullDialect.CANCEL_PATH, WebullDialect.OPEN_ORDERS_PATH
LISTS = OPEN_ORDERS, WebullDialect.PAST_ORDERS_PATH


class TestTheEndOfAMissingOrder(MissingOrderTestCase):
    """See MissingOrderTestCase for the clock. The first miss counts 300 seconds after the sending, each next one 150 later."""

    async def test_an_order_whose_request_was_dropped_fails_only_after_three_answers_over_both_waits(self):
        """Nothing sends it again, before its end or after it. No list is read for it."""
        order = await self.place_without_arriving()
        order_id, sent_at = order.client_order_id, self.clock
        other = await self.place(amount="0.1")
        for seconds, misses in ((10, 0), (299.5, 0), (300, 1), (449.5, 1), (450, 2), (599.5, 2)):
            with self.subTest(seconds=seconds):
                await self.passes_at(sent_at, seconds)
                self.assertEqual(misses, self.misses_of(order_id))
                self.assert_unknown(order, is_on_exchange=False)
        await self.passes_at(sent_at, 600)
        await self.assert_failed_as_missing(order)
        self.assertIn(order_id, self.connector._holds)  # until the next balances
        await self.connector._update_balances()
        self.assertEqual({}, self.connector._holds)
        await self.passes_at(sent_at, 750, 900, 1050)
        self.assertIsNone(await self.connector._execute_cancel(order.trading_pair, order_id))
        self.assert_known(other)
        self.assertEqual(
            [order_id, other.client_order_id], [sent["client_order_id"] for sent in self.sent_orders()])
        self.assertEqual((2, 0, 0), (
            self.number_of_requests(PLACE), self.number_of_requests(CANCEL), self.number_of_requests(*LISTS)))

    async def test_an_order_that_was_shown_once_and_is_hidden_then_stays_open_with_its_hold(self):
        """
        One of them was read, and the answer about the other one could not be used. Webull has both. One that never arrived ends
        by the same passes.
        """
        read, unusable = [await self.place_with_unknown_outcome() for _ in range(2)]
        never_arrived, sent_at = await self.place_without_arriving(), self.clock
        await self.connector._request_order_status(read)
        self.assert_known(read)
        self.change_row(unusable, status="NEW")
        with self.assertRaises(PolledAnswerIncompleteError):
            await self.connector._request_order_status(unusable)
        self.assert_unknown(unusable)
        before = [self.what_is_known(order) for order in (read, unusable)]
        for order in (read, unusable):
            self.assertIn(order.client_order_id, self.connector._holds)
            self.stand_in.hide_order(order.client_order_id)
        await self.passes_at(sent_at, 10, 300, 450, 600)
        await self.assert_failed_as_missing(never_arrived)
        await self.passes_at(sent_at, *range(750, 3001, 150))
        self.assertEqual(before, [self.what_is_known(order) for order in (read, unusable)])
        self.assertEqual([0, 0], [self.misses_of(order.client_order_id) for order in (read, unusable)])
        await self.connector._update_balances()  # the hold of an order that Webull has named ends with them, as always
        self.assertEqual([unusable.client_order_id], list(self.connector._holds))
        self.assertEqual(3, self.number_of_requests(PLACE))

    async def test_no_other_answer_is_a_miss_and_each_one_starts_the_count_over(self):
        """Each one comes in place of the third miss. Only the documented status, code and text together are one."""
        await self.find_an_order()
        refuse, change = self.stand_in.refuse_next, self.stand_in.change_next_answer
        for name, set_up in (
            ("401", lambda: refuse(ORDER, 401, "INVALID_TOKEN")),
            ("403", lambda: refuse(ORDER, 403, "ACCOUNT_ACCESS_DENIED")),
            ("404", lambda: refuse(ORDER, 404, "OPENAPI_PARAM_ERR")),
            ("429", lambda: refuse(ORDER, 429, "TOO_MANY_REQUESTS")),
            ("500", lambda: refuse(ORDER, 500, "SYSTEM_ERROR")),
            ("503", lambda: refuse(ORDER, 503, "BUSY")),
            ("417 with another code", lambda: change(ORDER, error_code="INVALID_PARAMETER")),
            ("417 with another text", lambda: change(ORDER, message="The account_id is wrong.")),
            ("417 with almost the text", lambda: change(ORDER, message="Order not present")),
            ("417 with a list as the text", lambda: change(ORDER, message=["Order not present."])),
            ("200 without an order", lambda: refuse(ORDER, 200, "OPENAPI_PARAM_ERR")),
            ("half an answer", lambda: self.stand_in.cut_next_answer(ORDER)),
            ("a redirect", lambda: self.stand_in.redirect_next(ORDER, 307)),
            ("no answer", lambda: self.stand_in.lose_next_answer(ORDER, is_closed=True)),
        ):
            with self.subTest(name):
                order, sent_at = await self.place_without_arriving(), self.clock
                await self.passes_at(sent_at, 300, 450)
                self.assertEqual(2, self.misses_of(order.client_order_id))
                self.clock = sent_at + 600
                set_up()
                self.assertFalse(await self.read())
                self.assertEqual([], self.stand_in._faults)
                self.assertEqual(0, self.misses_of(order.client_order_id))
                self.assert_unknown(order, is_on_exchange=False)
                await self.assert_ends_only_by_three_new_answers(order, sent_at)

    async def test_no_order_ends_as_long_as_the_question_has_never_found_one(self):
        """The question itself could be wrong, for all that is known then."""
        order, sent_at = await self.place_without_arriving(), self.clock
        await self.passes_at(sent_at, *range(300, 3001, 300))
        self.assert_unknown(order, is_on_exchange=False)
        self.assertEqual(0, self.misses_of(order.client_order_id))
        other = await self.place(amount="0.1")
        await self.passes_at(sent_at, 3010, 3020, 3170, 3319.5)  # the first one of these finds it
        self.assert_unknown(order, is_on_exchange=False)
        await self.passes_at(sent_at, 3320)
        await self.assert_failed_as_missing(order)
        self.assert_known(other)

    async def test_after_a_restart_the_count_begins_anew(self):
        """What was counted is not saved. The waits count from the start then, and nothing is sent again."""
        order_id = (await self.place_without_arriving()).client_order_id
        other, sent_at = await self.place(amount="0.1"), self.clock
        await self.passes_at(sent_at, 10, 300, 450)
        self.assertEqual(2, self.misses_of(order_id))
        await self.start_anew()
        order, started_at = self.connector.in_flight_orders[order_id], self.clock
        await self.passes_at(started_at, 10, 150, 300, 450, 599.5)
        self.assertEqual(
            (OrderState.OPEN, UNKNOWN, 2), (order.current_state, order.exchange_order_id, self.misses_of(order_id)))
        await self.passes_at(started_at, 600)
        await self.until(lambda: order_id not in self.connector.in_flight_orders)
        self.assertEqual((OrderState.FAILED, [FAILURE]), (order.current_state, self.names_of(order_id)))
        self.assertEqual("PolledOrderMissingError", self.failure_of(order_id)[0])
        self.assertEqual([other.client_order_id], list(self.connector.in_flight_orders))
        self.assertEqual(2, self.number_of_requests(PLACE))

    async def test_an_order_that_appears_only_after_two_misses_is_known_and_never_ends_by_absence(self):
        """The read of Webull can be behind its orders."""
        await self.find_an_order()
        order, sent_at = await self.place_with_unknown_outcome(), self.clock
        self.stand_in.hide_order(order.client_order_id)
        await self.passes_at(sent_at, 300, 450)
        self.assertEqual(2, self.misses_of(order.client_order_id))
        self.stand_in.hide_order(order.client_order_id, seconds=0)
        await self.passes_at(sent_at, 600)
        self.assert_known(order)
        self.stand_in.hide_order(order.client_order_id)
        await self.passes_at(sent_at, *range(750, 2251, 150))
        self.assert_known(order)
        self.assertEqual(0, self.misses_of(order.client_order_id))

    async def test_the_question_after_a_cancel_counts_but_only_a_pass_ends_the_order(self):
        await self.find_an_order()
        order, sent_at = await self.place_without_arriving(), self.clock
        await self.passes_at(sent_at, 300, 450)
        self.clock = sent_at + 600
        self.assertIsNone(await self.connector._execute_cancel(order.trading_pair, order.client_order_id))
        self.assertEqual((3, 1), (self.misses_of(order.client_order_id), self.number_of_requests(CANCEL)))
        self.assert_unknown(order, is_on_exchange=False)
        await self.passes_at(sent_at, 601)
        await self.assert_failed_as_missing(order)

    async def test_an_order_whose_cancel_webull_has_accepted_never_ends_by_absence(self):
        """
        No read shows it, but the answer to the cancel names it. So Webull has it, and it is still open there. The misses from
        before do not count any more. One that never arrived ends by the same passes.
        """
        await self.find_an_order()
        accepted = await self.place_with_unknown_outcome()
        never_arrived, sent_at = await self.place_without_arriving(), self.clock
        order_id = accepted.client_order_id
        self.stand_in.hide_order(order_id)
        self.dialect.only_accepts_cancels_of.add(order_id)
        await self.passes_at(sent_at, 300, 450)
        self.assertEqual([2, 2], [self.misses_of(order.client_order_id) for order in (accepted, never_arrived)])
        self.assertIsNone(await self.connector._execute_cancel(accepted.trading_pair, order_id))
        self.assertEqual(({order_id}, 0), (self.connector.accepted_cancellations, self.misses_of(order_id)))
        await self.passes_at(sent_at, 600)
        await self.assert_failed_as_missing(never_arrived)
        await self.passes_at(sent_at, *range(750, 2251, 150))
        await self.connector._update_balances()
        self.assert_unknown(accepted)  # open, and with its hold
        self.assertEqual((self.dialect.OPEN, 0), (self.stand_in.orders[order_id].state, self.misses_of(order_id)))

    async def test_an_answer_to_a_cancel_without_a_usable_exchange_order_id_notes_nothing(self):
        """
        It comes with HTTP 200 for an order that never arrived, once with the right client order id and once without any. The two
        misses from before still count, and the third one ends the order. With a usable id it never ends.
        """
        await self.find_an_order()
        for order_id_in_answer in (
            {}, *({"order_id": value} for value in (None, "", UNKNOWN, " E-1", "E-1 ", 5, True, ["E-1"], {"id": "E-1"})),
        ):
            for names_the_order in (True, False):
                with self.subTest(answer=order_id_in_answer, names_the_order=names_the_order):
                    order, sent_at = await self.place_without_arriving(), self.clock
                    order_id = order.client_order_id
                    await self.passes_at(sent_at, 300, 450)
                    await self.cancel_with_answer(
                        order, {**({"client_order_id": order_id} if names_the_order else {}), **order_id_in_answer})
                    self.assertEqual(names_the_order, order_id in self.connector.accepted_cancellations)
                    self.assertEqual((2, set()), (self.misses_of(order_id), self.connector._shown_orders))
                    self.assert_unknown(order, is_on_exchange=False)
                    await self.passes_at(sent_at, 600)
                    await self.assert_failed_as_missing(order)
        order, sent_at = await self.place_without_arriving(), self.clock
        await self.passes_at(sent_at, 300, 450)
        await self.cancel_with_answer(order, {"client_order_id": order.client_order_id, "order_id": "E-1"})
        await self.passes_at(sent_at, *range(600, 1501, 150))
        self.assert_unknown(order, is_on_exchange=False)

    async def cancel_with_answer(self, order: InFlightOrder, answer: Dict[str, Any]):
        """Webull gives this answer with HTTP 200 instead of the one that there is no such order. No read comes after it."""
        cancels = self.number_of_requests(CANCEL)
        with patch.object(self.dialect, "refusal", lambda *_: (200, answer)):
            await self.connector._ask_to_cancel(order)
        self.assertEqual(cancels + 1, self.number_of_requests(CANCEL))

    async def test_an_order_that_only_the_list_of_the_open_orders_has_shown_ends_like_any_other_one(self):
        """The list is no sighting, and it changes nothing about an order. Only the question for this one order counts."""
        await self.find_an_order()
        order, sent_at = await self.place_with_unknown_outcome(), self.clock
        order_id, before = order.client_order_id, self.what_is_known(order)
        await self.passes_at_while_hidden(order_id, sent_at, 300, 450)
        self.assertEqual([order_id], await self.connector.open_order_ids_on_exchange(self.PAIR))
        self.assertEqual((before, 2), (self.what_is_known(order), self.misses_of(order_id)))
        await self.passes_at_while_hidden(order_id, sent_at, 600)
        await self.assert_failed_as_missing(order)
        self.assertEqual(1, self.number_of_requests(*LISTS))

    async def passes_at_while_hidden(self, order_id: str, sent_at: float, *seconds: float):
        self.stand_in.hide_order(order_id)
        await self.passes_at(sent_at, *seconds)
        self.stand_in.hide_order(order_id, seconds=0)


class TestACancelThatIsUnderWay(HeldCancels, MissingOrderTestCase):
    """
    Its answer can still show the order. So until it is over no answer of not found counts for this order, and the order does
    not end by the ones that have counted before.
    """

    CANCEL_PATH = CANCEL

    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.find_an_order()

    async def place_hidden_with_a_fill(self) -> InFlightOrder:
        """Webull has it, but the connector does not know that, and no read shows it."""
        order = await self.place_with_unknown_outcome()
        self.stand_in.hide_order(order.client_order_id)
        self.stand_in.fill(order.client_order_id, "0.04", "100", fee="0.1")
        return order

    async def assert_goes_on_to_its_real_end(self, order: InFlightOrder, sent_at: float):
        """Whatever the reads say for an hour. If it had ended as a missing order, its fill would be lost."""
        order_id = order.client_order_id
        self.assertEqual(({}, 0), (dict(self.connector._cancels_under_way), self.misses_of(order_id)))
        await self.passes_at(sent_at, *range(750, 3601, 150))
        self.assert_unknown(order)
        self.stand_in.hide_order(order_id, seconds=0)
        self.assertTrue(await self.read())
        self.assertEqual(
            (OrderState.CANCELED, [CREATED, FILL, CANCELLED]), (order.current_state, self.names_of(order_id)))
        self.assertEqual([(Decimal("0.04"), Decimal(100))], self.fills_of(order))

    async def test_the_cancel_of_one_order_does_not_put_off_the_end_of_another_one(self):
        order, never_arrived = await self.place_hidden_with_a_fill(), await self.place_without_arriving()
        order_id, sent_at = order.client_order_id, self.clock
        await self.passes_at(sent_at, 300)
        answers = self.hold_back_the_answers_to_cancels()
        cancelling = await self.begin_to_cancel(order)
        await self.passes_at(sent_at, 450)
        self.assertEqual([1, 2], [self.misses_of(each.client_order_id) for each in (order, never_arrived)])
        await self.passes_at(sent_at, 600)
        await self.assert_failed_as_missing(never_arrived)
        self.assertEqual((False, 1), (cancelling.done(), self.misses_of(order_id)))
        self.assert_unknown(order)
        answers[0].set()
        self.assertIsNone(await cancelling)
        await self.assert_goes_on_to_its_real_end(order, sent_at)

    async def test_the_third_answer_does_not_count_while_a_cancel_is_under_way(self):
        order, sent_at = await self.place_hidden_with_a_fill(), self.clock
        order_id = order.client_order_id
        await self.passes_at(sent_at, 300, 450)
        answers = self.hold_back_the_answers_to_cancels()
        cancelling, asked = await self.begin_to_cancel(order), self.number_of_requests(ORDER)
        await self.passes_at(sent_at, 600, 740)
        self.assertEqual([order_id] * 2, [  # each pass has asked for it, and was told that there is no such order
            request.parameters["client_order_id"] for request in self.stand_in.requests_for(ORDER)[asked:]])
        self.assertEqual((False, 2), (cancelling.done(), self.misses_of(order_id)))
        self.assert_unknown(order)
        answers[0].set()
        self.assertIsNone(await cancelling)
        self.assertEqual(self.dialect.CANCELED, self.stand_in.orders[order_id].state)
        await self.assert_goes_on_to_its_real_end(order, sent_at)

    async def test_an_order_does_not_end_by_a_third_answer_that_came_before_its_cancel_began(self):
        """The answer has counted, and the pass still asks for another order when the cancel begins."""
        order, other, sent_at = await self.place_hidden_with_a_fill(), await self.place(amount="0.1"), self.clock
        await self.passes_at(sent_at, 300, 450)
        answers, cancels = self.hold_back_the_answers_to_cancels(), []
        request = self.connector._request_order_snapshot

        async def ask(asked_for: InFlightOrder):
            if asked_for is other:
                self.assertEqual(3, self.misses_of(order.client_order_id))
                cancels.append(await self.begin_to_cancel(order))
            return await request(asked_for)

        self.clock = sent_at + 600
        with patch.object(self.connector, "_request_order_snapshot", ask):
            self.assertTrue(await self.read())
        self.assertEqual(set(), self.connector._refused_orders)  # the tracker would report an end a moment later
        self.assert_unknown(order)
        answers[0].set()
        self.assertIsNone(await cancels[0])
        await self.assert_goes_on_to_its_real_end(order, sent_at)

    async def test_the_end_of_one_cancel_is_not_the_end_of_another_one_for_the_same_order(self):
        """The first one gets the exchange order id, but late. The second one hears before that that the order has ended."""
        order, sent_at = await self.place_hidden_with_a_fill(), self.clock
        await self.passes_at(sent_at, 300, 450)
        answers = self.hold_back_the_answers_to_cancels()
        first, second = [await self.begin_to_cancel(order) for _ in range(2)]
        answers[1].set()
        with self.assertLogs(self.connector.logger(), level="WARNING") as logs:
            self.assertIsNone(await second)
        self.assertIn("HTTP 417, code MADE_UP_ORDER_HAS_ENDED", "\n".join(logs.output))
        await self.passes_at(sent_at, 600, 610)
        self.assertEqual((False, 2), (first.done(), self.misses_of(order.client_order_id)))
        self.assert_unknown(order)
        answers[0].set()
        self.assertIsNone(await first)
        await self.assert_goes_on_to_its_real_end(order, sent_at)

    async def test_a_cancel_that_does_not_show_the_order_only_puts_off_its_end(self):
        """
        Webull says that there is no such order, or gives an error. What had counted stays, and the next answer counts again.
        Otherwise an order that never arrived could stay for ever.
        """
        answers = self.hold_back_the_answers_to_cancels()
        for name, set_up in (
            ("no such order", lambda: None), ("an error", lambda: self.stand_in.refuse_next(CANCEL, 503, "BUSY")),
        ):
            with self.subTest(name):
                order, sent_at = await self.place_without_arriving(), self.clock
                await self.passes_at(sent_at, 300, 450)
                set_up()
                cancelling = await self.begin_to_cancel(order)
                await self.passes_at(sent_at, 600)
                self.assertEqual(2, self.misses_of(order.client_order_id))
                answers[-1].set()
                self.assertIsNone(await cancelling)
                self.assert_unknown(order, is_on_exchange=False)
                await self.passes_at(sent_at, 610)
                await self.assert_failed_as_missing(order)


class OpenOrdersTestCase(UnknownOutcomeTestCase):
    """Two orders are on a page. With the real budget each page after the first one would take two seconds."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.dialect.order_page_size = 2

    def put(self, key: str, pair: Optional[str] = None, **changes) -> StandInOrder:
        """An order that somebody else has placed. The key is its client order id, unless the changes have another one."""
        order = self.stand_in.place_order(key, pair or self.PAIR, "BUY", "LIMIT", "99", "0.1")
        for name, value in changes.items():
            setattr(order, name, value)
        return order

    def put_five(self) -> List[str]:
        """They are on three pages. Gives their client order ids."""
        return [self.put(f"foreign-{number}").client_order_id for number in range(5)]

    async def ask(self, trading_pair: Optional[str] = None) -> List[str]:
        return await self.connector.open_order_ids_on_exchange(trading_pair or self.PAIR)

    async def assert_no_list(self, trading_pair: Optional[str] = None) -> str:
        """There is an error instead, and nothing in it is a secret. Gives its text."""
        with self.assertRaises(PolledAnswerIncompleteError) as caught:
            await self.ask(trading_pair)
        text = str(caught.exception)
        self.assertIn(f"The open orders of {trading_pair or self.PAIR} could not be read completely", text)
        for secret in self.stand_in.secrets():
            self.assertNotIn(secret, text)
        return text

    def before_page(self, number: int, set_up: Callable[[], Any]):
        """For a with block. This is done right before the connector asks for that page of a list, the first one is 0."""
        ask, pages = self.connector._api_get, []

        async def count_and_ask(path_url: str, **kwargs) -> Any:
            if path_url == OPEN_ORDERS:
                pages.append(path_url)
                if len(pages) == number + 1:
                    set_up()
            return await ask(path_url=path_url, **kwargs)

        return patch.object(self.connector, "_api_get", count_and_ask)

    def with_changed_rows(self, **changes):
        """For a with block. Each row about an order has these fields."""
        whole = self.dialect.order_detail
        return patch.object(self.dialect, "order_detail", lambda order: whole(order, **changes))

    def pages_asked_for(self) -> List[Dict[str, str]]:
        return [request.parameters for request in self.stand_in.requests_for(OPEN_ORDERS)]


class TestTheOpenOrders(OpenOrdersTestCase):
    async def test_all_pages_are_read_once_and_have_the_orders_of_everybody(self):
        order_id = (await self.place(amount="0.1")).client_order_id
        unknown_id = (await self.place_with_unknown_outcome()).client_order_id
        foreign_ids = [self.put(f"foreign-{number}").client_order_id for number in range(3)]
        self.assertEqual([order_id, unknown_id, *foreign_ids], await self.ask())
        account = {"account_id": self.dialect.account_id}
        self.assertEqual(
            [account, *({**account, "pagination_key": self.dialect.page_key(start)} for start in (2, 4))],
            self.pages_asked_for())
        for request in self.stand_in.requests_for(OPEN_ORDERS):
            self.assertEqual(("GET", True), (request.method, self.dialect.is_signed(request)))

    async def test_orders_that_have_ended_and_those_of_other_pairs_are_left_out(self):
        self.assertEqual([], await self.ask())
        for key in ("open", "partly", "filled", "ended"):
            self.put(key)
        self.put("other", self.OTHER_PAIR)
        self.put("without a rule", "1INCH-USD", client_order_id="no-rule")
        self.stand_in.fill("partly", "0.05", "99")
        self.stand_in.fill("filled", "0.1", "99")
        self.stand_in.end_order("ended", self.dialect.CANCELED)
        self.assertEqual(["open", "partly"], await self.ask())
        self.assertEqual(["other"], await self.ask(self.OTHER_PAIR))
        self.assertEqual(["no-rule"], await self.ask("1INCH-USD"))

    async def test_an_order_without_a_usable_client_order_id_has_the_marker_and_its_exchange_order_id(self):
        """Also one whose id has a blank or the account in it: this text goes into the log."""
        orders = [self.put(f"key-{number}", client_order_id=client_order_id) for number, client_order_id in enumerate(
            (None, "", 17, "two words", f"E-{self.dialect.account_id}"))]
        self.assertEqual([f"no-client-id:{order.exchange_order_id}" for order in orders], await self.ask())

    async def test_an_entry_can_have_no_id_of_its_own_and_more_than_one_order(self):
        """Next to the orders the documentation does not call the id required, and it says nothing about one of several."""
        rows = [self.dialect.order_detail(self.put(key))["orders"][0] for key in ("first", "second")]
        entry = {"combo_order_id": "MADE-UP-1", "combo_type": "NORMAL"}
        for data in (
            [{**entry, "orders": [row]} for row in rows], [{**entry, "orders": rows}],
            [{**entry, "client_order_id": "another", "orders": rows}],
        ):
            with self.subTest(data=data):
                self.stand_in.change_next_answer(OPEN_ORDERS, data=data)
                self.assertEqual(["first", "second"], await self.ask())

    async def test_an_error_on_any_page_is_an_error_and_never_a_part_of_the_list(self):
        """The method of the connector raises the same error as the one of the base class that everybody asks."""
        order_ids, stand_in = self.put_five(), self.stand_in

        def change(**changes) -> Callable[[], None]:
            return lambda: stand_in.change_next_answer(OPEN_ORDERS, **changes)

        def refuse(status: int, code: str) -> Callable[[], None]:
            return lambda: stand_in.refuse_next(OPEN_ORDERS, status, code)

        for text, set_up in (
            ("HTTP 500, code SYSTEM_ERROR", refuse(500, "SYSTEM_ERROR")), ("HTTP 503, code BUSY", refuse(503, "BUSY")),
            ("HTTP 417, code OPENAPI_PARAM_ERR", refuse(417, "OPENAPI_PARAM_ERR")), ("HTTP 401", refuse(401, "INVALID_TOKEN")),
            ("HTTP 307", lambda: stand_in.redirect_next(OPEN_ORDERS, 307)),
            ("ConnectionError", lambda: stand_in.lose_next_answer(OPEN_ORDERS, is_closed=True)),
            ("cannot be read", lambda: stand_in.cut_next_answer(OPEN_ORDERS)),
            ("the list that it has to have", change(data=None)), ("the list that it has to have", change(data={})),
            ("the list that it has to have", change(data=["a text"])),
            ("the list that it has to have", change(data=[{"combo_type": "NORMAL"}])),
            ("has no order", change(data=[{"combo_type": "NORMAL", "orders": []}])),
            ("has no id of an order", change(data=[{"combo_type": "NORMAL", "orders": [{"symbol": "BTCUSD"}]}])),
            ("pagination_key", change(pagination_key=None)), ("pagination_key", change(pagination_key="")),
            ("pagination_key", change(pagination_key=2)),
        ):
            for number in range(3):
                with self.subTest(text=text, page=number):
                    with self.before_page(number, set_up):
                        self.assertIn(text, await self.assert_no_list())
                    with self.before_page(number, set_up), self.assertRaises(PolledAnswerIncompleteError) as caught:
                        await self.connector._request_open_orders(self.PAIR)
                    self.assertIn(text, str(caught.exception))
                    self.assertEqual([], stand_in._faults)
        self.assertEqual(order_ids, await self.ask())

    async def test_a_page_without_orders_before_the_last_one_is_an_error(self):
        """
        The first page has the orders of this pair, and the later ones those of another pair. Without its rows the list would
        look as if this pair had no open order. An empty last page is none: a list can end like that.
        """
        for number in range(6):
            self.put(f"key-{number}", self.PAIR if number < 2 else self.OTHER_PAIR)
        for number in (0, 1):
            with self.subTest(page=number):
                with self.before_page(number, lambda: self.stand_in.truncate_next_list(OPEN_ORDERS)):
                    self.assertIn("before the last one is empty", await self.assert_no_list())
                self.assertEqual([], self.stand_in._faults)
        with self.before_page(2, lambda: self.stand_in.truncate_next_list(OPEN_ORDERS)):
            self.assertEqual(["key-0", "key-1"], await self.ask())
        self.assertEqual(["key-0", "key-1"], await self.ask())

    async def test_a_page_that_was_read_already_is_not_asked_for_again(self):
        self.put_five()
        with self.before_page(1, lambda: self.stand_in.change_next_answer(
                OPEN_ORDERS, pagination_key=self.dialect.page_key(2))):
            self.assertIn("came before", await self.assert_no_list())
        self.assertEqual(2, len(self.pages_asked_for()))

    async def test_an_order_that_comes_on_two_pages_is_an_error(self):
        """A new order at the front moves all others on by one place, so the list has moved while it was read."""
        order_ids = self.put_five()

        def put_one_at_the_front():
            new = self.put("new")
            self.stand_in.orders = {"new": new, **self.stand_in.orders}

        with self.before_page(1, put_one_at_the_front):
            self.assertIn("An order is on two pages", await self.assert_no_list())
        self.assertEqual(["new", *order_ids], await self.ask())

    async def test_a_symbol_that_can_be_this_pair_but_is_written_in_another_way_is_an_error(self):
        """Without its order the list would be empty here. A symbol as in the documentation is one of another pair."""
        self.put("foreign")
        for symbol in (
            None, "", 5, ["BTCUSD"], "btcusd", "BTCusd", "BTC-USD", "BTC/USD", "BTC", "USD", "BTCUSD ", "BTCUSD\n", "BTCUSDT",
            "BTC.USD",
        ):
            with self.subTest(symbol=symbol), self.with_changed_rows(symbol=symbol):
                await self.assert_no_list()
        for symbol in ("ETHUSD", "1INCHUSD", "WBTCUSD"):
            with self.subTest(symbol=symbol), self.with_changed_rows(symbol=symbol):
                self.assertEqual([], await self.ask())
        self.assertEqual(["foreign"], await self.ask())

    async def test_a_pair_that_webull_cannot_have_is_an_error_and_no_empty_list(self):
        self.put("foreign")
        for trading_pair in ("BTC-EUR", "BTC", "BTCUSD", "-USD", "BTC-USD-USD", "BTC -USD"):
            with self.subTest(trading_pair=trading_pair):
                await self.assert_no_list(trading_pair)
        self.assertEqual([], self.pages_asked_for())
        await self.assert_no_list("btc-USD")  # it is the one of the order, only written badly

    async def test_a_list_that_takes_longer_than_one_poll_interval_is_an_error(self):
        order_ids = self.put_five()
        with patch.object(WebullExchange, "ORDER_POLL_INTERVAL", 1.0):
            with self.before_page(2, lambda: self.stand_in.drop_next_request(OPEN_ORDERS)):
                self.assertIn("TimeoutError", await asyncio.wait_for(self.assert_no_list(), timeout=20))
        self.assertEqual(order_ids, await self.ask())

    async def test_after_too_many_requests_neither_the_list_nor_a_pass_is_asked_for(self):
        await self.place(amount="0.1")
        self.stand_in.refuse_next(OPEN_ORDERS, 429, "TOO_MANY_REQUESTS", retry_after="60")
        self.assertIn("HTTP 429", await self.assert_no_list())
        self.assertLess(time.monotonic() + 50, self.connector._no_orders_until)
        asked = len(self.stand_in.requests)
        self.assertIn("HTTP 429", await self.assert_no_list())
        self.assertFalse(await self.read())
        self.assertEqual(asked, len(self.stand_in.requests))

    async def test_refused_credentials_stop_new_orders_until_the_balances_can_be_read(self):
        self.stand_in.refuse_next(OPEN_ORDERS, 401, "INVALID_TOKEN")
        await self.assert_no_list()
        self.assertFalse(self.connector.status_dict["account_balance"])
        self.assertIn("refuses the key or the signature", await self.refused_locally(amount="0.1"))
        await self.connector._update_balances()
        self.assert_known(await self.place(amount="0.1"))

    async def test_the_answer_to_a_question_from_before_a_stop_is_dropped(self):
        self.put("foreign")
        has_come, may_go_on = self.hold_back(OPEN_ORDERS)
        asking = asyncio.ensure_future(self.assert_no_list())
        await asyncio.wait_for(has_come.wait(), timeout=20)
        await self.connector.stop_network()
        may_go_on.set()
        self.assertIn("ConnectionError", await asyncio.wait_for(asking, timeout=20))
        self.assertEqual(["foreign"], await self.ask())

    async def test_the_list_changes_nothing_about_an_order(self):
        """Not even one that has filled or whose id is not known yet: that comes with the question for this order."""
        known, unknown = await self.place(), await self.place_with_unknown_outcome()
        self.stand_in.fill(known.client_order_id, "0.4", "100", fee="0.1")
        before = [self.what_is_known(order) for order in (known, unknown)]
        self.assertEqual([known.client_order_id, unknown.client_order_id], await self.ask())
        self.assertEqual(before, [self.what_is_known(order) for order in (known, unknown)])
        # The answer to its placing has shown the first one, and nothing has shown the other one.
        self.assertEqual(
            ({known.client_order_id}, False), (self.connector._shown_orders, self.connector._has_found_an_order))
        self.assertEqual(0, self.number_of_requests(ORDER))
