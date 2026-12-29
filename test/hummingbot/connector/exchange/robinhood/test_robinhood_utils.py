"""How the connector is listed: what the settings of the bot find, and what they make of it."""

import copy
import os
import sys
import unittest
from decimal import Decimal
from test.hummingbot.connector.exchange.robinhood.robinhood_dialect import (
    RobinhoodTestCase,
    find_connectors,
    give_back_the_fees,
)
from test.stack_files.test_stack_invariants import NO_VPN_STACK, env_map, load_stack
from test.stack_files.test_us_gate import us_gate
from types import SimpleNamespace
from typing import Dict
from unittest.mock import patch

import yaml
from pydantic import SecretStr, ValidationError

from hummingbot.client.config.config_helpers import (
    ClientConfigAdapter,
    api_keys_from_connector_config_map,
    get_connector_class,
)
from hummingbot.client.config.fee_overrides_config_map import fee_overrides_config_map, fee_overrides_dict
from hummingbot.client.config.trade_fee_schema_loader import TradeFeeSchemaLoader
from hummingbot.client.settings import TEMPLATE_PATH, AllConnectorSettings, ConnectorType, connectable_exchange_names
from hummingbot.connector.exchange.robinhood import robinhood_constants as CONSTANTS, robinhood_utils
from hummingbot.connector.exchange.robinhood.robinhood_exchange import RobinhoodExchange
from hummingbot.connector.utilities.polled_exchange.polled_errors import PolledAuthError
from hummingbot.core.data_type.trade_fee import TradeFeeSchema
from hummingbot.core.network_iterator import NetworkStatus
from hummingbot.data_feed.market_data_provider import MarketDataProvider
from hummingbot.user.user_balances import UserBalances

KEY_NAMES = ["robinhood_api_key", "robinhood_private_key"]


