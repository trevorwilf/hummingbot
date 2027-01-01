"""The limit is for the whole crypto account. All requests go to the signed Webull stand-in."""

import asyncio
from datetime import datetime, timedelta
from decimal import Decimal
from test.hummingbot.connector.exchange.webull.test_webull_orders import PLACE, WebullOrdersTestCase
from test.hummingbot.connector.exchange.webull.test_webull_rules_and_balances import ORDER, WebullConnectorTestCase
from test.hummingbot.connector.exchange.webull.webull_dialect import WebullDialect
from types import SimpleNamespace
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from hummingbot.connector.exchange.webull import webull_constants as CONSTANTS, webull_exchange
from hummingbot.connector.markets_recorder import MarketsRecorder
from hummingbot.connector.utilities.polled_exchange.polled_errors import PolledAnswerIncompleteError
from hummingbot.core.data_type.common import TradeType
from hummingbot.core.data_type.in_flight_order import OrderState
from hummingbot.model import HummingbotBase

HISTORY = WebullDialect.PAST_ORDERS_PATH
SINCE = "2025-06-01T12:00:00-06:00"
LIMIT = {"webull_spending_limit_usd": Decimal(10), "webull_spending_limit_since": SINCE}


class TestSpendingBalances(WebullConnectorTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.add_to_the_settings()
        self.stand_in.set_balance("USD", 0, 0)
        self.dialect.buying_power = Decimal("9876.54")
        self.connector = self.new_connector(**LIMIT)

    def check_usd(self, expected, available=None):
        self.assertEqual(Decimal(expected), self.connector.get_balance("USD"))
        self.assertEqual(Decimal(expected if available is None else available), self.connector.get_available_balance("USD"))

    def manual(self, name, side="BUY", price="2", fee=None):
        self.dialect.manual_orders.add(name)
        order = self.stand_in.place_order(name, self.OTHER_PAIR, side, "LIMIT", price, "1")
        self.stand_in.fill(name, "1", price, fee=fee)
        return order

    async def test_zero_limit_uses_cash_only_and_logs_the_comparison_once(self):
        for cash, free, power, available, answer in (
            (0, 0, "0", 0, "no"), (0, 0, "9876.54", 0, "yes"), (428, 385, "324.25", "324.25", "no")
        ):
            self.stand_in.set_balance("USD", cash, free)
            self.dialect.buying_power = Decimal(power)
            self.connector = self.new_connector(webull_spending_limit_usd=0)
            with self.assertLogs(self.connector.logger(), level="INFO") as logs:
                for _ in range(2):
                    await self.connector._update_balances()
            self.assertEqual(Decimal(cash), self.connector.get_balance("USD"))
            self.assertEqual(Decimal(available), self.connector.get_available_balance("USD"))
            [line] = logs.output
            self.assertIn("buying power greater than cash? " + answer, line)
            for value in [str(cash), power, *self.stand_in.secrets()]:
                if value:
                    self.assertNotIn(value, line)
        self.assertEqual(0, self.number_of_requests(HISTORY))

    async def test_positive_limit_caps_cash_less_frozen_or_buying_power_whichever_is_higher(self):
        for cash, free, power, expected in (
            (0, 0, "9876.54", 10), (0, 0, "4.25", "4.25"), (9, 7, "5", 7), (12, 11, "11", 10),
            (9, 7, "0", 7), (9, 0, "0", 0), (0, 0, "-1", 0), (-6, -6, "0", 0), (0, 0, "0", 10),
        ):
            self.stand_in.set_balance("USD", cash, free)
            self.dialect.buying_power = Decimal(power)
            await self.connector._update_balances()
            self.check_usd(expected)
        [request] = self.stand_in.requests_for(HISTORY)
        self.assertTrue(self.dialect.is_signed(request))
        self.assertEqual("GET", request.method)
        self.assertEqual(self.dialect.account_id, request.parameters["account_id"])
        self.assertLessEqual(request.parameters["start_date"], "2025-06-01")

    async def test_two_zeroes_without_frozen_amount_need_the_whole_crypto_history(self):
        self.dialect.order_page_size = 1
        self.manual("one", fee="0.05")
        self.manual("two", price="3", fee="0.10")
        self.stand_in.truncate_next_list(HISTORY)
        self.patch(CONSTANTS, "WEBULL_HISTORY_RETRY_INTERVAL", 0)
        for expected in (0, "4.85"):
            self.stand_in.change_next_answer(WebullDialect.BALANCES_PATH, account_currency_assets=[
                {"currency": "USD", "cash_balance": "0.00", "buying_power": 0}])
            await self.connector._update_balances()
            self.check_usd(expected)
        self.assertEqual(3, self.number_of_requests(HISTORY))
        self.assertEqual(
            {WebullDialect.ACCOUNTS_PATH, WebullDialect.BALANCES_PATH, WebullDialect.POSITIONS_PATH, HISTORY},
            {request.path for request in self.stand_in.requests})
        for request in self.stand_in.requests:
            if request.path != WebullDialect.ACCOUNTS_PATH:
                self.assertEqual(self.dialect.account_id, request.parameters["account_id"])

    async def test_first_history_read_does_not_hold_up_the_running_status_loop_or_show_unchecked_usd(self):
        self.manual("purchase", fee="0.1")
        waiting, release = self.hold_back(HISTORY)
        await self.connector.start_network()
        try:
            await asyncio.wait_for(self.one_status_pass(), 5)
            await asyncio.wait_for(waiting.wait(), 5)
            self.check_usd(0)
            await asyncio.wait_for(self.one_status_pass(), 5)
            self.assertEqual(1, self.number_of_requests(HISTORY))
            self.check_usd(0)
            self.assertTrue(self.connector.is_balance_settling)
            self.assertFalse(self.connector.status_dict["account_balance"])
            self.assertFalse(self.connector.ready)
        finally:
            release.set()
        await self.until(lambda: self.connector.get_balance("USD") == Decimal("7.9"))
        self.check_usd("7.9")
        await self.until(lambda: self.connector.ready)
        self.assertFalse(self.connector.is_balance_settling)

    async def test_failed_history_stays_unsettled_across_polls_and_retries_early(self):
        await self.start_until_ready()
        self.check_usd(10)
        self.assertFalse(self.connector.is_balance_settling)
        self.stand_in.refuse_next(HISTORY, 503, "MADE_UP_UNAVAILABLE")
        with patch.object(CONSTANTS, "WEBULL_HISTORY_POLL_INTERVAL", 0):
            await self.one_status_pass()
            await self.until(lambda: self.connector.get_available_balance("USD") == 0)
        self.check_usd(10, 0)
        self.assertTrue(self.connector.is_balance_settling)
        self.assertTrue(self.connector.ready)
        await self.one_status_pass()
        self.assertEqual(2, self.number_of_requests(HISTORY))
        self.check_usd(10, 0)
        self.assertTrue(self.connector.is_balance_settling)
        self.assertTrue(self.connector.ready)
        self.manual("purchase", fee="0.1")
        with patch.object(CONSTANTS, "WEBULL_HISTORY_RETRY_INTERVAL", 0):
            await self.one_status_pass()
            await self.until(lambda: self.connector.get_balance("USD") == Decimal("7.9"))
        self.assertEqual(3, self.number_of_requests(HISTORY))
        self.check_usd("7.9")
        self.assertTrue(self.connector.ready)
        self.assertFalse(self.connector.is_balance_settling)

    async def test_reconnect_requires_fresh_history_for_spending_but_stays_ready_after_a_failure(self):
        self.manual("purchase", fee="0.1")
        await self.start_until_ready()
        self.check_usd("7.9")
        self.stand_in.refuse_next(HISTORY, 503, "MADE_UP_UNAVAILABLE")
        await self.connector.start_network()
        self.check_usd("7.9", 0)
        await self.one_status_pass()
        await self.until(lambda: self.number_of_requests(HISTORY) == 2 and self.connector._history_task.done())
        await self.until(lambda: self.connector.ready)
        self.check_usd("7.9", 0)
        self.assertTrue(self.connector.is_balance_settling)
        self.assertTrue(self.connector.status_dict["account_balance"])
        self.assertTrue(self.connector.ready)
        self.manual("second", fee="0.1")
        with patch.object(CONSTANTS, "WEBULL_HISTORY_RETRY_INTERVAL", 0):
            await self.one_status_pass()
            await self.until(lambda: self.connector.get_available_balance("USD") == Decimal("5.8"))
        self.check_usd("5.8")
        self.assertTrue(self.connector.ready)
        self.assertFalse(self.connector.is_balance_settling)

    async def test_stop_during_a_single_balance_read_reports_a_connection_error(self):
        waiting, release = self.hold_back(HISTORY)
        balances = asyncio.create_task(self.connector._update_balances())
        try:
            await asyncio.wait_for(waiting.wait(), 5)
            await self.connector.stop_network()
            with self.assertRaises(ConnectionError):
                await asyncio.wait_for(balances, 5)
            self.assertFalse(balances.cancelled())
            self.check_usd(0)
        finally:
            release.set()

    async def test_missing_usd_keeps_the_last_total_unavailable_until_a_full_balance_arrives(self):
        self.manual("purchase", fee="0.1")
        await self.connector._update_balances()
        self.check_usd("7.9")
        currency = self.dialect.currency(0, 0, 10)
        del currency["buying_power"]
        self.stand_in.change_next_answer(WebullDialect.BALANCES_PATH, account_currency_assets=[currency])
        with self.assertRaises(PolledAnswerIncompleteError):
            await self.connector._update_balances()
        self.check_usd("7.9", 0)
        self.assertTrue(self.connector.is_balance_settling)
        self.dialect.buying_power = Decimal("4.25")
        await self.connector._update_balances()
        self.check_usd("4.25")

    async def test_cancelling_the_balance_caller_leaves_the_shared_history_read_running(self):
        waiting, release = self.hold_back(HISTORY)
        balances = asyncio.create_task(self.connector._update_balances())
        try:
            await asyncio.wait_for(waiting.wait(), 5)
            balances.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await balances
        finally:
            release.set()
        await self.until(lambda: self.connector.get_balance("USD") == 10)
        self.assertEqual(1, self.number_of_requests(HISTORY))

    async def test_placement_date_filter_includes_a_resting_gtc_order_filled_at_the_cutoff(self):
        self.dialect.history_by_placement = True
        cutoff = datetime.fromisoformat(SINCE)
        resting = self.manual("resting", price="4", fee="0.10")
        resting.created_at = (cutoff - timedelta(days=60)).timestamp()
        resting.updated_at = cutoff.timestamp()
        old = self.manual("already-filled", price="99")
        old.created_at = resting.created_at
        old.updated_at = cutoff.timestamp() - 1
        await self.connector._update_balances()
        self.check_usd("5.90")
        [request] = self.stand_in.requests_for(HISTORY)
        self.assertEqual("2025-04-01", request.parameters["start_date"])

    async def test_an_earlier_or_simultaneous_manual_sale_cannot_pay_for_a_new_buy(self):
        self.dialect.order_page_size = 1
        cutoff = datetime.fromisoformat(SINCE).timestamp()
        # The page with the purchase arrives first, even when the sale filled earlier.
        self.manual("purchase", price="5", fee="0.10").updated_at = cutoff + 2
        sale = self.manual("sale", side="SELL", price="50", fee="0.50")
        for seconds, expected in ((1, "4.90"), (2, "4.90"), (3, "10")):
            with self.subTest(sale_after_start=seconds):
                sale.updated_at = cutoff + seconds
                self.connector = self.new_connector(**LIMIT)
                await self.connector._update_balances()
                self.check_usd(expected)

    async def test_history_alone_can_only_restore_purchases_before_the_sale_was_placed(self):
        start = datetime.fromisoformat(SINCE).timestamp()
        first = self.manual("first", price="5", fee="0")
        first.created_at = first.updated_at = start + 1
        sale = self.manual("sale", side="SELL", price="8", fee="0")
        sale.created_at, sale.updated_at = start + 2, start + 4
        later = self.manual("later", price="4", fee="0")
        later.created_at = later.updated_at = start + 3
        # A fresh connector sees only the cumulative sale. Most of it could have filled before 'later'.
        await self.connector._update_balances()
        self.check_usd("6")
        self.connector = self.new_connector(**LIMIT)
        self.stand_in.change_next_answer(HISTORY, data=[
            self.dialect.order_detail(first), self.dialect.order_detail(sale, place_time_at=None),
            self.dialect.order_detail(later)])
        await self.connector._update_balances()
        self.check_usd("1")

    async def test_only_a_priced_full_fill_can_use_total_quantity_in_history(self):
        order = self.manual("by-hand", price="3", fee="0.05")
        for change in ({"status": "CANCELLED"}, {"status": "PARTIAL_FILLED"}, {"total_quantity": None},
                       {"total_quantity": "0"}, {"filled_price": None}, {"filled_price": "0"}, {}):
            with self.subTest(change=change):
                group = self.dialect.order_detail(order, **change)
                del group["orders"][0]["filled_quantity"]
                self.stand_in.change_next_answer(HISTORY, data=[group])
                self.connector = self.new_connector(**LIMIT)
                await self.connector._update_balances()
                self.check_usd(0 if change else "6.95")
                self.assertEqual(not change, self.connector.status_dict["account_balance"])

    async def test_all_pages_manual_trades_and_the_exact_inclusive_cutoff(self):
        self.dialect.order_page_size = 1
        cutoff = datetime.fromisoformat(SINCE).timestamp()
        self.manual("earlier", price="99").updated_at = cutoff - 1
        self.manual("at-start", price="3", fee="0.07").updated_at = cutoff
        self.manual("later")  # 2 plus the estimated 1 percent
        await self.connector._update_balances()
        self.check_usd("4.91")
        pages = self.stand_in.requests_for(HISTORY)
        self.assertEqual([None, self.dialect.page_key(1), self.dialect.page_key(2)],
                         [page.parameters.get("pagination_key") for page in pages])
        self.assertTrue(all(self.dialect.is_signed(page) for page in pages))
        self.assertEqual([], list(self.connector.in_flight_orders))
        self.manual("sale", side="SELL", price="4")
        with patch.object(CONSTANTS, "WEBULL_HISTORY_POLL_INTERVAL", 0):
            await self.connector._update_balances()
        self.check_usd("8.87")

    async def test_recent_cancellations_on_ten_pages_do_not_hide_the_last_purchase(self):
        self.dialect.order_page_size = 1
        self.dialect.history_by_placement = True
        start = datetime.fromisoformat(SINCE)
        for index in range(10):
            name = f"cancelled-{index}"
            order = self.stand_in.place_order(name, self.PAIR, "BUY", "LIMIT", "100", "1")
            self.stand_in.end_order(name, self.dialect.CANCELED)
            order.created_at = order.updated_at = (start - timedelta(days=index + 1)).timestamp()
        self.manual("last", price="4", fee="0.10")
        await self.connector._update_balances()
        self.check_usd("5.90")
        pages = self.stand_in.requests_for(HISTORY)
        self.assertEqual(11, len(pages))
        self.assertEqual(self.dialect.page_key(10), pages[-1].parameters["pagination_key"])
        self.assertTrue(all(page.parameters["start_date"] == "2025-04-01" for page in pages))

    async def test_a_stalled_page_blocks_spending_before_the_whole_list_timeout(self):
        await self.start_until_ready()
        waiting, release = self.hold_back(HISTORY)
        try:
            with (
                patch.object(CONSTANTS, "WEBULL_HISTORY_PAGE_TIMEOUT", 0.5),
                patch.object(CONSTANTS, "WEBULL_HISTORY_POLL_INTERVAL", 0),
                self.assertLogs(self.connector.logger(), level="WARNING") as logs,
            ):
                await self.one_status_pass()
                await asyncio.wait_for(waiting.wait(), 5)
                await self.until(lambda: self.connector.get_available_balance("USD") == 0, seconds=5)
            self.assertIn("timed out", logs.output[0])
            self.assertTrue(self.connector.ready)
            self.assertTrue(self.connector.is_balance_settling)
            self.check_usd(10, 0)
        finally:
            release.set()

    async def test_never_accept_part_of_a_list_or_a_page_beyond_the_budget(self):
        self.dialect.order_page_size = 1
        self.manual("one")
        self.manual("two")
        last_total = 0
        with patch.object(CONSTANTS, "WEBULL_HISTORY_POLL_INTERVAL", 0):
            for reason in ("empty", "more pages", "pagination_key"):
                with self.subTest(reason=reason):
                    if reason == "empty":
                        self.stand_in.truncate_next_list(HISTORY)
                    elif reason == "pagination_key":
                        self.stand_in.change_next_answer(HISTORY, pagination_key=None)
                    reads = self.number_of_requests(HISTORY)
                    maximum = 1 if reason == "more pages" else 2
                    with patch.object(CONSTANTS, "WEBULL_HISTORY_MAX_PAGES", maximum), self.assertLogs(
                            self.connector.logger(), level="WARNING") as logs:
                        await self.connector._update_balances()
                    self.assertEqual(reads + 1, self.number_of_requests(HISTORY))
                    self.check_usd(last_total, 0)
                    [warning] = logs.output
                    self.assertIn(reason, warning)
                    await self.connector._update_balances()
                    self.check_usd("5.96")
                    last_total = "5.96"

    async def test_no_ambiguous_fill_releases_money_and_only_a_missing_fee_is_estimated(self):
        order = self.manual("by-hand")
        self.patch(CONSTANTS, "WEBULL_HISTORY_POLL_INTERVAL", 0)
        last_total = 0
        for field, value in (
            ("side", self.dialect.app_secret), ("filled_quantity", None), ("filled_quantity", "0"),
            ("filled_price", "NaN"), ("filled_price", "-1"), ("filled_time_at", "yesterday"), ("order_id", ""),
        ):
            with self.subTest(field=field, value_type=type(value)):
                row = self.dialect.order_detail(order, **{field: value})
                self.stand_in.change_next_answer(HISTORY, data=[row])
                with self.assertLogs(self.connector.logger(), level="WARNING") as logs:
                    await self.connector._update_balances()
                [warning] = logs.output
                self.assertIn("history", warning)
                for secret in [*self.stand_in.secrets(), "9876.54", "account_id="]:
                    if secret:
                        self.assertNotIn(secret, warning)
                self.check_usd(last_total, 0)
                await self.connector._update_balances()
                self.check_usd("7.98")
                last_total = "7.98"
        self.stand_in.truncate_next_list(HISTORY)  # the only page has lost a previously known fill
        with self.assertLogs(self.connector.logger(), level="WARNING") as logs:
            await self.connector._update_balances()
        self.assertIn("missing", logs.output[0])
        self.check_usd("7.98", 0)


class SpendingOrdersTestCase(WebullOrdersTestCase):
    def new_connector(self, **kwargs):
        return super().new_connector(**LIMIT, **kwargs)

    async def check_after_balance(self, total, available=None):
        await self.connector._update_balances()
        self.assertEqual(Decimal(total), self.connector.get_balance("USD"))
        self.assertEqual(Decimal(total if available is None else available), self.connector.get_available_balance("USD"))

    async def fill(self, amount, price="100", fee="0", side=TradeType.BUY, when=None):
        order = await self.place(side, amount, price)
        self.assertEqual(OrderState.OPEN, order.current_state)
        self.stand_in.fill(order.client_order_id, amount, price, fee)
        if when is not None:
            filled = self.stand_in.orders[order.client_order_id]
            filled.created_at, filled.updated_at = when - 1, when
        self.assertTrue(await self.read())
        self.assertEqual(OrderState.FILLED, order.current_state)
        return order

    async def restart_with_empty_database(self):
        await self.connector.stop_network()
        # No recorder rows, orders or fills from the first bot. Only Webull's account history survives.
        engine = create_engine("sqlite:///:memory:")
        self.addCleanup(engine.dispose)
        HummingbotBase.metadata.create_all(engine)
        self.sql = SimpleNamespace(get_new_session=lambda: Session(bind=engine))
        self.CONFIG_FILE = "another-bot.yml"
        await self.start_anew()
        self.assertEqual({}, self.connector.tracking_states)


class TestSpendingOrders(SpendingOrdersTestCase):
    async def start_anew(self):
        self.stand_in.set_balance("USD", 0, 0)
        self.dialect.buying_power = Decimal("9876.54")
        await super().start_anew()

    async def test_spent_in_steps_then_another_bot_with_an_empty_database(self):
        await self.fill("0.04", fee="0.05")
        await self.check_after_balance("5.95")
        self.assertEqual(2, self.number_of_requests(HISTORY))
        await self.restart_with_empty_database()
        await self.check_after_balance("5.95")
        await self.refused_locally(amount="0.059")  # 5.90 fits only without the fee
        await self.fill("0.058", fee="0.15")
        await self.check_after_balance("0")
        await self.refused_locally(amount="0.02")
        self.assertEqual(2, len(self.sent_orders()))
        self.assertEqual(4, self.number_of_requests(HISTORY))

    async def test_sale_proceeds_less_fees_restore_only_the_limit(self):
        start = datetime.fromisoformat(SINCE).timestamp()
        await self.fill("0.05", fee="0.1", when=start + 2)
        await self.check_after_balance("4.9")
        await self.fill("0.05", "80", "0.05", TradeType.SELL, when=start + 4)
        await self.check_after_balance("8.85")
        await self.fill("0.05", fee="0.1", when=start + 6)
        await self.check_after_balance("3.75")
        await self.fill("0.05", "140", "0.07", TradeType.SELL, when=start + 8)
        await self.check_after_balance(10)
        self.assertEqual(4, len(self.sent_orders()))
        await self.fill("0.05", fee="0.1", when=start + 10)
        await self.check_after_balance("4.90")
        await self.refused_locally(amount="0.05")
        self.assertEqual(5, len(self.sent_orders()))

    async def test_buy_between_two_parts_of_a_sale_keeps_only_the_later_proceeds(self):
        start = datetime.fromisoformat(SINCE).timestamp()
        await self.fill("0.05", when=start + 2)
        await self.check_after_balance(5)
        sale = await self.place(TradeType.SELL, "0.08")
        key = sale.client_order_id
        self.dialect.missing_from_history.add(key)
        self.stand_in.fill(key, "0.07", "100", fee="0.02")
        self.stand_in.orders[key].created_at = start + 3
        self.stand_in.orders[key].updated_at = start + 4
        self.assertTrue(await self.read())
        await self.check_after_balance(10)
        await self.fill("0.05", when=start + 6)
        await self.check_after_balance(5)
        # After the purchase is known, a lookup still shows just the first part of the sale.
        self.assertTrue(await self.read())
        self.assertEqual(Decimal("0.07"), sale.executed_amount_base)
        self.stand_in.fill(key, "0.01", "100", fee="0.01")
        self.stand_in.orders[key].updated_at = start + 7
        self.assertTrue(await self.read())
        self.assertEqual(2, len(sale.order_fills))
        await self.check_after_balance("5.99")
        # When the cumulative total arrives it must neither erase the two times nor add the sale again.
        self.dialect.missing_from_history.clear()
        with patch.object(CONSTANTS, "WEBULL_HISTORY_POLL_INTERVAL", 0):
            await self.check_after_balance("5.99")
            self.stand_in.orders[key].fee = Decimal("0.05")
            await self.check_after_balance("5.97")
        await self.refused_locally(amount="0.06")
        self.assertEqual(3, len(self.sent_orders()))

    def fill_sale_around_a_manual_purchase(self, key):
        # One order update will report all 50 USD at the last execution time.
        start = datetime.fromisoformat(SINCE).timestamp()
        sale = self.stand_in.orders[key]
        sale.created_at = start + 1
        self.stand_in.fill(key, "0.49", "100", fee="0")
        sale.updated_at = start + 2
        self.dialect.manual_orders.add("manual")
        buy = self.stand_in.place_order("manual", self.OTHER_PAIR, "BUY", "LIMIT", "10", "1")
        self.stand_in.fill("manual", "1", "10", fee="0")
        buy.created_at = buy.updated_at = start + 3
        self.stand_in.fill(key, "0.01", "100", fee="0")
        sale.updated_at = start + 4

    async def test_combined_sale_executions_cannot_restore_a_buy_between_them_while_history_lags(self):
        sale = await self.place(TradeType.SELL, "0.51")
        key = sale.client_order_id
        self.dialect.missing_from_history.add(key)
        self.fill_sale_around_a_manual_purchase(key)
        with patch.object(CONSTANTS, "WEBULL_HISTORY_POLL_INTERVAL", 0):
            await self.check_after_balance(0)
        self.assertTrue(await self.read())
        self.assertEqual([(Decimal("0.50"), Decimal("100"))], self.fills_of(sale))
        await self.check_after_balance(0)
        await self.refused_locally(amount="0.02")
        # The saved trade has only its last execution time. Restoring it cannot release money either.
        await self.connector.stop_network()
        await self.start_anew()
        restored = self.connector.in_flight_orders[key]
        self.assertEqual(self.fills_of(sale), self.fills_of(restored))
        await self.check_after_balance(0)
        self.assertTrue(await self.read())
        await self.refused_locally(amount="0.02")
        self.dialect.missing_from_history.clear()
        with patch.object(CONSTANTS, "WEBULL_HISTORY_POLL_INTERVAL", 0):
            await self.check_after_balance(0)
        self.assertEqual(1, len(self.sent_orders()))

    async def test_combined_sale_after_restart_cannot_move_history_proceeds_past_a_purchase(self):
        sale = await self.place(TradeType.SELL, "0.50")
        key = sale.client_order_id
        await self.connector.stop_network()
        self.fill_sale_around_a_manual_purchase(key)
        await self.start_anew()
        restored = self.connector.in_flight_orders[key]
        await self.check_after_balance(0)
        self.assertTrue(await self.read())
        self.assertEqual(OrderState.FILLED, restored.current_state)
        self.assertEqual(1, len(restored.order_fills))
        await self.check_after_balance(0)
        await self.refused_locally(amount="0.02")
        self.assertEqual(1, len(self.sent_orders()))

    async def test_a_lookup_behind_known_history_cannot_date_a_sale_after_the_purchase(self):
        sale = await self.place(TradeType.SELL, "0.50")
        key = sale.client_order_id
        self.stand_in.orders[key].created_at = datetime.fromisoformat(SINCE).timestamp() + 1
        unfilled = self.row_of(sale)
        self.fill_sale_around_a_manual_purchase(key)
        with patch.object(CONSTANTS, "WEBULL_HISTORY_POLL_INTERVAL", 0):
            await self.check_after_balance(0)
        # An old detail answer cannot prove that the proceeds in history are yet to come.
        self.stand_in.change_next_answer(ORDER, orders=[unfilled])
        self.assertTrue(await self.read())
        self.assertEqual(OrderState.OPEN, sale.current_state)
        self.assertFalse(sale.order_fills)
        self.assertTrue(await self.read())
        self.assertEqual(OrderState.FILLED, sale.current_state)
        await self.check_after_balance(0)
        await self.refused_locally(amount="0.02")
        self.assertEqual(1, len(self.sent_orders()))

    async def test_sale_between_parts_of_a_buy_when_history_sees_the_rest_first(self):
        start = datetime.fromisoformat(SINCE).timestamp()
        order = await self.place(amount="0.08")
        key = order.client_order_id
        self.stand_in.fill(key, "0.03", "100", fee="0.10")
        self.stand_in.orders[key].created_at = start + 1
        self.stand_in.orders[key].updated_at = start + 2
        self.assertTrue(await self.read())
        await self.check_after_balance("6.90", "1.85")
        await self.fill("0.04", side=TradeType.SELL, when=start + 4)
        await self.check_after_balance(10, "4.95")
        self.stand_in.fill(key, "0.05", "100", fee=None)
        self.stand_in.orders[key].updated_at = start + 5
        # Keep the known fee on the first part. Only the new 5 USD needs the one percent estimate.
        with patch.object(CONSTANTS, "WEBULL_HISTORY_POLL_INTERVAL", 0):
            await self.check_after_balance("4.95", 0)
        self.assertEqual(1, len(order.order_fills))
        self.assertTrue(await self.read())
        await self.check_after_balance("4.95")
        self.assertEqual(2, len(order.order_fills))
        self.assertEqual(2, len(self.sent_orders()))

    async def test_saved_partial_sale_keeps_its_time_when_history_is_ahead_at_restart(self):
        sale = await self.place(TradeType.SELL, "0.50")
        key = sale.client_order_id
        self.stand_in.fill(key, "0.49", "100", fee="0")
        self.assertTrue(await self.read())
        await self.check_after_balance(10)
        await self.fill("0.05")
        await self.check_after_balance(5)
        await self.connector.stop_network()
        self.stand_in.fill(key, "0.01", "100", fee="0")
        await self.start_anew()
        restored = self.connector.in_flight_orders[key]
        self.assertEqual(1, len(restored.order_fills))
        # Neither source proves when the last dollar started filling while the bot was away.
        await self.check_after_balance(5)
        self.assertTrue(await self.read())
        self.assertEqual(2, len(restored.order_fills))
        await self.check_after_balance(5)
        await self.refused_locally(amount="0.05")
        await self.refused_locally(amount="0.06")
        self.assertEqual(2, len(self.sent_orders()))

    async def test_after_restart_a_confirmed_unchanged_sale_dates_only_the_next_increase(self):
        sale = await self.place(TradeType.SELL, "0.50")
        key = sale.client_order_id
        self.stand_in.fill(key, "0.49", "100", fee="0")
        self.assertTrue(await self.read())
        await self.fill("0.05")
        await self.check_after_balance(5)
        await self.connector.stop_network()
        await self.start_anew()
        restored = self.connector.in_flight_orders[key]
        self.assertTrue(await self.read())
        self.assertEqual(Decimal("0.49"), restored.executed_amount_base)
        await self.check_after_balance(5)
        self.stand_in.fill(key, "0.01", "100", fee="0")
        self.assertTrue(await self.read())
        self.assertEqual(2, len(restored.order_fills))
        await self.check_after_balance(6)
        await self.refused_locally(amount="0.06")
        self.assertEqual(2, len(self.sent_orders()))

    async def test_local_fill_covers_history_lag_then_counts_once_even_after_restart(self):
        order = await self.place(amount="0.06")
        key = order.client_order_id
        self.dialect.missing_from_history.add(key)
        await self.check_after_balance(10, "3.94")
        self.stand_in.fill(key, "0.02", "90", fee="0.04")
        self.assertTrue(await self.read())
        await self.check_after_balance("8.16", "4.12")
        self.assertEqual(1, self.number_of_requests(HISTORY))
        await self.start_anew()
        self.assertTrue(await self.read())
        await self.check_after_balance("8.16", "4.12")
        self.stand_in.fill(key, "0.04", "90", fee="0.05")
        self.assertTrue(await self.read())
        await self.check_after_balance("4.51")
        self.dialect.missing_from_history.clear()
        with patch.object(CONSTANTS, "WEBULL_HISTORY_POLL_INTERVAL", 0):
            await self.check_after_balance("4.51")
        self.assertEqual(1, len(self.sent_orders()))

    async def test_restart_after_the_recorder_saved_the_end_but_before_history_caught_up(self):
        order = await self.place(amount="0.06")
        key = order.client_order_id
        self.dialect.missing_from_history.add(key)
        self.stand_in.fill(key, "0.06", "100", fee="0.07")
        self.assertTrue(await self.read())
        self.assertEqual(OrderState.FILLED, order.current_state)
        await self.connector.stop_network()
        await self.start_anew()
        self.assertFalse(self.connector.in_flight_orders)
        await self.check_after_balance("3.93")
        await self.refused_locally(amount="0.04")
        self.dialect.missing_from_history.clear()
        with patch.object(CONSTANTS, "WEBULL_HISTORY_POLL_INTERVAL", 0):
            await self.check_after_balance("3.93")
        self.assertEqual(1, len(self.sent_orders()))

    async def test_a_lagging_partial_total_never_replaces_the_larger_local_fill(self):
        order = await self.place(amount="0.07")
        key = order.client_order_id
        self.stand_in.fill(key, "0.02", "100", fee="0.01")
        self.assertTrue(await self.read())
        partial = self.dialect.order_detail(self.stand_in.orders[key])
        with patch.object(CONSTANTS, "WEBULL_HISTORY_POLL_INTERVAL", 0):
            await self.check_after_balance("7.99", "2.94")
        self.stand_in.fill(key, "0.03", "100", fee="0.02")
        self.stand_in.end_order(key, self.dialect.CANCELED)
        self.stand_in.change_next_answer(HISTORY, data=[partial])
        self.assertTrue(await self.read())
        await self.check_after_balance("4.97")
        self.assertEqual(OrderState.CANCELED, order.current_state)
        with patch.object(CONSTANTS, "WEBULL_HISTORY_POLL_INTERVAL", 0):
            await self.check_after_balance("4.97")
        self.assertEqual(1, len(self.sent_orders()))

    async def test_missing_history_fee_cannot_replace_a_known_fee_with_a_lower_estimate(self):
        order = await self.place(amount="0.06")
        self.stand_in.fill(order.client_order_id, "0.06", "100", fee="0.14")
        bought = self.stand_in.orders[order.client_order_id]
        without_fee = self.dialect.order_detail(bought, commission=None)
        self.stand_in.change_next_answer(HISTORY, data=[without_fee])
        self.assertTrue(await self.read())
        await self.check_after_balance("3.86")
        await self.refused_locally(amount="0.039")  # 3.939 would fit if the fee had fallen to 0.06
        self.assertEqual(1, len(self.sent_orders()))

        # A later complete list can correct the fee. Keep that total across another omission.
        corrected = self.dialect.order_detail(bought, commission={"actual_commission": "0.15"})
        with patch.object(CONSTANTS, "WEBULL_HISTORY_POLL_INTERVAL", 0):
            for group in (corrected, without_fee):
                self.stand_in.change_next_answer(HISTORY, data=[group])
                await self.check_after_balance("3.85")

    async def test_two_buys_cannot_spend_the_same_dollars_even_after_a_balance_releases_the_hold(self):
        waiting, release = self.hold_back_the_placing()
        key = self.start_order(amount="0.06")
        await asyncio.wait_for(waiting.wait(), 5)
        try:
            await self.refused_locally(amount="0.04")
            self.assertEqual([], self.sent_orders())
        finally:
            release.set()
        self.assertEqual(OrderState.OPEN, (await self.outcome_of(key)).current_state)
        await self.check_after_balance(10, "3.94")
        await self.refused_locally(amount="0.04")
        self.dialect.buying_power = Decimal("3.94")  # the exchange has already frozen the open part
        await self.check_after_balance("3.94")
        self.assertEqual(1, len(self.sent_orders()))

    async def test_a_price_move_and_a_manual_purchase_while_waiting_to_send(self):
        # A plan for 0.098 at the old offer fits. The same amount at the new price exceeds the limit with the fee.
        old_ask = self.connector._last_good_quote(self.PAIR).book.asks[0][0]
        self.assertLess(Decimal("0.098") * old_ask * Decimal("1.01"), 10)
        self.stand_in.set_quote(self.PAIR, 101, 102)
        await self.update_quotes([self.PAIR])
        new_ask = self.connector._last_good_quote(self.PAIR).book.asks[0][0]
        self.assertEqual(102, new_ask)
        await self.refused_locally(amount="0.098", price=str(new_ask))
        waiting, release = self.hold_back_the_placing()
        key = self.start_order(amount="0.068", price="102")
        await asyncio.wait_for(waiting.wait(), 5)
        try:
            self.stand_in.place_order("manual", self.OTHER_PAIR, "BUY", "LIMIT", "3", "1")
            self.stand_in.fill("manual", "1", "3", fee="0")
            with patch.object(CONSTANTS, "WEBULL_HISTORY_POLL_INTERVAL", 0):
                await self.check_after_balance("7", "0")
        finally:
            release.set()
        self.assertEqual(OrderState.FAILED, (await self.outcome_of(key)).current_state)
        self.assertEqual("OrderNotSentError", self.failure_of(key)[0])
        self.assertEqual([], self.sent_orders())

    async def test_an_unknown_buy_keeps_its_hold_without_treating_history_as_an_order_lookup(self):
        self.stand_in.refuse_next(PLACE, 503, "BUSY", is_carried_out=True)
        order = await self.place(amount="0.06")
        await self.check_after_balance(10, "3.94")
        self.assertEqual("UNKNOWN", order.exchange_order_id)
        self.stand_in.fill(order.client_order_id, "0.06", "100", fee="0.06")
        with patch.object(CONSTANTS, "WEBULL_HISTORY_POLL_INTERVAL", 0):
            await self.check_after_balance("3.94", 0)
        self.assertEqual(OrderState.OPEN, order.current_state)
        self.assertFalse(order.order_fills)
        self.assertTrue(await self.read())
        await self.check_after_balance("3.94")
        self.assertEqual(OrderState.FILLED, order.current_state)
        self.assertEqual(1, len(order.order_fills))
        self.assertEqual(1, len(self.sent_orders()))

    async def test_failing_history_closes_buys_once_and_recovers(self):
        self.patch(CONSTANTS, "WEBULL_HISTORY_POLL_INTERVAL", 0)
        with self.assertLogs(self.connector.logger(), level="WARNING") as logs:
            for _ in range(2):
                self.stand_in.refuse_next(HISTORY, 503, "MADE_UP_UNAVAILABLE")
                await self.check_after_balance(10, 0)
        [warning] = logs.output
        self.assertIn("history", warning)
        self.assertIn("HTTP 503", warning)
        self.assertNotIn(self.dialect.account_id, warning)
        self.assertIn("history", await self.refused_locally(amount="0.02"))
        await self.check_after_balance(10)
        self.assertEqual(OrderState.OPEN, (await self.place(amount="0.02")).current_state)
        self.assertEqual(1, len(self.sent_orders()))

    async def test_failed_refresh_still_allows_a_lookup_and_cancel_of_an_open_buy(self):
        order = await self.place(amount="0.03")
        key = order.client_order_id
        await self.check_after_balance(10, "6.97")
        self.stand_in.refuse_next(HISTORY, 503, "MADE_UP_UNAVAILABLE")
        with patch.object(CONSTANTS, "WEBULL_HISTORY_POLL_INTERVAL", 0):
            await self.check_after_balance(10, 0)
        # A new controller must still see unavailable wallet funds when it first checks this balance.
        self.assertGreater(self.connector.get_balance("USD"), self.connector.get_available_balance("USD"))
        self.assertTrue(self.connector.is_balance_settling)
        await self.check_after_balance(10, 0)
        self.assertIn("history", await self.refused_locally(amount="0.02"))
        self.assertTrue(await self.read())
        self.assertEqual(OrderState.OPEN, order.current_state)
        self.assertEqual(key, await self.connector._execute_cancel(self.PAIR, key))
        self.assertEqual(OrderState.CANCELED, order.current_state)
        self.assertEqual(2, self.number_of_requests(ORDER))
        self.assertEqual(1, self.number_of_requests(self.dialect.CANCEL_PATH))
        self.assertEqual(1, len(self.sent_orders()))
        await self.check_after_balance(10)

    async def test_reconnect_allows_a_lookup_and_cancel_before_the_new_history_finishes(self):
        order = await self.place(amount="0.03")
        key = order.client_order_id
        await self.check_after_balance(10, "6.97")
        waiting, release = self.hold_back(HISTORY, is_first_only=True)
        try:
            await self.connector.start_network()
            await asyncio.wait_for(self.one_status_pass(), 5)
            await asyncio.wait_for(waiting.wait(), 5)
            await self.until(lambda: self.connector.ready, seconds=5)
            self.assertTrue(self.connector.is_balance_settling)
            self.assertEqual(Decimal(10), self.connector.get_balance("USD"))
            self.assertEqual(Decimal(0), self.connector.get_available_balance("USD"))
            self.assertEqual(1, self.number_of_requests(ORDER))
            self.assertEqual(key, await asyncio.wait_for(self.connector._execute_cancel(self.PAIR, key), 5))
            self.assertEqual(OrderState.CANCELED, order.current_state)
            self.assertEqual(2, self.number_of_requests(ORDER))
            self.assertEqual(1, self.number_of_requests(self.dialect.CANCEL_PATH))
            self.assertEqual(1, len(self.sent_orders()))
            self.assertEqual(Decimal(0), self.connector.get_available_balance("USD"))
        finally:
            release.set()
        await self.until(lambda: self.number_of_requests(HISTORY) == 3 and self.connector._history_task.done())
        self.assertEqual(Decimal(10), self.connector.get_available_balance("USD"))
        self.assertFalse(self.connector.is_balance_settling)

    async def test_buy_during_refresh_uses_the_last_list_and_the_new_local_fill(self):
        self.dialect.manual_orders.update(("sale", "purchase"))
        sale = self.stand_in.place_order("sale", self.OTHER_PAIR, "SELL", "LIMIT", "50", "1")
        self.stand_in.fill("sale", "1", "50", fee="0.50")
        sale.updated_at = datetime.fromisoformat(SINCE).timestamp()
        purchase = self.stand_in.place_order("purchase", self.OTHER_PAIR, "BUY", "LIMIT", "2", "1")
        self.stand_in.fill("purchase", "1", "2", fee="0")
        purchase.updated_at = sale.updated_at + 1
        with patch.object(CONSTANTS, "WEBULL_HISTORY_POLL_INTERVAL", 0):
            await self.check_after_balance(8)
        order = await self.place(amount="0.04")
        await self.check_after_balance(8, "3.96")
        waiting, release = self.hold_back(HISTORY)
        self.stand_in.fill(order.client_order_id, "0.04", "100", fee="0.10")
        self.assertTrue(await self.read())
        try:
            await asyncio.wait_for(waiting.wait(), 5)
            self.assertEqual(Decimal("3.90"), self.connector.get_available_balance("USD"))
            await self.refused_locally(amount="0.039")  # fits only without the fee
            replacement = await asyncio.wait_for(self.place(amount="0.038"), 5)
            self.assertEqual(OrderState.OPEN, replacement.current_state)
            self.assertEqual(2, len(self.sent_orders()))
        finally:
            release.set()
        await self.check_after_balance("3.90", "0.062")
        self.assertEqual(3, self.number_of_requests(HISTORY))

    async def test_history_wait_does_not_delay_a_lookup_or_cancel_and_an_end_requires_a_new_read(self):
        order = await self.place(amount="0.03")
        waiting, release = self.hold_back(HISTORY, is_first_only=True)
        with patch.object(CONSTANTS, "WEBULL_HISTORY_POLL_INTERVAL", 0):
            balances = asyncio.create_task(self.connector._update_balances())
            await asyncio.wait_for(waiting.wait(), 5)
        try:
            self.assertTrue(await asyncio.wait_for(self.read(), 5))
            key = order.client_order_id
            self.assertEqual(key, await asyncio.wait_for(self.connector._execute_cancel(self.PAIR, key), 5))
            self.assertEqual(2, self.number_of_requests(ORDER))
            self.assertEqual(1, self.number_of_requests(self.dialect.CANCEL_PATH))
            self.assertFalse(balances.done())
        finally:
            release.set()
            await balances
        self.assertEqual(3, self.number_of_requests(HISTORY))
        self.assertEqual(OrderState.CANCELED, order.current_state)


class TestLinkedBuyingPower(SpendingOrdersTestCase):
    async def start_anew(self):
        self.stand_in.set_balance("USD", 0, 0)
        await super().start_anew()

    async def test_only_the_unspent_limit_survives_an_empty_database(self):
        await self.check_after_balance(10)
        await self.fill("0.04", fee="0.07")
        await self.check_after_balance("5.93")
        await self.restart_with_empty_database()
        await self.check_after_balance("5.93")
        await self.refused_locally(amount="0.059")  # would fit without the fee
        await self.fill("0.058", fee="0.13")
        await self.check_after_balance(0)
        await self.refused_locally(amount="0.02")
        self.assertEqual(2, len(self.sent_orders()))
        self.assertEqual(4, self.number_of_requests(HISTORY))

    async def test_neither_a_missing_nor_an_unreadable_figure_can_stand_for_zero(self):
        for field in ("cash_balance", "buying_power"):
            for change in ({}, {field: None}, {field: "NaN"}, {field: "unreadable"}, {field: False}):
                with self.subTest(field=field, change=change):
                    await self.check_after_balance(10)
                    currency = self.dialect.currency(0, 0, 0)
                    del currency[field]
                    self.stand_in.change_next_answer(
                        WebullDialect.BALANCES_PATH, account_currency_assets=[{**currency, **change}])
                    with self.assertRaises(PolledAnswerIncompleteError):
                        await self.connector._update_balances()
                    self.assertEqual(0, self.connector.get_available_balance("USD"))
                    await self.refused_locally(amount="0.02")
        self.assertEqual([], self.sent_orders())

    async def test_refusal_pauses_only_linked_buys_for_ten_minutes(self):
        now = 1000.0
        self.patch(webull_exchange, "time", SimpleNamespace(monotonic=lambda: now))
        self.stand_in.refuse_next(PLACE, 417, "TRADING_SESSION_MUST_BE_CORE")
        with self.assertLogs(self.connector.logger(), level="WARNING") as logs:
            refused = await self.place(amount="0.03")
            self.assertEqual(OrderState.FAILED, refused.current_state)
            self.assertEqual("PolledRefusalError", self.failure_of(refused.client_order_id)[0])
            self.assertEqual(0, self.connector.get_available_balance("USD"))
            await self.check_after_balance(10, 0)
            await self.refused_locally(amount="0.02")

            sale = await self.place(TradeType.SELL, "0.05")
            self.assertEqual(OrderState.OPEN, sale.current_state)
            self.assertTrue(await self.read())
            key = sale.client_order_id
            self.assertEqual(key, await self.connector._execute_cancel(self.PAIR, key))
            self.assertEqual(OrderState.CANCELED, sale.current_state)
            self.assertEqual(2, self.number_of_requests(ORDER))
            self.assertEqual(1, self.number_of_requests(WebullDialect.CANCEL_PATH))

            now += 599
            await self.check_after_balance(10, 0)
            await self.refused_locally(amount="0.02")
            self.assertEqual(["BUY", "SELL"], [order["side"] for order in self.sent_orders()])
        [warning] = [line for line in logs.output if "linked money" in line]
        self.assertIn("Webull refused a buy", warning)
        self.assertIn("Webull app", warning)
        self.assertNotRegex(warning, r"\d")
        for secret in self.stand_in.secrets():
            if secret:
                self.assertNotIn(secret, warning)
        now += 1
        self.assertEqual(10, self.connector.get_available_balance("USD"))
        self.assertEqual(OrderState.OPEN, (await self.place(amount="0.02")).current_state)
        self.assertEqual(["BUY", "SELL", "BUY"], [order["side"] for order in self.sent_orders()])

    async def test_reconnect_keeps_the_original_deadline_for_linked_buys(self):
        now = 1000.0
        self.patch(webull_exchange, "time", SimpleNamespace(monotonic=lambda: now))
        self.stand_in.refuse_next(PLACE, 417, "TRADING_SESSION_MUST_BE_CORE")
        self.assertEqual(OrderState.FAILED, (await self.place(amount="0.03")).current_state)
        await self.check_after_balance(10, 0)
        reads = self.number_of_requests(HISTORY)
        await self.connector.stop_network()
        now += 120
        await self.connector.start_network()
        await self.one_status_pass()
        await self.until(lambda: self.connector.ready and not self.connector.is_balance_settling)
        self.assertGreater(self.number_of_requests(HISTORY), reads)
        self.assertEqual(10, self.connector.get_balance("USD"))
        self.assertEqual(0, self.connector.get_available_balance("USD"))
        now += 479
        self.assertIn("available balance", await self.refused_locally(amount="0.02"))
        self.assertEqual(1, len(self.sent_orders()))
        now += 1
        self.assertEqual(10, self.connector.get_available_balance("USD"))
        self.assertEqual(OrderState.OPEN, (await self.place(amount="0.02")).current_state)
        self.assertEqual(2, len(self.sent_orders()))

    async def test_first_lookup_after_restart_can_refuse_a_linked_buy_and_start_the_pause(self):
        buy = await self.place(amount="0.03")
        self.assertEqual(OrderState.OPEN, buy.current_state)
        key = buy.client_order_id
        await self.check_after_balance(10, "6.97")
        await self.connector.stop_network()
        self.stand_in.end_order(key, self.dialect.FAILED)
        await self.start_anew()
        restored = self.connector.in_flight_orders[key]
        self.assertEqual(buy.exchange_order_id, restored.exchange_order_id)
        await self.check_after_balance(10, "6.97")
        with self.assertLogs(self.connector.logger(), level="WARNING") as logs:
            self.assertTrue(await self.read())
        self.assertEqual(OrderState.FAILED, restored.current_state)
        self.assertEqual(1, sum("linked money" in line for line in logs.output))
        await self.check_after_balance(10, 0)
        self.assertIn("available balance", await self.refused_locally(amount="0.02"))
        self.assertEqual(1, self.number_of_requests(ORDER))
        self.assertEqual(1, len(self.sent_orders()))

    async def test_restored_buy_that_switched_to_cash_before_sending_cannot_pause_linked_buys(self):
        waiting, release = self.hold_back_the_placing()
        key = self.start_order(amount="0.03")
        await asyncio.wait_for(waiting.wait(), 5)
        try:
            self.stand_in.set_balance("USD", 10, 10)
            await self.check_after_balance(10, "6.97")
        finally:
            release.set()
        self.assertEqual(OrderState.OPEN, (await self.outcome_of(key)).current_state)
        await self.connector.stop_network()
        self.stand_in.end_order(key, self.dialect.FAILED)
        await self.start_anew()  # two zeroes again
        restored = self.connector.in_flight_orders[key]
        self.assertTrue(await self.read())
        self.assertEqual(OrderState.FAILED, restored.current_state)
        await self.check_after_balance(10)
        self.assertEqual(1, len(self.sent_orders()))

    async def test_a_change_to_linked_money_must_be_saved_before_sending(self):
        self.stand_in.set_balance("USD", 10, 10)
        await self.check_after_balance(10)
        waiting, release = self.hold_back_the_placing()
        key = self.start_order(amount="0.03")
        await asyncio.wait_for(waiting.wait(), 5)
        try:
            self.stand_in.set_balance("USD", 0, 0)
            await self.check_after_balance(10, "6.97")
            with patch.object(MarketsRecorder, "_shared_instance", None):
                release.set()
                self.assertEqual(OrderState.FAILED, (await self.outcome_of(key)).current_state)
        finally:
            release.set()
        self.assertEqual("OrderNotSentError", self.failure_of(key)[0])
        self.assertEqual([], self.sent_orders())
        await self.check_after_balance(10)

    async def test_refusals_after_acceptance_stop_a_queued_buy_and_warn_once(self):
        orders = [await self.place(amount="0.02") for _ in range(2)]
        await self.check_after_balance(10, "5.96")
        waiting, release = self.hold_back_the_placing()
        queued = self.start_order(amount="0.03")
        await asyncio.wait_for(waiting.wait(), 5)
        try:
            for order in orders:
                self.stand_in.end_order(order.client_order_id, self.dialect.FAILED)
            with self.assertLogs(self.connector.logger(), level="WARNING") as logs:
                self.assertTrue(await self.read())
                self.assertTrue(all(order.current_state is OrderState.FAILED for order in orders))
                await self.check_after_balance(10, 0)
            self.assertEqual(1, sum("linked money" in line for line in logs.output))
        finally:
            release.set()
        self.assertEqual(OrderState.FAILED, (await self.outcome_of(queued)).current_state)
        self.assertEqual("OrderNotSentError", self.failure_of(queued)[0])
        self.assertEqual(2, len(self.sent_orders()))
        self.assertEqual([], self.sent_orders(queued))

    async def test_only_linked_money_is_paused_when_a_buy_switches_to_it_before_sending(self):
        self.stand_in.set_balance("USD", 6, 4)
        await self.check_after_balance(4)
        waiting, release = self.hold_back_the_placing()
        key = self.start_order(amount="0.03")
        await asyncio.wait_for(waiting.wait(), 5)
        try:
            self.stand_in.set_balance("USD", 0, 0)
            await self.check_after_balance(10, "6.97")
            self.stand_in.refuse_next(PLACE, 429, "TOO_MANY_REQUESTS")
        finally:
            release.set()
        self.assertEqual(OrderState.FAILED, (await self.outcome_of(key)).current_state)
        self.assertEqual(1, len(self.sent_orders(key)))
        await self.check_after_balance(10, 0)
        self.stand_in.set_balance("USD", 6, 4)
        await self.check_after_balance(4)
        self.assertEqual(OrderState.OPEN, (await self.place(amount="0.03")).current_state)
        self.stand_in.set_balance("USD", 0, 0)
        await self.check_after_balance(10, 0)
        await self.refused_locally(amount="0.02")
        self.assertEqual(2, len(self.sent_orders()))

    async def test_unknown_answer_keeps_just_the_order_hold_until_lookup(self):
        self.stand_in.refuse_next(PLACE, 417, "OPENAPI_DAY_BUYING_POWER_INSUFFICIENT", is_carried_out=True)
        with self.assertLogs(self.connector.logger(), level="WARNING") as logs:
            order = await self.place(amount="0.06")
        self.assertTrue(any("Nobody can say whether the exchange has order" in line for line in logs.output))
        self.assertFalse(any("linked money" in line for line in logs.output))
        key = order.client_order_id
        await self.check_after_balance(10, "3.94")
        self.assertEqual((OrderState.OPEN, "UNKNOWN"), (order.current_state, order.exchange_order_id))
        self.assertIs(order, self.connector.in_flight_orders[key])
        await self.refused_locally(amount="0.04")
        self.stand_in.fill(key, "0.06", "100", fee="0.07")
        self.assertTrue(await self.read())
        self.assertEqual(OrderState.FILLED, order.current_state)
        self.assertEqual([key], [request.parameters["client_order_id"] for request in self.stand_in.requests_for(ORDER)])
        await self.check_after_balance("3.93")
        self.assertEqual(1, len(self.sent_orders()))

    async def test_a_cash_buy_or_a_sell_cannot_start_a_linked_pause(self):
        self.stand_in.set_balance("USD", 7, 4)
        await self.check_after_balance(4)
        self.stand_in.refuse_next(PLACE, 429, "TOO_MANY_REQUESTS")
        self.assertEqual(OrderState.FAILED, (await self.place(amount="0.03")).current_state)
        await self.check_after_balance(4)
        self.stand_in.set_balance("USD", 0, 0)
        await self.check_after_balance(10)
        self.stand_in.refuse_next(PLACE, 417, "TRADING_SESSION_MUST_BE_CORE")
        self.assertEqual(OrderState.FAILED, (await self.place(TradeType.SELL, "0.03")).current_state)
        await self.check_after_balance(10)
        self.assertEqual(OrderState.OPEN, (await self.place(amount="0.04")).current_state)
        self.assertEqual(["BUY", "SELL", "BUY"], [order["side"] for order in self.sent_orders()])
