"""The package lighter-sdk is an optional extra. Only the connectors for the exchange Lighter need it."""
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
import sys
from types import SimpleNamespace

sys.modules["lighter"] = None

from hummingbot.client.settings import AllConnectorSettings
from hummingbot.user.user_balances import UserBalances


async def main():
    print("listed", *AllConnectorSettings.get_connector_settings())
    for name in sys.argv[1:]:
        keys = {f"{name}_l1_address": "none"}
        print("without", name, await UserBalances.instance().add_exchange(name, None, **keys))
    sys.modules["lighter"] = SimpleNamespace(SignerClient="the class of the package")
    for name in sys.argv[1:]:
        connector = UserBalances.connect_market(name, None, **{f"{name}_l1_address": "none"})
        print("with", name, connector._signer_client_class)


asyncio.run(main())
"""


class TestLighterIsOptional(unittest.TestCase):
    def test_the_exchanges_are_listed_and_choosing_lighter_names_the_extra(self):
        result = subprocess.run(
            [sys.executable, "-c", PROGRAM, *CONNECTORS],
            cwd=REPO_ROOT, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=110,
        )
        self.assertEqual(0, result.returncode, result.stderr)
        lines = result.stdout.splitlines()

        listed = next(line for line in lines if line.startswith("listed ")).split()
        for name in (*CONNECTORS, "nonkyc", "binance"):
            self.assertIn(name, listed)
        for name in CONNECTORS:
            with self.subTest(name=name):
                answer = next(line for line in lines if line.startswith(f"without {name} "))
                self.assertIn("need the package lighter-sdk", answer)
                self.assertIn("the optional extra 'lighter'", answer)
                # With the package, the same choice gives a connector.
                self.assertIn(f"with {name} the class of the package", lines)


if __name__ == "__main__":
    unittest.main()
