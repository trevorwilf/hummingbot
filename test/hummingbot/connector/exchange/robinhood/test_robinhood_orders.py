"""How an order is sent, what the words for its state mean, how the lists of orders are read, and how fills are booked."""

import asyncio
import json
import math
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from decimal import Decimal, localcontext
from test.hummingbot.connector.exchange.robinhood.robinhood_dialect import RobinhoodOrdersTestCase
from test.hummingbot.connector.utilities.polled_exchange import polled_stand_in
from types import SimpleNamespace
from unittest.mock import patch

from hummingbot.client.config.fee_overrides_config_map import fee_overrides_config_map
from hummingbot.client.config.trade_fee_schema_loader import TradeFeeSchemaLoader
from hummingbot.client.settings import AllConnectorSettings
from hummingbot.connector.exchange.robinhood import robinhood_constants as CONSTANTS
from hummingbot.connector.exchange.robinhood.robinhood_exchange import RobinhoodExchange
from hummingbot.connector.utilities.polled_exchange.polled_errors import (
    OrderNotSentError,
    PolledAnswerIncompleteError,
    PolledRefusalError,
)
from hummingbot.core.data_type.common import TradeType
from hummingbot.core.data_type.in_flight_order import OrderState
from hummingbot.core.data_type.trade_fee import TokenAmount
from hummingbot.core.web_assistant.connections.data_types import RESTMethod
from hummingbot.model.trade_fill import TradeFill

REPORTED, ESTIMATED = "rest_poll", "rest_poll (fee estimated)"
SECOND_ACCOUNT = "FAKE-ACCOUNT-second"
# Made up, and with letters for certain. A random id can have none, and then it is the same in capitals.
IDS_WITH_LETTERS = [f"0d5e0a4c-7b1f-4c3a-9e2d-6f8a1b2c3d{number:02}" for number in range(4)]


def iso(seconds: int) -> str:
    return datetime.fromtimestamp(seconds, tz=timezone.utc).isoformat().replace("+00:00", "Z")


class TestPlacing(RobinhoodOrdersTestCase):
    async def test_a_limit_order_has_the_documented_fields(self):
        for trade_type, side in ((TradeType.BUY, "buy"), (TradeType.SELL, "sell")):
            with self.subTest(side):
                order = await self.new_order(trade_type, amount="1.5", price="99.95")
                request = self.stand_in.requests_for(self.PLACE)[-1]
                self.assertEqual({"account_number": self.dialect.account}, request.parameters)
                self.assertTrue(self.dialect.is_signed(request))
                self.assertEqual({
                    "client_order_id": order.client_order_id, "side": side, "type": "limit", "symbol": "BTC-USD",
                    "limit_order_config": {"asset_quantity": "1.50000", "limit_price": "99.95", "time_in_force": "gtc"},
                }, json.loads(request.body))
                self.assertEqual(
                    (self.id_on_exchange(order), OrderState.OPEN), (order.exchange_order_id, order.current_state))
        self.assertEqual(2, len(self.sent_orders()))

    async def test_a_client_order_id_is_a_uuid_with_hyphens(self):
        order_ids = {self.connector._new_client_order_id() for _ in range(20)}
        self.assertEqual(20, len(order_ids))
        for order_id in order_ids:
            self.assertEqual((order_id, 4), (str(uuid.UUID(order_id)), uuid.UUID(order_id).version))
        self.assertIn((await self.new_order()).client_order_id, self.stand_in.orders)  # which takes no other form

    async def test_a_small_and_a_large_amount_are_sent_in_plain_notation(self):
        self.dialect.pair_changes["BTC-USD"] = {
            "asset_increment": "0.00000001", "quote_increment": "0.0000001", "max_order_size": "1000000",
            "min_order_amount": "0"}
        await self.connector._update_trading_rules()
        rounded = self.connector.quantize_order_amount("BTC-USD", Decimal("0.00000012"))
        self.assertEqual("1.2E-7", str(rounded))  # so it takes more than str() to send it
        for amount, price, amount_text, price_text in (
            ("0.00000012", "0.0000015", "0.00000012", "0.0000015"),
            ("5E+3", "0.0000015", "5000.00000000", "0.0000015"),
            ("0.5", "1E+2", "0.50000000", "100.0000000"),
        ):
            with self.subTest(amount=amount, price=price):
                order = await self.new_order(amount=amount, price=price)
                self.assertEqual(OrderState.OPEN, order.current_state)
                config = self.sent_orders()[-1]["limit_order_config"]
                self.assertEqual((amount_text, price_text), (config["asset_quantity"], config["limit_price"]))

    async def test_without_a_known_account_nothing_is_sent(self):
        order = await self.new_order()
        self.connector._account_number = None
        with self.assertRaises(OrderNotSentError):
            await self.connector._send_order(order)
        self.assertEqual(1, len(self.sent_orders()))

        # The same on the whole way of an order: it is good and gets saved, and only then the hook that sends it refuses it.
        self.events.clear()
        commit = self.patch(
            self.connector, "_commit_tracking_states", side_effect=self.connector._commit_tracking_states)
        refused = await self.new_order()
        self.assertGreater(commit.call_count, 0)
        self.assertEqual((OrderState.FAILED, [self.FAILURE]), (refused.current_state, self.event_names))
        self.assertIn("The account of this key at Robinhood is not known yet.", self.events[0].error_message)
        self.assertEqual([order.client_order_id], list(self.connector.in_flight_orders))
        self.assertEqual((1, [order.client_order_id]), (len(self.sent_orders()), list(self.stand_in.orders)))

    async def test_the_stand_in_can_take_and_write_amounts_as_texts_and_as_numbers(self):
        async def status_for(quantity, price) -> int:
            order = self.order(limit_order_config={"asset_quantity": quantity, "limit_price": price})
            return (await self.say(self.orders_path(), data=order, method=RESTMethod.POST))[0]

        forms = (("0.5", "100.25"), (0.5, 100.25), ("0.5", 100.25), (1, 100))
        self.assertEqual([201, 400, 400, 400], [await status_for(*form) for form in forms])
        self.dialect.takes_numbers = True
        self.assertEqual([201] * 4, [await status_for(*form) for form in forms])
        for wrong in ("1E-3", "5e-1", True, None, 0, -0.5, 0.000001):
            with self.subTest(wrong):
                self.assertEqual(400, await status_for(wrong, "100.25"))
        for writes_texts, form in ((False, float), (True, str)):
            self.dialect.writes_texts = writes_texts
            self.assertEqual({form}, {
                type(row[name]) for row in await self.shown() for name in ("filled_asset_quantity", "fee_charged")})


class TestStates(RobinhoodOrdersTestCase):
    async def test_each_word_for_a_state(self):
        for word, filled, state, events in (
            ("pending", None, OrderState.OPEN, []),
            ("open", None, OrderState.OPEN, []),
            ("open", "0.04", OrderState.PARTIALLY_FILLED, [self.FILL]),
            ("partially_filled", "0.04", OrderState.PARTIALLY_FILLED, [self.FILL]),
            ("filled", "0.1", OrderState.FILLED, [self.FILL, self.COMPLETED]),
            ("canceled", None, OrderState.CANCELED, [self.CANCELLED]),
            ("canceled", "0.04", OrderState.CANCELED, [self.FILL, self.CANCELLED]),
            ("failed", None, OrderState.FAILED, [self.FAILURE]),
            ("failed", "0.04", OrderState.CANCELED, [self.FILL, self.CANCELLED]),  # what has filled stays filled
        ):
            with self.subTest(word=word, filled=filled):
                order = await self.new_order(amount="0.1")
                self.events.clear()
                if filled is not None:
                    self.fill(order, filled, "100", fee="0.04")
                self.stand_in.orders[order.client_order_id].state = word
                self.assertTrue(await self.read())
                self.assertEqual((state, events), (order.current_state, self.event_names))

    async def test_any_other_word_changes_nothing_and_is_logged(self):
        order = await self.new_order()
        self.fill(order, "0.5", "100", fee="0.4")
        before = order.to_json()
        for word in ("expired", "cancelled", "FILLED", "", None, 5, ["filled"], {}):
            with self.subTest(word):
                self.show_next(self.row(order, state=word))
                with self.assertLogs(self.connector.logger(), level="ERROR") as logs:
                    self.assertFalse(await self.read())
                (line,) = [record.getMessage() for record in logs.records]
                self.assertIn(order.client_order_id, line)
                self.assertIn("a word for the state of the order that is not in the list", line)
                self.assertEqual((before, [self.CREATED]), (order.to_json(), self.event_names))
        self.assertTrue(await self.read())
        self.assertEqual((Decimal("0.5"), OrderState.PARTIALLY_FILLED), (order.executed_amount_base, order.current_state))

    async def test_a_pass_reads_one_list_from_the_start_of_the_last_good_pass(self):
        for _ in range(3):
            await self.new_order(amount="0.1")
        started, clock = int(self.now), SimpleNamespace(now=0.0)
        self.patch(self.connector, "_time", side_effect=lambda: clock.now)
        for moment, is_good, expected in (
            (5, True, -60),  # there was no pass yet, so this is the time of the oldest order
            (15, False, 5 - 60), (25, True, 5 - 60), (35, True, 25 - 60),
        ):
            with self.subTest(moment):
                clock.now, asked = started + moment + 0.5, len(self.lists())
                if not is_good:
                    self.stand_in.refuse_next(self.LIST, 500, "server_error")
                self.assertEqual(is_good, await self.read())
                changes, *others = self.lists()[asked:]
                self.assertEqual(
                    {"account_number": self.dialect.account, "updated_at_start": iso(started + expected)}, changes)
                # The list shows all three orders. If it fails, one of them is asked for alone.
                self.assertEqual(0 if is_good else 1, len(others))

    async def test_a_list_of_changes_is_read_to_its_last_page(self):
        orders = [await self.new_order(amount="0.1") for _ in range(5)]
        for order in orders:
            self.fill(order, "0.1", "100", fee="0.09")
        self.dialect.PAGE_SIZE = 2
        for page in range(3):
            for _ in range(page):
                self.stand_in.change_next_answer(self.LIST)  # a good page
            self.stand_in.refuse_next(self.LIST, 500, "server_error")
            with self.assertRaises(PolledRefusalError):
                await self.connector._request_changed_snapshots(self.now)
            self.assertEqual([], self.stand_in._faults)
        asked = len(self.lists())
        self.assertTrue(await self.read())
        queries = self.lists()[asked:]
        self.assertEqual([None, "2", "4"], [query.pop("cursor", None) for query in queries])
        self.assertEqual([queries[0]] * 3, queries)
        self.assertEqual([OrderState.FILLED] * 5, [order.current_state for order in orders])
        self.assertEqual(5, self.event_names.count(self.FILL))


