"""The setting us_local for the rate source, and the first settings of the stack without a VPN, which name it."""
import asyncio
import subprocess
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from test.hummingbot.core.rate_oracle.sources.test_us_local_rate_source import (
    CountingPaperExchange,
    no_network,
    running_oracle,
    set_book,
)
from test.stack_files.stand_ins import BASH, REPO_ROOT
from unittest.mock import patch

import yaml

import hummingbot.core.rate_oracle.utils as rate_oracle_utils
from hummingbot.client.config import config_helpers
from hummingbot.client.config.client_config_map import (
    RATE_SOURCE_MODES,
    ClientConfigMap,
    RateSourceModeBase,
    UsLocalRateSourceMode,
)
from hummingbot.client.config.config_helpers import ClientConfigAdapter
from hummingbot.client.config.fee_overrides_config_map import fee_overrides_config_map
from hummingbot.client.settings import AllConnectorSettings
from hummingbot.core.rate_oracle.rate_oracle import RateOracle
from hummingbot.core.rate_oracle.sources.coinbase_advanced_trade_rate_source import CoinbaseAdvancedTradeRateSource
from hummingbot.core.rate_oracle.sources.us_local_rate_source import UsLocalRateSource

SEED = REPO_ROOT / "scripts" / "owner" / "us_stack" / "us_seed.sh"
CRYPTO_COM_UTILS = REPO_ROOT / "hummingbot" / "connector" / "exchange" / "crypto_com" / "crypto_com_utils.py"


class SettingsTestCase(unittest.TestCase):
    """Loading settings changes the oracle of the whole process. Each test has one of its own."""

    def setUp(self) -> None:
        super().setUp()
        for kept in (patch.object(RateOracle, "_shared_instance", None),
                     patch.object(rate_oracle_utils, "USD_EQUIVALENT_TOKENS", ["USD"])):
            kept.start()
            self.addCleanup(kept.stop)

    def assert_the_oracle_starts_and_asks_nobody(self, make_settings):
        """Calls make_settings and starts the oracle that these settings set, both without a network. Gives the settings."""
        async def start():
            with no_network() as tried:
                settings = make_settings()
                async with running_oracle(RateOracle.get_instance()) as oracle:
                    self.assertIs(UsLocalRateSource, type(oracle.source))
                    self.assertEqual("USD", oracle.quote_token)
                    self.assertEqual({"USD-USD": Decimal("1")}, oracle.prices)
            self.assertEqual([], tried)
            return settings

        # asyncio.run would leave the tests after this one without an event loop. The runner makes its loop before it
        # calls start: on Windows a new loop connects to itself, which no_network would refuse.
        with asyncio.Runner(loop_factory=asyncio.new_event_loop) as runner:
            return runner.run(start())


class TestUsLocalRateSourceMode(SettingsTestCase):
    def test_the_mode_is_registered_and_builds_the_local_source(self):
        self.assertIs(UsLocalRateSourceMode, RATE_SOURCE_MODES["us_local"])
        self.assertTrue(issubclass(UsLocalRateSourceMode, RateSourceModeBase))
        self.assertEqual({"name": "us_local"}, UsLocalRateSourceMode().model_dump())
        self.assertIs(UsLocalRateSource, type(UsLocalRateSourceMode().build_rate_source()))

    def test_the_setting_takes_the_name_the_saved_form_and_the_mode(self):
        for form in ("us_local", {"name": "us_local"}, UsLocalRateSourceMode()):
            with self.subTest(form=form):
                self.assertIs(UsLocalRateSourceMode, type(ClientConfigMap.validate_rate_oracle_source(form)))

    def test_the_settings_of_a_bot_give_the_oracle_the_local_source(self):
        self.assert_the_oracle_starts_and_asks_nobody(
            lambda: ClientConfigMap(rate_oracle_source={"name": "us_local"}, global_token={"global_token_name": "USD"}))

    def test_a_bot_without_this_setting_keeps_its_source(self):
        settings = ClientConfigMap()
        self.assertEqual("gate_io", settings.rate_oracle_source.name)
        self.assertEqual("gate_io", RateOracle.get_instance().source.name)

    def test_the_owner_can_choose_it_by_its_name_and_go_back(self):
        settings = ClientConfigAdapter(ClientConfigMap(global_token={"global_token_name": "USD"}))
        self.assert_the_oracle_starts_and_asks_nobody(lambda: setattr(settings, "rate_oracle_source", "us_local"))
        settings.rate_oracle_source = "gate_io"
        self.assertEqual("gate_io", RateOracle.get_instance().source.name)

    def test_the_setting_is_the_same_after_saving_and_loading(self):
        settings = ClientConfigAdapter(ClientConfigMap(rate_oracle_source="us_local", global_token={"global_token_name": "USD"}))
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "conf_client.yml"
            config_helpers.save_to_yml(path, settings)  # only logs a failure, so the new file has to show what was saved
            self.assertEqual({"name": "us_local"}, yaml.safe_load(path.read_text(encoding="utf-8"))["rate_oracle_source"])
            RateOracle._shared_instance = None  # from here on only the file can name the source
            with patch.object(config_helpers, "CLIENT_CONFIG_PATH", path):
                loaded = self.assert_the_oracle_starts_and_asks_nobody(config_helpers.load_client_config_map_from_file)
            self.assertIs(UsLocalRateSourceMode, type(loaded.rate_oracle_source.hb_config))


