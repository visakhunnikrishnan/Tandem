"""Protocol round-trip tests (pure Python, no macOS APIs)."""

import struct
import unittest

from tandem.protocol import (
    _HEADER,
    PROTOCOL_VERSION,
    AuthChallengeMessage,
    AuthResponseMessage,
    ClipboardDataMessage,
    ControlReleaseMessage,
    ControlRequestMessage,
    FlagsChangedMessage,
    GestureEventMessage,
    HelloAckMessage,
    HelloMessage,
    KeyEventMessage,
    MessageType,
    MouseButtonMessage,
    MouseDragMessage,
    MouseMoveMessage,
    MouseScrollMessage,
    PingMessage,
    ProtocolError,
    deserialize,
)


def roundtrip(msg):
    wire = msg.to_bytes()
    length, msg_type, seq = _HEADER.unpack(wire[:9])
    payload = wire[9:]
    assert length == len(payload) + 5
    return deserialize(MessageType(msg_type), seq, payload)


class TestRoundTrip(unittest.TestCase):
    def test_hello(self):
        out = roundtrip(HelloMessage(hostname="Mac-Studio.local", direction="left"))
        self.assertEqual(out.hostname, "Mac-Studio.local")
        self.assertEqual(out.direction, "left")
        self.assertEqual(out.version, PROTOCOL_VERSION)

    def test_hello_ack_unicode_hostname(self):
        out = roundtrip(HelloAckMessage(hostname="Máy-của-tôi", direction="right"))
        self.assertEqual(out.hostname, "Máy-của-tôi")

    def test_hello_v1_legacy_layout(self):
        # v1: version(B) name_len(H) name — no direction byte
        name = b"oldpeer"
        payload = struct.pack("!BH", 1, len(name)) + name
        out = deserialize(MessageType.HELLO, 1, payload)
        self.assertEqual(out.hostname, "oldpeer")
        self.assertEqual(out.direction, "unknown")

    def test_auth_challenge(self):
        out = roundtrip(
            AuthChallengeMessage(nonce=b"n" * 32, salt=b"s" * 16, is_new=True)
        )
        self.assertEqual(out.nonce, b"n" * 32)
        self.assertEqual(out.salt, b"s" * 16)
        self.assertTrue(out.is_new)

    def test_auth_challenge_saved(self):
        out = roundtrip(AuthChallengeMessage(nonce=b"x" * 32, salt=b"y" * 16))
        self.assertFalse(out.is_new)

    def test_auth_response(self):
        out = roundtrip(AuthResponseMessage(hmac_digest=b"d" * 32))
        self.assertEqual(out.hmac_digest, b"d" * 32)

    def test_control_request(self):
        out = roundtrip(ControlRequestMessage(edge="left", cursor_y_pct=0.25))
        self.assertEqual(out.edge, "left")
        self.assertAlmostEqual(out.cursor_y_pct, 0.25, places=5)

    def test_control_release_carries_height(self):
        out = roundtrip(ControlReleaseMessage(cursor_y_pct=0.75))
        self.assertAlmostEqual(out.cursor_y_pct, 0.75, places=5)

    def test_control_release_empty_payload_defaults_to_center(self):
        out = deserialize(MessageType.CONTROL_RELEASE, 1, b"")
        self.assertAlmostEqual(out.cursor_y_pct, 0.5, places=5)

    def test_mouse_move(self):
        out = roundtrip(MouseMoveMessage(dx=-3.5, dy=12.0))
        self.assertAlmostEqual(out.dx, -3.5, places=4)
        self.assertAlmostEqual(out.dy, 12.0, places=4)

    def test_mouse_button(self):
        out = roundtrip(
            MouseButtonMessage(
                msg_type=MessageType.MOUSE_UP, button=1, click_count=2
            )
        )
        self.assertEqual(out.msg_type, MessageType.MOUSE_UP)
        self.assertEqual(out.button, 1)
        self.assertEqual(out.click_count, 2)

    def test_mouse_button_click_count_overflow(self):
        # click_count > 255 must not crash serialization
        msg = MouseButtonMessage(button=0, click_count=300)
        msg.to_bytes()

    def test_mouse_drag_and_scroll(self):
        drag = roundtrip(MouseDragMessage(dx=1.0, dy=-2.0, button=2))
        self.assertEqual(drag.button, 2)
        scroll = roundtrip(MouseScrollMessage(dx=0.5, dy=-0.5))
        self.assertAlmostEqual(scroll.dy, -0.5, places=4)

    def test_key_event_64bit_flags(self):
        flags = 1 << 40
        out = roundtrip(
            KeyEventMessage(msg_type=MessageType.KEY_UP, keycode=55, flags=flags)
        )
        self.assertEqual(out.keycode, 55)
        self.assertEqual(out.flags, flags)

    def test_flags_changed(self):
        out = roundtrip(FlagsChangedMessage(keycode=56, flags=0x20000))
        self.assertEqual(out.flags, 0x20000)

    def test_gesture(self):
        out = roundtrip(GestureEventMessage(event_data=b"\x00\x01\x02" * 100))
        self.assertEqual(out.event_data, b"\x00\x01\x02" * 100)

    def test_clipboard(self):
        out = roundtrip(
            ClipboardDataMessage(content_type="image", data=b"\x89PNG" + b"z" * 500)
        )
        self.assertEqual(out.content_type, "image")
        self.assertEqual(len(out.data), 504)

    def test_ping(self):
        out = roundtrip(PingMessage(timestamp=1234.5))
        self.assertEqual(out.timestamp, 1234.5)


class TestSequenceNumbers(unittest.TestCase):
    def test_seq_above_signed_range_serializes(self):
        # Regression: seq > 2^31-1 used to crash struct.pack("!i", ...)
        msg = MouseMoveMessage(dx=1.0, dy=1.0)
        msg.seq = 0xFFFFFFFF
        wire = msg.to_bytes()
        _, _, seq = _HEADER.unpack(wire[:9])
        self.assertEqual(seq, 0xFFFFFFFF)


class TestMalformedPayloads(unittest.TestCase):
    def test_truncated_hello(self):
        with self.assertRaises((ProtocolError, struct.error)):
            deserialize(MessageType.HELLO, 1, b"\x02")

    def test_truncated_clipboard(self):
        with self.assertRaises((ProtocolError, struct.error)):
            deserialize(MessageType.CLIPBOARD_DATA, 1, b"\x05\x00\x00")

    def test_truncated_auth_challenge(self):
        with self.assertRaises((ProtocolError, struct.error)):
            deserialize(MessageType.AUTH_CHALLENGE, 1, b"\x00\x20\x00\x10abc")


if __name__ == "__main__":
    unittest.main()
