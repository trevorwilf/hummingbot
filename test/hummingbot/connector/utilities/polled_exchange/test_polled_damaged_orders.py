"""
The one rule for saved orders. One is sound if its fingerprint matches and the loader takes it. Every other one is damaged:
it is kept as it is, it is reported, and no new order is sent.
"""

import copy
import json
import math
import os
from decimal import Decimal
from test.hummingbot.connector.utilities.polled_exchange.plain_polled_exchange import (
    PlacingTestCase,
    PlainPolledExchange,
    trade_id_of,
    with_fingerprint,
)
from test.hummingbot.connector.utilities.polled_exchange.polled_stand_in import PlainDialect
from unittest.mock import patch

from sqlalchemy.orm.attributes import flag_modified

from hummingbot.connector.markets_recorder import MarketsRecorder
from hummingbot.connector.utilities.polled_exchange import polled_constants as CONSTANTS
from hummingbot.core.data_type.cancellation_result import CancellationResult
from hummingbot.core.data_type.common import TradeType
from hummingbot.core.data_type.in_flight_order import OrderState
from hummingbot.core.data_type.trade_fee import AddedToCostTradeFee, TokenAmount
from hummingbot.model.market_state import MarketState

UNKNOWN = CONSTANTS.UNKNOWN_EXCHANGE_ORDER_ID
CANCEL_PATH = PlainDialect.CANCEL_PATH
PLACE_PATH = PlainDialect.PLACE_PATH

FEE_TOTALS = ("cumulative_fee_paid_base", "cumulative_fee_paid_quote")
REMOVED = object()


async def place_cancel(connector, order_id, tracked_order):
    """Asks the stand-in. The base class of this phase does not say yet how an order is cancelled."""
    await connector._api_post(
        path_url=CANCEL_PATH, is_auth_required=True, data={"client_order_id": order_id})
    return True


def places_in(value, path=()):
    """The way to each field of a dictionary and to each entry of a list, the nested ones included."""
    for key in (value if isinstance(value, dict) else range(len(value))):
        yield (*path, key)
        if isinstance(value[key], (dict, list)):
            yield from places_in(value[key], (*path, key))


def value_at(value, path):
    for key in path:
        value = value[key]
    return value


def with_change(saved_order, path, new):
    """A copy with this at the end of the path, or without what is there."""
    changed = copy.deepcopy(saved_order)
    parent = value_at(changed, path[:-1])
    if new is REMOVED:
        del parent[path[-1]]
    elif isinstance(parent, list) and path[-1] == len(parent):
        parent.append(new)
    else:
        parent[path[-1]] = new
    return changed


def with_names_reversed(value):
    if isinstance(value, dict):
        return {name: with_names_reversed(value[name]) for name in reversed(value)}
    return [with_names_reversed(item) for item in value] if isinstance(value, list) else value


class DamagedOrdersTestCase(PlacingTestCase):
    """
    The exchange has 900 USD and 2 COIN available. Two buy orders for 1 COIN at 100 USD are saved, each with an unknown
    outcome and a hold of 101 USD. The first one has two fills of 0.25 COIN, and for the second fill the exchange has paid
    something: its fee is below zero. That order is the one that a test damages.
    """

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.patch(PlainPolledExchange, "_place_cancel", place_cancel)
        orders = []
        for _ in range(2):
            self.stand_in.refuse_next(PLACE_PATH, 503, "BUSY", is_carried_out=True)
            orders.append(await self.place())
        self.fill(orders[0], "0.25")
        self.fill(orders[0], "0.25", fee=AddedToCostTradeFee(flat_fees=[TokenAmount("USD", Decimal("-0.05"))]))
        self.wrong_id, self.good_id = [order.client_order_id for order in orders]
        self.saved = self.saved_orders()
        self.wrong = self.saved[self.wrong_id]

    @property
    def available(self):
        return self.connector.get_available_balance("USD")

    def save(self, orders):
        """The database has these from now on, as if they had been saved like that."""
        with self.sql.get_new_session() as session:
            with session.begin():
                row = session.query(MarketState).one()
                row.saved_state = orders
                flag_modified(row, "saved_state")  # it would not be written if only the names are in another order

    def saved_under(self, config_file):
        with self.sql.get_new_session() as session:
            row = session.query(MarketState).filter(MarketState.config_file_path == config_file).one_or_none()
            return {} if row is None else row.saved_state

    def text_of(self, saved_order):
        return json.dumps(saved_order)  # the order of the fields counts too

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
            self.assertEqual({}, self.connector._damaged_orders)
            self.assertEqual(tracked, set(self.connector._order_tracker.all_updatable_orders))
            order = await self.place(amount="0.1")
        self.assertEqual(OrderState.OPEN, order.current_state)
        self.assertEqual(1, len(self.sent_orders(order.client_order_id)))


