"""Paper trading has no keys. So there is none on an exchange that gives its prices only to a signed request.

robinhood, webull and crypto_com are made in other phases. A test about one of them takes the real class as soon as it
is there, and a made-up one until then. Nothing in here starts a connector, so nothing asks for anything.
"""
import importlib.util
import sys
from test.hummingbot.connector.utilities.polled_exchange.plain_polled_exchange import PlainExchangeWithDepth
from test.isolated_asyncio_wrapper_test_case import IsolatedAsyncioWrapperTestCase
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

from hummingbot.client.config.config_helpers import get_connector_class
from hummingbot.client.settings import AllConnectorSettings, ConnectorSetting, ConnectorType
from hummingbot.connector.exchange.kraken.kraken_api_order_book_data_source import KrakenAPIOrderBookDataSource
from hummingbot.connector.exchange.paper_trade import create_paper_trade_market
from hummingbot.connector.exchange.paper_trade.paper_trade_exchange import PaperTradeExchange
from hummingbot.connector.utilities.polled_exchange.polled_order_book_data_source import PolledOrderBookDataSource
from hummingbot.core.connector_manager import ConnectorManager
from hummingbot.core.data_type.trade_fee import TradeFeeSchema


def has_class(name: str) -> bool:
    """Whether the file with the connector class of this exchange is there."""
    package = f"hummingbot.connector.exchange.{name}"
    return (importlib.util.find_spec(package) is not None
            and importlib.util.find_spec(f"{package}.{name}_exchange") is not None)


def setting_of(name: str) -> ConnectorSetting:
    """What the settings have of an exchange. The two empty keys are the ones that the made-up class asks for."""
    return ConnectorSetting(
        name=name, type=ConnectorType.Exchange, example_pair="COIN-USD", centralised=True, use_ethereum_wallet=False,
        trade_fee_schema=TradeFeeSchema(),
        config_keys={"key": SimpleNamespace(value=""), "secret": SimpleNamespace(value="")},
        is_sub_domain=False, parent_name=None, domain_parameter=None, use_eth_gas_lookup=False)


class PaperTradeRefusesKeyedMarketDataTests(IsolatedAsyncioWrapperTestCase):
    PAIR = "COIN-USD"
    MADE_UP = "made_up_polled"  # no exchange has this name

    def enter_in_settings(self, name: str):
        """Until the end of the test."""
        patcher = patch.dict(AllConnectorSettings.get_connector_settings(), {name: setting_of(name)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def make_up(self, name: str, needs_keys: bool) -> type:
        """
        Until the end of the test there is an exchange with this name. Only for a name without a class of its own.

        The class can be built without a key. So if there is no paper market of it, that is only because of what it says
        about its prices.
        """
        setting = setting_of(name)
        made_up = type(setting.class_name(), (PlainExchangeWithDepth,), {"MARKET_DATA_NEEDS_KEYS": needs_keys})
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

    def assert_exchange_is_refused(self, name: str):
        """The real class counts from its first phase on, also as long as the settings do not know the exchange."""
        if not has_class(name):
            self.make_up(name, needs_keys=True)
        elif name not in AllConnectorSettings.get_connector_settings():
            self.enter_in_settings(name)
        self.assert_refused(name)

    async def test_robinhood_is_refused(self):
        self.assert_exchange_is_refused("robinhood")

    async def test_webull_is_refused(self):
        self.assert_exchange_is_refused("webull")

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
        """
        This exchange shows its prices to everybody. Its last phase enters it in the settings, and before that nobody
        can make a paper market of it. So until then a made-up class stands in that says the same about its prices.
        """
        name = "crypto_com"
        if name not in AllConnectorSettings.get_connector_settings():
            name = self.MADE_UP
            self.make_up(name, needs_keys=False)
        self.assert_built(name, PolledOrderBookDataSource)
