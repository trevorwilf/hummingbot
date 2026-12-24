"""The package lighter-sdk is an optional extra. Only the connectors for the exchange Lighter need it."""
import json
import subprocess
import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
CONNECTORS = ("lighter", "lighter_testnet", "lighter_perpetual", "lighter_perpetual_testnet")

# It runs in a Python of its own, because in this one other tests have loaded the modules already. `None` in sys.modules
# makes `import lighter` fail as if the package were not installed.
PROGRAM = """
import asyncio
import json
import sys
from types import SimpleNamespace

sys.modules["lighter"] = None

from typer.testing import CliRunner

from hummingbot.cli.main import app
from hummingbot.client.settings import AllConnectorSettings
from hummingbot.user.user_balances import UserBalances

names = sys.argv[1:]


class SignerClient:
    def __init__(self, **arguments):
        self.arguments = arguments


async def no_request(market):
    return "a request to the exchange"


def made_up_keys(name):
    return {f"{name}_l1_address": "none", f"{name}_api_key_index": 3, f"{name}_api_private_key": "made up"}


def connect(name):
    # Without any key on its input the command ends before it could save something.
    result = CliRunner().invoke(app, ["connect", name, "--keys-stdin"], input="{}")
    return [result.exit_code, result.output]


async def add(name, **keys):
    return await UserBalances.instance().add_exchange(name, None, **keys)


async def create_signer(name):
    connector = UserBalances.connect_market(name, None, **made_up_keys(name))
    connector._account_index = 7
    signer = connector._create_signer_client()
    return [type(signer).__name__, getattr(signer, "arguments", None)]


# A connector that is created without the package would ask the exchange for the balances next.
UserBalances._update_balances = staticmethod(no_request)

report = {
    "listed": sorted(AllConnectorSettings.get_connector_settings()),
    "connect without": {name: connect(name) for name in names},
    "keys without": {name: asyncio.run(add(name, **made_up_keys(name))) for name in names},
    "no keys without": {name: asyncio.run(add(name)) for name in names},
    "no keys, other exchange": asyncio.run(add("binance")),
}
sys.modules["lighter"] = SimpleNamespace(SignerClient=SignerClient)
report["connect with"] = {name: connect(name) for name in names}
report["keys with"] = {name: asyncio.run(add(name, **made_up_keys(name))) for name in names}
report["no keys with"] = {name: asyncio.run(add(name)) for name in names}
report["signer"] = {name: asyncio.run(create_signer(name)) for name in names}
print(json.dumps(report))
"""


class TestLighterIsOptional(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        result = subprocess.run(
            [sys.executable, "-c", PROGRAM, *CONNECTORS],
            cwd=REPO_ROOT, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=110,
        )
        if result.returncode != 0:
            raise AssertionError(result.stderr)
        cls.report = json.loads(result.stdout.splitlines()[-1])

    def _assert_names_the_extra(self, answer):
        self.assertIn("need the package lighter-sdk", answer)
        self.assertIn("the optional extra 'lighter'", answer)
        self.assertIn("pip refuses to install the two together", answer)

    def test_the_exchanges_are_listed_and_choosing_lighter_names_the_extra(self):
        for name in (*CONNECTORS, "nonkyc", "binance"):
            self.assertIn(name, self.report["listed"])
        for name in CONNECTORS:
            with self.subTest(name=name):
                self._assert_names_the_extra(self.report["keys without"][name])
                # The same question before any key was added, as `hbot balance` asks it.
                self._assert_names_the_extra(self.report["no keys without"][name])
        self.assertEqual("API keys have not been added.", self.report["no keys, other exchange"])

    def test_the_connect_command_names_the_extra_before_it_asks_for_keys(self):
        for name in CONNECTORS:
            with self.subTest(name=name):
                exit_code, output = self.report["connect without"][name]
                self.assertEqual(4, exit_code)
                self._assert_names_the_extra(output)
                self.assertNotIn("missing required fields", output)

    def test_with_the_package_the_same_choices_go_on(self):
        for name in CONNECTORS:
            with self.subTest(name=name):
                self.assertIn("missing required fields on stdin", self.report["connect with"][name][1])
                self.assertEqual("a request to the exchange", self.report["keys with"][name])
                self.assertEqual("API keys have not been added.", self.report["no keys with"][name])

    def test_the_signer_is_an_instance_made_with_the_keys_of_the_connector(self):
        for name in CONNECTORS:
            with self.subTest(name=name):
                network = "testnet" if name.endswith("testnet") else "mainnet"
                self.assertEqual(
                    ["SignerClient", {
                        "url": f"https://{network}.zklighter.elliot.ai",
                        "account_index": 7,
                        "api_private_keys": {"3": "made up"},
                    }],
                    self.report["signer"][name],
                )


if __name__ == "__main__":
    unittest.main()
