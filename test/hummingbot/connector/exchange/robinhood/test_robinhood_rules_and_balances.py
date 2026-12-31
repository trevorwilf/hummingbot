"""How the connector starts, which account it takes, the trading rules and the balances."""

import asyncio
import itertools
import json
import re
from decimal import Decimal
from test.hummingbot.connector.exchange.robinhood.robinhood_dialect import RobinhoodExchangeTestCase
from types import SimpleNamespace
from unittest.mock import patch

from hummingbot.connector.exchange.robinhood import robinhood_constants as CONSTANTS
from hummingbot.connector.exchange.robinhood.robinhood_exchange import RobinhoodExchange
from hummingbot.connector.utilities.polled_exchange import polled_exchange_base
from hummingbot.connector.utilities.polled_exchange.polled_errors import (
    PolledAnswerIncompleteError,
    PolledAuthError,
    PolledRefusalError,
)
from hummingbot.connector.utilities.polled_exchange.polled_exchange_base import PolledExchangeBase
from hummingbot.core.data_type.common import OrderType, TradeType
from hummingbot.core.data_type.in_flight_order import OrderState
from hummingbot.core.data_type.trade_fee import AddedToCostTradeFee, DeductedFromReturnsTradeFee, TradeFeeSchema
from hummingbot.core.event.events import MarketOrderFailureEvent
from hummingbot.core.network_iterator import NetworkStatus
from hummingbot.core.web_assistant.connections.data_types import RESTMethod
from hummingbot.logger.logger import HummingbotLogger

SECOND_ACCOUNT = "FAKE-ACCOUNT-second"


