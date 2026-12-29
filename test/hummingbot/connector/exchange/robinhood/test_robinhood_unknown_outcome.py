"""Which answers refuse an order for certain, and what becomes of one of which nobody can say whether the exchange has it."""

import asyncio
import json
import time
import uuid
from collections import Counter
from datetime import datetime
from decimal import Decimal
from test.hummingbot.connector.exchange.robinhood.robinhood_dialect import RobinhoodOrdersTestCase
from types import SimpleNamespace
from typing import Optional

from hummingbot.connector.exchange.robinhood.robinhood_exchange import RobinhoodExchange
from hummingbot.connector.exchange.robinhood.robinhood_web_utils import RobinhoodClientOrderIdError
from hummingbot.connector.utilities.polled_exchange import polled_constants as POLLED_CONSTANTS, polled_exchange_base
from hummingbot.connector.utilities.polled_exchange.polled_errors import (
    PolledAnswerIncompleteError,
    PolledAuthError,
    PolledRefusalError,
)
from hummingbot.core.data_type.in_flight_order import InFlightOrder, OrderState
from hummingbot.model.trade_fill import TradeFill

BUYING_POWER = Decimal("900.5")  # what the stand-in shows all the time, whatever is ordered
REACH_BACK = 60  # seconds that the list of the changes goes back further than the pass before


class UnknownOutcomeTestCase(RobinhoodOrdersTestCase):
    @property
    def available_usd(self) -> Decimal:
        """With what the holds take from it."""
        return self.connector.get_available_balance("USD")

    def assert_unknown(self, order: InFlightOrder):
        """It counts as open, and the exchange has not named it yet."""
        self.assertEqual((self.UNKNOWN, OrderState.OPEN), (order.exchange_order_id, order.current_state))
        self.assertIn(order.client_order_id, self.connector.in_flight_orders)

    def assert_found(self, order: InFlightOrder):
        self.assertEqual((self.id_on_exchange(order), OrderState.OPEN), (order.exchange_order_id, order.current_state))

    def saved_trades(self):
        with self.sql.get_new_session() as session:
            return sorted((trade.order_id, Decimal(trade.amount)) for trade in session.query(TradeFill).all())

    def control_clocks(self) -> SimpleNamespace:
        """
        The connector has two clocks: the time of the bot, and the one by which it counts how long something has lasted. From now
        on a test moves both of them on, by the seconds in passed.
        """
        clock = SimpleNamespace(passed=0)
        now, moment = int(self.now) + 0.5, time.monotonic()
        self.patch(self.connector, "_time", side_effect=lambda: now + clock.passed)
        self.patch(polled_exchange_base, "time", SimpleNamespace(monotonic=lambda: moment + clock.passed))
        return clock


