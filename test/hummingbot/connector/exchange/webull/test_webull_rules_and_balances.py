"""What the connector for Webull reads: the account, the trading rules and the balances. It talks to the stand-in exchange."""

import asyncio
import secrets
import time
from decimal import Decimal
from test.hummingbot.connector.exchange.webull.webull_dialect import WebullDialect
from test.hummingbot.connector.utilities.polled_exchange.polled_stand_in import PolledStandIn
from test.isolated_asyncio_wrapper_test_case import IsolatedAsyncioWrapperTestCase
from typing import Any, Callable, Dict, List, Optional
from unittest.mock import AsyncMock, patch

import aiohttp

from hummingbot.connector.exchange.webull import webull_constants as CONSTANTS
from hummingbot.connector.exchange.webull.webull_exchange import WebullExchange
from hummingbot.connector.utilities.polled_exchange import polled_constants
from hummingbot.connector.utilities.polled_exchange.polled_errors import (
    PolledAnswerIncompleteError,
    PolledAuthError,
    PolledRefusalError,
)
from hummingbot.core.api_throttler.data_types import RateLimit
from hummingbot.core.data_type.common import OrderType, TradeType
from hummingbot.core.data_type.in_flight_order import InFlightOrder, OrderState
from hummingbot.core.data_type.order_book_tracker import OrderBookTracker
from hummingbot.core.network_iterator import NetworkStatus
from hummingbot.core.web_assistant.connections.connections_factory import ConnectionsFactory

ACCOUNTS, BALANCES = WebullDialect.ACCOUNTS_PATH, WebullDialect.BALANCES_PATH
POSITIONS, INSTRUMENTS = WebullDialect.POSITIONS_PATH, WebullDialect.INSTRUMENTS_PATH
SNAPSHOTS, ORDER = WebullDialect.SNAPSHOTS_PATH, WebullDialect.ORDER_PATH
READS = (ACCOUNTS, BALANCES, POSITIONS, INSTRUMENTS, SNAPSHOTS)

BUDGETS = CONSTANTS.RATE_LIMITS  # the real ones. The tests ask without waiting, but for one


