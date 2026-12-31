"""The real signed readers, with the same loopback exchanges as the connector tests."""

import asyncio
import time
import unittest
import uuid
from test.hummingbot.connector.exchange.crypto_com.crypto_com_dialect import CryptoComExchangeTestCase
from test.hummingbot.connector.exchange.robinhood.robinhood_dialect import RobinhoodExchangeTestCase
from test.hummingbot.connector.exchange.webull.test_webull_rules_and_balances import BUDGETS, WebullConnectorTestCase
from types import SimpleNamespace
from unittest.mock import PropertyMock

from pydantic import ValidationError

from controllers.generic import exchange_check
from controllers.generic.exchange_check import ExchangeCheck, ExchangeCheckConfig
from hummingbot.connector.utilities.polled_exchange import (
    polled_constants,
    polled_exchange_base,
    polled_order_book_data_source,
)
from hummingbot.connector.utilities.polled_exchange.polled_errors import PolledAnswerIncompleteError, PolledAuthError
from hummingbot.core.api_throttler import async_request_context_base, async_throttler
from hummingbot.core.data_type.common import MarketDict
from hummingbot.core.network_iterator import NetworkStatus
from hummingbot.data_feed.market_data_provider import MarketDataProvider

CASH, AVAILABLE, FROZEN, POWER = "84723.91", "64198.37", "20525.54", "106572.39"
TOTAL_COINS, FREE_COINS, ORDER_SIZE = "3.14685", "2.71828", "0.12345"


class TestSettings(unittest.TestCase):
    def test_dashboard_discovery_and_markets(self):
        config = ExchangeCheckConfig(id="check", connector_name="webull", trading_pairs=["BTC-USD", "ETH-USD"])
        self.assertIs(ExchangeCheck, config.get_controller_class())
        self.assertEqual(("generic", "exchange_check"), (config.controller_type, config.controller_name))
        markets = MarketDict(webull={"DOGE-USD"})
        self.assertEqual({"webull": {"BTC-USD", "ETH-USD", "DOGE-USD"}}, config.update_markets(markets))

    def test_only_one_exchange_and_one_or_two_usd_pairs(self):
        with self.assertRaises(ValidationError):
            ExchangeCheckConfig(id="check", connector_name="other", trading_pairs=["BTC-USD"])
        for pairs in ([], ["BTC-USD"] * 2, ["BTC-USD", "ETH-USD", "DOGE-USD"], ["USD-USD"],
                      ["BTC-USDT"], ["BTC-USD", "ETH-EUR"], ["BTC-ETH-USD"], ["-USD"], ["BTC\n-USD"]):
            with self.subTest(pairs=pairs), self.assertRaises(ValidationError):
                ExchangeCheckConfig(id="check", connector_name="robinhood", trading_pairs=pairs)


