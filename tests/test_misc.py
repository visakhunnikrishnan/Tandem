"""Coverage for doctor, clipboard edge paths, discovery helpers, permissions."""

import contextlib
import io
import unittest

from tandem.clipboard import write_clipboard
from tandem.discovery import SERVICE_TYPE, TandemDiscovery, _sanitize
from tandem.doctor import run_doctor
from tandem.permissions import check_accessibility


class TestDoctor(unittest.TestCase):
    def test_runs_all_checks(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            result = run_doctor(port=0)  # 0 -> ephemeral port, always bindable
        report = out.getvalue()
        self.assertIn(result, (0, 1))
        for fragment in ("Python", "display", "Encryption backend"):
            self.assertIn(fragment, report)


class TestClipboardEdgeCases(unittest.TestCase):
    def test_invalid_utf8_text_rejected(self):
        # Must refuse (and not clear the real pasteboard) on undecodable text
        self.assertFalse(write_clipboard("text", b"\xff\xfe\xfd"))

    def test_unknown_content_type_rejected(self):
        self.assertFalse(write_clipboard("carrier-pigeon", b"data"))


class TestDiscoveryHelpers(unittest.TestCase):
    def test_sanitize_hostname(self):
        self.assertEqual(
            _sanitize("Visakh's MacBook Pro.local"), "Visakh-s-MacBook-Pro-local"
        )
        self.assertEqual(_sanitize("...."), "tandem")
        self.assertEqual(_sanitize("plain-name"), "plain-name")

    def test_peer_lost_bookkeeping(self):
        lost = []
        disco = TandemDiscovery(
            hostname="me",
            port=59483,
            instance_id="abc123",
            on_peer_found=lambda *a: None,
            on_peer_lost=lost.append,
        )
        from zeroconf import ServiceStateChange

        service_name = f"peer-1.{SERVICE_TYPE}"
        disco._peers[service_name] = "peer-host"
        disco._on_state_change(
            None, SERVICE_TYPE, service_name, ServiceStateChange.Removed
        )
        self.assertEqual(lost, ["peer-host"])
        self.assertEqual(disco._peers, {})

    def test_unknown_peer_removal_ignored(self):
        lost = []
        disco = TandemDiscovery(
            hostname="me",
            port=59483,
            instance_id="abc123",
            on_peer_found=lambda *a: None,
            on_peer_lost=lost.append,
        )
        from zeroconf import ServiceStateChange

        disco._on_state_change(
            None, SERVICE_TYPE, f"stranger.{SERVICE_TYPE}", ServiceStateChange.Removed
        )
        self.assertEqual(lost, [])

    def test_local_ip_shape(self):
        ip = TandemDiscovery._get_local_ip()
        self.assertEqual(len(ip.split(".")), 4)


class TestPermissions(unittest.TestCase):
    def test_check_returns_bool(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            result = check_accessibility(verbose=True)
        self.assertIsInstance(result, bool)
        if not result:
            self.assertIn("Accessibility", err.getvalue())


if __name__ == "__main__":
    unittest.main()
