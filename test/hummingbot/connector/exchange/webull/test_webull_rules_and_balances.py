"""What the connector for Webull reads: the account, the trading rules and the balances. It talks to the stand-in exchange."""

import asyncio
import importlib.util
import os
import secrets
import sys
import tempfile
import time
from decimal import Decimal
from test.hummingbot.connector.exchange.webull.webull_dialect import WebullDialect
from test.hummingbot.connector.utilities.polled_exchange.polled_stand_in import PolledStandIn
from test.isolated_asyncio_wrapper_test_case import IsolatedAsyncioWrapperTestCase
from types import SimpleNamespace
from typing import Any, Callable, Dict, List, Optional
from unittest.mock import AsyncMock, patch

import aiohttp
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from hummingbot.client.config.client_config_map import MarketDataCollectionConfigMap
from hummingbot.client.config.trade_fee_schema_loader import TradeFeeSchemaLoader
from hummingbot.client.settings import AllConnectorSettings, ConnectorSetting, ConnectorType
from hummingbot.connector.exchange.webull import webull_constants as CONSTANTS
from hummingbot.connector.exchange.webull.webull_exchange import WebullExchange
from hummingbot.connector.exchange.webull.webull_web_utils import SentOnceConnections
from hummingbot.connector.markets_recorder import MarketsRecorder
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
from hummingbot.core.event.event_logger import EventLogger
from hummingbot.core.event.events import MarketEvent, MarketOrderFailureEvent
from hummingbot.core.network_iterator import NetworkStatus
from hummingbot.model import HummingbotBase

ACCOUNTS, BALANCES = WebullDialect.ACCOUNTS_PATH, WebullDialect.BALANCES_PATH
POSITIONS, INSTRUMENTS = WebullDialect.POSITIONS_PATH, WebullDialect.INSTRUMENTS_PATH
SNAPSHOTS, ORDER = WebullDialect.SNAPSHOTS_PATH, WebullDialect.ORDER_PATH
READS = (ACCOUNTS, BALANCES, POSITIONS, INSTRUMENTS, SNAPSHOTS)

BUDGETS = CONSTANTS.RATE_LIMITS  # the real ones. The tests ask without waiting, but for one

UTILS_TEXT = """from decimal import Decimal

from hummingbot.core.data_type.trade_fee import TradeFeeSchema

DEFAULT_FEES = TradeFeeSchema(
    maker_percent_fee_decimal=Decimal("0.01"), taker_percent_fee_decimal=Decimal("0.01"))
"""


