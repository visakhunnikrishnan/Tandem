"""TCP networking: connection management, binary framing, send/recv loops."""

import contextlib
import logging
import socket
import struct
import threading
import time
from collections.abc import Callable

from tandem.crypto import OVERHEAD as _CRYPTO_OVERHEAD
from tandem.crypto import DecryptError, FrameCipher
from tandem.protocol import (
    _HEADER,
    _LENGTH_PREFIX_SIZE,
    MAX_FRAME_SIZE,
    Message,
    MessageType,
    PingMessage,
    PongMessage,
    ProtocolError,
    deserialize,
)

log = logging.getLogger(__name__)


class PeerConnection:
    """Manages a TCP connection to a single peer.

    Handles binary framing, send/recv loops, and keepalive. Reads go through
    a buffered reader so small frames (mouse moves) don't cost one syscall
    per header byte-group.
    """

    def __init__(
        self,
        sock: socket.socket,
        on_message: Callable[[Message], None],
        on_disconnect: Callable[[], None],
        keepalive_interval: float = 2.0,
        keepalive_timeout: float = 6.0,
    ) -> None:
        self._sock = sock
        self._sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        # Kernel-level keepalive as a last-resort cleanup for half-open
        # sockets; liveness detection itself is the app-level ping below.
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        self._rfile = sock.makefile("rb", buffering=64 * 1024)
        self._on_message = on_message
        self._on_disconnect = on_disconnect
        self._keepalive_interval = keepalive_interval
        self._keepalive_timeout = keepalive_timeout

        self._send_lock = threading.Lock()
        self._running = False
        self._last_recv_time = time.monotonic()
        self._last_send_time = time.monotonic()

        self._pause_lock = threading.Lock()
        self._keepalive_paused = False
        self._pause_deadline: float | None = None

        self._disconnect_lock = threading.Lock()
        self._disconnect_fired = False

        # Set once the auth handshake completes; all frames after that point
        # are ChaCha20-Poly1305 sealed in both directions.
        self._cipher: FrameCipher | None = None

        self._recv_thread: threading.Thread | None = None
        self._keepalive_thread: threading.Thread | None = None

    @property
    def remote_address(self) -> str:
        try:
            addr = self._sock.getpeername()
            return f"{addr[0]}:{addr[1]}"
        except OSError:
            return "<disconnected>"

    def start(self) -> None:
        """Start recv and keepalive loops in background threads."""
        self._running = True
        self._last_recv_time = time.monotonic()

        self._recv_thread = threading.Thread(
            target=self._recv_loop, name="tandem-recv", daemon=True
        )
        self._keepalive_thread = threading.Thread(
            target=self._keepalive_loop, name="tandem-keepalive", daemon=True
        )
        self._recv_thread.start()
        self._keepalive_thread.start()

    def stop(self) -> None:
        """Stop the connection and close the socket."""
        self._running = False
        with contextlib.suppress(OSError):
            self._sock.shutdown(socket.SHUT_RDWR)
        with contextlib.suppress(OSError):
            self._rfile.close()
        self._sock.close()

    def pause_keepalive(self, timeout: float | None = None) -> None:
        """Suspend keepalive timeout checks (e.g. while a user types a pairing
        code). If `timeout` is given, the connection is dropped if keepalive
        is still paused after that many seconds — an abandoned pairing prompt
        must not hold a zombie connection open forever.
        """
        with self._pause_lock:
            self._keepalive_paused = True
            self._pause_deadline = (
                time.monotonic() + timeout if timeout is not None else None
            )

    def resume_keepalive(self) -> None:
        with self._pause_lock:
            self._keepalive_paused = False
            self._pause_deadline = None
        self._last_recv_time = time.monotonic()

    def enable_encryption(self, cipher: FrameCipher) -> None:
        """Switch this connection to encrypted framing.

        Must be called at the agreed handshake point (after AUTH_OK is
        sent/received) and before keepalive resumes, so no plaintext and
        ciphertext frames ever interleave. The recv side picks the cipher up
        on its next frame; it is only ever called from the recv thread's
        message handlers, so there is no reader race.
        """
        with self._send_lock:
            self._cipher = cipher
        log.info("Session encryption enabled for %s", self.remote_address)

    def send(self, msg: Message) -> bool:
        """Send a message to the peer. Returns False if the send fails."""
        data = msg.to_bytes()
        with self._send_lock:
            if self._cipher is not None:
                # Seal type+seq+payload; re-frame as [len][nonce][ciphertext]
                sealed = self._cipher.seal(data[_LENGTH_PREFIX_SIZE:])
                data = struct.pack("!I", len(sealed)) + sealed
            try:
                self._sock.sendall(data)
                self._last_send_time = time.monotonic()
                return True
            except OSError as e:
                log.debug("Send failed: %s", e)
                return False

    def _fire_disconnect(self) -> None:
        """Invoke the disconnect callback exactly once."""
        with self._disconnect_lock:
            if self._disconnect_fired:
                return
            self._disconnect_fired = True
        try:
            self._on_disconnect()
        except Exception:
            log.exception("Error in disconnect callback")

    def _recv_exactly(self, n: int) -> bytes | None:
        """Read exactly n bytes. Returns None on disconnect/error."""
        try:
            data = self._rfile.read(n)
        except (OSError, ValueError):
            return None
        if data is None or len(data) < n:
            return None
        return data

    def _read_frame(self) -> tuple[int, int, bytes] | None:
        """Read one frame. Returns (msg_type_byte, seq, payload) or None to
        stop (disconnect, invalid frame, or failed decryption)."""
        if self._cipher is None:
            header = self._recv_exactly(_LENGTH_PREFIX_SIZE + 5)
            if header is None:
                return None
            length, msg_type_byte, seq = _HEADER.unpack(header)
            if length < 5 or length > MAX_FRAME_SIZE:
                log.error("Invalid frame length: %d, dropping connection", length)
                return None
            payload = b""
            if length > 5:
                payload = self._recv_exactly(length - 5)
                if payload is None:
                    return None
            return msg_type_byte, seq, payload

        # Encrypted framing: [len u32][nonce 12][ciphertext + 16-byte tag]
        length_data = self._recv_exactly(_LENGTH_PREFIX_SIZE)
        if length_data is None:
            return None
        (length,) = struct.unpack("!I", length_data)
        if length < _CRYPTO_OVERHEAD + 5 or length > MAX_FRAME_SIZE + _CRYPTO_OVERHEAD:
            log.error("Invalid sealed frame length: %d, dropping connection", length)
            return None
        sealed = self._recv_exactly(length)
        if sealed is None:
            return None
        try:
            inner = self._cipher.open(sealed)
        except DecryptError:
            # Tampering or key mismatch — never limp along on a bad channel
            log.error("Frame failed decryption/authentication, dropping connection")
            return None
        if len(inner) < 5:
            log.error("Decrypted frame too short, dropping connection")
            return None
        (seq,) = struct.unpack("!I", inner[1:5])
        return inner[0], seq, inner[5:]

    def _recv_loop(self) -> None:
        """Continuously read and dispatch messages from the peer."""
        log.debug("Recv loop started for %s", self.remote_address)
        while self._running:
            frame = self._read_frame()
            if frame is None:
                break
            msg_type_byte, seq, payload = frame

            self._last_recv_time = time.monotonic()

            try:
                msg_type = MessageType(msg_type_byte)
            except ValueError:
                log.warning("Unknown message type: 0x%02x, skipping", msg_type_byte)
                continue

            if msg_type == MessageType.PING:
                try:
                    msg = deserialize(msg_type, seq, payload)
                except Exception:
                    continue
                if isinstance(msg, PingMessage):
                    self.send(PongMessage(timestamp=msg.timestamp))
                continue

            try:
                msg = deserialize(msg_type, seq, payload)
            except (ProtocolError, Exception):
                log.warning(
                    "Malformed payload for type 0x%02x, skipping", msg_type_byte
                )
                continue

            try:
                self._on_message(msg)
            except Exception:
                log.exception("Error handling message type 0x%02x", msg_type_byte)

        log.debug("Recv loop ended for %s", self.remote_address)
        was_running = self._running
        self._running = False
        if was_running:
            self._fire_disconnect()

    def _keepalive_loop(self) -> None:
        """Send periodic pings and check for timeouts."""
        while self._running:
            time.sleep(self._keepalive_interval)
            if not self._running:
                break

            with self._pause_lock:
                paused = self._keepalive_paused
                deadline = self._pause_deadline

            if paused:
                if deadline is not None and time.monotonic() > deadline:
                    log.warning("Pairing/auth timed out, dropping connection")
                    self.stop()
                    self._fire_disconnect()
                    break
                self._last_recv_time = time.monotonic()
                continue

            now = time.monotonic()
            elapsed = now - self._last_recv_time
            if elapsed > self._keepalive_timeout:
                log.warning(
                    "Keepalive timeout (%.1fs) for %s",
                    elapsed,
                    self.remote_address,
                )
                self.stop()
                self._fire_disconnect()
                break

            # Adaptive: any recent outbound traffic (forwarded input, pongs)
            # already proves us alive to the peer, so pings are only needed
            # when the connection is quiet. Active sessions cost zero extra.
            if now - self._last_send_time >= self._keepalive_interval:
                self.send(PingMessage(timestamp=time.time()))


