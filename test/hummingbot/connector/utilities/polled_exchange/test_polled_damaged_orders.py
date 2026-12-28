"""The one rule for a saved order that is damaged: it is kept as it is, it is reported, and no new order is sent."""

import json
import os
from decimal import Decimal
from fractions import Fraction
from test.hummingbot.connector.utilities.polled_exchange.plain_polled_exchange import (
    PlacingTestCase,
    PlainPolledExchange,
    trade_id_of,
)
from test.hummingbot.connector.utilities.polled_exchange.polled_stand_in import PlainDialect
from unittest.mock import patch

from hummingbot.connector.utilities.polled_exchange import polled_constants as CONSTANTS
from hummingbot.core.data_type.cancellation_result import CancellationResult
from hummingbot.core.data_type.common import TradeType
from hummingbot.core.data_type.in_flight_order import OrderState
from hummingbot.model.market_state import MarketState
from hummingbot.model.trade_fill import TradeFill

UNKNOWN = CONSTANTS.UNKNOWN_EXCHANGE_ORDER_ID
CANCEL_PATH = PlainDialect.CANCEL_PATH
PLACE_PATH = PlainDialect.PLACE_PATH

# No number at all, or one that no order can have. True and the list would be read as 1.
WRONG_NUMBERS = ("NaN", "sNaN", "Infinity", "-1", "no number", None, True, [0, [1], 0])


async def place_cancel(connector, order_id, tracked_order):
    """Asks the stand-in. The base class of this phase does not say yet how an order is cancelled."""
    await connector._api_post(
        path_url=CANCEL_PATH, is_auth_required=True, data={"client_order_id": order_id})
    return True


class DamagedOrdersTestCase(PlacingTestCase):
    """
    The exchange has 900 USD and 2 COIN available. Two buy orders for 1 COIN at 100 USD are saved, each with an unknown
    outcome and a hold of 101 USD. 0.25 COIN of the first one are filled. That is the one that a test damages.
    """

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.patch(PlainPolledExchange, "_place_cancel", place_cancel)
        orders = []
        for _ in range(2):
            self.stand_in.refuse_next(PLACE_PATH, 503, "BUSY", is_carried_out=True)
            orders.append(await self.place())
        self.fill(orders[0], "0.25")
        self.wrong_id, self.good_id = [order.client_order_id for order in orders]
        self.saved = self.saved_orders()
        self.wrong = self.saved[self.wrong_id]
        [(self.trade_id, self.trade)] = self.wrong["order_fills"].items()

    @property
    def available(self):
        return self.connector.get_available_balance("USD")

    def save(self, orders):
        """The database has these from now on, as if they had been saved like that."""
        with self.sql.get_new_session() as session:
            with session.begin():
                session.query(MarketState).one().saved_state = orders

    def saved_under(self, config_file):
        with self.sql.get_new_session() as session:
            row = session.query(MarketState).filter(MarketState.config_file_path == config_file).one_or_none()
            return {} if row is None else row.saved_state

    def text_of(self, saved_order):
        return json.dumps(saved_order)  # the order of the fields counts too

    def fills(self, *changes):
        """One saved fill for each of these, each like the real one with these changes. Their trade ids are right."""
        fills, filled = {}, Decimal(0)
        for change in changes:
            fill = {**self.trade, **change}
            filled += Decimal(fill["fill_base_amount"])
            fill["trade_id"] = trade_id_of(self.wrong_id, filled)
            fills[fill["trade_id"]] = fill
        self.assertEqual(len(changes), len(fills))
        return fills

    async def restart_and_get_errors(self):
        with self.assertLogs(self.connector.logger(), level="ERROR") as logs:
            await self.restart()
        return [record.getMessage() for record in logs.records]

    async def start_with(self, wrong, is_first=True):
        """A new start with this in place of the first order, before or after the good one. Gives the errors in the log."""
        rows = [(self.wrong_id, wrong), (self.good_id, self.saved[self.good_id])]
        self.save(dict(rows if is_first else reversed(rows)))
        return await self.restart_and_get_errors()

    async def assert_refused(self, *names, **order):
        """No request leaves, everybody hears of the end, and one error line and the event say because of which order."""
        sent, failures = len(self.sent_orders()), len(self.failed.event_log)
        with self.assertLogs(self.connector.logger(), level="ERROR") as logs:
            refused = await self.place(**order)
        self.assertEqual((OrderState.FAILED, sent), (refused.current_state, len(self.sent_orders())))
        self.assertEqual(failures + 1, len(self.failed.event_log))
        failure = self.failed.event_log[-1]
        self.assertEqual((refused.client_order_id, "OrderNotSentError"), (failure.order_id, failure.error_type))
        [line] = [record.getMessage() for record in logs.records]
        self.assertIn(refused.client_order_id, line)
        for text in (line, failure.error_message):
            self.assertIn("No new order is sent", text)
            for name in names:
                self.assertIn(name, text)
        self.assertNotIn(refused.client_order_id, self.connector.in_flight_orders)

    async def assert_kept(self, errors, wrong, pair="COIN-USD"):
        """The damaged order is reported once, not tracked, and saved as it was. The good one is back. No order is sent."""
        [error] = errors
        self.assertIn("No new order is sent", error)
        self.assertIn(f"{self.wrong_id} of {pair}", error)
        self.assertNotIn(self.good_id, error)
        self.assertEqual([self.good_id], list(self.connector._order_tracker.all_updatable_orders))
        self.assertEqual([self.good_id], [order.client_order_id for order in self.connector.limit_orders])
        self.assertEqual({self.good_id: ("USD", Decimal(101))}, self.connector._holds)
        self.assertEqual(Decimal(799), self.available)
        await self.assert_refused(f"{self.wrong_id} of {pair}")
        self.assertTrue(self.connector._commit_tracking_states())
        self.assertEqual({self.wrong_id, self.good_id}, set(self.saved_orders()))
        self.assertEqual(self.text_of(wrong), self.text_of(self.saved_orders()[self.wrong_id]))

    async def assert_nothing_is_stopped(self, tracked):
        """The start reports no error, and the next order is sent."""
        with self.assertNoLogs(self.connector.logger(), level="ERROR"):
            await self.restart()
            self.assertEqual(tracked, set(self.connector._order_tracker.all_updatable_orders))
            order = await self.place(amount="0.1")
        self.assertEqual(OrderState.OPEN, order.current_state)
        self.assertEqual(1, len(self.sent_orders(order.client_order_id)))


