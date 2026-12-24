"""Every test the fork added must still be defined, unless it was retired on purpose.

A merge can drop a test without a conflict, and a test that is gone cannot fail.
"""

import ast
import hashlib
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]

# SHA-256 of the test IDs in upgrade/fork_added_tests.txt, in file order, joined by LF.
FORK_ADDED_SHA256 = "f77a5f9589813676b5cf9449d3f173530c38f396fdd5d05b218cd91461a3edbe"


def listed_tests(name):
    lines = (REPO_ROOT / "upgrade" / name).read_text(encoding="utf-8").splitlines()
    return [line.strip() for line in lines if line.strip() and not line.startswith("#")]


def defined_functions(source):
    """The functions a module defines, as "function" or "Class::method".

    A later class or function of the same name replaces the earlier one, as it does when
    Python loads the module: the tests of the earlier one never run.
    """
    functions = (ast.FunctionDef, ast.AsyncFunctionDef)
    by_name = {}
    for node in ast.parse(source).body:
        if isinstance(node, functions):
            by_name[node.name] = [node.name]
        elif isinstance(node, ast.ClassDef):
            by_name[node.name] = [f"{node.name}::{item.name}" for item in node.body if isinstance(item, functions)]
    return {function for group in by_name.values() for function in group}


def lost_and_still_defined(root, fork_added, retired):
    """The fork-added tests that are neither defined nor retired, and the retired tests that are still defined."""
    defined = set()
    for name in {test.split("::")[0] for test in [*fork_added, *retired]}:
        path = root / name
        if path.is_file():
            defined.update(f"{name}::{function}" for function in defined_functions(path.read_bytes()))
    return sorted(set(fork_added) - set(retired) - defined), sorted(set(retired) & defined)


class TestForkAddedTests(unittest.TestCase):
    maxDiff = None

    def test_each_one_is_defined_or_retired_and_no_retired_one_is_defined(self):
        lost, still_defined = lost_and_still_defined(
            REPO_ROOT, listed_tests("fork_added_tests.txt"), listed_tests("retired_tests.txt"))
        self.assertEqual([], lost, "fork-added tests that are neither defined nor retired")
        self.assertEqual([], still_defined, "retired tests that are still defined")

    def test_the_list_of_fork_added_tests_is_whole(self):
        # The list never changes: a test taken off it would be lost without a trace.
        fork_added = listed_tests("fork_added_tests.txt")
        self.assertEqual(2567, len(fork_added))
        self.assertEqual(2567, len(set(fork_added)))
        # The counts alone would miss one test exchanged for another.
        self.assertEqual(FORK_ADDED_SHA256, hashlib.sha256("\n".join(fork_added).encode("utf-8")).hexdigest())

    def test_a_lost_test_and_a_retired_test_that_is_back_are_found(self):
        source = (
            "class TestTwice:\n"
            "    def test_replaced(self): pass\n"
            "class TestTwice:\n"
            "    def test_kept(self): pass\n"
            "    async def test_async(self): pass\n"
            "    # def test_commented_out(self): pass\n"
            "def test_function(): pass\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "test_a.py").write_text(source, encoding="utf-8")
            kept = ["test_a.py::TestTwice::test_kept", "test_a.py::TestTwice::test_async", "test_a.py::test_function"]
            lost = [
                "test_a.py::TestOther::test_kept",
                "test_a.py::TestTwice::test_commented_out",
                "test_a.py::TestTwice::test_replaced",
                "test_gone.py::test_function",
            ]
            self.assertEqual((lost, []), lost_and_still_defined(Path(tmp), kept + lost, []))
            self.assertEqual(([], []), lost_and_still_defined(Path(tmp), kept + lost, lost))
            self.assertEqual(([], [kept[0]]), lost_and_still_defined(Path(tmp), kept, [kept[0]]))


if __name__ == "__main__":
    unittest.main()
