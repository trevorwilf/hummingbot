"""What the bot knows about Webull before it talks to it: the entry in the settings, the keys, the fees and the gate."""

import contextlib
import copy
import importlib.util
import os
import tempfile
from decimal import Decimal
from pathlib import Path
from test.hummingbot.connector.exchange.webull.test_webull_rules_and_balances import (
    INSTRUMENTS,
    SNAPSHOTS,
    WebullConnectorTestCase,
)
from test.isolated_asyncio_wrapper_test_case import IsolatedAsyncioWrapperTestCase
from typing import Any, Dict
from unittest.mock import patch
from urllib.parse import urlsplit

import yaml
from pydantic import SecretStr, ValidationError

from hummingbot import root_path
from hummingbot.client.config import config_crypt
from hummingbot.client.config.config_crypt import ETHKeyFileSecretManger
from hummingbot.client.config.config_helpers import (
    ClientConfigAdapter,
    ConfigValidationError,
    api_keys_from_connector_config_map,
    get_connector_class,
    load_connector_config_map_from_file,
    save_to_yml,
)
from hummingbot.client.config.fee_overrides_config_map import fee_overrides_config_map, fee_overrides_dict
from hummingbot.client.config.security import Security
from hummingbot.client.settings import (
    TEMPLATE_PATH,
    AllConnectorSettings,
    ConnectorSetting,
    ConnectorType,
    connectable_exchange_names,
)
from hummingbot.connector.exchange.webull import webull_constants as CONSTANTS, webull_utils
from hummingbot.connector.exchange.webull.webull_exchange import WebullExchange
from hummingbot.core.data_type.common import OrderType, TradeType
from hummingbot.core.data_type.trade_fee import TradeFeeSchema
from hummingbot.core.web_assistant.connections.data_types import RESTMethod, RESTRequest
from hummingbot.data_feed.market_data_provider import MarketDataProvider

APP_KEY, APP_SECRET, TOKEN = "FAKE-KEY-made-up", "FAKE-SECRET-made-up", "FAKE-TOKEN-made-up"
KEYS = {"webull_app_key": APP_KEY, "webull_app_secret": APP_SECRET}
LIMIT_DEFAULTS = {"webull_spending_limit_since": "", "webull_spending_limit_usd": Decimal(0)}


class WebullUtilsTestCase(IsolatedAsyncioWrapperTestCase):
    """With settings that are read anew for each test, as at the start of the bot. Only the last class sends requests."""

    def setUp(self):
        super().setUp()
        for name in ("all_connector_settings", "paper_trade_connectors_names"):
            self.addCleanup(setattr, AllConnectorSettings, name, getattr(AllConnectorSettings, name))
        self.read_settings()

    @staticmethod
    def read_settings(**environment: str):
        with patch.dict(os.environ):
            os.environ.pop("HUMMINGBOT_ONLY_EXCHANGES", None)
            os.environ.update(environment)
            AllConnectorSettings.create_connector_settings()

    @property
    def setting(self) -> ConnectorSetting:
        return AllConnectorSettings.get_connector_settings()["webull"]

    @staticmethod
    async def signed_headers(connector: WebullExchange) -> Dict[str, str]:
        """Of a request that is signed and not sent."""
        request = RESTRequest(method=RESTMethod.GET, url=CONSTANTS.REST_URL + CONSTANTS.ACCOUNTS_PATH_URL)
        return (await connector._auth.rest_authenticate(request)).headers


