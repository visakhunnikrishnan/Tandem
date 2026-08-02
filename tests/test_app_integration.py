"""End-to-end integration: real TandemApp instances over loopback TCP.

Exercises the full stack — HELLO handshake, saved-pairing HMAC auth, the
switch to encrypted framing, control request/grant/release, walk-through
relay across a three-machine chain, and clipboard transfer — without
touching the real screen, cursor, or pasteboard (those side-effecting calls
are stubbed; everything protocol-side is real).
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
from tandem.protocol import KeyEventMessage, MessageType, MouseMoveMessage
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

    def named(self, name):
        return [c for c in self.calls if c[0] == name]


class _AppHarness(unittest.TestCase):
    """Shared stubbing/pairing scaffolding for integration tests."""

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

        # Isolated pairing storage holding a valid pairing for every hostname
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self._orig_paths = (security.CONFIG_DIR, security.PAIRING_FILE)
        security.CONFIG_DIR = Path(tmp.name)
        security.PAIRING_FILE = Path(tmp.name) / "pairing.json"
        self.addCleanup(self._restore_paths)
        for host in ("host-a", "host-b", "host-c"):
            security.save_pairing(host, KEY, SALT)

    def _restore_paths(self):
        security.CONFIG_DIR, security.PAIRING_FILE = self._orig_paths

    def _make_app(self, config):
        app = TandemApp(config)
        app.injector = RecordingInjector()
        self.addCleanup(app.shutdown)
        return app

    def _wait(self, predicate, timeout=5.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(0.02)
        return False

    def _link(self, initiator, side_name, acceptor):
        """Wire two apps together over loopback; initiator dials `side_name`."""
        sock_i, sock_a = _loopback_pair()
        initiator._setup_connection(
            sock_i, is_initiator=True, side=initiator.sides[side_name]
        )
        acceptor._setup_connection(sock_a, is_initiator=False)


class TestTwoAppSession(_AppHarness):
    def setUp(self):
        super().setUp()
        self.app_a = self._make_app(TandemConfig(hostname="host-a", direction="right"))
        self.app_b = self._make_app(TandemConfig(hostname="host-b", direction="left"))

    def _connect(self):
        self._link(self.app_a, "right", self.app_b)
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
        # The wildcard peer got bound to the side complementary to A's claim
        self.assertEqual(self.app_b.sides["left"].hostname, "host-a")

        # A's cursor hits its right edge -> A controls B
        self.app_a._on_edge_trigger("right", 0.5)
        self.assertTrue(
            self._wait(lambda: self.app_a.state.mode == ControlMode.CONTROLLING)
        )
        self.assertEqual(self.app_b.state.mode, ControlMode.CONTROLLED)
        self.assertTrue(self.app_a.capture.suppressing)

        # B positioned its cursor at the entry edge (A sits on B's left)
        self.assertEqual(
            self.app_b.injector.named("set_cursor_from_entry"),
            [("set_cursor_from_entry", ("left", 0.5))],
        )

        # A's clipboard traveled to B on the handoff
        self.assertTrue(self._wait(lambda: len(self.clipboard_writes) > 0))
        self.assertEqual(self.clipboard_writes[0], ("text", b"integration-clip"))

        # Forwarded input is injected on B
        self.app_a.peer_connection.send(MouseMoveMessage(dx=5.0, dy=-3.0))
        self.assertTrue(
            self._wait(lambda: self.app_b.injector.named("move_mouse"))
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
        self.assertTrue(self.app_b.injector.named("release_all"))

    def test_edge_trigger_blocked_mid_drag(self):
        self._connect()
        self.app_a._local_buttons_down = 1
        self.app_a._on_edge_trigger("right", 0.5)
        time.sleep(0.3)
        self.assertEqual(self.app_a.state.mode, ControlMode.LOCAL)
        self.assertEqual(self.app_b.state.mode, ControlMode.LOCAL)

    def test_disconnect_recovers_state(self):
        self._connect()
        self.app_a._on_edge_trigger("right", 0.5)
        self.assertTrue(
            self._wait(lambda: self.app_b.state.mode == ControlMode.CONTROLLED)
        )

        # A dies mid-control; B must clean up and release injected input
        self.app_a.peer_connection.stop()
        self.assertTrue(
            self._wait(lambda: self.app_b.state.mode == ControlMode.DISCONNECTED)
        )
        self.assertTrue(self.app_b.injector.named("release_all"))
        self.assertFalse(self.app_b._authenticated)

    def test_unauthenticated_input_dropped(self):
        sock_a, sock_b = _loopback_pair()
        self.app_b._setup_connection(sock_b, is_initiator=False)
        # Raw peer that never authenticates tries to inject input
        sock_a.sendall(MouseMoveMessage(dx=1.0, dy=1.0).to_bytes())
        time.sleep(0.5)
        self.assertEqual(self.app_b.injector.calls, [])
        sock_a.close()


class TestThreeAppChain(_AppHarness):
    """A <-> B <-> C chain: walk-through relay, unwind, and failure modes."""

    def setUp(self):
        super().setUp()
        self.app_a = self._make_app(
            TandemConfig(hostname="host-a", right_neighbor="host-b")
        )
        self.app_b = self._make_app(
            TandemConfig(
                hostname="host-b", left_neighbor="host-a", right_neighbor="host-c"
            )
        )
        self.app_c = self._make_app(
            TandemConfig(hostname="host-c", left_neighbor="host-b")
        )

    def _connect_chain(self):
        self._link(self.app_a, "right", self.app_b)
        self._link(self.app_b, "right", self.app_c)
        self.assertTrue(
            self._wait(
                lambda: self.app_a.sides["right"].authenticated
                and self.app_b.sides["left"].authenticated
                and self.app_b.sides["right"].authenticated
                and self.app_c.sides["left"].authenticated
            ),
            "chain handshakes did not complete",
        )
        # Named neighbors were bound to the configured sides by hostname
        self.assertEqual(self.app_b.sides["left"].hostname, "host-a")
        self.assertEqual(self.app_b.sides["right"].hostname, "host-c")

    def _walk_to_c(self):
        """A takes control of B, then the cursor walks off B onto C."""
        self.app_a._on_edge_trigger("right", 0.5)
        self.assertTrue(
            self._wait(lambda: self.app_b.state.mode == ControlMode.CONTROLLED)
        )
        self.app_b._handoff_to("right", 0.4)
        self.assertTrue(
            self._wait(
                lambda: self.app_b.state.mode == ControlMode.RELAYING
                and self.app_c.state.mode == ControlMode.CONTROLLED
            ),
            "handoff to C did not complete",
        )
        self.assertEqual(self.app_a.state.mode, ControlMode.CONTROLLING)

    def test_walk_through_relay_and_back(self):
        self._connect_chain()
        self._walk_to_c()

        # C entered at its left edge at the handed-off height
        self.assertIn(
            ("set_cursor_from_entry", ("left", mock.ANY)),
            [
                (name, (args[0], mock.ANY))
                for name, args in self.app_c.injector.named("set_cursor_from_entry")
            ],
        )

        # A's input now lands on C — relayed through B, not injected there
        self.app_a.sides["right"].connection.send(MouseMoveMessage(dx=7.0, dy=1.0))
        self.app_a.sides["right"].connection.send(
            KeyEventMessage(msg_type=MessageType.KEY_DOWN, keycode=4, flags=0)
        )
        self.assertTrue(
            self._wait(
                lambda: self.app_c.injector.named("move_mouse")
                and self.app_c.injector.named("key_down")
            )
        )
        self.assertEqual(self.app_b.injector.named("move_mouse"), [])
        self.assertEqual(self.app_b.injector.named("key_down"), [])

        # Cursor walks back: C releases to B -> B is controlled again
        self.app_c._return_control_to_peer()
        self.assertTrue(
            self._wait(
                lambda: self.app_b.state.mode == ControlMode.CONTROLLED
                and self.app_c.state.mode == ControlMode.LOCAL
            )
        )
        self.assertEqual(self.app_a.state.mode, ControlMode.CONTROLLING)
        # B re-entered from its right edge
        self.assertEqual(
            self.app_b.injector.named("set_cursor_from_entry")[-1][1][0], "right"
        )

        # And finally back to A: everyone LOCAL
        self.app_b._return_control_to_peer()
        self.assertTrue(
            self._wait(
                lambda: self.app_a.state.mode == ControlMode.LOCAL
                and self.app_b.state.mode == ControlMode.LOCAL
            )
        )

    def test_clipboard_travels_the_whole_chain(self):
        self._connect_chain()
        self.app_a._on_edge_trigger("right", 0.5)
        self.assertTrue(
            self._wait(lambda: self.app_b.state.mode == ControlMode.CONTROLLED)
        )
        # A's clipboard reaches B directly and C via B's forwarding
        self.assertTrue(self._wait(lambda: len(self.clipboard_writes) >= 2))

    def test_downstream_death_returns_cursor_to_relay(self):
        self._connect_chain()
        self._walk_to_c()

        # C dies; the cursor falls back onto B and A never notices
        self.app_c.sides["left"].connection.stop()
        self.assertTrue(
            self._wait(lambda: self.app_b.state.mode == ControlMode.CONTROLLED)
        )
        self.assertEqual(self.app_a.state.mode, ControlMode.CONTROLLING)
        self.assertEqual(
            self.app_b.injector.named("set_cursor_from_entry")[-1][1][0], "right"
        )

    def test_upstream_death_unwinds_the_chain(self):
        self._connect_chain()
        self._walk_to_c()

        # A (the controller) dies; B forwards the release and everyone
        # returns to LOCAL with injected input cleaned up on C
        self.app_a.sides["right"].connection.stop()
        self.assertTrue(
            self._wait(
                lambda: self.app_b.state.mode == ControlMode.LOCAL
                and self.app_c.state.mode == ControlMode.LOCAL
            )
        )
        self.assertTrue(self.app_c.injector.named("release_all"))


if __name__ == "__main__":
    unittest.main()