class TestWhichOrdersAreDamaged(DamagedOrdersTestCase):
    async def test_orders_that_are_sound_come_back_and_stop_nothing(self):
        """Without this each of the other tests could pass because no order at all comes back."""
        whole = {"fill_base_amount": "1", "fill_quote_amount": "100"}
        no_fill = {"order_fills": {}, "executed_amount_base": "0", "executed_amount_quote": "0"}
        largest = "9E+999999"  # that Decimal can calculate with
        large_fee = {**self.trade["fee"], "percent": largest, "flat_fees": [{"token": "USD", "amount": largest}]}
        origin = {name: "a-text" for name in ("controller_id", "executor_id", "level_id", "bot_run_id")}
        for name, changes in (
                ("as it was", {}),
                ("a hold of zero", {"polled_hold": ["USD", "0"]}),
                ("the largest numbers, which cost nothing in a sell order", {
                    "trade_type": "SELL", "polled_hold": ["COIN", "1"], "price": largest,
                    "order_fills": self.fills({"fill_price": largest, "fee": large_fee})}),
                ("who has placed it", origin),
                ("the source of a fill", {"fill_sources": {self.trade_id: "rest_poll"}}),
                ("fee totals that nobody could work out", {
                    "cumulative_fee_paid_base": None, "cumulative_fee_paid_quote": None}),
                ("fee totals", {"cumulative_fee_paid_base": 0.0025, "cumulative_fee_paid_quote": 1}),
                ("the time of a fill", {"order_fills": self.fills({"received_timestamp_ms": 1_000_000_000})}),
                ("the exchange has named it", {"exchange_order_id": "E-real"}),
                ("an empty exchange order id", {"exchange_order_id": ""}),
                ("nothing is filled", no_fill),
                ("not answered yet", {**no_fill, "exchange_order_id": None, "last_state": "0"}),
                ("lost", {"last_state": str(OrderState.FAILED.value)}),
                ("all of it is filled", {
                    "order_fills": self.fills(whole), "executed_amount_base": "1", "executed_amount_quote": "100"}),
                ("two fills", {
                    "order_fills": self.fills({}, {}), "executed_amount_base": "0.5", "executed_amount_quote": "50"})):
            with self.subTest(name):
                self.save({**self.saved, self.wrong_id: {**self.wrong, **changes}})
                await self.assert_nothing_is_stopped(tracked={self.wrong_id, self.good_id})
                self.assertEqual({}, self.connector._damaged_orders)

    async def test_the_rounded_sums_of_an_order_that_the_connector_has_saved_itself_are_right(self):
        """
        The order adds its fills up with the 28 digits of Decimal. By an exact sum this one would be damaged, and all trading
        would stop, although nothing has happened to it.
        """
        values, rounded = (f"10.{'0' * 25}1", f"1.{'0' * 26}1"), Decimal(f"11.{'0' * 25}1")
        for amount, value in zip(("0.1", "0.2"), values):
            self.fill(self.connector.in_flight_orders[self.good_id], amount, value)
        self.assertNotEqual(Fraction(rounded), sum(map(Fraction, values)))
        self.assertEqual(rounded, Decimal(self.saved_orders()[self.good_id]["executed_amount_quote"]))
        await self.assert_nothing_is_stopped(tracked={self.wrong_id, self.good_id})
        self.assertEqual(rounded, self.connector.in_flight_orders[self.good_id].executed_amount_quote)

    async def test_the_next_fill_of_an_order_that_came_back_is_booked_and_recorded(self):
        """What was saved with the order goes into the database with it. A wrong value there would keep the fill out."""
        next_id = trade_id_of(self.wrong_id, Decimal("0.5"))
        self.save({**self.saved, self.wrong_id: {
            **self.wrong, "controller_id": "a-controller", "fill_sources": {next_id: "rest_poll"}}})
        await self.assert_nothing_is_stopped(tracked={self.wrong_id, self.good_id})
        order = self.connector.in_flight_orders[self.wrong_id]
        self.fill(order, "0.25")
        self.assertEqual((Decimal("0.5"), [self.trade_id, next_id]), (order.executed_amount_base, list(order.order_fills)))
        with self.sql.get_new_session() as session:
            row = session.query(TradeFill).filter(TradeFill.exchange_trade_id == next_id).one()
            self.assertEqual(
                (self.wrong_id, Decimal("0.25"), 1, "NIL", "a-controller", "rest_poll"),
                (row.order_id, row.amount, row.leverage, row.position, row.controller_id, row.source_channel))

    async def test_a_very_large_number_is_finite_and_the_other_orders_can_still_be_worked_out_with_it(self):
        """
        The rule wants a finite number, and a float is no measure for that. This is about the largest size that may come
        back. What a buy order costs is added up with the others, so a little has to be left of what Decimal can do.
        """
        for number in ("1E+400", "1E+500000", "9E+999960"):
            with self.subTest(number=number):
                self.save({**self.saved, self.wrong_id: {**self.wrong, "price": number, "polled_hold": ["USD", number]}})
                with self.assertNoLogs(self.connector.logger(), level="ERROR"):
                    await self.restart()
                    order = self.connector.in_flight_orders[self.wrong_id]
                    self.assertEqual((Decimal(number), Decimal("0.25")), (order.price, order.executed_amount_base))
                    self.assertEqual(Decimal(0), self.available)
                    self.assertEqual(Decimal(2), self.connector.get_available_balance("COIN"))
                    taken = self.connector.in_flight_asset_balances(self.connector.in_flight_orders)
                    self.assertGreater(taken["USD"], Decimal(number) / 2)
                    self.assertEqual({self.wrong_id, self.good_id}, {
                        open_order.client_order_id for open_order in self.connector.limit_orders})
                    self.assertEqual(OrderState.OPEN, (await self.place(TradeType.SELL, "0.1")).current_state)
                saved = self.saved_orders()[self.wrong_id]
                self.assertEqual((number, ["USD", number]), (saved["price"], saved["polled_hold"]))

    async def test_a_wrong_number_of_the_order(self):
        """
        An amount of 1E+30 has too many digits for the loader, which compares it with eight decimals. With the largest price
        the sum of what all orders cost would be an error, for all of them.
        """
        more = {"amount": ("0", "1E+30"), "price": ("0", "9E+999999"), "executed_amount_base": ("1E+30",),
                "executed_amount_quote": ("1E+30",), "creation_timestamp": ()}
        for name, values in more.items():
            for value in (*WRONG_NUMBERS, *values):
                with self.subTest(name=name, value=value):
                    wrong = {**self.wrong, name: value}
                    await self.assert_kept(await self.start_with(wrong), wrong)

    async def test_a_wrong_time(self):
        """As a text the time of one order would be an error in the list of all open orders, and nobody could cancel them."""
        for value in ("1000000", "no number", -1, True, [], 1E+30, 10 ** 400):
            for name in ("creation_timestamp", "last_update_timestamp", "fill_timestamp", "received_timestamp_ms"):
                if value == 1E+30 and name != "creation_timestamp":
                    continue  # it is a number, and only the list of the open orders cannot have it
                with self.subTest(name=name, value=value):
                    change = {name: value}
                    is_of_order = name in self.wrong
                    wrong = {**self.wrong, **(change if is_of_order else {"order_fills": self.fills(change)})}
                    await self.assert_kept(await self.start_with(wrong), wrong)

    async def test_an_exchange_order_id_that_is_no_text(self):
        """It would count as the name that the exchange has given the order, and the next balance would end the hold."""
        for value in (7, 0, 1.5, True, [], {}, ["E-real"], " "):
            with self.subTest(value=value):
                wrong = {**self.wrong, "exchange_order_id": value}
                await self.assert_kept(await self.start_with(wrong), wrong)

    async def test_a_wrong_reservation(self):
        for value in (*(["USD", number] for number in (*WRONG_NUMBERS, "9E+999999")), None, 7, [], ["USD"],
                      ["COIN", "101"], [None, "101"], ["USD", "101", "101"], {"USD": None, "101": None}):
            with self.subTest(value=value):
                wrong = {**self.wrong, "polled_hold": value}
                await self.assert_kept(await self.start_with(wrong), wrong)

    async def test_a_wrong_number_of_a_fill(self):
        fee = self.trade["fee"]
        for value in WRONG_NUMBERS:
            for name, change in (
                    *((name, {name: value}) for name in (
                        "fill_price", "fill_base_amount", "fill_quote_amount", "fill_timestamp")),
                    ("fee percent", {"fee": {**fee, "percent": value}}),
                    ("flat fee", {"fee": {**fee, "flat_fees": [{"token": "USD", "amount": value}]}})):
                with self.subTest(name=name, value=value):
                    wrong = {**self.wrong, "order_fills": {self.trade_id: {**self.trade, **change}}}
                    await self.assert_kept(await self.start_with(wrong), wrong)

    async def test_numbers_that_do_not_fit_together(self):
        """Each of these is wrong in one way only. Where a number is not possible, the sum of the fills is right."""
        for name, changes in (
                ("less than the fills", {"executed_amount_base": "0.2"}),
                ("another value than the fills", {"executed_amount_quote": "24.99"}),
                ("more than the amount", {
                    "order_fills": self.fills({"fill_base_amount": "1.5"}), "executed_amount_base": "1.5"}),
                ("a fill of nothing", {
                    "order_fills": self.fills({"fill_base_amount": "0", "fill_quote_amount": "0"}, {})}),
                ("a fill below zero", {
                    "order_fills": self.fills({"fill_base_amount": "0.5"}, {
                        "fill_base_amount": "-0.25", "fill_quote_amount": "0"})}),
                ("a value below zero", {
                    "order_fills": self.fills({"fill_quote_amount": "50"}, {"fill_quote_amount": "-25"}),
                    "executed_amount_base": "0.5"})):
            with self.subTest(name):
                wrong = {**self.wrong, **changes}
                await self.assert_kept(await self.start_with(wrong), wrong)

    async def test_a_wrong_fee_total(self):
        """Nobody reads it, but the next save would write another one over the damage."""
        for name in ("cumulative_fee_paid_base", "cumulative_fee_paid_quote"):
            for value in (number for number in (*WRONG_NUMBERS, -0.5, {}) if number is not None):
                with self.subTest(name=name, value=value):
                    wrong = {**self.wrong, name: value}
                    await self.assert_kept(await self.start_with(wrong), wrong)

    async def test_a_state_that_the_loader_would_make_a_whole_number_of(self):
        """It cuts 1.5 to 1, and reads True and the last two as 1. The next save would write a sound order over the damage."""
        for name in ("last_state", "leverage"):
            for value in (1.5, True, " 1", "01"):
                with self.subTest(name=name, value=value):
                    wrong = {**self.wrong, name: value}
                    await self.assert_kept(await self.start_with(wrong), wrong)

    async def test_a_leverage_or_a_position_that_no_spot_order_has(self):
        """The record of each fill has both. The database cannot even take the largest one, and the fill would be lost."""
        for name, values in (("leverage", ("0", "2", "-1", str(2 ** 63))), ("position", ("OPEN", "CLOSE"))):
            for value in values:
                with self.subTest(name=name, value=value):
                    wrong = {**self.wrong, name: value}
                    await self.assert_kept(await self.start_with(wrong), wrong)

    async def test_a_fill_that_is_saved_as_another_one(self):
        """
        All numbers are right. But the order would take the next fill for one that it has already if that has the trade id
        under which this one is saved. By the rule a trade id says how much is filled with it. Here that is 0.25.
        """
        real_id, other_id = self.trade_id, f"{self.wrong_id}-0.5"
        without_id = {name: value for name, value in self.trade.items() if name != "trade_id"}
        wrong_everywhere = [
            (f"everywhere as {trade_id}", {trade_id: {**self.trade, "trade_id": trade_id}})
            for trade_id in (other_id, f"{self.wrong_id}-0.2", f"{self.wrong_id}-2.5E-1", f"{self.wrong_id}-NaN",
                             f"{self.wrong_id}-", self.wrong_id, "0.25", f"{self.good_id}-0.25")]
        second = {**self.trade, "trade_id": f"{self.wrong_id}-0.75"}
        self.assertEqual(f"{self.wrong_id}-0.25", real_id)
        with self.subTest("the second one of two"):
            wrong = {**self.wrong, "executed_amount_base": "0.5", "executed_amount_quote": "50",
                     "order_fills": {real_id: self.trade, second["trade_id"]: second}}
            await self.assert_kept(await self.start_with(wrong), wrong)
        for name, fills in (
                *wrong_everywhere,
                ("under the trade id of another one", {other_id: self.trade}),
                ("with the trade id of another one", {real_id: {**self.trade, "trade_id": other_id}}),
                ("with a trade id that is no text", {real_id: {**self.trade, "trade_id": 7}}),
                ("without its trade id", {real_id: without_id}),
                ("of another order", {real_id: {**self.trade, "client_order_id": self.good_id}}),
                ("of another pair", {real_id: {**self.trade, "trading_pair": self.OTHER_PAIR}})):
            with self.subTest(name):
                wrong = {**self.wrong, "order_fills": fills}
                await self.assert_kept(await self.start_with(wrong), wrong)

    async def test_who_has_placed_the_order_is_a_text(self):
        """With anything else the database could not take the record of the next fill, and the fill would be lost there."""
        for name in ("controller_id", "executor_id", "level_id", "bot_run_id"):
            for value in (["a-text"], {}, 7, "half of a pair \ud800"):
                with self.subTest(name=name, value=repr(value)):
                    wrong = {**self.wrong, name: value}
                    await self.assert_kept(await self.start_with(wrong), wrong)

    async def test_the_source_of_a_fill_is_a_text(self):
        """The record of the next fill takes its source from there, by its trade id. So the same goes for it."""
        next_id = trade_id_of(self.wrong_id, Decimal("0.5"))
        for value in (None, [], "a-text", {next_id: ["rest_poll"]}, {next_id: {}}, {next_id: 7},
                      {self.trade_id: "rest_poll", next_id: ["rest_poll"]}):
            with self.subTest(value=value):
                wrong = {**self.wrong, "fill_sources": value}
                await self.assert_kept(await self.start_with(wrong), wrong)

    async def test_the_token_of_a_fee_is_a_text(self):
        """With anything else the fee cannot be converted. The fee total of the order would leave it out."""
        for changes in (*({"flat_fees": [{"token": value, "amount": "0.5"}]} for value in (None, 7, [], " ")),
                        {"percent_token": 7}, {"percent_token": ["USD"]}):
            with self.subTest(**changes):
                wrong = {**self.wrong, "order_fills": self.fills({"fee": {**self.trade["fee"], **changes}})}
                await self.assert_kept(await self.start_with(wrong), wrong)

    async def test_a_field_that_is_missing_counts_like_a_wrong_number(self):
        for name in ("client_order_id", "exchange_order_id", "order_type", "trade_type", "price", "amount",
                     "executed_amount_base", "executed_amount_quote", "last_state", "leverage", "position",
                     "creation_timestamp", "last_update_timestamp", "order_fills", "cumulative_fee_paid_base",
                     "cumulative_fee_paid_quote"):
            with self.subTest(name):
                wrong = {key: value for key, value in self.wrong.items() if key != name}
                await self.assert_kept(await self.start_with(wrong), wrong)

    async def test_so_does_a_field_that_cannot_be_read(self):
        """
        In a state that the connector never saves, the loader would leave the order out without a word. And it takes the name
        of a method for a type: then no order at all could be saved any more.
        """
        no_list = self.fills({"fee": {**self.trade["fee"], "flat_fees": {}}})
        for changes in ({"trade_type": "SIDEWAYS"}, {"trade_type": "mro"}, {"trade_type": "RANGE"}, {"order_type": None},
                        {"order_type": "is_limit_type"}, {"order_type": "mro"}, {"last_state": "no number"},
                        {"last_state": "9"}, {"last_state": None}, {"position": "UP"}, {"order_fills": None},
                        {"order_fills": []}, {"order_fills": {"a-trade": None}}, {"order_fills": no_list},
                        {"order_fills": self.fills({"exchange_order_id": 7})},
                        {"order_fills": self.fills({"source_channel": ["rest_poll"]})},
                        {"order_fills": self.fills({"is_taker": "no"})}, {"client_order_id": "another"}):
            with self.subTest(**changes):
                wrong = {**self.wrong, **changes}
                await self.assert_kept(await self.start_with(wrong), wrong)

    async def test_a_pair_without_a_base_or_a_quote(self):
        """
        Also for an order without a hold and without a fill. The token of a hold and the pair of a fill do not fit to such a
        pair either, and would show it too. Nothing but the pair is wrong with that order.
        """
        bare = {key: value for key, value in self.wrong.items() if key != "polled_hold"}
        bare.update({"order_fills": {}, "executed_amount_base": "0", "executed_amount_quote": "0"})
        self.assertTrue(self.connector._is_sound(self.wrong_id, bare))
        for is_bare, saved in ((False, self.wrong), (True, bare)):
            for pair in ("COIN", "COIN-", "-USD", "COIN- ", " -USD", "COIN-USD-USD", 7):
                with self.subTest(pair=pair, is_bare=is_bare):
                    wrong = {**saved, "trading_pair": pair}
                    await self.assert_kept(await self.start_with(wrong), wrong, pair=pair)
        for pair in ("", None):
            with self.subTest(pair=pair):
                wrong = {**self.wrong, "trading_pair": pair}
                await self.assert_kept(await self.start_with(wrong), wrong, pair="an unknown pair")

    async def test_something_in_place_of_the_order(self):
        for wrong in (None, "text", 7, [], [{"amount": None}], {}):
            with self.subTest(wrong=wrong):
                await self.assert_kept(await self.start_with(wrong), wrong, pair="an unknown pair")

    async def test_an_executed_amount_whose_fills_are_missing_also_after_another_save_and_start(self):
        without = {key: value for key, value in self.wrong.items() if key != "order_fills"}
        one_of_two = {"executed_amount_base": "0.5", "executed_amount_quote": "50"}
        for name, wrong in (
                ("no fills", {**self.wrong, "order_fills": {}}), ("no field for them", without),
                ("one of two", {**self.wrong, **one_of_two})):
            with self.subTest(name):
                await self.assert_kept(await self.start_with(wrong), wrong)  # this saves it too
                await self.assert_kept(await self.restart_and_get_errors(), wrong)