class TestWhichOrdersAreSound(DamagedOrdersTestCase):
    def assert_second_fill(self, order):
        """
        This order and the saved one have the second fill as the setup has made it. Compared with these numbers, and not with
        what was saved or loaded before: that could have lost the sign of the fee already.
        """
        trade_id = trade_id_of(self.wrong_id, Decimal("0.5"))
        saved_fill, fill = self.saved_orders()[self.wrong_id]["order_fills"][trade_id], order.order_fills[trade_id]
        self.assertEqual([{"token": "USD", "amount": "-0.05"}], saved_fill["fee"]["flat_fees"])
        self.assertEqual([TokenAmount("USD", Decimal("-0.05"))], fill.fee.flat_fees)
        self.assertEqual(
            (Decimal("0.25"), Decimal(100), Decimal(25)), (fill.fill_base_amount, fill.fill_price, fill.fill_quote_amount))

    async def test_an_order_in_each_state_comes_back_as_it_was_after_each_of_two_saves_and_starts(self):
        for state in (OrderState.PENDING_CREATE, OrderState.OPEN, OrderState.PARTIALLY_FILLED, OrderState.PENDING_CANCEL,
                      OrderState.CANCELED, OrderState.FILLED, OrderState.FAILED):
            with self.subTest(state):
                has_ended = state in (OrderState.CANCELED, OrderState.FILLED, OrderState.FAILED)
                self.save(self.saved)
                await self.restart()
                order = self.connector.in_flight_orders[self.wrong_id]
                self.assertEqual((Decimal("0.5"), 2), (order.executed_amount_base, len(order.order_fills)))
                self.assert_second_fill(order)
                order.current_state = state
                for is_first in (True, False):
                    self.assertTrue(self.connector._commit_tracking_states())
                    self.assertEqual(is_first or not has_ended, self.wrong_id in self.saved_orders())
                    if is_first or not has_ended:
                        self.assert_second_fill(order)
                    with self.assertNoLogs(self.connector.logger(), level="ERROR"):
                        await self.restart()
                    self.assertEqual({}, self.connector._damaged_orders)
                    tracked = self.connector._order_tracker.all_updatable_orders
                    expected = {self.good_id} if has_ended else {self.wrong_id, self.good_id}
                    self.assertEqual((expected, expected), (set(tracked), set(self.connector._holds)))
                    if not has_ended:
                        self.assert_second_fill(tracked[self.wrong_id])
                        self.assertEqual(self.text_of(order.to_json()), self.text_of(tracked[self.wrong_id].to_json()))

    async def test_an_order_that_was_saved_with_its_end_stops_nothing_and_is_gone(self):
        """The recorder saves the end of an order while the connector still tracks it."""
        self.report(self.good_id, PlainDialect.CANCELED)
        self.assertEqual(str(OrderState.CANCELED.value), self.saved_orders()[self.good_id]["last_state"])
        await self.assert_nothing_is_stopped(tracked={self.wrong_id})
        self.assertNotIn(self.good_id, self.connector._holds)
        self.assertNotIn(self.good_id, self.saved_orders())

    async def test_the_same_text_with_its_names_in_another_order_is_sound(self):
        turned = with_names_reversed(self.saved)
        self.assertNotEqual(self.text_of(self.saved), self.text_of(turned))
        self.save(turned)
        self.assertEqual(self.text_of(turned), self.text_of(self.saved_orders()))
        await self.assert_nothing_is_stopped(tracked={self.wrong_id, self.good_id})

    async def test_the_fingerprint_is_of_the_text_that_the_recorder_writes(self):
        """It writes null for a NaN, and a list for a tuple. Each name becomes a text, and "10" comes before "9"."""
        order = self.connector.in_flight_orders[self.wrong_id]
        order.last_update_timestamp, order.fill_sources = math.nan, {9: ("rest_poll",), 10: None}
        self.assertTrue(self.connector._commit_tracking_states())
        saved = self.saved_orders()
        self.assertEqual(
            (None, {"9": ["rest_poll"], "10": None}),
            (saved[self.wrong_id]["last_update_timestamp"], saved[self.wrong_id]["fill_sources"]))
        for order_id in (self.wrong_id, self.good_id):
            self.assertEqual(with_fingerprint(saved[order_id]), saved[order_id])
        await self.assert_nothing_is_stopped(tracked={self.wrong_id, self.good_id})

    async def test_fee_totals_that_the_recorder_works_out_in_another_way_change_nothing(self):
        """It writes null if a fee cannot be converted. The order itself says a number."""
        order = self.connector.in_flight_orders[self.wrong_id]
        self.assertEqual(-0.05, order.to_json()["cumulative_fee_paid_quote"])
        with patch.object(MarketsRecorder, "_saved_fee_total", return_value=None):
            self.assertTrue(self.connector._commit_tracking_states())
        self.assertEqual([None, None], [self.saved_orders()[self.wrong_id][name] for name in FEE_TOTALS])
        await self.assert_nothing_is_stopped(tracked={self.wrong_id, self.good_id})