class TestTheListing(unittest.TestCase):
    def setUp(self):
        self.settings = find_connectors(self)

    def test_the_settings_list_it(self):
        self.assertEqual(["robinhood"], [name for name in self.settings if "robinhood" in name])  # it has no other domain
        setting = self.settings["robinhood"]
        self.assertEqual(
            ("robinhood", ConnectorType.Exchange, "BTC-USD", True, False, False),
            (setting.name, setting.type, setting.example_pair, setting.centralised, setting.use_ethereum_wallet,
             setting.is_sub_domain))
        self.assertIn("robinhood", connectable_exchange_names())

    def test_a_stack_that_does_not_name_it_does_not_have_it(self):
        self.assertEqual({"kraken", "robinhood"}, set(find_connectors(self, only="kraken robinhood")))
        self.assertEqual({"kraken"}, set(find_connectors(self, only="kraken")))

    def test_the_stack_without_a_vpn_names_it_with_its_one_address(self):
        """The tests of the stack compare its two lists with each other only. If both lost this exchange, they would pass."""
        self.assertEqual(("trading.robinhood.com",), us_gate.EXCHANGES["robinhood"])
        settings = env_map(load_stack(NO_VPN_STACK)["services"]["hummingbot-api"])
        self.assertIn("robinhood", settings["HUMMINGBOT_ONLY_EXCHANGES"].split())

    def test_the_search_leaves_nothing_behind(self):
        """And all the time there is one module only, the one that this file has got when it was read, before any test ran."""
        before, other = AllConnectorSettings.all_connector_settings, unittest.TestCase()
        found = find_connectors(other)
        self.assertIs(found, AllConnectorSettings.all_connector_settings)
        self.assertIsNot(before, found)
        for settings in (before, found):
            self.assertIs(robinhood_utils.DEFAULT_FEES, settings["robinhood"].trade_fee_schema)
        self.assertIs(robinhood_utils, sys.modules[robinhood_utils.__name__])
        self.assertTrue(other.doCleanups())
        self.assertIs(before, AllConnectorSettings.all_connector_settings)
        self.assertIs(robinhood_utils, sys.modules[robinhood_utils.__name__])

    def test_the_tests_run_also_in_a_process_that_does_not_list_the_exchange(self):
        """The common test case looks for it by itself then. After the test the settings lack it as before."""
        class OneTest(RobinhoodTestCase):
            async def runTest(self):
                connector = RobinhoodExchange(self.dialect.key, self.dialect.private_key, trading_pairs=["BTC-USD"])
                self.assertEqual(Decimal("0.0095"), connector._default_fee_percent)  # only the settings lead to it

        narrow, result = find_connectors(self, only="kraken"), unittest.TestResult()
        with patch.dict(os.environ, {"HUMMINGBOT_ONLY_EXCHANGES": "kraken"}):
            unittest.TestSuite([OneTest()]).run(result)
        self.assertEqual((1, [], []), (result.testsRun, result.errors, result.failures))
        self.assertIs(narrow, AllConnectorSettings.all_connector_settings)
        self.assertEqual({"kraken"}, set(narrow))

    def test_what_the_settings_write_into_the_fees_is_taken_back_after_a_test(self):
        """Otherwise a later test would find the percentage of an earlier one, because all have the same module."""
        fees, other = robinhood_utils.DEFAULT_FEES, unittest.TestCase()
        before = copy.deepcopy(fees)
        self.addCleanup(other.doCleanups)  # also if this test fails
        give_back_the_fees(other)
        overrides = {
            "robinhood_maker_percent_fee": SimpleNamespace(value=Decimal("0.1")),
            "robinhood_taker_percent_fee": SimpleNamespace(value=Decimal("0.2")),
            "robinhood_taker_fixed_fees": SimpleNamespace(value=[("USD", Decimal(1))])}
        with patch.dict(fee_overrides_config_map, overrides):
            self.assertIs(fees, TradeFeeSchemaLoader.configured_schema_for_exchange("robinhood"))
        self.assertEqual(
            (Decimal("0.001"), Decimal("0.002"), 1),
            (fees.maker_percent_fee_decimal, fees.taker_percent_fee_decimal, len(fees.taker_fixed_fees)))
        self.assertTrue(other.doCleanups())
        self.assertEqual(before, fees)

    def test_the_fees_are_the_standard_rate_for_both_sides(self):
        expected = TradeFeeSchema(
            maker_percent_fee_decimal=Decimal("0.0095"), taker_percent_fee_decimal=Decimal("0.0095"))
        self.assertEqual(expected, robinhood_utils.DEFAULT_FEES)
        self.assertEqual(expected, self.settings["robinhood"].trade_fee_schema)
        self.assertEqual(expected, CONSTANTS.DEFAULT_FEES)  # by which the connector reckons itself

    def test_the_two_keys_are_asked_for_as_secrets(self):
        keys = ClientConfigAdapter(robinhood_utils.KEYS)
        items = {item.attr: item for item in keys.traverse()}
        self.assertEqual(["connector", *KEY_NAMES], list(items))
        self.assertEqual("robinhood", items["connector"].value)
        self.assertEqual("robinhood", keys.title)
        for name in KEY_NAMES:
            with self.subTest(name):
                item, data = items[name], items[name].client_field_data
                self.assertEqual((SecretStr, None), (item.type_, item.value))
                self.assertEqual((True, True, True), (data.is_secure, data.is_connect_key, data.prompt_on_new))
                self.assertIn("Robinhood", data.prompt)

    def test_a_key_is_not_shown(self):
        keys = robinhood_utils.RobinhoodConfigMap(robinhood_api_key="FAKE-KEY", robinhood_private_key="FAKE-SEED")
        shown = [repr(keys), str(keys), *(item.printable_value for item in ClientConfigAdapter(keys).traverse())]
        self.assertNotIn("FAKE", " ".join(shown))
        self.assertEqual(
            ("FAKE-KEY", "FAKE-SEED"),
            (keys.robinhood_api_key.get_secret_value(), keys.robinhood_private_key.get_secret_value()))

    def test_one_key_alone_is_not_enough(self):
        for name in KEY_NAMES:
            with self.subTest(name), self.assertRaises(ValidationError):
                robinhood_utils.RobinhoodConfigMap(**{name: "FAKE-KEY"})

    def test_the_fee_template_has_each_setting_of_the_exchange(self):
        """The bot reads only those keys of the file of the owner that the template has too."""
        template = yaml.safe_load((TEMPLATE_PATH / "conf_fee_overrides_TEMPLATE.yml").read_text(encoding="utf-8"))
        in_template = {name: value for name, value in template.items() if name.startswith("robinhood_")}
        self.assertEqual(
            {name: None for name in fee_overrides_dict() if name.startswith("robinhood_")}, in_template)
        self.assertEqual(6, len(in_template))


