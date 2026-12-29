"""What makes the bot know the connector: the entry in its settings, the keys and the fees, and the lists that name it."""

import importlib.util
import os
import sys
import unittest
from decimal import Decimal
from pathlib import Path
from test.hummingbot.connector.exchange.crypto_com.crypto_com_dialect import (
    CryptoComDialect,
    CryptoComExchangeTestCase,
    CryptoComOrdersTestCase,
)
from typing import Set
from unittest.mock import patch

from pydantic import SecretStr, ValidationError

from hummingbot.client.config.config_helpers import (
    ClientConfigAdapter,
    ConfigValidationError,
    api_keys_from_connector_config_map,
)
from hummingbot.client.config.fee_overrides_config_map import fee_overrides_dict
from hummingbot.client.settings import AllConnectorSettings, ConnectorSetting, ConnectorType
from hummingbot.connector.exchange.crypto_com import crypto_com_constants as CONSTANTS, crypto_com_utils as utils
from hummingbot.connector.exchange.crypto_com.crypto_com_exchange import CryptoComExchange
from hummingbot.connector.exchange.paper_trade import create_paper_trade_market
from hummingbot.connector.utilities.polled_exchange.polled_errors import PolledAuthError
from hummingbot.core.data_type.common import OrderType, TradeType
from hummingbot.core.data_type.trade_fee import TradeFeeSchema
from hummingbot.data_feed.market_data_provider import MarketDataProvider

REPO_ROOT = Path(__file__).resolve().parents[5]
KEY_FIELDS = ("crypto_com_api_key", "crypto_com_secret_key")
MAKER_FEE, TAKER_FEE = Decimal("0.0025"), Decimal("0.005")


def names_with(test: unittest.TestCase, only: str) -> Set[str]:
    """
    Makes the settings of the bot anew, with these exchanges only, until the end of the test. So a test sees what the bot makes
    of the file at a start, and not what became of the entry since then.
    """
    for name in ("all_connector_settings", "paper_trade_connectors_names"):
        test.addCleanup(setattr, AllConnectorSettings, name, getattr(AllConnectorSettings, name))
    with patch.dict(os.environ, HUMMINGBOT_ONLY_EXCHANGES=only):
        return set(AllConnectorSettings.create_connector_settings())


def new_setting(test: unittest.TestCase) -> ConnectorSetting:
    names_with(test, only=CONSTANTS.EXCHANGE_NAME)
    return AllConnectorSettings.get_connector_settings()[CONSTANTS.EXCHANGE_NAME]


class TestSettings(unittest.TestCase):
    def test_the_bot_lists_the_connector(self):
        setting = new_setting(self)
        self.assertEqual(
            ("crypto_com", ConnectorType.Exchange, "BTC-USD", True, False, False),
            (setting.name, setting.type, setting.example_pair, setting.centralised, setting.use_ethereum_wallet,
             setting.is_sub_domain))
        self.assertIn("crypto_com", AllConnectorSettings.get_exchange_names())
        self.assertEqual({"crypto_com": "BTC-USD"}, AllConnectorSettings.get_example_pairs())

    def test_the_file_has_the_names_that_the_settings_would_do_without(self):
        """Without CENTRALIZED the settings take True, and they take KEYS of any class. So neither would show in the entry."""
        self.assertIs(True, utils.CENTRALIZED)
        self.assertIs(utils.CryptoComConfigMap, type(utils.KEYS))
        self.assertIs(utils.KEYS, new_setting(self).config_keys)

    def test_it_exists_only_where_it_is_named(self):
        self.assertEqual({"kraken", "crypto_com"}, names_with(self, only="kraken crypto_com"))
        self.assertEqual({"kraken"}, names_with(self, only="kraken"))

    def test_the_default_fees_are_plain_percentages(self):
        """The shared base refuses to make a connector whose fees have anything else."""
        self.assertEqual(TradeFeeSchema(None, MAKER_FEE, TAKER_FEE), new_setting(self).trade_fee_schema)

    def test_the_bot_asks_for_the_two_keys_and_treats_both_as_secrets(self):
        fields = dict(type(new_setting(self).config_keys).model_fields)
        self.assertEqual("crypto_com", fields.pop("connector").default)
        self.assertEqual(sorted(KEY_FIELDS), sorted(fields))
        for name, field in fields.items():
            with self.subTest(name=name):
                self.assertIs(SecretStr, field.annotation)
                self.assertTrue(field.is_required())
                asks = field.json_schema_extra
                self.assertEqual((True, True, True), (asks["is_secure"], asks["is_connect_key"], asks["prompt_on_new"]))
                self.assertIn("Crypto.com", asks["prompt"])

    def test_a_config_without_one_of_the_keys_is_refused(self):
        config_class = type(new_setting(self).config_keys)
        for name in KEY_FIELDS:
            with self.subTest(given=name):
                with self.assertRaises(ValidationError) as caught:
                    config_class(**{name: "FAKE-MADE-UP"})
                self.assertNotIn("FAKE-MADE-UP", str(caught.exception))

    def test_the_schema_of_the_config_has_the_two_keys(self):
        """It cannot be made if one field has no prompt, also if nobody is asked for that field."""
        schema = utils.CryptoComConfigMap.model_json_schema()
        self.assertEqual({"connector", *KEY_FIELDS}, set(schema["properties"]))
        self.assertEqual(set(KEY_FIELDS), set(schema["required"]))

    def test_nobody_is_asked_for_the_name_of_the_connector(self):
        """By the two things that prompt_for_model_config looks at."""
        config = ClientConfigAdapter(utils.KEYS)
        asked_for = [name for name in config.keys() if config.get_client_data(name).prompt_on_new or config.is_required(name)]
        self.assertEqual(list(KEY_FIELDS), asked_for)

    def test_an_empty_key_is_refused_and_replaces_nothing(self):
        """Whoever only presses Enter gives an empty text. The bot shows the error then and asks once more."""
        keys = {name: f"FAKE-MADE-UP-{number}" for number, name in enumerate(KEY_FIELDS)}
        config = ClientConfigAdapter(utils.CryptoComConfigMap(**keys))
        for name in KEY_FIELDS:
            for empty in ("", " ", "\t\r\n"):
                with self.subTest(name=name, empty=empty):
                    with self.assertRaises(ConfigValidationError) as shown:
                        setattr(config, name, empty)
                    self.assertEqual("Value error, This must not be empty.", str(shown.exception))
                    self.assertEqual(keys, api_keys_from_connector_config_map(config))
                    with self.assertRaises(ValidationError) as caught:
                        utils.CryptoComConfigMap(**{**keys, name: empty})
                    self.assertEqual([(name,)], [error["loc"] for error in caught.exception.errors()])
                    self.assertNotIn("input_value", str(caught.exception))
        setattr(config, KEY_FIELDS[0], "FAKE-MADE-UP-NEW")
        self.assertEqual({**keys, KEY_FIELDS[0]: "FAKE-MADE-UP-NEW"}, api_keys_from_connector_config_map(config))

    def test_no_text_of_a_config_has_a_key(self):
        keys = {name: f"FAKE-MADE-UP-{number}" for number, name in enumerate(KEY_FIELDS)}
        config = ClientConfigAdapter(type(new_setting(self).config_keys)(**keys))
        self.assertEqual(keys, api_keys_from_connector_config_map(config))
        texts = [str(config.hb_config), repr(config), *(item.printable_value for item in config.traverse())]
        self.assertEqual([], [text for text in texts if "FAKE-MADE-UP" in text])