class TestStart(RobinhoodExchangeTestCase):
    def not_ready(self):
        return {name for name, is_ready in self.connector.status_dict.items() if not is_ready}

    async def test_it_becomes_ready_and_each_request_has_a_valid_signature(self):
        self.assertEqual(NetworkStatus.CONNECTED, await self.connector.check_network())
        self.assertFalse(self.connector.ready)
        await self.start_until_ready()
        self.assertEqual(
            {("GET", path) for path in (
                CONSTANTS.ACCOUNTS_PATH_URL, CONSTANTS.TRADING_PAIRS_PATH_URL, CONSTANTS.HOLDINGS_PATH_URL,
                CONSTANTS.BEST_BID_ASK_PATH_URL, CONSTANTS.ORDERS_PATH_URL)},
            {(request.method, request.path) for request in self.stand_in.requests})
        self.assertEqual({True}, {self.dialect.is_signed(request) for request in self.stand_in.requests})

    async def test_each_start_without_saved_orders_needs_a_complete_list_once(self):
        path = CONSTANTS.ORDERS_PATH_URL
        now = self.now
        self.patch(self.connector, "_time", return_value=now)
        for start, status in enumerate((403, 500)):
            with self.subTest(status=status):
                self.stand_in.refuse_next(path, status, "client_error" if status == 403 else "server_error")
                await self.connector.start_network()
                await self.one_status_pass()
                self.assertFalse(self.connector.ready)
                self.assertIn("user_stream_initialized", self.not_ready())
                self.assertTrue(self.connector.is_balance_settling)
                self.assertEqual(status != 403, self.connector.status_dict["account_balance"])
                await self.connector._update_balances()
                self.assertFalse(self.connector.ready)
                self.stand_in.change_next_answer(path, next="")
                await self.one_status_pass()
                self.assertFalse(self.connector.ready)
                await self.one_status_pass()
                await self.until(lambda: self.connector.ready)
                await self.one_status_pass()
                requests = self.stand_in.requests_for(path)
                self.assertEqual(3 * (start + 1), len(requests))
                for request in requests:
                    self.assertEqual("GET", request.method)
                    self.assertEqual({"account_number": self.dialect.account,
                                      "updated_at_start": RobinhoodExchange._time_text(now - 60)}, request.parameters)
                await self.connector.stop_network()

    async def test_the_start_up_requests_ask_for_a_signature_themselves(self):
        """The web layer of Robinhood signs each request, whatever it is told. This one signs only what it is told to."""
        self.connector._web_assistants_factory = self.plain_factory
        for name, path in (
            ("_make_network_check_request", CONSTANTS.ACCOUNTS_PATH_URL),
            ("_make_trading_rules_request", CONSTANTS.TRADING_PAIRS_PATH_URL),
            ("_make_trading_pairs_request", CONSTANTS.TRADING_PAIRS_PATH_URL),
        ):
            with self.subTest(name):
                asked = len(self.stand_in.requests)
                await getattr(self.connector, name)()
                requests = self.stand_in.requests[asked:]
                self.assertEqual({path}, {request.path for request in requests})
                self.assertEqual({True}, {self.dialect.is_signed(request) for request in requests})

    async def test_an_account_that_cannot_be_used_keeps_it_not_ready_and_the_log_says_why(self):
        for accounts, reason in (
            ([], "0 accounts"),
            ([{}, {"account_number": SECOND_ACCOUNT}], "2 accounts"),
            ([{}, {"account_number": SECOND_ACCOUNT, "is_api_tradable": False}], "2 accounts"),
            ([{"is_api_tradable": False}], "cannot be traded through the API"),
            ([{"is_api_tradable": None}], "cannot be traded through the API"),
            ([{"is_api_tradable": "true"}], "cannot be traded through the API"),
            ([{"buying_power_currency": "EUR"}], "not in USD"),
            ([{"account_number": None}], "does not tell the number"),
            ([{"account_number": ""}], "does not tell the number"),
        ):
            with self.subTest(accounts):
                self.dialect.account_changes = accounts
                self.connector = self.new_connector()
                with self.assertLogs(self.connector.logger(), level="WARNING") as logs:
                    await self.connector.start_network()
                    await self.one_status_pass()
                self.assertIn(reason, "\n".join(logs.output))
                for secret in (*self.dialect.secrets(), SECOND_ACCOUNT):
                    self.assertNotIn(secret, "\n".join(logs.output))
                account = {"account_balance", "user_stream_initialized"}
                await self.until(lambda: self.not_ready() == account)  # all the rest is there
                self.assertFalse(self.connector.ready)
                self.assertEqual([], self.stand_in.requests_for(CONSTANTS.HOLDINGS_PATH_URL))
                await self.connector.stop_network()

    async def test_it_becomes_ready_as_soon_as_the_account_can_be_used(self):
        self.dialect.account_changes = [{"is_api_tradable": False}]
        await self.connector.start_network()
        await self.one_status_pass()
        self.assertIn("account_balance", self.not_ready())
        self.dialect.account_changes = [{}]
        await self.one_status_pass()
        await self.until(lambda: self.connector.ready)

    async def test_an_account_that_can_no_longer_be_used_takes_the_readiness_away(self):
        await self.start_until_ready()
        for account_changes, refusal in (([{"is_api_tradable": False}], None), ([{}], 401), ([{}], 403)):
            with self.subTest(account_changes=account_changes, refusal=refusal):
                self.dialect.account_changes = account_changes
                if refusal is not None:
                    self.stand_in.refuse_next(CONSTANTS.ACCOUNTS_PATH_URL, refusal, "client_error")
                with self.assertRaises(PolledAuthError):
                    await self.connector._update_balances()
                self.assertEqual({"account_balance"}, self.not_ready())
                self.assertEqual(Decimal("900.5"), self.connector.get_balance("USD"))  # what was read stays
                self.dialect.account_changes = [{}]
                await self.connector._update_balances()
                self.assertTrue(self.connector.ready)

    async def test_another_error_says_nothing_about_the_account(self):
        await self.start_until_ready()
        for status in (429, 500):
            for path in (CONSTANTS.ACCOUNTS_PATH_URL, CONSTANTS.HOLDINGS_PATH_URL):
                with self.subTest(status=status, path=path):
                    self.stand_in.refuse_next(path, status, "client_error" if status < 500 else "server_error")
                    with self.assertRaises(PolledRefusalError):
                        await self.connector._update_balances()
                    self.assertTrue(self.connector.ready)
                    self.assertEqual(Decimal(3), self.connector.get_balance("BTC"))

    async def test_each_start_looks_at_the_account_again(self):
        """The balances from before the stop are young, but they say nothing about the account of now."""
        await self.start_until_ready()
        for accounts, reason in (([{"is_api_tradable": False}], "cannot be traded through the API"), ([], "0 accounts")):
            with self.subTest(accounts):
                await self.connector.stop_network()
                self.dialect.account_changes = accounts
                with self.assertLogs(self.connector.logger(), level="WARNING") as logs:
                    await self.connector.start_network()
                    self.assertIn("user_stream_initialized", self.not_ready())
                    await self.one_status_pass()
                    await self.until(lambda: self.not_ready() == {"account_balance", "user_stream_initialized"})
                self.assertIn(reason, "\n".join(logs.output))
                self.dialect.account_changes = [{}]
                await self.one_status_pass()
                await self.until(lambda: self.connector.ready)

    async def test_an_error_at_the_next_start_does_not_make_the_old_balances_good(self):
        await self.start_until_ready()
        await self.connector.stop_network()
        self.stand_in.refuse_next(CONSTANTS.ACCOUNTS_PATH_URL, 503, "server_error")
        await self.connector.start_network()
        await self.one_status_pass()
        await self.until(lambda: self.not_ready() == {"user_stream_initialized"})
        await self.one_status_pass()
        await self.until(lambda: self.connector.ready)

    async def test_without_trading_it_needs_a_good_account_too(self):
        """No status pass reads the balances then, so a task of the start asks until they are good, and not after that."""
        async def short_sleep(_, delay):
            await asyncio.sleep(0.5 if delay == RobinhoodExchange.ORDER_POLL_INTERVAL else delay)

        def reads_of_the_account():
            return len(self.stand_in.requests_for(CONSTANTS.ACCOUNTS_PATH_URL))

        self.patch(RobinhoodExchange, "_sleep", short_sleep)
        self.patch(RobinhoodExchange, "QUOTE_POLL_INTERVAL", 60)  # no poll in between
        self.dialect.account_changes = [{"is_api_tradable": False}]
        self.connector = self.new_connector(trading_required=False)
        with self.assertLogs(self.connector.logger(), level="WARNING") as logs:
            await self.connector.start_network()
            await self.until(lambda: self.not_ready() == {"account_balance", "user_stream_initialized"})
        self.assertIn("cannot be traded through the API", "\n".join(logs.output))
        self.dialect.account_changes = [{}]
        await self.until(lambda: self.connector.ready)
        await self.until(lambda: self.connector.get_price("BTC-USD", True) == 101)
        self.assertEqual(1, len(self.stand_in.requests_for(CONSTANTS.ORDERS_PATH_URL)))
        asked = reads_of_the_account()
        await asyncio.sleep(1.2)  # the task looks twice in this time
        self.assertEqual(asked, reads_of_the_account())
        self.assertIsNone(self.connector._status_polling_task)  # the base class would take it for a status pass
        # If the key is refused for something else, only the balances can take that back. So the task asks for them again.
        self.stand_in.refuse_next(CONSTANTS.BEST_BID_ASK_PATH_URL, 401, "client_error")
        with self.assertRaises(PolledAuthError):
            await self.connector._update_quotes(["BTC-USD", "ETH-USD"])
        self.assertEqual({"account_balance"}, self.not_ready())
        await self.until(lambda: self.connector.ready)
        self.assertEqual(asked + 1, reads_of_the_account())
        # A network check that fails stops the network, and the start after it looks at the account again.
        self.stand_in.refuse_next(CONSTANTS.ACCOUNTS_PATH_URL, 401, "client_error")
        self.assertEqual(NetworkStatus.NOT_CONNECTED, await self.connector.check_network())
        self.assertIn("account_balance", self.not_ready())
        await self.connector.stop_network()
        self.assertEqual(NetworkStatus.CONNECTED, await self.connector.check_network())
        self.assertIn("account_balance", self.not_ready())
        asked = reads_of_the_account()
        await asyncio.sleep(1.2)  # the task would ask in this time, but it has ended with the network
        self.assertEqual(asked, reads_of_the_account())
        await self.connector.start_network()
        await self.until(lambda: self.connector.ready)

    async def test_a_refused_key_takes_the_readiness_away_until_the_balances_can_be_read_again(self):
        """Whatever request was refused. That the same one works again does not give the readiness back."""
        self.patch(RobinhoodExchange, "QUOTE_POLL_INTERVAL", 60)  # no poll in between
        await self.start_until_ready()
        await self.until(lambda: self.connector._last_good_quote("BTC-USD") is not None)
        for path, request in (
            (CONSTANTS.BEST_BID_ASK_PATH_URL, lambda: self.connector._update_quotes(["BTC-USD", "ETH-USD"])),
            (CONSTANTS.TRADING_PAIRS_PATH_URL, self.connector._update_trading_rules),
        ):
            for status in (401, 403):
                with self.subTest(path=path, status=status):
                    self.assertTrue(self.connector.ready)
                    self.stand_in.refuse_next(path, status, "client_error")
                    with self.assertRaises(PolledAuthError):
                        await request()
                    self.assertEqual({"account_balance"}, self.not_ready())
                    await request()
                    self.assertEqual({"account_balance"}, self.not_ready())
                    await self.connector._update_balances()
                    self.assertTrue(self.connector.ready)
        # The network check is a request like the others.
        self.stand_in.refuse_next(CONSTANTS.ACCOUNTS_PATH_URL, 401, "client_error")
        self.assertEqual(NetworkStatus.NOT_CONNECTED, await self.connector.check_network())
        self.assertEqual({"account_balance"}, self.not_ready())
        self.assertEqual(NetworkStatus.CONNECTED, await self.connector.check_network())
        self.assertEqual({"account_balance"}, self.not_ready())
        await self.connector._update_balances()
        self.assertTrue(self.connector.ready)
        # Another error says nothing about the key.
        self.stand_in.refuse_next(CONSTANTS.BEST_BID_ASK_PATH_URL, 429, "client_error")
        with self.assertRaises(PolledRefusalError):
            await self.connector._update_quotes(["BTC-USD", "ETH-USD"])
        self.assertTrue(self.connector.ready)

    async def test_an_answer_that_cannot_be_used_does_not_give_the_readiness_back(self):
        """HTTP 200 alone does not say that the request works again, and neither do rows without what was asked for."""
        self.patch(RobinhoodExchange, "QUOTE_POLL_INTERVAL", 60)  # no poll in between
        await self.start_until_ready()
        await self.until(lambda: self.connector._last_good_quote("BTC-USD") is not None)

        async def ask_for_quotes():
            await self.connector._update_quotes(["BTC-USD", "ETH-USD"])

        update_balances, no_rows = self.connector._update_balances, ({"results": None}, {"results": [None]})
        without_step = {**self.dialect._pair_row("BTC-USD"), "asset_increment": "0"}
        account = self.dialect._account_rows(self.stand_in, {})[0]
        holding = {
            "account_number": self.dialect.account, "asset_code": "BTC", "total_quantity": "1",
            "quantity_available_for_trading": "1"}
        for path, request, wrong_forms, useless_rows in (
            (CONSTANTS.BEST_BID_ASK_PATH_URL, ask_for_quotes, no_rows, (
                [], [{}], [{"symbol": "BTC-USD"}], [{"symbol": "BTC-USD", "bid": 8, "ask": 7}],
                [{"symbol": "NO-USD", "bid": 1, "ask": 2}],
                # Good prices, but the bot cannot round them to the step of the pair, which is 0.01.
                [{"symbol": "BTC-USD", "bid": 0.25, "ask": "1E+30"}], [{"symbol": "BTC-USD", "bid": "0.0099", "ask": 8}])),
            (CONSTANTS.ACCOUNTS_PATH_URL, self.connector._make_network_check_request, (*no_rows, {"next": ""}), ([], [{}])),
            (CONSTANTS.ACCOUNTS_PATH_URL, update_balances, (
                *no_rows, {"next": ""}, {"results": [{**account, "account_number": None}]},
                {"results": [{**account, "buying_power": "NaN"}]}), ()),
            (CONSTANTS.HOLDINGS_PATH_URL, update_balances, (
                *no_rows, {"next": ""}, {"results": [{**holding, "asset_code": None}]}, {"results": [holding, holding]},
                {"results": [{**holding, "quantity_available_for_trading": "2"}]},
                {"results": [{**holding, "asset_code": "USD", "quantity_available_for_trading": "2"}]}), ()),
            (CONSTANTS.TRADING_PAIRS_PATH_URL, self.connector._update_trading_rules, (
                *no_rows, {"next": False}, {"next": "?"}), (
                # The last two: a pair of this bot that gets no rule, and a rule for a pair that this bot does not have.
                [], [{}], [without_step], [self.dialect._pair_row("DOGE-USD")])),
        ):
            with self.subTest(path=path, request=request.__name__):
                self.connector._throttler._task_logs.clear()  # without the real limits, which would make this test wait
                self.assertTrue(self.connector.ready)
                self.stand_in.refuse_next(path, 403, "client_error")
                with self.assertRaises(PolledAuthError):
                    await request()
                for fault in wrong_forms:
                    self.assertEqual({"account_balance"}, self.not_ready())
                    self.stand_in.change_next_answer(path, **fault)
                    with self.assertRaises(PolledAnswerIncompleteError):
                        await request()
                for rows in useless_rows:
                    self.assertIn("account_balance", self.not_ready())
                    self.stand_in.change_next_answer(path, results=rows, next=None)
                    await request()
                self.assertIn("account_balance", self.not_ready())
                await update_balances()
                self.assertTrue(self.connector.ready)

    async def test_a_read_does_not_undo_a_refusal_that_came_while_it_was_under_way(self):
        """
        What was answered before the key was refused does not show that the key is good again. That also goes for balances that
        would give the readiness back after an earlier refusal: they make up for that one only.
        """
        self.patch(RobinhoodExchange, "QUOTE_POLL_INTERVAL", 60)  # no poll in between
        await self.start_until_ready()
        await self.until(lambda: self.connector._last_good_quote("BTC-USD") is not None)

        async def ask_for_quotes():
            await self.connector._update_quotes(["BTC-USD", "ETH-USD"])

        signed_get, read = self.connector._signed_get, self.connector._update_balances
        cases = (
            (CONSTANTS.ACCOUNTS_PATH_URL, self.connector._make_network_check_request),
            (CONSTANTS.TRADING_PAIRS_PATH_URL, self.connector._make_trading_pairs_request),
            (CONSTANTS.BEST_BID_ASK_PATH_URL, ask_for_quotes),
        )
        for (refused_path, refused_request), is_refused_before in itertools.product(cases, (False, True)):
            with self.subTest(refused_path=refused_path, is_refused_before=is_refused_before):
                self.connector._throttler._task_logs.clear()  # without the real limits, which would make this test wait
                refusals = []

                async def refused_meanwhile(path_url, query=""):
                    """The accounts are read already, and the holdings are still awaited, when the other request is refused."""
                    answer = await signed_get(path_url, query)
                    if path_url == CONSTANTS.HOLDINGS_PATH_URL and not refusals:
                        refusals.append(refused_path)
                        self.stand_in.refuse_next(refused_path, 401, "client_error")
                        with self.assertRaises(PolledAuthError):
                            await refused_request()
                    return answer

                self.assertTrue(self.connector.ready)
                if is_refused_before:
                    self.stand_in.refuse_next(refused_path, 401, "client_error")
                    with self.assertRaises(PolledAuthError):
                        await refused_request()
                    self.assertEqual({"account_balance"}, self.not_ready())
                with patch.object(self.connector, "_signed_get", refused_meanwhile):
                    await read()
                self.assertEqual([refused_path], refusals)
                self.assertEqual({"account_balance"}, self.not_ready())
                await read()
                self.assertTrue(self.connector.ready)

    async def test_a_refusal_counts_as_soon_as_its_status_is_there(self):
        """The text of the error can be late. A read that is given up while it waits for that would not tell of the refusal."""
        self.patch(RobinhoodExchange, "QUOTE_POLL_INTERVAL", 60)  # no poll in between
        await self.start_until_ready()
        await self.until(lambda: self.connector._last_good_quote("BTC-USD") is not None)
        handle, has_stopped, refused = self.stand_in._handle, self.stand_in._has_stopped, []

        def refuse_without_the_text(handler):
            """Only the status and the headers. The connection stays open, as if the rest were on its way."""
            self.stand_in._handle = handle
            refused.append(handler.path.partition("?")[0])
            handler.send_response(status)
            handler.send_header("Content-Type", "application/json")
            handler.send_header("Content-Length", "100")
            handler.end_headers()
            has_stopped.wait()

        async def ask_for_quotes():
            await self.connector._update_quotes(["BTC-USD", "ETH-USD"])

        for path, request in (
            (CONSTANTS.BEST_BID_ASK_PATH_URL, ask_for_quotes),
            (CONSTANTS.TRADING_PAIRS_PATH_URL, self.connector._update_trading_rules),
            (CONSTANTS.ACCOUNTS_PATH_URL, self.connector._update_balances),
            (CONSTANTS.ACCOUNTS_PATH_URL, self.connector._make_network_check_request),
        ):
            for status in (401, 403):
                with self.subTest(path=path, status=status):
                    self.assertTrue(self.connector.ready)
                    self.stand_in._handle = refuse_without_the_text
                    with self.assertRaises(PolledAuthError) as caught:
                        await asyncio.wait_for(request(), timeout=3)  # less than each of the real limits
                    self.assertEqual(path, refused[-1])
                    self.assertIn(f"HTTP {status}", str(caught.exception))
                    self.assertEqual({"account_balance"}, self.not_ready())
                    await self.connector._update_balances()
                    self.assertTrue(self.connector.ready)
        self.assertEqual(8, len(refused))

    async def test_the_text_of_an_error_is_still_read_where_it_is_needed(self):
        """What the refusal of an order proves depends on it, and so does what is no refusal of the key."""
        assistant = await self.connector._web_assistants_factory.get_rest_assistant()
        for method, status in ((RESTMethod.POST, 401), (RESTMethod.POST, 403), (RESTMethod.GET, 404)):
            with self.subTest(method=method, status=status):
                self.stand_in.refuse_next(CONSTANTS.ORDERS_PATH_URL, status, "client_error")
                with self.assertRaises(PolledRefusalError) as caught:
                    await assistant.execute_request(
                        url=f"{CONSTANTS.REST_URL}{CONSTANTS.ORDERS_PATH_URL}", throttler_limit_id=CONSTANTS.ACCOUNT_POOL,
                        method=method)
                self.assertEqual((status, "client_error"), (caught.exception.status, caught.exception.code))

    async def test_a_read_from_before_a_restart_does_not_make_the_next_start_ready(self):
        """Others than the poll ask for the balances too, and no stop ends their read. The account can be refused by now."""
        await self.start_until_ready()
        before = self.connector.balance_generation("USD")
        self.assertIsNotNone(before)
        self.patch(self.connector, "_time", return_value=before + 1)
        request_all_rows, may_go_on, answered = self.connector._request_all_rows, asyncio.Event(), []

        async def slow_request(path_url, **parameters):
            rows = await request_all_rows(path_url, **parameters)
            answered.append(path_url)
            if path_url == CONSTANTS.HOLDINGS_PATH_URL:
                await may_go_on.wait()
            return rows

        def reads_of_the_account():
            return len(self.stand_in.requests_for(CONSTANTS.ACCOUNTS_PATH_URL))

        with patch.object(self.connector, "_request_all_rows", slow_request):
            read = asyncio.ensure_future(self.connector._update_balances())
            await self.until(lambda: CONSTANTS.HOLDINGS_PATH_URL in answered)
            # From here on the balances of this read are too young to be asked for again, except by a new start.
            self.patch(RobinhoodExchange, "BALANCE_POLL_INTERVAL", self.balance_interval)
            self.dialect.account_changes = [{"is_api_tradable": False}]
            await self.connector.stop_network()
            await self.connector.start_network()
            may_go_on.set()
            await read
        self.assertEqual(before, self.connector.balance_generation("USD"))
        self.assertIn("user_stream_initialized", self.not_ready())
        # The first poll looks at the account, although the balances are young.
        asked = reads_of_the_account()
        await self.one_status_pass()
        self.assertEqual(asked + 1, reads_of_the_account())
        await self.until(lambda: self.not_ready() == {"account_balance", "user_stream_initialized"})
        self.patch(RobinhoodExchange, "BALANCE_POLL_INTERVAL", 0.0)
        self.dialect.account_changes = [{}]
        await self.one_status_pass()
        await self.until(lambda: self.connector.ready)

    async def test_two_reads_of_the_balances_do_not_overlap(self):
        """The first one could be over last, and would then call an account good that the second one has found to be refused."""
        await self.start_until_ready()
        request_all_rows, may_go_on, asked = self.connector._request_all_rows, asyncio.Event(), []

        async def slow_request(path_url, **parameters):
            asked.append(path_url)
            rows = await request_all_rows(path_url, **parameters)
            if path_url == CONSTANTS.HOLDINGS_PATH_URL:
                await may_go_on.wait()
            return rows

        with patch.object(self.connector, "_request_all_rows", slow_request):
            first = asyncio.ensure_future(self.connector._update_balances())
            await self.until(lambda: CONSTANTS.HOLDINGS_PATH_URL in asked)
            self.dialect.account_changes = [{"is_api_tradable": False}]
            second = asyncio.ensure_future(self.connector._update_balances())
            await asyncio.sleep(0.05)
            self.assertEqual([CONSTANTS.ACCOUNTS_PATH_URL, CONSTANTS.HOLDINGS_PATH_URL], asked)
            may_go_on.set()
            await first
            with self.assertRaises(PolledAuthError):
                await second
        self.assertEqual({"account_balance"}, self.not_ready())

    async def test_a_failed_network_check_is_explained_once(self):
        """Nothing else starts then. So this is the only place that can tell that a key is wrong."""
        self.connector = self.new_connector(robinhood_api_key="")
        with self.assertLogs(self.connector.logger(), level="WARNING") as logs:
            for _ in range(3):
                self.assertEqual(NetworkStatus.NOT_CONNECTED, await self.connector.check_network())
        self.assertEqual(1, len(logs.output), logs.output)
        self.assertIn("robinhood_api_key is empty", logs.output[0])
        self.assertEqual([], self.stand_in.requests)

        self.connector = self.new_connector()
        with self.assertLogs(self.connector.logger(), level="WARNING") as logs:
            for status in (503, 503, 401, None, 401):  # the same reason counts anew after it had worked
                if status is not None:
                    code = "server_error" if status == 503 else "client_error"
                    self.stand_in.refuse_next(CONSTANTS.ACCOUNTS_PATH_URL, status, code)
                expected = NetworkStatus.CONNECTED if status is None else NetworkStatus.NOT_CONNECTED
                self.assertEqual(expected, await self.connector.check_network())
        self.assertEqual(
            ["HTTP 503", "HTTP 401", "HTTP 401"], [re.search("failed: .*(HTTP [0-9]+)", line)[1] for line in logs.output])

        with self.assertLogs(self.connector.logger(), level="WARNING") as logs:
            self.stand_in.change_next_answer(CONSTANTS.ACCOUNTS_PATH_URL, results=self.dialect.account)
            self.assertEqual(NetworkStatus.NOT_CONNECTED, await self.connector.check_network())
        self.assertEqual(1, len(logs.output), logs.output)
        self.assertIn("does not have the documented form", logs.output[0])
        self.assertNotIn(self.dialect.account, logs.output[0])

    async def test_no_log_line_has_the_number_of_the_account_or_another_secret(self):
        self.patch(PolledExchangeBase, "QUOTE_POLL_INTERVAL", 0.5)
        with self.assertLogs(level=1) as logs:
            # The stand-in puts a key and the number of the account into the text of each error.
            for path in (
                CONSTANTS.ACCOUNTS_PATH_URL, CONSTANTS.HOLDINGS_PATH_URL, CONSTANTS.TRADING_PAIRS_PATH_URL,
                CONSTANTS.BEST_BID_ASK_PATH_URL,
            ):
                self.stand_in.refuse_next(path, 500, "server_error")
            await self.connector.check_network()
            await self.connector.start_network()
            for _ in range(3):
                await self.one_status_pass()
            await self.until(lambda: self.connector.ready and not self.stand_in._faults)
            for fault in (
                {"results": [{"account_number": self.dialect.account, "asset_code": None}]},
                {"results": self.dialect.account},
                {"next": f"https://other.invalid/{self.dialect.account}"},
            ):
                self.stand_in.change_next_answer(CONSTANTS.HOLDINGS_PATH_URL, **fault)
                await self.connector._update_all_balances()
            self.stand_in.refuse_next(CONSTANTS.HOLDINGS_PATH_URL, 403, "client_error")
            await self.connector._update_all_balances()
        text = "\n".join(logs.output)
        self.assertEqual(5, text.count("Failed to update balances"), text)
        self.assertIn("Traceback", text)  # the errors are logged with all that led to them
        self.assertTrue(any(self.dialect.account in request.target for request in self.stand_in.requests))
        self.assertIn(self.dialect.account, self.stand_in.secrets())
        for secret in self.stand_in.secrets():
            self.assertNotIn(secret, text)

    async def test_what_the_connector_says_of_itself(self):
        self.assertEqual("robinhood", self.connector.name)
        self.assertEqual([OrderType.LIMIT], self.connector.supported_order_types())
        self.assertEqual((True, True, True, False), (
            self.connector.ORDER_BOOK_IS_BEST_PRICES_ONLY, self.connector.MARKET_DATA_NEEDS_KEYS,
            self.connector.ONLY_NOT_FOUND_LOSES_AN_ORDER, self.connector.RECOGNIZES_NOT_FOUND_ORDERS))
        self.assertFalse(self.connector.CAN_CANCEL_BY_CLIENT_ORDER_ID)
        self.assertNotIn(self.dialect.private_key, repr(vars(self.connector)))

    async def test_a_fee_is_an_estimate_at_the_standard_rate(self):
        for side, fee_class in ((TradeType.BUY, AddedToCostTradeFee), (TradeType.SELL, DeductedFromReturnsTradeFee)):
            for is_maker in (True, False, None):
                fee = self.connector.get_fee(
                    "BTC", "USD", OrderType.LIMIT, side, Decimal(1), Decimal(100), is_maker=is_maker)
                self.assertEqual((fee_class, Decimal("0.0095")), (type(fee), fee.percent))

    async def test_an_order_is_refused_and_nothing_is_sent(self):
        """The order is good: there are a rule, a price and enough money. Only the hook that sends it refuses."""
        await self.connector._update_trading_rules()
        await self.connector._update_quotes(["BTC-USD", "ETH-USD"])
        await self.connector._update_balances()
        self.connector._account_number = None
        self.patch(self.connector, "_commit_tracking_states", return_value=True)
        with self.assertLogs(level="INFO") as logs:
            order_id = self.connector.buy("BTC-USD", Decimal(1), OrderType.LIMIT, Decimal(100))
            await self.until(lambda: any(order_id in line and "has failed" in line for line in logs.output))
        self.assertIn("OrderNotSentError", "\n".join(logs.output))
        self.assertIn("The account of this key at Robinhood is not known yet.", "\n".join(logs.output))
        self.assertEqual({}, self.connector.in_flight_orders)
        self.assertEqual({"GET"}, {request.method for request in self.stand_in.requests})

    async def test_an_order_whose_numbers_cannot_be_used_fails_and_does_not_wait_for_ever(self):
        """Also not for a pair whose price is there, but is below the step, so that get_price has none."""
        self.stand_in.set_quote("DOGE-USD", "0.0099", "0.25")
        self.connector = self.new_connector("BTC-USD", "DOGE-USD")
        await self.start_until_ready()
        await self.until(lambda: self.connector._last_good_quote("DOGE-USD") is not None)
        self.assertTrue(self.connector.get_price("DOGE-USD", False).is_nan())  # the bid is below the step of the price
        for trading_pair, amount, order_type, price, reason in (
            ("DOGE-USD", "200", OrderType.LIMIT, "0.0099", "lower than the price step"),
            ("DOGE-USD", "200", OrderType.MARKET, "NaN", "not in the list of supported order types"),
            ("BTC-USD", "1", OrderType.LIMIT_MAKER, "100", "not in the list of supported order types"),
            ("BTC-USD", "1", OrderType.LIMIT, "0.0099", "lower than the price step"),  # not with the price of the book instead
            ("BTC-USD", "1", OrderType.LIMIT, "NaN", "numbers above zero"),
            ("BTC-USD", "1", OrderType.LIMIT, "Infinity", "numbers above zero"),
            ("BTC-USD", "1", OrderType.LIMIT, "-100", "numbers above zero"),
            ("BTC-USD", "1", OrderType.LIMIT, "1E+40", "cannot be rounded to the steps"),
            ("BTC-USD", "NaN", OrderType.LIMIT, "100", "numbers above zero"),
            ("BTC-USD", "Infinity", OrderType.LIMIT, "100", "numbers above zero"),
            ("BTC-USD", "-1", OrderType.LIMIT, "100", "numbers above zero"),
            ("BTC-USD", "0.000001", OrderType.LIMIT, "100", "lower than minimum order size"),
            ("NO-USD", "1", OrderType.LIMIT, "100", "no good price"),
            # So small that a float has zero for it. An order over it is not filled, although nothing of it is missing then.
            ("BTC-USD", "1E-400", OrderType.LIMIT, "0.0099", "lower than the price step"),
            ("BTC-USD", "1E-400", OrderType.MARKET, "NaN", "not in the list of supported order types"),
            ("NO-USD", "1E-400", OrderType.LIMIT, "100", "no good price"),
            ("BTC-USD", "1E-400", OrderType.LIMIT, "100", "lower than minimum order size"),
        ):
            for place in (self.connector.buy, self.connector.sell):
                with self.subTest(f"{place.__name__} {amount} {trading_pair}, {order_type} at {price}"):
                    known = len(self.connector.event_logs)
                    order_id = place(trading_pair, Decimal(amount), order_type, Decimal(price))
                    await self.until(lambda: len(self.connector.event_logs) > known, seconds=5)
                    event, = self.connector.event_logs[known:]
                    self.assertEqual((MarketOrderFailureEvent, order_id), (type(event), event.order_id))
                    self.assertIn(reason, event.error_message)
                    self.assertEqual({}, self.connector.in_flight_orders)
        self.assertEqual({"GET"}, {request.method for request in self.stand_in.requests})