class WebullConnectorTestCase(IsolatedAsyncioWrapperTestCase):
    """A stand-in for Webull with two coins and some money, and the connector that talks to it."""

    PAIR = "BTC-USD"
    OTHER_PAIR = "ETH-USD"
    UTILS = "hummingbot.connector.exchange.webull.webull_utils"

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
        self.patch(SentOnceConnections, "_instance", None)
        self.patch(OrderBookTracker, "_sleep", AsyncMock())
        self.patch(WebullExchange, "QUOTE_POLL_INTERVAL", 0.05)
        self.patch(WebullExchange, "BALANCE_POLL_INTERVAL", 0.0)  # each status pass asks for the balances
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

    def add_to_the_settings(self):
        """
        With a fee of 1 percent, as the last phase will add it, until the end of the test. A connector reads DEFAULT_FEES from
        the file of the module when it is made.
        """
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = os.path.join(folder.name, "webull_utils.py")
        with open(path, "w") as file:
            file.write(UTILS_TEXT)
        spec = importlib.util.spec_from_file_location(self.UTILS, path)
        utils = sys.modules[self.UTILS] = importlib.util.module_from_spec(spec)
        self.addCleanup(sys.modules.pop, self.UTILS, None)
        spec.loader.exec_module(utils)
        settings, before = AllConnectorSettings.get_connector_settings(), {}
        if "webull" in settings:
            before["webull"] = settings["webull"]
        settings["webull"] = ConnectorSetting(
            name="webull", type=ConnectorType.Exchange, example_pair=self.PAIR, centralised=True, use_ethereum_wallet=False,
            trade_fee_schema=utils.DEFAULT_FEES, config_keys=None, is_sub_domain=False, parent_name=None,
            domain_parameter=None, use_eth_gas_lookup=False)

        def take_back():
            del settings["webull"]
            settings.update(before)

        self.addCleanup(take_back)

    def list_coins(self, number: int) -> List[str]:
        """Webull lists this many other coins from now on. The best bid of each one is its place in the list, from 1 on."""
        names = [f"C{index}" for index in range(1, number + 1)]
        self.dialect.instruments = [self.dialect.instrument(f"{name}USD") for name in names]
        for bid, name in enumerate(names, start=1):
            self.stand_in.set_quote(f"{name}-USD", bid, bid + 1)
        return [f"{name}-USD" for name in names]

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

    async def pass_until_ready(self):
        """
        Refused credentials are good again only with balances that were asked for after the refusal. So one that comes when
        the first pass has asked already takes another pass.
        """
        for _ in range(20):
            await self.one_status_pass()
            end = time.monotonic() + 1
            while not self.connector.ready and time.monotonic() < end:
                await asyncio.sleep(0.01)
            if self.connector.ready:
                return
        self.fail(f"It never got ready: {self.what_is_not_ready()}")

    async def start_until_ready(self):
        """Ready after one status pass, as each start without a fault has to be, and with a price for each pair."""
        await self.connector.start_network()
        await self.one_status_pass()
        await self.until(lambda: self.connector.ready)
        await self.until(lambda: self.ask_price() == 71 and self.ask_price(self.OTHER_PAIR) == 6)

    async def update_quotes(self, trading_pairs: List[str]):
        """
        As if each quote were older than the time between two polls: the connector asks for no other ones. Never two of these
        at the same time, because each one puts the time back that it has found.
        """
        with patch.object(WebullExchange, "QUOTE_POLL_INTERVAL", -1.0):
            await self.connector._update_quotes(trading_pairs)

    async def read_everything(self):
        """Once, without the loops that ask again and again."""
        await self.connector._update_trading_rules()
        await self.update_quotes([self.PAIR, self.OTHER_PAIR])
        await self.connector._update_balances()

    def hold_back(self, path: str, is_first_only: bool = False) -> tuple:
        """
        The answers for this path, or only the first one, go on only after the second event. The first event says that one
        has come. The connector has not looked at it by then. It asks like that until the end of the test.
        """
        ask, has_come, may_go_on = self.connector._api_get, asyncio.Event(), asyncio.Event()

        async def ask_and_wait(path_url: str, **kwargs):
            answer = await ask(path_url=path_url, **kwargs)
            if path_url == path and not (is_first_only and has_come.is_set()):
                has_come.set()
                await may_go_on.wait()
            return answer

        self.patch(self.connector, "_api_get", ask_and_wait)
        return has_come, may_go_on

    def ask_price(self, trading_pair: Optional[str] = None) -> Decimal:
        return self.connector.get_price(trading_pair or self.PAIR, True)

    def number_of_requests(self, *paths: str) -> int:
        return sum(len(self.stand_in.requests_for(path)) for path in paths)

    def listen_to_orders(self) -> EventLogger:
        """Has every event about an order from now on, for as long as the test holds it."""
        events = EventLogger()
        for tag in (
            MarketEvent.OrderFailure, MarketEvent.OrderCancelled, MarketEvent.OrderFilled, MarketEvent.BuyOrderCreated,
            MarketEvent.SellOrderCreated, MarketEvent.BuyOrderCompleted, MarketEvent.SellOrderCompleted,
        ):
            self.connector.add_listener(tag, events)
        return events

    def what_is_not_ready(self) -> List[str]:
        return sorted(name for name, is_ready in self.connector.status_dict.items() if not is_ready)

    def what_is_known(self) -> tuple:
        """Everything that an answer can change."""
        return (
            self.connector._is_account_confirmed, self.connector.get_all_balances(), dict(self.connector.trading_rules),
            self.connector.trading_pair_symbol_map_ready(), dict(self.connector._last_quotes),
            self.connector._is_account_refused)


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
        for path in (ACCOUNTS, BALANCES, POSITIONS, INSTRUMENTS):  # nothing was asked for a second time
            self.assertEqual(1, self.number_of_requests(path), path)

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
                # The account comes first, so nothing else has been read either.
                await self.until(lambda: self.what_is_not_ready() == [
                    "account_balance", "symbols_mapping_initialized", "trading_rule_initialized", "user_stream_initialized"])
                self.assertFalse(self.connector.ready)
                self.assertEqual({}, self.connector.get_all_balances())
                self.assertEqual({ACCOUNTS}, {request.path for request in self.stand_in.requests})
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

    async def ready_after_a_start(self):
        """The network check starts the network here."""
        await self.until(lambda: self.connector.order_book_tracker.ready)
        await self.one_status_pass()
        await self.until(lambda: self.connector.ready)

    async def test_another_list_ends_nothing_while_the_network_runs_and_counts_at_the_next_start(self):
        """The orders of the connector are in the account that was found first. So it never asks for another one."""
        account_id = self.dialect.account_id
        self.connector.check_network_interval = 0.05
        self.connector.check_network_timeout = 20.0
        checks = asyncio.ensure_future(self.connector._check_network_loop())
        try:
            await self.ready_after_a_start()
            self.dialect.account_classes = ["CRYPTO", "CRYPTO"]
            asked = self.number_of_requests(ACCOUNTS)
            await self.until(lambda: self.number_of_requests(ACCOUNTS) > asked + 3)
            await self.one_status_pass()
            self.assertEqual(NetworkStatus.CONNECTED, self.connector.network_status)
            self.assertTrue(self.connector.ready)
            with self.assertLogs(self.connector.logger(), level="ERROR") as logs:
                self.stand_in.refuse_next(ACCOUNTS, 500, "SYSTEM_ERROR")
                await self.until(lambda: any("Webull lists 2." in line for line in logs.output))
                self.dialect.account_id, self.dialect.account_classes = "FAKE-ACCOUNT-another-one", ["CRYPTO"]
                await self.until(lambda: any("another crypto account" in line for line in logs.output))
                asked = self.number_of_requests(ACCOUNTS)
                await self.until(lambda: self.number_of_requests(ACCOUNTS) > asked + 3)
                self.assertEqual(NetworkStatus.NOT_CONNECTED, self.connector.network_status)
                self.assertFalse(self.connector.ready)
            for value in (account_id, "FAKE-ACCOUNT"):
                self.assertNotIn(value, "\n".join(logs.output))
            self.dialect.account_id = account_id
            await self.ready_after_a_start()
        finally:
            checks.cancel()
            await asyncio.gather(checks, return_exceptions=True)
        asked_for = self.stand_in.requests_for(BALANCES) + self.stand_in.requests_for(POSITIONS)
        self.assertEqual({account_id}, {request.parameters["account_id"] for request in asked_for})

    async def test_a_start_reads_the_account_again_also_without_a_network_check(self):
        await self.start_until_ready()
        await self.connector.stop_network()
        self.dialect.account_classes = ["CRYPTO", "CRYPTO"]
        await self.connector.start_network()
        await self.one_status_pass()
        await self.until(lambda: self.connector.order_book_tracker.ready)
        # The trading rules and the balances from before are still there.
        self.assertEqual(["account_balance", "user_stream_initialized"], self.what_is_not_ready())
        self.dialect.account_classes = ["CRYPTO"]
        await self.one_status_pass()
        await self.until(lambda: self.connector.ready)

    async def test_a_start_uses_no_list_of_accounts_but_the_one_of_the_network_check_right_before(self):
        async def after_the_balances_alone():
            await self.connector._update_balances()

        async def after_another_start():
            self.assertEqual(NetworkStatus.CONNECTED, await self.connector.check_network())
            await self.start_until_ready()

        async def after_a_check_that_is_long_ago():
            self.assertEqual(NetworkStatus.CONNECTED, await self.connector.check_network())
            self.connector.check_network_interval = 0.0

        for what_came_before in (after_the_balances_alone, after_another_start, after_a_check_that_is_long_ago):
            with self.subTest(what_came_before=what_came_before.__name__):
                self.dialect.account_classes = ["CRYPTO"]
                self.connector = self.new_connector()
                await what_came_before()
                # The account from before is still there, and its balances can be read.
                self.dialect.account_classes = ["CRYPTO", "CRYPTO"]
                asked = self.number_of_requests(ACCOUNTS)
                await self.connector.start_network()
                await self.one_status_pass()
                await self.until(lambda: self.connector.order_book_tracker.ready)
                self.assertLess(asked, self.number_of_requests(ACCOUNTS))
                self.assertIn("account_balance", self.what_is_not_ready())
                self.assertFalse(self.connector.ready)
                self.dialect.account_classes = ["CRYPTO"]
                await self.one_status_pass()
                await self.until(lambda: self.connector.ready)
                await self.connector.stop_network()

    async def test_a_new_start_is_not_ready_with_the_balances_from_before(self):
        await self.start_until_ready()
        await self.connector.stop_network()
        self.stand_in.set_balance("BTC", 1, 1)
        self.stand_in.refuse_next(BALANCES, 500, "SYSTEM_ERROR")
        self.stand_in.refuse_next(POSITIONS, 500, "SYSTEM_ERROR")
        self.assertEqual(NetworkStatus.CONNECTED, await self.connector.check_network())
        await self.connector.start_network()
        for _ in range(3):  # before the first pass, and after each of the two that fail
            await self.until(lambda: self.what_is_not_ready() == ["user_stream_initialized"])
            self.assertEqual(Decimal(3), self.connector.get_balance("BTC"))
            await self.one_status_pass()
        await self.until(lambda: self.connector.ready)
        self.assertEqual(Decimal(1), self.connector.get_balance("BTC"))

    async def test_balances_that_were_asked_for_before_a_start_do_not_count_for_it(self):
        """
        Somebody reads them alone. The network stops and starts again before the answer goes on, which is an error then. The
        balances stay what they were until an answer comes that was asked for after the start.
        """
        await self.start_until_ready()
        before = self.connector.balance_generation("BTC")
        self.assertIsNotNone(before)
        self.patch(self.connector, "_time", return_value=before + 1)
        asked = self.number_of_requests(POSITIONS)
        self.stand_in.set_balance("BTC", 9, 9)
        has_come, may_go_on = self.hold_back(POSITIONS)
        reading = asyncio.ensure_future(self.connector._update_balances())
        await asyncio.wait_for(has_come.wait(), timeout=20)
        self.stand_in.set_balance("BTC", 1, 1)
        await self.connector.stop_network()
        self.assertEqual(NetworkStatus.CONNECTED, await self.connector.check_network())
        await self.connector.start_network()
        may_go_on.set()
        with self.assertRaises(ConnectionError):
            await asyncio.wait_for(reading, timeout=20)
        await self.until(lambda: self.connector.order_book_tracker.ready)
        self.assertEqual(["user_stream_initialized"], self.what_is_not_ready())
        self.assertEqual(Decimal(3), self.connector.get_balance("BTC"))
        self.assertEqual(before, self.connector.balance_generation("BTC"))
        self.assertEqual(asked + 1, self.number_of_requests(POSITIONS))
        await self.one_status_pass()
        await self.until(lambda: self.connector.ready)
        self.assertEqual(Decimal(1), self.connector.get_balance("BTC"))
        self.assertEqual(before + 1, self.connector.balance_generation("BTC"))

    async def test_a_list_of_accounts_that_was_asked_for_before_a_stop_confirms_nothing_after_it(self):
        has_come, may_go_on = self.hold_back(ACCOUNTS)
        reading = asyncio.ensure_future(self.connector._update_balances())
        await asyncio.wait_for(has_come.wait(), timeout=20)
        await self.connector.stop_network()
        may_go_on.set()
        with self.assertRaises(ConnectionError):
            await asyncio.wait_for(reading, timeout=20)
        self.assertEqual([ACCOUNTS], [request.path for request in self.stand_in.requests])
        await self.connector._update_balances()  # so it asks for the list once more
        self.assertEqual(
            [ACCOUNTS, ACCOUNTS, BALANCES, POSITIONS], [request.path for request in self.stand_in.requests])

    async def test_a_network_check_that_began_before_a_stop_does_not_count_after_it(self):
        """There was one crypto account in its list. By the next start there are two."""
        has_come, may_go_on = self.hold_back(ACCOUNTS)
        checking = asyncio.ensure_future(self.connector.check_network())
        await asyncio.wait_for(has_come.wait(), timeout=20)
        await self.connector.stop_network()
        self.dialect.account_classes = ["CRYPTO", "CRYPTO"]
        may_go_on.set()
        self.assertEqual(NetworkStatus.NOT_CONNECTED, await asyncio.wait_for(checking, timeout=20))
        await self.connector.start_network()
        await self.one_status_pass()
        await self.until(lambda: self.connector.order_book_tracker.ready)
        self.assertLess(1, self.number_of_requests(ACCOUNTS))
        self.assertIn("account_balance", self.what_is_not_ready())
        self.assertEqual({ACCOUNTS}, {request.path for request in self.stand_in.requests})
        self.dialect.account_classes = ["CRYPTO"]
        await self.one_status_pass()
        await self.until(lambda: self.connector.ready)

    async def test_an_answer_that_was_asked_for_before_a_stop_changes_nothing_after_it(self):
        """Somebody outside the network asks. The stop comes when one answer is there, also if another request would follow."""
        self.dialect.page_size = 1  # so the rules need two requests
        for path, name, arguments in (
            (ACCOUNTS, "_update_balances", ()), (BALANCES, "_update_balances", ()), (POSITIONS, "_update_balances", ()),
            (ACCOUNTS, "_update_trading_rules", ()), (INSTRUMENTS, "_update_trading_rules", ()),
            (INSTRUMENTS, "all_trading_pairs", ()), (SNAPSHOTS, "get_last_traded_prices", ([self.PAIR],)),
            (INSTRUMENTS, "get_last_traded_prices", ([self.PAIR],)),  # nobody has read the rules, so it needs the symbols
        ):
            with self.subTest(path=path, name=name):
                self.connector = self.new_connector()
                has_come, may_go_on = self.hold_back(path)
                reading = asyncio.ensure_future(getattr(self.connector, name)(*arguments))
                await asyncio.wait_for(has_come.wait(), timeout=20)
                asked = len(self.stand_in.requests)
                self.assertEqual(path, self.stand_in.requests[-1].path)
                await self.connector.stop_network()
                known = self.what_is_known()
                may_go_on.set()
                if name == "all_trading_pairs":  # it only logs an error
                    self.assertEqual([], await asyncio.wait_for(reading, timeout=20))
                else:
                    with self.assertRaises(ConnectionError):
                        await asyncio.wait_for(reading, timeout=20)
                await asyncio.sleep(0.1)  # long enough for another request
                self.assertEqual(asked, len(self.stand_in.requests))
                self.assertEqual(known, self.what_is_known())
                await getattr(self.connector, name)(*arguments)  # the next one who asks is not concerned
                self.assertNotEqual(known, self.what_is_known())

    async def test_who_waits_over_a_stop_for_the_balances_of_another_one_asks_for_nothing_after_it(self):
        """Two ask before the stop, and the second one waits for the first one. Its request would be a new one after the stop."""
        self.patch(WebullExchange, "BALANCE_POLL_INTERVAL", 3600.0)
        for path in (ACCOUNTS, BALANCES, POSITIONS):
            with self.subTest(path=path):
                self.stand_in.set_balance("BTC", 3, 3)
                self.connector = self.new_connector()
                has_come, may_go_on = self.hold_back(path, is_first_only=True)
                reading = [asyncio.ensure_future(self.connector._update_balances()) for _ in range(2)]
                await asyncio.wait_for(has_come.wait(), timeout=20)
                await self.connector.stop_network()
                known, asked = self.what_is_known(), len(self.stand_in.requests)
                may_go_on.set()
                results = await asyncio.wait_for(asyncio.gather(*reading, return_exceptions=True), timeout=20)
                self.assertEqual([ConnectionError] * 2, [type(result) for result in results])
                await asyncio.sleep(0.1)  # long enough for another request
                self.assertEqual(asked, len(self.stand_in.requests))
                self.assertEqual(known, self.what_is_known())
                self.stand_in.set_balance("BTC", 1, 1)
                await self.connector._update_balances()  # the next one who asks gets new ones at once
                self.assertEqual(Decimal(1), self.connector.get_balance("BTC"))

    async def test_a_read_that_waits_for_its_budget_goes_out_after_a_stop_and_changes_nothing(self):
        """Somebody outside the network has asked, and it is only a read. Refused credentials are such a result too."""
        def read_balances():
            return self.connector._update_balances()

        def read_prices():
            return self.update_quotes([self.PAIR])

        for path, read, is_refused in (
            (POSITIONS, read_balances, False), (POSITIONS, read_balances, True),
            (SNAPSHOTS, read_prices, False), (SNAPSHOTS, read_prices, True),
        ):
            with self.subTest(path=path, is_refused=is_refused):
                self.patch(CONSTANTS, "RATE_LIMITS", [
                    RateLimit(limit_id=budget.limit_id, limit=1 if budget.limit_id == path else 1000, time_interval=1.5)
                    for budget in BUDGETS])
                self.connector = self.new_connector()
                await read()
                asked = self.number_of_requests(path)
                reading = asyncio.ensure_future(read())
                await asyncio.sleep(0.3)  # it has its turn, and waits
                self.assertEqual(asked, self.number_of_requests(path))
                await self.connector.stop_network()
                if is_refused:
                    self.stand_in.refuse_next(path, 401, "INVALID_TOKEN")
                known = self.what_is_known()
                with self.assertRaises(ConnectionError):
                    await asyncio.wait_for(reading, timeout=20)
                self.assertEqual(asked + 1, self.number_of_requests(path))
                self.assertEqual(known, self.what_is_known())

    async def test_a_crypto_account_without_an_id_is_none(self):
        for account_id in ("", None, 5):
            with self.subTest(account_id=account_id):
                self.stand_in.change_next_answer(ACCOUNTS, account_id=account_id)
                with self.assertRaises(PolledAnswerIncompleteError):
                    await self.connector._update_balances()
        self.assertEqual(0, self.number_of_requests(BALANCES, POSITIONS))

    async def test_without_trading_the_account_is_needed_too(self):
        self.dialect.account_classes = []
        self.connector = self.new_connector(trading_required=False)
        self.assertEqual(NetworkStatus.NOT_CONNECTED, await self.connector.check_network())
        # The market data provider starts it like this, without a check.
        with self.assertLogs(self.connector.logger(), level=1) as logs:
            await self.connector.start_network()
            await self.until(lambda: any("Webull lists 0." in line for line in logs.output))
        await self.until(lambda: self.connector.order_book_tracker.ready)
        self.assertFalse(self.connector.ready)
        self.assertTrue(self.ask_price().is_nan())
        self.assertEqual({ACCOUNTS}, {request.path for request in self.stand_in.requests})
        self.dialect.account_classes = ["CRYPTO"]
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
            await self.until(lambda: not self.stand_in._faults)
            await self.pass_until_ready()
        text = "\n".join(logs.output)
        for expected in ("lists 2", "HTTP 401", "HTTP 500, code SYSTEM_ERROR"):
            self.assertIn(expected, text)
        values = self.stand_in.secrets()
        self.assertIn(self.dialect.account_id, values)
        self.assertIn(self.dialect.access_token, values)
        for value in values:
            self.assertNotIn(value, text)