class TestRefusals(UnknownOutcomeTestCase):
    async def test_each_documented_refusal_fails_the_order(self):
        refusals = (
            (400, "validation_error"), (400, "client_error"), (401, "client_error"), (403, "client_error"),
            (404, "client_error"), (422, "client_error"))
        for number, (status, code) in enumerate(refusals, start=1):
            with self.subTest(status=status, code=code):
                self.events.clear()
                self.stand_in.refuse_next(self.PLACE, status, code)
                order = await self.new_order(amount="0.1")
                self.assertEqual((OrderState.FAILED, [self.FAILURE]), (order.current_state, self.event_names))
                self.assertEqual(({}, number), (self.connector.in_flight_orders, len(self.sent_orders())))
        await self.connector._update_balances()
        self.assertEqual(({}, BUYING_POWER), (self.stand_in.orders, self.available_usd))

    async def test_a_400_with_another_body_proves_nothing(self):
        detail = {"detail": "FAKE", "attr": "symbol"}
        bodies = (
            {}, [], "FAKE", None, {"detail": "FAKE"}, {"type": "validation_error"}, {"type": "validation_error", "errors": []},
            {"errors": [detail]}, {"type": "validation_error", "errors": [{"detail": "FAKE"}]},
            {"type": "server_error", "errors": [{"detail": "FAKE", "attr": None}]}, {"type": "a new type", "errors": [detail]})
        for body in bodies:
            with self.subTest(body):
                self.patch(self.dialect, "refusal", return_value=(400, body))
                self.stand_in.refuse_next(self.PLACE, 400, "validation_error")
                self.assert_unknown(await self.new_order(amount="0.1"))
        self.assertNotIn(self.FAILURE, self.event_names)
        self.assertEqual(len(bodies), len(self.sent_orders()))

    async def test_a_400_whose_body_does_not_arrive_as_a_whole_proves_nothing(self):
        faults = ({"is_cut": True}, {"is_broken_off": True}, {"has_body": False, "is_closed": True})
        for fault in faults:
            with self.subTest(str(fault)):
                self.stand_in.refuse_next(self.PLACE, 400, "validation_error", **fault)
                self.assert_unknown(await self.new_order(amount="0.1"))
        self.assertNotIn(self.FAILURE, self.event_names)
        self.assertEqual(len(faults), len(self.sent_orders()))

    async def test_after_any_other_status_the_outcome_is_unknown(self):
        """Also if the error has the documented form. Every second order is on the exchange all the same."""
        orders = []
        for number, status in enumerate((402, 405, 406, 409, 415, 418, 429, 500, 502, 503)):
            with self.subTest(status):
                is_carried_out = number % 2 == 0
                code = "client_error" if status < 500 else "server_error"
                self.stand_in.refuse_next(self.PLACE, status, code, is_carried_out=is_carried_out)
                order = await self.new_order(amount="0.1")
                self.assert_unknown(order)
                orders.append((order, is_carried_out))
        self.assertTrue(await self.read())
        for order, is_carried_out in orders:
            (self.assert_found if is_carried_out else self.assert_unknown)(order)
        await self.connector._update_balances()
        self.assertEqual(BUYING_POWER - 5 * Decimal("10.095"), self.available_usd)  # with the fee
        self.assertEqual([self.CREATED] * 10, self.event_names)
        self.assertEqual(10, len(self.sent_orders()))

    async def test_429_on_placing_is_unknown_whether_the_order_is_there_or_not(self):
        for is_carried_out in (True, False):
            with self.subTest(is_carried_out=is_carried_out):
                self.stand_in.refuse_next(
                    self.PLACE, 429, "client_error", retry_after="60", is_carried_out=is_carried_out)
                order = await self.new_order(amount="0.1")
                self.assert_unknown(order)
                self.assertTrue(await self.read())
                (self.assert_found if is_carried_out else self.assert_unknown)(order)
        self.assertEqual(2, len(self.sent_orders()))

    async def test_which_errors_refuse_an_order(self):
        def is_refusal(error: Exception) -> bool:
            return self.connector._is_place_refusal(error)

        for code in ("validation_error", "client_error"):
            refused = [status for status in range(300, 600) if is_refusal(PolledRefusalError(status, code, ""))]
            self.assertEqual([400, 401, 403, 404, 422], refused)
        for status in (400, 401, 403, 404, 422):
            self.assertFalse(is_refusal(PolledRefusalError(status, "", "")))
            self.assertFalse(is_refusal(RobinhoodClientOrderIdError(status, "client_error", "")))
        for error in (
            asyncio.TimeoutError(), ConnectionError(), PolledAuthError(), PolledAnswerIncompleteError(), ValueError("HTTP 400"),
        ):
            self.assertFalse(is_refusal(error), error)

    async def test_a_client_order_id_that_is_taken_does_not_fail_the_order(self):
        """It is HTTP 400 with the documented body, but it says that there is an order with this id."""
        config = {"asset_quantity": "0.5", "limit_price": "100", "time_in_force": "gtc"}
        taken = (await self.place(limit_order_config=config))["client_order_id"]
        self.patch(self.connector, "_new_client_order_id", return_value=taken)
        order = await self.new_order(amount="0.5", price="100")
        self.assertEqual(taken, order.client_order_id)
        self.assert_unknown(order)
        self.assertTrue(await self.read())
        self.assert_found(order)

    async def test_an_id_that_is_taken_is_seen_in_other_words_too(self):
        """MADE UP: the documentation has no text for it. The errors after them have some of the same words, and refuse."""
        def say(detail: str, attr: Optional[str] = None):
            self.connector._throttler._task_logs.clear()  # without the real limits, which would make this test wait
            code = "client_error" if attr is None else "validation_error"
            self.patch(self.dialect, "refusal", return_value=(400, {"type": code, "errors": [{"detail": detail, "attr": attr}]}))

        orders = []
        for error in (
            ("Duplicate order ID",), ("An order with this ID already exists.",), ("This order has already been placed.",),
            ("The id has to be unique.",), ("This id is taken.",), ("Idempotency check failed.",), ("Order ID is in use.",),
            ("That identifier was used before.",), ("The orderId is not a new one.",), ("This order was already received.",),
            ("Order already exists",), ("There is an order with this reference: it exists.",),
            ("This request was previously processed.",), ("Already in use.", "order_id"), ("Already in use.", "id"),
            ("The fields account_number, reference must make a unique set.", "non_field_errors"),
            ("An order with this client reference has already been placed.",), ("The client reference is in use.",),
            ("There already is such an order.",), ("The order was refused, because it already exists.",),
            ("This transaction was already processed.",), ("A record with these values already exists.",),
            ("ALREADY_EXISTS",), ("This has already been submitted.", "non_field_errors"),
        ):
            with self.subTest(error):
                say(*error)
                self.stand_in.refuse_next(self.PLACE, 400, "client_error", is_carried_out=True)
                orders.append(await self.new_order(amount="0.1"))
                self.assert_unknown(orders[-1])
        self.assertTrue(await self.read())
        for order in orders:
            self.assert_found(order)
        for error in (
            ("The account id does not exist.",), ("You already have too many open orders.",), ("This pair is not valid.",),
            ("Not enough buying power.",), ("Trading for this symbol has already been disabled.", "symbol"),
            ("Trading for this symbol has already been disabled.",), ("You have already used your daily limit.",),
            ("Your funds are already in use.",), ("The order limit of this account has already been reached.",),
            ("Not a valid value.", "currency_pair_id"), ("The asset ID is not known.",), ("Your tax ID is not confirmed.",),
            ("A trading restriction already exists for this symbol.", "symbol"),
            ("A trading restriction already exists for this symbol.",),
            ("An order restriction already exists for this symbol.",),
            ("The price is too far from the reference price.", "limit_price"),
            # This one is from the documentation, where it comes with HTTP 422.
            ("Your account is subject to backup withholding. Please confirm your tax status at"
             " https://robinhood.com/tax-certification/ to continue using API trading.",),
        ):
            with self.subTest(error):
                say(*error)
                self.stand_in.refuse_next(self.PLACE, 400, "client_error")
                self.assertEqual(OrderState.FAILED, (await self.new_order(amount="0.1")).current_state)
        self.assertEqual(24 + 17, len(self.sent_orders()))
        await self.connector._update_balances()
        self.assertEqual(BUYING_POWER, self.available_usd)  # so none of them holds any money