class _Check:
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.pairs = self.connector.trading_pairs
        self.stand_in.set_balance("USD", CASH, AVAILABLE)
        self.stand_in.set_balance(self.pairs[0].split("-")[0], TOTAL_COINS, FREE_COINS)

    def make_check(self, pairs=None):
        name = self.connector.name
        config = ExchangeCheckConfig(id="check", connector_name=name, trading_pairs=pairs or self.pairs)
        provider = MarketDataProvider({name: self.connector})
        self.controller = config.get_controller_class()(config, provider, asyncio.Queue())
        self.controller.set_startup_gate(asyncio.Event())
        self.origin = int(time.monotonic()) + 1
        self.clock = self.patch(exchange_check, "monotonic", return_value=self.origin)
        self.logs = self.enterContext(self.assertLogs(self.controller.logger(), level="DEBUG"))
        self.addCleanup(self.assert_read_only)

    async def tick(self, seconds):
        self.clock.return_value = self.origin + seconds
        start = len(self.logs.output)
        await self.controller.control_task()
        await asyncio.sleep(0)
        self.assertEqual([], self.controller.determine_executor_actions())
        self.assertTrue(self.controller.actions_queue.empty())
        text = "\n".join(self.logs.output[start:])
        self.assert_private(text)
        return text

    def assert_private(self, text):
        visible = text + str(self.controller.to_format_status()) + str(self.controller.get_custom_info())
        private = [CASH, AVAILABLE, FROZEN, POWER, TOTAL_COINS, FREE_COINS, ORDER_SIZE, *self.stand_in.secrets()]
        for order in self.stand_in.orders.values():
            private.extend([order.client_order_id, order.exchange_order_id])
        for value in private:
            self.assertNotIn(value, visible)
        self.assertNotIn("Traceback", visible)
        self.assertTrue(all(record.exc_info is None for record in self.logs.records))

    def assert_read_only(self):
        # Robinhood uses the same path for GET and POST. Crypto.com uses POST even for private reads.
        self.assertTrue(self.stand_in.requests)
        for request in self.stand_in.requests:
            if self.connector.name == "crypto_com":
                self.assertIn((request.method, request.path), {
                    ("GET", self.dialect.INSTRUMENTS_PATH), ("GET", self.dialect.BOOK_PATH),
                    ("GET", self.dialect.TICKERS_PATH), ("POST", self.dialect.BALANCES_PATH),
                    ("POST", self.dialect.OPEN_ORDERS_PATH)})
            else:
                self.assertEqual("GET", request.method)
                self.assertNotIn("cancel", request.path)
        self.assertEqual({}, self.connector.in_flight_orders)
        self.assertTrue(all(not order.is_ended for order in self.stand_in.orders.values()))

    async def check_ready(self, bid, ask, amount_step, min_value):
        await self.until(lambda: all(self.connector._orderbook_ds.quote_to_show(pair) for pair in self.pairs))
        self.make_check()
        output = await self.tick(0)
        self.assertIn(f"{self.connector.name} ready.", output)
        self.assertIn("balances_read=yes last_good_age=", output)
        self.assertIn(f"USD=yes {self.pairs[0].split('-')[0]}=yes {self.pairs[1].split('-')[0]}=no", output)
        for pair, prices in zip(self.pairs, [(bid, ask), (5, 6)]):
            self.assertIn(f"{pair} price_step=0.01 amount_step={amount_step} min_amount={amount_step} "
                          f"min_value={min_value}", output)
            self.assertRegex(output, rf"{pair} bid={prices[0]}(?:\.0+)? ask={prices[1]}(?:\.0+)? age=\d+\.\d+s")
        self.assertIn(f"{self.pairs[0]} open_order=yes", output)
        self.assertIn(f"{self.pairs[1]} open_order=no", output)
        return output