class TestRefusedCredentials(WebullConnectorTestCase):
    """
    Whatever was refused, the base class ends it with the first good balances that were asked for after it, and only so. Good
    prices or good rules never end it, also not without trading.
    """

    def is_account_good(self) -> bool:
        return self.connector.status_dict["account_balance"]

    async def assert_only_the_balances_end_it(self):
        self.assertFalse(self.is_account_good())
        await self.connector._update_balances()
        self.assertTrue(self.is_account_good())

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
                    self.assertFalse(
                        self.connector._is_order_not_found_during_status_update_error(caught.exception))
                    await self.connector._handle_update_error_for_active_order(order, caught.exception)
                    await self.assert_only_the_balances_end_it()
        self.assertIs(order, self.connector.in_flight_orders["A"])
        self.assertEqual({}, dict(self.connector._order_tracker._order_not_found_records))

    async def test_it_is_not_ready_while_the_secret_is_refused(self):
        await self.start_until_ready()
        good_secret, self.dialect.app_secret = self.dialect.app_secret, "FAKE-SECRET-another-one"
        await self.one_status_pass()
        self.assertEqual(["account_balance"], self.what_is_not_ready())
        self.assertEqual(Decimal(1000), self.connector.get_balance("USD"))
        self.dialect.app_secret = good_secret
        await self.pass_until_ready()

    async def test_refused_prices_and_rules_keep_it_not_ready_until_the_next_good_balances(self):
        await self.read_everything()
        for path, read in (
            (SNAPSHOTS, lambda: self.update_quotes([self.PAIR, self.OTHER_PAIR])),
            (INSTRUMENTS, self.connector._update_trading_rules),
        ):
            with self.subTest(path=path):
                self.stand_in.refuse_next(path, 401, "UNAUTHORIZED")
                with self.assertRaises(PolledAuthError):
                    await read()
                self.assertFalse(self.is_account_good())
                await read()  # it works, and changes nothing about that
                await self.assert_only_the_balances_end_it()

    async def test_without_trading_good_prices_do_not_end_a_refusal_either(self):
        """No loop asks for the balances then. So the refusal goes on until somebody does, and the prices go on too."""
        self.connector = self.new_connector(trading_required=False)
        await self.connector.start_network()
        await self.until(lambda: self.connector.ready and self.ask_price() == 71)
        self.stand_in.refuse_next(SNAPSHOTS, 401, "UNAUTHORIZED")
        await self.until(lambda: not self.connector.ready)
        self.stand_in.set_quote(self.PAIR, 72, 73)
        await self.until(lambda: self.ask_price() == 73)
        self.assertEqual(["account_balance"], self.what_is_not_ready())
        self.assertEqual(0, self.number_of_requests(BALANCES, POSITIONS))
        await self.assert_only_the_balances_end_it()
        self.assertTrue(self.connector.ready)

    async def test_a_refusal_counts_also_if_its_text_never_comes(self):
        """The HTTP status says it all. So whoever asked hears of it at once, and not by a timeout."""
        await self.read_everything()
        self.patch(polled_constants, "QUOTE_REQUEST_TIMEOUT", 60.0)
        self.patch(WebullExchange, "ORDER_POLL_INTERVAL", 120.0)  # the balances may take half of it
        for path, read in (
            (SNAPSHOTS, lambda: self.update_quotes([self.PAIR])),
            (BALANCES, self.connector._update_balances), (POSITIONS, self.connector._update_balances),
        ):
            with self.subTest(path=path):
                self.assertTrue(self.is_account_good())
                self.stand_in.refuse_next(path, 401, "INVALID_TOKEN", has_body=False)
                with self.assertRaises(PolledAuthError):
                    await asyncio.wait_for(read(), timeout=20)
                await self.assert_only_the_balances_end_it()

    async def test_a_refusal_of_the_second_page_or_request_counts_too(self):
        """All 21 coins need two pages of instruments, and two requests for their prices."""
        pairs = self.list_coins(21)
        self.dialect.page_size = 20
        self.connector = self.new_connector(pairs)
        await self.connector._update_trading_rules()
        await self.connector._update_balances()
        for path, read in (
            (INSTRUMENTS, self.connector._update_trading_rules), (SNAPSHOTS, lambda: self.update_quotes(pairs)),
        ):
            with self.subTest(path=path):
                self.assertTrue(self.is_account_good())
                asked = self.number_of_requests(path)
                for status, error in ((401, PolledAuthError), (500, PolledRefusalError)):
                    self.stand_in.change_next_answer(path)  # the first one of the two is as it has to be
                    self.stand_in.refuse_next(path, status, "ANY_CODE")
                    with self.assertRaises(error):
                        await read()
                    self.assertFalse(self.is_account_good())
                await read()
                self.assertEqual(asked + 6, self.number_of_requests(path))
                await self.assert_only_the_balances_end_it()

    async def test_a_good_answer_for_some_pairs_does_not_end_the_refusal_of_the_prices(self):
        """Somebody asks for a single price between two polls, the second request of which has a problem."""
        pairs = self.list_coins(21)
        self.connector = self.new_connector(pairs)
        await self.connector._update_trading_rules()
        await self.connector._update_balances()
        for status, error in ((401, PolledAuthError), (500, PolledRefusalError)):
            self.stand_in.change_next_answer(SNAPSHOTS)  # the first request of the poll is as it has to be
            self.stand_in.refuse_next(SNAPSHOTS, status, "ANY_CODE")
            with self.assertRaises(error):
                await self.update_quotes(pairs)
            self.assertFalse(self.is_account_good())
            await self.update_quotes(pairs[:1])
            self.assertFalse(self.is_account_good())
        await self.update_quotes(pairs[20:])  # the only one that is still missing
        await self.assert_only_the_balances_end_it()

    async def test_a_refusal_of_many_prices_stays_also_if_each_of_them_could_be_read_since(self):
        """21 pairs are asked for at once, and only the first one is a pair of the connector."""
        pairs = self.list_coins(21)
        self.connector = self.new_connector(pairs[:1])
        await self.connector._update_trading_rules()
        await self.connector._update_balances()
        for refused_request in (1, 2):
            with self.subTest(refused_request=refused_request):
                self.assertTrue(self.is_account_good())
                for _ in range(1, refused_request):
                    self.stand_in.change_next_answer(SNAPSHOTS)  # it is as it has to be
                self.stand_in.refuse_next(SNAPSHOTS, 401, "UNAUTHORIZED")
                with self.assertRaises(PolledAuthError):
                    await self.update_quotes(pairs)
                self.stand_in.change_next_answer(SNAPSHOTS)
                self.stand_in.refuse_next(SNAPSHOTS, 500, "SYSTEM_ERROR")
                with self.assertRaises(PolledRefusalError):
                    await self.update_quotes(pairs)
                self.assertFalse(self.is_account_good())
                await self.update_quotes(pairs[:1])
                self.assertFalse(self.is_account_good())
                await self.update_quotes(pairs[20:])  # the only one that is still missing
                await self.assert_only_the_balances_end_it()

    async def test_an_answer_that_does_not_name_a_refused_pair_does_not_end_the_refusal(self):
        """The second request for the 21 pairs was refused. Then it gets HTTP 200, but nothing about its only pair."""
        pairs = self.list_coins(21)
        self.connector = self.new_connector(pairs)
        await self.connector._update_trading_rules()
        await self.connector._update_balances()
        self.stand_in.change_next_answer(SNAPSHOTS)  # the first one of the two is as it has to be
        self.stand_in.refuse_next(SNAPSHOTS, 401, "UNAUTHORIZED")
        with self.assertRaises(PolledAuthError):
            await self.update_quotes(pairs)
        for name, make_fault in (
            ("no row", lambda: self.stand_in.truncate_next_list(SNAPSHOTS)),
            ("another symbol", lambda: self.stand_in.change_next_answer(SNAPSHOTS, symbol="MADEUPUSD")),
            ("no symbol", lambda: self.stand_in.change_next_answer(SNAPSHOTS, symbol=None)),
        ):
            with self.subTest(name):
                self.stand_in.change_next_answer(SNAPSHOTS)
                make_fault()
                asked = self.number_of_requests(SNAPSHOTS)
                await self.update_quotes(pairs)
                self.assertEqual(asked + 2, self.number_of_requests(SNAPSHOTS))
                self.assertFalse(self.is_account_good())
        # Neither does one that names it, with prices that are not good.
        self.stand_in.change_next_answer(SNAPSHOTS, bid=None)
        await self.update_quotes(pairs[20:])
        self.assertIsNone(self.connector._last_good_quote(pairs[20]))
        await self.assert_only_the_balances_end_it()

    async def test_a_refusal_stays_for_the_one_pair_that_an_answer_leaves_out(self):
        await self.read_everything()
        both = [self.PAIR, self.OTHER_PAIR]
        self.stand_in.refuse_next(SNAPSHOTS, 401, "UNAUTHORIZED")
        with self.assertRaises(PolledAuthError):
            await self.update_quotes(both)
        quote = self.stand_in.quotes.pop(self.OTHER_PAIR)
        await self.update_quotes(both)
        self.assertFalse(self.is_account_good())
        self.stand_in.quotes[self.OTHER_PAIR] = quote
        await self.update_quotes([self.PAIR])
        self.assertFalse(self.is_account_good())
        await self.update_quotes([self.OTHER_PAIR])
        await self.assert_only_the_balances_end_it()

    async def test_a_refusal_for_a_pair_that_is_none_of_the_connector_ends_without_asking_for_it_again(self):
        """Maybe nobody else ever asks for it again. The connector gets ready all the same."""
        self.connector = self.new_connector([self.PAIR])
        await self.connector._update_trading_rules()
        await self.connector._update_balances()
        self.stand_in.refuse_next(SNAPSHOTS, 401, "UNAUTHORIZED")
        with self.assertRaises(PolledAuthError):
            await self.connector.get_last_traded_prices([self.OTHER_PAIR])
        await self.update_quotes([self.PAIR])
        self.assertFalse(self.is_account_good())
        asked = self.number_of_requests(SNAPSHOTS)
        await self.connector.start_network()
        await self.pass_until_ready()
        await self.until(lambda: self.number_of_requests(SNAPSHOTS) > asked + 3)
        polls = [request.parameters["symbols"] for request in self.stand_in.requests_for(SNAPSHOTS)[asked:]]
        self.assertEqual({"BTCUSD"}, set(polls))

    async def test_without_pairs_of_its_own_the_refusal_ends_with_the_balances_too(self):
        self.connector._trading_pairs.clear()
        await self.read_everything()
        self.stand_in.refuse_next(SNAPSHOTS, 401, "UNAUTHORIZED")
        with self.assertRaises(PolledAuthError):
            await self.update_quotes([self.OTHER_PAIR])
        await self.update_quotes([self.PAIR])
        self.assertFalse(self.is_account_good())
        await self.update_quotes([self.OTHER_PAIR])
        await self.assert_only_the_balances_end_it()

    async def test_a_refused_pair_that_webull_no_longer_lists_does_not_keep_the_refusal(self):
        await self.read_everything()
        self.stand_in.refuse_next(SNAPSHOTS, 401, "UNAUTHORIZED")
        with self.assertRaises(PolledAuthError):
            await self.update_quotes([self.PAIR, self.OTHER_PAIR])
        self.dialect.instruments = [self.dialect.instrument("BTCUSD")]
        await self.connector._update_trading_rules()
        self.assertFalse(self.is_account_good())
        await self.update_quotes([self.PAIR, self.OTHER_PAIR])
        await self.assert_only_the_balances_end_it()

    async def test_a_refusal_of_the_rules_stays_after_a_page_with_a_null_for_the_next_one(self):
        await self.read_everything()
        self.stand_in.refuse_next(INSTRUMENTS, 401, "UNAUTHORIZED")
        with self.assertRaises(PolledAuthError):
            await self.connector._update_trading_rules()
        self.stand_in.change_next_answer(INSTRUMENTS, pagination_key=None)
        with self.assertRaises(PolledAnswerIncompleteError):
            await self.connector._update_trading_rules()
        self.assertFalse(self.is_account_good())
        await self.connector._update_trading_rules()
        await self.assert_only_the_balances_end_it()

    async def test_a_refusal_of_the_prices_stays_if_nothing_was_asked(self):
        """For pairs that Webull does not list no request is sent. So nothing shows that the credentials are good."""
        await self.read_everything()
        self.stand_in.refuse_next(SNAPSHOTS, 401, "UNAUTHORIZED")
        with self.assertRaises(PolledAuthError):
            await self.update_quotes([self.PAIR])
        asked = self.number_of_requests(SNAPSHOTS)
        for pairs in (["NONE-USD"], []):
            with self.subTest(pairs=pairs):
                await self.update_quotes(pairs)
                self.assertFalse(self.is_account_good())
        self.assertEqual(asked, self.number_of_requests(SNAPSHOTS))
        await self.update_quotes(["NONE-USD", self.PAIR, self.OTHER_PAIR])
        self.assertEqual(asked + 1, self.number_of_requests(SNAPSHOTS))
        await self.assert_only_the_balances_end_it()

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
        # One that comes while the account is read: that answer can be from before it.
        ask = self.connector._signed_get

        async def ask_and_then_have_an_order_refused(path_url: str, **params):
            answer = await ask(path_url, **params)
            if path_url == POSITIONS:
                self.stand_in.refuse_next(ORDER, 401, "INVALID_TOKEN")
                with self.assertRaises(PolledAuthError):
                    await ask(ORDER)
            return answer

        with patch.object(self.connector, "_signed_get", ask_and_then_have_an_order_refused):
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
            instrument("BTCEUR", currency="EUR"),  # these two fit together, but it is not traded for USD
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

    async def test_only_a_missing_key_is_the_end_of_the_pages(self):
        await self.connector._update_trading_rules()
        before = dict(self.connector.trading_rules)
        self.dialect.page_size = 1
        self.dialect.instruments = [self.dialect.instrument("NEWUSD"), self.dialect.instrument("BTCUSD")]
        for key in (None, False, 0, "", [], {}, True, 7, ["MADE-UP"]):
            with self.subTest(key=key):
                self.stand_in.change_next_answer(INSTRUMENTS, pagination_key=key)  # of the first page
                with self.assertRaises(PolledAnswerIncompleteError):
                    await self.connector._update_trading_rules()
                self.assertEqual(before, self.connector.trading_rules)
                self.assertEqual(["BTC-USD", "ETH-USD"], await self.connector.all_trading_pairs())
        await self.connector._update_trading_rules()
        self.assertEqual(["NEW-USD", "BTC-USD"], list(self.connector.trading_rules))

    async def test_symbols_that_were_asked_for_before_a_stop_do_not_count_after_it(self):
        """Nobody has read the rules here. Webull no longer lists one of the two coins when the answer goes on."""
        has_come, may_go_on = self.hold_back(INSTRUMENTS)
        reading = asyncio.ensure_future(self.connector.all_trading_pairs())
        await asyncio.wait_for(has_come.wait(), timeout=20)
        await self.connector.stop_network()
        self.dialect.instruments = [self.dialect.instrument("ETHUSD")]
        may_go_on.set()
        self.assertEqual([], await asyncio.wait_for(reading, timeout=20))
        self.assertFalse(self.connector.trading_pair_symbol_map_ready())
        self.assertEqual([self.OTHER_PAIR], await self.connector.all_trading_pairs())

    async def test_symbols_that_come_after_those_of_newer_rules_do_not_replace_them(self):
        """
        By the time that this answer goes on, newer rules have come: with a start, or without a stop in between. They have one
        of the two coins, or none that can be traded.
        """
        for is_started, status, newer in (
            (True, "OC", [self.OTHER_PAIR]), (False, "OC", [self.OTHER_PAIR]), (True, "CO", []), (False, "CO", []),
        ):
            with self.subTest(is_started=is_started, status=status):
                self.dialect.instruments = [self.dialect.instrument("BTCUSD"), self.dialect.instrument("ETHUSD")]
                self.connector, asked = self.new_connector(), self.number_of_requests(INSTRUMENTS)
                has_come, may_go_on = self.hold_back(INSTRUMENTS, is_first_only=True)
                reading = asyncio.ensure_future(self.connector.all_trading_pairs())
                await asyncio.wait_for(has_come.wait(), timeout=20)
                self.dialect.instruments = [self.dialect.instrument("ETHUSD", status=status)]
                if is_started:
                    await self.connector.start_network()
                    await self.until(lambda: self.connector._has_read_rules)
                else:
                    await self.connector._update_trading_rules()
                self.assertFalse(reading.done())
                may_go_on.set()
                self.assertEqual(newer, await asyncio.wait_for(reading, timeout=20))
                self.assertEqual(newer, await self.connector.all_trading_pairs())
                self.assertEqual(newer, list(self.connector.trading_rules))
                self.assertEqual(asked + 2, self.number_of_requests(INSTRUMENTS))
                await self.connector.stop_network()

    async def test_after_rules_without_a_coin_only_the_next_rules_ask_for_the_symbols(self):
        """Otherwise each poll of the prices would list all instruments, and the budget for that is small."""
        self.dialect.instruments = [self.dialect.instrument("BTCUSD", status="CO")]
        await self.connector._update_trading_rules()
        for _ in range(3):
            self.assertEqual([], await self.connector.all_trading_pairs())
            await self.connector._update_quotes([self.PAIR])
        self.assertEqual((1, 0), (self.number_of_requests(INSTRUMENTS), self.number_of_requests(SNAPSHOTS)))
        self.dialect.instruments = [self.dialect.instrument("BTCUSD")]
        await self.connector._update_trading_rules()
        self.assertEqual([self.PAIR], await self.connector.all_trading_pairs())
        await self.connector._update_quotes([self.PAIR])
        self.assertEqual([self.PAIR], list(self.connector._last_quotes))