class TestWhatADamagedOrderStops(DamagedOrdersTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.wrong["amount"] = "NaN"

    async def test_no_new_order_for_any_pair_and_side(self):
        await self.start_with(self.wrong)
        for order in ({"trade_type": TradeType.BUY}, {"trade_type": TradeType.SELL, "amount": "0.5"},
                      {"trading_pair": self.OTHER_PAIR, "amount": "20", "price": "5"}):
            with self.subTest(**order):
                await self.assert_refused(f"{self.wrong_id} of COIN-USD", **order)
        self.assertEqual({self.good_id: ("USD", Decimal(101))}, self.connector._holds)

    async def test_the_status_names_it_and_the_connector_is_ready_all_the_same(self):
        """A strategy waits for a connector that is not ready. Then nobody would look after the order that came back."""
        await self.start_with(self.wrong)
        await self.start_until_ready()
        self.assertTrue(self.connector.ready)
        [text] = [name for name, is_good in self.connector.status_dict.items() if not is_good]
        self.assertIn(f"{self.wrong_id} of COIN-USD", text)
        # Everything else still counts.
        self.connector._is_account_refused = True
        self.assertFalse(self.connector.ready)

    async def test_the_sound_order_next_to_it_can_be_cancelled(self):
        for is_first in (True, False):
            with self.subTest(is_first=is_first):
                on_exchange = self.stand_in.orders[self.good_id]
                on_exchange.state, on_exchange.is_ended = PlainDialect.OPEN, False
                asked = len(self.stand_in.requests_for(CANCEL_PATH))
                await self.start_with(self.wrong, is_first=is_first)
                good = self.connector.in_flight_orders[self.good_id]
                self.assertEqual((Decimal(1), Decimal(100), UNKNOWN), (good.amount, good.price, good.exchange_order_id))
                self.assertEqual({self.good_id: ("USD", Decimal(101))}, self.connector._holds)
                self.assertEqual([CancellationResult(self.good_id, True)], await self.connector.cancel_all(5))
                await self.until(lambda: not self.connector.in_flight_orders)
                self.assertEqual(OrderState.CANCELED, good.current_state)
                self.assertEqual(PlainDialect.CANCELED, on_exchange.state)
                self.assertEqual(PlainDialect.OPEN, self.stand_in.orders[self.wrong_id].state)
                self.assertEqual(
                    [{"client_order_id": self.good_id}],
                    [json.loads(request.body) for request in self.stand_in.requests_for(CANCEL_PATH)[asked:]])
                await self.connector._update_balances()
                self.assertEqual(({}, Decimal(900)), (self.connector._holds, self.available))
                await self.assert_refused(f"{self.wrong_id} of COIN-USD")  # the stop goes on
                self.assertTrue(self.connector._commit_tracking_states())
                self.assertEqual({self.wrong_id: self.wrong}, self.saved_orders())

    async def test_the_saved_text_is_the_same_after_two_saves_and_two_starts(self):
        """
        The recorder works out the fee totals of each saved order with fills anew. For these it would find other ones than
        those that are saved. It also saves by itself, here with each fill of the other order.
        """
        flat_fee = {**self.trade["fee"], "flat_fees": [{"token": "USD", "amount": "0.5"}]}
        amounts = iter(("0.001", "0.002", "0.004", "0.008", "0.016", "0.032"))  # no sum of two comes a second time
        for name, changes in (
                ("amount", {}), ("price of the fill", {"order_fills": self.fills({"fill_price": "no number"})}),
                ("two fills and a fee", {"order_fills": self.fills({}, {"fee": flat_fee})})):
            with self.subTest(name):
                wrong = {
                    **self.wrong, "cumulative_fee_paid_base": 0.125, "cumulative_fee_paid_quote": 12.5,
                    "not_known_here": {"a": [1, None, "b"]}, **changes}
                await self.start_with(wrong)
                for _ in range(2):
                    for _ in range(2):
                        self.assertTrue(self.connector._commit_tracking_states())
                        self.assertEqual(self.text_of(wrong), self.text_of(self.saved_orders()[self.wrong_id]))
                    good = self.connector.in_flight_orders[self.good_id]
                    self.fill(good, next(amounts))
                    saved = self.saved_orders()
                    self.assertIn(
                        trade_id_of(self.good_id, good.executed_amount_base), saved[self.good_id]["order_fills"])
                    self.assertEqual(self.text_of(wrong), self.text_of(saved[self.wrong_id]))
                    [error] = await self.restart_and_get_errors()
                    self.assertIn(self.wrong_id, error)
                    self.assertEqual(self.text_of(wrong), self.text_of(self.saved_orders()[self.wrong_id]))

    async def test_a_number_that_json_does_not_have_is_kept_and_the_stop_goes_on(self):
        """
        The recorder never writes a NaN or an infinity that is no text, but somebody else can have put one into the database.
        The recorder would write null for it. For the exchange order id and the time at which a fill has come null is right,
        so the next start would find a sound order. That is why the order is saved as a text, which nobody changes.
        """
        self.wrong["amount"] = "1"
        for name in ("price", "amount", "executed_amount_quote", "creation_timestamp", "exchange_order_id",
                     "received_timestamp_ms"):
            for number in ("nan", "inf", "-inf"):
                with self.subTest(name=name, number=number):
                    change = {name: float(number)}
                    is_of_order = name in self.wrong
                    wrong = {**self.wrong, **(change if is_of_order else {"order_fills": self.fills(change)})}
                    [error] = await self.start_with(wrong)
                    self.assertIn(f"{self.wrong_id} of COIN-USD", error)
                    for _ in range(2):
                        for _ in range(2):
                            self.assertTrue(self.connector._commit_tracking_states())
                            self.assertEqual(self.text_of(wrong), self.saved_orders()[self.wrong_id])
                        [error] = await self.restart_and_get_errors()
                        self.assertIn(f"{self.wrong_id} of COIN-USD", error)
                        self.assertEqual([self.good_id], list(self.connector._order_tracker.all_updatable_orders))
                        self.assertEqual({self.good_id: ("USD", Decimal(101))}, self.connector._holds)
                        await self.assert_refused(f"{self.wrong_id} of COIN-USD")

    async def test_nobody_changes_the_saved_text_through_what_the_connector_gives_away(self):
        await self.start_with(self.wrong)
        self.connector.tracking_states[self.wrong_id]["fill_sources"]["a-trade"] = "changed"
        self.connector.tracking_states[self.wrong_id]["amount"] = "1"
        self.assertTrue(self.connector._commit_tracking_states())
        self.assertEqual(self.text_of(self.wrong), self.text_of(self.saved_orders()[self.wrong_id]))

    async def test_a_damaged_order_that_has_ended_stops_nothing(self):
        for state in (OrderState.FILLED, OrderState.CANCELED):
            for changes in ({}, {"trading_pair": None}, {"order_fills": None}):
                with self.subTest(state=state, **changes):
                    self.save({
                        self.wrong_id: {**self.wrong, "last_state": str(state.value), **changes},
                        self.good_id: self.saved[self.good_id]})
                    await self.assert_nothing_is_stopped(tracked={self.good_id})
                    self.assertNotIn(self.wrong_id, self.saved_orders())

    async def test_a_damaged_order_that_was_lost_has_not_ended(self):
        """Only a lost order is saved as a failed one. It can still be on the exchange."""
        wrong = {**self.wrong, "last_state": str(OrderState.FAILED.value)}
        await self.assert_kept(await self.start_with(wrong), wrong)

    async def test_one_line_names_all_damaged_orders(self):
        self.save({self.wrong_id: self.wrong, self.good_id: {**self.saved[self.good_id], "trading_pair": "OTHER"}})
        names = f"{self.wrong_id} of COIN-USD", f"{self.good_id} of OTHER"
        [error] = await self.restart_and_get_errors()
        for name in names:
            self.assertIn(name, error)
        self.assertEqual(({}, {}), (self.connector.in_flight_orders, self.connector._holds))
        self.assertEqual([], await self.connector.cancel_all(5))
        await self.assert_refused(*names)

    async def test_the_stop_ends_only_with_a_configuration_that_does_not_bring_the_order_along(self):
        await self.start_with(self.wrong)
        # A bot that goes on from the one before takes over its saved orders, and the stop with them.
        with patch.dict(os.environ, {"RESUMED_FROM_SCRIPT_CONFIG": self.CONFIG_FILE}):
            self.CONFIG_FILE = "goes-on.yml"
            [error] = await self.restart_and_get_errors()
        self.assertIn(self.wrong_id, error)
        await self.assert_refused(f"{self.wrong_id} of COIN-USD")
        self.CONFIG_FILE = "begins-anew.yml"
        await self.assert_nothing_is_stopped(tracked=set())
        # What the others have saved is still there.
        for config_file in (PlacingTestCase.CONFIG_FILE, "goes-on.yml"):
            with self.subTest(config_file):
                self.assertEqual(self.text_of(self.wrong), self.text_of(self.saved_under(config_file)[self.wrong_id]))
        self.assertNotIn(self.wrong_id, self.saved_under("begins-anew.yml"))
