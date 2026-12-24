"""setup.py and setup/environment.yml must each name a dependency once.

Both parents of the merge added aiomqtt, and Git kept both lines. Two lines for one package
can later drift apart into two different version limits.
"""

import ast
import re
import unittest
from collections import Counter
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]


def setup_requirements(source):
    """The install_requires list, read from the text: importing setup.py would run the build."""
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == "install_requires" for target in node.targets
        ):
            return ast.literal_eval(node.value)
    raise AssertionError("install_requires is not assigned in setup.py")


def environment_requirements(text):
    """The conda dependencies and the pip dependencies, as one list."""
    requirements = []
    for entry in yaml.safe_load(text)["dependencies"]:
        if isinstance(entry, dict):
            requirements.extend(entry["pip"])
        else:
            requirements.append(entry)
    return requirements


def dependency_name(requirement):
    """The package name without its version limits, in the spelling pip compares by."""
    name = re.split(r"[\s<>=!~;\[@]", requirement.strip(), maxsplit=1)[0]
    return re.sub(r"[-_.]+", "-", name).lower()


def repeated_names(requirements):
    counts = Counter(dependency_name(requirement) for requirement in requirements)
    return sorted(name for name, count in counts.items() if count > 1)


class TestDependencyLists(unittest.TestCase):
    def _assert_each_named_once(self, requirements):
        self.assertIn("aiomqtt", [dependency_name(requirement) for requirement in requirements])
        self.assertEqual([], repeated_names(requirements))

    def test_setup_py_names_each_dependency_once(self):
        source = (REPO_ROOT / "setup.py").read_text(encoding="utf-8")
        self._assert_each_named_once(setup_requirements(source))

    def test_environment_yml_names_each_dependency_once(self):
        text = (REPO_ROOT / "setup" / "environment.yml").read_text(encoding="utf-8")
        self._assert_each_named_once(environment_requirements(text))

    def test_a_repeated_dependency_is_found(self):
        self.assertEqual(
            ["aiomqtt", "ruamel-yaml"],
            repeated_names(setup_requirements(
                'install_requires = ["aiomqtt>=2.0.0", "ruamel.yaml>=0.2.5", "six", "aiomqtt", "Ruamel_YAML<1"]\n'
            )),
        )
        # Once in the conda section and once in the pip section is a repeat as well.
        self.assertEqual(
            ["aiomqtt"],
            repeated_names(environment_requirements(
                "dependencies:\n  - aiomqtt>=2.0.0\n  - pip>=23\n  - pip:\n    - aiomqtt==2.1\n"
            )),
        )


if __name__ == "__main__":
    unittest.main()
