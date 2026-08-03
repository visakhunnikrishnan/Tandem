"""Integration tests for PeerConnection over real loopback TCP sockets."""

import socket
import threading
import time
import unittest

from tandem.crypto import FrameCipher
from tandem.network import PeerConnection
from tandem.protocol import (
    ClipboardDataMessage,
    KeyEventMessage,
    MessageType,
    MouseMoveMessage,
    PingMessage,
)


def _make_pair():
    """Create a connected loopback TCP socket pair."""
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    client = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    client.connect(server.getsockname())
    accepted, _ = server.accept()
    server.close()
    return client, accepted


class _Side:
    """One end of a connection, collecting received messages."""

    def __init__(self, sock, interval=0.1, timeout=0.4):
        self.messages = []
        self.disconnected = threading.Event()
        self.msg_event = threading.Event()
        self.conn = PeerConnection(
            sock=sock,
            on_message=self._on_message,
            on_disconnect=self.disconnected.set,
            keepalive_interval=interval,
            keepalive_timeout=timeout,
        )

    def _on_message(self, msg):
        self.messages.append(msg)
        self.msg_event.set()

    def start(self):
        self.conn.start()

    def stop(self):
        self.conn.stop()


class TestPeerConnection(unittest.TestCase):
    def setUp(self):
        sock_a, sock_b = _make_pair()
        self.a = _Side(sock_a)
        self.b = _Side(sock_b)

    def tearDown(self):
        self.a.stop()
        self.b.stop()

    def _wait_for(self, side, count, timeout=2.0):
        deadline = time.monotonic() + timeout
        while len(side.messages) < count and time.monotonic() < deadline:
            side.msg_event.wait(0.05)
            side.msg_event.clear()
        return len(side.messages) >= count

    def test_message_roundtrip(self):
        self.a.start()
        self.b.start()

        self.a.conn.send(MouseMoveMessage(dx=3.0, dy=-4.0))
        self.a.conn.send(KeyEventMessage(msg_type=MessageType.KEY_DOWN, keycode=9))
        self.a.conn.send(
            ClipboardDataMessage(content_type="text", data=b"hello across machines")
        )

        self.assertTrue(self._wait_for(self.b, 3))
        types = [m.msg_type for m in self.b.messages[:3]]
        self.assertEqual(
            types,
            [MessageType.MOUSE_MOVE, MessageType.KEY_DOWN, MessageType.CLIPBOARD_DATA],
        )
        self.assertEqual(self.b.messages[2].data, b"hello across machines")

    def test_idle_connection_stays_alive_via_heartbeat(self):
        # No app traffic at all: pings alone must keep both sides connected
        # well past the keepalive timeout (0.4s here).
        self.a.start()
        self.b.start()
        time.sleep(1.2)
        self.assertFalse(self.a.disconnected.is_set())
        self.assertFalse(self.b.disconnected.is_set())

    def test_pings_suppressed_while_traffic_flows(self):
        # While a side streams events, it must not also send pings.
        pings = {"a": [], "b": []}

        def patch(side, key):
            orig = side.conn.send

            def counting_send(msg):
                if isinstance(msg, PingMessage):
                    pings[key].append(msg)
                return orig(msg)

            side.conn.send = counting_send

        patch(self.a, "a")
        patch(self.b, "b")
        self.a.start()
        self.b.start()

        end = time.monotonic() + 0.8
        while time.monotonic() < end:
            self.a.conn.send(MouseMoveMessage(dx=1.0, dy=1.0))
            time.sleep(0.02)

        # The streaming side proved itself alive via traffic, so pings must
        # be (nearly) absent. A loaded CI runner can stall the sender past
        # the keepalive interval and let the odd ping slip out, so allow a
        # small remainder — what matters is staying far below the idle
        # heartbeat rate (~8 pings in this window).
        self.assertLessEqual(len(pings["a"]), 2)
        self.assertFalse(self.b.disconnected.is_set())

        # Once quiet, heartbeats flow again (at least one side pings; the
        # other side's pongs count as its own liveness proof) and the
        # connection stays healthy well past the timeout.
        time.sleep(1.0)
        self.assertGreater(len(pings["a"]) + len(pings["b"]), 0)
        self.assertFalse(self.a.disconnected.is_set())
        self.assertFalse(self.b.disconnected.is_set())

    def test_peer_death_detected(self):
        self.a.start()
        self.b.start()
        self.b.stop()  # simulate the peer dying
        self.assertTrue(self.a.disconnected.wait(2.0))

    def test_disconnect_fires_exactly_once(self):
        calls = []
        sock_a, sock_b = _make_pair()
        conn = PeerConnection(
            sock=sock_a,
            on_message=lambda m: None,
            on_disconnect=lambda: calls.append(1),
            keepalive_interval=0.1,
            keepalive_timeout=0.3,
        )
        conn.start()
        sock_b.close()  # both the recv loop and keepalive will notice
        time.sleep(1.0)
        self.assertEqual(len(calls), 1)
        conn.stop()

    def test_encrypted_roundtrip(self):
        key, nonce = b"p" * 32, b"q" * 32
        self.a.conn.enable_encryption(FrameCipher.for_role("server", key, nonce))
        self.b.conn.enable_encryption(FrameCipher.for_role("client", key, nonce))
        self.a.start()
        self.b.start()

        self.a.conn.send(MouseMoveMessage(dx=7.0, dy=8.0))
        self.b.conn.send(
            ClipboardDataMessage(content_type="text", data=b"sealed both ways")
        )

        self.assertTrue(self._wait_for(self.b, 1))
        self.assertTrue(self._wait_for(self.a, 1))
        self.assertEqual(self.b.messages[0].msg_type, MessageType.MOUSE_MOVE)
        self.assertEqual(self.a.messages[0].data, b"sealed both ways")

    def test_encrypted_wire_hides_plaintext(self):
        # Sniff the raw TCP bytes: the payload must not appear on the wire.
        key, nonce = b"p" * 32, b"q" * 32
        self.a.conn.enable_encryption(FrameCipher.for_role("server", key, nonce))
        secret = b"password123-typed-by-user"
        raw_b = self.b.conn._sock
        self.a.conn.send(ClipboardDataMessage(content_type="text", data=secret))
        raw_b.settimeout(2.0)
        wire = raw_b.recv(4096)
        self.assertNotIn(secret, wire)
        self.assertGreater(len(wire), len(secret))  # nonce + tag overhead

    def test_key_mismatch_drops_connection(self):
        self.a.conn.enable_encryption(
            FrameCipher.for_role("server", b"p" * 32, b"q" * 32)
        )
        self.b.conn.enable_encryption(
            FrameCipher.for_role("client", b"X" * 32, b"q" * 32)
        )
        self.a.start()
        self.b.start()
        self.a.conn.send(MouseMoveMessage(dx=1.0, dy=1.0))
        # b cannot authenticate the frame and must drop the connection
        self.assertTrue(self.b.disconnected.wait(2.0))
        self.assertEqual(self.b.messages, [])

    def test_garbage_frame_drops_connection_safely(self):
        # A frame with an absurd length prefix must close the connection,
        # not blow up or allocate 4 GB.
        self.a.start()
        raw_b = self.b.conn._sock
        raw_b.sendall(b"\xff\xff\xff\xff" + b"junk!")
        self.assertTrue(self.a.disconnected.wait(2.0))


if __name__ == "__main__":
    unittest.main()
