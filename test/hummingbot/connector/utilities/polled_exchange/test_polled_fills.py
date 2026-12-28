"""How fills are booked from the running totals of the exchange: each one once, with its price and fee, and before the end."""

import math
import time
from decimal import Decimal
from test.hummingbot.connector.utilities.polled_exchange.plain_polled_exchange import (
    ReadingTestCase,
    trade_id_of,
    with_fingerprint,
)
from test.hummingbot.connector.utilities.polled_exchange.polled_stand_in import PlainDialect
from unittest.mock import patch

from hummingbot.connector.utilities.polled_exchange.polled_exchange_base import PolledExchangeBase
from hummingbot.core.data_type.common import TradeType
from hummingbot.core.data_type.in_flight_order import OrderState
from hummingbot.core.data_type.trade_fee import TokenAmount
from hummingbot.core.event.events import OrderFilledEvent
from hummingbot.model.trade_fill import TradeFill

ORDER_PATH = PlainDialect.ORDER_PATH
REPORTED, ESTIMATED = "rest_poll", "rest_poll (fee estimated)"

CREATED, FILL, COMPLETED = "BuyOrderCreatedEvent", "OrderFilledEvent", "BuyOrderCompletedEvent"
CANCELLED, FAILURE = "OrderCancelledEvent", "MarketOrderFailureEvent"


class FillsTestCase(ReadingTestCase):
    def rows_of(self, order):
        with self.sql.get_new_session() as session:
            rows = session.query(TradeFill).filter(TradeFill.order_id == order.client_order_id).all()
            return {row.exchange_trade_id: (row.amount, row.price, row.source_channel) for row in rows}

    def assert_fills(self, order, *expected, reported=None):
        """
        The order has these fills, each as amount and price, and no other one. So has the database. Their ids are those of
        the rule. The value of each fill is that of its own amount. The totals of the order are what the stand-in has, and so
        is the sum of the values: an executor adds them up.

        :param reported: how many of them, the last ones, this connector has reported. All of them, if a test does not say it.
        """
        expected = [(Decimal(amount), Decimal(price)) for amount, price in expected]
        ids, total = [], Decimal(0)
        for amount, _ in expected:
            total += amount
            ids.append(trade_id_of(order.client_order_id, total))
        self.assertEqual(ids, list(order.order_fills))
        self.assertEqual(expected, [(fill.fill_base_amount, fill.fill_price) for fill in order.order_fills.values()])
        self.assertEqual(
            [amount * price for amount, price in expected], [fill.fill_quote_amount for fill in order.order_fills.values()])
        events = [event for event in self.events if isinstance(event, OrderFilledEvent)]
        first = 0 if reported is None else len(expected) - reported
        self.assertEqual(ids[first:], [event.exchange_trade_id for event in events])
        self.assertEqual(expected[first:], [(event.amount, event.price) for event in events])
        self.assertEqual(dict(zip(ids, expected)), {trade_id: row[:2] for trade_id, row in self.rows_of(order).items()})
        on_exchange = self.stand_in.orders[order.client_order_id]
        self.assertEqual(
            (on_exchange.filled_base, on_exchange.filled_quote), (order.executed_amount_base, order.executed_amount_quote))
        self.assertEqual(on_exchange.filled_quote, sum(fill.fill_quote_amount for fill in order.order_fills.values()))

    def what_is_known(self, order):
        return order.to_json(), list(self.events), self.saved_orders(), self.rows_of(order)


class TestFills(FillsTestCase):
    async def test_two_partial_fills_and_a_final_one_give_three_trades(self):
        order, states = await self.place(amount="2"), []
        fills = (("0.5", "100"), ("0.7", "99.5"), ("0.8", "99"))
        for amount, price in fills:
            self.stand_in.fill(order.client_order_id, amount, price, fee="0.1")
            self.assertTrue(await self.read())
            states.append(order.current_state)
        self.assertEqual([OrderState.PARTIALLY_FILLED, OrderState.PARTIALLY_FILLED, OrderState.FILLED], states)
        self.assert_fills(order, *fills)
        self.assertEqual([CREATED, FILL, FILL, FILL, COMPLETED], self.event_names)
        completed = self.events[-1]
        self.assertEqual(
            (Decimal(2), Decimal("198.85")), (completed.base_asset_amount, completed.quote_asset_amount))
        self.assertNotIn(order.client_order_id, self.connector.in_flight_orders)

    async def test_a_sell_order_too(self):
        order = await self.place(TradeType.SELL, "1", "100")
        for price in ("101", "102"):
            self.stand_in.fill(order.client_order_id, "0.5", price, fee="0.1")
            self.assertTrue(await self.read())
        self.assert_fills(order, ("0.5", "101"), ("0.5", "102"))
        self.assertEqual(["SellOrderCreatedEvent", FILL, FILL, "SellOrderCompletedEvent"], self.event_names)

    async def test_several_fills_between_two_passes_are_one_with_their_average_price(self):
        order = await self.place()
        for amount, price in (("0.1", "100"), ("0.3", "96")):
            self.stand_in.fill(order.client_order_id, amount, price, fee="0.1")
        self.assertTrue(await self.read())
        self.assert_fills(order, ("0.4", "97"))

    async def test_the_same_answer_twice_gives_no_second_trade(self):
        order = await self.place()
        self.stand_in.fill(order.client_order_id, "0.5", "100", fee="0.1")
        for passes in (1, 2, 3):
            self.assertTrue(await self.read())
            self.assertEqual(passes, self.reads_of(order.client_order_id))
            self.assert_fills(order, ("0.5", "100"))

    async def test_a_restart_in_between_gives_the_same_trade_ids(self):
        order_id = (await self.place()).client_order_id
        self.stand_in.fill(order_id, "0.5", "100", fee="0.1")
        self.assertTrue(await self.read())
        await self.restart()
        order = self.connector.in_flight_orders[order_id]
        self.assertTrue(await self.read())
        self.assert_fills(order, ("0.5", "100"), reported=0)
        self.stand_in.fill(order_id, "0.25", "98", fee="0.1")
        self.assertTrue(await self.read())
        self.assert_fills(order, ("0.5", "100"), ("0.25", "98"), reported=1)

    async def test_a_fill_that_was_recorded_but_not_saved_with_its_order_is_not_recorded_twice(self):
        """After the restart the order has no fill. The next answer gives it back, under the id that it had before."""
        order_id = (await self.place()).client_order_id
        saved_before = self.saved_orders()
        self.stand_in.fill(order_id, "0.5", "100", fee="0.1")
        self.assertTrue(await self.read())
        await self.restart_with(saved_before)
        order = self.connector.in_flight_orders[order_id]
        self.assertEqual({}, order.order_fills)
        self.assertTrue(await self.read())
        self.assert_fills(order, ("0.5", "100"))

    async def test_the_trade_id_has_the_total_as_a_plain_number_without_zeros_at_the_end(self):
        for total, text in (("1E-7", "0.0000001"), ("1.500", "1.5"), ("100", "100"), ("1E+2", "100"), ("100.0", "100"),
                            ("1234567890.12345678901234567891", "1234567890.12345678901234567891")):
            with self.subTest(total):
                self.assertEqual(f"an-id-{text}", PolledExchangeBase._trade_id("an-id", Decimal(total)))


