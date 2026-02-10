"""TCP networking: connection management, binary framing, send/recv loops."""

import logging
import socket
import struct
import threading
import time
from typing import Callable

from tandem.protocol import (
    HEADER_SIZE,
    Message,
    MessageType,
    PingMessage,
    PongMessage,
    deserialize,
)

log = logging.getLogger(__name__)

_LENGTH_PREFIX_SIZE = 4


class PeerConnection:
    """Manages a TCP connection to a single peer.

    Handles binary framing, send/recv loops, and keepalive.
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
        self._on_message = on_message
        self._on_disconnect = on_disconnect
        self._keepalive_interval = keepalive_interval
        self._keepalive_timeout = keepalive_timeout

        self._send_lock = threading.Lock()
        self._running = False
        self._last_recv_time = time.monotonic()
        self.keepalive_paused = False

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
        try:
            self._sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self._sock.close()

    def send(self, msg: Message) -> bool:
        """Send a message to the peer. Returns False if the send fails."""
        data = msg.to_bytes()
        with self._send_lock:
            try:
                self._sock.sendall(data)
                return True
            except OSError as e:
                log.debug("Send failed: %s", e)
                return False

    def _recv_exactly(self, n: int) -> bytes | None:
        """Read exactly n bytes from the socket. Returns None on disconnect."""
        buf = bytearray()
        while len(buf) < n:
            try:
                chunk = self._sock.recv(n - len(buf))
            except OSError:
                return None
            if not chunk:
                return None
            buf.extend(chunk)
        return bytes(buf)

    def _recv_loop(self) -> None:
        """Continuously read and dispatch messages from the peer."""
        log.debug("Recv loop started for %s", self.remote_address)
        while self._running:
            # Read length prefix (4 bytes)
            length_data = self._recv_exactly(_LENGTH_PREFIX_SIZE)
            if length_data is None:
                break

            (length,) = struct.unpack("!I", length_data)
            if length < 5 or length > 16 * 1024 * 1024:
                log.error("Invalid frame length: %d", length)
                break

            # Read type + seq + payload
            frame_data = self._recv_exactly(length)
            if frame_data is None:
                break

            msg_type_byte = frame_data[0]
            (seq,) = struct.unpack("!i", frame_data[1:5])
            payload = frame_data[5:]

            self._last_recv_time = time.monotonic()

            try:
                msg_type = MessageType(msg_type_byte)
            except ValueError:
                log.warning("Unknown message type: 0x%02x", msg_type_byte)
                continue

            # Handle ping/pong internally
            if msg_type == MessageType.PING:
                msg = deserialize(msg_type, seq, payload)
                if isinstance(msg, PingMessage):
                    self.send(PongMessage(timestamp=msg.timestamp))
                continue

            try:
                msg = deserialize(msg_type, seq, payload)
                self._on_message(msg)
            except Exception:
                log.exception("Error processing message type 0x%02x", msg_type_byte)

        log.debug("Recv loop ended for %s", self.remote_address)
        if self._running:
            self._running = False
            self._on_disconnect()

    def _keepalive_loop(self) -> None:
        """Send periodic pings and check for timeouts."""
        while self._running:
            time.sleep(self._keepalive_interval)
            if not self._running:
                break

            # Check for timeout (skip if paused during auth)
            if self.keepalive_paused:
                self._last_recv_time = time.monotonic()
                continue
            elapsed = time.monotonic() - self._last_recv_time
            if elapsed > self._keepalive_timeout:
                log.warning(
                    "Keepalive timeout (%.1fs) for %s",
                    elapsed,
                    self.remote_address,
                )
                self.stop()
                self._on_disconnect()
                break

            # Send ping
            self.send(PingMessage(timestamp=time.time()))


class ConnectionListener:
    """TCP server that accepts a single peer connection."""

    def __init__(self, port: int, on_accept: Callable[[socket.socket], None]) -> None:
        self._port = port
        self._on_accept = on_accept
        self._server_sock: socket.socket | None = None
        self._running = False
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        """Start listening for incoming connections."""
        self._server_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._server_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._server_sock.bind(("", self._port))
        self._server_sock.listen(1)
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
            except socket.timeout:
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