class TestSlowChanges(RobinhoodOrdersTestCase):
    async def old_orders(self):
        # Each creation window contains only its own order. All three are on the first list of changes together.
        orders = []
        for days in (3, 2, 1):
            sent_at = self.now - days * 86400
            self.connector._set_current_timestamp(sent_at)
            order = await self.new_order(amount="0.1")
            on_exchange = self.stand_in.orders[order.client_order_id]
            on_exchange.created_at = on_exchange.updated_at = sent_at
            orders.append(order)
        self.connector._set_current_timestamp(self.now)
        self.dialect.PAGE_SIZE = 1
        return orders

    def delay_second_page(self, delay_first_window=False):
        execute = self.connector._throttler.execute_task
        requests = []

        @asynccontextmanager
        async def wait_for_capacity(limit_id):
            if limit_id == CONSTANTS.ORDERS_PATH_URL:
                requests.append(limit_id)
                if len(requests) == 2 or (delay_first_window and len(requests) == 3):
                    await asyncio.Event().wait()  # the remaining budget arrives too late
            async with execute(limit_id=limit_id):
                yield

        self.patch(self.connector, "ORDER_POLL_INTERVAL", 1.0)
        self.patch(self.connector._throttler, "execute_task", wait_for_capacity)

    def assert_each_was_asked(self, orders):
        changes, *windows = self.lists()
        self.assertEqual(iso(int(orders[0].creation_timestamp) - 60), changes["updated_at_start"])
        self.assertCountEqual(
            [iso(int(order.creation_timestamp) - 300) for order in orders],
            [query["created_at_start"] for query in windows])

    async def test_a_restart_can_finish_by_looking_up_each_old_order(self):
        orders = await self.old_orders()
        self.restore()
        self.delay_second_page()
        asked_at = self.now
        self.patch(self.connector, "_time", return_value=asked_at)
        await self.start_until_ready()
        self.assertFalse(self.connector.is_balance_settling)
        self.assert_each_was_asked(orders)
        self.assertEqual({order.client_order_id for order in orders}, set(self.connector.in_flight_orders))
        self.assertTrue(await self.read())
        self.assertEqual(iso(int(asked_at) - 60), self.lists()[4]["updated_at_start"])
        self.assertEqual(3, len(self.sent_orders()))

    async def test_an_order_that_never_arrived_keeps_the_old_start_so_that_no_fill_is_passed_over(self):
        """Known limit: with a long history and such an order the connector does not get ready. The owner notes say what to do."""
        await self.old_orders()
        self.stand_in.refuse_next(self.PLACE, 503, "server_error")
        lost = await self.new_order(amount="0.1")
        self.assertEqual("UNKNOWN", lost.exchange_order_id)
        self.delay_second_page()
        self.assertFalse(await self.read())
        self.assertEqual(0, self.connector._changes_since)
        self.assertIn(lost.client_order_id, self.connector.in_flight_orders)

    async def test_one_missing_order_keeps_the_old_start_even_if_the_other_windows_work(self):
        orders = await self.old_orders()
        self.stand_in.hide_order(orders[1].client_order_id)
        self.fill(orders[2], "0.1", "99", fee="0.09")
        self.delay_second_page()
        self.assertFalse(await self.read())
        self.assert_each_was_asked(orders)
        self.assertEqual([OrderState.OPEN, OrderState.OPEN, OrderState.FILLED], [order.current_state for order in orders])
        self.assertTrue(await self.read())
        self.assertEqual(self.lists()[0]["updated_at_start"], self.lists()[4]["updated_at_start"])
        self.assertEqual(1, self.event_names.count(self.FILL))
        self.assertEqual(3, len(self.sent_orders()))

    async def test_three_answers_are_not_enough_if_one_cannot_be_used(self):
        orders = await self.old_orders()
        self.fill(orders[0], "0.1", "99", fee="0.09")
        self.delay_second_page()
        self.stand_in.change_next_answer(self.LIST)  # the first page, then the next page waits at the limit
        self.show_next(self.row(orders[0], side="sell"))
        self.assertFalse(await self.read())
        self.assert_each_was_asked(orders)
        self.assertEqual([OrderState.OPEN] * 3, [order.current_state for order in orders])
        self.assertNotIn(self.FILL, self.event_names)
        self.assertTrue(await self.read())
        self.assertEqual(self.lists()[0]["updated_at_start"], self.lists()[4]["updated_at_start"])
        self.assertIs(OrderState.FILLED, orders[0].current_state)
        self.assertEqual(1, self.event_names.count(self.FILL))
        self.assertEqual(3, len(self.sent_orders()))

    async def test_if_the_read_pool_is_still_empty_the_next_budget_goes_to_the_orders_first(self):
        orders = await self.old_orders()
        self.delay_second_page(delay_first_window=True)
        self.assertFalse(await self.read())
        self.assertEqual(0, self.connector._changes_since)
        self.assertEqual(3, len(self.lists()))  # the first page and two windows
        self.assertTrue(await self.read())
        self.assertCountEqual(
            [iso(int(order.creation_timestamp) - 300) for order in orders],
            [query["created_at_start"] for query in self.lists()[3:]])
        self.assertGreater(self.connector._changes_since, 0)
        self.assertEqual(3, len(self.sent_orders()))


