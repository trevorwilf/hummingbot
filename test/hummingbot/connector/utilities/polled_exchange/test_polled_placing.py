"""How an order is placed: what is checked and saved before, that it is sent only once, and what each answer means."""

import asyncio
import json
import math
from copy import copy
from dataclasses import replace
from decimal import Decimal, InvalidOperation
from test.hummingbot.connector.utilities.polled_exchange.plain_polled_exchange import PlacingTestCase
from test.hummingbot.connector.utilities.polled_exchange.polled_stand_in import PlainDialect
from unittest.mock import patch

from sqlalchemy import event
from sqlalchemy.exc import OperationalError

from hummingbot.connector.markets_recorder import MarketsRecorder
from hummingbot.connector.utilities.polled_exchange import polled_constants as CONSTANTS
from hummingbot.connector.utilities.polled_exchange.polled_errors import (
    OrderNotSentError,
    PolledAnswerIncompleteError,
    PolledAuthError,
    PolledRefusalError,
)
from hummingbot.connector.utilities.polled_exchange.polled_exchange_base import (
    NoConnectionError,
    PolledExchangeBase,
    PolledOrderTracker,
)
from hummingbot.core.clock import Clock
from hummingbot.core.clock_mode import ClockMode
from hummingbot.core.data_type.common import OrderType, TradeType
from hummingbot.core.data_type.in_flight_order import InFlightOrder, OrderState
from hummingbot.model.order import Order
from hummingbot.model.trade_fill import TradeFill

UNKNOWN = CONSTANTS.UNKNOWN_EXCHANGE_ORDER_ID
PLACE_PATH = PlainDialect.PLACE_PATH