class TestAnswersThatAreNotUsed(FillsTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.order = await self.place()
        self.stand_in.fill(self.order.client_order_id, "0.5", "100", fee="0.1")
        self.assertTrue(await self.read())

    async def assert_not_used(self, text, **changes):
        before = self.what_is_known(self.order)
        self.stand_in.change_next_answer(ORDER_PATH, **changes)
        with self.assertLogs(self.connector.logger(), level="ERROR") as logs:
            self.assertFalse(await self.read())
        [line] = [record.getMessage() for record in logs.records]
        self.assertIn(self.order.client_order_id, line)
        self.assertIn(text, line)
        self.assertEqual(before, self.what_is_known(self.order))
        self.assertIs(self.order, self.connector.in_flight_orders.get(self.order.client_order_id))

    async def test_a_total_that_cannot_be_true_changes_nothing_whatever_the_state_is(self):
        for text, amount, value in (
                ("is lower than the 0.5", "0.4999", "49.99"), ("is lower than the 0.5", "0", "0"),
                ("is lower than the 0.5", "-1", "-100"), ("is higher than the amount", "1.0001", "100.01"),
                ("is missing or is not a number", None, "75"), ("is missing or is not a number", "NaN", "75"),
                ("is missing or is not a number", "Infinity", "75"),
                ("more than 18 decimal places", "0.5" + "0" * 17 + "1", "75"),
                ("more than 18 decimal places", "0." + "9" * 29, "75")):
            for state in (PlainDialect.OPEN, PlainDialect.FILLED, PlainDialect.CANCELED, PlainDialect.FAILED):
                with self.subTest(amount=amount, state=state):
                    await self.assert_not_used(text, state=state, filled_amount=amount, filled_value=value)
        # The next answer that can be true is used.
        self.stand_in.fill(self.order.client_order_id, "0.5", "99", fee="0.1")
        self.assertTrue(await self.read())
        self.assert_fills(self.order, ("0.5", "100"), ("0.5", "99"))
        self.assertEqual(OrderState.FILLED, self.order.current_state)

    async def test_a_fill_whose_price_is_not_known_is_not_booked_and_the_order_does_not_end_without_it(self):
        """0.25 COIN more have filled. Their price would be missing, zero, below zero or no number."""
        no_price, no_value = "The price of a new fill", "The value of the fills is not a number"
        not_above_zero = "The value of the fills is not above zero"
        for text, changes in (
                (no_price, {"filled_value": None, "average_price": None}),
                (no_price, {"filled_value": None, "average_price": "0"}),
                (no_price, {"filled_value": None, "average_price": "-100"}),
                (no_price, {"filled_value": None, "average_price": "NaN"}),
                ("more than 18 decimal places", {"filled_value": None, "average_price": "100." + "3" * 19}),
                (no_price, {"filled_value": "50"}), (no_price, {"filled_value": "49"}),
                (not_above_zero, {"filled_value": "0"}), (not_above_zero, {"filled_value": "-75"}),
                (no_value, {"filled_value": "NaN"}), (no_value, {"filled_value": "Infinity"})):
            for state in (PlainDialect.PARTIALLY_FILLED, PlainDialect.CANCELED):
                with self.subTest(state=state, **changes):
                    await self.assert_not_used(text, state=state, filled_amount="0.75", **changes)
        self.stand_in.fill(self.order.client_order_id, "0.25", "98", fee="0.1")
        self.assertTrue(await self.read())
        self.assert_fills(self.order, ("0.5", "100"), ("0.25", "98"))

    async def test_a_fill_whose_price_the_recorder_has_no_room_for_is_not_booked_and_does_not_end_the_order(self):
        """
        It writes whole millionths into 64 bits. The fill would be booked in the order, and be missing in the database. The
        next report has one more fill, and the price of both together can be written. So can the largest one that fits.
        """
        order_id = self.order.client_order_id
        for changes in (
                {"filled_amount": "0.500000000000000001", "filled_value": "50.00001"},
                {"filled_amount": "0.75", "filled_value": None, "average_price": "10000000000000"},
                {"filled_amount": "0.75", "filled_value": None, "average_price": "9223372036854.775808"}):
            for state in (PlainDialect.PARTIALLY_FILLED, PlainDialect.FILLED, PlainDialect.CANCELED, PlainDialect.FAILED):
                with self.subTest(state=state, **changes):
                    await self.assert_not_used("too large to be recorded", state=state, **changes)
        self.stand_in.fill(order_id, "0.000001", "10000000000000", fee="0.1")
        await self.assert_not_used("too large to be recorded")
        self.stand_in.fill(order_id, "0.249999", "98", fee="0.1")
        self.assertTrue(await self.read())
        self.assertEqual(
            [trade_id_of(order_id, Decimal(filled)) for filled in ("0.5", "0.75")], list(self.order.order_fills))
        self.stand_in.fill(order_id, "0.25", "9223372036854.775807", fee="0.1")
        self.assertTrue(await self.read())
        self.assertEqual(OrderState.FILLED, self.order.current_state)
        self.assertEqual(
            (Decimal("0.25"), Decimal("9223372036854.775807"), REPORTED),
            self.rows_of(self.order)[trade_id_of(order_id, Decimal(1))])
        self.assertEqual({}, self.recorder._missed_records)

    async def test_so_it_is_with_an_amount_that_it_has_no_room_for(self):
        """No such order is sent. This one was saved before that was so."""
        order_id, amount = self.order.client_order_id, "10000000000000"
        await self.restart_with({order_id: with_fingerprint({**self.saved_orders()[order_id], "amount": amount})})
        self.order, self.stand_in.orders[order_id].amount = self.connector.in_flight_orders[order_id], Decimal(amount)
        self.stand_in.fill(order_id, "9999999999999", "0.01", fee="0.1")
        for _ in range(2):
            await self.assert_not_used("too large to be recorded")

    async def test_another_value_of_the_fills_with_the_same_filled_amount_is_not_used_whatever_the_state_is(self):
        """0.5 COIN were 50 USD. If they are 75 now, more can have filled, and the order would end without that."""
        for value in ("75", "50.01", "49.99"):
            for state in (PlainDialect.PARTIALLY_FILLED, PlainDialect.FILLED, PlainDialect.CANCELED, PlainDialect.FAILED):
                with self.subTest(value=value, state=state):
                    await self.assert_not_used("the filled amount is the same", state=state, filled_value=value)
        self.stand_in.fill(self.order.client_order_id, "0.25", "100", fee="0.1")
        self.stand_in.end_order(self.order.client_order_id, PlainDialect.CANCELED)
        self.assertTrue(await self.read())
        self.assert_fills(self.order, ("0.5", "100"), ("0.25", "100"))
        self.assertEqual(OrderState.CANCELED, self.order.current_state)

    async def test_true_and_false_are_no_amounts(self):
        """JSON has them, and Decimal takes them for 1 and 0. The order has an amount of 1, so true would fill all of it."""
        no_amount = "The filled amount is missing or is not a number"
        for text, changes in (
                (no_amount, {"filled_amount": True, "filled_value": "100"}),
                (no_amount, {"filled_amount": True, "filled_value": True}),
                (no_amount, {"filled_amount": False, "filled_value": False}),
                ("The value of the fills is not a number", {"filled_amount": "1", "filled_value": True}),
                ("The price of a new fill", {"filled_amount": "1", "filled_value": None, "average_price": True})):
            for state in (PlainDialect.FILLED, PlainDialect.CANCELED):
                with self.subTest(state=state, **changes):
                    await self.assert_not_used(text, state=state, **changes)
        self.stand_in.fill(self.order.client_order_id, "0.5", "99", fee="0.1")
        self.assertTrue(await self.read())
        self.assert_fills(self.order, ("0.5", "100"), ("0.5", "99"))

    async def test_no_log_line_has_a_query_a_header_or_the_body_of_an_answer(self):
        with self.assertLogs(level=1) as logs:
            self.stand_in.change_next_answer(ORDER_PATH, state="a new word", more=self.stand_in.dialect.account)
            self.assertFalse(await self.read())
            self.stand_in.change_next_answer(ORDER_PATH, filled_amount=self.stand_in.dialect.account)
            self.assertFalse(await self.read())
            for status, code in ((500, "INTERNAL"), PlainDialect.BAD_SIGNATURE):
                self.stand_in.refuse_next(ORDER_PATH, status, code)
                self.assertFalse(await self.read())
            self.stand_in.cut_next_answer(ORDER_PATH)
            self.assertFalse(await self.read())
        text = "\n".join(logs.output)
        self.assertEqual(5, text.count("could not be read ("))
        for secret in (*self.stand_in.secrets(), "a new word"):
            self.assertNotIn(secret, text)


class TestTheKeptReport(FillsTestCase):
    """A new fill is the difference between the new report and the last one that was booked, and nothing else."""

    def kept_report(self, order_id):
        return self.saved_orders()[order_id]["polled_report"]

    async def test_three_fills_with_a_restart_before_each_give_the_same_trades_as_without_one(self):
        """Their sums are what the last report says, to the last digit."""
        fills, booked = (("0.3", "99.97", "0.07"), ("0.3", "98.5", "0.11"), ("0.4", "97.03", "0.05")), []
        for is_restarted in (False, True):
            order = await self.place()
            order_id = order.client_order_id
            for amount, price, fee in fills:
                if is_restarted:
                    await self.restart()
                    order = self.connector.in_flight_orders[order_id]
                self.stand_in.fill(order_id, amount, price, fee=fee)
                self.assertTrue(await self.read())
            self.assertEqual(OrderState.FILLED, order.current_state)
            self.assert_fills(order, *((amount, price) for amount, price, _ in fills), reported=1 if is_restarted else 3)
            trades, on_exchange = list(order.order_fills.values()), self.stand_in.orders[order_id]
            self.assertEqual(
                (on_exchange.filled_base, on_exchange.filled_quote, on_exchange.fee),
                (sum(trade.fill_base_amount for trade in trades), sum(trade.fill_quote_amount for trade in trades),
                 sum(trade.fee.flat_fees[0].amount for trade in trades)))
            booked.append([
                (trade.trade_id[len(order_id):], trade.fill_base_amount, trade.fill_price, trade.fill_quote_amount,
                 trade.fee.percent, trade.fee.flat_fees, trade.source_channel) for trade in trades])
        self.assertEqual(*booked)
        self.assertEqual([[TokenAmount("USD", Decimal(fee))] for _, _, fee in fills], [trade[5] for trade in booked[0]])

    async def test_a_report_that_is_the_same_after_a_restart_books_nothing_and_a_lower_one_is_not_used(self):
        order_id = (await self.place()).client_order_id
        self.stand_in.fill(order_id, "0.5", "100", fee="0.1")
        self.assertTrue(await self.read())
        kept = self.kept_report(order_id)
        for _ in range(2):
            await self.restart()
            order = self.connector.in_flight_orders[order_id]
            for _ in range(2):
                self.assertTrue(await self.read())
                self.assertEqual([], self.event_names)
                self.assert_fills(order, ("0.5", "100"), reported=0)
            self.stand_in.change_next_answer(ORDER_PATH, filled_amount="0.4", filled_value="40")
            with self.assertLogs(self.connector.logger(), level="ERROR") as logs:
                self.assertFalse(await self.read())
            self.assertIn("is lower than the 0.5", "\n".join(logs.output))
            self.assert_fills(order, ("0.5", "100"), reported=0)
            self.assertEqual(kept, self.kept_report(order_id))

    async def test_a_report_without_the_value_and_then_one_with_it(self):
        """
        As long as one of the two reports does not say the value, the price is the average of all fills, and without that
        the report is not used. The fill after that has its own price again, and nobody needs the average for it.
        """
        for is_restarted in (False, True):
            with self.subTest(is_restarted=is_restarted):
                order_id = (await self.place()).client_order_id
                for amount, price, needs_average, changes, kept in (
                        ("0.2", "90", True, {"filled_value": None}, ["0.2", None, "0.1", "USD"]),
                        ("0.2", "100", True, {}, ["0.4", "38.0", "0.2", "USD"]),
                        ("0.4", "96", False, {}, ["0.8", "76.4", "0.3", "USD"])):
                    order = self.connector.in_flight_orders[order_id]
                    fills_before = len(order.order_fills)
                    self.stand_in.fill(order_id, amount, price, fee="0.1")
                    self.stand_in.change_next_answer(ORDER_PATH, **{**changes, "average_price": None})
                    if needs_average:
                        with self.assertLogs(self.connector.logger(), level="ERROR") as logs:
                            self.assertFalse(await self.read())
                        self.assertIn("The price of a new fill", "\n".join(logs.output))
                        self.assertEqual(fills_before, len(order.order_fills))
                        self.stand_in.change_next_answer(ORDER_PATH, **changes)
                    self.assertTrue(await self.read())
                    self.assertEqual(fills_before + 1, len(order.order_fills))
                    self.assertEqual(kept, self.kept_report(order_id))
                    if is_restarted:
                        await self.restart()
                order = self.connector.in_flight_orders[order_id]
                self.assertEqual(
                    [(trade_id_of(order_id, Decimal(filled)), Decimal(amount), Decimal(price), Decimal(value))
                     for filled, amount, price, value in (
                         ("0.2", "0.2", "90", "18"), ("0.4", "0.2", "95", "19"), ("0.8", "0.4", "96", "38.4"))],
                    [(fill.trade_id, fill.fill_base_amount, fill.fill_price, fill.fill_quote_amount)
                     for fill in order.order_fills.values()])
                # In the next round an open one would be asked for first, and get the changed answers of the new one.
                self.stand_in.end_order(order_id, PlainDialect.CANCELED)
                self.assertTrue(await self.read())
                self.assertEqual((OrderState.CANCELED, 3), (order.current_state, len(order.order_fills)))

    async def test_a_value_that_cannot_be_true_is_not_kept_although_the_average_says_the_price(self):
        """The kept report has no value, so the average would be the price. But the fill after that would cost too much."""
        order_id = (await self.place()).client_order_id
        order = self.connector.in_flight_orders[order_id]
        self.stand_in.fill(order_id, "0.2", "90", fee="0.1")
        self.stand_in.change_next_answer(ORDER_PATH, filled_value=None)
        self.assertTrue(await self.read())
        kept = self.kept_report(order_id)
        self.assertEqual(["0.2", None, "0.1", "USD"], kept)
        self.stand_in.fill(order_id, "0.2", "100", fee="0.1")
        for value in ("0", "-38"):
            with self.subTest(value=value):
                self.stand_in.change_next_answer(ORDER_PATH, filled_value=value)
                with self.assertLogs(self.connector.logger(), level="ERROR") as logs:
                    self.assertFalse(await self.read())
                self.assertIn("The value of the fills is not above zero", "\n".join(logs.output))
                self.assertEqual((kept, 1), (self.kept_report(order_id), len(order.order_fills)))
        self.assertTrue(await self.read())
        self.stand_in.fill(order_id, "0.4", "96", fee="0.1")
        self.assertTrue(await self.read())
        self.assertEqual(
            [Decimal(90), Decimal(95), Decimal(96)], [fill.fill_price for fill in order.order_fills.values()])

    async def test_the_difference_of_two_reports_is_exact_also_if_it_has_more_digits_than_each_of_them(self):
        """This one has 29. Decimal counts with 28 by itself, and would make a round number of it."""
        low, high, difference = "0.000000000000000001", "100000000000", Decimal("99999999999.999999999999999999")
        for name in ("filled_value", "fee"):
            for is_restarted in (False, True):
                with self.subTest(name=name, is_restarted=is_restarted):
                    order_id = (await self.place()).client_order_id
                    for total in (low, high):
                        order = self.connector.in_flight_orders[order_id]
                        self.stand_in.fill(order_id, "0.5", "100", fee="0.1")
                        self.stand_in.change_next_answer(ORDER_PATH, **{name: total})
                        self.assertTrue(await self.read())
                        if is_restarted and total == low:
                            await self.restart()
                    first, second = order.order_fills.values()
                    self.assertEqual(OrderState.FILLED, order.current_state)
                    if name == "fee":
                        self.assertEqual(
                            ([TokenAmount("USD", Decimal(low))], [TokenAmount("USD", difference)]),
                            (first.fee.flat_fees, second.fee.flat_fees))
                    else:
                        self.assertEqual((Decimal(low), difference), (first.fill_quote_amount, second.fill_quote_amount))

    async def test_neither_the_saved_trades_nor_the_totals_of_the_order_are_read_for_a_new_fill(self):
        """The order comes back without all of them, and the next fill is still only what is new."""
        order_id = (await self.place()).client_order_id
        self.stand_in.fill(order_id, "0.5", "100", fee="0.1")
        self.assertTrue(await self.read())
        await self.restart_with({order_id: with_fingerprint({
            **self.saved_orders()[order_id], "executed_amount_base": "0", "executed_amount_quote": "0",
            "order_fills": {}})})
        order = self.connector.in_flight_orders[order_id]
        self.assertTrue(await self.read())
        self.assertEqual(({}, []), (order.order_fills, self.event_names))
        self.stand_in.fill(order_id, "0.25", "98", fee="0.3")
        self.assertTrue(await self.read())
        [fill] = order.order_fills.values()
        self.assertEqual(
            (trade_id_of(order_id, Decimal("0.75")), Decimal("0.25"), Decimal(98), Decimal("24.5"),
             [TokenAmount("USD", Decimal("0.3"))]),
            (fill.trade_id, fill.fill_base_amount, fill.fill_price, fill.fill_quote_amount, fill.fee.flat_fees))

    async def test_it_is_saved_as_exact_texts_under_the_fingerprint_of_the_order(self):
        order_id = (await self.place()).client_order_id
        self.assertNotIn("polled_report", self.saved_orders()[order_id])
        self.stand_in.fill(order_id, "0.123456789012345678", "100", fee="0.000000000000000001")
        self.assertTrue(await self.read())
        saved, on_exchange = self.saved_orders()[order_id], self.stand_in.orders[order_id]
        kept = saved["polled_report"]
        self.assertEqual([str] * 4, [type(text) for text in kept])
        self.assertEqual(
            (on_exchange.filled_base, on_exchange.filled_quote, on_exchange.fee, "USD"),
            (*(Decimal(text) for text in kept[:3]), kept[3]))
        self.assertEqual(with_fingerprint(saved), saved)
        for place, text in enumerate(("0.123456789012345679", "12.3", "0", "COIN")):
            with self.subTest(place=place):
                await self.restart_with({
                    order_id: {**saved, "polled_report": [*kept[:place], text, *kept[place + 1:]]}})
                self.assertEqual([order_id], list(self.connector._damaged_orders))
                self.assertNotIn(order_id, self.connector.in_flight_orders)
        await self.restart_with({
            order_id: {name: value for name, value in saved.items() if name != "polled_report"}})
        self.assertEqual([order_id], list(self.connector._damaged_orders))
        await self.restart_with({order_id: saved})
        self.assertEqual({}, self.connector._damaged_orders)
        self.assertTrue(await self.read())
        self.assertEqual([], self.event_names)


class TestFees(FillsTestCase):
    async def test_the_fee_of_a_fill_is_what_the_reported_one_has_risen_by(self):
        """For the last fill the exchange pays something."""
        order = await self.place()
        for amount, fee in (("0.25", "0.1"), ("0.25", "0.3"), ("0.5", "-0.05")):
            self.stand_in.fill(order.client_order_id, amount, "100", fee=fee)
            self.assertTrue(await self.read())
        fees = [fill.fee for fill in order.order_fills.values()]
        self.assertEqual(
            [[TokenAmount("USD", Decimal(fee))] for fee in ("0.1", "0.3", "-0.05")], [fee.flat_fees for fee in fees])
        self.assertEqual([Decimal(0)] * 3, [fee.percent for fee in fees])
        self.assertEqual([REPORTED] * 3, [source for _, _, source in self.rows_of(order).values()])
        self.assertEqual(Decimal("0.35"), order.cumulative_fee_paid("USD"))

    async def test_so_it_is_after_a_restart(self):
        order_id = (await self.place()).client_order_id
        self.stand_in.fill(order_id, "0.25", "100", fee="0.1")
        self.assertTrue(await self.read())
        await self.restart()
        self.stand_in.fill(order_id, "0.25", "100", fee="0.3")
        self.assertTrue(await self.read())
        order = self.connector.in_flight_orders[order_id]
        self.assertEqual([TokenAmount("USD", Decimal("0.3"))], list(order.order_fills.values())[-1].fee.flat_fees)

    def assert_estimated(self, fill, order):
        """1 percent is what the connector takes for the hold too. It is marked in the order and in the database."""
        self.assertEqual((Decimal("0.01"), []), (fill.fee.percent, fill.fee.flat_fees))
        self.assertEqual(ESTIMATED, fill.source_channel)
        self.assertEqual(ESTIMATED, self.rows_of(order)[fill.trade_id][2])

    async def test_a_fee_that_the_exchange_does_not_say_is_an_estimate_that_is_marked_as_one(self):
        for changes in (
                {"fee": None}, {"fee": "NaN"}, {"fee": "Infinity"}, {"fee": True}, {"fee_token": None}, {"fee_token": ""}):
            with self.subTest(**changes):
                order = await self.place(amount="0.1")
                self.stand_in.fill(order.client_order_id, "0.05", "100", fee="0.1")
                self.stand_in.change_next_answer(ORDER_PATH, **changes)
                with self.assertLogs(self.connector.logger(), level="INFO") as logs:
                    self.assertTrue(await self.read())
                self.assertIn("It is booked with an estimate", "\n".join(logs.output))
                [fill] = order.order_fills.values()
                self.assert_estimated(fill, order)
                self.stand_in.end_order(order.client_order_id, PlainDialect.CANCELED)
                self.assertTrue(await self.read())

    async def test_after_a_fill_without_a_known_fee_the_total_does_not_say_the_fee_of_the_next_one(self):
        """The total has the fee of the first fill too, and that is booked with an estimate already."""
        order = await self.place()
        self.stand_in.fill(order.client_order_id, "0.25", "100")
        self.assertTrue(await self.read())
        self.stand_in.fill(order.client_order_id, "0.25", "100")
        self.stand_in.change_next_answer(ORDER_PATH, fee="0.4", fee_token="USD")
        self.assertTrue(await self.read())
        self.assertEqual(2, len(order.order_fills))
        for fill in order.order_fills.values():
            self.assert_estimated(fill, order)

    async def assert_fees(self, order, *steps):
        """
        Each step is whether 0.1 COIN more fill, the total of all fees that the next answer says, and the fee that the new
        fill has then. None is a total that is not said, and a fee that is an estimate.
        """
        for has_filled, total, fee in steps:
            with self.subTest(has_filled=has_filled, total=total):
                fills = len(order.order_fills)
                if has_filled:
                    self.stand_in.fill(order.client_order_id, "0.1", "100")
                self.stand_in.change_next_answer(ORDER_PATH, fee=total, fee_token="USD")
                self.assertTrue(await self.read())
                self.assertEqual(fills + has_filled, len(order.order_fills))
                fill = list(order.order_fills.values())[-1]
                if has_filled and fee is None:
                    self.assert_estimated(fill, order)
                elif has_filled:
                    self.assertEqual(
                        (Decimal(0), [TokenAmount("USD", Decimal(fee))], REPORTED),
                        (fill.fee.percent, fill.fee.flat_fees, fill.source_channel))

    async def test_the_fee_of_a_fill_is_known_if_its_report_and_the_last_booked_one_say_the_total(self):
        """Also if fills before that are booked with an estimate. A total that comes without a new fill is not booked."""
        await self.assert_fees(
            await self.place(), (True, None, None), (True, "0.4", None), (True, "0.45", "0.05"), (True, None, None),
            (True, "0.7", None), (True, None, None), (False, "0.9", None), (True, "1.0", None), (True, "1.2", "0.2"))

    async def test_after_a_restart_that_is_so_too(self):
        """The total is saved with the order and under its fingerprint, as a part of the last booked report."""
        order_id = (await self.place()).client_order_id
        for steps, report in (
                (((True, None, None), (True, "0.4", None)), ["0.2", "20.0", "0.4", "USD"]),
                (((True, "0.45", "0.05"), (True, None, None), (False, "0.9", None)), ["0.4", "40.0", None, None]),
                (((True, "1.0", None),), ["0.5", "50.0", "1.0", "USD"]),
                (((True, "1.1", "0.1"),), ["0.6", "60.0", "1.1", "USD"])):
            await self.assert_fees(self.connector.in_flight_orders[order_id], *steps)
            saved = self.saved_orders()[order_id]
            self.assertEqual(report, saved["polled_report"])
            self.assertEqual(with_fingerprint(saved), saved)
            await self.restart()
            self.assertEqual({}, self.connector._damaged_orders)

    async def test_a_fee_that_rises_without_a_new_fill_goes_with_the_next_one(self):
        """
        Also if a restart is in between: the kept report still has the fee from before it has risen. The second fill is the
        last one, so in the next round no other order is open that would get the changed answers.
        """
        for is_restarted in (False, True):
            with self.subTest(is_restarted=is_restarted):
                order_id = (await self.place(amount="0.2")).client_order_id
                await self.assert_fees(
                    self.connector.in_flight_orders[order_id], (True, "0.1", "0.1"), (False, "0.3", None),
                    (False, "0.35", None))
                if is_restarted:
                    await self.restart()
                await self.assert_fees(self.connector.in_flight_orders[order_id], (True, "0.4", "0.3"))

    async def test_if_the_order_ends_first_one_line_names_the_amount(self):
        """The last report can have the higher fee itself, or say nothing of it any more."""
        for totals, amount in ((("0.35",), "0.25"), (("0.2", "0.35"), "0.25"), (("0.2", None), "0.1"), (("0.05",), "-0.05")):
            with self.subTest(totals):
                order = await self.place(amount="0.2")
                await self.assert_fees(order, (True, "0.1", "0.1"), *((False, total, None) for total in totals[:-1]))
                self.stand_in.end_order(order.client_order_id, PlainDialect.CANCELED)
                self.stand_in.change_next_answer(ORDER_PATH, fee=totals[-1], fee_token="USD")
                with self.assertLogs(self.connector.logger(), level="WARNING") as logs:
                    self.assertTrue(await self.read())
                [line] = [record.getMessage() for record in logs.records]
                self.assertIn(f"The fee of order {order.client_order_id} has changed by {amount} USD", line)
                self.assertEqual((OrderState.CANCELED, 1), (order.current_state, len(order.order_fills)))

    def assert_names_amount(self, logs, order_id, amount):
        [line] = [record.getMessage() for record in logs.records]
        self.assertIn(f"The fee of order {order_id} has changed by {amount} USD", line)

    async def test_that_amount_is_saved_so_a_restart_does_not_lose_the_line(self):
        """After the restart the exchange does not say the fee any more. With the next fill the amount is gone again."""
        order_id = (await self.place(amount="0.3")).client_order_id
        await self.assert_fees(
            self.connector.in_flight_orders[order_id], (True, "0.1", "0.1"), (False, "0.3", None), (False, "0.35", None))
        saved = self.saved_orders()[order_id]
        self.assertEqual((["USD", "0.25"], ["0.1", "10.0", "0.1", "USD"]), (
            saved["polled_fee_without_fill"], saved["polled_report"]))
        self.assertEqual(with_fingerprint(saved), saved)
        await self.assert_fees(self.connector.in_flight_orders[order_id], (True, "0.4", "0.3"))
        self.assertNotIn("polled_fee_without_fill", self.saved_orders()[order_id])
        await self.assert_fees(self.connector.in_flight_orders[order_id], (False, "0.65", None))
        await self.restart()
        self.assertEqual({}, self.connector._damaged_orders)
        self.stand_in.end_order(order_id, PlainDialect.CANCELED)
        self.assertIsNone(self.stand_in.orders[order_id].fee)
        with self.assertLogs(self.connector.logger(), level="WARNING") as logs:
            self.assertTrue(await self.read())
        self.assert_names_amount(logs, order_id, "0.25")
        self.assertNotIn(order_id, self.connector.in_flight_orders)

    async def test_an_amount_that_could_not_be_saved_is_saved_by_a_later_pass_although_the_answer_is_the_same(self):
        """The database is locked for two passes. After a restart the exchange does not say the fee any more."""
        order_id = (await self.place(amount="0.3")).client_order_id
        await self.assert_fees(self.connector.in_flight_orders[order_id], (True, "0.1", "0.1"))
        with self.without_saves(), self.assertLogs(self.connector.logger(), level="WARNING") as logs:
            await self.assert_fees(
                self.connector.in_flight_orders[order_id], (False, "0.35", None), (False, "0.35", None))
        self.assertEqual(2, len(logs.records))  # one for each try
        for record in logs.records:
            self.assertIn("The orders could not be saved (OperationalError)", record.getMessage())
        self.assertNotIn("polled_fee_without_fill", self.saved_orders()[order_id])
        await self.assert_fees(self.connector.in_flight_orders[order_id], (False, "0.35", None))
        saved = self.saved_orders()[order_id]
        self.assertEqual((["USD", "0.25"], ["0.1", "10.0", "0.1", "USD"]), (
            saved["polled_fee_without_fill"], saved["polled_report"]))
        await self.restart()
        self.stand_in.end_order(order_id, PlainDialect.CANCELED)
        with self.assertLogs(self.connector.logger(), level="WARNING") as logs:
            self.assertTrue(await self.read())
        self.assert_names_amount(logs, order_id, "0.25")

    async def test_the_line_comes_too_if_the_tracker_hears_of_the_end_by_the_exchange_order_id_alone(self):
        order = await self.place(amount="0.2")
        await self.assert_fees(order, (True, "0.1", "0.1"), (False, "0.35", None))
        with self.assertLogs(self.connector.logger(), level="WARNING") as logs:
            await self.update(None, OrderState.CANCELED, order.exchange_order_id)
        self.assert_names_amount(logs, order.client_order_id, "0.25")
        self.assertEqual(OrderState.CANCELED, order.current_state)
        with self.assertNoLogs(self.connector.logger(), level="WARNING"):
            self.assertTrue(await self.read())

    async def test_the_line_comes_too_if_the_fee_has_risen_in_an_answer_that_came_after_the_end(self):
        """The order was still asked for when the tracker heard of its end. The amount is named once."""
        order, request = await self.place(amount="0.2"), self.connector._request_order_snapshot
        await self.assert_fees(order, (True, "0.1", "0.1"))

        async def end_meanwhile(order):
            snapshot = await request(order)
            await self.update(order.client_order_id, OrderState.CANCELED)
            return snapshot

        self.patch(self.connector, "_request_order_snapshot", end_meanwhile)
        self.stand_in.change_next_answer(ORDER_PATH, fee="0.35", fee_token="USD")
        with self.assertLogs(self.connector.logger(), level="WARNING") as logs:
            for _ in range(3):
                self.assertTrue(await self.read())
        self.assert_names_amount(logs, order.client_order_id, "0.25")

    async def test_if_the_order_ends_while_it_is_read_the_line_waits_for_that_answer(self):
        """
        The fee had risen by 0.25 USD before that. The answer can say so again, say a higher fee or none, or never come. Or it
        has one more fill, and the amount goes with that one: then no line may say that it is in no trade.
        """
        request = self.connector._request_order_snapshot

        async def end_meanwhile(order):
            try:
                return await request(order)
            finally:
                await self.update(order.client_order_id, OrderState.CANCELED)

        for has_answer, has_filled, total, amount in (
                (True, False, "0.35", "0.25"), (True, False, "0.45", "0.35"), (True, False, None, "0.25"),
                (False, False, None, "0.25"), (True, True, "0.35", None)):
            with self.subTest(has_answer=has_answer, has_filled=has_filled, total=total):
                order = await self.place(amount="0.3")
                await self.assert_fees(order, (True, "0.1", "0.1"), (False, "0.35", None))
                if has_filled:
                    self.stand_in.fill(order.client_order_id, "0.1", "100")
                if has_answer:
                    self.stand_in.change_next_answer(ORDER_PATH, fee=total, fee_token="USD")
                else:
                    self.stand_in.refuse_next(ORDER_PATH, 500, "INTERNAL")
                with self.assertLogs(level="INFO") as logs:
                    with patch.object(self.connector, "_request_order_snapshot", end_meanwhile):
                        self.assertEqual(has_answer, await self.read())
                    for _ in range(2):
                        self.assertTrue(await self.read())
                lines = [line for line in (record.getMessage() for record in logs.records) if "is in no trade" in line]
                self.assertEqual(0 if amount is None else 1, len(lines))
                if amount is not None:
                    self.assertIn(f"The fee of order {order.client_order_id} has changed by {amount} USD", lines[0])
                self.assertEqual((OrderState.CANCELED, 1 + has_filled), (order.current_state, len(order.order_fills)))
                fees = [fill.fee.flat_fees for fill in order.order_fills.values()]
                self.assertEqual(
                    [[TokenAmount("USD", Decimal(fee))] for fee in ("0.1", "0.25")[:1 + has_filled]], fees)

    async def test_the_amount_is_named_once_however_often_somebody_asks_for_the_order_after_its_end(self):
        """
        The tracker still has the order then. The same answer names nothing again. Another fee does, and one more fill takes
        the amount with it. What the fee rises by after that one is new, also if it is as much as before.
        """
        order = await self.place(amount="0.3")
        order_id, on_exchange = order.client_order_id, self.stand_in.orders[order.client_order_id]

        async def ask_in_each_way():
            for _ in range(2):
                self.assertEqual(OrderState.CANCELED, (await self.connector._request_order_status(order)).new_state)
                await self.connector._all_trade_updates_for_order(order)
                await self.connector._update_orders_fills([order])

        await self.assert_fees(order, (True, "0.1", "0.1"))
        self.stand_in.end_order(order_id, PlainDialect.CANCELED)
        on_exchange.fee = Decimal("0.35")
        with self.assertLogs(self.connector.logger(), level="WARNING") as logs:
            self.assertTrue(await self.read())
            await ask_in_each_way()
        self.assert_names_amount(logs, order_id, "0.25")
        self.assertEqual(8, self.reads_of(order_id))

        on_exchange.fee = Decimal("0.4")
        with self.assertLogs(self.connector.logger(), level="WARNING") as logs:
            await ask_in_each_way()
        self.assert_names_amount(logs, order_id, "0.3")

        on_exchange.is_ended = False  # the exchange has called it cancelled before it has reported its last fill
        self.stand_in.fill(order_id, "0.1", "100", fee="0")
        self.stand_in.end_order(order_id, PlainDialect.CANCELED)
        with self.assertNoLogs(self.connector.logger(), level="WARNING"):
            await ask_in_each_way()
        self.assertEqual(
            [[TokenAmount("USD", Decimal(fee))] for fee in ("0.1", "0.3")],
            [fill.fee.flat_fees for fill in order.order_fills.values()])

        on_exchange.fee = Decimal("0.7")
        with self.assertLogs(self.connector.logger(), level="WARNING") as logs:
            await ask_in_each_way()
        self.assert_names_amount(logs, order_id, "0.3")
        self.assertEqual([CREATED, FILL, CANCELLED, FILL], self.event_names)

        self.connector._order_tracker._cached_orders.clear()
        self.assertTrue(await self.read())
        self.assertEqual({}, self.connector._named_fees)

    async def test_without_such_a_rise_there_is_no_line(self):
        order = await self.place(amount="0.2")
        await self.assert_fees(order, (True, "0.1", "0.1"), (False, "0.3", None), (False, "0.1", None))
        self.stand_in.end_order(order.client_order_id, PlainDialect.CANCELED)
        self.stand_in.change_next_answer(ORDER_PATH, fee="0.1", fee_token="USD")
        with self.assertNoLogs(self.connector.logger(), level="WARNING"):
            self.assertTrue(await self.read())
        self.assertEqual(OrderState.CANCELED, order.current_state)

    async def test_a_total_from_before_the_last_fill_does_not_say_the_fee_of_the_next_one_after_a_restart_either(self):
        """The exchange has not said the fee of the second fill, so nobody knows the total from before the third one."""
        order_id = (await self.place()).client_order_id
        await self.assert_fees(self.connector.in_flight_orders[order_id], (True, "0.4", "0.4"), (True, None, None))
        self.assertEqual(["0.2", "20.0", None, None], self.saved_orders()[order_id]["polled_report"])
        await self.restart()
        await self.assert_fees(self.connector.in_flight_orders[order_id], (True, "0.9", None), (True, "1.0", "0.1"))

    async def test_a_total_in_another_token_does_not_either(self):
        order = await self.place()
        self.stand_in.fill(order.client_order_id, "0.25", "100", fee="0.1")
        self.assertTrue(await self.read())
        self.stand_in.fill(order.client_order_id, "0.25", "100", fee="0.1")
        self.stand_in.change_next_answer(ORDER_PATH, fee="0.002", fee_token="COIN")
        self.assertTrue(await self.read())
        first, second = order.order_fills.values()
        self.assertEqual([TokenAmount("USD", Decimal("0.1"))], first.fee.flat_fees)
        self.assert_estimated(second, order)


class TestTheEndAfterTheFills(FillsTestCase):
    async def test_an_order_that_has_ended_before_it_is_first_read_gets_its_fills_first(self):
        for filled, end, names, state in (
                ("1", None, [CREATED, FILL, COMPLETED], OrderState.FILLED),
                ("0.5", PlainDialect.CANCELED, [CREATED, FILL, CANCELLED], OrderState.CANCELED),
                ("0.5", PlainDialect.EXPIRED, [CREATED, FILL, CANCELLED], OrderState.CANCELED),
                ("0.5", PlainDialect.FAILED, [CREATED, FILL, CANCELLED], OrderState.CANCELED),
                (None, PlainDialect.FAILED, [CREATED, FAILURE], OrderState.FAILED)):
            with self.subTest(filled=filled, end=end):
                self.events.clear()
                order = await self.place()
                if filled is not None:
                    self.stand_in.fill(order.client_order_id, filled, "100", fee="0.1")
                if end is not None:
                    self.stand_in.end_order(order.client_order_id, end)
                self.assertTrue(await self.read())
                self.assertEqual(names, self.event_names)
                self.assertEqual(state, order.current_state)
                self.assert_fills(order, *([] if filled is None else [(filled, "100")]))
                self.assertNotIn(order.client_order_id, self.connector.in_flight_orders)
                await self.connector._update_balances()
                self.assertEqual({}, self.connector._holds)

    async def test_a_report_with_a_value_or_a_price_but_without_a_filled_amount_ends_no_order(self):
        """Then something has filled, and nobody knows how much. The order does not get its id from such a report either."""
        order = await self.place_with_unknown_outcome()
        before = self.what_is_known(order)
        same_amount, no_amount = "the filled amount is the same", "but nothing has filled"
        for text, changes in (
                (same_amount, {"filled_value": "50"}), (same_amount, {"filled_value": "-50"}),
                (same_amount, {"filled_value": "50", "average_price": "100"}),
                (no_amount, {"average_price": "100"}), (no_amount, {"filled_value": None, "average_price": "100"})):
            for state in (PlainDialect.OPEN, PlainDialect.FILLED, PlainDialect.CANCELED, PlainDialect.FAILED):
                with self.subTest(state=state, **changes):
                    self.stand_in.change_next_answer(ORDER_PATH, state=state, **changes)
                    with self.assertLogs(self.connector.logger(), level="ERROR") as logs:
                        self.assertFalse(await self.read())
                    [line] = [record.getMessage() for record in logs.records]
                    self.assertIn(text, line)
                    self.assertEqual(before, self.what_is_known(order))
                    self.assertIn(order.client_order_id, self.connector.in_flight_orders)
        self.stand_in.fill(order.client_order_id, "0.5", "100", fee="0.1")
        self.stand_in.end_order(order.client_order_id, PlainDialect.CANCELED)
        self.assertTrue(await self.read())
        self.assert_fills(order, ("0.5", "100"))
        self.assertEqual([CREATED, FILL, CANCELLED], self.event_names)

    async def test_an_order_without_a_fill_ends_however_the_exchange_writes_that_nothing_has_filled(self):
        for changes in (
                {}, {"filled_value": None}, {"filled_value": "0.000", "average_price": "0.00"}, {"average_price": "NaN"}):
            with self.subTest(**changes):
                self.events.clear()
                order = await self.place()
                self.stand_in.end_order(order.client_order_id, PlainDialect.CANCELED)
                self.stand_in.change_next_answer(ORDER_PATH, **changes)
                self.assertTrue(await self.read())
                self.assertEqual((OrderState.CANCELED, {}), (order.current_state, order.order_fills))
                self.assertEqual([CREATED, CANCELLED], self.event_names)

    async def test_a_time_that_cannot_be_one_keeps_no_order_from_its_fill_and_its_end(self):
        """JSON can say a number that is too large for a float. The time of the connector counts then."""
        last_time = 253402300799  # the last second of the year 9999
        for number, said in enumerate(
                (10 ** 400, -10 ** 400, last_time + 1, -1, math.inf, math.nan, "soon", None, True, last_time)):
            for filled in (None, "0.05"):
                with self.subTest(number=number, filled=filled):
                    self.events.clear()
                    order = await self.place(amount="0.1")
                    if filled is not None:
                        self.stand_in.fill(order.client_order_id, filled, "100", fee="0.1")
                    self.stand_in.end_order(order.client_order_id, PlainDialect.CANCELED)
                    self.stand_in.change_next_answer(ORDER_PATH, updated_at=said)
                    asked_at = time.time()
                    self.assertTrue(await self.read())
                    self.assertEqual(OrderState.CANCELED, order.current_state)
                    self.assertEqual([CREATED, *([] if filled is None else [FILL]), CANCELLED], self.event_names)
                    for booked_at in (
                            order.last_update_timestamp, *(fill.fill_timestamp for fill in order.order_fills.values())):
                        if said == last_time:
                            self.assertEqual(last_time, booked_at)
                        else:
                            self.assertLessEqual(asked_at, booked_at)
                            self.assertLessEqual(booked_at, time.time())

    async def test_an_order_that_is_called_filled_too_early_goes_on_until_its_last_fill(self):
        order = await self.place()
        self.stand_in.fill(order.client_order_id, "0.5", "100", fee="0.1")
        self.stand_in.change_next_answer(ORDER_PATH, state=PlainDialect.FILLED)
        with self.assertLogs(self.connector.logger(), level="ERROR") as logs:
            self.assertFalse(await self.read())
        self.assertIn("less than its amount", "\n".join(logs.output))
        await self.until(lambda: order.current_state is OrderState.PARTIALLY_FILLED)
        self.assert_fills(order, ("0.5", "100"))
        self.assertEqual([CREATED, FILL], self.event_names)
        self.stand_in.fill(order.client_order_id, "0.5", "98", fee="0.1")
        self.assertTrue(await self.read())
        self.assertEqual(OrderState.FILLED, order.current_state)
        self.assert_fills(order, ("0.5", "100"), ("0.5", "98"))
        self.assertEqual([CREATED, FILL, FILL, COMPLETED], self.event_names)

    async def test_that_goes_for_an_amount_that_is_too_small_for_the_tracker_too(self):
        """The tracker compares eight decimals only. By them nothing is missing any more after the first fill."""
        order = await self.place()
        self.stand_in.fill(order.client_order_id, "0.999999999", "100", fee="0.1")
        self.stand_in.change_next_answer(ORDER_PATH, state=PlainDialect.FILLED)
        with self.assertLogs(self.connector.logger(), level="ERROR") as logs:
            self.assertFalse(await self.read())
        self.assertIn("less than its amount", "\n".join(logs.output))
        await self.until(lambda: order.current_state is OrderState.PARTIALLY_FILLED)
        self.assertTrue(order.completely_filled_event.is_set())
        self.assertIn(order.client_order_id, self.connector.in_flight_orders)
        self.assertEqual([CREATED, FILL], self.event_names)
        self.stand_in.fill(order.client_order_id, "0.000000001", "98", fee="0.1")
        self.assertTrue(await self.read())
        self.assertEqual((OrderState.FILLED, Decimal(1)), (order.current_state, order.executed_amount_base))
        self.assertEqual(
            [(Decimal("0.999999999"), Decimal(100)), (Decimal("0.000000001"), Decimal(98))],
            [(fill.fill_base_amount, fill.fill_price) for fill in order.order_fills.values()])
        self.assertEqual([CREATED, FILL, FILL, COMPLETED], self.event_names)

    async def test_as_many_decimal_places_as_a_report_may_have_are_booked_to_the_last_one_with_each_fee(self):
        """That is 18. Two totals that differ only in the last digit have ids of their own, also if the order ends then."""
        nearly_all, last_digit = "0." + "9" * 17 + "8", "1E-18"
        for amounts, end, state in (
                ((nearly_all, last_digit, last_digit), None, OrderState.FILLED),
                ((nearly_all, last_digit), PlainDialect.CANCELED, OrderState.CANCELED)):
            with self.subTest(end=end):
                order, total, ids = await self.place(), Decimal(0), []
                order_id = order.client_order_id
                for number, amount in enumerate(amounts, start=1):
                    self.assertIn(order_id, self.connector.in_flight_orders)
                    self.stand_in.fill(order_id, amount, "100", fee="0.1")
                    if number == len(amounts) and end is not None:
                        self.stand_in.end_order(order_id, end)
                    self.assertTrue(await self.read())
                    total += Decimal(amount)
                    ids.append(trade_id_of(order_id, total))
                    self.assertEqual((total, ids), (order.executed_amount_base, list(order.order_fills)))
                self.assertEqual(state, order.current_state)
                self.assertNotIn(order_id, self.connector.in_flight_orders)
                fills, on_exchange = order.order_fills.values(), self.stand_in.orders[order_id]
                self.assertEqual([Decimal(amount) for amount in amounts], [fill.fill_base_amount for fill in fills])
                self.assertEqual(on_exchange.filled_quote, sum(fill.fill_quote_amount for fill in fills))
                self.assertEqual(
                    [[TokenAmount("USD", Decimal("0.1"))]] * len(amounts), [fill.fee.flat_fees for fill in fills])

    async def test_a_report_with_more_digits_is_not_booked_rounded_so_no_later_fill_or_fee_is_lost(self):
        """
        29 nines would become 1, the whole amount. Then the last fill and its fee would find nothing left to book. It does
        not matter which number has too many digits: 18 decimal places, or 27 digits in all, can be compared exactly. That
        goes for the average too, also if nothing is worked out from it or nothing has filled.
        """
        order = await self.place()
        order_id, before = order.client_order_id, self.what_is_known(order)
        of_a_fill = {"filled_amount": "0.5", "filled_value": "50", "average_price": "100", "fee": "0.1", "fee_token": "USD"}
        for changes in (
                {"filled_amount": "0." + "9" * 19}, {"filled_amount": "0." + "9" * 29},
                {"filled_value": "49." + "9" * 19}, {"filled_value": "1234567890." + "1" * 18}, {"filled_value": "1E+27"},
                {"fee": "0." + "0" * 18 + "1"}, {"fee": "-1E-19"}, {"fee": "1E+999999"},
                {"average_price": "99." + "9" * 30}, {"average_price": "1234567890." + "1" * 18},
                {"filled_amount": "0", "filled_value": "0", "average_price": "99." + "9" * 19}):
            for state in (PlainDialect.PARTIALLY_FILLED, PlainDialect.FILLED, PlainDialect.CANCELED, PlainDialect.FAILED):
                with self.subTest(state=state, **changes):
                    self.stand_in.change_next_answer(ORDER_PATH, state=state, **{**of_a_fill, **changes})
                    with self.assertLogs(self.connector.logger(), level="ERROR") as logs:
                        self.assertFalse(await self.read())
                    self.assertIn("more than 18 decimal places or more than 27 digits", "\n".join(logs.output))
                    self.assertEqual(before, self.what_is_known(order))
                    self.assertIn(order_id, self.connector.in_flight_orders)
        self.stand_in.fill(order_id, "1", "100", fee="0.2")
        self.assertTrue(await self.read())
        self.assert_fills(order, ("1", "100"))
        [fill] = order.order_fills.values()
        self.assertEqual([TokenAmount("USD", Decimal("0.2"))], fill.fee.flat_fees)
        self.assertEqual(OrderState.FILLED, order.current_state)
        self.assertEqual([CREATED, FILL, COMPLETED], self.event_names)

    async def test_zeros_at_the_end_do_not_count(self):
        order, zeros = await self.place(), "0" * 30
        self.stand_in.fill(order.client_order_id, "0.5", "100", fee="0.1")
        self.stand_in.change_next_answer(
            ORDER_PATH, filled_amount="0.5" + zeros, filled_value="50." + zeros, fee="0.1" + zeros,
            average_price="100." + zeros)
        self.assertTrue(await self.read())
        self.assert_fills(order, ("0.5", "100"))
        self.assertEqual([TokenAmount("USD", Decimal("0.1"))], order.order_fills[
            trade_id_of(order.client_order_id, Decimal("0.5"))].fee.flat_fees)

    async def test_a_fill_in_an_answer_that_was_under_way_when_the_order_ended_is_booked_all_the_same(self):
        order, request = await self.place(), self.connector._request_order_snapshot

        async def end_meanwhile(order):
            snapshot = await request(order)
            await self.update(order.client_order_id, OrderState.CANCELED)
            return snapshot

        self.patch(self.connector, "_request_order_snapshot", end_meanwhile)
        self.stand_in.fill(order.client_order_id, "0.5", "100", fee="0.1")
        for _ in range(2):
            self.assertTrue(await self.read())
            self.assertEqual(OrderState.CANCELED, order.current_state)
            self.assertEqual([CREATED, CANCELLED, FILL], self.event_names)
            self.assert_fills(order, ("0.5", "100"))
        self.assertEqual(1, self.reads_of(order.client_order_id))

    async def test_so_it_is_if_the_tracker_has_forgotten_the_order_before_the_pass_is_over(self):
        """A pass over many orders can take longer than the tracker keeps an order that has ended."""
        first, second = [await self.place(amount="0.5") for _ in range(2)]
        first_id, tracker = first.client_order_id, self.connector._order_tracker
        request = self.connector._request_order_snapshot

        async def forget_the_first_one(order):
            snapshot = await request(order)
            if order is second and first_id in self.connector.in_flight_orders:
                await self.update(first_id, OrderState.CANCELED)
                tracker._cached_orders.clear()
            return snapshot

        self.patch(self.connector, "_request_order_snapshot", forget_the_first_one)
        for order in (first, second):
            self.stand_in.fill(order.client_order_id, "0.25", "100", fee="0.1")
        for _ in range(2):
            self.assertTrue(await self.read())
            self.assertEqual((OrderState.CANCELED, Decimal("0.25")), (first.current_state, first.executed_amount_base))
            self.assertEqual({trade_id_of(first_id, Decimal("0.25")): (Decimal("0.25"), Decimal(100), REPORTED)},
                             self.rows_of(first))
            self.assertEqual(2, self.event_names.count(FILL))
        # What was booked of it is forgotten too. So it is not asked for any more: its fills would be booked once more.
        self.assertNotIn(first_id, tracker.all_fillable_orders)
        self.assertEqual(OrderState.CANCELED, (await self.connector._request_order_status(first)).new_state)
        self.assertEqual((1, 2), (self.reads_of(first_id), self.event_names.count(FILL)))

    async def test_a_refusal_that_the_tracker_hears_of_after_a_fill_is_a_cancel_and_never_a_completion(self):
        """By the closeness that the base class allows, the second amount is all of the order."""
        for filled in ("0.5", "0.9999999999"):
            for has_client_order_id in (True, False):
                with self.subTest(filled=filled, has_client_order_id=has_client_order_id):
                    self.events.clear()
                    order = await self.place()
                    order_id = order.client_order_id
                    self.stand_in.fill(order_id, filled, "100", fee="0.1")
                    self.assertTrue(await self.read())
                    self.assertEqual(filled != "0.5", order.is_filled)
                    await self.update(
                        order_id if has_client_order_id else None, OrderState.FAILED, order.exchange_order_id)
                    self.assertEqual(OrderState.CANCELED, order.current_state)
                    self.assertEqual([CREATED, FILL, CANCELLED], self.event_names)
                    self.assertNotIn(order_id, self.connector._order_tracker.all_updatable_orders)
                    await self.connector._update_balances()
                    self.assertEqual({}, self.connector._holds)
        # Nor does it come back as a lost one.
        await self.restart()
        self.assertEqual({}, self.connector._order_tracker.all_updatable_orders)

    async def test_an_order_that_counts_as_lost_shortly_before_its_last_fill_is_not_called_complete(self):
        order, tracker = await self.place(), self.connector._order_tracker
        order_id = order.client_order_id
        self.stand_in.fill(order_id, "0.9999999999", "100", fee="0.1")
        self.assertTrue(await self.read())
        self.assertTrue(order.is_filled)
        for _ in range(tracker.lost_order_count_limit + 1):
            await tracker.process_order_not_found(order_id)
        self.assertEqual([CREATED, FILL, FAILURE], self.event_names)
        self.assertEqual([order_id], list(tracker.lost_orders))
        # It is still asked for, also after a restart, and its last fill is booked.
        await self.restart()
        tracker = self.connector._order_tracker
        self.assertEqual([order_id], list(tracker.lost_orders))
        order = tracker.lost_orders[order_id]
        self.stand_in.fill(order_id, "0.0000000001", "98", fee="0.1")
        self.assertTrue(await self.read())
        self.assertEqual(
            [(Decimal("0.9999999999"), Decimal(100)), (Decimal("0.0000000001"), Decimal(98))],
            [(fill.fill_base_amount, fill.fill_price) for fill in order.order_fills.values()])
        self.assertEqual(([FILL], {}), (self.event_names, tracker.lost_orders))

    async def test_the_tracker_does_not_call_an_order_filled_before_all_of_it_is_booked(self):
        """The order goes on, and the next answers have the fills that are missing."""
        order = await self.place()
        for filled, state in ((None, OrderState.OPEN), ("0.5", OrderState.PARTIALLY_FILLED)):
            with self.subTest(filled=filled):
                if filled is not None:
                    self.stand_in.fill(order.client_order_id, filled, "100", fee="0.1")
                    self.assertTrue(await self.read())
                with self.assertLogs(self.connector.logger(), level="ERROR") as logs:
                    await self.update(order.client_order_id, OrderState.FILLED, order.exchange_order_id)
                self.assertIn("less than its amount is booked", "\n".join(logs.output))
                self.assertEqual(state, order.current_state)
                self.assertIn(order.client_order_id, self.connector.in_flight_orders)
        self.stand_in.fill(order.client_order_id, "0.5", "98", fee="0.1")
        self.assertTrue(await self.read())
        self.assertEqual(OrderState.FILLED, order.current_state)
        self.assert_fills(order, ("0.5", "100"), ("0.5", "98"))
        self.assertEqual([CREATED, FILL, FILL, COMPLETED], self.event_names)