class TestRobinhood(_Check, RobinhoodExchangeTestCase):
    async def test_controller_starts_before_the_first_connector_pass(self):
        self.make_check()
        self.assertIn("robinhood waiting for", await self.tick(0))
        self.assertEqual([], self.stand_in.requests)
        await self.start_until_ready()
        self.assertIn("robinhood ready.", await self.tick(1))
        self.assertNotIn("robinhood ready.", await self.tick(30))
        self.assertNotIn("robinhood ready.", await self.tick(60))
        self.assertEqual(1, "\n".join(self.logs.output).count("robinhood ready."))

    async def test_ready_and_order_in_the_app(self):
        await self.start_until_ready()
        # Seed the exchange directly. The connector has never tracked this order.
        order = self.stand_in.place_order(str(uuid.uuid4()), "BTC-USD", "buy", "limit", "98", ORDER_SIZE)
        order.exchange_order_id = str(uuid.uuid4())
        await self.check_ready(100, 101, "0.00001", "1")

    async def test_startup_without_prices_then_an_expired_quote_and_a_missing_one(self):
        self.make_check()
        waiting = await self.tick(0)
        self.assertIn("waiting for", waiting)
        self.assertIn("account_balance", waiting)
        self.assertIn("balances_read=no", waiting)
        self.assertEqual(2, waiting.count("no usable price"))
        self.assertEqual([], self.stand_in.requests)
        await self.connector._update_trading_rules()
        self.stand_in.set_quote("BTC-USD", "100.128", "101.457")
        await self.connector._update_quotes(["BTC-USD"])
        quote = self.connector._last_good_quote("BTC-USD")
        count = len(self.stand_in.requests)
        clock = self.patch(polled_order_book_data_source, "time")
        clock.monotonic.return_value = quote.asked_at + 8
        fresh = await self.tick(30)
        self.assertIn("robinhood waiting for", fresh)
        self.assertIn("account_balance", fresh)
        self.assertNotIn("trading_rule_initialized", fresh)
        self.assertIn("BTC-USD bid=100.12 ask=101.45 age=8.0s", fresh)
        self.assertEqual(2, fresh.count("price_step="))
        clock.monotonic.return_value = quote.asked_at + polled_constants.PRICE_MAX_AGE + 1
        output = await self.tick(60)
        self.assertIn("BTC-USD no usable price. Last quote age=", output)
        self.assertIn("ETH-USD no usable price.", output)
        self.assertNotIn("bid=", output)
        self.assertNotIn("ask=", output)
        self.assertNotIn("price_step=", output)
        self.assertEqual(count, len(self.stand_in.requests))
        self.assertTrue(any(record.levelname == "WARNING" and "price" in record.getMessage()
                            for record in self.logs.records))

    async def test_refused_key_does_not_refresh_the_age_or_expose_the_error(self):
        await self.connector._update_trading_rules()
        await self.connector._update_balances()
        self.make_check(["BTC-USD"])
        self.origin = self.connector._balances_asked_at + 7
        self.assertIn("last_good_age=7.0s", await self.tick(0))
        self.stand_in.refuse_next(self.dialect.ACCOUNTS_PATH, *self.dialect.BAD_SIGNATURE)
        with self.assertRaises(PolledAuthError):
            await self.connector._update_balances()
        count = len(self.stand_in.requests)
        output = await self.tick(30)
        self.assertIn("Authentication refused", output)
        self.assertIn("balances_read=no last_good_age=37.0s", output)
        self.assertNotIn("USD=yes", output)
        self.assertEqual(count, len(self.stand_in.requests))

    async def test_cancelled_balance_poll_does_not_rejuvenate_the_previous_answer(self):
        await self.connector._update_trading_rules()
        self.make_check(["BTC-USD"])
        clock = self.patch(polled_exchange_base, "time")
        clock.monotonic.return_value = self.origin - 7
        await self.connector._update_balances()
        self.assertIn("balances_read=yes last_good_age=7.0s", await self.tick(0))

        path = self.dialect.ACCOUNTS_PATH
        self.stand_in.lose_next_answer(path)
        clock.monotonic.return_value = self.origin + 29
        poll = asyncio.create_task(self.connector._update_balances())
        try:
            await self.until(lambda: len(self.stand_in.requests_for(path)) == 2)
            self.assertIn("last_good_age=37.0s", await self.tick(30))
        finally:
            poll.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await poll
        output = await self.tick(60)
        self.assertIn("balances_read=no last_good_age=67.0s", output)
        self.assertNotIn("USD=yes", output)

        # Identical amounts in a new answer still give a new timestamp.
        clock.monotonic.return_value = self.origin + 89
        await self.connector._update_balances()
        self.assertIn("balances_read=yes last_good_age=1.0s", await self.tick(90))


class TestCryptoCom(_Check, CryptoComExchangeTestCase):
    async def test_book_and_private_reads(self):
        await self.start_until_ready()
        self.stand_in.place_order(uuid.uuid4().hex, self.SYMBOL, "SELL", "LIMIT", "109", ORDER_SIZE)
        await self.check_ready(100, 101, "0.0001", "0")

    async def test_failed_list_is_not_an_empty_list(self):
        await self.connector._update_trading_rules()
        await self.connector._update_balances()
        self.dialect.more_in_refusals = {"detail": CASH}
        self.stand_in.refuse_next(self.dialect.OPEN_ORDERS_PATH, *self.dialect.BAD_SIGNATURE)
        self.make_check([self.PAIR])
        output = await self.tick(0)
        self.assertIn("open orders could not be read", output)
        self.assertNotIn("open_order=no", output)