class TestUnknownOutcome(UnknownOutcomeTestCase):
    async def test_a_lost_answer_is_resolved_by_the_window_around_the_sending(self):
        self.patch(POLLED_CONSTANTS, "PLACE_ORDER_TIMEOUT", 1.5)
        for number, how in enumerate(({}, {"is_closed": True}, {"has_headers": True}), start=1):
            with self.subTest(str(how)):
                self.events.clear()
                self.stand_in.lose_next_answer(self.PLACE, **how)
                order = await self.new_order(amount="0.1")
                self.assert_unknown(order)
                self.stand_in.truncate_next_list(self.LIST)  # so the list of the changes does not show it
                asked = len(self.lists())
                self.assertTrue(await self.read())
                changes, window = self.lists()[asked:]
                self.assertIn("updated_at_start", changes)
                self.assertEqual({"account_number", "symbol", "created_at_start", "created_at_end"}, set(window))
                self.assert_found(order)
                self.fill(order, "0.1", "100", fee="0.09")
                self.assertTrue(await self.read())
                self.assertEqual([self.CREATED, self.FILL, self.COMPLETED], self.event_names)
                self.assertEqual(number, len(self.sent_orders()))

    async def test_an_order_that_never_arrived_stays_open_and_is_not_sent_again(self):
        """Nothing proves that it is not there, however long and often it is not shown. So only the owner can end it."""
        clock = self.control_clocks()
        self.stand_in.drop_next_request(self.PLACE, is_closed=True)
        order = await self.new_order()
        with self.assertLogs(self.connector.logger(), level="WARNING") as logs:
            for passed, warnings in ((0, 1), (10, 1), (301, 2), (650, 3), (3600, 4), (2 * 24 * 60 * 60, 5)):
                with self.subTest(passed):
                    clock.passed = passed
                    self.assertTrue(await self.read())
                    await self.connector._update_balances()
                    self.assert_unknown(order)
                    self.assertEqual(BUYING_POWER - Decimal("100.95"), self.available_usd)
                    # Its money has never left the buying power, so it is not added to that.
                    self.assertEqual(BUYING_POWER, self.connector.get_balance("USD"))
                    self.assertEqual(
                        warnings, sum("does not show order" in line for line in logs.output), logs.output)
        windows = [query["created_at_start"] for query in self.lists() if "created_at_start" in query]
        self.assertEqual((6, 1), (len(windows), len(set(windows))))  # always around the time of the sending
        self.assertEqual(({}, 1), (self.stand_in.orders, len(self.sent_orders())))
        self.assertEqual([self.CREATED], self.event_names)

    async def test_the_money_is_held_until_a_balance_is_asked_for_after_the_order_was_found(self):
        order = await self.order_of_unknown_outcome()
        held = BUYING_POWER - Decimal("100.95")
        await self.connector._update_balances()
        self.assertEqual((held, BUYING_POWER), (self.available_usd, self.connector.get_balance("USD")))
        self.assertTrue(await self.read())
        self.assert_found(order)
        self.assertEqual(held, self.available_usd)  # that balance can be from before the exchange had the order
        await self.connector._update_balances()
        # From now on the buying power is known to lack what the order holds, so the total has it on top.
        self.assertEqual(
            (BUYING_POWER, BUYING_POWER + Decimal("100.95")), (self.available_usd, self.connector.get_balance("USD")))

    async def test_what_happened_before_the_order_was_found_is_not_lost(self):
        for filled, word, state, events in (
            ("1", None, OrderState.FILLED, [self.FILL, self.COMPLETED]),
            ("0.4", None, OrderState.PARTIALLY_FILLED, [self.FILL]),
            ("0.4", "canceled", OrderState.CANCELED, [self.FILL, self.CANCELLED]),
            (None, "canceled", OrderState.CANCELED, [self.CANCELLED]),
            (None, "failed", OrderState.FAILED, [self.FAILURE]),
        ):
            with self.subTest(filled=filled, word=word):
                self.events.clear()
                order = await self.order_of_unknown_outcome()
                if filled is not None:
                    self.fill(order, filled, "100", fee="0.38")
                if word is not None:
                    self.stand_in.end_order(order.client_order_id, word)
                self.assertTrue(await self.read())
                self.assertEqual((state, [self.CREATED, *events]), (order.current_state, self.event_names))
                self.assertEqual(self.id_on_exchange(order), order.exchange_order_id)
                self.assertEqual(Decimal(filled or 0), order.executed_amount_base)

    async def test_a_good_status_with_an_answer_that_does_not_name_the_order_is_unknown(self):
        """Also if it has a good id, but is about another account, pair or side: the first id that is taken stays for good."""
        orders, account = [], self.dialect.account
        for changes in (
            {"client_order_id": str(uuid.uuid4())}, {"client_order_id": None}, {"id": None}, {"id": ""},
            {"id": self.UNKNOWN}, {"id": 5}, {"id": account}, {"id": f"?account_number={account}"},
            *({"id": str(uuid.uuid4()), name: wrong} for name, wrong in (
                ("account_number", "FAKE-ACCOUNT-second"), ("symbol", "ETH-USD"), ("side", "sell"), ("side", None))),
            "cut",
        ):
            with self.subTest(str(changes)):
                if changes == "cut":
                    self.stand_in.cut_next_answer(self.PLACE)
                else:
                    self.stand_in.change_next_answer(self.PLACE, **changes)
                orders.append(await self.new_order(amount="0.1"))
                self.assert_unknown(orders[-1])
        self.assertTrue(await self.read())
        for order in orders:
            self.assert_found(order)
        self.assertEqual(len(orders), len(self.sent_orders()))

    async def test_an_order_that_is_shown_late_is_found_by_its_window(self):
        order = await self.order_of_unknown_outcome()
        self.stand_in.hide_order(order.client_order_id)
        self.assertTrue(await self.read())
        self.assert_unknown(order)
        # By now the list of the changes begins after the time that the exchange has for its last change.
        self.stand_in.orders[order.client_order_id].updated_at -= 2 * REACH_BACK
        self.stand_in.hide_order(order.client_order_id, seconds=0)
        asked = len(self.lists())
        self.assertTrue(await self.read())
        self.assert_found(order)
        self.assertEqual(2, len(self.lists()) - asked)  # so the first of the two has not shown it

    async def test_a_change_that_the_list_leaves_out_is_found_in_turn(self):
        """Each pass asks for one order more than the list shows. So after three passes each of the three was asked for."""
        orders = [await self.new_order(amount="0.1") for _ in range(3)]
        self.assertTrue(await self.read())
        for order in orders:
            self.fill(order, "0.1", "100", fee="0.09")
            self.stand_in.orders[order.client_order_id].updated_at -= 2 * REACH_BACK
        for number in range(1, 4):
            self.assertTrue(await self.read())
            self.assertEqual(number, sum(order.current_state is OrderState.FILLED for order in orders))