class TestBeforeTheRequest(PlacingTestCase):
    async def assert_not_sent(self, text, *args, error_type="OrderNotSentError", **kwargs):
        """The order fails with this text, everybody hears of it once, and no request has left."""
        sent, failures = len(self.sent_orders()), len(self.failed.event_log)
        order = await self.place(*args, **kwargs)
        self.assertEqual(OrderState.FAILED, order.current_state)
        self.assertEqual(failures + 1, len(self.failed.event_log))
        failure = self.failed.event_log[-1]
        self.assertEqual((order.client_order_id, error_type), (failure.order_id, failure.error_type))
        self.assertIn(text, failure.error_message)
        self.assertEqual(sent, len(self.sent_orders()))
        self.assertNotIn(order.client_order_id, self.connector.in_flight_orders)
        self.assertNotIn(order.client_order_id, self.connector._placing_in_progress)
        return order

    async def assert_refused_before_it_is_saved(self, text, *args, **kwargs):
        """
        As above. The order has never had a hold either, it was in no save on the way, and nobody was asked to send it. So it
        has not waited for the rate limit. After the end the database alone would no longer show that.
        """
        commit, seen = self.connector._commit_tracking_states, []

        def commit_and_look():
            is_written = commit()
            seen.append(self.saved_orders())
            return is_written

        with patch.object(self.connector, "_commit_tracking_states", commit_and_look):
            with patch.object(self.connector, "_send_order") as send_order:
                order = await self.assert_not_sent(text, *args, **kwargs)
        send_order.assert_not_called()
        self.assertNotIn(order.client_order_id, self.connector._holds)  # only a new balance would end one
        self.assertTrue(seen)  # there is a save after the end
        for saved in seen:
            self.assertNotIn(order.client_order_id, saved)
        return order

    async def test_an_order_is_saved_with_its_hold_before_it_is_sent(self):
        send_order, seen, in_progress = self.connector._send_order, [], []

        async def send(order):
            # No assertion in here: the connector takes every error that comes out of here for an unknown outcome.
            seen.append((len(self.sent_orders()), self.saved_orders()[order.client_order_id]))
            in_progress.append(set(self.connector._placing_in_progress))
            exchange_order_id = await send_order(order)
            in_progress.append(set(self.connector._placing_in_progress))
            return exchange_order_id

        self.patch(self.connector, "_send_order", send)
        order = await self.place(TradeType.BUY, "2", "100")
        self.assertEqual(OrderState.OPEN, order.current_state)
        self.assertEqual(self.stand_in.orders[order.client_order_id].exchange_order_id, order.exchange_order_id)
        self.assertEqual(1, len(self.sent_orders()))
        self.assertEqual([{order.client_order_id}] * 2, in_progress)
        [(sent, saved)] = seen
        self.assertEqual(0, sent)
        self.assertEqual((str(OrderState.PENDING_CREATE.value), None), (saved["last_state"], saved["exchange_order_id"]))
        self.assertEqual((Decimal(100), Decimal(2)), (Decimal(saved["price"]), Decimal(saved["amount"])))
        token, amount = saved["polled_hold"]
        self.assertEqual(("USD", Decimal(202)), (token, Decimal(amount)))
        self.assertEqual(set(), self.connector._placing_in_progress)

    async def test_an_order_is_sent_once_with_plain_numbers_that_are_rounded_down(self):
        for trade_type, side in ((TradeType.BUY, "buy"), (TradeType.SELL, "sell")):
            with self.subTest(side):
                order = await self.place(trade_type, "1.00019", "99.999")
                self.assertEqual([{
                    "client_order_id": order.client_order_id, "pair": self.PAIR, "side": side, "type": "limit",
                    "price": "99.99", "amount": "1.0001"}], self.sent_orders(order.client_order_id))
                self.assertEqual((OrderState.OPEN, Decimal("99.99"), Decimal("1.0001")),
                                 (order.current_state, order.price, order.amount))
                self.assertEqual(
                    self.stand_in.orders[order.client_order_id].exchange_order_id, order.exchange_order_id)
        self.assertEqual(2, len(self.created.event_log))
        self.assertEqual([], self.failed.event_log)

    async def test_without_a_recorder_no_request_leaves(self):
        with patch.object(MarketsRecorder, "_shared_instance", None):
            self.assertFalse(self.connector._commit_tracking_states())
            await self.assert_not_sent("could not be saved")
        # One that does not save this connector is as good as none.
        with patch.object(self.recorder, "_markets", [self.new_connector([self.PAIR])]):
            self.assertFalse(self.connector._commit_tracking_states())
            await self.assert_not_sent("could not be saved")
        self.assertTrue(self.connector._commit_tracking_states())
        self.assertEqual(OrderState.OPEN, (await self.place()).current_state)

    async def test_a_failed_write_means_no_request(self):
        open_session = self.sql.get_new_session
        error = OperationalError("INSERT INTO a-statement", {}, Exception("database is locked"))

        def refuse(*_):
            raise error

        def session_that_cannot_commit():
            session = open_session()
            event.listen(session, "before_commit", refuse)
            return session

        for name, get_new_session in (("open", refuse), ("commit", session_that_cannot_commit)):
            with self.subTest(name):
                with patch.object(self.sql, "get_new_session", get_new_session):
                    with self.assertLogs(self.connector.logger(), level="WARNING") as logs:
                        self.assertFalse(self.connector._commit_tracking_states())
                    # Not around the order: the recorder cannot write its failure either, and the shared code for events
                    # logs that error of the recorder with all its text under the name of the connector.
                    await self.assert_not_sent("could not be saved")
                [text] = logs.output  # with the traceback, if there were one
                self.assertIn("The orders could not be saved (OperationalError)", text)
                self.assertNotIn("a-statement", text)
                self.assertNotIn("a-statement", str(self.failed.event_log[-1]))
                self.assertEqual({}, self.saved_orders())
        self.assertEqual({}, self.stand_in.orders)

    async def test_without_a_good_price_of_the_last_seconds_no_request_leaves(self):
        with patch.object(CONSTANTS, "PRICE_MAX_AGE", -1.0):
            await self.assert_not_sent("There is no good price")
        await self.assert_not_sent("There is no good price", trading_pair="NOBODY-USD")
        self.connector._last_quotes.pop(self.PAIR)
        await self.assert_not_sent("There is no good price")
        await self.connector._update_quotes([self.PAIR])
        self.assertEqual(OrderState.OPEN, (await self.place()).current_state)

    async def test_a_price_that_becomes_too_old_during_the_wait_for_the_rate_limit_stops_the_order(self):
        waiting, may_go_on = self.hold_the_rate_limit()
        in_time = self.start_order()
        too_late = self.start_order(amount="20", price="5", trading_pair=self.OTHER_PAIR)
        await self.until(lambda: len(waiting) == 2)
        self.assertEqual({in_time, too_late}, set(self.saved_orders()))
        quotes = self.connector._last_quotes
        quotes[self.OTHER_PAIR] = replace(quotes[self.OTHER_PAIR], asked_at=-math.inf)
        may_go_on.set()
        self.assertEqual(OrderState.OPEN, (await self.outcome_of(in_time)).current_state)
        self.assertEqual(OrderState.FAILED, (await self.outcome_of(too_late)).current_state)
        self.assertEqual([PLACE_PATH] * 2, waiting)
        self.assertEqual([in_time], [body["client_order_id"] for body in self.sent_orders()])
        [failure] = self.failed.event_log
        self.assertEqual((too_late, "OrderNotSentError"), (failure.order_id, failure.error_type))
        self.assertIn("There is no good price", failure.error_message)
        self.assertEqual({in_time}, set(self.saved_orders()))

    async def assert_failed_before_sending(self, order_id, reason):
        self.assertEqual(OrderState.FAILED, (await self.outcome_of(order_id)).current_state)
        failure, = [event for event in self.failed.event_log if event.order_id == order_id]
        self.assertEqual("OrderNotSentError", failure.error_type)
        self.assertIn(reason, failure.error_message)
        self.assertNotIn(order_id, self.connector.in_flight_orders)
        self.assertNotIn(order_id, self.connector._placing_in_progress)
        self.assertNotIn(order_id, self.saved_orders())
        self.assertEqual([], self.sent_orders(order_id))

    async def test_a_stop_before_the_placing_task_runs_leaves_no_order(self):
        waiting, may_go_on = self.hold_the_rate_limit()
        orders = [self.start_order(side) for side in (TradeType.BUY, TradeType.SELL)]
        self.assertEqual({}, self.connector.in_flight_orders)
        await self.connector.stop_network()
        may_go_on.set()
        for order_id in orders:
            self.assertIs(OrderState.FAILED, (await self.outcome_of(order_id)).current_state)
            self.assertNotIn(order_id, self.saved_orders())  # a restart would bring it back as one of unknown outcome
        self.assertEqual([], waiting)
        self.assertEqual(([], [], {}), (self.sent_orders(), self.created.event_log, self.stand_in.orders))

    async def test_a_stop_during_the_wait_refuses_only_the_orders_from_before_it(self):
        waiting, may_go_on = self.hold_the_rate_limit()
        old = self.start_order(TradeType.SELL)
        await self.until(lambda: waiting)
        self.assertIn(old, self.saved_orders())
        await self.connector.stop_network()
        await self.connector._update_quotes([self.PAIR])
        await self.connector._update_balances()
        new = self.start_order(TradeType.SELL)
        await self.until(lambda: len(waiting) == 2)
        may_go_on.set()
        await self.assert_failed_before_sending(old, "network of the connector has stopped")
        self.assertEqual(OrderState.OPEN, (await self.outcome_of(new)).current_state)
        self.assertEqual([new], [body["client_order_id"] for body in self.sent_orders()])
        self.assertEqual({new}, set(self.saved_orders()))

    async def test_a_stop_after_sending_does_not_discard_the_answer(self):
        may_arrive = self.hold_the_answers()
        order_id = self.start_order()
        await self.until(lambda: order_id in self.answered)
        await self.connector.stop_network()
        may_arrive.set()
        order = await self.outcome_of(order_id)
        self.assertEqual(OrderState.OPEN, order.current_state)
        self.assertEqual(self.stand_in.orders[order_id].exchange_order_id, order.exchange_order_id)
        self.assertEqual(1, len(self.sent_orders(order_id)))
        self.assertEqual([], self.failed.event_log)

    async def test_an_order_removed_during_the_wait_is_never_sent_or_restored(self):
        waiting, may_go_on = self.hold_the_rate_limit()
        order_id = self.start_order()
        await self.until(lambda: waiting)
        self.assertIn(order_id, self.saved_orders())
        self.connector.stop_tracking_order(order_id)
        self.assertIn(order_id, self.connector._order_tracker.cached_orders)
        self.assertIn(order_id, self.connector._placing_in_progress)
        may_go_on.set()
        await self.until(lambda: order_id not in self.connector._placing_in_progress)
        self.assertEqual(([], {}, {}), (self.sent_orders(), self.stand_in.orders, self.saved_orders()))
        await self.restart()
        self.assertEqual({}, self.connector.in_flight_orders)

    async def test_an_equal_order_under_the_same_id_cannot_let_the_request_leave(self):
        waiting, may_go_on = self.hold_the_rate_limit()
        order_id = self.start_order()
        await self.until(lambda: waiting)
        active = self.connector._order_tracker.active_orders
        original = active[order_id]
        replacement = active[order_id] = copy(original)
        self.assertEqual(original, replacement)
        self.assertIsNot(original, replacement)
        may_go_on.set()
        await self.until(lambda: order_id not in self.connector._placing_in_progress)
        self.assertEqual([], self.sent_orders())
        self.assertIs(replacement, active[order_id])
        self.assertTrue(replacement.is_pending_create)
        self.assertEqual([], self.failed.event_log)

    async def test_a_failed_balance_read_during_the_wait_refuses_the_order_despite_enough_funds(self):
        waiting, may_go_on = self.hold_the_rate_limit()
        order_id = self.start_order()
        await self.until(lambda: waiting)
        self.assertIn(order_id, self.saved_orders())
        self.stand_in.refuse_next(PlainDialect.BALANCES_PATH, 500, "INTERNAL")
        with self.assertRaises(PolledRefusalError):
            await self.connector._update_balances()
        self.assertFalse(self.connector._are_balances_good)
        self.assertEqual(Decimal(799), self.connector.get_available_balance("USD"))
        may_go_on.set()
        await self.assert_failed_before_sending(order_id, "last request for the balances has failed")
        self.assertEqual([], self.sent_orders())
        await self.connector._update_balances()
        self.assertEqual(Decimal(900), self.connector.get_available_balance("USD"))
        self.assertEqual(OrderState.OPEN, (await self.place()).current_state)

    async def test_a_good_balance_read_after_a_failure_during_the_wait_counts(self):
        waiting, may_go_on = self.hold_the_rate_limit()
        order_id = self.start_order()
        await self.until(lambda: waiting)
        self.stand_in.refuse_next(PlainDialect.BALANCES_PATH, 500, "INTERNAL")
        with self.assertRaises(PolledRefusalError):
            await self.connector._update_balances()
        await self.connector._update_balances()
        may_go_on.set()
        self.assertEqual(OrderState.OPEN, (await self.outcome_of(order_id)).current_state)
        self.assertEqual(1, len(self.sent_orders(order_id)))

    async def test_a_failed_read_before_sell_does_not_hide_a_second_failure_during_the_wait(self):
        async def fail_balance_read():
            self.stand_in.refuse_next(PlainDialect.BALANCES_PATH, 500, "INTERNAL")
            with self.assertRaises(PolledRefusalError):
                await self.connector._update_balances()
            self.assertFalse(self.connector._are_balances_good)

        await fail_balance_read()
        waiting, may_go_on = self.hold_the_rate_limit()
        order_id = self.start_order(TradeType.SELL)
        await self.until(lambda: waiting)
        self.assertIn(order_id, self.saved_orders())
        await fail_balance_read()
        self.assertEqual(Decimal(1), self.connector.get_available_balance("COIN"))
        may_go_on.set()
        await self.assert_failed_before_sending(order_id, "last request for the balances has failed")
        self.assertEqual({}, self.stand_in.orders)

    async def test_the_key_and_the_rules_are_checked_once_more_after_that_wait(self):
        async def refuse_the_key():
            self.stand_in.refuse_next(PlainDialect.BALANCES_PATH, *PlainDialect.BAD_SIGNATURE)
            with self.assertRaises(PolledAuthError):
                await self.connector._update_balances()

        async def change_the_step():
            self.connector._trading_rules[self.PAIR].min_base_amount_increment = Decimal("0.3")

        async def take_the_rule_away():
            self.connector._trading_rules.pop(self.PAIR)

        async def make_the_step_useless():
            self.connector._trading_rules[self.PAIR].min_base_amount_increment = Decimal(0)

        async def allow_no_limit_orders():
            self.connector._trading_rules[self.PAIR].supports_limit_orders = False

        for change, text in (
                (refuse_the_key, "refuses the key"), (change_the_step, "no longer fit the steps"),
                (take_the_rule_away, "There is no trading rule"), (make_the_step_useless, "could not be checked once more"),
                (allow_no_limit_orders, "does not allow limit orders")):
            with self.subTest(change.__name__):
                await self.connector._update_trading_rules()
                await self.connector._update_balances()
                waiting, may_go_on = self.hold_the_rate_limit()
                order_id = self.start_order()
                await self.until(lambda: waiting)
                await change()
                may_go_on.set()
                self.assertEqual(OrderState.FAILED, (await self.outcome_of(order_id)).current_state)
                failure = self.failed.event_log[-1]
                self.assertEqual((order_id, "OrderNotSentError"), (failure.order_id, failure.error_type))
                self.assertIn(text, failure.error_message)
                self.assertNotIn(order_id, self.saved_orders())
        self.assertEqual([], self.sent_orders())

    async def test_an_end_that_the_tracker_hears_of_during_that_wait_changes_nothing(self):
        """No report says it, and the exchange has not refused the order either. So it is sent, and it is open."""
        waiting, may_go_on = self.hold_the_rate_limit()
        order_id = self.start_order()
        await self.until(lambda: waiting)
        for end in (OrderState.CANCELED, OrderState.FILLED, OrderState.FAILED):
            await self.update(order_id, end)
        self.assertTrue(self.connector.in_flight_orders[order_id].is_pending_create)
        may_go_on.set()
        self.assertEqual(OrderState.OPEN, (await self.outcome_of(order_id)).current_state)
        self.assertEqual(([order_id], 1), (list(self.saved_orders()), len(self.sent_orders(order_id))))
        self.assertEqual((1, 0), (len(self.created.event_log), len(self.failed.event_log)))

    async def test_an_order_that_is_given_up_during_that_wait_has_failed(self):
        """Its request has not left, so nothing about it is unknown. Kept as open it could hold its funds for ever."""
        for is_cancelled, timeout in ((True, 20.0), (False, 0.3)):
            with self.subTest(is_cancelled=is_cancelled):
                self.patch(CONSTANTS, "PLACE_ORDER_TIMEOUT", timeout)
                waiting, may_go_on = self.hold_the_rate_limit()
                order_id = f"given-up-{is_cancelled}"
                placing = asyncio.ensure_future(self.connector._create_order(
                    trade_type=TradeType.BUY, order_id=order_id, trading_pair=self.PAIR, amount=Decimal(1),
                    order_type=OrderType.LIMIT, price=Decimal(100)))
                await self.until(lambda: waiting)
                self.assertIn(order_id, self.saved_orders())
                if is_cancelled:
                    placing.cancel()
                self.assertEqual(OrderState.FAILED, (await self.outcome_of(order_id)).current_state)
                self.assertTrue(placing.done())
                may_go_on.set()
                failure = self.failed.event_log[-1]
                self.assertEqual((order_id, "OrderNotSentError"), (failure.order_id, failure.error_type))
                self.assertIn("before its request had left", failure.error_message)
                self.assertNotIn(order_id, self.saved_orders())
                await self.connector._update_balances()
                self.assertEqual({}, self.connector._holds)
        self.assertEqual(2, len(self.failed.event_log))
        self.assertEqual([], self.created.event_log)
        self.assertEqual([], self.sent_orders())

    async def test_a_request_that_goes_on_by_itself_does_not_leave_once_its_order_was_given_up(self):
        """An exchange class can have started a task of its own. Here its wait ends just before the order is reported."""
        self.patch(CONSTANTS, "PLACE_ORDER_TIMEOUT", 0.3)
        waiting, may_go_on = self.hold_the_rate_limit()
        send_order, on_order_failure, sending = self.connector._send_order, self.connector._on_order_failure, []

        async def send(order):
            sending.append(asyncio.ensure_future(send_order(order)))
            return await asyncio.shield(sending[0])

        def fail(*args, **kwargs):
            may_go_on.set()
            on_order_failure(*args, **kwargs)

        self.patch(self.connector, "_send_order", send)
        self.patch(self.connector, "_on_order_failure", fail)
        order = await self.place()
        self.assertEqual([PLACE_PATH], waiting)
        with self.assertRaisesRegex(OrderNotSentError, "has ended"):
            await sending[0]
        self.assertEqual(OrderState.FAILED, order.current_state)
        self.assertEqual([], self.sent_orders())

    async def test_once_the_order_has_left_no_later_request_can_say_that_it_was_not_sent(self):
        """An exchange class may ask for something else after the placing. Here the price is too old by then."""
        send_order = self.connector._send_order

        async def send(order):
            exchange_order_id = await send_order(order)
            with patch.object(CONSTANTS, "PRICE_MAX_AGE", -1.0):
                await self.connector._api_get(path_url=PlainDialect.PAIRS_PATH)
            return exchange_order_id

        self.patch(self.connector, "_send_order", send)
        order = await self.place()
        self.assertEqual(
            (OrderState.OPEN, self.stand_in.orders[order.client_order_id].exchange_order_id),
            (order.current_state, order.exchange_order_id))

    async def test_an_order_that_was_refused_here_is_not_saved_with_the_next_one(self):
        """It is still tracked when the next one is saved, because its end is reported a moment later."""
        send_order, seen = self.connector._send_order, []

        async def send(order):
            seen.append((set(self.connector.in_flight_orders), set(self.saved_orders())))
            return await send_order(order)

        self.patch(self.connector, "_send_order", send)
        for name, trade_type, amount, price in (
                ("before it is tracked", TradeType.BUY, "1", "-1"), ("by _place_order", TradeType.SELL, "9", "100")):
            with self.subTest(name):
                seen.clear()
                refused, placed = self.start_order(trade_type, amount, price), self.start_order(amount="0.1")
                self.assertEqual(OrderState.FAILED, (await self.outcome_of(refused)).current_state)
                self.assertEqual(OrderState.OPEN, (await self.outcome_of(placed)).current_state)
                [(tracked, saved)] = seen
                self.assertLessEqual({refused, placed}, tracked)
                self.assertIn(placed, saved)
                self.assertNotIn(refused, saved)
                self.assertNotIn(refused, self.saved_orders())
                self.assertEqual(set(), self.connector._refused_orders)

    async def test_only_the_order_types_of_the_exchange_are_sent(self):
        for order_type in (OrderType.MARKET, OrderType.LIMIT_MAKER):
            with self.subTest(order_type):
                await self.assert_not_sent("is not in the list of supported order types", order_type=order_type)

    async def test_no_order_is_sent_for_a_pair_whose_rule_does_not_allow_limit_orders(self):
        self.connector._trading_rules[self.PAIR].supports_limit_orders = False
        for trade_type in (TradeType.BUY, TradeType.SELL):
            with self.subTest(trade_type):
                await self.assert_refused_before_it_is_saved("COIN-USD does not allow limit orders", trade_type)
        self.assertEqual({}, self.saved_orders())
        order = await self.place(amount="20", price="5", trading_pair=self.OTHER_PAIR)
        self.assertEqual(OrderState.OPEN, order.current_state)
        await self.connector._update_trading_rules()
        self.assertEqual(OrderState.OPEN, (await self.place()).current_state)

    async def test_an_order_against_the_trading_rules_is_not_sent(self):
        for text, amount, price in (
                ("lower than minimum order size", "0.0009", "10000"),
                ("lower than minimum order size", "0.00001", "1000000"),
                ("lower than minimum order size", "1E-400", "100"),  # as a float it is zero, like what has filled of it
                ("lower than minimum notional size", "0.0099", "100"),
                ("lower than the price step", "1000", "0.009"),
                ("numbers above zero", "0", "100"),
                ("numbers above zero", "-1", "100"),
                ("numbers above zero", "NaN", "100"),
                ("numbers above zero", "Infinity", "100"),
                ("numbers above zero", "1", "0"),
                ("numbers above zero", "1", "NaN"),
                ("numbers above zero", "1", None)):
            with self.subTest(amount=amount, price=price):
                await self.assert_not_sent(text, TradeType.BUY, amount, price)
        self.connector._trading_rules[self.PAIR].max_order_size = Decimal(5)
        await self.assert_not_sent("higher than maximum order size", TradeType.BUY, "6", "100")
        self.connector._trading_rules.pop(self.PAIR)
        await self.assert_not_sent("There is no trading rule")
        self.assertEqual({}, self.stand_in.orders)
        self.assertEqual({}, self.saved_orders())

    async def test_no_new_order_is_sent_while_the_exchange_refuses_the_key(self):
        secret, self.stand_in.dialect.secret = self.stand_in.dialect.secret, "FAKE-SECRET-another-one"
        with self.assertRaises(PolledAuthError):
            await self.connector._update_balances()
        await self.assert_not_sent("refuses the key")
        self.stand_in.dialect.secret = secret
        await self.connector._update_balances()
        self.assertEqual(OrderState.OPEN, (await self.place()).current_state)

    async def test_without_a_connection_the_order_was_not_sent(self):
        self.stand_in.stop()
        await self.assert_not_sent("There is no connection to the exchange", error_type="NoConnectionError")

    async def test_an_order_that_is_not_rounded_or_not_tracked_is_not_sent(self):
        for amount, text in (("1.00019", "not rounded"), ("1.0001", "not tracked")):
            with self.subTest(text), self.assertRaisesRegex(OrderNotSentError, text):
                await self.connector._place_order(
                    "an-id", self.PAIR, Decimal(amount), TradeType.BUY, OrderType.LIMIT, Decimal(100))
        self.assertEqual([], self.sent_orders())

    async def test_an_order_that_could_not_be_brought_back_is_not_sent(self):
        """
        The clock of the bot can let go of the connector before the task that places the order begins. Then the creation time
        of the order is no number. It would be saved as null, and not come back as it is.
        """
        for is_let_go in (True, False):
            with self.subTest(is_let_go=is_let_go):
                self.connector._set_current_timestamp(self.now)
                with Clock(ClockMode.REALTIME) as clock:
                    clock.add_iterator(self.connector)
                    order_id = self.start_order()
                    if is_let_go:
                        clock.remove_iterator(self.connector)
                        self.assertTrue(math.isnan(self.connector.current_timestamp))
                    order = await self.outcome_of(order_id)
                self.assertEqual(int(not is_let_go), len(self.sent_orders(order_id)))
                self.assertEqual(OrderState.FAILED if is_let_go else OrderState.OPEN, order.current_state)
                self.assertEqual(not is_let_go, order_id in self.connector._holds)
                self.assertEqual(not is_let_go, order_id in self.saved_orders())
        [failure] = self.failed.event_log
        self.assertEqual("OrderNotSentError", failure.error_type)
        self.assertIn("could not be brought back after a restart", failure.error_message)
        await self.restart()
        self.assertEqual({}, self.connector._damaged_orders)
        self.assertEqual([order_id], list(self.connector.in_flight_orders))

    async def test_an_order_that_the_loader_does_not_take_is_not_sent(self):
        """
        JSON can say everything in this one, and nothing in it is missing. But the loader rounds what is open of an order to
        eight decimals, and with 21 digits before the point that is more than the 28 digits of a Decimal.
        """
        self.stand_in.set_balance("COIN", "1E21", "1E21")
        await self.connector._update_balances()
        order = await self.assert_refused_before_it_is_saved(
            "could not be brought back after a restart", TradeType.SELL, "1E20")
        self.assertEqual({}, self.saved_orders())
        saved_order = order.to_json()
        self.assertEqual(saved_order, json.loads(json.dumps(saved_order, allow_nan=False)))
        with self.assertRaises(InvalidOperation):
            InFlightOrder.from_json(saved_order)
        self.assertEqual(OrderState.OPEN, (await self.place(TradeType.SELL)).current_state)

    async def test_an_order_that_the_recorder_has_no_room_for_is_not_sent(self):
        """
        It writes whole millionths into 64 bits. A fill of such an order would not be booked, so the order could stay open for
        ever. The largest numbers that fit are sent, and the recorder has them.
        """
        self.stand_in.set_balance("COIN", "1E14", "1E14")
        await self.connector._update_balances()
        for amount, price in (("1", "9223372036854.78"), ("1", "1E+18"), ("9223372036854.7759", "100")):
            with self.subTest(amount=amount, price=price):
                await self.assert_refused_before_it_is_saved("too large to be recorded", TradeType.SELL, amount, price)
        self.assertEqual(({}, {}), (self.saved_orders(), self.stand_in.orders))
        for amount, price in (("1", "9223372036854.77"), ("9223372036854.7758", "100")):
            with self.subTest(amount=amount, price=price):
                order = await self.place(TradeType.SELL, amount, price)
                self.assertEqual(OrderState.OPEN, order.current_state)
                with self.sql.get_new_session() as session:
                    row = session.get(Order, order.client_order_id)
                    self.assertEqual((Decimal(amount), Decimal(price)), (row.amount, row.price))

    async def test_an_order_with_something_that_cannot_be_written_is_not_sent(self):
        """
        JSON has no Decimal. It has lists, half a character and the character zero, but the recorder writes the id of the
        controller into a column of its own too, with the order and with each fill, and not every database takes these there.
        Two halves that follow each other are one character once they were read from JSON, but not in the order that is
        recorded.
        """
        for controller_id in (Decimal(1), ["a-list"], "half-\ud800", "halves-\ud83d\ude00", "zero-\x00", "\\\x00"):
            with self.subTest(controller_id=repr(controller_id)):
                failures = len(self.failed.event_log)
                order_id = self.start_order()
                self.connector.set_order_provenance(order_id, controller_id=controller_id)
                self.assertEqual(OrderState.FAILED, (await self.outcome_of(order_id)).current_state)
                self.assertEqual(failures + 1, len(self.failed.event_log))
                failure = self.failed.event_log[-1]
                self.assertEqual((order_id, "OrderNotSentError"), (failure.order_id, failure.error_type))
                self.assertIn("could not be brought back after a restart", failure.error_message)
                self.assertEqual(([], {}, {}), (self.sent_orders(), self.connector._holds, self.saved_orders()))
        # Every other text is fine, and the recorder has it. Also one that only looks like the JSON of one of those above.
        for controller_id in ("pr\u00fcfung-\u4ef7-\U0001f600", "\\u0000", "a-\\\\u0000", "\\ud800"):
            with self.subTest(controller_id=controller_id):
                order_id = self.start_order()
                self.connector.set_order_provenance(order_id, controller_id=controller_id)
                self.assertEqual(OrderState.OPEN, (await self.outcome_of(order_id)).current_state)
                with self.sql.get_new_session() as session:
                    self.assertEqual(controller_id, session.get(Order, order_id).controller_id)

    async def test_an_order_that_is_saved_already_gets_only_ids_that_are_recorded_and_saved_with_it(self):
        """
        Here the ids of the controller and the executor come while the order waits for the rate limit, and once more when it
        is open. Its creation and its fills are recorded with the ids that it has by then.
        """
        names = ("controller_id", "executor_id", "level_id", "bot_run_id")
        first, second = ({name: f"{name}-{number}" for name in names} for number in (1, 2))
        waiting, may_go_on = self.hold_the_rate_limit()
        order_id = self.start_order()
        self.connector.set_order_provenance(order_id, **first)
        await self.until(lambda: waiting)
        order = self.connector.in_flight_orders[order_id]

        def assert_ids(expected):
            saved = self.saved_orders()[order_id]
            self.assertEqual(expected, {name: getattr(order, name) for name in names})
            self.assertEqual(expected, {name: saved[name] for name in names})

        def assert_kept(expected, new):
            with self.assertLogs(self.connector.logger(), level="WARNING") as logs:
                self.connector.set_order_provenance(order_id, **new)
            [text] = logs.output
            self.assertIn(f"Order {order_id} keeps the ids", text)
            assert_ids(expected)

        assert_ids(first)
        for name in names:
            for wrong in ("half-\ud800", "zero-\x00", ["a-list"], Decimal(1)):
                with self.subTest(name=name, wrong=repr(wrong)):
                    assert_kept(first, {**second, name: wrong})
        with self.subTest("they cannot be saved"), patch.object(MarketsRecorder, "_shared_instance", None):
            assert_kept(first, second)
        self.connector.set_order_provenance(order_id, **second)
        assert_ids(second)
        self.assertEqual([], self.sent_orders())  # so they were saved before the order has left
        may_go_on.set()
        self.assertEqual(OrderState.OPEN, (await self.outcome_of(order_id)).current_state)
        assert_kept(second, {**first, "controller_id": "half-\ud800"})
        self.fill(order, "0.25")
        self.assertEqual({}, self.recorder._missed_records)
        with self.sql.get_new_session() as session:
            for record in (session.get(Order, order_id), session.query(TradeFill).one()):
                self.assertEqual(
                    [second[name] for name in names[:3]], [getattr(record, name) for name in names[:3]])
        self.assertEqual(1, len(self.sent_orders(order_id)))
        await self.restart()
        self.assertEqual({}, self.connector._damaged_orders)
        order = self.connector.in_flight_orders[order_id]
        assert_ids(second)

    async def test_a_connector_that_says_nothing_about_placing_sends_nothing(self):
        with self.assertRaises(OrderNotSentError):
            await PolledExchangeBase._send_order(self.connector, None)
        refusal = PolledRefusalError(400, "NOT_ENOUGH_FUNDS", "made up")
        self.assertFalse(PolledExchangeBase._is_place_refusal(self.connector, refusal))


