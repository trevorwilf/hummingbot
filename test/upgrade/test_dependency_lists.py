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
    """The install_requires list, read from the text: importing setup.py would run the build.

    Only a list that is written once and handed to setup() as it stands can be read this way.
    Any other use of the name could add a dependency unseen, so it is an error here.
    """
    nodes = list(ast.walk(ast.parse(source)))
    lists = [
        node.value for node in nodes
        if isinstance(node, ast.Assign) and [ast.unparse(target) for target in node.targets] == ["install_requires"]
    ]
    handed_over = [
        ast.unparse(keyword.value) for node in nodes if isinstance(node, ast.Call)
        for keyword in node.keywords if keyword.arg == "install_requires"
    ]
    uses = [node for node in nodes if isinstance(node, ast.Name) and node.id == "install_requires"]
    if len(lists) != 1 or handed_over != ["install_requires"] or len(uses) != 2:
        raise AssertionError("install_requires must be assigned once and passed to setup() unchanged")
    return ast.literal_eval(lists[0])


def environment_requirements(text):
    """The conda dependencies and the pip dependencies, as one list."""
    requirements = []
    for entry in yaml.safe_load(text)["dependencies"]:
        if isinstance(entry, dict):
            requirements.extend(entry["pip"])
        else:
            # A conda entry can name its channel: conda-forge::numpy is numpy.
            requirements.append(entry.split("::")[-1])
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
                "setup(install_requires=install_requires)\n"
            )),
        )
        # Once in the conda section and once in the pip section is a repeat as well.
        self.assertEqual(
            ["aiomqtt"],
            repeated_names(environment_requirements(
                "dependencies:\n  - aiomqtt>=2.0.0\n  - pip>=23\n  - pip:\n    - aiomqtt==2.1\n"
            )),
        )
        # So is one package named with and without its conda channel.
        self.assertEqual(
            ["numpy"],
            repeated_names(environment_requirements(
                "dependencies:\n  - numpy>=2.2.6\n  - conda-forge::numpy>=2.2.6\n  - conda-forge::six\n"
            )),
        )

    def test_a_setup_list_that_is_changed_later_is_refused(self):
        plain = 'install_requires = ["aiomqtt"]\n'
        handed_over = "setup(install_requires=install_requires)\n"
        self.assertEqual(["aiomqtt"], setup_requirements(plain + handed_over))
        for source in (
            plain + 'install_requires.append("aiomqtt>=2.0.0")\n' + handed_over,
            plain + 'install_requires.extend(["aiomqtt>=2.0.0"])\n' + handed_over,
            plain + 'install_requires += ["aiomqtt>=2.0.0"]\n' + handed_over,
            plain + 'install_requires = ["aiomqtt", "aiomqtt>=2.0.0"]\n' + handed_over,
            plain + 'alias = install_requires\nalias.append("aiomqtt>=2.0.0")\n' + handed_over,
            plain + 'setup(install_requires=install_requires + ["aiomqtt>=2.0.0"])\n',
            plain + "setup(install_requires=other)\n",
        ):
            with self.subTest(source=source):
                with self.assertRaises(AssertionError):
                    setup_requirements(source)


if __name__ == "__main__":
    unittest.main()
