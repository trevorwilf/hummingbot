"""The rate source registry must hold every rate source exactly once.

The registry was merged by hand from both parents (upgrade/RESOLUTION_RULES.md). A source
dropped there cannot be selected any more, and a name written twice silently keeps only
its last class.
"""

import ast
import importlib
import inspect
import pkgutil
import unittest
from collections import Counter

from hummingbot.core.rate_oracle import rate_oracle, sources
from hummingbot.core.rate_oracle.rate_oracle import RATE_ORACLE_SOURCES
from hummingbot.core.rate_oracle.sources.failover_rate_source import FailoverRateSource
from hummingbot.core.rate_oracle.sources.nonkyc_rate_source import NonkycRateSource
from hummingbot.core.rate_oracle.sources.rate_source_base import RateSourceBase


def registry_entries(source):
    """The registry's (name, class name) pairs as written in the source text.

    The loaded dictionary cannot show a repeated name: Python keeps the last one.
    """
    for node in ast.parse(source).body:
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == "RATE_ORACLE_SOURCES" for target in node.targets
        ):
            return [(key.value, value.id) for key, value in zip(node.value.keys, node.value.values)]
    raise AssertionError("RATE_ORACLE_SOURCES is not assigned at module level")


def repeated(items):
    return sorted(item for item, count in Counter(items).items() if count > 1)


def defined_rate_sources():
    """Every rate source class defined in the sources package."""
    found = set()
    for info in pkgutil.iter_modules(sources.__path__, sources.__name__ + "."):
        module = importlib.import_module(info.name)
        for _, cls in inspect.getmembers(module, inspect.isclass):
            if issubclass(cls, RateSourceBase) and cls is not RateSourceBase and cls.__module__ == module.__name__:
                found.add(cls)
    return found


class TestRateSourceRegistry(unittest.TestCase):
    def test_each_name_and_each_class_is_written_once(self):
        entries = registry_entries(inspect.getsource(rate_oracle))
        self.assertEqual(len(RATE_ORACLE_SOURCES), len(entries))
        self.assertEqual([], repeated(name for name, _ in entries))
        self.assertEqual([], repeated(cls for _, cls in entries))

    def test_every_defined_source_is_registered(self):
        self.assertEqual(
            sorted(cls.__name__ for cls in defined_rate_sources()),
            sorted(cls.__name__ for cls in RATE_ORACLE_SOURCES.values()),
        )

    def test_each_source_is_registered_under_its_own_name(self):
        # Two sources under each other's names pass every check above. The name is read
        # without running the constructor, because some constructors need arguments.
        # Failover reports the name of its active source; the next test covers it.
        registered = {name: cls for name, cls in RATE_ORACLE_SOURCES.items() if cls is not FailoverRateSource}
        self.assertEqual(
            {name: name for name in registered},
            {name: cls.__new__(cls).name for name, cls in registered.items()},
        )

    def test_the_forks_own_sources_are_registered(self):
        self.assertIs(NonkycRateSource, RATE_ORACLE_SOURCES.get("nonkyc"))
        self.assertIs(FailoverRateSource, RATE_ORACLE_SOURCES.get("failover"))

    def test_a_repeated_entry_is_found(self):
        entries = registry_entries('RATE_ORACLE_SOURCES = {"a": A, "b": B, "a": C, "d": B}\n')
        self.assertEqual(["a"], repeated(name for name, _ in entries))
        self.assertEqual(["B"], repeated(cls for _, cls in entries))


if __name__ == "__main__":
    unittest.main()