class TestListsThatNameIt(unittest.TestCase):
    def test_the_template_has_each_fee_that_can_be_set_once_and_without_a_value(self):
        new_setting(self)
        template = REPO_ROOT / "hummingbot" / "templates" / "conf_fee_overrides_TEMPLATE.yml"
        lines = [line for line in template.read_text(encoding="utf-8").splitlines() if line.startswith("crypto_com")]
        self.assertEqual(6, len(lines))
        self.assertEqual(sorted(f"{name}:" for name in fee_overrides_dict()), lines)

    def test_the_gate_knows_the_one_address_of_the_connector(self):
        """That it is known there does not open the gate. That is up to the list of the owner, which starts empty."""
        program = REPO_ROOT / "scripts" / "owner" / "us_stack" / "us_gate.py"
        spec = importlib.util.spec_from_file_location("us_gate_for_crypto_com", program)
        us_gate = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(us_gate)
        self.assertEqual(("api.crypto.com",), us_gate.EXCHANGES["crypto_com"])
        self.assertEqual("https://api.crypto.com/exchange/v1", CONSTANTS.REST_URL)
        self.assertFalse(us_gate.is_never("api.crypto.com"))


class TestTheConnectorOfTheSettings(CryptoComExchangeTestCase):
    async def asyncSetUp(self):
        self.setting = new_setting(self)  # first: a connector reads its fees there when it is made
        await super().asyncSetUp()

    async def get_ready_to_trade(self):
        self.patch(self.connector, "_commit_tracking_states", return_value=True)
        self.connector._set_current_timestamp(self.now)
        await self.connector._update_trading_rules()
        await self.connector._update_quotes([self.PAIR])
        await self.connector._update_balances()

    def new_keyless_connector(self) -> CryptoComExchange:
        """As the bot makes one to look at the market."""
        return self.setting.non_trading_connector_instance_with_default_configuration([self.PAIR])

    async def test_the_setting_builds_the_connector_without_keys(self):
        connector = self.new_keyless_connector()
        self.assertIs(CryptoComExchange, type(connector))
        self.assertEqual(
            ("crypto_com", [self.PAIR], False, "", ""),
            (connector.name, connector.trading_pairs, connector.is_trading_required, connector._api_key,
             connector._secret_key))
        self.assertEqual([], self.stand_in.requests)

    async def test_the_provider_of_the_market_data_makes_one_with_empty_texts(self):
        """It hands them to the connector itself, so it makes no difference that the config refuses them."""
        connector = MarketDataProvider({}).get_non_trading_connector("crypto_com")
        self.assertIs(CryptoComExchange, type(connector))
        self.assertEqual(
            (False, "", ""), (connector.is_trading_required, connector._api_key, connector._secret_key))
        await connector._update_trading_rules()
        self.assertEqual({self.PAIR, self.OTHER_PAIR}, set(connector.trading_rules))

    async def test_without_keys_it_reads_the_public_instruments(self):
        connector = self.new_keyless_connector()
        await connector._update_trading_rules()
        self.assertEqual({self.PAIR, self.OTHER_PAIR}, set(connector.trading_rules))
        self.assertEqual(Decimal("0.0001"), connector.trading_rules[self.PAIR].min_order_size)
        request, = self.stand_in.requests
        self.assertEqual(
            ("GET", CryptoComDialect.INSTRUMENTS_PATH, b""), (request.method, request.path, request.body))

    async def test_without_keys_nothing_private_leaves(self):
        with self.assertRaises(PolledAuthError):
            await self.new_keyless_connector()._update_balances()
        self.assertEqual([], self.stand_in.requests)

    async def test_the_keys_of_the_config_open_the_account(self):
        """The names of the fields are the ones that the connector takes. A wrong one would only show at the first start."""
        config = type(self.setting.config_keys)(
            crypto_com_api_key=self.dialect.key, crypto_com_secret_key=self.dialect.secret)
        keys = api_keys_from_connector_config_map(ClientConfigAdapter(config))
        connector = CryptoComExchange(**self.setting.conn_init_parameters([self.PAIR], True, keys))
        await connector._update_balances()
        self.assertEqual((1000, 900), (connector.get_balance("USD"), connector.get_available_balance("USD")))
        request, = self.stand_in.requests
        self.assertTrue(self.dialect.is_signed(request))

    async def test_the_fees_are_the_ones_of_the_file(self):
        self.assertEqual(TAKER_FEE, self.connector._default_fee_percent)
        for order_type, is_maker, percent in (
            (OrderType.LIMIT_MAKER, None, MAKER_FEE), (OrderType.LIMIT, None, TAKER_FEE),
            (OrderType.LIMIT, True, MAKER_FEE), (OrderType.LIMIT_MAKER, False, TAKER_FEE),
        ):
            for side in (TradeType.BUY, TradeType.SELL):
                with self.subTest(order_type=order_type, is_maker=is_maker, side=side):
                    fee = self.connector.get_fee("COIN", "USD", order_type, side, Decimal(1), Decimal(99), is_maker)
                    self.assertEqual((percent, []), (fee.percent, fee.flat_fees))

    async def test_with_these_fees_an_order_goes_out_and_holds_what_it_can_cost(self):
        """Without them none is sent. The hold has the fee of a taker, also for an order that is post-only."""
        await self.get_ready_to_trade()
        order_id, tracker = (
            self.connector.buy(self.PAIR, Decimal(1), OrderType.LIMIT_MAKER, Decimal(99)), self.connector._order_tracker)
        await self.until(lambda: order_id in tracker.all_orders and not tracker.all_orders[order_id].is_pending_create)
        self.assertEqual([order_id], list(self.stand_in.orders))
        self.assertEqual([order_id], list(self.connector.in_flight_orders))
        self.assertEqual({order_id: ("USD", 99 * (1 + TAKER_FEE))}, self.connector._holds)

    async def test_paper_trading_shows_the_polled_prices_without_a_key(self):
        AllConnectorSettings.initialize_paper_trade_settings(["crypto_com"])
        self.assertIn("crypto_com_paper_trade", AllConnectorSettings.get_connector_settings())
        paper = create_paper_trade_market("crypto_com", [self.PAIR])
        await paper.start_network()
        try:
            await self.until(lambda: paper.ready and paper.get_price(self.PAIR, True) == 101)
        finally:
            await paper.stop_network()
        self.assertEqual({"GET"}, {request.method for request in self.stand_in.requests})


class TestWhatTheOrderTestsStandOn(CryptoComOrdersTestCase):
    async def test_it_is_the_real_file_and_the_real_entry_in_the_settings(self):
        """With a file of their own in its place, the tests of this file would pass or fail by what has run before them."""
        self.assertIs(utils, sys.modules[utils.__name__])
        setting = AllConnectorSettings.get_connector_settings()[CONSTANTS.EXCHANGE_NAME]
        self.assertIs(utils.KEYS, setting.config_keys)
        self.assertIs(utils.DEFAULT_FEES, setting.trade_fee_schema)

    async def test_no_fee_of_the_owner_is_one_of_the_file(self):
        """Otherwise no test could tell which of them the connector has taken."""
        self.assertEqual(self.DEFAULT_TAKER_FEE, self.connector._default_fee_percent)
        self.assertEqual(TradeFeeSchema(None, MAKER_FEE, self.DEFAULT_TAKER_FEE), utils.DEFAULT_FEES)
        self.assertEqual(4, len({self.MAKER_FEE, self.TAKER_FEE, MAKER_FEE, self.DEFAULT_TAKER_FEE}))


if __name__ == "__main__":
    unittest.main()
