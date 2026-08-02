"""Binary protocol: message types, serialization, and deserialization.

Wire format:
  [length: u32][type: u8][seq: u32][payload: bytes]

  - length: bytes of type + seq + payload (excludes the 4-byte length prefix)
  - type: MessageType enum value
  - seq: monotonic sequence number (unsigned, wraps at 2^32)
  - payload: type-specific binary data

All multi-byte integers are big-endian. Struct codecs for high-frequency
messages (mouse/key events) are precompiled at module load.
"""

import enum
import struct
import threading
from dataclasses import dataclass

PROTOCOL_VERSION = 4  # v4: multi-Mac chains — relay + release carries height

# Header: length(4) + type(1) + seq(4) = 9 bytes on the wire
# But 'length' covers type(1) + seq(4) + payload, so min length value = 5
HEADER_SIZE = 4 + 1 + 4  # 9 bytes total
_LENGTH_PREFIX_SIZE = 4
_TYPE_SEQ_SIZE = 5  # type(1) + seq(4)

# Frames larger than this are rejected (protects against garbage/attack input)
MAX_FRAME_SIZE = 16 * 1024 * 1024


class ProtocolError(Exception):
    """Raised when a payload cannot be decoded."""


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


# Precompiled codecs (hot paths run for every input event)
_HEADER = struct.Struct("!IBI")
_FF = struct.Struct("!ff")  # mouse move / scroll
_FFB = struct.Struct("!ffB")  # mouse drag
_BB = struct.Struct("!BB")  # mouse button
_HQ = struct.Struct("!HQ")  # key event / flags changed
_D = struct.Struct("!d")  # ping/pong timestamp
_BF = struct.Struct("!Bf")  # control request
_F = struct.Struct("!f")  # control release cursor height
_HH = struct.Struct("!HH")  # auth challenge lengths
_H = struct.Struct("!H")
_I = struct.Struct("!I")
_BBH = struct.Struct("!BBH")  # hello: version, direction, name_len


# --- Sequence number generator ---

_seq_lock = threading.Lock()
_seq_counter = 0


def _next_seq() -> int:
    global _seq_counter
    with _seq_lock:
        _seq_counter = (_seq_counter + 1) & 0xFFFFFFFF
        return _seq_counter


def _direction_to_byte(direction: str) -> int:
    return {"left": 0, "right": 1}.get(direction, 2)


def _direction_from_byte(b: int) -> str:
    return {0: "left", 1: "right"}.get(b, "unknown")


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
        return _HEADER.pack(length, self.msg_type.value, self.seq) + payload


@dataclass
class HelloMessage(Message):
    """Initial handshake: advertise hostname, protocol version, and direction."""

    hostname: str = ""
    version: int = PROTOCOL_VERSION
    direction: str = "unknown"  # which side this peer thinks its partner is on
    msg_type: MessageType = MessageType.HELLO

    def to_payload(self) -> bytes:
        name_bytes = self.hostname.encode("utf-8")
        return (
            _BBH.pack(self.version, _direction_to_byte(self.direction), len(name_bytes))
            + name_bytes
        )


@dataclass
class HelloAckMessage(Message):
    """Handshake response."""

    hostname: str = ""
    version: int = PROTOCOL_VERSION
    direction: str = "unknown"
    msg_type: MessageType = MessageType.HELLO_ACK

    def to_payload(self) -> bytes:
        name_bytes = self.hostname.encode("utf-8")
        return (
            _BBH.pack(self.version, _direction_to_byte(self.direction), len(name_bytes))
            + name_bytes
        )


@dataclass
class AuthChallengeMessage(Message):
    """Server sends a random challenge nonce and salt for key derivation.

    `is_new` is True when this challenge starts a fresh pairing (a code is
    being displayed on the challenger's screen); False when the challenger is
    using a previously saved pairing.
    """

    nonce: bytes = b""
    salt: bytes = b""
    is_new: bool = False
    msg_type: MessageType = MessageType.AUTH_CHALLENGE

    def to_payload(self) -> bytes:
        return (
            _HH.pack(len(self.nonce), len(self.salt))
            + self.nonce
            + self.salt
            + (b"\x01" if self.is_new else b"\x00")
        )


@dataclass
class AuthResponseMessage(Message):
    """Client responds with HMAC of the challenge."""

    hmac_digest: bytes = b""
    msg_type: MessageType = MessageType.AUTH_RESPONSE

    def to_payload(self) -> bytes:
        return _H.pack(len(self.hmac_digest)) + self.hmac_digest


@dataclass
class AuthOkMessage(Message):
    msg_type: MessageType = MessageType.AUTH_OK


@dataclass
class AuthFailMessage(Message):
    msg_type: MessageType = MessageType.AUTH_FAIL


