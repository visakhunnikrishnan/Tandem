"""Binary protocol: message types, serialization, and deserialization.

Wire format:
  [length: u32][type: u8][seq: u32][payload: bytes]

  - length: total bytes of type + seq + payload (i.e., excluding the 4-byte length prefix)
  - type: MessageType enum value
  - seq: monotonic sequence number
  - payload: type-specific binary data
"""

import enum
import struct
import threading
from dataclasses import dataclass

# Header: length(4) + type(1) + seq(4) = 9 bytes on the wire
# But 'length' covers type(1) + seq(4) + payload, so min length value = 5
HEADER_SIZE = 4 + 1 + 4  # 9 bytes total
_LENGTH_PREFIX_SIZE = 4
_TYPE_SEQ_SIZE = 5  # type(1) + seq(4)


class MessageType(enum.IntEnum):
    """All message types in the Tandem protocol."""

    # Handshake
    HELLO = 0x01
    HELLO_ACK = 0x02
    AUTH_CHALLENGE = 0x03
    AUTH_RESPONSE = 0x04
    AUTH_OK = 0x05
    AUTH_FAIL = 0x06

    # Control transfer
    CONTROL_REQUEST = 0x10  # "I want to control you"
    CONTROL_GRANT = 0x11  # "OK, you may control me"
    CONTROL_RELEASE = 0x12  # "I'm releasing control"

    # Mouse events
    MOUSE_MOVE = 0x20
    MOUSE_DOWN = 0x21
    MOUSE_UP = 0x22
    MOUSE_SCROLL = 0x23
    MOUSE_DRAG = 0x24

    # Keyboard events
    KEY_DOWN = 0x30
    KEY_UP = 0x31
    FLAGS_CHANGED = 0x32

    # Gesture (raw CGEvent data)
    GESTURE_EVENT = 0x35

    # Clipboard
    CLIPBOARD_DATA = 0x40

    # Keepalive
    PING = 0xF0
    PONG = 0xF1


# --- Sequence number generator ---

_seq_lock = threading.Lock()
_seq_counter = 0


def _next_seq() -> int:
    global _seq_counter
    with _seq_lock:
        _seq_counter = (_seq_counter + 1) & 0xFFFFFFFF
        return _seq_counter


# --- Message dataclasses ---


@dataclass
class Message:
    """Base message."""

    msg_type: MessageType
    seq: int = 0

    def to_payload(self) -> bytes:
        return b""

    def to_bytes(self) -> bytes:
        """Serialize to wire format."""
        if self.seq == 0:
            self.seq = _next_seq()
        payload = self.to_payload()
        length = _TYPE_SEQ_SIZE + len(payload)
        header = struct.pack("!IBi", length, self.msg_type.value, self.seq)
        return header + payload


@dataclass
class HelloMessage(Message):
    """Initial handshake: advertise hostname and version."""

    hostname: str = ""
    version: int = 1
    msg_type: MessageType = MessageType.HELLO

    def to_payload(self) -> bytes:
        name_bytes = self.hostname.encode("utf-8")
        return struct.pack("!BH", self.version, len(name_bytes)) + name_bytes


@dataclass
class HelloAckMessage(Message):
    """Handshake response."""

    hostname: str = ""
    version: int = 1
    msg_type: MessageType = MessageType.HELLO_ACK

    def to_payload(self) -> bytes:
        name_bytes = self.hostname.encode("utf-8")
        return struct.pack("!BH", self.version, len(name_bytes)) + name_bytes


@dataclass
class AuthChallengeMessage(Message):
    """Server sends a random challenge nonce and salt for key derivation."""

    nonce: bytes = b""
    salt: bytes = b""
    msg_type: MessageType = MessageType.AUTH_CHALLENGE

    def to_payload(self) -> bytes:
        return (
            struct.pack("!HH", len(self.nonce), len(self.salt))
            + self.nonce
            + self.salt
        )


@dataclass
class AuthResponseMessage(Message):
    """Client responds with HMAC of the challenge."""

    hmac_digest: bytes = b""
    msg_type: MessageType = MessageType.AUTH_RESPONSE

    def to_payload(self) -> bytes:
        return struct.pack("!H", len(self.hmac_digest)) + self.hmac_digest


@dataclass
class AuthOkMessage(Message):
    msg_type: MessageType = MessageType.AUTH_OK