class TestTheOutcome(PlacingTestCase):
    def assert_unknown(self, order, is_on_exchange=True):
        """The order is reported as open, stays tracked and saved with its hold, and was sent once."""
        order_id = order.client_order_id
        self.assertEqual((OrderState.OPEN, UNKNOWN), (order.current_state, order.exchange_order_id))
        self.assertIs(order, self.connector.in_flight_orders.get(order_id))
        self.assertIn(order_id, [created.order_id for created in self.created.event_log])
        self.assertEqual([], self.failed.event_log)
        self.assertIn(order_id, self.connector._holds)
        self.assertNotIn(order_id, self.connector._placing_in_progress)
        saved = self.saved_orders()[order_id]
        self.assertEqual(UNKNOWN, saved["exchange_order_id"])
        self.assertIn("polled_hold", saved)
        self.assertEqual(1, len(self.sent_orders(order_id)))
        self.assertEqual(is_on_exchange, order_id in self.stand_in.orders)

    async def test_each_refusal_of_the_list_fails_the_order(self):
        self.assertEqual(4, len(PlainDialect.PLACE_REFUSALS))
        for status, code in PlainDialect.PLACE_REFUSALS:
            with self.subTest(code):
                self.stand_in.refuse_next(PLACE_PATH, status, code)
                order = await self.place()
                self.assertEqual(OrderState.FAILED, order.current_state)
                failure = self.failed.event_log[-1]
                self.assertEqual((order.client_order_id, "PolledRefusalError"), (failure.order_id, failure.error_type))
                self.assertIn(f"HTTP {status}, code {code}", failure.error_message)
                self.assertEqual(1, len(self.sent_orders(order.client_order_id)))
                self.assertNotIn(order.client_order_id, self.connector.in_flight_orders)
                self.assertNotIn(order.client_order_id, self.saved_orders())
                if status == 401:
                    self.assertFalse(self.connector.status_dict["account_balance"])
                    await self.connector._update_balances()
        self.assertEqual(4, len(self.failed.event_log))
        self.assertEqual([], self.created.event_log)

    async def test_an_answer_that_is_not_in_the_list_is_unknown(self):
        for status, code in (
                (400, "SOMETHING_NEW"), (401, "TIMESTAMP_EXPIRED"), (404, "NOT_ENOUGH_FUNDS"), (422, "SOMETHING_NEW"),
                (429, "TOO_MANY"), (500, "INTERNAL"), (503, "BUSY")):
            for is_carried_out in (False, True):
                with self.subTest(status=status, code=code, is_carried_out=is_carried_out):
                    self.stand_in.refuse_next(PLACE_PATH, status, code, is_carried_out=is_carried_out)
                    self.assert_unknown(await self.place(amount="0.1"), is_on_exchange=is_carried_out)
                    if status == 401:
                        self.assertFalse(self.connector.status_dict["account_balance"])
                        await self.connector._update_balances()

    async def test_an_error_of_the_server_is_unknown_even_if_the_list_has_it(self):
        self.patch(PlainDialect, "PLACE_REFUSALS", ((503, "BUSY"),))
        self.stand_in.refuse_next(PLACE_PATH, 503, "BUSY", is_carried_out=True)
        self.assert_unknown(await self.place())

    async def test_a_refusal_that_was_cut_is_unknown_even_if_its_code_is_still_there(self):
        for status, code in PlainDialect.PLACE_REFUSALS:
            with self.subTest(code):
                text = json.dumps(self.stand_in.dialect.refusal(status, code)[1])
                self.assertIn(f'"code": "{code}"', text[:len(text) // 2])
                self.stand_in.refuse_next(PLACE_PATH, status, code, is_carried_out=True, is_cut=True)
                self.assert_unknown(await self.place(amount="0.1"))
                if status == 401:
                    self.assertFalse(self.connector.status_dict["account_balance"])
                    await self.connector._update_balances()

    async def test_a_redirect_is_unknown_and_does_not_send_the_order_once_more(self):
        for status in (301, 302, 303, 307, 308):
            with self.subTest(status):
                self.stand_in.redirect_next(PLACE_PATH, status)
                self.assert_unknown(await self.place(amount="0.1"), is_on_exchange=False)
        self.assertEqual(["POST"] * 5, [request.method for request in self.stand_in.requests_for(PLACE_PATH)])

    async def test_an_id_that_the_exchange_has_already_is_unknown(self):
        """The order that is there can be this one."""
        self.patch(self.connector, "_new_client_order_id", return_value="the-same-id")
        self.stand_in.place_order("the-same-id", self.PAIR, "buy", "limit", "100", "1")
        self.assert_unknown(await self.place())
        self.assertEqual(1, len(self.stand_in.orders))

    async def test_a_lost_answer_leaves_the_order_open_with_its_hold(self):
        self.patch(CONSTANTS, "PLACE_ORDER_TIMEOUT", 1.0)
        for fault in ({}, {"is_closed": True}, {"has_headers": True}, {"has_headers": True, "is_closed": True}):
            with self.subTest(**fault):
                self.stand_in.lose_next_answer(PLACE_PATH, **fault)
                self.assert_unknown(await self.place())
        self.assertEqual(4, len(self.stand_in.orders))

    async def test_a_request_that_the_exchange_did_not_carry_out_is_unknown_too(self):
        self.patch(CONSTANTS, "PLACE_ORDER_TIMEOUT", 1.0)
        for is_closed in (False, True):
            with self.subTest(is_closed=is_closed):
                self.stand_in.drop_next_request(PLACE_PATH, is_closed=is_closed)
                self.assert_unknown(await self.place(), is_on_exchange=False)

    async def test_an_answer_that_cannot_be_used_is_unknown(self):
        self.stand_in.cut_next_answer(PLACE_PATH)
        self.assert_unknown(await self.place())
        for changes in ({"order_id": None}, {"order_id": ""}, {"order_id": " "}, {"order_id": UNKNOWN}, {"order_id": 7},
                        {"order_id": " E-1"}, {"order_id": "E-1 "}, {"client_order_id": "another"}):
            with self.subTest(**changes):
                self.stand_in.change_next_answer(PLACE_PATH, **changes)
                self.assert_unknown(await self.place(amount="0.1"))

    async def test_a_cancelled_task_leaves_the_order_open(self):
        self.stand_in.lose_next_answer(PLACE_PATH)
        placing = asyncio.ensure_future(self.connector._create_order(
            trade_type=TradeType.BUY, order_id="an-id", trading_pair=self.PAIR, amount=Decimal(1),
            order_type=OrderType.LIMIT, price=Decimal(100)))
        await self.until(lambda: self.stand_in.orders)
        placing.cancel()
        self.assert_unknown(await self.outcome_of("an-id"))
        self.assertTrue(placing.done())

    async def test_the_exchange_never_gets_the_same_order_twice(self):
        self.patch(CONSTANTS, "PLACE_ORDER_TIMEOUT", 1.0)
        self.stand_in.refuse_next(PLACE_PATH, 503, "BUSY")
        self.stand_in.refuse_next(PLACE_PATH, 429, "TOO_MANY", retry_after="0")
        self.stand_in.drop_next_request(PLACE_PATH, is_closed=True)
        self.stand_in.lose_next_answer(PLACE_PATH)
        orders = [await self.place(amount="0.1") for _ in range(5)]
        for _ in range(3):
            await self.connector._status_polling_loop_fetch_updates()
        await asyncio.sleep(0.3)
        self.assertEqual(
            [order.client_order_id for order in orders], [body["client_order_id"] for body in self.sent_orders()])
        self.assertEqual(4, sum(order.exchange_order_id == UNKNOWN for order in orders))

    async def test_no_error_after_the_placing_was_answered_says_that_there_is_no_order(self):
        """An exchange class may ask for something else then. Each of these errors would prove it for the placing itself."""
        send_order, steps = self.connector._send_order, []

        async def send(order):
            exchange_order_id = await send_order(order)
            await steps[-1]()
            return exchange_order_id

        async def ask():
            await self.connector._api_get(path_url=PlainDialect.PAIRS_PATH)

        async def ask_without_a_connection():
            self.stand_in.stop()
            try:
                await ask()
            finally:
                self.stand_in.start()

        async def ask_and_be_refused():
            self.stand_in.refuse_next(PlainDialect.PAIRS_PATH, 400, "NOT_ENOUGH_FUNDS")
            await ask()

        async def fail_to_sign():
            with patch.object(self.connector._auth, "rest_authenticate", side_effect=PolledAuthError("made up")):
                await self.connector._api_get(path_url=PlainDialect.BALANCES_PATH, is_auth_required=True)

        async def refuse_here():
            raise OrderNotSentError("made up")

        self.patch(self.connector, "_send_order", send)
        self.patch(self.connector, "_is_place_refusal", return_value=True)
        for step, error in (
                (ask_without_a_connection, "NoConnectionError"), (ask_and_be_refused, "HTTP 400, code NOT_ENOUGH_FUNDS"),
                (fail_to_sign, "made up"), (refuse_here, "OrderNotSentError")):
            with self.subTest(step.__name__):
                steps.append(step)
                with self.assertLogs(self.connector.logger(), level="WARNING") as logs:
                    self.assert_unknown(await self.place(amount="0.1"))
                self.assertIn(error, "\n".join(logs.output))

    async def test_a_request_before_the_placing_does_not_change_what_a_refusal_means(self):
        send_order = self.connector._send_order

        async def send(order):
            await self.connector._api_get(path_url=PlainDialect.PAIRS_PATH)
            return await send_order(order)

        self.patch(self.connector, "_send_order", send)
        self.stand_in.refuse_next(PLACE_PATH, 400, "NOT_ENOUGH_FUNDS")
        order = await self.place()
        self.assertEqual(OrderState.FAILED, order.current_state)
        self.assertEqual("PolledRefusalError", self.failed.event_log[-1].error_type)
        self.assertEqual(1, len(self.sent_orders(order.client_order_id)))
        order = await self.place()
        self.assertEqual(self.stand_in.orders[order.client_order_id].exchange_order_id, order.exchange_order_id)

    async def test_which_errors_prove_that_there_is_no_order(self):
        is_unknown = self.connector._is_creation_outcome_unknown
        for error in (OrderNotSentError("a"), NoConnectionError("a"), PolledRefusalError(400, "NOT_ENOUGH_FUNDS", "a")):
            with self.subTest(repr(error)):
                self.assertFalse(is_unknown(error))
        never_known = (
            PolledRefusalError(500, "NOT_ENOUGH_FUNDS", "a"), PolledAnswerIncompleteError("a"), asyncio.TimeoutError(),
            asyncio.CancelledError(), ConnectionError(), ValueError(), KeyError("a"))
        for error in (*never_known, PolledRefusalError(400, "SOMETHING_NEW", "a"), PolledAuthError("a")):
            with self.subTest(repr(error)):
                self.assertTrue(is_unknown(error))
        # A hook that says yes to everything is asked only about the two errors that are answers of the exchange.
        self.patch(self.connector, "_is_place_refusal", return_value=True)
        self.assertEqual([True] * len(never_known), [is_unknown(error) for error in never_known])
        self.assertFalse(is_unknown(PolledAuthError("a")))

    async def test_no_log_line_and_no_event_has_a_header_or_the_body_of_an_answer(self):
        self.patch(CONSTANTS, "PLACE_ORDER_TIMEOUT", 1.0)
        with self.assertLogs(level=1) as logs:
            self.stand_in.refuse_next(PLACE_PATH, 400, "NOT_ENOUGH_FUNDS")
            await self.place()
            self.stand_in.refuse_next(PLACE_PATH, 503, "BUSY")
            await self.place()
            self.stand_in.cut_next_answer(PLACE_PATH)
            await self.place()
            self.stand_in.lose_next_answer(PLACE_PATH)
            await self.place()
        text = "\n".join((*logs.output, *(str(failure) for failure in self.failed.event_log)))
        self.assertEqual(3, text.count("Nobody can say whether the exchange has order"))
        self.assertIn("HTTP 400, code NOT_ENOUGH_FUNDS", text)
        for secret in self.stand_in.secrets():
            self.assertNotIn(secret, text)


class TestTheOrderTracker(PlacingTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.tracker = self.connector._order_tracker

    async def place_with_unknown_outcome(self):
        self.stand_in.refuse_next(PLACE_PATH, 503, "BUSY", is_carried_out=True)
        order = await self.place()
        self.assertEqual(UNKNOWN, order.exchange_order_id)
        return order

    async def test_the_connector_uses_it(self):
        self.assertIsInstance(self.tracker, PolledOrderTracker)

    async def test_a_late_placing_answer_does_not_set_a_partially_filled_order_back_to_open(self):
        may_arrive = self.hold_the_answers()
        order_id = self.start_order()
        await self.until(lambda: self.answered)
        order = self.connector.in_flight_orders[order_id]
        await self.update(order_id, OrderState.PARTIALLY_FILLED)
        self.assertIsNone(order.exchange_order_id)
        may_arrive.set()
        await self.until(lambda: order.exchange_order_id is not None)
        self.assertEqual(self.stand_in.orders[order_id].exchange_order_id, order.exchange_order_id)
        self.assertEqual(OrderState.PARTIALLY_FILLED, order.current_state)
        self.assertEqual(1, len(self.created.event_log))
        await self.assert_id_comes_back(order)

    async def assert_id_comes_back(self, order):
        """It was saved as soon as it was known. No event has come with it, so nobody else has saved it."""
        self.assertEqual(order.exchange_order_id, self.saved_orders()[order.client_order_id]["exchange_order_id"])
        await self.restart()
        self.assertEqual(
            order.exchange_order_id, self.connector.in_flight_orders[order.client_order_id].exchange_order_id)

    async def test_a_cancel_that_is_under_way_before_the_placing_is_answered_comes_after_the_creation_too(self):
        may_arrive = self.hold_the_answers()
        order_id = self.start_order()
        await self.until(lambda: self.answered)
        order = self.connector.in_flight_orders[order_id]
        await self.update(order_id, OrderState.PENDING_CANCEL)
        self.assertEqual([order_id], [created.order_id for created in self.created.event_log])
        may_arrive.set()
        await self.until(lambda: order.exchange_order_id is not None)
        self.assertEqual((OrderState.PENDING_CANCEL, 1), (order.current_state, len(self.created.event_log)))
        await self.assert_id_comes_back(order)

    async def test_a_real_id_replaces_the_unknown_one_and_nothing_replaces_a_real_one(self):
        for new_state in (OrderState.OPEN, OrderState.PARTIALLY_FILLED):
            with self.subTest(new_state):
                order, real_id = await self.place_with_unknown_outcome(), f"E-{new_state.name}"
                await self.update(order.client_order_id, new_state, real_id)
                self.assertEqual((real_id, new_state), (order.exchange_order_id, order.current_state))
                await self.update(order.client_order_id, OrderState.OPEN, UNKNOWN)
                for later in (OrderState.OPEN, OrderState.PARTIALLY_FILLED):
                    with self.assertLogs(self.connector.logger(), level="ERROR") as logs:
                        await self.update(order.client_order_id, later, "E-other")
                    self.assertIn(f"An update of order {order.client_order_id} is not used", "\n".join(logs.output))
                    self.assertEqual((real_id, new_state), (order.exchange_order_id, order.current_state))

    async def test_an_order_that_has_ended_stays_as_it_ended_whatever_the_tracker_hears(self):
        for end, state in ((PlainDialect.CANCELED, OrderState.CANCELED), (PlainDialect.FILLED, OrderState.FILLED),
                           (PlainDialect.FAILED, OrderState.FAILED)):
            with self.subTest(state):
                order = await self.place_with_unknown_outcome()
                order_id = order.client_order_id
                if state is OrderState.FILLED:
                    self.stand_in.fill(order_id, "1", "100", fee="0.1")
                self.report(order_id, end)
                before = order.to_json(), len(self.created.event_log), len(self.failed.event_log)
                for later in OrderState:
                    await self.update(order_id, later, order.exchange_order_id)
                    self.fill(order, "0.5")  # and nobody can book anything into it
                self.assertEqual(
                    (state, before),
                    (order.current_state, (order.to_json(), len(self.created.event_log), len(self.failed.event_log))))
                self.assertNotIn(order_id, self.connector.in_flight_orders)
                await self.restart()
                self.assertNotIn(order_id, self.connector._order_tracker.all_fillable_orders)
                self.assertNotIn(order_id, self.connector._holds)

    async def test_an_order_that_was_opened_never_goes_back_to_pending(self):
        order = await self.place()
        for state, may_not_follow in (
                (OrderState.OPEN, (OrderState.PENDING_CREATE,)),
                (OrderState.PARTIALLY_FILLED, (OrderState.PENDING_CREATE, OrderState.OPEN)),
                (OrderState.PENDING_CANCEL, (OrderState.PENDING_CREATE, OrderState.OPEN, OrderState.PARTIALLY_FILLED))):
            await self.update(order.client_order_id, state)
            for earlier in may_not_follow:
                with self.subTest(state=state, earlier=earlier):
                    await self.update(order.client_order_id, earlier)
                    self.assertEqual(state, order.current_state)
        self.assertEqual(1, len(self.created.event_log))

    async def test_no_order_is_found_by_the_text_for_an_unknown_id(self):
        order = await self.place_with_unknown_outcome()
        self.assertIsNone(self.tracker.fetch_order(exchange_order_id=UNKNOWN))
        await self.update("another-order", OrderState.PARTIALLY_FILLED, UNKNOWN)
        self.assertEqual(OrderState.OPEN, order.current_state)

    async def test_an_order_that_is_called_not_found_is_not_lost_and_keeps_its_hold(self):
        """The base class calls it failed after a few times, for example if nobody answers a cancel."""
        order_id = (await self.place_with_unknown_outcome()).client_order_id
        saved = self.saved_orders()
        for _ in range(self.tracker.lost_order_count_limit + 2):
            with self.assertLogs(self.connector.logger(), level="WARNING") as logs:
                await self.tracker.process_order_not_found(order_id)
            [line] = [record.getMessage() for record in logs.records]
            self.assertIn(f"An end of order {order_id} (not found) is not applied", line)
        self.assertEqual(([order_id], {}), (list(self.tracker.active_orders), self.tracker.lost_orders))
        self.assertEqual(saved, self.saved_orders())
        await self.connector._update_balances()
        self.assertEqual([order_id], list(self.connector._holds))
        self.assertEqual([], self.failed.event_log)

    async def test_an_order_that_ends_after_the_clock_has_stopped_is_saved_with_a_time(self):
        """The connector has no time then, and the exchange says none. The order must not be saved without one."""
        order_id = (await self.place_with_unknown_outcome()).client_order_id
        self.connector._set_current_timestamp(math.nan)
        self.stand_in.end_order(order_id, PlainDialect.CANCELED)
        self.stand_in.orders[order_id].updated_at = None
        self.report(order_id)
        saved = self.saved_orders()[order_id]
        self.assertEqual(str(OrderState.CANCELED.value), saved["last_state"])
        self.assertIsInstance(saved["last_update_timestamp"], float)
        await self.restart()
        self.assertEqual(({}, {}), (self.connector._damaged_orders, self.connector.in_flight_orders))