class TestBalances(WebullConnectorTestCase):
    """
    The orders are placed by the base class, which saves each one with what it holds. The request that places an order is made
    up here, and Webull answers it at once. The settings know Webull with a fee of 1 percent.
    """

    async def asyncSetUp(self):
        self.add_to_the_settings()
        await super().asyncSetUp()
        self.dialect.instruments = [self.dialect.instrument(f"{name}USD", lot_size="0.001") for name in ("BTC", "ETH")]
        self.patch(WebullExchange, "_send_order", AsyncMock(side_effect=lambda order: f"E-{order.client_order_id}"))
        self.patch(MarketsRecorder, "_shared_instance", None)  # another test can have left one
        engine = create_engine("sqlite:///:memory:")
        self.addCleanup(engine.dispose)
        HummingbotBase.metadata.create_all(engine)
        self.sql = SimpleNamespace(get_new_session=lambda: Session(bind=engine))
        self.start_recorder()

    def start_recorder(self):
        """No order is sent that could not be saved."""
        self.recorder = MarketsRecorder(
            sql=self.sql, markets=[self.connector], config_file_path="webull.yml", strategy_name="webull",
            market_data_collection=MarketDataCollectionConfigMap(market_data_collection_enabled=False))
        self.recorder.start()
        self.connector._set_current_timestamp(self.now)

    async def place(self, trade_type: TradeType, amount: str, trading_pair: Optional[str] = None) -> InFlightOrder:
        """The order is open when this returns."""
        place = self.connector.sell if trade_type is TradeType.SELL else self.connector.buy
        orders = self.connector._order_tracker
        order_id = place(trading_pair or self.PAIR, Decimal(amount), OrderType.LIMIT, Decimal(80))
        await self.until(lambda: order_id in orders.all_orders and not orders.all_orders[order_id].is_pending_create)
        order = orders.all_orders[order_id]
        self.assertEqual(OrderState.OPEN, order.current_state)
        return order

    def balance(self, token: str) -> tuple:
        return self.connector.get_balance(token), self.connector.get_available_balance(token)

    async def test_only_a_complete_read_publishes_its_start_time(self):
        generation = self.connector.balance_generation
        self.assertIsNone(generation("BTC"))
        self.assertIsNone(generation("ETH"))
        clock = self.patch(self.connector, "_time", return_value=10.25)
        arrived, release = self.hold_back(POSITIONS, is_first_only=True)
        reading = asyncio.create_task(self.connector._update_balances())
        await asyncio.wait_for(arrived.wait(), timeout=5)
        clock.return_value = 20.5
        self.assertIsNone(generation("USD"))
        release.set()
        await reading
        self.assertEqual((10.25, 10.25), (generation("BTC"), generation("USD")))
        self.assertEqual(0, self.connector.get_balance("ETH"))
        self.assertEqual(10.25, generation("ETH"))
        self.stand_in.refuse_next(POSITIONS, 500, "SYSTEM_ERROR")
        with self.assertRaises(PolledRefusalError):
            await self.connector._update_balances()
        self.assertEqual((10.25, 10.25), (generation("BTC"), generation("USD")))
        self.assertEqual(3, self.connector.get_balance("BTC"))
        self.assertEqual(10.25, generation("ETH"))
        await self.connector._update_balances()
        self.assertEqual((20.5, 20.5), (generation("BTC"), generation("USD")))
        self.assertEqual(20.5, generation("ETH"))
        asked = len(self.stand_in.requests)
        self.assertFalse(getattr(self.connector, "SELL_FEE_CAN_BE_IN_BASE", False))
        self.assertEqual(Decimal("0.01"), self.connector.buy_reserve_rate(self.PAIR))
        self.assertIsNone(self.connector.unsellable_amount(self.PAIR))  # no rule or price yet
        self.assertEqual(asked, len(self.stand_in.requests))
        del self.stand_in.balances["BTC"]
        clock.return_value = 21.0
        await self.connector._update_balances()
        self.assertEqual(0, self.connector.get_balance("BTC"))
        self.assertEqual(21.0, generation("BTC"))

    async def test_the_available_money_is_the_lower_one_of_two_amounts(self):
        for cash, frozen, buying_power, available in (
            ("1000.5", "100", "950", "900.5"), ("1000.5", "100", "850.25", "850.25"), ("10", "0", "10", "10"),
        ):
            with self.subTest(frozen=frozen, buying_power=buying_power):
                self.stand_in.change_next_answer(
                    BALANCES, account_currency_assets=[self.dialect.currency(cash, frozen, buying_power)])
                await self.connector._update_balances()
                self.assertEqual((Decimal(cash), Decimal(available)), self.balance("USD"))

    async def test_without_frozen_amount_the_difference_is_frozen(self):
        for cash, buying in (("100.50", "72.25"), ("250", "250"), ("300", "0")):
            usd = self.dialect.currency(cash, 0, buying)
            del usd["frozen_amount"]
            self.stand_in.change_next_answer(BALANCES, account_currency_assets=[usd])
            await self.connector._update_balances()
            self.assertEqual((Decimal(cash), Decimal(buying)), self.balance("USD"))
        self.stand_in.change_next_answer(
            BALANCES, account_currency_assets=[{"currency": "USD", "cash_balance": "100", "buying_power": "101"}])
        with self.assertRaises(PolledAnswerIncompleteError):
            await self.connector._update_balances()
        self.assertEqual((Decimal(300), Decimal(0)), self.balance("USD"))

    async def test_the_reserve_is_taken_off_the_available_amount(self):
        """2.25 USD at the best bid of 70 are 0.0321..., which is 0.033 in steps of 0.001."""
        for quantity, available in (("3", "2.967"), ("0.034", "0.001"), ("0.033", "0"), ("0.02", "0"), ("0", "0")):
            with self.subTest(quantity=quantity):
                self.stand_in.set_balance("BTC", quantity, quantity)
                await self.read_everything()
                self.assertEqual((Decimal(quantity), Decimal(available)), self.balance("BTC"))
                self.assertEqual(Decimal(quantity) - Decimal(available), self.connector.unsellable_amount(self.PAIR))
        # At another bid it is another amount: 2.25 USD at 75 are exactly 0.03.
        self.stand_in.set_balance("BTC", 3, 3)
        self.stand_in.set_quote(self.PAIR, 75, 76)
        await self.read_everything()
        self.assertEqual(Decimal("2.97"), self.connector.get_available_balance("BTC"))
        self.assertEqual(Decimal("0.03"), self.connector.unsellable_amount(self.PAIR))

    async def test_the_reserve_follows_the_best_bid_without_a_new_answer_about_the_balances(self):
        def assert_available(amount: str):
            self.assertEqual(Decimal(amount), self.connector.available_balances["BTC"])
            self.assertEqual((Decimal(3), Decimal(amount)), self.balance("BTC"))
            self.assertEqual((Decimal(1000), Decimal(900)), self.balance("USD"))

        await self.read_everything()
        assert_available("2.967")
        asked = self.number_of_requests(BALANCES, POSITIONS)
        for bid, available in ((75, "2.97"), (45, "2.95"), (1, "0.75"), ("0.5", "0"), (70, "2.967")):
            with self.subTest(bid=bid):
                self.stand_in.set_quote(self.PAIR, bid, 76)
                await self.update_quotes([self.PAIR])
                assert_available(available)
        for module, name in ((polled_constants, "PRICE_MAX_AGE"), (CONSTANTS, "WEBULL_QUOTE_MAX_AGE")):
            with self.subTest(name):
                with patch.object(module, name, -1.0):  # each price is too old
                    assert_available("0")
                    self.assertIsNone(self.connector.unsellable_amount(self.PAIR))
                assert_available("2.967")
        self.dialect.instruments[0]["status"] = "CO"
        await self.connector._update_trading_rules()
        assert_available("0")
        self.assertEqual(asked, self.number_of_requests(BALANCES, POSITIONS))

    async def test_what_is_left_of_its_own_sells_is_taken_off_too(self):
        self.stand_in.set_balance("ETH", 3, 3)
        await self.read_everything()
        partly_filled = await self.place(TradeType.SELL, "1")
        await self.place(TradeType.SELL, "0.5")
        await self.place(TradeType.BUY, "1")
        await self.place(TradeType.SELL, "2", trading_pair=self.OTHER_PAIR)
        partly_filled.executed_amount_base = Decimal("0.25")
        for _ in range(3):  # no answer ends that while the orders are open
            await self.read_everything()
            self.assertEqual((Decimal(3), Decimal("1.717")), self.balance("BTC"))
        # One that the exchange no longer shows can still rest there.
        for _ in range(5):
            await self.connector._order_tracker.process_order_not_found(partly_filled.client_order_id)
        await self.read_everything()
        self.assertEqual((Decimal(3), Decimal("1.717")), self.balance("BTC"))
        # More in orders than there is.
        self.stand_in.set_balance("BTC", 1, 1)
        await self.read_everything()
        self.assertEqual((Decimal(1), Decimal(0)), self.balance("BTC"))

    async def test_a_new_sell_does_not_get_what_other_sells_or_the_reserve_need(self):
        """Of the 3 coins 2.967 can be sold."""
        await self.read_everything()
        await self.place(TradeType.SELL, "2")
        await self.connector._update_balances()
        events = self.listen_to_orders()
        order_id = self.connector.sell(self.PAIR, Decimal("0.968"), OrderType.LIMIT, Decimal(80))
        await self.until(lambda: events.event_log)
        self.assertEqual(
            [(MarketOrderFailureEvent, order_id)], [(type(event), event.order_id) for event in events.event_log])
        self.assertIn("The available balance of BTC is lower", events.event_log[0].error_message)
        await self.place(TradeType.SELL, "0.967")
        self.assertEqual((Decimal(3), Decimal(0)), self.balance("BTC"))

    async def test_a_sell_that_ends_or_begins_during_the_request_counts(self):
        """The answer can be from before the fill. Without the order in it the same coins would be available twice."""
        await self.read_everything()
        order = await self.place(TradeType.SELL, "1")
        ask = self.connector._signed_get

        async def ask_while_the_orders_change(path_url: str, **params):
            answer = await ask(path_url, **params)
            if path_url == POSITIONS:
                self.connector.stop_tracking_order(order.client_order_id)
                await self.place(TradeType.SELL, "0.5")
            return answer

        with patch.object(self.connector, "_signed_get", ask_while_the_orders_change):
            await self.connector._update_balances()
        self.assertEqual(Decimal("1.467"), self.connector.get_available_balance("BTC"))
        await self.connector._update_balances()
        self.assertEqual(Decimal("2.467"), self.connector.get_available_balance("BTC"))

    async def test_a_sell_that_begins_and_ends_during_the_request_counts_too(self):
        await self.read_everything()
        ask, orders = self.connector._signed_get, []

        async def ask_while_an_order_comes_and_goes(path_url: str, **params):
            if path_url == BALANCES:
                orders.append(await self.place(TradeType.SELL, "0.5"))
            answer = await ask(path_url, **params)
            if path_url == POSITIONS:
                self.connector.stop_tracking_order(orders[0].client_order_id)
            return answer

        with patch.object(self.connector, "_signed_get", ask_while_an_order_comes_and_goes):
            await self.connector._update_balances()
        self.assertEqual(Decimal("2.467"), self.connector.get_available_balance("BTC"))
        await self.connector._update_balances()
        self.assertEqual(Decimal("2.967"), self.connector.get_available_balance("BTC"))

    async def test_what_a_sell_fills_during_the_request_stays_held_until_the_next_answer(self):
        """The answer can be from before that fill, and has the coins that were sold in it then."""
        await self.read_everything()
        order = await self.place(TradeType.SELL, "1")
        order.executed_amount_base = Decimal("0.25")
        ask = self.connector._signed_get

        async def ask_while_it_fills(path_url: str, **params):
            answer = await ask(path_url, **params)
            if path_url == POSITIONS:
                order.executed_amount_base = Decimal("0.75")
            return answer

        with patch.object(self.connector, "_signed_get", ask_while_it_fills):
            await self.connector._update_balances()
        self.assertEqual((Decimal(3), Decimal("2.217")), self.balance("BTC"))  # all but the 0.25 from before is held
        await self.connector._update_balances()
        self.assertEqual((Decimal(3), Decimal("2.717")), self.balance("BTC"))

    async def test_what_a_sell_fills_before_the_positions_are_asked_for_counts_once(self):
        """They have that fill already. It counts only together with them, so not after an answer that cannot be used."""
        await self.read_everything()
        for has_ended in (False, True):  # the order, with a part that never fills, before the positions are asked for
            with self.subTest(has_ended=has_ended):
                self.stand_in.set_balance("BTC", 3, 3)
                await self.connector._update_balances()
                order = await self.place(TradeType.SELL, "1")
                ask = self.connector._signed_get

                async def ask_while_it_fills(path_url: str, **params):
                    answer = await ask(path_url, **params)
                    if path_url == BALANCES:
                        order.executed_amount_base += Decimal("0.3")
                        quantity = 3 - order.executed_amount_base
                        self.stand_in.set_balance("BTC", quantity, quantity)
                        if has_ended and quantity < Decimal("2.5"):
                            self.connector.stop_tracking_order(order.client_order_id)
                    return answer

                with patch.object(self.connector, "_signed_get", ask_while_it_fills):
                    self.stand_in.refuse_next(POSITIONS, 500, "SYSTEM_ERROR")
                    with self.assertRaises(PolledRefusalError):
                        await self.connector._update_balances()
                    self.assertEqual((Decimal(3), Decimal("1.967")), self.balance("BTC"))
                    await self.connector._update_balances()
                self.assertEqual((Decimal("2.4"), Decimal("1.967")), self.balance("BTC"))  # 0.4 of the order is left
                if not has_ended:
                    self.connector.stop_tracking_order(order.client_order_id)
                await self.connector._update_balances()
                self.assertEqual((Decimal("2.4"), Decimal("2.367")), self.balance("BTC"))

    async def test_an_order_that_somebody_registers_in_the_tracker_gets_no_hold(self):
        """
        Nobody does that with a spot connector of this bot. An order gets its hold when it is placed here or comes back. So it
        does not matter whether Webull has named this one, or does so later.
        """
        await self.read_everything()
        unknown = polled_constants.UNKNOWN_EXCHANGE_ORDER_ID
        for trade_type in (TradeType.SELL, TradeType.BUY):
            for number, exchange_order_id in enumerate((None, "", unknown, f"E-{trade_type.name}-3")):
                with self.subTest(trade_type=trade_type, exchange_order_id=exchange_order_id):
                    order_id = f"{trade_type.name}-{number}"
                    self.connector.start_tracking_order(
                        order_id=order_id, exchange_order_id=exchange_order_id, trading_pair=self.PAIR,
                        trade_type=trade_type, price=Decimal(80), amount=Decimal(1), order_type=OrderType.LIMIT)
                    for is_named in (False, True):
                        if is_named:
                            self.connector._enter_exchange_order_id(order_id, f"E-{order_id}")
                        for _ in range(2):  # before the next answer about the balances and after it
                            self.assertEqual((Decimal(3), Decimal("2.967")), self.balance("BTC"))
                            self.assertEqual((Decimal(1000), Decimal(900)), self.balance("USD"))
                            await self.connector._update_balances()
        self.assertEqual(8, len(self.connector.in_flight_orders))

    async def test_a_partly_filled_sell_is_held_after_a_restart_until_an_answer_from_after_its_end(self):
        await self.read_everything()
        order_id = (await self.place(TradeType.SELL, "1")).client_order_id
        saved_states = self.connector.tracking_states
        self.connector = self.new_connector()
        self.start_recorder()
        self.connector.restore_tracking_states(saved_states)
        await self.read_everything()
        self.assertEqual((Decimal(3), Decimal("1.967")), self.balance("BTC"))
        self.connector.in_flight_orders[order_id].executed_amount_base = Decimal("0.4")
        self.assertEqual((Decimal(3), Decimal("1.967")), self.balance("BTC"))
        await self.connector._update_balances()
        self.assertEqual((Decimal(3), Decimal("2.367")), self.balance("BTC"))
        # What it has sold at its end can still be in the last answer.
        self.connector.stop_tracking_order(order_id)
        self.assertEqual((Decimal(3), Decimal("2.367")), self.balance("BTC"))
        await self.connector._update_balances()
        self.assertEqual((Decimal(3), Decimal("2.967")), self.balance("BTC"))

    async def test_an_order_with_an_unknown_outcome_is_held_also_after_a_restart(self):
        """The balances may know it or not. So its hold goes on until Webull has named it, and that of a sell until its end."""
        def assert_held(usd: str, btc: str):
            self.assertEqual((Decimal(1000), Decimal(usd)), self.balance("USD"))
            self.assertEqual((Decimal(3), Decimal(btc)), self.balance("BTC"))

        await self.read_everything()
        assert_held("900", "2.967")
        with patch.object(WebullExchange, "_send_order", AsyncMock(side_effect=ConnectionError())):
            sell, buy = await self.place(TradeType.SELL, "1"), await self.place(TradeType.BUY, "2")
        self.assertEqual({polled_constants.UNKNOWN_EXCHANGE_ORDER_ID}, {sell.exchange_order_id, buy.exchange_order_id})
        saved_states = self.connector.tracking_states
        for is_restored in (False, True):
            with self.subTest(is_restored=is_restored):
                if is_restored:
                    self.connector = self.new_connector()
                    self.start_recorder()
                    self.connector.restore_tracking_states(saved_states)
                    await self.read_everything()
                for _ in range(2):
                    assert_held("738.4", "1.967")  # the buy costs 160 USD and the fee of 1 %
                    await self.connector._update_balances()
                for order in (sell, buy):
                    self.connector._enter_exchange_order_id(order.client_order_id, f"E-{order.client_order_id}")
                assert_held("738.4", "1.967")
                await self.connector._update_balances()
                assert_held("900", "1.967")
                self.connector.stop_tracking_order(sell.client_order_id)
                assert_held("900", "1.967")
                await self.connector._update_balances()
                assert_held("900", "2.967")

    async def test_a_buy_whose_fee_nobody_knows_takes_the_money_and_not_the_coins(self):
        """
        It comes back with an unknown outcome, and the settings have no fee any more. Nobody knows what it costs, so no money
        is available. But the balances can be read, and the coins can be sold. It was saved with a hold or without one.
        """
        await self.read_everything()
        with patch.object(WebullExchange, "_send_order", AsyncMock(side_effect=ConnectionError())):
            with_a_hold = (await self.place(TradeType.BUY, "2")).client_order_id
        states = {with_a_hold: self.connector.tracking_states[with_a_hold]}
        self.connector = self.new_connector()
        self.start_recorder()
        self.connector.start_tracking_order(
            order_id="without-a-hold", exchange_order_id=None, trading_pair=self.PAIR, trade_type=TradeType.BUY,
            price=Decimal(80), amount=Decimal(2), order_type=OrderType.LIMIT)
        states["without-a-hold"] = self.connector.tracking_states["without-a-hold"]
        settings = AllConnectorSettings.get_connector_settings()
        for order_id, saved_order in states.items():
            for limits in (None, {"webull": {"USD": Decimal(500), "BTC": Decimal(2)}}):
                with self.subTest(order_id=order_id, limits=limits), patch.dict(settings):
                    del settings["webull"]
                    self.connector = self.new_connector(balance_asset_limit=limits)
                    self.start_recorder()
                    self.connector.restore_tracking_states({order_id: saved_order})
                    self.assertEqual([order_id], list(self.connector.in_flight_orders))
                    await self.read_everything()
                    coins = Decimal("2.967") if limits is None else Decimal(2)
                    for _ in range(2):  # no answer ends that while the outcome is unknown
                        self.assertEqual((Decimal(1000), Decimal(0)), self.balance("USD"))
                        self.assertEqual((Decimal(3), coins), self.balance("BTC"))
                        self.assertEqual(
                            {"USD": Decimal(0), "BTC": Decimal("2.967")}, self.connector.available_balances)
                        await self.connector._update_balances()
                    with self.assertRaisesRegex(Exception, "webull does not exist"):  # nobody gets a made-up fee
                        self.connector.get_fee("BTC", "USD", OrderType.LIMIT, TradeType.BUY, Decimal(1), Decimal(70))
                    self.assertIsNone(self.connector.buy_reserve_rate(self.PAIR))
                    # No new order is accepted before that. The answer is that Webull does not have it, which ends nothing.
                    await self.connector._update_order_status()
                    self.assertEqual([order_id], list(self.connector.in_flight_orders))
                    self.assertEqual((Decimal(1000), Decimal(0)), self.balance("USD"))
                    events = self.listen_to_orders()
                    refused = self.connector.buy(self.PAIR, Decimal("0.1"), OrderType.LIMIT, Decimal(70))
                    await self.until(lambda: events.event_log)
                    self.assertEqual(
                        [(MarketOrderFailureEvent, refused)], [(type(event), event.order_id) for event in events.event_log])
                    self.assertIn("The available balance of USD is lower", events.event_log[0].error_message)
                    await self.place(TradeType.SELL, "1")
                    self.assertEqual((Decimal(3), coins - 1), self.balance("BTC"))
                    self.connector._enter_exchange_order_id(order_id, f"E-{order_id}")
                    await self.connector._update_balances()
                    self.assertEqual({"USD": Decimal(900), "BTC": Decimal("1.967")}, self.connector.available_balances)

    async def test_a_restored_buy_with_a_saved_hold_lets_every_balance_be_asked_for_while_the_fees_cannot_be_loaded(self):
        """They could be loaded when the connector was made. The error comes later, and goes again."""
        await self.read_everything()
        with patch.object(WebullExchange, "_send_order", AsyncMock(side_effect=ConnectionError())):
            order_id = (await self.place(TradeType.BUY, "2")).client_order_id
        saved_states = self.connector.tracking_states
        self.connector = self.new_connector()
        self.start_recorder()
        self.connector.restore_tracking_states(saved_states)
        await self.read_everything()
        self.assertEqual({order_id: ("USD", Decimal("161.6"))}, self.connector._holds)
        self.assertEqual({"USD": Decimal("738.4"), "BTC": Decimal("2.967")}, self.connector.available_balances)
        with patch.object(TradeFeeSchemaLoader, "configured_schema_for_exchange", side_effect=Exception("made up")):
            with self.assertRaisesRegex(Exception, "made up"):
                self.connector.get_fee("BTC", "USD", OrderType.LIMIT, TradeType.BUY, Decimal(1), Decimal(70))
            for _ in range(2):
                self.assertEqual({"USD": Decimal(0), "BTC": Decimal("2.967")}, self.connector.available_balances)
                self.assertEqual((Decimal(1000), Decimal(0)), self.balance("USD"))
                self.assertEqual((Decimal(3), Decimal("2.967")), self.balance("BTC"))
                await self.connector._update_balances()
        self.assertEqual({order_id: ("USD", Decimal("161.6"))}, self.connector._holds)
        self.assertEqual((Decimal(1000), Decimal("738.4")), self.balance("USD"))

    async def test_after_a_stop_the_balances_are_asked_for_at_once_and_a_hold_ends_only_by_them(self):
        """The interval is not over at the next start. And an answer from before the stop ends no hold."""
        self.patch(WebullExchange, "BALANCE_POLL_INTERVAL", 3600.0)
        await self.read_everything()
        self.connector.stop_tracking_order((await self.place(TradeType.SELL, "1")).client_order_id)
        has_come, may_go_on = self.hold_back(POSITIONS)
        reading = asyncio.ensure_future(self.connector._update_balances())
        await asyncio.wait_for(has_come.wait(), timeout=20)
        await self.connector.stop_network()
        may_go_on.set()
        with self.assertRaises(ConnectionError):
            await asyncio.wait_for(reading, timeout=20)
        self.assertEqual((Decimal(3), Decimal("1.967")), self.balance("BTC"))
        await self.start_until_ready()
        self.assertEqual((Decimal(3), Decimal("2.967")), self.balance("BTC"))
        self.stand_in.set_balance("BTC", 1, 1)
        await self.connector._update_balances()
        self.assertEqual(Decimal(3), self.connector.get_balance("BTC"))  # the next request is not due yet
        await self.connector.stop_network()
        await self.start_until_ready()
        self.assertEqual(Decimal(1), self.connector.get_balance("BTC"))

    async def test_who_asks_after_a_stop_gets_new_balances_also_without_a_start(self):
        """The interval is not over. The balances from before the stop, or its error, are no answer to that."""
        self.patch(WebullExchange, "BALANCE_POLL_INTERVAL", 3600.0)
        await self.connector._update_balances()
        self.stand_in.set_balance("BTC", 2, 2)
        await self.connector._update_balances()
        self.assertEqual(Decimal(3), self.connector.get_balance("BTC"))  # the next request is not due yet
        await self.connector.stop_network()
        await self.connector._update_balances()
        self.assertEqual(Decimal(2), self.connector.get_balance("BTC"))
        # The next stop comes during a request, which fails because of it.
        await self.connector.stop_network()
        has_come, may_go_on = self.hold_back(POSITIONS, is_first_only=True)
        reading = asyncio.ensure_future(self.connector._update_balances())
        await asyncio.wait_for(has_come.wait(), timeout=20)
        await self.connector.stop_network()
        self.stand_in.set_balance("BTC", 1, 1)
        may_go_on.set()
        with self.assertRaises(ConnectionError):
            await asyncio.wait_for(reading, timeout=20)
        self.assertEqual(Decimal(2), self.connector.get_balance("BTC"))
        await self.connector._update_balances()
        self.assertEqual(Decimal(1), self.connector.get_balance("BTC"))

    async def test_a_hold_that_can_end_during_a_request_leads_to_one_more_without_a_pass(self):
        """The answer can be from before Webull had the second order. No pass comes here, and the interval is not over."""
        self.patch(WebullExchange, "BALANCE_POLL_INTERVAL", 3600.0)
        await self.start_until_ready()
        self.patch(WebullExchange, "ORDER_POLL_INTERVAL", 120.0)  # the balances may take half of it
        asked = self.number_of_requests(POSITIONS)
        has_come, may_go_on = self.hold_back(POSITIONS)
        await self.place(TradeType.BUY, "1")
        await asyncio.wait_for(has_come.wait(), timeout=20)
        await self.place(TradeType.BUY, "1")
        self.assertEqual((Decimal(1000), Decimal("738.4")), self.balance("USD"))
        self.assertEqual(asked + 1, self.number_of_requests(POSITIONS))
        may_go_on.set()
        await self.until(lambda: self.balance("USD") == (Decimal(1000), Decimal(900)))
        self.assertEqual(asked + 2, self.number_of_requests(POSITIONS))

    async def test_a_sell_that_is_restored_after_the_balances_is_taken_off_when_a_price_comes(self):
        """In full at first: nobody knows whether the balances have its fill already. The next ones do."""
        await self.read_everything()
        sell, buy = await self.place(TradeType.SELL, "1.5"), await self.place(TradeType.BUY, "1")
        sell.executed_amount_base = Decimal("0.5")
        saved_states = self.connector.tracking_states
        self.connector = self.new_connector()
        self.start_recorder()
        await self.connector._update_trading_rules()
        await self.connector._update_balances()
        self.assertEqual((Decimal(3), Decimal(0)), self.balance("BTC"))  # there is no price yet
        self.connector.restore_tracking_states(saved_states)
        self.assertEqual({sell.client_order_id, buy.client_order_id}, set(self.connector.in_flight_orders))
        asked = self.number_of_requests(BALANCES, POSITIONS)
        self.stand_in.set_quote(self.PAIR, 75, 76)
        await self.update_quotes([self.PAIR])
        self.assertEqual((Decimal(3), Decimal("1.47")), self.balance("BTC"))
        self.assertEqual(Decimal("1.47"), self.connector.available_balances["BTC"])
        self.assertEqual(asked, self.number_of_requests(BALANCES, POSITIONS))
        await self.connector._update_balances()
        self.assertEqual((Decimal(3), Decimal("1.97")), self.balance("BTC"))

    async def test_a_new_sell_is_taken_off_at_once_and_until_an_answer_from_after_its_end(self):
        def assert_available(amount: str):
            self.assertEqual(Decimal(amount), self.connector.available_balances["BTC"])
            self.assertEqual((Decimal(3), Decimal(amount)), self.balance("BTC"))

        self.stand_in.set_balance("ETH", 3, 3)
        await self.read_everything()
        await self.place(TradeType.BUY, "1")
        await self.place(TradeType.SELL, "2", trading_pair=self.OTHER_PAIR)
        assert_available("2.967")
        order = await self.place(TradeType.SELL, "1")
        assert_available("1.967")
        # What it sells is still in the amount that Webull has shown last.
        order.executed_amount_base = Decimal("0.4")
        assert_available("1.967")
        self.connector.stop_tracking_order(order.client_order_id)
        assert_available("1.967")
        self.stand_in.refuse_next(POSITIONS, 500, "SYSTEM_ERROR")
        with self.assertRaises(PolledRefusalError):
            await self.connector._update_balances()
        assert_available("1.967")
        await self.connector._update_balances()
        assert_available("2.967")

    async def test_a_sell_whose_amount_is_refused_never_adds_to_what_is_available(self):
        """Nothing reads the balances anew here."""
        await self.read_everything()
        events = self.listen_to_orders()
        for amount in ("-1", "-0.002", "0", "NaN", "Infinity"):
            with self.subTest(amount=amount):
                events.clear()
                order_id = self.connector.sell(self.PAIR, Decimal(amount), OrderType.LIMIT, Decimal(75))
                await self.until(lambda: events.event_log)
                self.assertEqual(
                    [(MarketOrderFailureEvent, order_id)], [(type(event), event.order_id) for event in events.event_log])
                self.assertEqual({}, self.connector.tracking_states)
                self.assertEqual((Decimal(3), Decimal("2.967")), self.balance("BTC"))
                self.assertEqual(Decimal("2.967"), self.connector.available_balances["BTC"])
        await self.connector._update_balances()
        self.assertEqual((Decimal(3), Decimal("2.967")), self.balance("BTC"))

    async def test_a_sell_with_more_fills_than_its_amount_never_adds_to_what_is_available(self):
        await self.read_everything()
        order = await self.place(TradeType.SELL, "1")
        order.executed_amount_base = Decimal("1.5")
        for _ in range(2):
            await self.connector._update_balances()
            self.assertEqual((Decimal(3), Decimal("2.967")), self.balance("BTC"))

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
            # Less than nothing cannot be frozen: more than the cash would be available, or as much as the buying_power says.
            (BALANCES, {"account_currency_assets": [self.dialect.currency(100, -5, 105)]}),
            (BALANCES, {"account_currency_assets": [self.dialect.currency(100, -5, 90)]}),
            (POSITIONS, {"symbol": "BTCEUR", "currency": "EUR"}),
            (POSITIONS, {"quantity": None}), (POSITIONS, {"quantity": 1.5}), (POSITIONS, {"quantity": "NaN"}),
            (POSITIONS, {"symbol": "BTC"}), (POSITIONS, {"symbol": None}), (POSITIONS, {"currency": "EUR"}),
            (POSITIONS, {"symbol": "USDUSD"}), (POSITIONS, {"instrument_type": None}), (POSITIONS, {"instrument_type": ""}),
            (POSITIONS, {"instrument_type": "crypto"}), (POSITIONS, {"instrument_type": ["CRYPTO"]}),
            (POSITIONS, {"instrument_type": 5}), (POSITIONS, {"instrument_type": "MADE_UP"}),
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
        for instrument_type in ("EQUITY", "OPTION", "FUTURES", "EVENT"):  # the other documented ones
            with self.subTest(instrument_type=instrument_type):
                await self.connector._update_balances()
                self.assertEqual({"USD": Decimal(1000), "BTC": Decimal(3)}, self.connector.get_all_balances())
                self.stand_in.change_next_answer(POSITIONS, instrument_type=instrument_type)
                await self.connector._update_balances()
                self.assertEqual({"USD": Decimal(1000)}, self.connector.get_all_balances())
                self.assertEqual({"USD": Decimal(900)}, self.connector.available_balances)

    async def test_the_balances_alone_can_be_read_without_a_start(self):
        for _ in range(2):
            await self.connector._update_balances()
        self.assertEqual({"USD": Decimal(1000), "BTC": Decimal(3)}, self.connector.get_all_balances())
        self.assertEqual(
            [ACCOUNTS, BALANCES, POSITIONS, BALANCES, POSITIONS], [request.path for request in self.stand_in.requests])