class TestRestart(UnknownOutcomeTestCase):
    async def test_orders_go_on_after_a_restart(self):
        """One that is open, one that is there without the connector knowing it, and one that never arrived."""
        known = await self.new_order(amount="0.5")
        unknown = await self.order_of_unknown_outcome(amount="0.5")
        self.stand_in.drop_next_request(self.PLACE, is_closed=True)
        missing = await self.new_order(amount="0.5")
        self.restore()
        for order in (known, unknown):
            self.fill(order, "0.5", "100", fee="0.47")
        self.assertEqual(
            {order.client_order_id for order in (known, unknown, missing)}, set(self.connector.in_flight_orders))
        await self.prepare()
        for _ in range(2):
            self.assertTrue(await self.read())
        self.assertEqual([self.FILL, self.COMPLETED] * 2, self.event_names)
        self.assertEqual([missing.client_order_id], list(self.connector.in_flight_orders))
        self.assert_unknown(self.connector.in_flight_orders[missing.client_order_id])
        self.assertEqual(
            sorted((order.client_order_id, Decimal("0.5")) for order in (known, unknown)), self.saved_trades())
        self.assertEqual(3, len(self.sent_orders()))

    async def test_a_crash_before_the_answer_to_a_placing_loses_no_order(self):
        self.patch(POLLED_CONSTANTS, "PLACE_ORDER_TIMEOUT", 2.0)
        self.stand_in.lose_next_answer(self.PLACE)
        crashed, order_id = self.connector, self.start_order()
        await self.until(lambda: order_id in self.stand_in.orders)
        self.patch(crashed, "trigger_event")  # its task still waits for the answer, but nobody hears of that any more
        self.restore()
        await self.prepare()
        order = self.connector.in_flight_orders[order_id]
        self.assertEqual(BUYING_POWER - Decimal("100.95"), self.available_usd)
        self.assertTrue(await self.read())
        self.assert_found(order)
        self.assertEqual(([self.CREATED], 1), (self.event_names, len(self.sent_orders())))
        await self.until(lambda: not crashed._placing_in_progress)  # nothing of it is left for the next test

    async def test_the_same_report_books_its_fill_once_also_after_a_restart(self):
        order = await self.new_order()
        order_id = order.client_order_id
        self.fill(order, "0.4", "100", fee="0.38")
        for _ in range(3):
            self.assertTrue(await self.read())
        self.assertEqual([self.CREATED, self.FILL], self.event_names)
        self.restore()
        await self.prepare()
        for _ in range(2):
            self.assertTrue(await self.read())
        self.assertEqual([], self.event_names)
        order = self.connector.in_flight_orders[order_id]
        self.assertEqual(Decimal("0.4"), order.executed_amount_base)
        self.fill(order, "0.6", "99", fee="0.56")
        self.assertTrue(await self.read())
        self.assertEqual([self.FILL, self.COMPLETED], self.event_names)
        self.assertEqual([(order_id, Decimal("0.4")), (order_id, Decimal("0.6"))], self.saved_trades())
        fill = self.fills_of(order)[-1]
        self.assertEqual((Decimal(99), Decimal("0.56")), (fill.fill_price, fill.fee.flat_fees[0].amount))


