"""pytest must not be configured with the signal-based timeout method.

pytest-timeout's "signal" method needs SIGALRM, which Windows lacks. Upstream sets it in
pyproject.toml; the merge leaves it out (upgrade/RESOLUTION_RULES.md), and a later merge
could bring it back unnoticed.
"""

import re
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]

PYTEST_CONFIG_NAMES = (
    "pyproject.toml", "pytest.toml", ".pytest.toml", "pytest.ini", ".pytest.ini", "tox.ini", "setup.cfg",
)
# Matches the setting (timeout_method = "signal") and the option (--timeout-method=signal,
# --timeout-method signal, or the two as separate items of an addopts list).
SIGNAL_METHOD = re.compile(r"timeout[-_]method[\"'\s=,:]*signal")
COMMENT_LINE = re.compile(r"^\s*[#;].*$", re.MULTILINE)


def pytest_option_files(root):
    """The files that can give pytest an option: its configuration files, at the root or
    beside the tests, and the commands that start it."""
    files = [root / name for name in PYTEST_CONFIG_NAMES]
    for name in PYTEST_CONFIG_NAMES:
        files.extend((root / "test").rglob(name))
    files.append(root / "Makefile")
    files.extend((root / ".github" / "workflows").glob("*.yml"))
    return [path for path in files if path.is_file()]


def files_with_signal_method(root):
    return [
        path.relative_to(root).as_posix()
        for path in pytest_option_files(root)
        if SIGNAL_METHOD.search(COMMENT_LINE.sub("", path.read_text(encoding="utf-8")))
    ]


class TestPytestTimeoutMethod(unittest.TestCase):
    def test_no_signal_timeout_method_is_configured(self):
        scanned = [path.relative_to(REPO_ROOT).as_posix() for path in pytest_option_files(REPO_ROOT)]
        self.assertIn("pyproject.toml", scanned)
        self.assertIn("Makefile", scanned)
        self.assertEqual([], files_with_signal_method(REPO_ROOT))

    def _scan(self, name, text):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
            return files_with_signal_method(Path(tmp))

    def test_every_way_to_configure_it_is_found(self):
        for name, text in (
            ("pyproject.toml", '[tool.pytest.ini_options]\ntimeout = 120\ntimeout_method = "signal"\n'),
            ("pyproject.toml", '[tool.pytest.ini_options]\naddopts = [\n  "--timeout-method",\n  "signal",\n]\n'),
            ("pytest.ini", "[pytest]\naddopts = --timeout-method=signal\n"),
            ("test/hummingbot/pytest.ini", "[pytest]\ntimeout_method = signal\n"),
            ("Makefile", "test:\n\tpytest --timeout-method signal test/\n"),
            (".github/workflows/ci.yml", "run: pytest --timeout-method=signal test/\n"),
        ):
            with self.subTest(name=name, text=text):
                self.assertEqual([name], self._scan(name, text))

    def test_a_comment_or_another_method_is_not_reported(self):
        text = (
            "[tool.pytest.ini_options]\n"
            '# timeout_method = "signal" is left out on purpose\n'
            'timeout_method = "thread"\n'
        )
        self.assertEqual([], self._scan("pyproject.toml", text))


if __name__ == "__main__":
    unittest.main()
