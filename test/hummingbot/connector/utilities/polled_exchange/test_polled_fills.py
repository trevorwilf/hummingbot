"""How fills are booked from the running totals of the exchange: each one once, with its price and fee, and before the end."""

import math
import sys
import time
from decimal import Decimal
from test.hummingbot.connector.utilities.polled_exchange.plain_polled_exchange import (
    ReadingTestCase,
    trade_id_of,
    with_fingerprint,
)
from test.hummingbot.connector.utilities.polled_exchange.polled_stand_in import PlainDialect
from types import SimpleNamespace
from unittest.mock import patch

from hummingbot.client.config.fee_overrides_config_map import fee_overrides_config_map
from hummingbot.client.config.trade_fee_schema_loader import TradeFeeSchemaLoader
from hummingbot.client.settings import AllConnectorSettings
from hummingbot.connector.utilities.polled_exchange.polled_exchange_base import PolledExchangeBase
from hummingbot.core.data_type.common import TradeType
from hummingbot.core.data_type.in_flight_order import OrderState
from hummingbot.core.data_type.trade_fee import AddedToCostTradeFee, DeductedFromReturnsTradeFee, TokenAmount
from hummingbot.core.event.events import OrderFilledEvent
from hummingbot.model.trade_fill import TradeFill
from hummingbot.strategy_v2.models.executors import TrackedOrder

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
                        ("0.2", "90", True, {"filled_value": None}, ["0.2", None, {"USD": "0.1"}]),
                        ("0.2", "100", True, {}, ["0.4", "38.0", {"USD": "0.2"}]),
                        ("0.4", "96", False, {}, ["0.8", "76.4", {"USD": "0.3"}])):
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
        self.assertEqual(["0.2", None, {"USD": "0.1"}], kept)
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
        base, quote, fees = kept
        self.assertEqual([str] * 3, [type(text) for text in (base, quote, fees["USD"])])
        self.assertEqual(
            (on_exchange.filled_base, on_exchange.filled_quote, {"USD": on_exchange.fee}),
            (Decimal(base), Decimal(quote), {token: Decimal(fee) for token, fee in fees.items()}))
        self.assertEqual(with_fingerprint(saved), saved)
        for place, text in enumerate(("0.123456789012345679", "12.3", {"USD": "0"})):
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
        """
        1 percent is what the connector takes for the hold too. It is booked as an amount, and marked in the order and in the
        database.
        """
        self.assertEqual(
            (Decimal(0), [TokenAmount("USD", fill.fill_quote_amount / 100)]), (fill.fee.percent, fill.fee.flat_fees))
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

    async def test_after_a_fill_without_a_known_fee_the_next_one_has_what_the_exchange_names_above_the_estimate(self):
        """No fee was named before. The first fill keeps its estimate of 0.25, which is a part of the 0.40."""
        order = await self.place()
        self.stand_in.fill(order.client_order_id, "0.25", "100")
        self.assertTrue(await self.read())
        self.stand_in.fill(order.client_order_id, "0.25", "100")
        self.stand_in.change_next_answer(ORDER_PATH, fee="0.4", fee_token="USD")
        self.assertTrue(await self.read())
        first, second = order.order_fills.values()
        self.assert_estimated(first, order)
        self.assertEqual(
            (Decimal(0), [TokenAmount("USD", Decimal("0.15"))], REPORTED),
            (second.fee.percent, second.fee.flat_fees, second.source_channel))

    async def test_an_estimate_is_one_amount_in_the_quote_token_for_each_side(self):
        """An executor reads it there."""
        for trade_type, fee_class in (
                (TradeType.BUY, AddedToCostTradeFee), (TradeType.SELL, DeductedFromReturnsTradeFee)):
            with self.subTest(trade_type):
                order = await self.place(trade_type, "0.2")
                self.stand_in.fill(order.client_order_id, "0.1", "100")
                self.assertTrue(await self.read())
                [fill] = order.order_fills.values()
                self.assert_estimated(fill, order)
                tracked = TrackedOrder(order.client_order_id)
                tracked.order = order
                self.assertEqual(
                    (fee_class, "USD", Decimal("0.1")), (type(fill.fee), tracked.fee_asset, tracked.cum_fees_quote))

    async def test_an_estimate_is_the_percentage_of_the_default_fees_when_its_fill_is_booked_and_stays_that(self):
        """The one for a taker, because nobody knows what the order was. The named total is less both estimates."""
        order_id, steps = (await self.place(amount="0.3")).client_order_id, (
            ("0.01", None, "0.1"), ("0.02", None, "0.2"), ("0.03", "0.35", "0.05"))
        for percent, total, _ in steps:
            self.set_default_fees(taker_percent_fee_decimal=Decimal(percent))
            await self.restart()
            order = self.connector.in_flight_orders[order_id]
            self.stand_in.fill(order_id, "0.1", "100")
            self.stand_in.change_next_answer(ORDER_PATH, fee=total, fee_token="USD")
            self.assertTrue(await self.read())
        self.assertEqual(
            [[TokenAmount("USD", Decimal(fee))] for _, _, fee in steps],
            [fill.fee.flat_fees for fill in order.order_fills.values()])
        self.assertEqual((OrderState.FILLED, Decimal("0.35")), (order.current_state, order.cumulative_fee_paid("USD")))

    async def test_an_estimate_is_the_percentage_of_the_value_of_the_fill_and_not_of_the_limit_of_the_order(self):
        """0.25 COIN at 80 USD are 20 USD, and the limit is 100 USD. The estimate stays 0.20 USD after a restart."""
        for is_restarted in (False, True):
            with self.subTest(is_restarted=is_restarted):
                order_id = (await self.place(amount="0.5", price="100")).client_order_id
                for total, fee, source in ((None, "0.2", ESTIMATED), ("0.5", "0.3", REPORTED)):
                    order = self.connector.in_flight_orders[order_id]
                    self.stand_in.fill(order_id, "0.25", "80")
                    self.stand_in.change_next_answer(ORDER_PATH, fee=total, fee_token="USD")
                    self.assertTrue(await self.read())
                    fill = list(order.order_fills.values())[-1]
                    self.assertEqual(
                        (Decimal(20), [TokenAmount("USD", Decimal(fee))], source),
                        (fill.fill_quote_amount, fill.fee.flat_fees, fill.source_channel))
                    if is_restarted and total is None:
                        await self.restart()
                self.assertEqual(
                    [[TokenAmount("USD", Decimal(fee))] for fee in ("0.2", "0.3")],
                    [fill.fee.flat_fees for fill in order.order_fills.values()])
                self.assertEqual((OrderState.FILLED, Decimal("0.5")), (order.current_state, order.cumulative_fee_paid("USD")))

    async def test_a_percentage_that_the_owner_has_set_changes_no_estimate_and_can_only_raise_the_hold(self):
        """
        The settings write it over the default for good, as soon as somebody asks for the fees. The second connector of the
        same process always comes after that, and the first one too if somebody has asked before. None of them may take it for
        the default. And the hold is never less than what the fill costs with its estimate, which is 10.10 USD.
        """
        for is_asked_before in (False, True):
            for percent, hold in (("0", "10.1"), ("5", "10.5")):
                with self.subTest(is_asked_before=is_asked_before, percent=percent):
                    self.set_default_fees()
                    with patch.dict(fee_overrides_config_map, {
                            "plain_polled_taker_percent_fee": SimpleNamespace(value=Decimal(percent))}):
                        if is_asked_before:
                            schema = TradeFeeSchemaLoader.configured_schema_for_exchange("plain_polled")
                            self.assertIs(sys.modules[self.UTILS].DEFAULT_FEES, schema)
                            self.assertEqual(Decimal(percent) / 100, schema.taker_percent_fee_decimal)
                        for _ in range(2):
                            await self.restart()
                            order = await self.place(amount="0.1")
                            self.assertEqual(("USD", Decimal(hold)), self.connector._holds[order.client_order_id])
                            self.stand_in.fill(order.client_order_id, "0.1", "100")
                            self.assertTrue(await self.read())
                            [fill] = order.order_fills.values()
                            self.assert_estimated(fill, order)
                            self.assertLessEqual(
                                fill.fill_quote_amount + fill.fee.flat_fees[0].amount, Decimal(hold))
                            self.assertEqual(OrderState.FILLED, order.current_state)

    async def test_no_connector_is_made_if_its_fees_are_more_than_a_percentage_in_the_quote_token(self):
        """Whether DEFAULT_FEES say so or what the owner has set in their place. A percentage that is no number is none."""
        charge, refusal = [TokenAmount("USD", Decimal("0.05"))], "The fees of plain_polled have a fixed charge, a token"
        for changes in (
                {"maker_fixed_fees": charge}, {"taker_fixed_fees": charge}, {"percent_fee_token": "COIN"},
                {"percent_fee_token": "THIRD"}, {"buy_percent_fee_deducted_from_returns": True},
                {"taker_percent_fee_decimal": Decimal("NaN")}, {"taker_percent_fee_decimal": Decimal("sNaN")},
                {"taker_percent_fee_decimal": Decimal("Infinity")}, {"maker_percent_fee_decimal": Decimal("NaN")},
                {"maker_percent_fee_decimal": Decimal("-Infinity")}):
            with self.subTest(**changes):
                self.set_default_fees(**changes)
                with self.assertRaisesRegex(ValueError, refusal):
                    self.new_connector([self.PAIR])
        for name, value in (
                ("percent_fee_token", "THIRD"), ("taker_percent_fee", Decimal("NaN")), ("maker_percent_fee", Decimal("NaN"))):
            with self.subTest(name=name):
                self.set_default_fees()
                self.new_connector([self.PAIR])
                with patch.dict(fee_overrides_config_map, {f"plain_polled_{name}": SimpleNamespace(value=value)}):
                    with self.assertRaisesRegex(ValueError, refusal):
                        self.new_connector([self.PAIR])

    async def test_without_default_fees_no_connector_is_made_that_trades(self):
        """The settings take such a file for 0 percent, so nobody else would say it."""
        for text in ("", "DEFAULT_FEES = None\n"):
            with self.subTest(text):
                self.write_utils(text)
                with self.assertRaisesRegex(ValueError, "plain_polled_utils has no DEFAULT_FEES"):
                    self.new_connector([self.PAIR])
                self.set_default_fees()
                self.assertEqual(Decimal("0.01"), self.new_connector([self.PAIR])._default_fee_percent)

    async def test_without_trading_it_is_made_and_one_line_says_that_they_are_missing(self):
        for text in ("", "DEFAULT_FEES = None\n"):
            with self.subTest(text):
                self.write_utils(text)
                with self.assertLogs(self.connector.logger(), level="WARNING") as logs:
                    connector = self.new_connector([self.PAIR], trading_required=False)
                [line] = [record.getMessage() for record in logs.records]
                self.assertIn("plain_polled_utils has no DEFAULT_FEES", line)
                self.assertIsNone(connector._default_fee_percent)  # not known, and not zero

    async def test_an_exchange_that_the_settings_do_not_know_yet_can_be_made(self):
        """It is not there before the last phase of its connector, and has no fees that could be refused."""
        with patch.dict(AllConnectorSettings.get_connector_settings()):
            del AllConnectorSettings.get_connector_settings()["plain_polled"]
            self.assertEqual("plain_polled", self.new_connector([self.PAIR]).name)

    async def test_there_a_fill_with_a_named_fee_is_booked_and_one_without_waits_for_it(self):
        """Nothing says an estimate there. The fee is never zero because of that, and the order goes on until it is named."""
        order_id = (await self.place(TradeType.SELL)).client_order_id
        with patch.dict(AllConnectorSettings.get_connector_settings()):
            del AllConnectorSettings.get_connector_settings()["plain_polled"]
            await self.restart()
            order = self.connector.in_flight_orders[order_id]
            for number, state in enumerate((OrderState.PARTIALLY_FILLED, OrderState.FILLED), start=1):
                before = order.current_state
                self.stand_in.fill(order_id, "0.5", "100", fee="0.1")
                self.stand_in.change_next_answer(ORDER_PATH, fee=None)
                with self.assertLogs(self.connector.logger(), level="ERROR") as logs:
                    self.assertFalse(await self.read())
                self.assertIn("The fee of a new fill is not known", "\n".join(logs.output))
                self.assertEqual((before, number - 1), (order.current_state, len(order.order_fills)))
                self.assertTrue(await self.read())
                self.assertEqual((state, number), (order.current_state, len(order.order_fills)))
            self.assertEqual(
                [(DeductedFromReturnsTradeFee, [TokenAmount("USD", Decimal("0.1"))], REPORTED)] * 2,
                [(type(fill.fee), fill.fee.flat_fees, fill.source_channel) for fill in order.order_fills.values()])

    async def test_a_total_in_another_token_leaves_the_estimates_as_they_are_and_one_line_says_so(self):
        """
        Each fill is 25 USD, so each estimate is 0.25 USD. The exchange names a total with the second and the fourth fill, in
        COIN or in a token of no side. Each time the fill gets what is not booked yet in that token, and nothing is taken off
        for an estimate. A restart before each fill makes no difference, for the line neither.
        """
        for token in ("COIN", "THIRD"):
            for is_restarted in (False, True):
                with self.subTest(token=token, is_restarted=is_restarted):
                    order_id = (await self.place()).client_order_id
                    with self.assertLogs(level="WARNING") as logs:
                        for total in (None, "0.004", None, "0.01"):
                            if is_restarted:
                                await self.restart()
                            order = self.connector.in_flight_orders[order_id]
                            self.stand_in.fill(order_id, "0.25", "100")
                            self.stand_in.change_next_answer(ORDER_PATH, fee=total, fee_token=token)
                            self.assertTrue(await self.read())
                    self.assertEqual(OrderState.FILLED, order.current_state)
                    self.assertEqual(
                        [[TokenAmount(*fee)] for fee in (
                            ("USD", Decimal("0.25")), (token, Decimal("0.004")), ("USD", Decimal("0.25")),
                            (token, Decimal("0.006")))],
                        [fill.fee.flat_fees for fill in order.order_fills.values()])
                    self.assertEqual(
                        [ESTIMATED, REPORTED, ESTIMATED, REPORTED],
                        [fill.source_channel for fill in order.order_fills.values()])
                    [line] = [record.getMessage() for record in logs.records if "set one token off" in record.getMessage()]
                    self.assertIn(f"Order {order_id} has fees in USD and {token} now", line)

    async def test_no_estimate_is_taken_from_a_total_in_a_token_that_has_no_price_here(self):
        order = await self.place()
        for total, fee in ((None, None), ("0.5", "0.5"), (None, None), ("0.75", "0.25")):
            self.stand_in.fill(order.client_order_id, "0.25", "100")
            self.stand_in.change_next_answer(ORDER_PATH, fee=total, fee_token="THIRD")
            self.assertTrue(await self.read())
            fill = list(order.order_fills.values())[-1]
            if fee is None:
                self.assert_estimated(fill, order)
            else:
                self.assertEqual([TokenAmount("THIRD", Decimal(fee))], fill.fee.flat_fees)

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

    async def test_the_fee_of_a_fill_is_the_named_total_less_all_that_is_booked(self):
        """Each estimate is 0.10 and counts as booked. A total that comes without a new fill does not count."""
        await self.assert_fees(
            await self.place(), (True, None, None), (True, "0.4", "0.3"), (True, "0.45", "0.05"), (True, None, None),
            (True, "0.7", "0.15"), (True, None, None), (False, "0.9", None), (True, "1.0", "0.2"), (True, "1.2", "0.2"))

    async def test_after_a_restart_that_is_so_too(self):
        """The sum is saved with the order and under its fingerprint, as a part of the last booked report."""
        order_id = (await self.place()).client_order_id
        for steps, report in (
                (((True, None, None),), ["0.1", "10.0", {"USD": "0.100"}]),
                (((True, "0.4", "0.3"),), ["0.2", "20.0", {"USD": "0.400"}]),
                (((True, "0.45", "0.05"), (True, None, None), (False, "0.9", None)), ["0.4", "40.0", {"USD": "0.550"}]),
                (((True, "1.0", "0.45"),), ["0.5", "50.0", {"USD": "1.000"}]),
                (((True, "1.1", "0.1"),), ["0.6", "60.0", {"USD": "1.100"}])):
            await self.assert_fees(self.connector.in_flight_orders[order_id], *steps)
            saved = self.saved_orders()[order_id]
            self.assertEqual(report, saved["polled_report"])
            self.assertEqual(with_fingerprint(saved), saved)
            await self.restart()
            self.assertEqual({}, self.connector._damaged_orders)

    async def test_a_fee_that_rises_without_a_new_fill_is_only_seen_with_the_next_one(self):
        """
        0.10, then 0.35 without a fill, then 0.45 with one: the trades have 0.10 and 0.35. The step in between saves nothing
        and books nothing, so a restart before each step makes no difference. The second fill is the last one, so in the next
        round no other order is open that would get the changed answers.

        The recorder saves an order together with its fill, a moment before its state goes on. So after a restart it is OPEN
        until the first answer, whatever that says of the fee. Nothing else may differ after the step in between.
        """
        for is_restarted in (False, True):
            with self.subTest(is_restarted=is_restarted):
                order_id = (await self.place(amount="0.2")).client_order_id
                for step in ((True, "0.10", "0.10"), (False, "0.35", None), (True, "0.45", "0.35")):
                    if is_restarted:
                        await self.restart()
                    order = self.connector.in_flight_orders[order_id]
                    before, *others_before = self.what_is_known(order)
                    await self.assert_fees(order, step)
                    after, *others_after = self.what_is_known(order)
                    if step[0]:
                        self.assertNotEqual((before, others_before), (after, others_after))
                        continue
                    self.assertEqual(OrderState.PARTIALLY_FILLED, order.current_state)
                    if is_restarted:
                        self.assertEqual(str(OrderState.OPEN.value), before["last_state"])
                        before = {**before, **{name: after[name] for name in ("last_state", "last_update_timestamp")}}
                    self.assertEqual((before, others_before), (after, others_after))
                self.assertEqual(
                    [[TokenAmount("USD", Decimal(fee))] for fee in ("0.10", "0.35")],
                    [fill.fee.flat_fees for fill in order.order_fills.values()])
                self.assertEqual((OrderState.FILLED, Decimal("0.45")), (
                    order.current_state, order.cumulative_fee_paid("USD")))

    async def test_if_the_order_ends_first_the_line_about_the_end_names_the_amount(self):
        """
        Only the report with the end counts, whatever the exchange has said before it and whether there was a restart. The
        fee of the fill is 0.10, named or as an estimate.
        """
        for first, totals, is_restarted, amount in (
                ("0.1", ("0.35",), False, "0.25"), ("0.1", ("0.2", "0.35"), False, "0.25"),
                ("0.1", ("0.35", "0.35"), True, "0.25"), (None, ("0.35",), True, "0.250")):
            with self.subTest(first=first, totals=totals, is_restarted=is_restarted):
                order_id = (await self.place(amount="0.2")).client_order_id
                await self.assert_fees(
                    self.connector.in_flight_orders[order_id], (True, first, first),
                    *((False, total, None) for total in totals[:-1]))
                if is_restarted:
                    await self.restart()
                order = self.connector.in_flight_orders[order_id]
                self.stand_in.end_order(order_id, PlainDialect.CANCELED)
                self.stand_in.change_next_answer(ORDER_PATH, fee=totals[-1], fee_token="USD")
                with self.assertLogs(self.connector.logger(), level="WARNING") as logs:
                    for _ in range(2):
                        self.assertTrue(await self.read())
                [line] = [record.getMessage() for record in logs.records]
                self.assertIn(
                    f"Order {order_id} has ended as CANCELED, and the exchange names {amount} USD more of fee", line)
                self.assertEqual((OrderState.CANCELED, 1), (order.current_state, len(order.order_fills)))
                self.assertEqual(Decimal("0.1"), order.cumulative_fee_paid("USD"))

    async def test_so_it_does_for_a_total_in_a_token_in_which_nothing_was_booked(self):
        """The estimate in USD stays, and is not taken off."""
        order = await self.place(amount="0.2")
        await self.assert_fees(order, (True, None, None))
        self.stand_in.end_order(order.client_order_id, PlainDialect.CANCELED)
        self.stand_in.change_next_answer(ORDER_PATH, fee="0.002", fee_token="COIN")
        with self.assertLogs(self.connector.logger(), level="WARNING") as logs:
            self.assertTrue(await self.read())
        [line] = [record.getMessage() for record in logs.records]
        self.assertIn("the exchange names 0.002 COIN more of fee than was booked in that token", line)
        [fill] = order.order_fills.values()
        self.assert_estimated(fill, order)
        self.assertEqual(OrderState.CANCELED, order.current_state)

    async def test_without_such_a_rise_there_is_no_line(self):
        """The last report has the kept fee again, or none, or a lower one. Or it names what was booked as an estimate."""
        for first, totals in (
                ("0.1", ("0.3", "0.1", "0.1")), ("0.1", ("0.2", None)), ("0.1", ("0.05",)), (None, ("0.1",))):
            with self.subTest(first=first, totals=totals):
                order = await self.place(amount="0.2")
                await self.assert_fees(order, (True, first, first), *((False, total, None) for total in totals[:-1]))
                self.stand_in.end_order(order.client_order_id, PlainDialect.CANCELED)
                self.stand_in.change_next_answer(ORDER_PATH, fee=totals[-1], fee_token="USD")
                with self.assertNoLogs(self.connector.logger(), level="WARNING"):
                    self.assertTrue(await self.read())
                self.assertEqual(OrderState.CANCELED, order.current_state)

    async def test_after_every_fill_with_a_named_total_the_fees_of_the_trades_add_up_to_it(self):
        """
        Each estimate is 0.10. It stays in its trade, marked as one, and the next named fee is so much lower. In the second
        order it was too high, so that fee is below zero. The fourth fill is the last one of each order.
        """
        for steps in (
                ((True, "0.40", "0.40"), (True, None, None), (True, "0.90", "0.40"), (True, "1.00", "0.10")),
                ((True, None, None), (True, "0.05", "-0.05"), (True, None, None), (True, "0.12", "-0.03"))):
            for is_restarted in (False, True):
                order_id = (await self.place(amount="0.4")).client_order_id
                for step in steps:
                    if is_restarted:
                        await self.restart()
                    order = self.connector.in_flight_orders[order_id]
                    await self.assert_fees(order, step)
                    if step[1] is not None:
                        self.assertEqual(Decimal(step[1]), order.cumulative_fee_paid("USD"))
                self.assertEqual((OrderState.FILLED, 4), (order.current_state, len(order.order_fills)))

    async def test_a_named_total_is_less_what_is_booked_in_its_own_token_if_the_exchange_goes_over_to_another_one(self):
        """From USD to COIN and back."""
        order, steps = await self.place(), (
            ("0.1", "USD", "0.1"), ("0.002", "COIN", "0.002"), ("0.003", "COIN", "0.001"), ("0.3", "USD", "0.2"))
        with self.assertLogs(self.connector.logger(), level="WARNING") as logs:
            for total, token, fee in steps:
                self.stand_in.fill(order.client_order_id, "0.25", "100")
                self.stand_in.change_next_answer(ORDER_PATH, fee=total, fee_token=token)
                self.assertTrue(await self.read())
                fill = list(order.order_fills.values())[-1]
                self.assertEqual(
                    ([TokenAmount(token, Decimal(fee))], REPORTED), (fill.fee.flat_fees, fill.source_channel))
        [line] = [record.getMessage() for record in logs.records]
        self.assertIn(f"Order {order.client_order_id} has fees in USD and COIN now", line)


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

    async def test_a_refusal_that_a_report_names_after_a_fill_is_a_cancel_and_never_a_completion(self):
        """By the closeness that the base class allows, the second amount is all of the order."""
        for filled in ("0.5", "0.9999999999"):
            with self.subTest(filled=filled):
                self.events.clear()
                order = await self.place()
                order_id = order.client_order_id
                self.stand_in.fill(order_id, filled, "100", fee="0.1")
                self.assertTrue(await self.read())
                self.assertEqual(filled != "0.5", order.is_filled)
                self.stand_in.end_order(order_id, PlainDialect.FAILED)
                self.assertTrue(await self.read())
                self.assertEqual(OrderState.CANCELED, order.current_state)
                self.assertEqual([CREATED, FILL, CANCELLED], self.event_names)
                self.assertNotIn(order_id, self.connector._order_tracker.all_updatable_orders)
                await self.connector._update_balances()
                self.assertEqual({}, self.connector._holds)
        # Nor does it come back with the next start.
        await self.restart()
        self.assertEqual({}, self.connector._order_tracker.all_updatable_orders)

    async def test_the_tracker_does_not_call_an_order_filled_before_all_of_it_is_booked(self):
        """The order goes on, and the next answers have the fills that are missing."""
        order = await self.place()
        for filled, state in ((None, OrderState.OPEN), ("0.5", OrderState.PARTIALLY_FILLED)):
            with self.subTest(filled=filled):
                if filled is not None:
                    self.stand_in.fill(order.client_order_id, filled, "100", fee="0.1")
                    self.assertTrue(await self.read())
                with self.assertLogs(self.connector.logger(), level="WARNING") as logs:
                    await self.update(order.client_order_id, OrderState.FILLED, order.exchange_order_id)
                [line] = [record.getMessage() for record in logs.records]
                self.assertIn(f"An end of order {order.client_order_id} (FILLED) is not applied", line)
                self.assertEqual(state, order.current_state)
                self.assertIn(order.client_order_id, self.connector.in_flight_orders)
        self.stand_in.fill(order.client_order_id, "0.5", "98", fee="0.1")
        self.assertTrue(await self.read())
        self.assertEqual(OrderState.FILLED, order.current_state)
        self.assert_fills(order, ("0.5", "100"), ("0.5", "98"))
        self.assertEqual([CREATED, FILL, FILL, COMPLETED], self.event_names)