@dataclass
class AuthFailMessage(Message):
    msg_type: MessageType = MessageType.AUTH_FAIL


@dataclass
class ControlRequestMessage(Message):
    """Request to take control. Includes entry edge and cursor Y position."""

    edge: str = "right"  # "left" or "right" - which edge the cursor is entering from
    cursor_y_pct: float = 0.5  # Cursor Y as percentage of screen height
    msg_type: MessageType = MessageType.CONTROL_REQUEST

    def to_payload(self) -> bytes:
        edge_byte = 0 if self.edge == "left" else 1
        return struct.pack("!Bf", edge_byte, self.cursor_y_pct)


@dataclass
class ControlGrantMessage(Message):
    msg_type: MessageType = MessageType.CONTROL_GRANT


@dataclass
class ControlReleaseMessage(Message):
    msg_type: MessageType = MessageType.CONTROL_RELEASE


@dataclass
class MouseMoveMessage(Message):
    """Relative mouse movement delta."""

    dx: float = 0.0
    dy: float = 0.0
    msg_type: MessageType = MessageType.MOUSE_MOVE

    def to_payload(self) -> bytes:
        return struct.pack("!ff", self.dx, self.dy)


@dataclass
class MouseButtonMessage(Message):
    """Mouse button press/release."""

    button: int = 0  # 0=left, 1=right, 2=other
    click_count: int = 1
    msg_type: MessageType = MessageType.MOUSE_DOWN

    def to_payload(self) -> bytes:
        return struct.pack("!BB", self.button, self.click_count)


@dataclass
class MouseScrollMessage(Message):
    """Scroll wheel event."""

    dx: float = 0.0
    dy: float = 0.0
    msg_type: MessageType = MessageType.MOUSE_SCROLL

    def to_payload(self) -> bytes:
        return struct.pack("!ff", self.dx, self.dy)


@dataclass
class MouseDragMessage(Message):
    """Mouse drag (move while button held)."""

    dx: float = 0.0
    dy: float = 0.0
    button: int = 0
    msg_type: MessageType = MessageType.MOUSE_DRAG

    def to_payload(self) -> bytes:
        return struct.pack("!ffB", self.dx, self.dy, self.button)


@dataclass
class KeyEventMessage(Message):
    """Keyboard key down/up event."""

    keycode: int = 0
    flags: int = 0  # Modifier flags
    msg_type: MessageType = MessageType.KEY_DOWN

    def to_payload(self) -> bytes:
        return struct.pack("!HQ", self.keycode, self.flags)


@dataclass
class FlagsChangedMessage(Message):
    """Modifier flags changed (e.g., Shift pressed without a key)."""

    keycode: int = 0
    flags: int = 0
    msg_type: MessageType = MessageType.FLAGS_CHANGED

    def to_payload(self) -> bytes:
        return struct.pack("!HQ", self.keycode, self.flags)


@dataclass
class GestureEventMessage(Message):
    """Raw serialized CGEvent for gesture forwarding."""

    event_data: bytes = b""
    msg_type: MessageType = MessageType.GESTURE_EVENT

    def to_payload(self) -> bytes:
        return struct.pack("!I", len(self.event_data)) + self.event_data


@dataclass
class ClipboardDataMessage(Message):
    """Clipboard content transfer."""

    content_type: str = "text"  # "text" or "image"
    data: bytes = b""
    msg_type: MessageType = MessageType.CLIPBOARD_DATA

    def to_payload(self) -> bytes:
        ct_bytes = self.content_type.encode("utf-8")
        return (
            struct.pack("!BI", len(ct_bytes), len(self.data))
            + ct_bytes
            + self.data
        )


@dataclass
class PingMessage(Message):
    timestamp: float = 0.0
    msg_type: MessageType = MessageType.PING

    def to_payload(self) -> bytes:
        return struct.pack("!d", self.timestamp)


@dataclass
class PongMessage(Message):
    timestamp: float = 0.0
    msg_type: MessageType = MessageType.PONG

    def to_payload(self) -> bytes:
        return struct.pack("!d", self.timestamp)


# --- Deserialization ---