class TestOutage(UnknownOutcomeTestCase):
    async def test_after_429_nothing_is_asked_for_a_while_and_then_the_orders_come_first(self):
        self.patch(RobinhoodExchange, "ORDER_POLL_INTERVAL", 2.0)
        order = await self.order_of_unknown_outcome()
        self.stand_in.refuse_next(self.LIST, 429, "client_error", retry_after="1")
        for _ in range(3):
            self.assertFalse(await self.read())
            self.assertEqual(1, len(self.lists()))
        self.assert_unknown(order)
        await self.until(lambda: not self.connector._has_to_wait)
        self.assertFalse(await self.read())  # without the list of the changes
        self.assertIn("created_at_start", self.lists()[-1])
        self.assert_found(order)
        self.assertTrue(await self.read())
        self.assertIn("updated_at_start", self.lists()[-1])
        self.assertEqual((3, 1), (len(self.lists()), len(self.sent_orders())))

    async def test_an_outage_of_the_exchange_changes_nothing_and_loses_nothing(self):
        known, unknown = await self.new_order(amount="0.5"), await self.order_of_unknown_outcome(amount="0.5")
        self.stand_in.stop()
        for order in (known, unknown):
            self.fill(order, "0.5", "100", fee="0.47")
        before = [order.to_json() for order in (known, unknown)]
        self.assertFalse(await self.read())
        self.assertEqual(before, [order.to_json() for order in (known, unknown)])
        # There is no connection at all. So this one has not left for certain, and is the only one that fails.
        self.assertEqual(OrderState.FAILED, (await self.new_order(amount="0.1")).current_state)
        self.stand_in.start()
        self.assertTrue(await self.read())
        self.assertEqual([OrderState.FILLED] * 2, [order.current_state for order in (known, unknown)])
        self.assertEqual(
            [self.CREATED, self.CREATED, self.FAILURE, *[self.FILL, self.COMPLETED] * 2], self.event_names)
        self.assertEqual(2, len(self.sent_orders()))

    async def test_after_an_hour_of_silence_all_that_came_meanwhile_is_booked_once(self):
        """One order is known, one is there without the connector knowing it, and one has never arrived."""
        clock = self.control_clocks()
        known, unknown = await self.new_order(amount="0.5"), await self.order_of_unknown_outcome(amount="0.5")
        self.stand_in.drop_next_request(self.PLACE, is_closed=True)
        missing = await self.new_order(amount="0.5")
        orders, cost = (known, unknown, missing), Decimal("50.475")
        self.stand_in.hide_order(unknown.client_order_id)
        clock.passed = 5
        self.assertTrue(await self.read())  # the last good pass
        await self.connector._update_balances()
        self.stand_in.hide_order(unknown.client_order_id, seconds=0)

        before = [order.to_json() for order in orders]
        for _ in range(100):  # more than there are requests
            self.stand_in.drop_next_request(self.LIST, is_closed=True)
        for passed in (15, 1800, 3595):
            with self.subTest(passed):
                clock.passed = passed
                self.assertFalse(await self.read())
                self.assertEqual(before, [order.to_json() for order in orders])
                self.assertEqual(BUYING_POWER - 2 * cost, self.available_usd)
        for order, filled_after in ((known, 1700), (unknown, 3590)):
            self.fill(order, "0.5", "100", fee="0.47")
            self.stand_in.orders[order.client_order_id].updated_at = self.now + filled_after
        self.assertEqual([self.CREATED] * 3, self.event_names)

        self.stand_in._faults.clear()
        clock.passed, asked = 3605, len(self.lists())
        self.assertTrue(await self.read())
        # The list goes back to the last good pass and not to the last one, so it has the whole hour.
        since = datetime.fromisoformat(self.lists()[asked]["updated_at_start"]).timestamp()
        self.assertEqual(int(self.now) + 5 - REACH_BACK, since)
        await self.connector._update_balances()
        clock.passed = 3615
        self.assertTrue(await self.read())  # the list goes back a minute, so it shows the later fill once more
        self.assertEqual([OrderState.FILLED] * 2, [order.current_state for order in (known, unknown)])
        self.assert_unknown(missing)
        self.assertEqual(BUYING_POWER - cost, self.available_usd)
        self.assertEqual([self.CREATED] * 3 + [self.FILL, self.COMPLETED] * 2, self.event_names)
        self.assertEqual(
            sorted((order.client_order_id, Decimal("0.5")) for order in (known, unknown)), self.saved_trades())
        self.assertEqual(
            {order.client_order_id: 1 for order in orders}, Counter(sent["client_order_id"] for sent in self.sent_orders()))

    async def test_a_list_without_an_answer_does_not_hold_up_the_other_reads(self):
        self.patch(RobinhoodExchange, "ORDER_POLL_INTERVAL", 1.5)
        order = await self.order_of_unknown_outcome()
        self.stand_in.drop_next_request(self.LIST)
        self.assertFalse(await self.read())
        self.assert_found(order)