class TestWhichOrdersAreDamaged(DamagedOrdersTestCase):
    def assert_found(self, wrong, is_damaged=True):
        """A new connector gets this order and the good one, as from the recorder."""
        connector = self.new_connector([self.PAIR, self.OTHER_PAIR])
        connector.restore_tracking_states({self.wrong_id: wrong, self.good_id: self.saved[self.good_id]})
        self.assertEqual({self.wrong_id: wrong} if is_damaged else {}, connector._damaged_orders)
        self.assertEqual(
            {self.good_id} if is_damaged else {self.wrong_id, self.good_id}, set(connector.in_flight_orders))

    async def test_whatever_is_changed_or_removed_or_added_the_order_is_damaged(self):
        """Each field and each entry of a list, one at a time. Only the fee totals of the order may be other ones."""
        self.assert_found(self.wrong, is_damaged=False)
        paths = list(places_in(self.wrong))
        second_id = trade_id_of(self.wrong_id, Decimal("0.5"))
        for path in (("polled_fingerprint",), ("polled_hold", 1), ("order_fills", second_id, "trade_id"),
                     ("order_fills", second_id, "fee", "flat_fees", 0, "amount")):
            self.assertIn(path, paths)
        for path in paths:
            old = value_at(self.wrong, path)
            for new in (REMOVED, None, 0, 1, True, "", "another", str(old), [old], {}):
                if new is REMOVED or self.text_of(new) != self.text_of(old):
                    with self.subTest(path=path, new="removed" if new is REMOVED else new):
                        self.assert_found(with_change(self.wrong, path, new), is_damaged=path[0] not in FEE_TOTALS)
        for path in ((), *paths):
            parent = value_at(self.wrong, path)
            if isinstance(parent, (dict, list)):
                with self.subTest(added_to=path):
                    name = "another" if isinstance(parent, dict) else len(parent)
                    self.assert_found(with_change(self.wrong, (*path, name), None))

    async def test_without_a_fingerprint_also_after_another_save_and_start(self):
        wrong = {name: value for name, value in self.wrong.items() if name != "polled_fingerprint"}
        await self.assert_kept(await self.start_with(wrong), wrong)  # this saves it too
        await self.assert_kept(await self.restart_and_get_errors(), wrong)

    async def test_whatever_its_state_says(self):
        """Also one that seems to have ended: nobody knows whether that is true."""
        for state in OrderState:
            with self.subTest(state):
                wrong = {**self.wrong, "price": "1", "last_state": str(state.value)}
                await self.assert_kept(await self.start_with(wrong), wrong)

    async def test_an_order_that_cannot_be_brought_back_although_its_fingerprint_matches(self):
        """In the loader, in the tracker or with the hold: wherever that fails, the good order comes back with its hold."""
        for name, value in (
                ("amount", "no number"), ("trade_type", "SIDEWAYS"), ("last_state", "99"), ("order_fills", []),
                ("client_order_id", ["no", "text"]), ("polled_hold", None), ("polled_hold", ["USD"]),
                ("polled_report", None), ("polled_report", ["0.5"]), ("polled_report", ["a", "50", {}]),
                ("polled_report", ["0.5", "50", {"USD": "a"}])):
            for is_first in (True, False):
                with self.subTest(name=name, value=value, is_first=is_first):
                    wrong = with_fingerprint({**self.wrong, name: value}, self.wrong_id)
                    await self.assert_kept(await self.start_with(wrong, is_first=is_first), wrong)
        with self.subTest("it was saved without a hold, and its pair does not say in which token it has one"):
            wrong = {name: value for name, value in self.wrong.items() if name != "polled_hold"}
            wrong = with_fingerprint({**wrong, "trading_pair": "COIN"})
            await self.assert_kept(await self.start_with(wrong), wrong, pair="COIN")

    async def test_an_order_under_the_id_of_another_one(self):
        self.save({"another-id": self.wrong, self.good_id: self.saved[self.good_id]})
        [error] = await self.restart_and_get_errors()
        self.assertIn("another-id of COIN-USD", error)
        self.assertEqual({"another-id": self.wrong}, self.connector._damaged_orders)
        self.assertEqual([self.good_id], list(self.connector.in_flight_orders))

    async def test_something_in_place_of_the_order(self):
        for wrong in (None, "text", 7, [], [{"amount": None}], {}):
            with self.subTest(wrong=wrong):
                await self.assert_kept(await self.start_with(wrong), wrong, pair="an unknown pair")


