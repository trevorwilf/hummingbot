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
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

sys.modules["lighter"] = None

from typer.testing import CliRunner

from hummingbot.cli.main import app
from hummingbot.client.config.security import Security
from hummingbot.client.settings import AllConnectorSettings
from hummingbot.user.user_balances import UserBalances

names = sys.argv[1:]

# What is left in lighter/__init__.py after the damage.
damages = {
    "empty": "",
    "cut off": "class SignerClient(",
    "library": "raise OSError('the library cannot be read')",
}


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


async def refresh_all():
    # Binance is connected and has a balance. No other exchange has keys.
    user_balances = UserBalances.instance()
    user_balances._markets = {"binance": SimpleNamespace(get_all_balances=lambda: {"BTC": 1})}
    balances = await user_balances.all_balances_all_exchanges(None)
    return {"balances": balances, "answers": await user_balances.update_exchanges(None)}


def with_damaged_package(content):
    # A real package on the disk, so that Python itself finds the damage.
    with TemporaryDirectory() as folder:
        package = Path(folder, "lighter")
        package.mkdir()
        (package / "__init__.py").write_text(content, encoding="utf-8")
        sys.path.insert(0, folder)
        sys.modules.pop("lighter", None)
        try:
            return {
                "connect": {name: connect(name) for name in names},
                "keys": {name: asyncio.run(add(name, **made_up_keys(name))) for name in names},
                "all": asyncio.run(refresh_all()),
            }
        finally:
            sys.path.remove(folder)
            sys.modules.pop("lighter", None)


# As after a login that found no keys.
Security._decryption_done.set()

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
report["damaged"] = {damage: with_damaged_package(content) for damage, content in damages.items()}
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

    def test_a_damaged_package_stops_only_the_connectors_for_lighter(self):
        causes = {
            "empty": "(ImportError: cannot import name 'SignerClient'",
            "cut off": "(SyntaxError: ",
            "library": "(OSError: the library cannot be read)",
        }
        self.assertEqual(set(causes), set(self.report["damaged"]))
        for damage, cause in causes.items():
            report = self.report["damaged"][damage]
            answers = report["all"]["answers"]
            with self.subTest(damage=damage):
                self.assertEqual({"binance": {"BTC": 1}}, report["all"]["balances"])
                self.assertEqual("a request to the exchange", answers["binance"])
                self.assertEqual("API keys have not been added.", answers["nonkyc"])
            for name in CONNECTORS:
                with self.subTest(damage=damage, name=name):
                    exit_code, output = report["connect"][name]
                    self.assertEqual(4, exit_code)
                    for answer in (output, report["keys"][name], answers[name]):
                        self.assertIn("lighter-sdk, which is installed here but cannot be loaded", answer)
                        self.assertIn(cause, answer)


if __name__ == "__main__":
    unittest.main()