def deserialize(msg_type: MessageType, seq: int, payload: bytes) -> Message:
    """Deserialize a payload into the appropriate Message subclass."""
    if msg_type == MessageType.HELLO:
        version = struct.unpack_from("!B", payload, 0)[0]
        name_len = struct.unpack_from("!H", payload, 1)[0]
        hostname = payload[3 : 3 + name_len].decode("utf-8")
        return HelloMessage(seq=seq, hostname=hostname, version=version)

    if msg_type == MessageType.HELLO_ACK:
        version = struct.unpack_from("!B", payload, 0)[0]
        name_len = struct.unpack_from("!H", payload, 1)[0]
        hostname = payload[3 : 3 + name_len].decode("utf-8")
        return HelloAckMessage(seq=seq, hostname=hostname, version=version)

    if msg_type == MessageType.AUTH_CHALLENGE:
        nonce_len, salt_len = struct.unpack_from("!HH", payload, 0)
        nonce = payload[4 : 4 + nonce_len]
        salt = payload[4 + nonce_len : 4 + nonce_len + salt_len]
        return AuthChallengeMessage(seq=seq, nonce=nonce, salt=salt)

    if msg_type == MessageType.AUTH_RESPONSE:
        digest_len = struct.unpack_from("!H", payload, 0)[0]
        hmac_digest = payload[2 : 2 + digest_len]
        return AuthResponseMessage(seq=seq, hmac_digest=hmac_digest)

    if msg_type == MessageType.AUTH_OK:
        return AuthOkMessage(seq=seq)

    if msg_type == MessageType.AUTH_FAIL:
        return AuthFailMessage(seq=seq)

    if msg_type == MessageType.CONTROL_REQUEST:
        edge_byte, cursor_y_pct = struct.unpack_from("!Bf", payload, 0)
        edge = "left" if edge_byte == 0 else "right"
        return ControlRequestMessage(seq=seq, edge=edge, cursor_y_pct=cursor_y_pct)

    if msg_type == MessageType.CONTROL_GRANT:
        return ControlGrantMessage(seq=seq)

    if msg_type == MessageType.CONTROL_RELEASE:
        return ControlReleaseMessage(seq=seq)

    if msg_type == MessageType.MOUSE_MOVE:
        dx, dy = struct.unpack_from("!ff", payload, 0)
        return MouseMoveMessage(seq=seq, dx=dx, dy=dy)

    if msg_type in (MessageType.MOUSE_DOWN, MessageType.MOUSE_UP):
        button, click_count = struct.unpack_from("!BB", payload, 0)
        return MouseButtonMessage(
            seq=seq, msg_type=msg_type, button=button, click_count=click_count
        )

    if msg_type == MessageType.MOUSE_SCROLL:
        dx, dy = struct.unpack_from("!ff", payload, 0)
        return MouseScrollMessage(seq=seq, dx=dx, dy=dy)

    if msg_type == MessageType.MOUSE_DRAG:
        dx, dy, button = struct.unpack_from("!ffB", payload, 0)
        return MouseDragMessage(seq=seq, dx=dx, dy=dy, button=button)

    if msg_type in (MessageType.KEY_DOWN, MessageType.KEY_UP):
        keycode, flags = struct.unpack_from("!HQ", payload, 0)
        return KeyEventMessage(
            seq=seq, msg_type=msg_type, keycode=keycode, flags=flags
        )

    if msg_type == MessageType.FLAGS_CHANGED:
        keycode, flags = struct.unpack_from("!HQ", payload, 0)
        return FlagsChangedMessage(seq=seq, keycode=keycode, flags=flags)

    if msg_type == MessageType.GESTURE_EVENT:
        data_len = struct.unpack_from("!I", payload, 0)[0]
        event_data = payload[4 : 4 + data_len]
        return GestureEventMessage(seq=seq, event_data=event_data)

    if msg_type == MessageType.CLIPBOARD_DATA:
        ct_len = struct.unpack_from("!B", payload, 0)[0]
        data_len = struct.unpack_from("!I", payload, 1)[0]
        content_type = payload[5 : 5 + ct_len].decode("utf-8")
        data = payload[5 + ct_len : 5 + ct_len + data_len]
        return ClipboardDataMessage(seq=seq, content_type=content_type, data=data)

    if msg_type == MessageType.PING:
        (timestamp,) = struct.unpack_from("!d", payload, 0)
        return PingMessage(seq=seq, timestamp=timestamp)

    if msg_type == MessageType.PONG:
        (timestamp,) = struct.unpack_from("!d", payload, 0)
        return PongMessage(seq=seq, timestamp=timestamp)

    return Message(msg_type=msg_type, seq=seq)