class ConnectionListener:
    """TCP server that accepts peer connections one at a time."""

    def __init__(self, port: int, on_accept: Callable[[socket.socket], None]) -> None:
        self._port = port
        self._on_accept = on_accept
        self._server_sock: socket.socket | None = None
        self._running = False
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        """Start listening for incoming connections.

        Raises OSError if the port is already in use (e.g. another Tandem
        instance is running).
        """
        self._server_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._server_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._server_sock.bind(("", self._port))
        # Chains can have both neighbors dialing in near-simultaneously
        self._server_sock.listen(2)
        self._server_sock.settimeout(1.0)
        self._running = True

        self._thread = threading.Thread(
            target=self._accept_loop, name="tandem-listener", daemon=True
        )
        self._thread.start()
        log.info("Listening on port %d", self._port)

    def stop(self) -> None:
        self._running = False
        if self._server_sock:
            self._server_sock.close()

    def _accept_loop(self) -> None:
        while self._running:
            try:
                client_sock, addr = self._server_sock.accept()
                log.info("Accepted connection from %s:%d", addr[0], addr[1])
                self._on_accept(client_sock)
            except TimeoutError:
                continue
            except OSError:
                if self._running:
                    log.exception("Accept error")
                break


def connect_to_peer(host: str, port: int, timeout: float = 5.0) -> socket.socket:
    """Establish a TCP connection to a peer."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    sock.connect((host, port))
    sock.settimeout(None)
    log.info("Connected to %s:%d", host, port)
    return sock
