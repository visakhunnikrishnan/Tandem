"""End-to-end integration: two real TandemApp instances over loopback TCP.

Exercises the full stack — HELLO handshake, saved-pairing HMAC auth, the
switch to encrypted framing, control request/grant/release, and clipboard
transfer — without touching the real screen, cursor, or pasteboard (those
side-effecting calls are stubbed; everything protocol-side is real).
"""

import socket
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import tandem.security as security
from tandem.app import TandemApp
from tandem.config import TandemConfig
from tandem.protocol import MouseMoveMessage
from tandem.state import ControlMode

KEY, SALT = b"k" * 32, b"s" * 16


def _loopback_pair():
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    client = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    client.connect(server.getsockname())
    accepted, _ = server.accept()
    server.close()
    return client, accepted


class RecordingInjector:
    """Stands in for InputInjector; records calls instead of posting events."""

    def __init__(self):
        self.calls = []
        self.cursor_x = 100.0
        self.cursor_y = 100.0

    def __getattr__(self, name):
        def record(*args, **kwargs):
            self.calls.append((name, args))

        return record


class TestTwoAppSession(unittest.TestCase):
    def setUp(self):
        # Cursor/clipboard side effects must not touch the real session
        for target in ("show_cursor", "hide_cursor", "warp_cursor"):
            patcher = mock.patch(f"tandem.app.{target}")
            patcher.start()
            self.addCleanup(patcher.stop)
        self.clipboard_writes = []
        patcher = mock.patch(
            "tandem.app.read_clipboard", return_value=("text", b"integration-clip")
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch(
            "tandem.app.write_clipboard",
            side_effect=lambda ct, data: self.clipboard_writes.append((ct, data)),
        )
        patcher.start()
        self.addCleanup(patcher.stop)

        # Isolated pairing storage holding a valid pairing for both hostnames
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self._orig_paths = (security.CONFIG_DIR, security.PAIRING_FILE)
        security.CONFIG_DIR = Path(tmp.name)
        security.PAIRING_FILE = Path(tmp.name) / "pairing.json"
        self.addCleanup(self._restore_paths)
        security.save_pairing("host-a", KEY, SALT)
        security.save_pairing("host-b", KEY, SALT)

        self.app_a = TandemApp(TandemConfig(hostname="host-a", direction="right"))
        self.app_b = TandemApp(TandemConfig(hostname="host-b", direction="left"))
        self.app_a.injector = RecordingInjector()
        self.app_b.injector = RecordingInjector()
        self.addCleanup(self.app_a.shutdown)
        self.addCleanup(self.app_b.shutdown)

    def _restore_paths(self):
        security.CONFIG_DIR, security.PAIRING_FILE = self._orig_paths

    def _wait(self, predicate, timeout=5.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(0.02)
        return False

    def _connect(self):
        sock_a, sock_b = _loopback_pair()
        self.app_a._setup_connection(sock_a, is_initiator=True)
        self.app_b._setup_connection(sock_b, is_initiator=False)
        self.assertTrue(
            self._wait(
                lambda: self.app_a._authenticated and self.app_b._authenticated
            ),
            "handshake did not complete",
        )

    def test_full_session(self):
        self._connect()

        # Both sides authenticated, LOCAL, and encrypted
        self.assertEqual(self.app_a.state.mode, ControlMode.LOCAL)
        self.assertEqual(self.app_b.state.mode, ControlMode.LOCAL)
        self.assertEqual(self.app_a.peer_hostname, "host-b")
        self.assertEqual(self.app_b.peer_hostname, "host-a")
        self.assertIsNotNone(self.app_a.peer_connection._cipher)
        self.assertIsNotNone(self.app_b.peer_connection._cipher)

        # A's cursor hits its right edge -> A controls B
        self.app_a._on_edge_trigger(0.5)
        self.assertTrue(
            self._wait(lambda: self.app_a.state.mode == ControlMode.CONTROLLING)
        )
        self.assertEqual(self.app_b.state.mode, ControlMode.CONTROLLED)
        self.assertTrue(self.app_a.capture.suppressing)

        # B positioned its cursor at the entry edge (A exited right -> B enters left)
        entries = [
            c for c in self.app_b.injector.calls if c[0] == "set_cursor_from_entry"
        ]
        self.assertEqual(entries, [("set_cursor_from_entry", ("left", 0.5))])

        # A's clipboard traveled to B on the handoff
        self.assertTrue(self._wait(lambda: len(self.clipboard_writes) > 0))
        self.assertEqual(self.clipboard_writes[0], ("text", b"integration-clip"))

        # Forwarded input is injected on B
        self.app_a.peer_connection.send(MouseMoveMessage(dx=5.0, dy=-3.0))
        self.assertTrue(
            self._wait(
                lambda: any(c[0] == "move_mouse" for c in self.app_b.injector.calls)
            )
        )

        # B's virtual cursor reaches its return edge -> control flows back
        self.app_b._return_control_to_peer()
        self.assertTrue(
            self._wait(
                lambda: self.app_a.state.mode == ControlMode.LOCAL
                and self.app_b.state.mode == ControlMode.LOCAL
            )
        )
        self.assertFalse(self.app_a.capture.suppressing)
        # Leaving CONTROLLED force-released any held input on B
        self.assertIn("release_all", [c[0] for c in self.app_b.injector.calls])

    def test_edge_trigger_blocked_mid_drag(self):
        self._connect()
        self.app_a._local_buttons_down = 1
        self.app_a._on_edge_trigger(0.5)
        time.sleep(0.3)
        self.assertEqual(self.app_a.state.mode, ControlMode.LOCAL)
        self.assertEqual(self.app_b.state.mode, ControlMode.LOCAL)

    def test_disconnect_recovers_state(self):
        self._connect()
        self.app_a._on_edge_trigger(0.5)
        self.assertTrue(
            self._wait(lambda: self.app_b.state.mode == ControlMode.CONTROLLED)
        )

        # A dies mid-control; B must clean up and release injected input
        self.app_a.peer_connection.stop()
        self.assertTrue(
            self._wait(lambda: self.app_b.state.mode == ControlMode.DISCONNECTED)
        )
        self.assertIn("release_all", [c[0] for c in self.app_b.injector.calls])
        self.assertFalse(self.app_b._authenticated)

    def test_unauthenticated_input_dropped(self):
        sock_a, sock_b = _loopback_pair()
        self.app_b._setup_connection(sock_b, is_initiator=False)
        # Raw peer that never authenticates tries to inject input
        sock_a.sendall(MouseMoveMessage(dx=1.0, dy=1.0).to_bytes())
        time.sleep(0.5)
        self.assertEqual(self.app_b.injector.calls, [])
        sock_a.close()


if __name__ == "__main__":
    unittest.main()