class TestTheChangeToUsLocalInARunningBot(SettingsTestCase):
    """The oracle has stored a price of another source when the owner chooses us_local. That price stays stored."""

    def setUp(self) -> None:
        super().setUp()
        # A MockPaperExchange enters itself into the settings of the whole process.
        for kept in (patch.dict(AllConnectorSettings.get_connector_settings()), patch.dict(fee_overrides_config_map)):
            kept.start()
            self.addCleanup(kept.stop)

    def run_a_bot_with_another_source(self, check):
        """
        Starts the oracle with coinbase_advanced_trade, whose only price is 61000 for BTC-USD, and registers a connector
        without any book. Then calls check with the settings, the oracle and the connector.
        """
        async def get_prices(source, quote_token=None):
            return {"BTC-USD": Decimal("61000")}

        async def run():
            with no_network() as tried:
                settings = ClientConfigAdapter(
                    ClientConfigMap(rate_oracle_source="coinbase_advanced_trade", global_token={"global_token_name": "USD"}))
                connector = CountingPaperExchange()
                async with running_oracle(RateOracle.get_instance()) as oracle:
                    self.assertIs(CoinbaseAdvancedTradeRateSource, type(oracle.source))
                    self.assertEqual({"BTC-USD": Decimal("61000")}, oracle.prices)
                    oracle.register_connector(connector)
                    check(settings, oracle, connector)
            self.assertEqual([], tried)

        # The runner is the one of assert_the_oracle_starts_and_asks_nobody, for the same two reasons.
        with patch.object(CoinbaseAdvancedTradeRateSource, "get_prices", get_prices), \
                asyncio.Runner(loop_factory=asyncio.new_event_loop) as runner:
            runner.run(run())

    def test_the_order_book_comes_before_the_price_of_the_source_before(self):
        def check(settings, oracle, connector):
            set_book(connector, "BTC-USD", 60000)
            connector.reads = 0
            self.assertEqual(Decimal("61000"), oracle.get_pair_rate("BTC-USD"))
            self.assertEqual(0, connector.reads)    # the other source has a stored price and reads no book
            settings.rate_oracle_source = "us_local"
            self.assertIs(UsLocalRateSource, type(oracle.source))
            self.assertEqual(Decimal("61000"), oracle.prices["BTC-USD"])
            self.assertEqual(Decimal("60000"), oracle.get_pair_rate("BTC-USD"))
            self.assertEqual(Decimal("1") / Decimal("60000"), oracle.get_pair_rate("USD-BTC"))
            self.assertEqual(2, connector.reads)
            settings.rate_oracle_source = "coinbase_advanced_trade"
            self.assertEqual(Decimal("61000"), oracle.get_pair_rate("BTC-USD"))
            self.assertEqual(2, connector.reads)

        self.run_a_bot_with_another_source(check)

    def test_a_book_without_a_price_does_not_bring_back_the_price_of_the_source_before(self):
        def check(settings, oracle, connector):
            connector.new_empty_order_book("BTC-USD")
            self.assertEqual(Decimal("61000"), oracle.get_pair_rate("BTC-USD"))
            settings.rate_oracle_source = "us_local"
            self.assertEqual(Decimal("61000"), oracle.prices["BTC-USD"])
            self.assertIsNone(oracle.get_pair_rate("BTC-USD"))
            self.assertIsNone(oracle.get_pair_rate("USD-BTC"))
            oracle.unregister_connector(connector.name)
            self.assertEqual(Decimal("61000"), oracle.get_pair_rate("BTC-USD"))

        self.run_a_bot_with_another_source(check)