class TestWhatTheConnectorSays(WebullConnectorTestCase):
    async def test_the_attributes_are_the_ones_of_the_plan(self):
        self.assertEqual(
            ("webull", 5.0, True, True, True, True, True),
            (self.connector.name, WebullExchange.ORDER_POLL_INTERVAL, WebullExchange.ORDER_BOOK_IS_BEST_PRICES_ONLY,
             WebullExchange.MARKET_DATA_NEEDS_KEYS, WebullExchange.CAN_CANCEL_BY_CLIENT_ORDER_ID,
             WebullExchange.ONLY_NOT_FOUND_LOSES_AN_ORDER, WebullExchange.RECOGNIZES_NOT_FOUND_ORDERS))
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
        events, asked = self.listen_to_orders(), len(self.stand_in.requests)
        for place in (self.connector.buy, self.connector.sell):
            with self.subTest(place=place.__name__):
                events.clear()
                order_id = place(self.PAIR, Decimal(1), OrderType.LIMIT, Decimal(70))
                await self.until(lambda: self.connector._order_tracker.fetch_cached_order(order_id) is not None)
                order = self.connector._order_tracker.fetch_cached_order(order_id)
                self.assertEqual(OrderState.FAILED, order.current_state)
                self.assertEqual(
                    [(MarketOrderFailureEvent, order_id)], [(type(event), event.order_id) for event in events.event_log])
        self.assertEqual({}, self.connector.in_flight_orders)
        self.assertEqual(asked, len(self.stand_in.requests))

    async def test_an_order_that_makes_no_sense_fails_at_once_with_an_event(self):
        """
        There are no order books here, so nothing can take the place of a price that is missing. Nobody may wait for such an
        order for ever, take it for filled, or find it among the saved ones after a restart.
        """
        await self.read_everything()
        events, asked = self.listen_to_orders(), len(self.stand_in.requests)
        order = {"trading_pair": self.PAIR, "amount": Decimal(1), "order_type": OrderType.LIMIT, "price": Decimal(70)}
        unusable = "Price and amount have to be numbers above zero."
        for change, text in (
            ({"amount": Decimal(-1)}, unusable), ({"amount": Decimal("NaN")}, unusable),
            ({"amount": Decimal("Infinity")}, unusable), ({"amount": 1.0}, unusable), ({"amount": None}, unusable),
            ({"amount": Decimal("1E+40")}, "cannot be rounded to the steps of BTC-USD"),
            ({"price": Decimal("NaN")}, unusable), ({"price": Decimal("Infinity")}, unusable),
            ({"price": Decimal(0)}, unusable), ({"price": Decimal(-70)}, unusable), ({"price": None}, unusable),
            ({"price": Decimal("0.001")}, "lower than the price step"),
            ({"trading_pair": "NONE-USD"}, "There is no good price of NONE-USD"),
            ({"order_type": OrderType.MARKET}, "is not in the list of supported order types"),
            ({"order_type": OrderType.MARKET, "price": Decimal("NaN")}, "is not in the list of supported order types"),
        ):
            for place in (self.connector.buy, self.connector.sell):
                with self.subTest(place=place.__name__, change=change):
                    events.clear()
                    order_id = place(**{**order, **change})
                    self.connector.set_order_provenance(order_id, executor_id="made up")
                    await self.until(lambda: events.event_log)
                    self.assertEqual(
                        [(MarketOrderFailureEvent, order_id, "OrderNotSentError")],
                        [(type(event), event.order_id, event.error_type) for event in events.event_log])
                    self.assertIn(text, events.event_log[0].error_message)
                    failed = self.connector._order_tracker.fetch_cached_order(order_id)
                    self.assertEqual((OrderState.FAILED, "made up"), (failed.current_state, failed.executor_id))
                    self.assertEqual({}, self.connector.in_flight_orders)
        self.assertEqual({}, self.connector.tracking_states)
        self.assertEqual((Decimal(3), Decimal("2.9678")), (
            self.connector.get_balance("BTC"), self.connector.get_available_balance("BTC")))  # nothing is held for them
        self.assertEqual({}, self.connector._pending_order_provenance)
        self.assertEqual(asked, len(self.stand_in.requests))

    async def test_the_fee_is_the_percentage_of_the_settings_and_that_of_a_taker_unless_somebody_knows_better(self):
        self.add_to_the_settings()
        settings = AllConnectorSettings.get_connector_settings()["webull"]
        settings.trade_fee_schema.maker_percent_fee_decimal = Decimal("0.005")
        for trade_type in (TradeType.BUY, TradeType.SELL):
            for is_maker, percent in ((None, "0.01"), (False, "0.01"), (True, "0.005")):
                with self.subTest(trade_type=trade_type, is_maker=is_maker):
                    fee = self.connector.get_fee(
                        "BTC", "USD", OrderType.LIMIT, trade_type, Decimal(1), Decimal(70), is_maker=is_maker)
                    self.assertEqual((Decimal(percent), None, []), (fee.percent, fee.percent_token, fee.flat_fees))
