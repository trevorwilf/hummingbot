"""How fills are booked from the running totals of the exchange: each one once, with its price and fee, and before the end."""

from decimal import Decimal
from test.hummingbot.connector.utilities.polled_exchange.plain_polled_exchange import (
    ReadingTestCase,
    trade_id_of,
    with_fingerprint,
)
from test.hummingbot.connector.utilities.polled_exchange.polled_stand_in import PlainDialect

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
                ("more digits than can be booked", "0.5" + "0" * 27 + "1", "75"),
                ("more digits than can be booked", "0." + "9" * 29, "75")):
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
        for value in (None, "50", "49", "NaN", "Infinity"):
            for state in (PlainDialect.PARTIALLY_FILLED, PlainDialect.CANCELED):
                with self.subTest(value=value, state=state):
                    await self.assert_not_used(
                        "The price of a new fill", state=state, filled_amount="0.75", filled_value=value)
        self.stand_in.fill(self.order.client_order_id, "0.25", "98", fee="0.1")
        self.assertTrue(await self.read())
        self.assert_fills(self.order, ("0.5", "100"), ("0.25", "98"))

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


class TestAnOrderThatCameBackWithoutItsValue(FillsTestCase):
    async def bring_back(self, fills_left_out):
        """
        An order that has filled 0.2 COIN at 80 and 0.2 at 100, so 36 USD. After the restart it has the filled amount, but no
        value, and not the first ones of its fills.
        """
        order_id = (await self.place()).client_order_id
        for price in ("80", "100"):
            self.stand_in.fill(order_id, "0.2", price, fee="0.1")
            self.assertTrue(await self.read())
        saved = self.saved_orders()[order_id]
        self.assertEqual((2, Decimal(36)), (len(saved["order_fills"]), Decimal(saved["executed_amount_quote"])))
        await self.restart_with({order_id: with_fingerprint({
            **saved, "executed_amount_quote": "0", "order_fills": dict(list(saved["order_fills"].items())[fills_left_out:])})})
        order = self.connector.in_flight_orders[order_id]
        self.assertEqual((Decimal("0.4"), Decimal(0)), (order.executed_amount_base, order.executed_amount_quote))
        self.assertEqual(2 - fills_left_out, len(order.order_fills))
        return order

    async def test_with_all_its_fills_each_next_one_has_its_own_price(self):
        """The fills say the value. By the average of 92 USD the values of all fills would lack 0.8 USD of the 55.2."""
        order = await self.bring_back(fills_left_out=0)
        before = ("0.2", "80"), ("0.2", "100")
        self.stand_in.fill(order.client_order_id, "0.2", "96", fee="0.1")
        self.stand_in.change_next_answer(ORDER_PATH, average_price=None)  # nobody needs it here
        self.assertTrue(await self.read())
        self.assert_fills(order, *before, ("0.2", "96"), reported=1)
        self.stand_in.fill(order.client_order_id, "0.4", "95", fee="0.1")
        self.assertTrue(await self.read())
        self.assert_fills(order, *before, ("0.2", "96"), ("0.4", "95"), reported=2)
        self.assertEqual(OrderState.FILLED, order.current_state)

    async def test_without_some_of_its_fills_the_next_one_has_the_average_price_and_the_one_after_that_its_own(self):
        """The value of the next fill is 18.4 USD, and not the 55.2 of all of them: an executor adds up the values."""
        for fills_left_out in (1, 2):
            with self.subTest(fills_left_out=fills_left_out):
                order = await self.bring_back(fills_left_out)
                order_id, fills_before = order.client_order_id, len(order.order_fills)
                # Without an average nobody knows the price. The value alone would make it 276 USD.
                self.stand_in.fill(order_id, "0.2", "96", fee="0.1")
                self.stand_in.change_next_answer(ORDER_PATH, average_price=None)
                with self.assertLogs(self.connector.logger(), level="ERROR") as logs:
                    self.assertFalse(await self.read())
                self.assertIn("The price of a new fill", "\n".join(logs.output))
                self.assertEqual(Decimal("0.4"), order.executed_amount_base)
                self.assertTrue(await self.read())
                self.stand_in.fill(order_id, "0.4", "95", fee="0.1")
                self.assertTrue(await self.read())
                self.assertEqual(
                    [(trade_id_of(order_id, Decimal(filled)), Decimal(amount), Decimal(price), Decimal(value))
                     for filled, amount, price, value in (("0.6", "0.2", "92", "18.4"), ("1", "0.4", "95", "38"))],
                    [(fill.trade_id, fill.fill_base_amount, fill.fill_price, fill.fill_quote_amount)
                     for fill in list(order.order_fills.values())[fills_before:]])
                self.assertEqual((Decimal(1), Decimal("93.2")), (order.executed_amount_base, order.executed_amount_quote))
                self.assertEqual(OrderState.FILLED, order.current_state)

    async def test_an_answer_without_a_new_fill_gives_the_value_back_and_the_next_fill_has_its_own_price(self):
        """
        The exchange says 36 USD for the 0.4 COIN that are booked. That is saved with the order, so another restart does not
        lose it. Then nobody needs the average, by which the next fill would have 18.4 USD instead of its 19.2.
        """
        for fills_left_out in (0, 1, 2):
            for is_restarted in (False, True):
                with self.subTest(fills_left_out=fills_left_out, is_restarted=is_restarted):
                    order = await self.bring_back(fills_left_out)
                    order_id, fills_before = order.client_order_id, len(order.order_fills)
                    self.assertTrue(await self.read())
                    self.assertEqual((Decimal(36), fills_before), (order.executed_amount_quote, len(order.order_fills)))
                    saved = self.saved_orders()[order_id]
                    self.assertEqual(Decimal(36), Decimal(saved["executed_amount_quote"]))
                    self.assertEqual(with_fingerprint(saved), saved)
                    if is_restarted:
                        await self.restart()
                        self.assertEqual({}, self.connector._damaged_orders)
                        order = self.connector.in_flight_orders[order_id]
                    self.stand_in.fill(order_id, "0.2", "96", fee="0.1")
                    self.stand_in.change_next_answer(ORDER_PATH, average_price=None)
                    self.assertTrue(await self.read())
                    self.assertEqual(fills_before + 1, len(order.order_fills))
                    fill = list(order.order_fills.values())[-1]
                    self.assertEqual(
                        (trade_id_of(order_id, Decimal("0.6")), Decimal("0.2"), Decimal(96), Decimal("19.2")),
                        (fill.trade_id, fill.fill_base_amount, fill.fill_price, fill.fill_quote_amount))
                    self.assertEqual(
                        (Decimal("0.6"), Decimal("55.2")), (order.executed_amount_base, order.executed_amount_quote))

    async def test_an_answer_without_a_new_fill_and_without_a_usable_value_does_not_say_it(self):
        order = await self.bring_back(fills_left_out=1)
        for value in (None, "0", "-36", "NaN", "Infinity"):
            with self.subTest(value):
                self.stand_in.change_next_answer(ORDER_PATH, filled_value=value)
                self.assertTrue(await self.read())
                self.assertEqual(Decimal(0), order.executed_amount_quote)
        self.assertTrue(await self.read())
        self.assertEqual(Decimal(36), order.executed_amount_quote)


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
        for changes in ({"fee": None}, {"fee": "NaN"}, {"fee": "Infinity"}, {"fee_token": None}, {"fee_token": ""}):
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

    async def test_once_the_total_of_all_fills_before_is_known_the_fee_of_the_next_one_is_too(self):
        """Also if some of them are booked with an estimate, and if that total came without a new fill."""
        await self.assert_fees(
            await self.place(), (True, None, None), (True, "0.4", None), (True, "0.45", "0.05"), (True, None, None),
            (True, "0.7", None), (True, None, None), (False, "0.9", None), (True, "1.0", "0.1"))

    async def test_after_a_restart_that_total_is_still_known(self):
        """It is saved with the order and under its fingerprint, also if it came without a new fill."""
        order_id = (await self.place()).client_order_id
        for steps, total in (
                (((True, None, None), (True, "0.4", None)), ["USD", "0.4", "0.2"]),
                (((True, "0.45", "0.05"), (True, None, None), (False, "0.9", None)), ["USD", "0.9", "0.4"]),
                (((True, "1.0", "0.1"),), ["USD", "1.0", "0.5"])):
            await self.assert_fees(self.connector.in_flight_orders[order_id], *steps)
            saved = self.saved_orders()[order_id]
            self.assertEqual(total, saved["polled_fee_total"])
            self.assertEqual(with_fingerprint(saved), saved)
            await self.restart()
            self.assertEqual({}, self.connector._damaged_orders)

    async def test_a_total_from_before_the_last_fill_does_not_say_the_fee_of_the_next_one_after_a_restart_either(self):
        """The exchange has not said the fee of the second fill, so the total that was saved is not the one before the third."""
        order_id = (await self.place()).client_order_id
        await self.assert_fees(self.connector.in_flight_orders[order_id], (True, "0.4", "0.4"), (True, None, None))
        self.assertEqual(["USD", "0.4", "0.1"], self.saved_orders()[order_id]["polled_fee_total"])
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

    async def test_as_many_digits_as_a_decimal_counts_with_are_booked_to_the_last_one_with_each_fee(self):
        """That is 28. Two totals that differ only in the last digit have ids of their own, also if the order ends then."""
        nearly_all, last_digit = "0." + "9" * 27 + "8", "1E-28"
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

    async def test_a_total_with_more_digits_is_not_booked_rounded_so_no_later_fill_or_fee_is_lost(self):
        """
        29 nines would become 1, the whole amount. So would the sum of the second case: both of its totals have at most 28
        digits, but the difference has more. Then the last fill and its fee would find nothing left to book.
        """
        first = "0." + "0" * 27 + "15"
        for booked, total in ((None, "0." + "9" * 29), (first, "0." + "9" * 28)):
            with self.subTest(booked=booked, total=total):
                order = await self.place()
                order_id = order.client_order_id
                if booked is not None:
                    self.stand_in.fill(order_id, booked, "100", fee="0.1")
                    self.assertTrue(await self.read())
                    self.assertEqual(Decimal(booked), order.executed_amount_base)
                before = self.what_is_known(order)
                for state in (
                        PlainDialect.PARTIALLY_FILLED, PlainDialect.FILLED, PlainDialect.CANCELED, PlainDialect.FAILED):
                    self.stand_in.change_next_answer(
                        ORDER_PATH, state=state, filled_amount=total, filled_value="99.99", fee="0.1", fee_token="USD")
                    with self.assertLogs(self.connector.logger(), level="ERROR") as logs:
                        self.assertFalse(await self.read())
                    self.assertIn("more digits than can be booked", "\n".join(logs.output))
                    self.assertEqual(before, self.what_is_known(order))
                    self.assertIn(order_id, self.connector.in_flight_orders)
                if booked is None:
                    self.stand_in.fill(order_id, "1", "100", fee="0.2")
                    self.assertTrue(await self.read())
                    self.assert_fills(order, ("1", "100"))
                    [fill] = order.order_fills.values()
                    self.assertEqual([TokenAmount("USD", Decimal("0.2"))], fill.fee.flat_fees)
                    self.assertEqual(OrderState.FILLED, order.current_state)
                    self.assertEqual([CREATED, FILL, COMPLETED], self.event_names)
                else:
                    self.stand_in.end_order(order_id, PlainDialect.CANCELED)
                    self.assertTrue(await self.read())
                    self.assertEqual((OrderState.CANCELED, 1), (order.current_state, len(order.order_fills)))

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
