"""Coverage for doctor, clipboard edge paths, discovery helpers, permissions."""

import contextlib
import io
import unittest

from tandem.clipboard import write_clipboard
from tandem.discovery import (
    SERVICE_TYPE,
    TandemDiscovery,
    _sanitize,
    order_candidate_hosts,
)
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

    def test_local_ips_shape(self):
        ips = TandemDiscovery._get_local_ips()
        self.assertGreater(len(ips), 0)
        for ip in ips:
            self.assertEqual(len(ip.split(".")), 4)
        self.assertNotIn("127.0.0.1", ips[1:])  # loopback only as last resort

    def test_candidate_ordering_lan_before_cgnat(self):
        # Regression: a Tailscale 100.64/10 address advertised first must not
        # be dialed before the real LAN address.
        ordered = order_candidate_hosts(["100.64.0.1", "192.168.29.137"])
        self.assertEqual(ordered, ["192.168.29.137", "100.64.0.1"])

    def test_candidate_ordering_full_spread(self):
        ordered = order_candidate_hosts(
            ["100.99.1.1", "8.8.8.8", "10.0.0.5", "mac.local", "172.16.1.2"]
        )
        self.assertEqual(ordered[:2], ["10.0.0.5", "172.16.1.2"])  # private first
        self.assertEqual(ordered[-1], "100.99.1.1")  # CGNAT last
        self.assertIn("mac.local", ordered[2:-1])  # hostnames in the middle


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
