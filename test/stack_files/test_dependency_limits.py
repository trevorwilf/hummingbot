"""The version limits of HB-6.4 in setup.py and setup/environment.yml.

They are in this folder because the gate runs it: test/upgrade is in none of its groups and is only collected.
"""

import ast
import re
import unittest

import yaml

from test.upgrade.test_dependency_lists import (
    REPO_ROOT,
    dependency_name,
    environment_requirements,
    setup_requirements,
)

# Older versions of these packages have known weaknesses. Upstream has lower limits, and caps on aiohttp and urllib3, so
# a later merge could bring the old versions back unnoticed.
LIMITS = {
    "aiohttp": ">=3.14.4",
    "cryptography": ">=48.0.1",
    "jaraco-context": ">=6.1.0",
    "pyopenssl": ">=26.5",
    "urllib3": ">=2.8.0,<3",
    "wheel": ">=0.46.2",
}
LIMITED_IN_SETUP_PY = ("aiohttp", "cryptography", "urllib3")


def setup_extras(source):
    """The optional extras, which setup() gets as a literal."""
    values = [
        keyword.value for node in ast.walk(ast.parse(source)) if isinstance(node, ast.Call)
        for keyword in node.keywords if keyword.arg == "extras_require"
    ]
    return ast.literal_eval(values[0]) if len(values) == 1 else values


def version_limits(requirements):
    return {
        dependency_name(requirement): re.sub(r"^[\w.-]+?(?=[\s<>=!~;\[@]|$)", "", requirement.strip()).strip()
        for requirement in requirements
    }


class TestDependencyLimits(unittest.TestCase):
    def setUp(self):
        self.setup_source = (REPO_ROOT / "setup.py").read_text(encoding="utf-8")
        self.in_setup = setup_requirements(self.setup_source)
        self.in_environment = environment_requirements(
            (REPO_ROOT / "setup" / "environment.yml").read_text(encoding="utf-8")
        )

    def test_versions_with_known_weaknesses_are_kept_out(self):
        in_environment = version_limits(self.in_environment)
        in_setup = version_limits(self.in_setup)
        self.assertEqual(LIMITS, {name: in_environment.get(name) for name in LIMITS})
        self.assertEqual(
            {name: LIMITS[name] for name in LIMITED_IN_SETUP_PY},
            {name: in_setup.get(name) for name in LIMITS if name in in_setup},
        )

    def test_bip_utils_comes_from_pypi(self):
        # The conda package cannot be installed together with the cryptography above, and conda does not say so: it
        # searches without an end.
        text = (REPO_ROOT / "setup" / "environment.yml").read_text(encoding="utf-8")
        entries = yaml.safe_load(text)["dependencies"]
        from_conda = [dependency_name(entry) for entry in entries if isinstance(entry, str)]
        from_pypi = [dependency_name(entry) for part in entries if isinstance(part, dict) for entry in part["pip"]]
        self.assertNotIn("bip-utils", from_conda)
        self.assertIn("bip-utils", from_pypi)

    def test_python_is_a_version_that_every_package_accepts(self):
        # On 3.13, bip-utils needs coincurve>=21, and bip32, which injective-py needs, does not accept that.
        self.assertEqual(">=3.11,<3.13", version_limits(self.in_environment)["python"])
        script = (REPO_ROOT / "build_hummingbot_nonkyc.sh").read_text(encoding="utf-8")
        self.assertEqual(["3.12"], re.findall(r'^PYTHON_VERSION="(.*)"$', script, re.M))

    def test_web3_stays_on_the_tested_major_version(self):
        self.assertEqual(">=7.16,<8", version_limits(self.in_environment)["web3"])

    def test_lighter_sdk_is_only_an_optional_extra(self):
        for requirements in (self.in_setup, self.in_environment):
            self.assertNotIn("lighter-sdk", [dependency_name(requirement) for requirement in requirements])
        self.assertEqual({"lighter": ["lighter-sdk==1.1.2"]}, setup_extras(self.setup_source))


if __name__ == "__main__":
    unittest.main()