class TestTheEntryInTheSettings(WebullUtilsTestCase):
    def test_the_settings_list_webull_as_a_spot_exchange(self):
        setting = self.setting
        self.assertEqual(
            ("webull", ConnectorType.Exchange, "BTC-USD", True),
            (setting.name, setting.type, setting.example_pair, setting.centralised))
        self.assertEqual((False, False), (setting.is_sub_domain, setting.use_ethereum_wallet))
        self.assertEqual("hummingbot.connector.exchange.webull.webull_exchange", setting.module_path())
        self.assertEqual("WebullExchange", setting.class_name())
        self.assertIs(WebullExchange, get_connector_class("webull"))
        self.assertIn("webull", AllConnectorSettings.get_exchange_names())
        self.assertNotIn("webull", AllConnectorSettings.get_derivative_names())
        self.assertIn("webull", connectable_exchange_names())

    async def test_the_settings_build_the_connector_without_any_key(self):
        connector = self.setting.non_trading_connector_instance_with_default_configuration(["BTC-USD"])
        self.assertIs(WebullExchange, type(connector))
        self.assertEqual(("webull", ["BTC-USD"], False), (
            connector.name, connector.trading_pairs, connector.is_trading_required))
        self.assertEqual(("", "", ""), (connector._app_key, connector._app_secret, connector._access_token))

    def test_the_list_of_the_stack_decides_whether_it_exists(self):
        self.read_settings(HUMMINGBOT_ONLY_EXCHANGES="webull kraken")
        self.assertEqual({"webull", "kraken"}, set(AllConnectorSettings.get_connector_settings()))
        self.read_settings(HUMMINGBOT_ONLY_EXCHANGES="kraken")
        self.assertEqual({"kraken"}, set(AllConnectorSettings.get_connector_settings()))