class TestTradingRules(RobinhoodExchangeTestCase):
    async def rule_for(self, **changes):
        """The rule for a row of the answer with other values. None if there is no rule."""
        if not hasattr(self, "row"):
            self.row = (await self.connector._make_trading_rules_request())[0]
        rules = await self.connector._format_trading_rules([{**self.row, **changes}])
        return rules[0] if rules else None

    async def test_each_number_has_its_place(self):
        self.dialect.pair_changes["BTC-USD"] = {
            "asset_increment": "0.0001", "quote_increment": "0.05", "max_order_size": "250", "min_order_amount": "5"}
        await self.connector._update_trading_rules()
        rule = self.connector.trading_rules["BTC-USD"]
        self.assertEqual(
            tuple(Decimal(number) for number in ("0.0001", "0.0001", "0.05", "250", "5")),
            (rule.min_base_amount_increment, rule.min_order_size, rule.min_price_increment, rule.max_order_size,
             rule.min_notional_size))
        self.assertEqual((True, False), (rule.supports_limit_orders, rule.supports_market_orders))
        self.assertEqual(Decimal("1.2345"), self.connector.quantize_order_amount("BTC-USD", Decimal("1.23459")))
        self.assertEqual(Decimal("99.95"), self.connector.quantize_order_price("BTC-USD", Decimal("99.99")))

    async def test_only_pairs_against_usd_that_the_api_can_trade_get_a_rule(self):
        self.dialect.pairs = ["BTC-USD", "ETH-BTC", "SOL-USD", "XRP-USD", "ADA-USD", "ETH-USD", "BTC-USDC", "LTC-USD"]
        self.dialect.pair_changes = {
            "SOL-USD": {"is_api_tradable": False}, "XRP-USD": {"is_api_tradable": "true"},
            "ADA-USD": {"is_api_tradable": None}, "LTC-USD": {"asset_code": "BTC"}}
        await self.connector._update_trading_rules()
        self.assertEqual(["BTC-USD", "ETH-USD"], list(self.connector.trading_rules))
        self.assertEqual(["BTC-USD", "ETH-USD"], await self.connector.all_trading_pairs())

    async def test_a_pair_that_can_no_longer_be_traded_loses_its_rule(self):
        await self.connector._update_trading_rules()
        self.assertEqual(self.dialect.pairs, list(self.connector.trading_rules))
        self.dialect.pair_changes["ETH-USD"] = {"is_api_tradable": False}
        await self.connector._update_trading_rules()
        self.assertEqual(["BTC-USD", "DOGE-USD"], list(self.connector.trading_rules))

    async def test_the_amount_step_fits_the_exchange_and_the_order_tracker(self):
        for increment, step in (
            ("1", "1"), ("0.00001", "0.00001"), ("0.00000001", "0.00000001"), ("0.000000010000000000", "0.00000001"),
            ("0.000000001", "0.00000001"), ("0.000000000000000001", "0.00000001"), ("0.000000005", "0.00000001"),
            ("0.000000003", None), ("0.000000015", "0.000000015"), ("1E-60", "0.00000001"),
        ):
            with self.subTest(increment):
                rule = await self.rule_for(asset_increment=increment)
                if step is None:
                    self.assertIsNone(rule)
                else:
                    self.assertEqual(Decimal(step), rule.min_base_amount_increment)
                    self.assertEqual(Decimal(step), rule.min_order_size)

    async def test_a_number_that_cannot_be_used_gives_no_rule_and_takes_no_other_one_away(self):
        unusable = ("-1", "NaN", "sNaN", "Infinity", "", "FAKE", None, True, [])
        for name in ("asset_increment", "quote_increment", "max_order_size", "min_order_amount"):
            for wrong in unusable if name == "min_order_amount" else (*unusable, "0"):
                with self.subTest(name=name, wrong=wrong):
                    self.assertIsNone(await self.rule_for(**{name: wrong}))
        self.assertEqual(0, (await self.rule_for(min_order_amount="0")).min_notional_size)
        # Up to 18 decimal places are documented. With a much finer step get_price would fail.
        finest = "0.000000000000000001"
        self.assertEqual(Decimal(finest), (await self.rule_for(quote_increment=finest)).min_price_increment)
        for wrong in ("0.0000000000000000001", "1E-60"):
            self.assertIsNone(await self.rule_for(quote_increment=wrong))
        self.dialect.pair_changes = {"BTC-USD": {"asset_increment": "0"}, "DOGE-USD": {"asset_increment": "0"}}
        with self.assertLogs(self.connector.logger(), level="WARNING") as logs:
            await self.connector._update_trading_rules()
        self.assertEqual(["ETH-USD"], list(self.connector.trading_rules))
        self.assertEqual(1, len(logs.output))  # nobody here trades the other one
        self.assertIn("BTC-USD gets no trading rule", logs.output[0])

    async def test_the_address_of_the_next_page_gives_its_cursor_and_nothing_else(self):
        self.stand_in.change_next_answer(
            CONSTANTS.TRADING_PAIRS_PATH_URL, next="https://other.invalid/another/path/?cursor=2&symbol=BTC-USD")
        rows = await self.connector._make_trading_rules_request()
        self.assertEqual(self.dialect.pairs, [row["symbol"] for row in rows])
        path = CONSTANTS.TRADING_PAIRS_PATH_URL
        self.assertEqual([path, f"{path}?cursor=2"], [request.target for request in self.stand_in.requests])

    async def test_a_list_that_does_not_tell_where_it_goes_on_is_not_complete(self):
        await self.connector._update_trading_rules()
        for next_pages in (
            ["https://other.invalid/page/2"], ["?cursor="], [5], ["?cursor=0", "?cursor=0"], [""], [False], [0], [[]], [{}],
            [["?cursor=2"]],
        ):
            with self.subTest(next_pages):
                self.connector._throttler._task_logs.clear()  # without the real limits, which would make this test wait
                for next_page in next_pages:
                    self.stand_in.change_next_answer(CONSTANTS.TRADING_PAIRS_PATH_URL, next=next_page)
                with self.assertRaises(PolledAnswerIncompleteError):
                    await self.connector._update_trading_rules()
                self.assertEqual([], self.stand_in._faults)
                self.assertEqual(self.dialect.pairs, list(self.connector.trading_rules))  # the last good ones stay

    async def test_a_list_without_the_field_for_the_next_page_is_not_complete(self):
        """Robinhood says null at the end. A field that is missing is not that."""
        page = self.dialect._page

        def page_without_next(*args):
            status, answer = page(*args)
            del answer["next"]
            return status, answer

        self.patch(self.dialect, "_page", page_without_next)
        for request in (self.connector._make_trading_rules_request, self.connector._update_balances):
            with self.assertRaises(PolledAnswerIncompleteError):
                await request()
        self.assertEqual({}, self.connector.get_all_balances())

    async def test_an_answer_of_another_form_changes_no_rule(self):
        await self.connector._update_trading_rules()
        for results in (None, {}, "FAKE", [None], [["BTC-USD"]]):
            with self.subTest(results):
                self.stand_in.change_next_answer(CONSTANTS.TRADING_PAIRS_PATH_URL, results=results)
                with self.assertRaises(PolledAnswerIncompleteError):
                    await self.connector._update_trading_rules()
                self.assertEqual(self.dialect.pairs, list(self.connector.trading_rules))

    async def test_trading_pairs_that_are_asked_for_again_and_again_leave_reads_for_the_rest(self):
        self.patch(HummingbotLogger, "notify")  # it would start the application to show that a limit is reached

        async def taken(limit_id):
            count = 0
            while self.connector.throttler.execute_task(limit_id).within_capacity():
                await self.connector.throttler.execute_task(limit_id).acquire()
                count += 1
            return count

        self.assertEqual(15, await taken(CONSTANTS.TRADING_PAIRS_PATH_URL))
        self.assertEqual(25, await taken(CONSTANTS.ACCOUNTS_PATH_URL))