class TestSecrets(UnknownOutcomeTestCase):
    async def test_no_log_line_event_or_saved_order_has_a_query_a_header_or_a_body(self):
        """The stand-in puts a key and the number of the account into the text of each error."""
        account = self.dialect.account
        with self.assertLogs(level=1) as logs:
            for status, code, options in (
                (400, "validation_error", {}), (401, "client_error", {}),
                (400, "validation_error", {"is_cut": True, "is_carried_out": True}),
                (429, "client_error", {"is_carried_out": True}), (503, "server_error", {"is_carried_out": True}),
            ):
                self.stand_in.refuse_next(self.PLACE, status, code, **options)
                await self.new_order(amount="0.1")
            self.stand_in.lose_next_answer(self.PLACE, is_closed=True)
            await self.new_order(amount="0.1")
            for wrong in ({"id": None, "client_order_id": account}, {"id": account}):
                self.stand_in.change_next_answer(self.PLACE, **wrong)
                await self.new_order(amount="0.1")
            order = await self.new_order(amount="0.1")
            self.fill(order, "0.05", "100")

            for changes in (
                {"results": [self.row(order, state=account)]}, {"results": [self.row(order, account_number=f"{account}-2")]},
                # Ids that contradict each other are named in the log.
                {"results": [self.row(order, id=account)]}, {"results": [self.row(order, client_order_id=account)]},
                {"results": [self.row(order, id=account, client_order_id=account)]},
                {"results": account}, {"next": f"https://other.invalid/{account}"},
            ):
                self.connector._throttler._task_logs.clear()  # without the real limits, which would make this test wait
                self.stand_in.change_next_answer(self.LIST, **{"next": None, **changes})
                self.assertFalse(await self.read())
            for status, code in ((500, "server_error"), (403, "client_error")):
                self.stand_in.refuse_next(self.LIST, status, code)
                self.assertFalse(await self.read())
            self.stand_in.cut_next_answer(self.LIST)
            self.assertFalse(await self.read())
            await self.connector._update_balances()
            self.assertTrue(await self.read())
        self.assertEqual([], self.stand_in._faults)
        self.assertEqual(Decimal("0.05"), order.executed_amount_base)
        log = "\n".join(logs.output)
        for part in ("Nobody can say whether the exchange has order", "could not be read", "booked with an estimate"):
            self.assertIn(part, log)
        self.assertIn(account, self.stand_in.secrets())
        for text in (log, repr(self.events), json.dumps(self.connector.tracking_states)):
            for secret in self.stand_in.secrets():
                self.assertNotIn(secret, text)
        for request in self.stand_in.requests:  # an order without an id is never asked for by the text that stands for that
            self.assertNotIn(self.UNKNOWN, request.target + request.body.decode("utf-8"))