class TestWebull(_Check, WebullConnectorTestCase):
    def make_check(self, pairs=None):
        super().make_check(pairs)
        # The connector fixture normally polls on every pass. Start between regular polls.
        self.patch(self.connector, "BALANCE_POLL_INTERVAL", polled_constants.BALANCE_POLL_INTERVAL)
        if self.connector._has_read_balances:
            self.origin = int(self.connector._balances_asked_at) + 7
        self.patch(exchange_check, "WEBULL_ORDER_SPACING", 0)

    async def test_outer_guard_hides_a_connector_exception_from_the_control_loop(self):
        await self.read_everything()
        self.make_check()

        def fail_read():
            self.controller.stop()
            raise RuntimeError(f"{CASH} {self.dialect.account_id} {self.dialect.app_key}")

        self.patch(type(self.connector), "trading_rules", new_callable=PropertyMock, side_effect=fail_read)
        self.controller.update_interval = 0
        await asyncio.wait_for(self.controller.control_loop(), timeout=2)
        self.assert_private("\n".join(self.logs.output))
        self.assertEqual(["Exchange check could not read the connector."],
                         [r.getMessage() for r in self.logs.records if r.levelname != "INFO"])
        self.assertTrue(self.controller.actions_queue.empty())

    async def test_deadline_during_an_open_order_read(self):
        await self.read_everything()
        arrived, release = self.hold_back(self.dialect.OPEN_ORDERS_PATH)
        self.make_check([self.PAIR])
        self.clock.side_effect = time.monotonic
        self.patch(exchange_check, "CHECK_DURATION", 1)
        try:
            output = await asyncio.wait_for(self.tick(0), timeout=3)
            self.assertTrue(arrived.is_set())
            self.assertTrue(output.endswith("webull check complete."))
            self.assertNotIn("open_order=", output)
            self.assertFalse(any(record.levelname in ("WARNING", "ERROR") for record in self.logs.records))
            self.assertIn("complete", self.controller.to_format_status()[0])
        finally:
            release.set()
        count = len(self.stand_in.requests)
        self.assertEqual("", await self.tick(601))
        self.assertEqual(count, len(self.stand_in.requests))

    async def test_linked_buying_power_and_other_positions(self):
        await self.start_until_ready()
        self.stand_in.place_order(uuid.uuid4().hex, self.PAIR, "BUY", "LIMIT", "66", ORDER_SIZE)
        self.stand_in.change_next_answer(
            self.dialect.BALANCES_PATH, account_currency_assets=[self.dialect.currency(CASH, FROZEN, POWER)])
        self.stand_in.change_next_answer(self.dialect.POSITIONS_PATH, instrument_type="EQUITY")
        before = self.connector.get_all_balances()
        output = await self.check_ready(70, 71, "0.0001", "2")
        self.assertIn("buying_power=yes frozen_amount=yes buying_power>cash_balance=yes frozen_amount>0=yes", output)
        self.assertIn("non_crypto_positions=1", output)
        self.assertEqual(before, self.connector.get_all_balances())

    async def test_unlinked_cash_account_budget_and_end_of_check(self):
        self.dialect.account_classes = ["CRYPTO"]
        self.stand_in.set_balance("USD", CASH, CASH)
        await self.read_everything()
        self.make_check([self.PAIR])
        # Isolate the extra reads for this count. The running poller is exercised separately below.
        self.patch(self.connector, "BALANCE_POLL_INTERVAL", 900)
        initial = len(self.stand_in.requests)
        for index in range(20):
            output = await self.tick(index * 30)
            self.assertIn("BTC-USD bid=70 ask=71 age=", output)
            self.assertEqual(int(index == 0), output.count("price_step="))
            self.assertEqual(int(index == 0), output.count("waiting for"))
            if index % 2 == 0:
                self.assertIn("buying_power>cash_balance=no frozen_amount>0=no non_crypto_positions=0", output)
            self.assertEqual("", await self.tick(index * 30 + 29))
            for path in (self.dialect.BALANCES_PATH, self.dialect.POSITIONS_PATH):
                self.assertEqual(2 + index // 2, len(self.stand_in.requests_for(path)))
        self.assertEqual(initial + 40, len(self.stand_in.requests))
        count = len(self.stand_in.requests)
        self.assertIn("check complete", await self.tick(600))
        self.assertIn("complete", self.controller.to_format_status()[0])
        self.assertEqual("", await self.tick(601))
        self.assertEqual("", await self.tick(1200))
        self.assertEqual(count, len(self.stand_in.requests))

    async def test_diagnostic_waits_for_the_normal_poll_and_a_minute_from_its_own_answer(self):
        self.connector.throttler.set_rate_limits(BUDGETS)
        self.patch(self.connector, "BALANCE_POLL_INTERVAL", polled_constants.BALANCE_POLL_INTERVAL)
        self.patch(self.connector, "QUOTE_POLL_INTERVAL", polled_constants.QUOTE_POLL_INTERVAL)
        await self.start_until_ready()
        self.make_check([self.PAIR])
        self.origin = int(self.connector._balances_asked_at) + 1
        # Move the connector and both parts of its real throttler together between requests.
        self.patch(polled_exchange_base, "time", SimpleNamespace(monotonic=self.clock))
        wall = SimpleNamespace(time=lambda: time.time() + (self.clock() - self.origin))
        self.patch(async_request_context_base, "time", wall)
        self.patch(async_throttler, "time", wall)
        context = async_request_context_base.AsyncRequestContextBase
        self.patch(context, "_last_max_cap_warning_ts", 0.0)
        self.enterContext(self.assertNoLogs(context.logger(), level="INFO"))

        def assert_reads(count):
            for path in (self.dialect.BALANCES_PATH, self.dialect.POSITIONS_PATH):
                self.assertEqual(count, len(self.stand_in.requests_for(path)), path)
            self.assertTrue(self.connector._are_balances_good)
            self.assertFalse(self.connector.is_balance_settling)

        self.assertIn("balances_read=yes", await self.tick(29.9))
        assert_reads(1)  # The next status pass starts in 0.1s and will ask for balances.
        self.clock.return_value = self.origin + 30
        await self.one_status_pass()
        self.assertEqual("", await self.tick(30))
        assert_reads(2)

        arrived, release = self.hold_back(self.dialect.POSITIONS_PATH, is_first_only=True)
        diagnostic = asyncio.create_task(self.tick(36))
        try:
            await asyncio.wait_for(arrived.wait(), timeout=2)
            self.clock.return_value = self.origin + 37
        finally:
            release.set()
            output = await diagnostic
        self.assertIn("non_crypto_positions=0", output)
        assert_reads(3)
        for seconds, count in [(60, 4), (90, 5)]:
            self.clock.return_value = self.origin + seconds
            await self.one_status_pass()
            self.assertIn("balances_read=yes", await self.tick(seconds))
            assert_reads(count)
        self.assertEqual("", await self.tick(96))  # Only 59 seconds since the positions arrived.
        assert_reads(5)
        self.assertIn("buying_power=yes", await self.tick(97))
        assert_reads(6)

    async def test_two_pairs_space_the_webull_lists_outside_the_throttler(self):
        self.connector.throttler.set_rate_limits(BUDGETS)
        await self.read_everything()
        self.stand_in.place_order(uuid.uuid4().hex, self.OTHER_PAIR, "BUY", "LIMIT", "5", ORDER_SIZE)
        spacing = exchange_check.WEBULL_ORDER_SPACING
        self.make_check()
        self.patch(exchange_check, "WEBULL_ORDER_SPACING", spacing)
        self.origin = self.connector._balances_asked_at
        context = async_request_context_base.AsyncRequestContextBase
        self.patch(context, "_last_max_cap_warning_ts", 0.0)
        with self.assertNoLogs(context.logger(), level="INFO"):
            output = await self.tick(0)
        self.assertIn("BTC-USD open_order=no", output)
        self.assertIn("ETH-USD open_order=yes", output)
        first, second = [moment for request, moment in zip(self.stand_in.requests, self.stand_in.moments)
                         if request.path == self.dialect.OPEN_ORDERS_PATH]
        self.assertGreater(second - first, 2)

    async def test_no_crypto_account(self):
        self.dialect.account_classes = ["INDIVIDUAL_CASH"]
        self.assertEqual(NetworkStatus.NOT_CONNECTED, await self.connector.check_network())
        self.make_check()
        output = await self.tick(0)
        self.assertIn("account_balance", output)
        self.assertIn("balances_read=no", output)
        self.assertEqual([self.dialect.ACCOUNTS_PATH], [r.path for r in self.stand_in.requests])

    async def test_missing_fields_never_present_an_earlier_usd_balance_as_new(self):
        await self.read_everything()
        self.make_check()
        self.assertIn("USD=yes BTC=yes ETH=no", await self.tick(0))
        for _ in range(2):  # the normal poll, then the diagnostic read
            self.stand_in.change_next_answer(self.dialect.BALANCES_PATH, account_currency_assets=[
                {"currency": "USD", "cash_balance": CASH}])
        self.patch(polled_exchange_base, "time").monotonic.return_value = self.origin + 54
        with self.assertRaises(PolledAnswerIncompleteError):
            await self.connector._update_balances()
        output = await self.tick(60)
        self.assertIn("balances_read=no", output)
        self.assertNotIn("USD=yes", output)
        self.assertIn("buying_power=no frozen_amount=no non_crypto_positions=0", output)
        self.assertNotIn("buying_power>cash_balance", output)

    async def test_incomplete_position_keeps_the_cash_flags_without_a_count(self):
        await self.read_everything()
        self.make_check([self.PAIR])
        self.stand_in.change_next_answer(
            self.dialect.BALANCES_PATH, account_currency_assets=[self.dialect.currency(CASH, FROZEN, POWER)])
        self.stand_in.change_next_answer(self.dialect.POSITIONS_PATH, instrument_type="")
        output = await self.tick(0)
        self.assertIn("buying_power=yes frozen_amount=yes buying_power>cash_balance=yes frozen_amount>0=yes", output)
        self.assertIn("position answer is incomplete", output)
        self.assertNotIn("non_crypto_positions=", output)

    async def test_missing_or_ambiguous_usd_keeps_the_position_count(self):
        await self.read_everything()
        self.make_check([self.PAIR])
        row = self.dialect.currency(CASH, FROZEN, POWER)
        for seconds, rows in [(0, []), (60, [row, row])]:
            if seconds:
                self.patch(polled_exchange_base, "time").monotonic.return_value = self.origin + seconds - 6
                await self.connector._update_balances()
            self.stand_in.change_next_answer(self.dialect.BALANCES_PATH, account_currency_assets=rows)
            self.stand_in.change_next_answer(self.dialect.POSITIONS_PATH, instrument_type="EQUITY")
            output = await self.tick(seconds)
            self.assertIn("needs exactly one USD row", output)
            self.assertIn("buying_power=no frozen_amount=no non_crypto_positions=1", output)
            self.assertNotIn("buying_power>cash_balance", output)
            self.assertNotIn("frozen_amount>0", output)

    async def test_old_exchange_timestamp_and_failed_extra_read(self):
        self.stand_in.set_quote(self.PAIR, 70, 71, age_seconds=120)
        await self.read_everything()
        self.stand_in.refuse_next(self.dialect.BALANCES_PATH, 500, "SYSTEM_ERROR")
        self.make_check()
        output = await self.tick(0)
        self.assertIn("BTC-USD no usable price", output)
        self.assertIn("ETH-USD bid=5 ask=6", output)
        self.assertIn("balance details could not be read", output)
        await self.tick(30)
        self.assertEqual(2, len(self.stand_in.requests_for(self.dialect.BALANCES_PATH)))