class TestBalances(RobinhoodExchangeTestCase):
    def track(self, state, trade_type=TradeType.BUY, price=100, amount=2, filled=0):
        order_id = f"FAKE-ORDER-{len(self.connector.in_flight_orders)}"
        self.connector.start_tracking_order(
            order_id=order_id, exchange_order_id=f"E-{order_id}", trading_pair="BTC-USD", trade_type=trade_type,
            price=Decimal(price), amount=Decimal(amount), order_type=OrderType.LIMIT)
        order = self.connector.in_flight_orders[order_id]
        order.current_state, order.executed_amount_base = state, Decimal(filled)
        return order

    def holding(self, **changes):
        """A row of the list of holdings."""
        return {
            "account_number": self.dialect.account, "asset_code": "BTC", "total_quantity": "7",
            "quantity_available_for_trading": "6", **changes}

    async def test_the_coins_and_the_buying_power(self):
        self.assertIsNone(self.connector.balance_generation("USD"))
        self.assertIsNone(self.connector.balance_generation("ETH"))
        self.assertFalse(self.connector.is_total_complete("USD"))
        self.patch(self.connector, "_time", return_value=101.25)
        await self.connector._update_balances()
        self.assertEqual({"BTC": Decimal(3), "USD": Decimal("900.5")}, self.connector.get_all_balances())
        self.assertEqual({"BTC": Decimal(2), "USD": Decimal("900.5")}, self.connector.available_balances)
        asked = len(self.stand_in.requests)
        for asset in ("BTC", "USD"):
            self.assertEqual(101.25, self.connector.balance_generation(asset))
            self.assertTrue(self.connector.is_total_complete(asset))
        self.assertEqual(0, self.connector.get_balance("ETH"))
        self.assertEqual(101.25, self.connector.balance_generation("ETH"))
        self.assertFalse(getattr(self.connector, "SELL_FEE_CAN_BE_IN_BASE", False))
        self.assertEqual(Decimal("0.0095"), self.connector.buy_reserve_rate("BTC-USD"))
        self.assertEqual(asked, len(self.stand_in.requests))

    async def test_the_holdings_of_all_pages_are_read_for_the_one_account(self):
        self.assertIsNone(self.connector.balance_generation("SOL"))
        clock = self.patch(self.connector, "_time", return_value=100.0)
        for amount, token in enumerate(("ETH", "DOGE", "SOL", "XRP"), start=1):
            self.stand_in.set_balance(token, amount, 0)
        await self.connector._update_balances()
        self.assertEqual(
            {"BTC": 3, "ETH": 1, "DOGE": 2, "SOL": 3, "XRP": 4, "USD": Decimal("900.5")}, self.connector.get_all_balances())
        requests = self.stand_in.requests_for(CONSTANTS.HOLDINGS_PATH_URL)
        self.assertEqual(3, len(requests))
        self.assertEqual({self.dialect.account}, {request.parameters["account_number"] for request in requests})
        # A coin that was sold is no longer in the list.
        self.assertEqual(100.0, self.connector.balance_generation("SOL"))
        del self.stand_in.balances["SOL"]
        clock.return_value = 101.0
        await self.connector._update_balances()
        self.assertEqual(0, self.connector.get_balance("SOL"))
        self.assertEqual(101.0, self.connector.balance_generation("SOL"))

    async def test_the_usd_total_has_what_the_open_buy_orders_can_still_cost(self):
        self.track(OrderState.OPEN, price=100, amount=2)
        self.track(OrderState.PARTIALLY_FILLED, price=5, amount=10, filled=4)
        self.track(OrderState.OPEN, trade_type=TradeType.SELL)
        for state in (OrderState.PENDING_CREATE, OrderState.CANCELED, OrderState.FAILED, OrderState.FILLED):
            self.track(state)
        await self.connector._update_balances()
        # 200 and 30 USD with 0.95 percent
        self.assertEqual(Decimal("900.5") + Decimal("201.9") + Decimal("30.285"), self.connector.get_balance("USD"))
        self.assertEqual(Decimal("900.5"), self.connector.get_available_balance("USD"))
        self.assertEqual(Decimal(3), self.connector.get_balance("BTC"))

    async def test_the_estimate_takes_the_taker_rate_of_the_constants_and_no_other_one(self):
        """The usual ones are all 0.95 percent: the maker rate, the taker rate, and the one that the account shows."""
        self.patch(CONSTANTS, "DEFAULT_FEES", TradeFeeSchema(
            maker_percent_fee_decimal=Decimal("0.01"), taker_percent_fee_decimal=Decimal("0.02")))
        self.dialect.account_changes = [{"fee_tier_status": {"fee_ratio": 0.04}}]
        self.track(OrderState.OPEN, price=100, amount=2)
        await self.connector._update_balances()
        self.assertEqual(Decimal("900.5") + Decimal(204), self.connector.get_balance("USD"))
        for is_maker in (True, False, None):
            fee = self.connector.get_fee(
                "BTC", "USD", OrderType.LIMIT, TradeType.BUY, Decimal(1), Decimal(100), is_maker=is_maker)
            self.assertEqual(Decimal("0.02"), fee.percent)

    async def test_the_estimate_is_called_one_in_the_log(self):
        with self.assertNoLogs(self.connector.logger(), level="INFO"):
            await self.connector._update_balances()
        self.track(OrderState.OPEN)
        # The total of an answer that is not used is seen by nobody. So the one line is still to come after it.
        with self.assertNoLogs(self.connector.logger(), level="INFO"):
            for buying_power, available in (("NaN", "6"), ("900.5", "8")):
                self.dialect.account_changes = [{"buying_power": buying_power}]
                self.stand_in.change_next_answer(
                    CONSTANTS.HOLDINGS_PATH_URL, results=[self.holding(quantity_available_for_trading=available)])
                with self.assertRaises(PolledAnswerIncompleteError):
                    await self.connector._update_balances()
        self.dialect.account_changes = [{}]
        with self.assertLogs(self.connector.logger(), level="INFO") as logs:
            for _ in range(3):
                await self.connector._update_balances()
        self.assertEqual(1, len(logs.output), logs.output)
        self.assertIn("The USD total of Robinhood is an estimate", logs.output[0])
        for number in ("900", "200", "201"):  # the log is no place for the money of the owner
            self.assertNotIn(number, logs.output[0])

    async def test_an_order_that_changes_during_a_request_does_not_make_the_total_too_high(self):
        request_all_rows = self.connector._request_all_rows
        clock = self.patch(self.connector, "_time", return_value=100.0)
        for changes_during in (CONSTANTS.ACCOUNTS_PATH_URL, CONSTANTS.HOLDINGS_PATH_URL):
            with self.subTest(changes_during):
                started = clock.return_value
                ended, bought, partly_bought, opened = orders = [self.track(state) for state in (
                    OrderState.OPEN, OrderState.OPEN, OrderState.OPEN, OrderState.PENDING_CREATE)]

                async def slow_request(path_url, **parameters):
                    rows = await request_all_rows(path_url, **parameters)
                    if path_url == changes_during:
                        clock.return_value += 1
                        ended.current_state, opened.current_state = OrderState.CANCELED, OrderState.OPEN
                        bought.current_state, bought.executed_amount_base = OrderState.FILLED, Decimal(2)
                        partly_bought.current_state = OrderState.PARTIALLY_FILLED
                        partly_bought.executed_amount_base = Decimal(1)
                    return rows

                with patch.object(self.connector, "_request_all_rows", slow_request):
                    await self.connector._update_balances()
                self.assertEqual(Decimal("900.5") + Decimal("100.95"), self.connector.get_balance("USD"))
                self.assertEqual(started, self.connector.balance_generation("USD"))
                self.assertFalse(self.connector.is_total_complete("USD"))
                self.assertTrue(self.connector.is_total_complete("BTC"))
                # With the next answer the new order counts too.
                await self.connector._update_balances()
                self.assertEqual(Decimal("900.5") + Decimal("302.85"), self.connector.get_balance("USD"))
                self.assertEqual(started + 1, self.connector.balance_generation("USD"))
                for order in orders:
                    self.connector.stop_tracking_order(order.client_order_id)

    async def test_holdings_that_cannot_be_right_change_no_balance(self):
        await self.connector._update_balances()
        self.stand_in.set_balance("USD", 0, 1)
        for rows in (
            [self.holding(total_quantity="1", quantity_available_for_trading="10")],
            [self.holding(quantity_available_for_trading="-1")],
            [self.holding(total_quantity="-1", quantity_available_for_trading="-2")],
            [self.holding(), self.holding()], [self.holding(), self.holding(total_quantity="8")],
            [self.holding(asset_code="ETH"), self.holding(account_number=SECOND_ACCOUNT)],
            [self.holding(account_number=None)], [self.holding(account_number="")],
            # The buying power would take the place of a row for USD, and nobody would see what is wrong with it.
            [self.holding(asset_code="USD", total_quantity="1", quantity_available_for_trading="10")],
            [self.holding(asset_code="USD", total_quantity="NaN")], [self.holding(), self.holding(asset_code="USD")],
        ):
            with self.subTest(rows):
                self.stand_in.change_next_answer(CONSTANTS.HOLDINGS_PATH_URL, results=rows)
                with self.assertRaises(PolledAnswerIncompleteError) as caught:
                    await self.connector._update_balances()
                for account_number in (self.dialect.account, SECOND_ACCOUNT):
                    self.assertNotIn(account_number, str(caught.exception))
                self.assertEqual({"BTC": Decimal(3), "USD": Decimal("900.5")}, self.connector.get_all_balances())
                self.assertEqual({"BTC": Decimal(2), "USD": Decimal("900.5")}, self.connector.available_balances)
        self.stand_in.change_next_answer(CONSTANTS.HOLDINGS_PATH_URL, results=[
            self.holding(quantity_available_for_trading="7"),
            self.holding(asset_code="ETH", total_quantity="0", quantity_available_for_trading="0")])
        await self.connector._update_balances()
        self.assertEqual({"BTC": 7, "ETH": 0, "USD": 1}, self.connector.available_balances)

    async def test_the_number_of_the_account_is_kept_only_together_with_its_balances(self):
        """So a read that failed does not decide which account the connector belongs to."""
        first = self.dialect.account
        for error, wrong in (
            (PolledRefusalError, None),
            (PolledAnswerIncompleteError, {"account_number": SECOND_ACCOUNT}),  # in the answer for the first one
            (PolledAnswerIncompleteError, {"quantity_available_for_trading": "8"}),  # more than there is
            (PolledAnswerIncompleteError, {"asset_code": "USD", "quantity_available_for_trading": "8"}),
        ):
            with self.subTest(error=error.__name__, wrong=wrong):
                self.connector = self.new_connector()
                self.dialect.account = first
                self.stand_in.set_balance("BTC", 3, 2)
                if wrong is None:
                    self.stand_in.refuse_next(CONSTANTS.HOLDINGS_PATH_URL, 503, "server_error")
                else:
                    self.stand_in.change_next_answer(CONSTANTS.HOLDINGS_PATH_URL, results=[self.holding(**wrong)])
                with self.assertRaises(error):
                    await self.connector._update_balances()
                self.assertEqual((None, {}), (self.connector._account_number, self.connector.get_all_balances()))

                self.dialect.account = SECOND_ACCOUNT
                self.stand_in.set_balance("BTC", 5, 4)
                await self.connector._update_balances()
                self.assertEqual(
                    (SECOND_ACCOUNT, 5), (self.connector._account_number, self.connector.get_balance("BTC")))

    async def test_another_account_than_before_is_refused(self):
        """The open buy order belongs to the first one. Its money must not be added to that of the second one."""
        order = self.track(OrderState.OPEN, price=100, amount=2)
        await self.connector._update_balances()
        first, balances = self.dialect.account, {"BTC": Decimal(3), "USD": Decimal("900.5") + Decimal("201.9")}
        self.assertEqual(balances, self.connector.get_all_balances())
        self.stand_in.set_balance("USD", 0, 50)
        self.stand_in.set_balance("BTC", 5, 4)
        for moment in ("order is open", "order has ended", "network was stopped"):
            if moment == "order has ended":
                self.connector.stop_tracking_order(order.client_order_id)
            elif moment == "network was stopped":
                await self.connector.stop_network()
            with self.subTest(moment):
                self.dialect.account = SECOND_ACCOUNT
                with self.assertRaises(PolledAuthError) as caught:
                    await self.connector._update_balances()
                self.assertIn("another account", str(caught.exception))
                for account_number in (first, SECOND_ACCOUNT):
                    self.assertNotIn(account_number, str(caught.exception))
                self.assertFalse(self.connector.status_dict["account_balance"])
                self.assertEqual((first, balances), (self.connector._account_number, self.connector.get_all_balances()))
                self.assertEqual(Decimal("900.5"), self.connector.get_available_balance("USD"))
        self.dialect.account = first
        await self.connector._update_balances()
        self.assertTrue(self.connector.status_dict["account_balance"])
        self.assertEqual({"BTC": 5, "USD": 50}, self.connector.get_all_balances())

    async def test_a_restored_order_is_not_in_the_total_because_nothing_tells_its_account(self):
        """After a new start the key can be one of another account. Its money must not be added up with an order of the first."""
        restored = self.track(OrderState.OPEN, price=100, amount=2)
        self.track(OrderState.OPEN, trade_type=TradeType.SELL)
        await self.connector._update_balances()
        self.assertEqual(Decimal("900.5") + Decimal("201.9"), self.connector.get_balance("USD"))
        saved_states = json.loads(json.dumps(self.connector.tracking_states))
        accounts = (SECOND_ACCOUNT, self.dialect.account)
        for account in accounts:
            with self.subTest(is_the_same=account != SECOND_ACCOUNT):
                self.dialect.account = account
                self.connector = self.new_connector()
                with self.assertLogs(self.connector.logger(), level="INFO") as logs:
                    self.connector.restore_tracking_states(saved_states)
                self.assertEqual(1, len(logs.output), logs.output)
                self.assertIn("leaves out what the open buy orders from before this start hold", logs.output[0])
                await self.connector._update_balances()
                self.assertEqual(Decimal("900.5"), self.connector.get_balance("USD"))
                self.assertIn(restored.client_order_id, self.connector.in_flight_orders)  # it is tracked all the same

                # An order that is started here counts, also after the strategy has started once more with the same connector.
                self.track(OrderState.OPEN, price=10, amount=1)
                for _ in range(2):
                    await self.connector._update_balances()
                    self.assertEqual(Decimal("900.5") + Decimal("10.095"), self.connector.get_balance("USD"))
                    self.connector.restore_tracking_states(json.loads(json.dumps(self.connector.tracking_states)))
        # Without an open buy order nothing is left out.
        self.connector = self.new_connector()
        with self.assertNoLogs(self.connector.logger(), level="INFO"):
            self.connector.restore_tracking_states(
                {order_id: state for order_id, state in saved_states.items() if order_id != restored.client_order_id})

    async def test_a_list_that_ends_in_an_undocumented_way_changes_no_balance(self):
        await self.connector._update_balances()
        self.stand_in.set_balance("ETH", 1, 1)
        self.stand_in.set_balance("DOGE", 1, 1)  # on the second page
        for path in (CONSTANTS.ACCOUNTS_PATH_URL, CONSTANTS.HOLDINGS_PATH_URL):
            for wrong in (False, 0, "", []):
                with self.subTest(path=path, wrong=wrong):
                    self.stand_in.change_next_answer(path, next=wrong)
                    with self.assertRaises(PolledAnswerIncompleteError):
                        await self.connector._update_balances()
                    self.assertEqual({"BTC": 3, "USD": Decimal("900.5")}, self.connector.get_all_balances())
        await self.connector._update_balances()
        self.assertEqual({"BTC", "ETH", "DOGE", "USD"}, set(self.connector.get_all_balances()))

    async def test_an_amount_that_cannot_be_read_changes_no_balance(self):
        await self.connector._update_balances()
        self.stand_in.set_balance("USD", 0, 1)
        for wrong in ("NaN", "Infinity", "FAKE", "", None, True, []):
            for name in ("total_quantity", "quantity_available_for_trading", "buying_power"):
                with self.subTest(name=name, wrong=wrong):
                    # Without the limits of the real exchange, which would make this test wait.
                    self.connector._throttler._task_logs.clear()
                    if name == "buying_power":
                        self.dialect.account_changes = [{name: wrong}]
                    else:
                        self.stand_in.change_next_answer(
                            CONSTANTS.HOLDINGS_PATH_URL, results=[self.holding(**{name: wrong})])
                    with self.assertRaises(PolledAnswerIncompleteError):
                        await self.connector._update_balances()
                    self.dialect.account_changes = [{}]
                    self.assertEqual({"BTC": Decimal(3), "USD": Decimal("900.5")}, self.connector.get_all_balances())
        self.stand_in.change_next_answer(CONSTANTS.HOLDINGS_PATH_URL, results=[self.holding(asset_code=None)])
        with self.assertRaises(PolledAnswerIncompleteError):
            await self.connector._update_balances()
        self.assertEqual(Decimal("900.5"), self.connector.get_balance("USD"))
        # The same row without a fault is taken.
        self.stand_in.change_next_answer(CONSTANTS.HOLDINGS_PATH_URL, results=[self.holding()])
        await self.connector._update_balances()
        self.assertEqual({"BTC": Decimal(7), "USD": Decimal(1)}, self.connector.get_all_balances())

    async def test_an_amount_keeps_each_digit(self):
        long = "123456789.123456789012345678"
        self.assertNotEqual(long, str(json.loads(long)))  # a float would not
        self.stand_in.set_balance("BTC", long, "0.000000000000000001")
        await self.connector._update_balances()
        self.assertEqual(Decimal(long), self.connector.get_balance("BTC"))
        self.assertEqual(Decimal("1E-18"), self.connector.get_available_balance("BTC"))

    async def test_the_balances_are_read_every_30_seconds_also_after_an_error(self):
        """
        By the interval that the connector itself has. It counts from the last read, whether that was good or not. The polls do
        not come to the second, and two callers can come at the same moment. Each read is one request for each of the lists.
        """
        self.assertEqual(30, self.balance_interval)
        self.patch(RobinhoodExchange, "BALANCE_POLL_INTERVAL", self.balance_interval)
        clock = SimpleNamespace(now=5000.0)
        self.patch(polled_exchange_base, "time", SimpleNamespace(monotonic=lambda: clock.now))
        accounts, holdings = CONSTANTS.ACCOUNTS_PATH_URL, CONSTANTS.HOLDINGS_PATH_URL
        failure, refusal = (holdings, 503, "server_error"), (accounts, 401, "client_error")
        for seconds, fault, requests in (
            (0, None, [accounts, holdings]), (10, None, []), (29.75, None, []),
            (30, None, [accounts, holdings]), (30.25, None, []), (59.75, None, []),
            (62.5, None, [accounts, holdings]), (90, None, []), (92.25, None, []),  # this poll was late, so the next read is too
            (92.5, failure, [accounts, holdings]), (102.5, None, []), (122.25, None, []),
            (122.5, refusal, [accounts]), (132.5, None, []), (152.25, None, []),
            (152.5, None, [accounts, holdings]), (182.25, None, []),
        ):
            with self.subTest(seconds=seconds):
                clock.now = 5000.0 + seconds
                if fault is not None:
                    self.stand_in.refuse_next(*fault)
                asked = len(self.stand_in.requests)
                await asyncio.gather(*(self.connector._update_all_balances() for _ in range(2)))
                self.assertEqual(requests, [request.path for request in self.stand_in.requests[asked:]])
