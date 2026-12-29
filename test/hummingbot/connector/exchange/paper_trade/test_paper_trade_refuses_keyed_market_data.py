"""Paper trading has no keys. So there is none on an exchange that gives its prices only to a signed request.

robinhood, webull and crypto_com are made in other phases. A test about one of them takes the real class as soon as it
is there, and a made-up one until then. Nothing in here starts a connector, so nothing asks for anything.
"""
import importlib.util
import os
import sys
import tempfile
from test.hummingbot.connector.utilities.polled_exchange.plain_polled_exchange import PlainExchangeWithDepth
from test.isolated_asyncio_wrapper_test_case import IsolatedAsyncioWrapperTestCase
from types import ModuleType, SimpleNamespace
from typing import Tuple
from unittest.mock import patch

from hummingbot.client.config.config_helpers import get_connector_class
from hummingbot.client.settings import AllConnectorSettings, ConnectorSetting, ConnectorType
from hummingbot.connector.exchange.kraken.kraken_api_order_book_data_source import KrakenAPIOrderBookDataSource
from hummingbot.connector.exchange.paper_trade import create_paper_trade_market
from hummingbot.connector.exchange.paper_trade.paper_trade_exchange import PaperTradeExchange
from hummingbot.connector.utilities.polled_exchange.polled_order_book_data_source import PolledOrderBookDataSource
from hummingbot.core.connector_manager import ConnectorManager
from hummingbot.core.data_type.trade_fee import TradeFeeSchema


def has_file(name: str, kind: str) -> bool:
    """Whether this exchange has the file with its connector class, kind "exchange", or the one with its fees, "utils"."""
    package = f"hummingbot.connector.exchange.{name}"
    return (importlib.util.find_spec(package) is not None
            and importlib.util.find_spec(f"{package}.{name}_{kind}") is not None)


def setting_of(name: str, keys: Tuple[str, ...] = ("key", "secret")) -> ConnectorSetting:
    """What the settings have of an exchange, with empty keys. Without other names they are those of the made-up class."""
    return ConnectorSetting(
        name=name, type=ConnectorType.Exchange, example_pair="COIN-USD", centralised=True, use_ethereum_wallet=False,
        trade_fee_schema=TradeFeeSchema(),
        config_keys={key: SimpleNamespace(value="") for key in keys},
        is_sub_domain=False, parent_name=None, domain_parameter=None, use_eth_gas_lookup=False)


class PaperTradeRefusesKeyedMarketDataTests(IsolatedAsyncioWrapperTestCase):
    PAIR = "COIN-USD"
    MADE_UP = "made_up_polled"  # no exchange has this name

    def enter_in_settings(self, name: str, **kwargs):
        """
        Until the end of the test. A connector on the shared base that is in the settings reads its fees from a file when it
        is made. So an exchange without that file gets one until then too.
        """
        if not has_file(name, "utils"):
            self.write_fees(name)
        patcher = patch.dict(AllConnectorSettings.get_connector_settings(), {name: setting_of(name, **kwargs)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def write_fees(self, name: str):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = os.path.join(folder.name, f"{name}_utils.py")
        with open(path, "w") as file:
            file.write("DEFAULT_FEES = [0.25, 0.5]\n")
        module_path = f"hummingbot.connector.exchange.{name}.{name}_utils"
        spec = importlib.util.spec_from_file_location(module_path, path)
        sys.modules[module_path] = importlib.util.module_from_spec(spec)
        self.addCleanup(sys.modules.pop, module_path, None)

    def make_up(self, name: str, needs_keys: bool) -> type:
        """
        Until the end of the test there is an exchange with this name. Only for a name without a class of its own.

        The class can be built without a key. So if there is no paper market of it, that is only because of what it says
        about its prices.
        """
        setting = setting_of(name)
        made_up = type(setting.class_name(), (PlainExchangeWithDepth,), {
            "MARKET_DATA_NEEDS_KEYS": needs_keys, "name": property(lambda _: name)})
        module = ModuleType(setting.module_path())
        setattr(module, made_up.__name__, made_up)
        # Not by patch.dict: at its end it would also throw out each module that was imported meanwhile.
        sys.modules[module.__name__] = module
        self.addCleanup(sys.modules.pop, module.__name__, None)
        self.enter_in_settings(name)
        return made_up

    def assert_refused(self, name: str, create=create_paper_trade_market):
        """If the class was built first, its error would come out as another one than a ValueError."""
        with patch.object(get_connector_class(name), "__init__", side_effect=AssertionError("It was built.")) as build:
            with self.assertRaises(ValueError) as refusal:
                create(name, [self.PAIR])
        build.assert_not_called()
        for part in (name, "gives prices only to a signed request", "paper trading on it is not possible"):
            self.assertIn(part, str(refusal.exception))

    def assert_built(self, name: str, data_source_class: type):
        paper_market = create_paper_trade_market(name, [self.PAIR])

        self.assertIs(PaperTradeExchange, type(paper_market))
        self.assertEqual(name, paper_market.name)
        data_source = paper_market.order_book_tracker.data_source
        self.assertIsInstance(data_source, data_source_class)
        self.assertEqual([self.PAIR], data_source._trading_pairs)
        self.assertIs(get_connector_class(name), type(data_source._connector))
        self.assertEqual(name, data_source._connector.name)

    def provide(self, name: str, needs_keys: bool, **kwargs):
        """
        The exchange has this name in any case. Its real class counts from its first phase on, also as long as the settings do
        not know the exchange. Only without that class a made-up one stands in, which says the same about its prices.
        """
        if not has_file(name, "exchange"):
            self.make_up(name, needs_keys)
        elif name not in AllConnectorSettings.get_connector_settings():
            self.enter_in_settings(name, **kwargs)

    async def test_robinhood_is_refused(self):
        self.provide("robinhood", needs_keys=True)
        self.assert_refused("robinhood")

    async def test_webull_is_refused(self):
        self.provide("webull", needs_keys=True)
        self.assert_refused("webull")

    async def test_a_class_is_refused_only_for_what_it_says_about_its_prices(self):
        made_up = self.make_up(self.MADE_UP, needs_keys=True)
        self.assert_refused(self.MADE_UP)

        made_up.MARKET_DATA_NEEDS_KEYS = False
        self.assert_built(self.MADE_UP, PolledOrderBookDataSource)

    async def test_a_bot_that_wants_such_a_paper_market_hears_why_and_gets_no_connector(self):
        self.make_up(self.MADE_UP, needs_keys=True)
        manager = ConnectorManager(client_config=None)  # the refusal comes before anybody reads it

        self.assert_refused(
            self.MADE_UP, create=lambda name, pairs: manager.create_connector(f"{name}_paper_trade", pairs))

        self.assertEqual({}, manager.connectors)

    async def test_kraken_is_built_as_before(self):
        """Its class says nothing about keys for the prices, like that of every exchange of the original project."""
        self.assert_built("kraken", KrakenAPIOrderBookDataSource)

    async def test_crypto_com_is_built(self):
        """This exchange shows its prices to everybody. Its last phase enters it in the settings, with these two keys."""
        self.provide("crypto_com", needs_keys=False, keys=("crypto_com_api_key", "crypto_com_secret_key"))
        self.assert_built("crypto_com", PolledOrderBookDataSource)