@unittest.skipIf(BASH is None, "no working bash available")
class TestTheSeedOfTheStackWithoutAVpn(SettingsTestCase):
    def setUp(self) -> None:
        super().setUp()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.base = Path(folder.name)
        self.client = self.base / "api" / "data" / "bots" / "credentials" / "master_account" / "conf_client.yml"
        (self.base / "purse_panel").mkdir()
        (self.base / "purse_panel" / "purse_panel.py").write_text("# a page", encoding="utf-8")
        # A checkout on Windows can have other line ends, which a shell does not read.
        self.script = self.base / "seed.sh"
        self.script.write_text(SEED.read_text(encoding="utf-8"), encoding="utf-8", newline="\n")

    def seed(self):
        """Runs the seed as the stack does at every start, but for the owners and rights of the files. Gives the settings."""
        command = 'chown() { :; }; chmod() { :; }; script=$1; shift; . "$script"'
        done = subprocess.run([BASH, "-c", command, "us_seed.sh", self.script.as_posix(), self.base.as_posix()],
                              capture_output=True, text=True, encoding="utf-8", timeout=120)
        self.assertEqual(0, done.returncode, done.stderr)
        self.assertIn("[us-seed] ready", done.stdout)
        return yaml.safe_load(self.client.read_text(encoding="utf-8"))

    def test_the_first_settings_name_the_local_source_and_the_dollar(self):
        settings = self.seed()
        self.assertEqual({"name": "us_local"}, settings["rate_oracle_source"])
        self.assertEqual("USD", settings["global_token"]["global_token_name"])

    def test_the_first_settings_name_only_exchanges_for_paper_trade_that_exist(self):
        exchanges = self.seed()["paper_trade"]["paper_trade_exchanges"]
        self.assertEqual(["kraken", "coinbase_advanced_trade"], [name for name in exchanges if name != "crypto_com"])
        self.assertTrue("crypto_com" not in exchanges or CRYPTO_COM_UTILS.is_file())

    def test_a_new_bot_reads_the_first_settings_and_asks_nobody(self):
        settings = self.seed()
        self.assertIsNone(settings["instance_id"])  # the API gives each bot its own
        loaded = self.assert_the_oracle_starts_and_asks_nobody(lambda: ClientConfigMap(**{**settings, "instance_id": "a-bot"}))
        self.assertIs(UsLocalRateSourceMode, type(loaded.rate_oracle_source))

    def test_a_file_changed_by_the_owner_survives_a_second_run(self):
        self.seed()
        text = self.client.read_text(encoding="utf-8")
        changed = text.replace("  name: us_local\n", "  name: kraken_of_the_owner\n").replace("log_level: INFO", "log_level: DEBUG")
        self.assertNotEqual(text, changed)
        self.client.write_bytes(changed.encode("utf-8"))
        settings = self.seed()
        self.assertEqual(changed.encode("utf-8"), self.client.read_bytes())
        self.assertEqual("kraken_of_the_owner", settings["rate_oracle_source"]["name"])

    def test_an_empty_or_missing_file_is_written_again(self):
        first = self.seed()
        self.client.write_bytes(b"")
        self.assertEqual(first, self.seed())
        self.client.unlink()
        self.assertEqual(first, self.seed())


if __name__ == "__main__":
    unittest.main()