class WebullConnectorTestCase(IsolatedAsyncioWrapperTestCase):
    """A stand-in for Webull with two coins and some money, and the connector that talks to it."""

    PAIR = "BTC-USD"
    OTHER_PAIR = "ETH-USD"

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.dialect = WebullDialect()
        self.stand_in = PolledStandIn(self.dialect)
        self.stand_in.start()
        self.addCleanup(self.stand_in.stop)
        self.stand_in.set_quote(self.PAIR, 70, 71, last="70.25")
        self.stand_in.set_quote(self.OTHER_PAIR, 5, 6, last="5.25")
        self.stand_in.set_balance("USD", 1000, 900)
        self.stand_in.set_balance("BTC", 3, 3)
        self.patch(CONSTANTS, "REST_URL", self.stand_in.base_url)
        self.patch(CONSTANTS, "RATE_LIMITS", [
            RateLimit(limit_id=budget.limit_id, limit=1000, time_interval=1) for budget in BUDGETS])
        # Another test can have left its session behind, which belongs to an event loop that no longer runs.
        self.patch(ConnectionsFactory, "_instance", None)
        self.patch(OrderBookTracker, "_sleep", AsyncMock())
        self.patch(WebullExchange, "QUOTE_POLL_INTERVAL", 0.05)
        self.ws_connect = self.patch(aiohttp.ClientSession, "ws_connect", side_effect=AssertionError("a WebSocket"))
        self.now = 1_000_000.0
        self.connector = self.new_connector()

    async def asyncTearDown(self):
        await self.connector.stop_network()
        await self.connector._web_assistants_factory.close()
        self.ws_connect.assert_not_called()
        await super().asyncTearDown()

    def new_connector(self, trading_pairs: Optional[List[str]] = None, **kwargs) -> WebullExchange:
        return WebullExchange(
            self.dialect.app_key, self.dialect.app_secret, self.dialect.access_token,
            trading_pairs=trading_pairs or [self.PAIR, self.OTHER_PAIR], **kwargs)

    def patch(self, target, attribute: str, *args, **kwargs):
        patcher = patch.object(target, attribute, *args, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    async def until(self, condition: Callable[[], Any], seconds: float = 20):
        end = time.monotonic() + seconds
        while not condition():
            self.assertLess(time.monotonic(), end, "It never happened.")
            await asyncio.sleep(0.01)

    async def one_status_pass(self):
        """The clock of the bot moves on by one interval, and the connector asks for the balances once."""
        notifier = self.connector._poll_notifier
        self.now += self.connector.ORDER_POLL_INTERVAL
        self.connector.tick(self.now)
        await self.until(lambda: self.connector._poll_notifier is not notifier)

    async def start_until_ready(self):
        """Ready, and with a price for each pair."""
        await self.connector.start_network()
        await self.one_status_pass()
        await self.until(lambda: self.connector.ready)
        await self.until(lambda: self.ask_price() == 71 and self.ask_price(self.OTHER_PAIR) == 6)

    async def read_everything(self):
        """Once, without the loops that ask again and again."""
        await self.connector._update_trading_rules()
        await self.connector._update_quotes([self.PAIR, self.OTHER_PAIR])
        await self.connector._update_balances()

    def ask_price(self, trading_pair: Optional[str] = None) -> Decimal:
        return self.connector.get_price(trading_pair or self.PAIR, True)

    def number_of_requests(self, *paths: str) -> int:
        return sum(len(self.stand_in.requests_for(path)) for path in paths)

    def what_is_not_ready(self) -> List[str]:
        return sorted(name for name, is_ready in self.connector.status_dict.items() if not is_ready)


class TestTheAccount(WebullConnectorTestCase):
    async def test_the_connector_becomes_ready_with_signed_reads_only(self):
        self.assertFalse(self.connector.ready)
        await self.start_until_ready()
        self.assertEqual([], self.what_is_not_ready())
        self.assertEqual(
            {("GET", path) for path in READS}, {(request.method, request.path) for request in self.stand_in.requests})
        for request in self.stand_in.requests:
            self.assertTrue(self.dialect.is_signed(request), request.path)

    async def test_a_start_fits_into_the_real_budgets(self):
        self.patch(CONSTANTS, "RATE_LIMITS", BUDGETS)
        self.connector = self.new_connector()
        self.assertEqual(NetworkStatus.CONNECTED, await self.connector.check_network())
        await self.start_until_ready()
        self.assertEqual(1, self.number_of_requests(ACCOUNTS))

    async def test_two_crypto_accounts_or_none_keep_the_connector_not_ready(self):
        for classes in (["CRYPTO", "CRYPTO"], ["INDIVIDUAL_CASH", "FUTURES"], []):
            with self.subTest(classes=classes):
                self.dialect.account_classes = classes
                self.connector = self.new_connector()
                self.assertEqual(NetworkStatus.NOT_CONNECTED, await self.connector.check_network())
                # Nothing starts the network then. If somebody does it all the same, the connector does not get ready.
                await self.connector.start_network()
                with self.assertLogs(self.connector.logger(), level="WARNING") as logs:
                    await self.one_status_pass()
                self.assertIn(
                    f"exactly one crypto account, and Webull lists {classes.count('CRYPTO')}.", "\n".join(logs.output))
                await self.until(
                    lambda: self.what_is_not_ready() == ["account_balance", "user_stream_initialized"])
                self.assertFalse(self.connector.ready)
                self.assertEqual({}, self.connector.get_all_balances())
                self.assertEqual(0, self.number_of_requests(BALANCES, POSITIONS))
                await self.connector.stop_network()
        # Nothing but the account was missing.
        self.dialect.account_classes = ["INDIVIDUAL_CASH", "CRYPTO", "FUTURES"]
        self.connector = self.new_connector()
        self.assertEqual(NetworkStatus.CONNECTED, await self.connector.check_network())
        await self.start_until_ready()

    async def test_the_network_check_says_why_it_fails_once_for_each_reason(self):
        with self.assertLogs(self.connector.logger(), level="ERROR") as logs:
            for classes in ([], [], ["CRYPTO", "CRYPTO"], ["CRYPTO", "CRYPTO"]):
                self.dialect.account_classes = classes
                self.assertEqual(NetworkStatus.NOT_CONNECTED, await self.connector.check_network())
            for _ in range(2):
                self.stand_in.refuse_next(ACCOUNTS, 401, "INVALID_TOKEN")
                self.assertEqual(NetworkStatus.NOT_CONNECTED, await self.connector.check_network())
        self.assertEqual(3, len(logs.output), logs.output)
        for line, reason in zip(logs.output, ("lists 0", "lists 2", "HTTP 401")):
            self.assertIn(reason, line)
        self.dialect.account_classes = ["CRYPTO"]
        with self.assertNoLogs(self.connector.logger(), level="WARNING"):
            self.assertEqual(NetworkStatus.CONNECTED, await self.connector.check_network())

    async def test_the_account_that_was_found_stays_the_one_of_the_connector(self):
        """Its orders are there. A list that says something else later must not send their lookups to another account."""
        self.assertEqual(NetworkStatus.CONNECTED, await self.connector.check_network())
        account_id, self.dialect.account_classes = self.connector._account_id, ["CRYPTO", "CRYPTO"]
        self.assertEqual(self.dialect.account_id, account_id)
        self.stand_in.change_next_answer(ACCOUNTS, account_id="FAKE-ACCOUNT-another-one")
        self.assertEqual(NetworkStatus.CONNECTED, await self.connector.check_network())
        await self.connector._update_balances()
        self.assertEqual(2, self.number_of_requests(ACCOUNTS))
        asked = self.stand_in.requests_for(BALANCES) + self.stand_in.requests_for(POSITIONS)
        self.assertEqual([{"account_id": account_id}] * 2, [request.parameters for request in asked])

    async def test_a_crypto_account_without_an_id_is_none(self):
        for account_id in ("", None, 5):
            with self.subTest(account_id=account_id):
                self.stand_in.change_next_answer(ACCOUNTS, account_id=account_id)
                with self.assertRaises(PolledAnswerIncompleteError):
                    await self.connector._update_balances()
        self.assertEqual(0, self.number_of_requests(BALANCES, POSITIONS))

    async def test_without_trading_no_account_is_needed(self):
        self.dialect.account_classes = []
        self.connector = self.new_connector(trading_required=False)
        self.assertEqual(NetworkStatus.CONNECTED, await self.connector.check_network())
        await self.connector.start_network()
        await self.until(lambda: self.connector.ready and self.ask_price() == 71)
        self.assertEqual(0, self.number_of_requests(BALANCES, POSITIONS))

    async def test_no_log_line_has_the_account_or_another_secret(self):
        self.dialect.access_token = f"FAKE-TOKEN-{secrets.token_hex(8)}"
        self.connector = self.new_connector()
        with self.assertLogs(level=1) as logs:
            self.dialect.account_classes = ["CRYPTO", "CRYPTO"]
            await self.connector.check_network()
            self.dialect.account_classes = ["CRYPTO"]
            for status, code in ((401, "INVALID_TOKEN"), (500, "SYSTEM_ERROR")):
                for path in READS:
                    self.stand_in.refuse_next(path, status, code)
            await self.connector.start_network()
            for _ in range(7):  # three paths with two errors each, one after the other, and one good pass
                await self.one_status_pass()
            await self.until(lambda: self.connector.ready and not self.stand_in._faults)
        text = "\n".join(logs.output)
        for expected in ("lists 2", "HTTP 401", "HTTP 500, code SYSTEM_ERROR"):
            self.assertIn(expected, text)
        values = self.stand_in.secrets()
        self.assertIn(self.dialect.account_id, values)
        self.assertIn(self.dialect.access_token, values)
        for value in values:
            self.assertNotIn(value, text)


class TestRefusedCredentials(WebullConnectorTestCase):
    def is_account_good(self) -> bool:
        return self.connector.status_dict["account_balance"]

    async def test_a_401_names_both_causes_and_says_nothing_about_an_order(self):
        await self.connector._update_balances()
        self.connector.start_tracking_order(
            order_id="A", exchange_order_id="E-1", trading_pair=self.PAIR, trade_type=TradeType.BUY, price=Decimal(70),
            amount=Decimal(1), order_type=OrderType.LIMIT)
        order = self.connector.in_flight_orders["A"]
        for path in (*READS, ORDER):
            for code in ("INVALID_TOKEN", "UNAUTHORIZED", "MADE_UP_CODE"):
                with self.subTest(path=path, code=code):
                    self.assertTrue(self.is_account_good())
                    self.stand_in.refuse_next(path, 401, code)
                    with self.assertRaises(PolledAuthError) as caught:
                        await self.connector._signed_get(path)
                    for cause in ("webull_access_token", "The signature"):
                        self.assertIn(cause, str(caught.exception))
                    self.assertFalse(self.is_account_good())
                    self.assertFalse(
                        self.connector._is_order_not_found_during_status_update_error(caught.exception))
                    await self.connector._handle_update_error_for_active_order(order, caught.exception)
                    self.connector._refused_paths.clear()
        self.assertIs(order, self.connector.in_flight_orders["A"])
        self.assertEqual({}, dict(self.connector._order_tracker._order_not_found_records))

    async def test_it_is_not_ready_while_the_secret_is_refused(self):
        await self.start_until_ready()
        good_secret, self.dialect.app_secret = self.dialect.app_secret, "FAKE-SECRET-another-one"
        await self.one_status_pass()
        self.assertEqual(["account_balance"], self.what_is_not_ready())
        self.assertEqual(Decimal(1000), self.connector.get_balance("USD"))
        self.dialect.app_secret = good_secret
        await self.one_status_pass()
        await self.until(lambda: self.connector.ready)

    async def test_refused_prices_and_rules_keep_it_not_ready_until_they_can_be_read(self):
        await self.read_everything()
        for path, read in (
            (SNAPSHOTS, lambda: self.connector._update_quotes([self.PAIR])),
            (INSTRUMENTS, self.connector._update_trading_rules),
        ):
            with self.subTest(path=path):
                self.stand_in.refuse_next(path, 401, "UNAUTHORIZED")
                with self.assertRaises(PolledAuthError):
                    await read()
                self.assertFalse(self.is_account_good())
                await self.connector._update_balances()  # it works, and changes nothing about that
                self.assertFalse(self.is_account_good())
                await read()
                self.assertTrue(self.is_account_good())

    async def test_a_refusal_of_a_path_that_nobody_polls_ends_when_the_account_can_be_read(self):
        """Otherwise no order would be sent, because one was refused, and nothing would ever end that."""
        await self.connector._update_balances()
        self.stand_in.refuse_next(ORDER, 401, "INVALID_TOKEN")
        with self.assertRaises(PolledAuthError):
            await self.connector._signed_get(ORDER)
        self.stand_in.refuse_next(POSITIONS, 500, "SYSTEM_ERROR")
        with self.assertRaises(PolledRefusalError):
            await self.connector._update_balances()
        self.assertFalse(self.is_account_good())
        await self.connector._update_balances()
        self.assertTrue(self.is_account_good())

    async def test_another_error_says_nothing_about_the_credentials(self):
        await self.connector._update_balances()
        for status, code in (
            (403, "ACCOUNT_ACCESS_DENIED"), (417, "INVALID_PARAMETER"), (429, "TOO_MANY"), (500, "SYSTEM_ERROR"),
        ):
            with self.subTest(status=status):
                self.stand_in.refuse_next(BALANCES, status, code)
                with self.assertRaises(PolledRefusalError) as caught:
                    await self.connector._update_balances()
                self.assertEqual((status, code), (caught.exception.status, caught.exception.code))
                self.assertTrue(self.is_account_good())


class TestTradingRules(WebullConnectorTestCase):
    async def rules_for(self, *instruments: Dict[str, Any]) -> Dict[str, Any]:
        self.dialect.instruments = list(instruments)
        await self.connector._update_trading_rules()
        return self.connector.trading_rules

    async def test_a_rule_has_the_numbers_of_its_instrument(self):
        rules = await self.rules_for(self.dialect.instrument(
            "BTCUSD", min_trade_amt="3.5", max_trade_amt="250000", min_trade_qty="0.002", max_trade_qty="40",
            price_step="0.05", lot_size="0.001"))
        self.assertEqual(["BTC-USD"], list(rules))
        rule = rules["BTC-USD"]
        self.assertEqual(
            [Decimal(text) for text in ("3.5", "250000", "0.002", "40", "0.05", "0.001")],
            [rule.min_notional_size, rule.max_order_value, rule.min_order_size, rule.max_order_size,
             rule.min_price_increment, rule.min_base_amount_increment])
        self.assertFalse(rule.supports_market_orders)
        self.assertEqual(Decimal("1.234"), self.connector.quantize_order_amount("BTC-USD", Decimal("1.23499")))
        self.assertEqual("BTCUSD", await self.connector.exchange_symbol_associated_to_pair("BTC-USD"))

    async def test_the_smallest_order_value_is_never_below_the_one_of_the_documentation(self):
        for min_trade_amt, expected in (("1.0", "2"), ("0", "2"), ("2.0", "2"), ("5", "5")):
            with self.subTest(min_trade_amt=min_trade_amt):
                rules = await self.rules_for(self.dialect.instrument("BTCUSD", min_trade_amt=min_trade_amt))
                self.assertEqual(Decimal(expected), rules["BTC-USD"].min_notional_size)

    async def test_an_instrument_that_is_not_tradable_here_gets_no_rule(self):
        instrument = self.dialect.instrument
        for row in (
            instrument("BTCUSD", status="CO"), instrument("BTCUSD", status="NT"), instrument("BTCUSD", status="oc"),
            instrument("BTCUSD", status=None), instrument("BTCUSD", category="US_STOCK"),
            instrument("BTCUSD", category="us_crypto"), instrument("BTCUSD", category=None), instrument("BTCUSDT"),
            instrument("BTCEUR"), instrument("USD"), instrument(None), instrument(5), instrument("BTCUSD", currency=""),
            instrument("BTCUSD", currency=None), instrument("BTCUSD", currency="EUR"),
        ):
            with self.subTest(row=row):
                rules = await self.rules_for(row, instrument("ETHUSD"))
                self.assertEqual(["ETH-USD"], list(rules))
                self.assertEqual(["ETH-USD"], await self.connector.all_trading_pairs())

    async def test_an_instrument_with_a_number_that_makes_no_sense_gets_no_rule(self):
        for change in (
            {"price_step": "0"}, {"price_step": None}, {"price_step": 0.01}, {"lot_size": "0"}, {"lot_size": "-1"},
            {"lot_size": "NaN"}, {"lot_size": "1E+40"}, {"min_trade_amt": ""}, {"min_trade_qty": "-1"},
            {"max_trade_qty": "0"}, {"max_trade_qty": "many"}, {"max_trade_amt": "Infinity"}, {"max_trade_amt": True},
        ):
            with self.subTest(change=change):
                with self.assertLogs(self.connector.logger(), level="WARNING") as logs:
                    rules = await self.rules_for(
                        self.dialect.instrument("BTCUSD", **change), self.dialect.instrument("ETHUSD"))
                self.assertEqual(["ETH-USD"], list(rules))
                self.assertEqual(1, len(logs.output))
                self.assertIn("1 instruments get no trading rule", logs.output[0])
                self.assertNotIn("BTC", logs.output[0])

    async def test_a_lot_size_that_is_finer_than_the_bot_can_count_is_made_coarser_or_refused(self):
        for lot_size, expected in (
            ("0.5", "0.5"), ("0.00000001", "0.00000001"), ("0.000000001", "0.00000001"), ("0.0000000025", "0.00000001"),
            ("0.000000003", None), ("0.000000015", None),
        ):
            with self.subTest(lot_size=lot_size):
                rules = await self.rules_for(self.dialect.instrument("BTCUSD", lot_size=lot_size))
                steps = [rule.min_base_amount_increment for rule in rules.values()]
                self.assertEqual([] if expected is None else [Decimal(expected)], steps)

    async def test_all_pages_are_read(self):
        self.dialect.page_size = 2
        names = ["AAA", "BBB", "CCC", "DDD", "EEE"]
        rules = await self.rules_for(*(self.dialect.instrument(f"{name}USD") for name in names))
        self.assertEqual([f"{name}-USD" for name in names], list(rules))
        self.assertEqual([
            {"category": "US_CRYPTO"}, {"category": "US_CRYPTO", "pagination_key": self.dialect.page_key(2)},
            {"category": "US_CRYPTO", "pagination_key": self.dialect.page_key(4)},
        ], [request.parameters for request in self.stand_in.requests_for(INSTRUMENTS)])

    async def test_the_rules_stay_if_not_all_pages_can_be_read(self):
        await self.connector._update_trading_rules()
        before = dict(self.connector.trading_rules)
        self.dialect.page_size = 1
        self.dialect.instruments = [self.dialect.instrument("NEWUSD"), self.dialect.instrument("BTCUSD")]
        for fault, error in (
            (lambda: self.stand_in.refuse_next(INSTRUMENTS, 500, "SYSTEM_ERROR"), PolledRefusalError),
            (lambda: self.stand_in.change_next_answer(INSTRUMENTS, data=None), PolledAnswerIncompleteError),
            # The same page again and again.
            (lambda: self.stand_in.change_next_answer(INSTRUMENTS, pagination_key=self.dialect.page_key(1)),
             PolledAnswerIncompleteError),
            (lambda: self.stand_in.change_next_answer(INSTRUMENTS, pagination_key=7), PolledAnswerIncompleteError),
        ):
            with self.subTest(error=error):
                asked = self.number_of_requests(INSTRUMENTS)
                self.stand_in.change_next_answer(INSTRUMENTS)  # the first page is as it has to be
                fault()
                with self.assertRaises(error):
                    await self.connector._update_trading_rules()
                self.assertEqual(asked + 2, self.number_of_requests(INSTRUMENTS))
                self.assertEqual(before, self.connector.trading_rules)
        await self.connector._update_trading_rules()
        self.assertEqual(["NEW-USD", "BTC-USD"], list(self.connector.trading_rules))


class TestBalances(WebullConnectorTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.dialect.instruments = [self.dialect.instrument(f"{name}USD", lot_size="0.001") for name in ("BTC", "ETH")]

    def track(self, order_id: str, trade_type: TradeType, amount: str, filled: str = "0",
              trading_pair: Optional[str] = None) -> InFlightOrder:
        self.connector.start_tracking_order(
            order_id=order_id, exchange_order_id=f"E-{order_id}", trading_pair=trading_pair or self.PAIR,
            trade_type=trade_type, price=Decimal(80), amount=Decimal(amount), order_type=OrderType.LIMIT)
        order = self.connector.in_flight_orders[order_id]
        order.executed_amount_base = Decimal(filled)
        return order

    def balance(self, token: str) -> tuple:
        return self.connector.get_balance(token), self.connector.get_available_balance(token)

    async def test_the_available_money_is_the_lower_one_of_two_amounts(self):
        for cash, frozen, buying_power, available in (
            ("1000.5", "100", "950", "900.5"), ("1000.5", "100", "850.25", "850.25"), ("10", "0", "10", "10"),
        ):
            with self.subTest(frozen=frozen, buying_power=buying_power):
                self.stand_in.change_next_answer(
                    BALANCES, account_currency_assets=[self.dialect.currency(cash, frozen, buying_power)])
                await self.connector._update_balances()
                self.assertEqual((Decimal(cash), Decimal(available)), self.balance("USD"))

    async def test_the_reserve_is_taken_off_the_available_amount(self):
        """2.25 USD at the best bid of 70 are 0.0321..., which is 0.033 in steps of 0.001."""
        for quantity, available in (("3", "2.967"), ("0.034", "0.001"), ("0.033", "0"), ("0.02", "0"), ("0", "0")):
            with self.subTest(quantity=quantity):
                self.stand_in.set_balance("BTC", quantity, quantity)
                await self.read_everything()
                self.assertEqual((Decimal(quantity), Decimal(available)), self.balance("BTC"))
        # At another bid it is another amount: 2.25 USD at 75 are exactly 0.03.
        self.stand_in.set_balance("BTC", 3, 3)
        self.stand_in.set_quote(self.PAIR, 75, 76)
        await self.read_everything()
        self.assertEqual(Decimal("2.97"), self.connector.get_available_balance("BTC"))

    async def test_what_is_left_of_its_own_sells_is_taken_off_too(self):
        self.track("A", TradeType.SELL, "1", filled="0.25")
        self.track("B", TradeType.SELL, "0.5")
        self.track("a buy", TradeType.BUY, "1")
        self.track("another coin", TradeType.SELL, "2", trading_pair=self.OTHER_PAIR)
        await self.read_everything()
        self.assertEqual((Decimal(3), Decimal("1.717")), self.balance("BTC"))
        # One that the tracker calls lost can still rest on the exchange.
        lost = self.track("lost", TradeType.SELL, "0.1")
        self.connector.stop_tracking_order("lost")
        self.connector._order_tracker._lost_orders["lost"] = lost
        await self.read_everything()
        self.assertEqual(Decimal("1.617"), self.connector.get_available_balance("BTC"))
        # More in orders than there is.
        self.track("C", TradeType.SELL, "5")
        await self.read_everything()
        self.assertEqual((Decimal(3), Decimal(0)), self.balance("BTC"))

    async def test_a_sell_that_ends_or_begins_during_the_request_counts(self):
        """The answer can be from before the fill. Without the order in it the same coins would be available twice."""
        await self.read_everything()
        self.track("A", TradeType.SELL, "1")
        ask = self.connector._signed_get

        async def ask_while_the_orders_change(path_url: str, **params):
            answer = await ask(path_url, **params)
            if path_url == POSITIONS:
                self.connector.stop_tracking_order("A")
                self.track("B", TradeType.SELL, "0.5")
            return answer

        with patch.object(self.connector, "_signed_get", ask_while_the_orders_change):
            await self.connector._update_balances()
        self.assertEqual(Decimal("1.467"), self.connector.get_available_balance("BTC"))
        await self.connector._update_balances()
        self.assertEqual(Decimal("2.467"), self.connector.get_available_balance("BTC"))

    async def test_nothing_of_a_coin_is_available_without_a_rule_and_a_good_price(self):
        nothing, something = (Decimal(3), Decimal(0)), (Decimal(3), Decimal("2.967"))
        await self.connector._update_balances()
        self.assertEqual(nothing, self.balance("BTC"))
        await self.connector._update_trading_rules()
        await self.connector._update_balances()
        self.assertEqual(nothing, self.balance("BTC"))
        await self.read_everything()
        self.assertEqual(something, self.balance("BTC"))
        for module, name in ((polled_constants, "PRICE_MAX_AGE"), (CONSTANTS, "WEBULL_QUOTE_MAX_AGE")):
            with self.subTest(name), patch.object(module, name, -1.0):  # each price is too old
                await self.connector._update_balances()
                self.assertEqual(nothing, self.balance("BTC"))
        await self.connector._update_balances()
        self.assertEqual(something, self.balance("BTC"))
        self.dialect.instruments[0]["status"] = "CO"
        await self.read_everything()
        self.assertEqual(nothing, self.balance("BTC"))

    async def test_an_answer_that_cannot_be_read_changes_no_balance(self):
        await self.read_everything()
        self.stand_in.set_balance("BTC", 9, 9)
        usd = self.dialect.currency(1, 0, 1)
        for path, change in (
            (BALANCES, {"account_currency_assets": None}), (BALANCES, {"account_currency_assets": []}),
            (BALANCES, {"account_currency_assets": [usd, usd]}),
            (BALANCES, {"account_currency_assets": [{**usd, "currency": "EUR"}]}),
            (BALANCES, {"account_currency_assets": [{**usd, "cash_balance": None}]}),
            (BALANCES, {"account_currency_assets": [{**usd, "frozen_amount": None}]}),
            (BALANCES, {"account_currency_assets": [{**usd, "buying_power": "a lot"}]}),
            (POSITIONS, {"quantity": None}), (POSITIONS, {"quantity": 1.5}), (POSITIONS, {"quantity": "NaN"}),
            (POSITIONS, {"symbol": "BTC"}), (POSITIONS, {"symbol": None}), (POSITIONS, {"currency": "EUR"}),
            (POSITIONS, {"symbol": "USDUSD"}),
        ):
            with self.subTest(path=path, change=change):
                self.stand_in.change_next_answer(path, **change)
                with self.assertRaises(PolledAnswerIncompleteError):
                    await self.connector._update_balances()
                self.assertEqual((Decimal(1000), Decimal(900)), self.balance("USD"))
                self.assertEqual((Decimal(3), Decimal("2.967")), self.balance("BTC"))
        self.stand_in.set_balance("ETH", 1, 1)
        self.stand_in.change_next_answer(POSITIONS, symbol="BTCUSD")  # both of them
        with self.assertRaises(PolledAnswerIncompleteError):
            await self.connector._update_balances()
        await self.connector._update_balances()
        self.assertEqual({"USD": Decimal(1000), "BTC": Decimal(9), "ETH": Decimal(1)}, self.connector.get_all_balances())

    async def test_a_position_that_is_no_coin_is_left_out(self):
        self.stand_in.change_next_answer(POSITIONS, instrument_type="EQUITY")
        await self.connector._update_balances()
        self.assertEqual({"USD": Decimal(1000)}, self.connector.get_all_balances())

    async def test_the_balances_alone_can_be_read_without_a_start(self):
        for _ in range(2):
            await self.connector._update_balances()
        self.assertEqual({"USD": Decimal(1000), "BTC": Decimal(3)}, self.connector.get_all_balances())
        self.assertEqual(
            [ACCOUNTS, BALANCES, POSITIONS, BALANCES, POSITIONS], [request.path for request in self.stand_in.requests])


class TestWhatTheConnectorSays(WebullConnectorTestCase):
    async def test_the_attributes_are_the_ones_of_the_plan(self):
        self.assertEqual(
            ("webull", 5.0, True, True, True, True),
            (self.connector.name, WebullExchange.ORDER_POLL_INTERVAL, WebullExchange.ORDER_BOOK_IS_BEST_PRICES_ONLY,
             WebullExchange.MARKET_DATA_NEEDS_KEYS, WebullExchange.ONLY_NOT_FOUND_LOSES_AN_ORDER,
             WebullExchange.RECOGNIZES_NOT_FOUND_ORDERS))
        self.assertEqual([OrderType.LIMIT], self.connector.supported_order_types())
        self.assertEqual(
            tuple(Decimal(text) for text in ("2", "2", "0.25", "60")),
            (CONSTANTS.WEBULL_MIN_ORDER_USD, CONSTANTS.WEBULL_MIN_REMAINING_USD, CONSTANTS.WEBULL_RESIDUAL_MARGIN,
             Decimal(CONSTANTS.WEBULL_QUOTE_MAX_AGE)))

    async def test_only_the_documented_answer_means_that_an_order_is_not_there(self):
        is_not_found = self.connector._is_order_not_found_during_status_update_error
        with self.assertRaises(PolledRefusalError) as caught:
            await self.connector._signed_get(ORDER, account_id=self.dialect.account_id, client_order_id="never-placed")
        self.assertTrue(is_not_found(caught.exception))
        self.assertFalse(self.connector._is_order_not_found_during_cancelation_error(caught.exception))
        code, message = CONSTANTS.WEBULL_NOT_FOUND_CODE, CONSTANTS.WEBULL_NOT_FOUND_MESSAGE
        for error in (
            PolledRefusalError(404, code, message), PolledRefusalError(417, "ANOTHER_CODE", message),
            PolledRefusalError(417, code, "Another text."), PolledAuthError(message), IOError(message),
            asyncio.TimeoutError(),
        ):
            self.assertFalse(is_not_found(error), error)

    async def test_an_order_is_refused_here_and_nothing_is_sent(self):
        await self.read_everything()
        asked = len(self.stand_in.requests)
        for place, order_type in (
            (self.connector.buy, OrderType.LIMIT), (self.connector.sell, OrderType.LIMIT),
            (self.connector.buy, OrderType.MARKET),
        ):
            with self.subTest(place=place.__name__, order_type=order_type):
                order_id = place(self.PAIR, Decimal(1), order_type, Decimal(70))
                await self.until(lambda: self.connector._order_tracker.fetch_cached_order(order_id) is not None)
                order = self.connector._order_tracker.fetch_cached_order(order_id)
                self.assertEqual(OrderState.FAILED, order.current_state)
        self.assertEqual({}, self.connector.in_flight_orders)
        self.assertEqual(asked, len(self.stand_in.requests))

    async def test_the_fee_is_the_estimate_of_the_settings(self):
        estimate = self.patch(WebullExchange, "estimate_fee_pct", return_value=Decimal("0.01"))
        fee = self.connector.get_fee("BTC", "USD", OrderType.LIMIT, TradeType.SELL, Decimal(1), Decimal(70))
        self.assertEqual(Decimal("0.01"), fee.percent)
        estimate.assert_called_once_with(False)