@dataclass
class ControlRequestMessage(Message):
    """Request to take control. Includes exit edge and cursor Y position.

    cursor_y_pct is relative to the sender's full desktop (union of displays).
    """

    edge: str = "right"  # which edge the sender's cursor exited from
    cursor_y_pct: float = 0.5
    msg_type: MessageType = MessageType.CONTROL_REQUEST

    def to_payload(self) -> bytes:
        edge_byte = 0 if self.edge == "left" else 1
        return _BF.pack(edge_byte, self.cursor_y_pct)


@dataclass
class ControlGrantMessage(Message):
    msg_type: MessageType = MessageType.CONTROL_GRANT


@dataclass
class ControlReleaseMessage(Message):
    """Release control back to the sender's controller.

    cursor_y_pct is where the cursor left the releasing machine's desktop
    (fraction of its display union height), so the receiving side can place
    the cursor at the matching height instead of a fixed park position.
    """

    cursor_y_pct: float = 0.5
    msg_type: MessageType = MessageType.CONTROL_RELEASE

    def to_payload(self) -> bytes:
        return _F.pack(self.cursor_y_pct)


@dataclass
class MouseMoveMessage(Message):
    """Relative mouse movement delta."""

    dx: float = 0.0
    dy: float = 0.0
    msg_type: MessageType = MessageType.MOUSE_MOVE

    def to_payload(self) -> bytes:
        return _FF.pack(self.dx, self.dy)


@dataclass
class MouseButtonMessage(Message):
    """Mouse button press/release."""

    button: int = 0  # 0=left, 1=right, 2+=other
    click_count: int = 1
    msg_type: MessageType = MessageType.MOUSE_DOWN

    def to_payload(self) -> bytes:
        return _BB.pack(self.button & 0xFF, min(self.click_count, 255) & 0xFF)


@dataclass
class MouseScrollMessage(Message):
    """Scroll wheel event (pixel deltas, may be fractional)."""

    dx: float = 0.0
    dy: float = 0.0
    msg_type: MessageType = MessageType.MOUSE_SCROLL

    def to_payload(self) -> bytes:
        return _FF.pack(self.dx, self.dy)


@dataclass
class MouseDragMessage(Message):
    """Mouse drag (move while button held)."""

    dx: float = 0.0
    dy: float = 0.0
    button: int = 0
    msg_type: MessageType = MessageType.MOUSE_DRAG

    def to_payload(self) -> bytes:
        return _FFB.pack(self.dx, self.dy, self.button & 0xFF)


@dataclass
class KeyEventMessage(Message):
    """Keyboard key down/up event."""

    keycode: int = 0
    flags: int = 0  # Modifier flags (CGEventFlags, 64-bit)
    msg_type: MessageType = MessageType.KEY_DOWN

    def to_payload(self) -> bytes:
        return _HQ.pack(self.keycode, self.flags)


@dataclass
class FlagsChangedMessage(Message):
    """Modifier flags changed (e.g., Shift pressed without a key)."""

    keycode: int = 0
    flags: int = 0
    msg_type: MessageType = MessageType.FLAGS_CHANGED

    def to_payload(self) -> bytes:
        return _HQ.pack(self.keycode, self.flags)


@dataclass
class GestureEventMessage(Message):
    """Raw serialized CGEvent for gesture forwarding."""

    event_data: bytes = b""
    msg_type: MessageType = MessageType.GESTURE_EVENT

    def to_payload(self) -> bytes:
        return _I.pack(len(self.event_data)) + self.event_data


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
        return _D.pack(self.timestamp)


@dataclass
class PongMessage(Message):
    timestamp: float = 0.0
    msg_type: MessageType = MessageType.PONG

    def to_payload(self) -> bytes:
        return _D.pack(self.timestamp)


# --- Deserialization ---


def _decode_hello(payload: bytes) -> tuple[int, str, str]:
    """Decode a HELLO/HELLO_ACK payload. Returns (version, direction, hostname).

    Tolerates the legacy v1 layout (no direction byte).
    """
    if len(payload) < 3:
        raise ProtocolError("HELLO payload too short")
    version = payload[0]
    if version >= 2:
        if len(payload) < 4:
            raise ProtocolError("HELLO v2 payload too short")
        direction = _direction_from_byte(payload[1])
        (name_len,) = _H.unpack_from(payload, 2)
        name_start = 4
    else:
        direction = "unknown"
        (name_len,) = _H.unpack_from(payload, 1)
        name_start = 3
    if len(payload) < name_start + name_len:
        raise ProtocolError("HELLO hostname truncated")
    hostname = payload[name_start : name_start + name_len].decode("utf-8", "replace")
    return version, direction, hostname


