"""The two retired controllers must stay exactly as upstream v2.18.0 ships them.

The owner never runs pmm_mister or lp_rebalancer. The upgrade takes upstream's files whole and
keeps the fork's hardening only as patches (upgrade/RESOLUTION_RULES.md).
"""

import hashlib
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]


def recorded_hashes(text):
    """{path: SHA-256} from upgrade/retired_controllers.sha256."""
    hashes = {}
    for line in text.splitlines():
        if line.strip() and not line.startswith("#"):
            digest, path = line.split()
            hashes[path] = digest
    return hashes


def actual_hashes(root):
    """{path: SHA-256} of every file of the two controllers.

    The recorded hashes are of the files as Git stores them, with LF line endings. A Windows
    checkout has CRLF, so the line endings are normalised first.
    """
    generic = root / "controllers" / "generic"
    files = [generic / "pmm_mister.py", *(generic / "lp_rebalancer").rglob("*")]
    return {
        path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()
        for path in files
        if path.is_file() and path.parent.name != "__pycache__"
    }


class TestRetiredControllers(unittest.TestCase):
    maxDiff = None

    def test_every_file_equals_upstream(self):
        # Compared as a whole, so a missing file and an added file fail as well.
        recorded = recorded_hashes((REPO_ROOT / "upgrade" / "retired_controllers.sha256").read_text(encoding="utf-8"))
        self.assertEqual(recorded, actual_hashes(REPO_ROOT))

    def test_only_the_line_endings_may_differ(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root / "controllers" / "generic" / "lp_rebalancer"
            (folder / "__pycache__").mkdir(parents=True)
            (folder / "__pycache__" / "lp_rebalancer.pyc").write_bytes(b"compiled")
            controller = root / "controllers" / "generic" / "pmm_mister.py"
            digest = hashlib.sha256(b"a = 1\nb = 2\n").hexdigest()
            upstream = recorded_hashes(f"# comment\n{digest}  controllers/generic/pmm_mister.py\n")

            for content in (b"a = 1\nb = 2\n", b"a = 1\r\nb = 2\r\n"):
                controller.write_bytes(content)
                self.assertEqual(upstream, actual_hashes(root))

            controller.write_bytes(b"a = 1\nb = 3\n")
            self.assertNotEqual(upstream, actual_hashes(root))

            controller.write_bytes(b"a = 1\nb = 2\n")
            (folder / "added.py").write_bytes(b"")
            self.assertNotEqual(upstream, actual_hashes(root))


if __name__ == "__main__":
    unittest.main()