class TestTheKeys(WebullUtilsTestCase):
    def test_only_the_three_credentials_are_secret(self):
        items = {item.attr: item for item in ClientConfigAdapter(webull_utils.KEYS).traverse()}
        self.assertEqual(["connector", *KEYS, "webull_access_token", *LIMIT_DEFAULTS], list(items))
        connector = items.pop("connector")
        self.assertEqual(("webull", False, False), (  # nobody is asked for it
            connector.value, connector.client_field_data.prompt_on_new, connector.client_field_data.is_connect_key))
        for name, default in LIMIT_DEFAULTS.items():
            item = items.pop(name)
            self.assertEqual(default, item.value)
            data = item.client_field_data
            self.assertEqual((False, True, False), (data.is_secure, data.is_connect_key, data.prompt_on_new))
        for name, item in items.items():
            with self.subTest(name=name):
                self.assertIs(SecretStr, item.type_)
                data = item.client_field_data
                self.assertEqual((True, True, True), (data.is_secure, data.is_connect_key, data.prompt_on_new))
                self.assertIn("Webull", data.prompt)

    def test_the_key_and_the_secret_are_required_and_the_token_is_not(self):
        for name in KEYS:
            with self.subTest(name=name):
                with self.assertRaises(ValidationError) as caught:
                    webull_utils.WebullConfigMap(**{other: value for other, value in KEYS.items() if other != name})
                self.assertEqual([(name,)], [error["loc"] for error in caught.exception.errors()])
        self.assertEqual("", webull_utils.WebullConfigMap(**KEYS).webull_access_token.get_secret_value())
        # Who presses Enter at the question for the token gets this as its value.
        self.assertEqual("", ClientConfigAdapter(webull_utils.KEYS).get_default_str_repr("webull_access_token"))

    def test_an_empty_key_or_secret_is_refused_and_the_one_from_before_stays(self):
        """So nobody who presses Enter at one of these two questions loses settings that were good."""
        for name, value in KEYS.items():
            for empty in ("", "  "):
                with self.subTest(name=name, empty=empty):
                    config = ClientConfigAdapter(webull_utils.WebullConfigMap(**KEYS))
                    with self.assertRaisesRegex(ConfigValidationError, "It must not be empty"):
                        setattr(config, name, empty)
                    self.assertEqual(value, getattr(config, name).get_secret_value())
                    with self.assertRaises(ValidationError) as caught:
                        webull_utils.WebullConfigMap(**{**KEYS, name: empty})
                    self.assertEqual([(name,)], [error["loc"] for error in caught.exception.errors()])

    def test_the_command_connect_can_fill_in_the_settings_one_by_one(self):
        """It begins with none, as in KEYS."""
        config = ClientConfigAdapter(webull_utils.WebullConfigMap.model_construct())
        answers = {**KEYS, "webull_access_token": ""}
        for name, value in answers.items():
            setattr(config, name, value)
        self.assertEqual({**answers, **LIMIT_DEFAULTS}, api_keys_from_connector_config_map(config))

    def test_connect_accepts_a_positive_limit_in_prompt_order_and_cannot_then_clear_the_start(self):
        config = ClientConfigAdapter(webull_utils.WebullConfigMap.model_construct())
        since = "2026-01-01T00:00:00Z"
        answers = {**KEYS, "webull_access_token": "", "webull_spending_limit_usd": "10",
                   "webull_spending_limit_since": since}
        for item in list(config.traverse(secure=False)):
            if item.client_field_data.is_connect_key:
                setattr(config, item.attr, answers[item.attr])
        self.assertEqual({**answers, "webull_spending_limit_usd": Decimal(10)},
                         api_keys_from_connector_config_map(config))
        with self.assertRaisesRegex(ConfigValidationError, "webull_spending_limit_since"):
            config.webull_spending_limit_since = ""
        self.assertEqual(since, config.webull_spending_limit_since)

    def test_the_json_schema_can_be_made(self):
        schema = webull_utils.WebullConfigMap.model_json_schema()
        self.assertEqual(
            ["connector", *KEYS, "webull_access_token", *LIMIT_DEFAULTS], list(schema["properties"]))
        self.assertEqual("webull", schema["properties"]["connector"]["default"])
        self.assertEqual(["webull_app_key", "webull_app_secret"], schema["required"])

    def test_no_secret_is_in_what_is_shown(self):
        config = ClientConfigAdapter(webull_utils.WebullConfigMap(**KEYS, webull_access_token=TOKEN))
        shown = f"{config!r} {config.hb_config} {[item.printable_value for item in config.traverse()]}"
        self.assertIn("webull_access_token", shown)
        for secret in (APP_KEY, APP_SECRET, TOKEN):
            self.assertNotIn(secret, shown)

    async def test_an_instance_without_an_access_token_can_be_built(self):
        for token in ({}, {"webull_access_token": ""}, {"webull_access_token": None}):
            with self.subTest(token=token):
                connector = WebullExchange(**KEYS, **token)
                self.assertEqual(("webull", True), (connector.name, connector.is_trading_required))
                headers = await self.signed_headers(connector)
                self.assertEqual(APP_KEY, headers["x-app-key"])
                self.assertNotIn("x-access-token", headers)

    async def test_the_saved_file_shows_no_secret_and_brings_each_key_to_the_connector(self):
        """The way from the command connect to the start of the bot. An empty token stays empty on it."""
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = Path(folder.name) / "webull.yml"
        secrets_manager = ETHKeyFileSecretManger("made-up-password")
        for token in ("", TOKEN):
            with self.subTest(token=token):
                config = webull_utils.WebullConfigMap(**KEYS, webull_access_token=token)
                # With the usual work factor the test would take long.
                with patch.object(Security, "secrets_manager", secrets_manager), \
                        patch.object(config_crypt, "get_default_work_factor_for_kdf", return_value=1000):
                    save_to_yml(path, ClientConfigAdapter(config))
                    loaded = load_connector_config_map_from_file(path)
                text = path.read_text(encoding="utf-8")
                self.assertIn("connector: webull\n", text)
                for secret in (APP_KEY, APP_SECRET, TOKEN):
                    self.assertNotIn(secret, text)
                api_keys = api_keys_from_connector_config_map(loaded)
                self.assertEqual({**KEYS, "webull_access_token": token, **LIMIT_DEFAULTS}, api_keys)
                connector = WebullExchange(**self.setting.conn_init_parameters(
                    trading_pairs=["BTC-USD"], trading_required=True, api_keys=api_keys))
                headers = await self.signed_headers(connector)
                self.assertEqual((APP_KEY, token or None), (headers["x-app-key"], headers.get("x-access-token")))
                self.assertNotIn(APP_SECRET, str(headers))

    async def test_files_from_before_the_limit_and_with_a_limit_reach_the_connector(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(Security, "secrets_manager", None):
            path = Path(folder) / "webull.yml"
            old = {"connector": "webull", **KEYS, "webull_access_token": ""}
            since = "2026-01-01T01:30:00-07:00"
            for fields, expected in (({}, 0), ({"webull_spending_limit_usd": "10.25",
                                                "webull_spending_limit_since": since}, Decimal("10.25"))):
                path.write_text(yaml.safe_dump({**old, **fields}), encoding="utf-8")
                loaded = load_connector_config_map_from_file(path)
                connector = WebullExchange(**self.setting.conn_init_parameters(
                    trading_required=True, api_keys=api_keys_from_connector_config_map(loaded)))
                self.assertEqual(expected, connector._spending_limit)
                if expected:
                    self.assertEqual("2026-01-01T08:30:00+00:00", connector._spending_since.isoformat())
                else:
                    self.assertIsNone(connector._spending_since)
            path.write_text(yaml.safe_dump({**old, "webull_spending_limit_usd": 10}), encoding="utf-8")
            with self.assertRaisesRegex(ValidationError, "webull_spending_limit_since"):
                load_connector_config_map_from_file(path)

    async def test_a_positive_limit_requires_a_time_and_zone_also_on_direct_construction(self):
        for since in ("", None, "2026-01-01", "2026-01-01T00:00:00", "yesterday"):
            for factory in (webull_utils.WebullConfigMap, WebullExchange):
                with self.subTest(since=since, factory=factory), self.assertRaisesRegex(
                        ValueError, "webull_spending_limit_since.*time zone"):
                    factory(**KEYS, webull_spending_limit_usd="10", webull_spending_limit_since=since)
        for value in ("-1", "Infinity", "NaN", "bad"):
            for factory in (webull_utils.WebullConfigMap, WebullExchange):
                with self.subTest(value=value, factory=factory), self.assertRaises(ValueError):
                    factory(**KEYS, webull_spending_limit_usd=value, webull_spending_limit_since="2026-01-01T00:00:00Z")
        config = ClientConfigAdapter(webull_utils.WebullConfigMap(**KEYS))
        with self.assertRaisesRegex(ConfigValidationError, "webull_spending_limit_since"):
            config.webull_spending_limit_usd = 10
        self.assertEqual(0, config.webull_spending_limit_usd)


class TestTheFees(WebullUtilsTestCase):
    @contextlib.contextmanager
    def with_overrides(self, **values: Any):
        """
        As if the owner had filled in these fields of conf_fee_overrides.yml. The fees are a copy of those that the settings
        have found, because the loader changes them.
        """
        overrides = {name: field for name, field in fee_overrides_dict().items() if name.startswith("webull_")}
        for name, value in values.items():
            overrides[f"webull_{name}"].value = value
        setting = self.setting._replace(trade_fee_schema=copy.deepcopy(self.setting.trade_fee_schema))
        settings = AllConnectorSettings.get_connector_settings()
        with patch.dict(fee_overrides_config_map, overrides), patch.dict(settings, {"webull": setting}):
            yield

    def percentages(self, connector: WebullExchange) -> tuple:
        """What the bot expects of a maker and of a taker, and what a fill is booked with whose fee is not named."""
        maker, taker = [
            connector.get_fee("BTC", "USD", OrderType.LIMIT, TradeType.BUY, Decimal(1), Decimal(70), is_maker=is_maker)
            for is_maker in (True, False)]
        self.assertEqual([None, [], None, []], [maker.percent_token, maker.flat_fees, taker.percent_token, taker.flat_fees])
        return maker.percent, taker.percent, connector._default_fee_percent

    async def test_the_estimate_is_one_percent_for_both_sides(self):
        """In the file, in the settings that were read from it, and in what a connector makes of these."""
        percent = Decimal("0.01")
        for fees in (webull_utils.DEFAULT_FEES, self.setting.trade_fee_schema):
            self.assertEqual(TradeFeeSchema(None, percent, percent), fees)
        with self.with_overrides():
            self.assertEqual((percent, percent, percent), self.percentages(WebullExchange(**KEYS)))

    async def test_the_owner_can_set_the_two_percentages_but_not_what_an_unnamed_fee_is_booked_with(self):
        with self.with_overrides(maker_percent_fee=Decimal("0.3"), taker_percent_fee=Decimal("0.6")):
            self.assertEqual(
                (Decimal("0.003"), Decimal("0.006"), Decimal("0.01")), self.percentages(WebullExchange(**KEYS)))

    async def test_any_other_override_stops_the_connector_with_a_clear_error(self):
        for name, value in (
            ("percent_fee_token", "MADEUP"), ("buy_percent_fee_deducted_from_returns", True),
            ("maker_fixed_fees", [["USD", Decimal(1)]]), ("taker_fixed_fees", [["USD", Decimal(1)]]),
        ):
            with self.subTest(name=name), self.with_overrides(**{name: value}):
                with self.assertRaisesRegex(ValueError, "The fees of webull have .* Here a fee is a plain percentage"):
                    WebullExchange(**KEYS)

    def test_the_template_has_each_override_of_webull_and_no_value(self):
        template = yaml.safe_load((TEMPLATE_PATH / "conf_fee_overrides_TEMPLATE.yml").read_text(encoding="utf-8"))
        names = [name for name in fee_overrides_dict() if name.startswith("webull_")]
        self.assertEqual(6, len(names))
        self.assertEqual(
            dict.fromkeys(names), {name: value for name, value in template.items() if name.startswith("webull_")})


class TestTheGate(WebullUtilsTestCase):
    def test_the_gate_knows_the_one_address_and_lets_nothing_through_before_the_owner_allows_it(self):
        path = root_path() / "scripts" / "owner" / "us_stack" / "us_gate.py"
        spec = importlib.util.spec_from_file_location("us_gate_for_webull", path)
        us_gate = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(us_gate)
        host = urlsplit(CONSTANTS.REST_URL).hostname
        self.assertEqual(("api.webull.com",), us_gate.EXCHANGES["webull"])
        self.assertEqual({host}, us_gate.hosts_of(["webull"]))
        with tempfile.TemporaryDirectory() as folder:
            allowed = us_gate.read_list(str(Path(folder) / "exchanges.json"))
        self.assertNotIn(host, us_gate.hosts_of(allowed))


class TestTheMarketDataProvider(WebullUtilsTestCase, WebullConnectorTestCase):
    """If the bot has no connector for Webull, a controller gets one that is made here. It has no keys, and so no prices."""

    async def test_the_connector_for_prices_does_not_get_the_saved_keys_and_sends_nothing(self):
        """
        The limits of Webull count for the key, and this connector has a throttler of its own. So only the trading connector has
        the keys. The other one sends nothing, whether it is asked for a price or its network runs.
        """
        AllConnectorSettings.update_connector_config_keys(webull_utils.WebullConfigMap(
            webull_app_key=self.dialect.app_key, webull_app_secret=self.dialect.app_secret, webull_access_token=TOKEN))
        provider = MarketDataProvider({})
        connector = provider.get_non_trading_connector("webull")
        self.assertEqual((WebullExchange, False), (type(connector), connector.is_trading_required))
        self.assertEqual(("", "", ""), (connector._app_key, connector._app_secret, connector._access_token))
        self.assertEqual({}, await provider._safe_get_last_traded_prices(connector, [self.PAIR]))
        refusals = connector._account_refusals
        try:
            await connector.start_network()
            await self.until(lambda: connector._account_refusals > refusals)  # it has tried to read something
        finally:
            await connector.stop_network()
        self.assertEqual([], self.stand_in.requests)
        # The trading connector has the same key and secret, and the same question brings a price there. So they are good ones.
        self.assertEqual(
            {self.PAIR: Decimal("70.25")}, await provider._safe_get_last_traded_prices(self.connector, [self.PAIR]))
        self.assertEqual([INSTRUMENTS, SNAPSHOTS], [request.path for request in self.stand_in.requests])

    async def test_without_saved_keys_it_can_be_made_and_sends_nothing(self):
        provider = MarketDataProvider({})
        connector = provider.get_connector_with_fallback("webull")
        self.assertIs(WebullExchange, type(connector))
        self.assertEqual(("", "", ""), (connector._app_key, connector._app_secret, connector._access_token))
        self.assertEqual({}, await provider._safe_get_last_traded_prices(connector, [self.PAIR]))
        self.assertEqual([], self.stand_in.requests)