class TestLookup(RobinhoodOrdersTestCase):
    async def look_up(self, order):
        """The report about this order alone, and the query of each request for it."""
        asked = len(self.lists())
        snapshot = await self.connector._request_order_snapshot(order)
        return snapshot, self.lists()[asked:]

    async def test_an_order_that_was_sent_two_days_ago_is_found_with_one_window(self):
        two_days = 2 * 24 * 60 * 60
        self.connector._set_current_timestamp(self.now - two_days)
        order = await self.order_of_unknown_outcome()
        self.connector._set_current_timestamp(self.now)
        on_exchange = self.stand_in.orders[order.client_order_id]
        on_exchange.created_at -= two_days
        on_exchange.updated_at -= two_days
        self.dialect.PAGE_SIZE = 2
        for _ in range(3):
            await self.place()  # today
        snapshot, queries = await self.look_up(order)
        self.assertEqual(
            (order.client_order_id, on_exchange.exchange_order_id), (snapshot.client_order_id, snapshot.exchange_order_id))
        sent_at = int(self.now) - two_days
        self.assertEqual([{
            "account_number": self.dialect.account, "symbol": "BTC-USD", "created_at_start": iso(sent_at - 300),
            "created_at_end": iso(sent_at + 300)}], queries)

    async def test_a_window_is_read_to_its_last_page(self):
        order = await self.order_of_unknown_outcome()
        for _ in range(4):
            await self.place()
        self.dialect.PAGE_SIZE = 2
        snapshot, queries = await self.look_up(order)  # the oldest one comes last
        self.assertEqual(self.id_on_exchange(order), snapshot.exchange_order_id)
        self.assertEqual([None, "2", "4"], [query.pop("cursor", None) for query in queries])
        self.assertEqual([queries[0]] * 3, queries)
        self.stand_in.hide_order(order.client_order_id)
        snapshot, queries = await self.look_up(order)
        self.assertEqual((None, 2), (snapshot, len(queries)))

    async def test_a_window_with_a_page_that_fails_says_nothing_about_the_order(self):
        order = await self.order_of_unknown_outcome()
        self.stand_in.hide_order(order.client_order_id)
        for _ in range(5):
            await self.place()
        self.dialect.PAGE_SIZE = 2
        for page in range(3):
            for name, fault in (
                ("refused", lambda: self.stand_in.refuse_next(self.LIST, 500, "server_error")),
                ("cut", lambda: self.stand_in.cut_next_answer(self.LIST)),
                ("does not say where it goes on", lambda: self.stand_in.change_next_answer(self.LIST, next="")),
            ):
                with self.subTest(page=page, fault=name):
                    for _ in range(page):
                        self.stand_in.change_next_answer(self.LIST)  # a good page
                    fault()
                    with self.assertRaises((PolledRefusalError, PolledAnswerIncompleteError)):
                        await self.look_up(order)
                    self.assertEqual([], self.stand_in._faults)
        # The same in a pass: the list of changes, the first page of the window, and the second one, which fails.
        self.stand_in.truncate_next_list(self.LIST)
        self.stand_in.change_next_answer(self.LIST)
        self.stand_in.refuse_next(self.LIST, 500, "server_error")
        with self.assertLogs(self.connector.logger(), level="WARNING") as logs:
            self.assertFalse(await self.read())
        self.assertNotIn("does not show order", "\n".join(logs.output))
        self.assertEqual((self.UNKNOWN, OrderState.OPEN), (order.exchange_order_id, order.current_state))

    async def test_a_window_with_a_page_without_a_row_says_nothing_about_the_order(self):
        """A page names a next one only if there is more. So such a page lacks its rows, and the order can be one of them."""
        order = await self.order_of_unknown_outcome()  # the oldest one, so it is on the last page
        for _ in range(4):
            await self.place()
        self.dialect.PAGE_SIZE = 2
        for page, name, fault in (
            (0, "names a next one", lambda: self.stand_in.change_next_answer(self.LIST, results=[])),
            (1, "names a next one", lambda: self.stand_in.change_next_answer(self.LIST, results=[])),
            (1, "calls itself the last one", lambda: self.stand_in.truncate_next_list(self.LIST)),
            (2, "calls itself the last one", lambda: self.stand_in.truncate_next_list(self.LIST)),
        ):
            with self.subTest(name, page=page):
                for _ in range(page):
                    self.stand_in.change_next_answer(self.LIST)  # a good page
                fault()
                with self.assertRaisesRegex(PolledAnswerIncompleteError, "has a page without a row"):
                    await self.look_up(order)
                self.assertEqual([], self.stand_in._faults)
        snapshot, _ = await self.look_up(order)
        self.assertEqual(self.id_on_exchange(order), snapshot.exchange_order_id)

    async def test_a_report_with_only_the_exchange_order_id_is_about_the_order_that_has_it(self):
        order = await self.new_order()
        whole, without = self.row(order), self.row(order, client_order_id=None)
        for rows in ((without,), (without, without), (whole, without), (without, whole)):
            with self.subTest(ids=[row["client_order_id"] for row in rows]):
                self.show_next(*rows)
                snapshot, _ = await self.look_up(order)
                self.assertEqual(
                    (order.client_order_id, order.exchange_order_id), (snapshot.client_order_id, snapshot.exchange_order_id))
        ended = {**without, "state": "canceled"}
        for rows in (
            (whole, ended), (ended, whole), ({**whole, "client_order_id": "FAKE"},),
            (without, {**whole, "client_order_id": str(uuid.uuid4())}),
        ):
            with self.subTest(rows=[(row["client_order_id"], row["state"]) for row in rows]):
                self.show_next(*rows)
                with self.assertRaises(PolledAnswerIncompleteError):
                    await self.look_up(order)

        # As long as the exchange order id of an order is not known, only a row with both ids says whose it is.
        unknown = await self.order_of_unknown_outcome()
        whole, without = self.row(unknown), self.row(unknown, client_order_id=None)
        self.show_next(without)
        self.assertIsNone((await self.look_up(unknown))[0])
        self.show_next(without, whole)
        self.assertEqual(unknown.client_order_id, (await self.look_up(unknown))[0].client_order_id)

    async def test_a_window_is_read_to_its_end_also_after_the_order_was_seen(self):
        """The order is on the first of two pages. What the second one says can contradict that, or never arrive."""
        for _ in range(3):
            await self.place()
        order = await self.order_of_unknown_outcome()  # the newest one, so it comes first
        self.dialect.PAGE_SIZE = 2
        snapshot, queries = await self.look_up(order)
        self.assertEqual((self.id_on_exchange(order), 2), (snapshot.exchange_order_id, len(queries)))
        for name, fault in (
            ("refused", lambda: self.stand_in.refuse_next(self.LIST, 500, "server_error")),
            ("cut", lambda: self.stand_in.cut_next_answer(self.LIST)),
            ("another state of the order", lambda: self.show_next(self.row(order, state="canceled"))),
        ):
            with self.subTest(name):
                self.stand_in.change_next_answer(self.LIST)  # the first page as it is
                fault()
                with self.assertRaises((PolledRefusalError, PolledAnswerIncompleteError)):
                    await self.look_up(order)
                # The same in a pass, whose list of changes does not show the order.
                self.stand_in.truncate_next_list(self.LIST)
                self.stand_in.change_next_answer(self.LIST)
                fault()
                self.assertFalse(await self.read())
                self.assertEqual([], self.stand_in._faults)
                self.assertEqual(
                    (self.UNKNOWN, OrderState.OPEN, [self.CREATED]),
                    (order.exchange_order_id, order.current_state, self.event_names))
        self.assertTrue(await self.read())
        self.assertEqual(self.id_on_exchange(order), order.exchange_order_id)

    async def test_a_window_that_has_the_exchange_order_id_for_another_order_too_is_not_used(self):
        """One of the two rows is wrong, and nobody knows which. So the order must not end by the one that names it."""
        order = await self.order_of_unknown_outcome()
        self.stand_in.orders[order.client_order_id].exchange_order_id = IDS_WITH_LETTERS[0]
        own, other = self.row(order, state="canceled"), self.row(order, client_order_id=str(uuid.uuid4()))
        in_capitals = {**other, "id": other["id"].upper()}  # the same UUID, only written in another way
        self.assertNotEqual(other["id"], in_capitals["id"])
        for rows in ((own, other), (other, own), (own, in_capitals), (in_capitals, own)):
            self.show_next(*rows)
            with self.assertRaises(PolledAnswerIncompleteError):
                await self.look_up(order)
            self.stand_in.truncate_next_list(self.LIST)  # the list of the changes
            self.show_next(*rows)
            self.assertFalse(await self.read())
            self.show_next(*rows)  # and now the list of the changes has them itself, so there is no window
            self.assertFalse(await self.read())
            self.assertEqual([], self.stand_in._faults)
            self.assertEqual(
                (self.UNKNOWN, OrderState.OPEN, [self.CREATED]),
                (order.exchange_order_id, order.current_state, self.event_names))
            self.connector._throttler._task_logs.clear()  # without the real limits, which would make this test wait
        self.assertTrue(await self.read())
        self.assertEqual((self.id_on_exchange(order), OrderState.OPEN), (order.exchange_order_id, order.current_state))
        for row in (other, in_capitals):  # this order is known by its id now, so the other one alone contradicts it
            self.show_next(row)
            with self.assertRaises(PolledAnswerIncompleteError):
                await self.look_up(order)

    async def test_an_id_in_capital_letters_is_the_same_id(self):
        first_id, first_exchange_id, second_id, second_exchange_id = IDS_WITH_LETTERS
        self.patch(self.connector, "_new_client_order_id", side_effect=[first_id, second_id])
        order = await self.order_of_unknown_outcome()
        self.stand_in.orders[first_id].exchange_order_id = first_exchange_id
        row = self.row(order)
        for changes in ({"id": first_exchange_id.upper(), "client_order_id": first_id.upper()}, {}):
            self.show_next({**row, **changes})
            self.assertTrue(await self.read())
            self.assertEqual((first_exchange_id, OrderState.OPEN), (order.exchange_order_id, order.current_state))
        self.stand_in.change_next_answer(self.PLACE, client_order_id=second_id.upper(), id=second_exchange_id.upper())
        order = await self.new_order()
        self.assertEqual((second_id, second_exchange_id), (order.client_order_id, order.exchange_order_id))

    async def test_an_order_that_is_shown_twice_with_two_contents_is_not_used(self):
        order = await self.new_order()
        row = self.row(order)
        self.show_next(row, row)
        self.assertEqual(order.client_order_id, (await self.look_up(order))[0].client_order_id)
        self.show_next(row, {**row, "state": "canceled"})
        with self.assertRaises(PolledAnswerIncompleteError):
            await self.look_up(order)

    async def test_a_row_of_another_account_spoils_the_list(self):
        order = await self.new_order()
        for wrong in (SECOND_ACCOUNT, None, ""):
            with self.subTest(wrong):
                self.show_next(self.row(order, account_number=wrong, state="canceled"))
                with self.assertRaises(PolledAnswerIncompleteError) as caught:
                    await self.connector._request_changed_snapshots(self.now)
                for account_number in (self.dialect.account, SECOND_ACCOUNT):
                    self.assertNotIn(account_number, str(caught.exception))
                self.assertEqual(OrderState.OPEN, order.current_state)

    async def test_orders_of_somebody_else_spoil_nothing(self):
        """The owner can place some in the app. Whatever their rows have in them, that of the bot is used."""
        order = await self.new_order()
        self.fill(order, "0.5", "100", fee="0.4")
        rows = [
            self.row(order, **{"id": str(uuid.uuid4()), "client_order_id": str(uuid.uuid4()), **changes})
            for changes in (
                {}, {"client_order_id": None}, {"client_order_id": ["FAKE"]}, {"client_order_id": "FAKE"},
                {"state": ["open"], "side": {}, "symbol": None},
                {"executions": "FAKE", "average_price": {}}, {"executions": [None, {}, 5, {"effective_price": "FAKE"}]},
                {"filled_asset_quantity": None, "fee_charged": "FAKE"}, {"updated_at": 5},
                {"executions": [{"effective_price": "1E+999999999", "quantity": "1E+999999999"}]},
                {"average_price": "1E+999999999", "filled_asset_quantity": "1E+999999999", "fee_charged": "1E+999999999"})]
        self.show_next(*rows, self.row(order))
        self.assertTrue(await self.read())
        self.assertEqual(
            (Decimal("0.5"), OrderState.PARTIALLY_FILLED), (order.executed_amount_base, order.current_state))
        self.assertEqual([self.CREATED, self.FILL], self.event_names)

    async def test_the_first_pass_waits_for_the_balances_to_know_the_account(self):
        await self.new_order()
        await self.connector._update_balances()  # this ends the hold, which would be a reason to ask once more
        self.patch(RobinhoodExchange, "BALANCE_POLL_INTERVAL", self.balance_interval)
        for is_good in (False, True):
            with self.subTest(is_good=is_good):
                self.restore()
                asked = len(self.stand_in.requests)
                if not is_good:
                    self.stand_in.refuse_next(CONSTANTS.ACCOUNTS_PATH_URL, 500, "server_error")
                await self.connector._status_polling_loop_fetch_updates()
                paths = [CONSTANTS.ACCOUNTS_PATH_URL, CONSTANTS.HOLDINGS_PATH_URL, CONSTANTS.ORDERS_PATH_URL]
                self.assertEqual(
                    paths if is_good else paths[:1], [request.path for request in self.stand_in.requests[asked:]])
                self.assertEqual(is_good, not self.connector.is_balance_settling)
                self.assertEqual(1, len(self.connector.in_flight_orders))

    async def test_the_usd_total_of_an_unknown_buy_waits_for_balances_after_its_report(self):
        order = await self.order_of_unknown_outcome()
        clock = self.patch(self.connector, "_time", return_value=self.now)
        del self.stand_in.balances["BTC"]
        await self.connector._update_balances()
        self.assertFalse(self.connector.is_total_complete("USD"))
        self.assertTrue(self.connector.is_total_complete("BTC"))
        self.fill(order, "0.5", "100", fee="0.4")
        clock.return_value += 1
        self.assertTrue(await self.read())
        self.assertEqual(Decimal("0.5"), order.executed_amount_base)
        self.assertFalse(self.connector.is_total_complete("USD"))
        self.assertEqual(self.now, self.connector.balance_generation("USD"))
        self.assertEqual(0, self.connector.get_balance("BTC"))
        self.assertEqual(self.now, self.connector.balance_generation("BTC"))
        self.stand_in.set_balance("BTC", "0.5", "0.5")
        self.stand_in.change_next_answer(CONSTANTS.HOLDINGS_PATH_URL, results=[{}])
        with self.assertRaises(PolledAnswerIncompleteError):
            await self.connector._update_balances()
        self.assertFalse(self.connector.is_total_complete("USD"))
        self.assertEqual(self.now, self.connector.balance_generation("BTC"))
        await self.connector._update_balances()
        self.assertTrue(self.connector.is_total_complete("USD"))
        self.assertEqual(Decimal("0.5"), self.connector.get_balance("BTC"))
        self.assertEqual(self.now + 1, self.connector.balance_generation("BTC"))
        self.assertEqual(self.now + 1, self.connector.balance_generation("USD"))
        self.assertEqual(Decimal("950.975"), self.connector.get_balance("USD"))
        self.assertEqual(1, len(self.sent_orders()))

    async def test_a_buy_can_start_and_fill_while_the_holdings_are_on_the_way(self):
        request = self.connector._request_all_rows
        clock = self.patch(self.connector, "_time", return_value=self.now)

        async def request_and_fill(path_url, **parameters):
            rows = await request(path_url, **parameters)
            if path_url == CONSTANTS.HOLDINGS_PATH_URL:
                clock.return_value += 1
                order = await self.new_order()
                self.fill(order, "1", "100", fee="0.4")
                self.assertTrue(await self.read())
                self.assertIs(OrderState.FILLED, order.current_state)
            return rows

        with patch.object(self.connector, "_request_all_rows", request_and_fill):
            await self.connector._update_balances()
        self.assertEqual({}, self.connector.in_flight_orders)
        self.assertFalse(self.connector.is_total_complete("USD"))
        self.assertEqual(self.now, self.connector.balance_generation("USD"))
        await self.connector._update_balances()
        self.assertTrue(self.connector.is_total_complete("USD"))
        self.assertEqual(self.now + 1, self.connector.balance_generation("USD"))
        self.assertEqual(1, len(self.sent_orders()))

    async def test_a_restored_order_counts_in_the_usd_total_once_a_list_has_shown_it(self):
        """Only that proves that it belongs to the account of this key."""
        await self.new_order(amount="2", price="100")
        self.stand_in.hide_order((await self.new_order(amount="1", price="100")).client_order_id)
        self.restore()
        await self.prepare()
        self.assertEqual(Decimal("900.5"), self.connector.get_balance("USD"))
        self.assertFalse(self.connector.is_total_complete("USD"))
        self.assertTrue(await self.read())
        await self.connector._update_balances()
        self.assertEqual(Decimal("900.5") + Decimal("201.9"), self.connector.get_balance("USD"))
        self.assertFalse(self.connector.is_total_complete("USD"))  # the hidden buy still lacks an account

    async def test_a_report_that_is_not_used_does_not_tell_whose_a_restored_order_is(self):
        order = await self.new_order(amount="2", price="100")
        self.restore()
        await self.prepare()
        for changes in ({"id": str(uuid.uuid4())}, {"symbol": "ETH-USD"}, {"side": "sell"}):
            with self.subTest(changes):
                self.show_next(self.row(order, **changes))
                self.assertFalse(await self.read())
                await self.connector._update_balances()
                self.assertEqual(Decimal("900.5"), self.connector.get_balance("USD"))
                self.assertFalse(self.connector.is_total_complete("USD"))
        self.assertTrue(await self.read())
        self.assertFalse(self.connector.is_total_complete("USD"))
        await self.connector._update_balances()
        self.assertEqual(Decimal("900.5") + Decimal("201.9"), self.connector.get_balance("USD"))
        self.assertTrue(self.connector.is_total_complete("USD"))