class TestWhatTheSettingsBuild(RobinhoodTestCase):
    def setUp(self):
        super().setUp()
        self.setting = find_connectors(self)["robinhood"]

    @property
    def keys(self) -> Dict[str, str]:
        return {"robinhood_api_key": self.dialect.key, "robinhood_private_key": self.dialect.private_key}

    def without_keys(self) -> RobinhoodExchange:
        """As the bot builds one that is only asked for prices or pairs."""
        connector = self.setting.non_trading_connector_instance_with_default_configuration(["BTC-USD"])
        self.assertIs(RobinhoodExchange, type(connector))
        return connector

    async def test_the_settings_build_the_connector_with_its_keys(self):
        connector_class = get_connector_class("robinhood")
        self.assertIs(RobinhoodExchange, connector_class)
        connector = connector_class(**self.setting.conn_init_parameters(
            trading_pairs=["BTC-USD"], trading_required=True, api_keys=self.keys, balance_asset_limit={}))
        self.assertEqual(
            ("robinhood", ["BTC-USD"], True),
            (connector.name, connector.trading_pairs, connector.is_trading_required))
        await connector._make_network_check_request()
        self.assertEqual([True], [self.dialect.is_signed(request) for request in self.stand_in.requests])

    async def test_the_command_connect_reads_the_balances(self):
        self.stand_in.set_balance("USD", 0, "900.5")
        self.stand_in.set_balance("BTC", 3, 2)
        market = UserBalances.connect_market("robinhood", None, **self.keys)
        self.assertIsNone(await UserBalances._update_balances(market))
        self.assertEqual({"BTC": Decimal(3), "USD": Decimal("900.5")}, market.get_all_balances())
        self.assertFalse(market.is_trading_required)

    async def test_the_command_connect_says_that_a_key_is_refused_and_shows_none(self):
        market = UserBalances.connect_market("robinhood", None, **{**self.keys, "robinhood_api_key": "FAKE-OTHER-KEY"})
        problem = await UserBalances._update_balances(market)
        self.assertIn("Robinhood refused the key or the signature (HTTP 401", problem)
        for secret in (*self.stand_in.secrets(), "FAKE-OTHER-KEY"):
            self.assertNotIn(secret, problem)

    async def test_the_connector_of_the_market_data_provider_sends_nothing_although_keys_are_saved(self):
        """
        That is what a strategy gets that needs prices of an exchange on which it does not trade. Here it gets none. The last
        request is one of a trading connector: the saved keys are good, and the stand-in sees what is sent.
        """
        AllConnectorSettings.update_connector_config_keys(robinhood_utils.RobinhoodConfigMap(**self.keys))
        saved = ClientConfigAdapter(AllConnectorSettings.get_connector_config_keys("robinhood"))
        self.assertEqual(self.keys, api_keys_from_connector_config_map(saved))
        self.stand_in.set_quote("BTC-USD", 100, 101)
        connector = MarketDataProvider({}).get_non_trading_connector("robinhood")
        self.assertIs(RobinhoodExchange, type(connector))
        self.assertFalse(connector.is_trading_required)
        for name, *arguments in (
            ("_make_network_check_request",), ("_make_trading_rules_request",), ("_make_trading_pairs_request",),
            ("_update_balances",), ("_request_page", CONSTANTS.BEST_BID_ASK_PATH_URL, {"symbol": ["BTC-USD"]}),
        ):
            with self.subTest(name):
                with self.assertRaises(PolledAuthError) as caught:
                    await getattr(connector, name)(*arguments)
                for key_name in KEY_NAMES:
                    self.assertIn(f"{key_name} is empty", str(caught.exception))
        self.assertEqual({}, await connector._request_quotes(["BTC-USD"]))
        self.assertEqual([], self.stand_in.requests)

        trading = RobinhoodExchange(**self.setting.conn_init_parameters(
            trading_pairs=["BTC-USD"], trading_required=True, api_keys=api_keys_from_connector_config_map(saved)))
        await trading._make_network_check_request()
        self.assertEqual([True], [self.dialect.is_signed(request) for request in self.stand_in.requests])

    async def test_without_keys_the_first_request_fails_and_nothing_is_sent(self):
        for name in ("_make_network_check_request", "_make_trading_rules_request", "_make_trading_pairs_request",
                     "_update_balances"):
            with self.subTest(name):
                connector = self.without_keys()
                self.assertFalse(connector.is_trading_required)
                with self.assertRaises(PolledAuthError) as caught:
                    await getattr(connector, name)()
                for key_name in KEY_NAMES:
                    self.assertIn(f"{key_name} is empty", str(caught.exception))
        self.assertEqual([], self.stand_in.requests)

    async def test_without_keys_it_has_no_pairs_and_no_connection(self):
        """Whoever asks all listed exchanges for their pairs gets an empty list from this one, and no error."""
        connector = self.without_keys()
        with self.assertLogs(connector.logger(), level="WARNING") as logs:
            self.assertEqual([], await connector.all_trading_pairs())
            self.assertEqual(NetworkStatus.NOT_CONNECTED, await connector.check_network())
        self.assertIn("robinhood_api_key is empty", "\n".join(logs.output))
        self.assertEqual([], self.stand_in.requests)

    async def test_a_percentage_that_the_owner_has_set_changes_no_estimate(self):
        """
        The settings write it into the DEFAULT_FEES that they have found, for good. So these must not be the object of the
        constants, and the connector has to read the file once more.
        """
        override = {"robinhood_taker_percent_fee": SimpleNamespace(value=Decimal("0.2"))}
        with patch.dict(fee_overrides_config_map, override):
            schema = TradeFeeSchemaLoader.configured_schema_for_exchange("robinhood")
            self.assertEqual(Decimal("0.002"), schema.taker_percent_fee_decimal)
            self.assertEqual(Decimal("0.002"), robinhood_utils.DEFAULT_FEES.taker_percent_fee_decimal)
            connector = RobinhoodExchange(**self.keys)
        self.assertEqual(Decimal("0.0095"), CONSTANTS.DEFAULT_FEES.taker_percent_fee_decimal)
        self.assertEqual(Decimal("0.0095"), connector._default_fee_percent)