def deserialize(msg_type: MessageType, seq: int, payload: bytes) -> Message:
    """Deserialize a payload into the appropriate Message subclass.

    Raises ProtocolError or struct.error on malformed payloads; callers must
    treat those as recoverable (drop the message, keep the connection).
    """
    if msg_type == MessageType.MOUSE_MOVE:
        dx, dy = _FF.unpack_from(payload, 0)
        return MouseMoveMessage(seq=seq, dx=dx, dy=dy)

    if msg_type == MessageType.MOUSE_DRAG:
        dx, dy, button = _FFB.unpack_from(payload, 0)
        return MouseDragMessage(seq=seq, dx=dx, dy=dy, button=button)

    if msg_type in (MessageType.MOUSE_DOWN, MessageType.MOUSE_UP):
        button, click_count = _BB.unpack_from(payload, 0)
        return MouseButtonMessage(
            seq=seq, msg_type=msg_type, button=button, click_count=click_count
        )

    if msg_type == MessageType.MOUSE_SCROLL:
        dx, dy = _FF.unpack_from(payload, 0)
        return MouseScrollMessage(seq=seq, dx=dx, dy=dy)

    if msg_type in (MessageType.KEY_DOWN, MessageType.KEY_UP):
        keycode, flags = _HQ.unpack_from(payload, 0)
        return KeyEventMessage(
            seq=seq, msg_type=msg_type, keycode=keycode, flags=flags
        )

    if msg_type == MessageType.FLAGS_CHANGED:
        keycode, flags = _HQ.unpack_from(payload, 0)
        return FlagsChangedMessage(seq=seq, keycode=keycode, flags=flags)

    if msg_type == MessageType.HELLO:
        version, direction, hostname = _decode_hello(payload)
        return HelloMessage(
            seq=seq, hostname=hostname, version=version, direction=direction
        )

    if msg_type == MessageType.HELLO_ACK:
        version, direction, hostname = _decode_hello(payload)
        return HelloAckMessage(
            seq=seq, hostname=hostname, version=version, direction=direction
        )

    if msg_type == MessageType.AUTH_CHALLENGE:
        nonce_len, salt_len = _HH.unpack_from(payload, 0)
        end = 4 + nonce_len + salt_len
        if len(payload) < end:
            raise ProtocolError("AUTH_CHALLENGE truncated")
        nonce = payload[4 : 4 + nonce_len]
        salt = payload[4 + nonce_len : end]
        is_new = len(payload) > end and payload[end] == 1
        return AuthChallengeMessage(seq=seq, nonce=nonce, salt=salt, is_new=is_new)

    if msg_type == MessageType.AUTH_RESPONSE:
        (digest_len,) = _H.unpack_from(payload, 0)
        if len(payload) < 2 + digest_len:
            raise ProtocolError("AUTH_RESPONSE truncated")
        return AuthResponseMessage(seq=seq, hmac_digest=payload[2 : 2 + digest_len])

    if msg_type == MessageType.AUTH_OK:
        return AuthOkMessage(seq=seq)

    if msg_type == MessageType.AUTH_FAIL:
        return AuthFailMessage(seq=seq)

    if msg_type == MessageType.CONTROL_REQUEST:
        edge_byte, cursor_y_pct = _BF.unpack_from(payload, 0)
        edge = "left" if edge_byte == 0 else "right"
        return ControlRequestMessage(seq=seq, edge=edge, cursor_y_pct=cursor_y_pct)

    if msg_type == MessageType.CONTROL_GRANT:
        return ControlGrantMessage(seq=seq)

    if msg_type == MessageType.CONTROL_RELEASE:
        if len(payload) >= 4:
            (y_pct,) = _F.unpack_from(payload, 0)
        else:
            y_pct = 0.5
        return ControlReleaseMessage(seq=seq, cursor_y_pct=y_pct)

    if msg_type == MessageType.GESTURE_EVENT:
        (data_len,) = _I.unpack_from(payload, 0)
        if len(payload) < 4 + data_len:
            raise ProtocolError("GESTURE_EVENT truncated")
        return GestureEventMessage(seq=seq, event_data=payload[4 : 4 + data_len])

    if msg_type == MessageType.CLIPBOARD_DATA:
        if len(payload) < 5:
            raise ProtocolError("CLIPBOARD_DATA header truncated")
        ct_len = payload[0]
        (data_len,) = _I.unpack_from(payload, 1)
        if len(payload) < 5 + ct_len + data_len:
            raise ProtocolError("CLIPBOARD_DATA truncated")
        content_type = payload[5 : 5 + ct_len].decode("utf-8", "replace")
        data = payload[5 + ct_len : 5 + ct_len + data_len]
        return ClipboardDataMessage(seq=seq, content_type=content_type, data=data)

    if msg_type == MessageType.PING:
        (timestamp,) = _D.unpack_from(payload, 0)
        return PingMessage(seq=seq, timestamp=timestamp)

    if msg_type == MessageType.PONG:
        (timestamp,) = _D.unpack_from(payload, 0)
        return PongMessage(seq=seq, timestamp=timestamp)

    return Message(msg_type=msg_type, seq=seq)