class TestFills(RobinhoodOrdersTestCase):
    """The limits have their real numbers here, but count for a moment and not for a minute. Otherwise long tests would wait."""

    async def asyncSetUp(self):
        for limit in CONSTANTS.RATE_LIMITS:  # before the connector is made, which takes a copy of them
            self.patch(limit, "time_interval", 0.05)
        await super().asyncSetUp()

    async def order_with_two_fills(self, amount: str = "1"):
        """0.3 BTC for 30.2 USD. The average price is 100.666..., so it is rounded, and its product is not that value."""
        order = await self.new_order(amount=amount)
        self.fill(order, "0.1", "100", fee="0.1")
        self.fill(order, "0.2", "101", fee="0.2")
        return order

    async def test_two_identical_executions_are_both_counted(self):
        order = await self.new_order()
        for amount, price in (("0.2", "100"), ("0.2", "100"), ("0.1", "95")):
            self.fill(order, amount, price, fee="0.1")
        row = self.row(order, average_price=None)  # so that only the executions say the value
        self.assertEqual(row["executions"][0], row["executions"][1])
        self.show_next(row)
        self.assertTrue(await self.read())
        (fill,) = self.fills_of(order)
        self.assertEqual(
            (Decimal("0.5"), Decimal("49.5"), Decimal("99")),
            (fill.fill_base_amount, fill.fill_quote_amount, fill.fill_price))

    async def test_the_value_comes_from_the_executions_and_not_from_the_rounded_average(self):
        order = await self.order_with_two_fills()
        average = Decimal(str(self.row(order)["average_price"]))
        self.assertNotEqual(Decimal("30.2"), average * Decimal("0.3"))
        self.assertTrue(await self.read())
        (fill,) = self.fills_of(order)
        self.assertEqual((Decimal("0.3"), Decimal("30.2")), (fill.fill_base_amount, fill.fill_quote_amount))
        self.fill(order, "0.4", "98", fee="0.3")
        self.assertTrue(await self.read())
        fill = self.fills_of(order)[1]
        self.assertEqual((Decimal("0.4"), Decimal("98")), (fill.fill_base_amount, fill.fill_price))
        self.assertEqual(
            [f"{order.client_order_id}-{total}" for total in ("0.3", "0.7")], list(order.order_fills))

    async def test_without_all_executions_the_average_price_says_the_value(self):
        average = Decimal("100.66666666666667")
        for executions in (None, "FAKE", [], [{}], [{"quantity": "0.3"}], "only the first", "no such field"):
            with self.subTest(executions):
                order = await self.order_with_two_fills(amount="0.3")
                row = self.row(order)
                self.assertEqual(average, Decimal(str(row["average_price"])))
                if executions == "no such field":
                    del row["executions"]
                else:
                    row["executions"] = row["executions"][:1] if executions == "only the first" else executions
                self.show_next(row)
                self.assertTrue(await self.read())
                (fill,) = self.fills_of(order)
                self.assertEqual((average * Decimal("0.3"), average), (fill.fill_quote_amount, fill.fill_price))
                self.assertEqual(OrderState.FILLED, order.current_state)

    async def test_a_fill_without_any_price_is_not_booked_and_the_order_does_not_end_without_it(self):
        order = await self.order_with_two_fills(amount="0.3")
        self.show_next(self.row(order, executions=[], average_price=None))
        self.assertFalse(await self.read())
        self.assertEqual(({}, OrderState.OPEN), (order.order_fills, order.current_state))
        self.assertTrue(await self.read())
        self.assertEqual((1, OrderState.FILLED), (len(order.order_fills), order.current_state))

    async def test_what_has_filled_is_the_larger_of_the_filled_amount_and_the_sum_of_the_executions(self):
        """An end is used like any other report. The average price is a wrong one here, so it shows where the value is from."""
        for word, state in (("open", OrderState.PARTIALLY_FILLED), ("canceled", OrderState.CANCELED)):
            for filled, average_price in ((0.6, 90.0), (0.0, None), (0.7, 90.0)):
                with self.subTest(word=word, filled=filled):
                    order = await self.new_order()
                    for amount, price in (("0.3", "100"), ("0.3", "98"), ("0.1", "97")):
                        self.fill(order, amount, price, fee="0.1")
                    self.show_next(self.row(order, state=word, filled_asset_quantity=filled, average_price=average_price))
                    self.assertTrue(await self.read())
                    (fill,) = self.fills_of(order)
                    self.assertEqual(
                        (state, Decimal("0.7"), Decimal("69.1"), f"{order.client_order_id}-0.7"),
                        (order.current_state, fill.fill_base_amount, fill.fill_quote_amount, fill.trade_id))
                    await self.connector._update_balances()  # this ends the hold, or there is no money for the last order

    async def test_an_end_with_less_than_what_is_booked_is_not_used_and_the_next_report_ends_the_order(self):
        """
        What is booked is saved with the order. So nothing else has to be remembered, and it is the same after a restart. The
        recorder saves the order with its fill, just before its state changes. So it comes back as OPEN, with the 0.7 booked, and
        a report that is not used does not change that either.
        """
        for is_restarted, state in ((False, OrderState.PARTIALLY_FILLED), (True, OrderState.OPEN)):
            with self.subTest(is_restarted=is_restarted):
                order = await self.new_order()
                for amount in ("0.3", "0.3", "0.1"):
                    self.fill(order, amount, "100", fee="0.1")
                self.show_next(self.row(order, state="open", filled_asset_quantity=0.6))
                self.assertTrue(await self.read())
                self.assertEqual(Decimal("0.7"), order.executed_amount_base)
                if is_restarted:
                    self.restore()
                    await self.prepare()
                    order = self.connector.in_flight_orders[order.client_order_id]
                self.assertEqual((state, Decimal("0.7")), (order.current_state, order.executed_amount_base))
                self.stand_in.end_order(order.client_order_id, "canceled")
                good = self.row(order)
                first, second, _ = good["executions"]
                for executions in ([], None, [first], [first, second], [first, second, {"quantity": "0.1"}]):
                    self.show_next({**good, "filled_asset_quantity": 0.6, "executions": executions})
                    with self.assertLogs(self.connector.logger(), level="WARNING") as logs:
                        self.assertFalse(await self.read())
                    (line,) = [record.getMessage() for record in logs.records]
                    self.assertIn("The filled amount 0.6 is lower than the 0.7 that are booked already.", line)
                    self.assertEqual(
                        (state, [Decimal(70)]),
                        (order.current_state, [fill.fill_quote_amount for fill in self.fills_of(order)]))
                self.assertTrue(await self.read())
                self.assertEqual(
                    (OrderState.CANCELED, [Decimal(70)]),
                    (order.current_state, [fill.fill_quote_amount for fill in self.fills_of(order)]))

    async def test_a_report_of_less_than_what_is_booked_carries_the_booked_value_and_no_price(self):
        """The 0.6 are worth more by their average price than the 0.7 that are booked: 60 USD, and not 56."""
        order = await self.new_order()
        self.fill(order, "0.7", "80", fee="0.1")
        self.assertTrue(await self.read())
        row = self.row(order, state="canceled", filled_asset_quantity=0.6, average_price=100.0, executions=[])
        self.assertEqual(Decimal(60), self.connector._snapshot_of(row).cumulative_quote)
        for ids in ({}, {"client_order_id": None}):
            report = self.connector._with_booked_value(self.connector._snapshot_of({**row, **ids}))
            self.assertEqual(
                (Decimal("0.6"), Decimal(56), None),
                (report.cumulative_base, report.cumulative_quote, report.average_price))
        self.show_next(row)
        self.assertFalse(await self.read())
        self.assertEqual(
            (OrderState.PARTIALLY_FILLED, [Decimal(56)]),
            (order.current_state, [fill.fill_quote_amount for fill in self.fills_of(order)]))

    async def test_the_executions_of_a_report_that_is_not_used_count_for_nothing_later(self):
        """Its 0.7 were never booked. So they are no reason to refuse the end with 0.6, which is more than the booked 0.3."""
        order = await self.new_order()
        self.fill(order, "0.3", "100", fee="0.1")
        self.assertTrue(await self.read())
        self.fill(order, "0.3", "99", fee="0.1")
        end = self.row(order, state="canceled", executions=[])
        executions = [{"effective_price": "100", "quantity": "0.7", "timestamp": iso(0)}]
        self.show_next({**end, "state": "FAKE", "executions": executions})
        self.assertFalse(await self.read())
        self.assertEqual(
            (OrderState.PARTIALLY_FILLED, Decimal("0.3")), (order.current_state, order.executed_amount_base))
        self.show_next(end)
        self.assertTrue(await self.read())
        self.assertEqual(
            (OrderState.CANCELED, [(Decimal("0.3"), Decimal(30)), (Decimal("0.3"), Decimal("29.7"))]),
            (order.current_state, [(fill.fill_base_amount, fill.fill_quote_amount) for fill in self.fills_of(order)]))

    async def test_a_report_whose_executions_cannot_be_read_counts_as_one_without_executions(self):
        """The filled amount and the average price say it all then, also for an end. The good execution does not count either."""
        good = {"effective_price": "100", "quantity": "0.2"}
        by_average, by_executions = (Decimal("0.1"), Decimal("9.9")), (Decimal("0.2"), Decimal(20))
        for execution, expected in (
            ({"quantity": "0.2"}, by_average), ({"effective_price": None, "quantity": "0.2"}, by_average),
            ({"effective_price": "FAKE", "quantity": "0.2"}, by_average), ({"effective_price": "0", "quantity": "0.2"}, by_average),
            ({"effective_price": "100"}, by_average), ({"effective_price": "100", "quantity": "FAKE"}, by_average),
            ({"effective_price": "100", "quantity": "-0.2"}, by_average), ({}, by_average), (None, by_average),
            # One of nothing is no fill, whatever its price is.
            ({"effective_price": "100", "quantity": "0"}, by_executions), ({"quantity": "0"}, by_executions),
        ):
            for executions in ([good, execution], [execution, good]):
                with self.subTest(executions):
                    order = await self.new_order(amount="0.5")
                    self.fill(order, "0.2", "100", fee="0.1")
                    self.show_next(self.row(
                        order, state="canceled", executions=executions, filled_asset_quantity=0.1, average_price=99.0))
                    self.assertTrue(await self.read())
                    (fill,) = self.fills_of(order)
                    self.assertEqual(
                        (OrderState.CANCELED, expected),
                        (order.current_state, (fill.fill_base_amount, fill.fill_quote_amount)))
                    await self.connector._update_balances()  # this ends the hold, or there is no money for the last order

    async def test_a_filled_amount_that_is_too_old_by_its_last_digit_is_seen(self):
        """
        As doubles the two amounts are the same. They are not taken for equal, also not if the filled one came as a double that
        was rounded down: each digit of the executions is booked, and by their price.
        """
        self.assertEqual((1.0, 0.5), (float("0.999999999999999999"), float("0.500000000000000001")))
        self.patch(polled_stand_in, "json", SimpleNamespace(
            dumps=lambda answer: json.dumps(answer).replace('"FAKE-EXACT"', "0.999999999999999999"), loads=json.loads))
        for filled, quantity in (
            ("0.999999999999999999", "1"), ("FAKE-EXACT", "1"), ("0.5", "0.500000000000000001"), (0.5, "0.500000000000000001"),
        ):
            with self.subTest(filled=filled, quantity=quantity):
                order = await self.new_order(amount="2")
                for word, state in (("open", OrderState.PARTIALLY_FILLED), ("canceled", OrderState.CANCELED)):
                    self.show_next(self.row(
                        order, state=word, filled_asset_quantity=filled, average_price=99.0, fee_charged=0.95,
                        executions=[{"effective_price": "100", "quantity": quantity, "timestamp": iso(0)}]))
                    self.assertTrue(await self.read())
                    self.assertEqual(state, order.current_state)
                    self.assertEqual(
                        [(Decimal(quantity), Decimal(quantity) * 100)],
                        [(fill.fill_base_amount, fill.fill_quote_amount) for fill in self.fills_of(order)])
                await self.connector._update_balances()  # this ends the hold, or there is no money for the last order

    async def test_an_order_ends_also_if_its_executions_were_missing_once(self):
        """The two values differ in the last digits then. Nothing new has filled, so the booked one stays, also after a restart."""
        for is_missing_first, is_restarted, value in (
            (True, False, "30.200000000000001"), (True, True, "30.200000000000001"), (False, False, "30.2"), (False, True, "30.2"),
        ):
            with self.subTest(is_missing_first=is_missing_first, is_restarted=is_restarted):
                order = await self.order_with_two_fills()
                without_executions = {"executions": []}
                self.show_next(self.row(order, state="partially_filled", **(without_executions if is_missing_first else {})))
                self.assertTrue(await self.read())
                for wrong in (  # none of these is used, and none changes anything
                    {"filled_asset_quantity": "FAKE"}, {"filled_asset_quantity": None}, {"filled_asset_quantity": "-0.1"},
                    {"filled_asset_quantity": "0.1", **without_executions}, {"filled_asset_quantity": "0.4", "state": "FAKE"},
                ):
                    self.show_next(self.row(order, **wrong))
                    self.assertFalse(await self.read())
                if is_restarted:
                    self.restore()
                    await self.prepare()
                    order = self.connector.in_flight_orders[order.client_order_id]
                for word, state in (("partially_filled", OrderState.PARTIALLY_FILLED), ("canceled", OrderState.CANCELED)):
                    self.show_next(self.row(order, state=word, **({} if is_missing_first else without_executions)))
                    self.assertTrue(await self.read())
                    self.assertEqual(state, order.current_state)
                    self.assertEqual([Decimal(value)], [fill.fill_quote_amount for fill in self.fills_of(order)])

    async def test_an_end_at_the_booked_amount_counts_whatever_its_prices_say(self):
        """Nothing new has filled, so what is booked stays. No line names another value, however large the difference is."""
        await self.new_order(amount="0.1")  # it stays open, so the list is also read after the end of the other ones
        for price, average_price in (  # without a price there are no executions
            ("100.0000000000001", 100.0), ("99.99996", 100.0), ("100.00000001", None), (None, 99.99996), (None, 100.01),
            (None, None), ("100.02", 100.0), (None, 99.98), (None, 1E+300),
        ):
            with self.subTest(price=price, average_price=average_price):
                order = await self.new_order()
                self.fill(order, "0.5", "100", fee="0.4")
                self.assertTrue(await self.read())
                self.assertEqual((1, OrderState.PARTIALLY_FILLED), (len(order.order_fills), order.current_state))
                executions = [] if price is None else [{"effective_price": price, "quantity": "0.5", "timestamp": iso(0)}]
                report = self.row(order, executions=executions, average_price=average_price)
                for ids in ({}, {"client_order_id": None}):  # the base class sees no other value and no price
                    snapshot = self.connector._with_booked_value(self.connector._snapshot_of({**report, **ids}))
                    self.assertEqual(
                        (Decimal("0.5"), Decimal(50), None),
                        (snapshot.cumulative_base, snapshot.cumulative_quote, snapshot.average_price))
                with self.assertNoLogs(self.connector.logger(), level="WARNING"):
                    for word in ("partially_filled", "canceled", "canceled"):  # the last one comes after the end
                        self.show_next({**report, "state": word})
                        self.assertTrue(await self.read())
                self.assertEqual(
                    (OrderState.CANCELED, [Decimal(50)]),
                    (order.current_state, [fill.fill_quote_amount for fill in self.fills_of(order)]))
                await self.connector._update_balances()  # this ends the hold, or there is no money for the last order

    async def test_an_end_that_a_list_shows_twice_with_two_prices_counts(self):
        """At the booked amount the prices say nothing new, so the two rows agree. Any other difference is a contradiction."""
        for is_in_window, changes in ((False, {}), (False, {"client_order_id": None}), (True, {})):
            with self.subTest(is_in_window=is_in_window, changes=changes):
                order = await self.new_order()
                self.fill(order, "0.5", "100", fee="0.4")
                self.assertTrue(await self.read())
                row = self.row(order, state="canceled", executions=[], average_price=100.0)
                more = {**row, "filled_asset_quantity": 0.6}
                for first, second, is_used in (
                    (row, {**row, "fee_charged": 0.5}, False), (row, {**row, "state": "partially_filled"}, False),
                    (row, more, False), (more, {**more, "average_price": 99.0}, False),  # here the price is one of a new fill
                    (row, {**row, "average_price": 99.99996, **changes}, True),
                ):
                    if is_in_window:
                        self.stand_in.truncate_next_list(self.LIST)  # the list of the changes
                    self.show_next(first, second)
                    self.assertEqual(is_used, await self.read())
                    self.assertEqual([], self.stand_in._faults)
                    self.assertEqual(
                        (OrderState.CANCELED if is_used else OrderState.PARTIALLY_FILLED, [Decimal(50)]),
                        (order.current_state, [fill.fill_quote_amount for fill in self.fills_of(order)]))

    async def test_a_report_that_does_not_fit_the_order_is_not_used_at_the_booked_amount_either(self):
        """
        Neither before the end of the order nor after it, and also if the rows have only its exchange order id. Before the end the
        one line says what does not fit. After it nobody looks at more than the filled amount, so there is no line about the rest.
        No line is ever about the other value.
        """
        await self.new_order(amount="0.1")  # it stays open, so the list is also read after the end of the other ones
        no_client_id = {"client_order_id": None}
        for is_ended, changes in ((False, {}), (False, no_client_id), (True, {}), (True, no_client_id)):
            with self.subTest(is_ended=is_ended, changes=changes):
                order = await self.new_order()
                self.fill(order, "0.5", "100", fee="0.4")
                if is_ended:
                    self.stand_in.end_order(order.client_order_id, "canceled")
                self.assertTrue(await self.read())
                state = OrderState.CANCELED if is_ended else OrderState.PARTIALLY_FILLED
                for wrong, problem in (  # the last one calls it filled, but only half of its amount has
                    ({"symbol": "ETH-USD"}, "The answer has another pair than the order."),
                    ({"side": "sell"}, "The answer has another side than the order."),
                    ({"state": "FAKE"}, "a word for the state of the order that is not in the list"),
                    ({"state": "filled"}, "calls the order filled, but says that less than its amount is"),
                ):
                    self.show_next(self.row(order, executions=[], average_price=90.0, **changes, **wrong))
                    if is_ended:
                        with self.assertNoLogs(self.connector.logger(), level="WARNING"):
                            self.assertTrue(await self.read())
                    else:
                        with self.assertLogs(self.connector.logger(), level="WARNING") as logs:
                            self.assertFalse(await self.read())
                        (line,) = [record.getMessage() for record in logs.records]
                        self.assertIn(problem, line)
                        self.assertNotIn("value", line)
                    self.assertEqual(
                        (state, [Decimal(50)]),
                        (order.current_state, [fill.fill_quote_amount for fill in self.fills_of(order)]))
                self.show_next(self.row(order, state="canceled", executions=[], average_price=99.0, **changes))
                with self.assertNoLogs(self.connector.logger(), level="WARNING"):
                    self.assertTrue(await self.read())
                self.assertEqual(
                    (OrderState.CANCELED, [Decimal(50)]),
                    (order.current_state, [fill.fill_quote_amount for fill in self.fills_of(order)]))

    async def test_two_rows_with_two_values_for_the_booked_amount_agree_and_no_line_names_them(self):
        """If a list shows an order twice, one row is used: the first one of a window, and the last one of the changes."""
        for is_in_window in (False, True):
            for average_prices in ((90.0, 100.0), (100.0, 90.0), (90.0, None), (None, 90.0)):
                with self.subTest(is_in_window=is_in_window, average_prices=average_prices):
                    order = await self.new_order()
                    self.fill(order, "0.5", "100", fee="0.4")
                    self.assertTrue(await self.read())
                    if is_in_window:
                        self.stand_in.truncate_next_list(self.LIST)  # the list of the changes
                    self.show_next(*(
                        self.row(order, state="canceled", executions=[], average_price=price) for price in average_prices))
                    with self.assertNoLogs(self.connector.logger(), level="WARNING"):
                        self.assertTrue(await self.read())
                    self.assertEqual([], self.stand_in._faults)
                    self.assertEqual(
                        (OrderState.CANCELED, [Decimal(50)]),
                        (order.current_state, [fill.fill_quote_amount for fill in self.fills_of(order)]))
                    await self.connector._update_balances()  # this ends the hold, or there is no money for the last order

    async def test_the_report_after_an_old_amount_with_a_new_average_price_puts_the_sum_right(self):
        """
        The amount is one of 0.6 BTC, and the average price is one of all 0.7. So the new fill gets a price beyond the 100 USD that
        are the limit of the order. That is accepted, if no execution shows the 0.7. With the next report the values add up: to the
        last digit if it has the executions, and otherwise within the rounding of its average price.
        """
        for trade_type, first_price, sign in ((TradeType.BUY, "97", 1), (TradeType.SELL, "103", -1)):
            for shown in ("one without its price", "one without its amount", "one with a wrong amount", "the first", "none"):
                for is_by_average in (False, True):
                    with self.subTest(trade_type=trade_type, shown=shown, is_by_average=is_by_average):
                        order = await self.new_order(trade_type, price="100")
                        self.fill(order, "0.3", first_price, fee="0.1")
                        self.assertTrue(await self.read())
                        self.fill(order, "0.3", "100", fee="0.1")
                        self.fill(order, "0.1", "100", fee="0.1")
                        good, first_value = self.row(order), Decimal("0.3") * Decimal(first_price)
                        first, second, _ = good["executions"]
                        old = {**good, "filled_asset_quantity": 0.6, "executions": {
                            "one without its price": [first, second, {"quantity": "0.1"}],
                            "one without its amount": [first, second, {"effective_price": "100"}],
                            "one with a wrong amount": [first, second, {"effective_price": "100", "quantity": "FAKE"}],
                            "the first": [first], "none": []}[shown]}
                        average = Decimal(str(good["average_price"]))
                        second_value = average * Decimal("0.6") - first_value
                        self.assertGreater(sign * (second_value / Decimal("0.3") - 100), Decimal("0.4"))
                        for word in ("partially_filled", "open", "pending"):
                            self.show_next({**old, "state": word})
                            self.assertTrue(await self.read())
                            self.assertEqual(
                                (OrderState.PARTIALLY_FILLED, [first_value, second_value]),
                                (order.current_state, [fill.fill_quote_amount for fill in self.fills_of(order)]))

                        self.show_next({**good, "state": "canceled", **({"executions": []} if is_by_average else {})})
                        self.assertTrue(await self.read())
                        values, by_executions = [fill.fill_quote_amount for fill in self.fills_of(order)], first_value + 40
                        self.assertEqual((OrderState.CANCELED, 3), (order.current_state, len(values)))
                        self.assertEqual(average * Decimal("0.7") if is_by_average else by_executions, sum(values))
                        self.assertLess(abs(sum(values) - by_executions), Decimal("1E-13"))
                        await self.connector._update_balances()  # this ends the hold, or there is no coin for the last order

    async def test_an_end_with_an_old_amount_that_nothing_shows_is_used_and_a_line_names_what_is_missing(self):
        """
        Nobody can know then that 0.1 BTC are missing. If a later report has them, in one of its two numbers, the base class logs
        both amounts once.
        """
        await self.new_order(amount="0.1")  # it stays open, so the list is also read after the end of the other ones
        for executions, late_changes in (([], {"executions": []}), ([{"quantity": "0.7"}], {"filled_asset_quantity": 0.6})):
            with self.subTest(executions):
                order = await self.new_order()
                self.fill(order, "0.3", "97", fee="0.1")
                self.assertTrue(await self.read())
                self.fill(order, "0.3", "100", fee="0.1")
                self.fill(order, "0.1", "100", fee="0.1")
                good = self.row(order, state="canceled")
                self.show_next({**good, "filled_asset_quantity": 0.6, "executions": executions})
                self.assertTrue(await self.read())
                self.assertEqual((OrderState.CANCELED, Decimal("0.6")), (order.current_state, order.executed_amount_base))
                late = {**good, **late_changes}
                self.show_next(late)
                with self.assertLogs(self.connector.logger(), level="WARNING") as logs:
                    self.assertTrue(await self.read())
                (line,) = [record.getMessage() for record in logs.records]
                for part in (order.client_order_id, "a filled amount of 0.6", "the exchange says 0.7"):
                    self.assertIn(part, line)
                self.show_next(late)
                with self.assertNoLogs(self.connector.logger(), level="WARNING"):
                    self.assertTrue(await self.read())
                self.assertEqual((2, Decimal("0.6")), (len(order.order_fills), order.executed_amount_base))

    async def test_a_last_tiny_fill_at_the_limit_and_an_average_price_that_is_rounded_up_do_not_hold_up_the_end(self):
        """
        MADE UP: an average price with three decimal places. It is 99.9996 for all fills, rounded up to 100. By it the tiny fill has
        cost 120 USD for one BTC, and the limit is 100. The order ends all the same, and its fills add up to the last report.
        """
        order = await self.new_order(price="100")
        self.fill(order, "0.5", "99.9996", fee="0.4")
        self.assertTrue(await self.read())
        self.fill(order, "0.00001", "100", fee="0.001")
        average = Decimal(str(self.row(order)["average_price"]))
        self.assertEqual((True, Decimal(100)), (average < 100, round(average, 3)))
        self.show_next(self.row(order, state="canceled", executions=[], average_price=100.0))
        self.assertTrue(await self.read())
        fills = self.fills_of(order)
        self.assertEqual(
            (OrderState.CANCELED, [Decimal("49.9998"), Decimal("0.0012")]),
            (order.current_state, [fill.fill_quote_amount for fill in fills]))
        self.assertEqual(
            (Decimal(120), Decimal("0.50001") * 100), (fills[1].fill_price, sum(fill.fill_quote_amount for fill in fills)))

    async def test_a_rounded_average_price_does_not_hold_up_the_end_after_a_fill_at_the_limit(self):
        """It is 100.666..., rounded up. By it the fill at the limit of 101 USD is worth a little more than the limit allows."""
        order = await self.new_order(price="101")
        self.fill(order, "0.1", "100", fee="0.1")
        self.assertTrue(await self.read())
        self.fill(order, "0.2", "101", fee="0.2")
        self.show_next(self.row(order, state="canceled", executions=[]))
        self.assertTrue(await self.read())
        self.assertGreater(Decimal("20.200000000000001"), Decimal("0.2") * order.price)
        self.assertEqual(
            (OrderState.CANCELED, [Decimal(10), Decimal("20.200000000000001")]),
            (order.current_state, [fill.fill_quote_amount for fill in self.fills_of(order)]))

    async def test_an_end_at_the_booked_amount_books_what_its_executions_have_more(self):
        """The filled amount is too old then. Without the executions the order would end without its last fill."""
        order = await self.new_order()
        self.fill(order, "0.2", "100", fee="0.1")
        self.assertTrue(await self.read())
        self.fill(order, "0.3", "101", fee="0.2")
        self.show_next(self.row(order, state="canceled", filled_asset_quantity=0.2, average_price=100.0))
        self.assertTrue(await self.read())
        self.assertEqual(
            (OrderState.CANCELED, [Decimal(20), Decimal("30.3")]),
            (order.current_state, [fill.fill_quote_amount for fill in self.fills_of(order)]))

    async def test_the_trades_add_up_to_the_last_report_whichever_number_was_the_larger_one_before(self):
        """
        The first report has no executions, and the second one has an old filled amount. The last one is by its executions, or by
        its rounded average price if they are the old ones.
        """
        for is_by_average in (False, True):
            with self.subTest(is_by_average=is_by_average):
                order = await self.new_order()
                self.fill(order, "0.3", "97", fee="0.1")
                self.show_next(self.row(order, executions=[]))
                self.assertTrue(await self.read())
                self.fill(order, "0.3", "100", fee="0.1")
                self.show_next(self.row(order, filled_asset_quantity=0.3, average_price=97.0))
                self.assertTrue(await self.read())
                self.fill(order, "0.1", "99", fee="0.1")
                last = self.row(order, state="canceled")
                if is_by_average:
                    last["executions"] = last["executions"][:2]
                self.show_next(last)
                self.assertTrue(await self.read())
                fills = self.fills_of(order)
                self.assertEqual(
                    (OrderState.CANCELED, [Decimal("0.3"), Decimal("0.3"), Decimal("0.1")]),
                    (order.current_state, [fill.fill_base_amount for fill in fills]))
                by_executions, by_average = Decimal(69), Decimal(str(last["average_price"])) * Decimal("0.7")
                self.assertNotEqual(by_executions, by_average)
                self.assertLess(abs(by_average - by_executions), Decimal("1E-13"))
                self.assertEqual(
                    by_average if is_by_average else by_executions, sum(fill.fill_quote_amount for fill in fills))

    async def test_a_second_fill_after_a_first_one_by_the_average_price(self):
        """
        It is worth what the total has risen by. So the two add up to the value of all executions, also after a restart, and also
        if a report by the executions has come in between: that corrects nothing, neither the trade nor what the next one is
        counted from.
        """
        for is_repeated, is_restarted in ((False, False), (False, True), (True, False), (True, True)):
            with self.subTest(is_repeated=is_repeated, is_restarted=is_restarted):
                order = await self.order_with_two_fills()
                self.show_next(self.row(order, executions=[]))
                self.assertTrue(await self.read())
                if is_repeated:
                    self.assertEqual(2, len(self.row(order)["executions"]))
                    self.assertTrue(await self.read())  # with both of them, as the stand-in shows the order by itself
                    self.assertEqual(
                        [Decimal("30.200000000000001")], [fill.fill_quote_amount for fill in self.fills_of(order)])
                if is_restarted:
                    self.restore()
                    await self.prepare()
                    order = self.connector.in_flight_orders[order.client_order_id]
                self.fill(order, "0.4", "98", fee="0.3")
                self.show_next(self.row(order, state="canceled"))
                self.assertTrue(await self.read())
                self.assertEqual(OrderState.CANCELED, order.current_state)
                values = [fill.fill_quote_amount for fill in self.fills_of(order)]
                self.assertEqual([Decimal("30.200000000000001"), Decimal("39.199999999999999")], values)
                self.assertEqual(Decimal("69.4"), sum(values))

    async def test_three_fills_add_up_to_the_value_of_the_last_report(self):
        """Whichever of them come by the average price. It is rounded, so the last value can be off by as much, and no more."""
        fills = (("0.1", "100"), ("0.2", "101"), ("0.3", "99.99"))
        for by_average in ((True, True, True), (True, False, False), (False, True, False), (False, False, True)):
            with self.subTest(by_average):
                order = await self.new_order(price="101")  # it buys for no more, so each of the fills is possible
                for is_by_average, (amount, price) in zip(by_average, fills):
                    self.fill(order, amount, price, fee="0.1")
                    row = self.row(order, **({"executions": []} if is_by_average else {}))
                    self.show_next(row)
                    self.assertTrue(await self.read())
                by_executions = Decimal("60.197")
                last = Decimal(str(row["average_price"])) * Decimal("0.6") if by_average[-1] else by_executions
                self.assertEqual(by_average[-1], last != by_executions)
                self.assertLess(abs(last - by_executions), Decimal("1E-13"))
                values = [fill.fill_quote_amount for fill in self.fills_of(order)]
                self.assertEqual((3, last), (len(values), sum(values)))

    async def test_a_rounded_average_price_never_takes_back_what_is_booked(self):
        """
        MADE UP: an average price with two decimal places, and a fill that is too small to be seen in it. The value stays at the
        booked one then. The base class books no fill that is worth nothing, so the order waits for a report that says more.
        """
        order = await self.new_order()
        self.fill(order, "0.5", "100", fee="0.4")
        self.assertTrue(await self.read())
        self.fill(order, "0.00001", "100", fee="0.001")
        row = self.row(order, state="canceled", executions=[], average_price=99.99)
        report = self.connector._with_booked_value(self.connector._snapshot_of(row))
        self.assertEqual((Decimal("0.50001"), Decimal(50)), (report.cumulative_base, report.cumulative_quote))
        self.show_next(row)
        self.assertFalse(await self.read())
        self.assertEqual((1, OrderState.PARTIALLY_FILLED), (len(order.order_fills), order.current_state))
        self.show_next(self.row(order, state="canceled"))
        self.assertTrue(await self.read())
        self.assertEqual(
            (OrderState.CANCELED, [Decimal(50), Decimal("0.001")]),
            (order.current_state, [fill.fill_quote_amount for fill in self.fills_of(order)]))

    async def test_the_fees_of_two_fills_add_up_to_the_fee_that_was_charged(self):
        order = await self.new_order()
        for amount, price, fee in (("0.25", "100", "0.12"), ("0.75", "96", "0.34")):
            self.fill(order, amount, price, fee=fee)
            self.assertTrue(await self.read())
        self.assertEqual(0.46, self.row(order)["fee_charged"])
        self.assertEqual(
            [[TokenAmount("USD", Decimal("0.12"))], [TokenAmount("USD", Decimal("0.34"))]],
            [fill.fee.flat_fees for fill in self.fills_of(order)])
        with self.sql.get_new_session() as session:
            rows = session.query(TradeFill).filter(TradeFill.order_id == order.client_order_id).all()
            self.assertEqual([REPORTED] * 2, [row.source_channel for row in rows])

    async def test_a_fee_that_is_not_named_is_an_estimate_and_is_called_one(self):
        for fee in ("no such field", None, "FAKE", True):
            with self.subTest(fee):
                order = await self.new_order()
                self.fill(order, "0.5", "100")
                row = self.row(order)
                self.assertNotIn("fee_charged", row)
                self.show_next(row if fee == "no such field" else {**row, "fee_charged": fee})
                with self.assertLogs(self.connector.logger(), level="INFO") as logs:
                    self.assertTrue(await self.read())
                self.assertIn("booked with an estimate", "\n".join(logs.output))
                (fill,) = self.fills_of(order)
                self.assertEqual([TokenAmount("USD", Decimal("0.475"))], fill.fee.flat_fees)  # 0.95 percent of 50 USD
                self.assertEqual(ESTIMATED, fill.source_channel)
                # The next fill has a named total, and makes up for what the estimate lacked.
                self.fill(order, "0.5", "100")
                self.show_next(self.row(order, fee_charged=1.0))
                self.assertTrue(await self.read())
                fill = self.fills_of(order)[1]
                self.assertEqual(([TokenAmount("USD", Decimal("0.525"))], REPORTED), (fill.fee.flat_fees, fill.source_channel))
                await self.connector._update_balances()  # this ends the hold

    async def test_a_percentage_that_the_owner_has_set_changes_no_estimate(self):
        """The settings write it over the default for good, and here somebody has asked them before the connector is made."""
        override = {"robinhood_taker_percent_fee": SimpleNamespace(value=Decimal("0.2"))}
        with patch.dict(fee_overrides_config_map, override):
            schema = TradeFeeSchemaLoader.configured_schema_for_exchange("robinhood")
            self.assertEqual(
                (Decimal("0.002"), Decimal("0.0095")),
                (schema.taker_percent_fee_decimal, CONSTANTS.DEFAULT_FEES.taker_percent_fee_decimal))
            self.restore()
            await self.prepare()
            order = await self.new_order()
            self.fill(order, "0.5", "100")
            self.assertTrue(await self.read())
            (fill,) = self.fills_of(order)
            self.assertEqual(([TokenAmount("USD", Decimal("0.475"))], ESTIMATED), (fill.fee.flat_fees, fill.source_channel))

    async def test_as_long_as_the_settings_do_not_know_the_exchange_a_fill_waits_for_its_fee(self):
        """That is so until the last phase of the connector. Nothing gives an estimate then, and no fee is taken for zero."""
        with patch.dict(AllConnectorSettings.get_connector_settings()):
            del AllConnectorSettings.get_connector_settings()["robinhood"]
            self.restore()
            await self.prepare()
            order = await self.new_order()
            self.fill(order, "0.5", "100", fee="0.4")
            self.show_next(self.row(order, fee_charged=None))
            with self.assertLogs(self.connector.logger(), level="ERROR") as logs:
                self.assertFalse(await self.read())
            self.assertIn("The fee of a new fill is not known", "\n".join(logs.output))
            self.assertEqual(({}, OrderState.OPEN), (order.order_fills, order.current_state))
            self.assertTrue(await self.read())
            (fill,) = self.fills_of(order)
            self.assertEqual(([TokenAmount("USD", Decimal("0.4"))], REPORTED), (fill.fee.flat_fees, fill.source_channel))

    async def test_a_number_with_more_digits_than_the_base_class_takes_is_rounded(self):
        """Robinhood keeps numbers as doubles, and a small one can have 20 decimal places. The report counts all the same."""
        noisy_fee = math.nextafter(0.00046327160495, 1)
        self.assertGreater(-Decimal(repr(noisy_fee)).as_tuple().exponent, 18)
        for price, amount, changes in (
            ("97123.456789012345678", "0.12345678", {}),  # the product has 23 decimal places
            ("0.000012345678901234568", "0.5", {"executions": []}),  # and this average price has 21
        ):
            with self.subTest(price):
                order = await self.new_order()
                self.fill(order, amount, price, fee="0.1")
                self.show_next(self.row(order, state="canceled", fee_charged=noisy_fee, **changes))
                self.assertTrue(await self.read())
                (fill,) = self.fills_of(order)
                with localcontext(prec=60):
                    self.assertLess(abs(fill.fill_quote_amount - Decimal(price) * Decimal(amount)), Decimal("1E-17"))
                self.assertEqual([TokenAmount("USD", round(Decimal(repr(noisy_fee)), 18))], fill.fee.flat_fees)
                self.assertEqual(OrderState.CANCELED, order.current_state)

    async def test_the_average_price_is_rounded_only_after_it_was_multiplied(self):
        """A price with 21 decimal places, and so much of the coin that the value would show each digit that is cut off."""
        self.dialect.pair_changes["BTC-USD"] = {
            "asset_increment": "1", "quote_increment": "0.0000001", "max_order_size": "1000000", "min_order_amount": "0"}
        await self.connector._update_trading_rules()
        order = await self.new_order(amount="1000000", price="0.000013")
        self.fill(order, "1000000", "0.000012345678901234568", fee="0.1")
        self.show_next(self.row(order, executions=[], average_price="0.000012345678901234568"))
        self.assertTrue(await self.read())
        (fill,) = self.fills_of(order)
        self.assertEqual((Decimal("12.345678901234568"), OrderState.FILLED), (fill.fill_quote_amount, order.current_state))

    async def test_a_fill_below_a_millionth_is_whole_in_the_saved_order_but_not_in_the_row_of_its_trade(self):
        """
        The shared recorder keeps six decimal places of the price and the amount of a trade, for every exchange, and cuts off the
        rest. The connector goes on from the saved order, which has each digit. If the recorder keeps more one day, the row here
        has to say more too.
        """
        self.dialect.pair_changes["BTC-USD"] = {"asset_increment": "0.00000001", "min_order_amount": "0"}
        await self.connector._update_trading_rules()
        order = await self.new_order(amount="0.00000024")
        self.fill(order, "0.00000012", "99.12345678", fee="0.0000001")
        self.assertTrue(await self.read())
        with self.sql.get_new_session() as session:
            (row,) = session.query(TradeFill).filter(TradeFill.order_id == order.client_order_id).all()
            self.assertEqual((Decimal(0), Decimal("99.123456")), (row.amount, row.price))
        self.restore()
        await self.prepare()
        self.assertTrue(await self.read())
        self.assertEqual([], self.event_names)  # nothing is booked once more because of the row
        restored = self.connector.in_flight_orders[order.client_order_id]
        (fill,) = self.fills_of(restored)
        self.assertEqual(
            (Decimal("0.00000012"), Decimal("0.00000012"), Decimal("99.12345678")),
            (restored.executed_amount_base, fill.fill_base_amount, fill.fill_price))

    async def test_an_amount_keeps_each_digit_as_a_text_and_as_a_number(self):
        """The stand-in writes floats, so the long number is put into the text that it sends."""
        exact = "0.123456789012345678"
        self.assertNotEqual(exact, repr(float(exact)))
        self.patch(polled_stand_in, "json", SimpleNamespace(
            dumps=lambda answer: json.dumps(answer).replace('"FAKE-EXACT"', exact), loads=json.loads))
        for writes_texts, changes in (
            (True, {}), (False, {"filled_asset_quantity": "FAKE-EXACT", "fee_charged": "FAKE-EXACT"}),
        ):
            with self.subTest(writes_texts=writes_texts):
                self.dialect.writes_texts = writes_texts
                order = await self.new_order()
                self.fill(order, exact, "100", fee=exact)
                self.show_next(self.row(order, state="canceled", **changes))
                self.assertTrue(await self.read())
                (fill,) = self.fills_of(order)
                self.assertEqual(
                    (Decimal(exact), Decimal(exact) * 100, [TokenAmount("USD", Decimal(exact))]),
                    (fill.fill_base_amount, fill.fill_quote_amount, fill.fee.flat_fees))

    async def test_a_filled_amount_that_a_double_has_rounded_up_is_not_booked_with_the_value_of_less(self):
        """
        The executions have a sum with 18 digits, and the filled amount is the double next to it, a little more. So they do not
        reach it, and the average price says the value. If it was rounded down, they count: see the test about the last digit.
        """
        order = await self.new_order()
        self.fill(order, "0.123456789012345678", "100", fee="0.1")
        self.show_next(self.row(order, average_price=None))
        self.assertFalse(await self.read())
        self.assertEqual(({}, OrderState.OPEN), (order.order_fills, order.current_state))
        self.assertTrue(await self.read())
        (fill,) = self.fills_of(order)
        self.assertEqual(
            (Decimal("0.12345678901234568"), Decimal("12.345678901234568")), (fill.fill_base_amount, fill.fill_quote_amount))

    async def test_a_fill_has_the_time_of_its_report_if_that_can_be_read(self):
        moment = datetime(2026, 1, 2, 3, 4, 5, 500000, tzinfo=timezone.utc).timestamp()
        for updated_at, expected in (
            ("2026-01-02T03:04:05.5Z", moment), ("2026-01-02T04:04:05.500000+01:00", moment),
            ("2026-01-02T03:04:05", None), ("yesterday", None), (None, None), (5, None),
        ):
            with self.subTest(updated_at):
                order = await self.new_order(amount="0.1")
                self.fill(order, "0.1", "100", fee="0.09")
                self.show_next(self.row(order, updated_at=updated_at))
                self.assertTrue(await self.read())
                (fill,) = self.fills_of(order)
                if expected is None:
                    self.assertAlmostEqual(time.time(), fill.fill_timestamp, delta=60)
                else:
                    self.assertEqual(expected, fill.fill_timestamp)

    async def test_a_sell_order_too(self):
        order = await self.new_order(TradeType.SELL, amount="1", price="100")
        self.fill(order, "1", "101", fee="0.96")
        self.assertTrue(await self.read())
        (fill,) = self.fills_of(order)
        self.assertEqual((Decimal(101), [TokenAmount("USD", Decimal("0.96"))]), (fill.fill_price, fill.fee.flat_fees))
        self.assertEqual(["SellOrderCreatedEvent", self.FILL, "SellOrderCompletedEvent"], self.event_names)
