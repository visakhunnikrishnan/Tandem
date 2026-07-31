"""CLI subcommand tests (pairings / unpair) against isolated storage."""

import contextlib
import io
import tempfile
import unittest
from pathlib import Path

import tandem.security as security
from tandem.__main__ import main


class TestCliCommands(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self._orig = (security.CONFIG_DIR, security.PAIRING_FILE)
        security.CONFIG_DIR = Path(tmp.name)
        security.PAIRING_FILE = Path(tmp.name) / "pairing.json"
        self.addCleanup(self._restore)

    def _restore(self):
        security.CONFIG_DIR, security.PAIRING_FILE = self._orig

    def _run(self, argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            main(argv)
        return out.getvalue()

    def test_pairings_empty(self):
        self.assertIn("No saved pairings", self._run(["pairings"]))

    def test_pairings_lists_hosts(self):
        security.save_pairing("mac-b", b"k" * 32, b"s" * 16)
        security.save_pairing("mac-a", b"k" * 32, b"s" * 16)
        self.assertEqual(self._run(["pairings"]).split(), ["mac-a", "mac-b"])

    def test_unpair_removes(self):
        security.save_pairing("mac-a", b"k" * 32, b"s" * 16)
        self.assertIn("Removed pairing", self._run(["unpair", "mac-a"]))
        self.assertEqual(security.list_pairings(), [])

    def test_unpair_unknown_exits_nonzero(self):
        with self.assertRaises(SystemExit) as ctx, contextlib.redirect_stdout(
            io.StringIO()
        ):
            main(["unpair", "nobody"])
        self.assertEqual(ctx.exception.code, 1)

    def test_unpair_all(self):
        security.save_pairing("mac-a", b"k" * 32, b"s" * 16)
        security.save_pairing("mac-b", b"k" * 32, b"s" * 16)
        self.assertIn("Removed 2 pairing(s)", self._run(["unpair", "--all"]))
        self.assertEqual(security.list_pairings(), [])


if __name__ == "__main__":
    unittest.main()