class TestWhatADamagedOrderStops(DamagedOrdersTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.right = self.wrong
        self.wrong = {**self.right, "amount": "NaN"}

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
                self.assertEqual((PlainDialect.CANCELED, OrderState.OPEN), (on_exchange.state, good.current_state))
                self.report(self.good_id)  # the order ends only with this
                self.assertEqual(({}, OrderState.CANCELED), (self.connector.in_flight_orders, good.current_state))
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
        amounts = iter(("0.001", "0.002", "0.004", "0.008"))  # no sum of two comes a second time
        trade_id, trade = next(iter(self.wrong["order_fills"].items()))
        for name, changes in (
                ("amount", {}), ("price of a fill", {"order_fills": {trade_id: {**trade, "fill_price": "no number"}}})):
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
        The recorder would write null for it. If null was there before, the next start would find the fingerprint right and
        the order sound. That is why the order is saved as a text, which nobody changes.
        """
        trade_id = next(iter(self.right["order_fills"]))
        for path in (("amount",), ("controller_id",), ("order_fills", trade_id, "received_timestamp_ms")):
            self.assertEqual(path == ("amount",), value_at(self.right, path) is not None)
            for number in ("nan", "inf", "-inf"):
                with self.subTest(path=path, number=number):
                    wrong = with_change(self.right, path, float(number))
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
