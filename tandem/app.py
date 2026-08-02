"""TandemApp orchestrator: wires all components together.

Supports two-machine mode (--direction, one wildcard neighbor) and chain
mode (--left/--right, named neighbors on both edges). Input from the machine
whose keyboard is in use reaches non-adjacent machines by relay: each middle
machine forwards the controller's events one hop along the chain.
"""

import contextlib
import hashlib
import logging
import random
import signal
import socket
import sys
import threading
import time
import uuid

import Quartz

from tandem.clipboard import clipboard_change_count, read_clipboard, write_clipboard
from tandem.config import TandemConfig
from tandem.crypto import FrameCipher
from tandem.discovery import TandemDiscovery, order_candidate_hosts
from tandem.input_capture import MOUSE_MOVE_TYPES, EdgeDetector, InputCapture
from tandem.input_inject import (
    InputInjector,
    hide_cursor,
    is_injected,
    post_injected,
    show_cursor,
    warp_cursor,
)
from tandem.network import ConnectionListener, PeerConnection, connect_to_peer
from tandem.permissions import check_accessibility
from tandem.protocol import (
    PROTOCOL_VERSION,
    AuthChallengeMessage,
    AuthFailMessage,
    AuthOkMessage,
    AuthResponseMessage,
    ClipboardDataMessage,
    ControlGrantMessage,
    ControlReleaseMessage,
    ControlRequestMessage,
    FlagsChangedMessage,
    GestureEventMessage,
    HelloAckMessage,
    HelloMessage,
    KeyEventMessage,
    Message,
    MessageType,
    MouseButtonMessage,
    MouseDragMessage,
    MouseMoveMessage,
    MouseScrollMessage,
    PongMessage,
)
from tandem.screen import DisplayLayout
from tandem.security import (
    compute_hmac,
    delete_pairing,
    derive_key,
    generate_nonce,
    generate_pairing_code,
    load_pairing,
    save_pairing,
    verify_hmac,
)
from tandem.state import ControlMode, StateMachine

log = logging.getLogger(__name__)

# Message types accepted before authentication completes. Everything else
# (input injection, clipboard writes) requires an authenticated peer.
_PRE_AUTH_TYPES = frozenset(
    (
        MessageType.HELLO,
        MessageType.HELLO_ACK,
        MessageType.AUTH_CHALLENGE,
        MessageType.AUTH_RESPONSE,
        MessageType.AUTH_OK,
        MessageType.AUTH_FAIL,
        MessageType.PONG,
    )
)

_MOUSE_DOWN_TYPES = frozenset(
    (
        Quartz.kCGEventLeftMouseDown,
        Quartz.kCGEventRightMouseDown,
        Quartz.kCGEventOtherMouseDown,
    )
)
_MOUSE_UP_TYPES = frozenset(
    (
        Quartz.kCGEventLeftMouseUp,
        Quartz.kCGEventRightMouseUp,
        Quartz.kCGEventOtherMouseUp,
    )
)

_RECONNECT_BACKOFF = (2.0, 3.0, 5.0, 8.0, 10.0)
_NON_INITIATOR_GRACE_S = 12.0  # fallback delay before the non-initiator connects
_PENDING_REQUEST_TTL_S = 2.0
_HANDOFF_RETRY_S = 1.0  # min gap between repeated handoff requests
_DIAL_TIMEOUT_S = 3.0  # per-address; multiple candidates are tried in turn

_OTHER_SIDE = {"left": "right", "right": "left"}


class _AuthState:
    """Per-connection authentication state."""

    __slots__ = ("key", "nonce", "salt", "role", "used_saved", "is_new_pairing")

    def __init__(self) -> None:
        self.key: bytes | None = None
        self.nonce: bytes | None = None
        self.salt: bytes | None = None
        self.role: str = ""  # "server" (challenger) or "client" (responder)
        self.used_saved: bool = False
        self.is_new_pairing: bool = False


class _Side:
    """Runtime state for the neighbor on one edge of this machine."""

    def __init__(self, side: str, name: str | None) -> None:
        self.side = side  # "left" or "right"
        # Configured neighbor hostname (chain mode); None accepts any peer
        # on this side (two-machine --direction mode).
        self.name = name.lower() if name else None
        self.connection: PeerConnection | None = None
        self.hostname: str | None = None  # actual peer hostname, set at HELLO
        self.instance: str = ""
        self.known: tuple[str, list[str], int] | None = None
        self.authenticated = False
        self.auth = _AuthState()
        # Timestamp of our last unanswered CONTROL_REQUEST (glare tiebreak)
        self.pending_request_ts = 0.0
        self.reconnect_thread: threading.Thread | None = None
        self.detector: EdgeDetector | None = None

    def label(self) -> str:
        return self.hostname or self.name or f"peer on the {self.side}"


class TandemApp:
    """Main application: manages lifecycle and routes events between components."""

    def __init__(self, config: TandemConfig) -> None:
        self.config = config
        self.instance_id = uuid.uuid4().hex
        self.state = StateMachine()
        self.state.on_transition(self._on_mode_change)

        # Live display layout, shared by edge detection and injection so a
        # monitor being (un)plugged is picked up everywhere at once.
        self.layout = DisplayLayout()

        self.sides: dict[str, _Side] = {
            side: _Side(side, name) for side, name in config.neighbors.items()
        }
        for s in self.sides.values():
            s.detector = EdgeDetector(
                edge=s.side,
                layout=self.layout,
                dwell_ms=config.edge_dwell_ms,
                cooldown_ms=config.edge_cooldown_ms,
                on_edge_trigger=lambda y_pct, _side=s.side: self._on_edge_trigger(
                    _side, y_pct
                ),
            )
        self._detectors = tuple(s.detector for s in self.sides.values())

        # Accepted connections waiting for HELLO to tell us which side (and
        # whether) they belong to.
        self._pending_conns: list[PeerConnection] = []
        self._pending_lock = threading.Lock()

        # Control session: which side the controller/target sits on.
        # _controlled_from is set in CONTROLLED and RELAYING; while RELAYING
        # the downstream side is always the opposite one.
        self._controlling: str | None = None
        self._controlled_from: str | None = None
        self._handoff_side: str | None = None  # awaiting grant for a handoff
        self._handoff_ts = 0.0

        self.capture = InputCapture(on_event=self._on_input_event)
        self.injector = InputInjector(self.layout)

        self.discovery = TandemDiscovery(
            hostname=config.hostname,
            port=config.port,
            instance_id=self.instance_id,
            on_peer_found=self._on_peer_found,
            on_peer_lost=self._on_peer_lost,
        )

        self.listener = ConnectionListener(
            port=config.port,
            on_accept=self._on_incoming_connection,
        )

        self._connecting_lock = threading.Lock()
        self._reconnect_lock = threading.Lock()
        self._shutting_down = False

        # Local physical button state; a switch is never triggered mid-drag
        self._local_buttons_down = 0

        # Cursor park position while CONTROLLING
        first_side = next(iter(self.sides))
        self._park_x, self._park_y = self.layout.park_position(first_side)

        # Clipboard dedup: don't resend content a peer already has
        self._last_clipboard_digest: bytes | None = None

    # --- Legacy two-machine accessors (used by tests and diagnostics) ---

    @property
    def peer_connection(self) -> PeerConnection | None:
        for s in self.sides.values():
            if s.authenticated and s.connection:
                return s.connection
        for s in self.sides.values():
            if s.connection:
                return s.connection
        return None

    @property
    def peer_hostname(self) -> str | None:
        for s in self.sides.values():
            if s.hostname:
                return s.hostname
        return None

    @property
    def _authenticated(self) -> bool:
        return any(s.authenticated for s in self.sides.values())

    # --- Lifecycle ---

    def run(self) -> None:
        """Start the application. Blocks on CFRunLoop (must be main thread)."""
        if not check_accessibility():
            print("Please grant permissions and restart Tandem.", file=sys.stderr)
            sys.exit(1)

        signal.signal(signal.SIGINT, self._signal_handler)
        signal.signal(signal.SIGTERM, self._signal_handler)

        if not self.capture.create_tap():
            sys.exit(1)

        try:
            self.listener.start()
        except OSError as e:
            print(
                f"Could not listen on port {self.config.port}: {e}\n"
                "Is another Tandem instance already running? "
                "Use --port to pick a different port.",
                file=sys.stderr,
            )
            sys.exit(1)

        self.layout.start_watching()

        if self.config.connect_host:
            # Manual mode: no mDNS at all — connect straight to the target
            # (and keep listening, in case the peer dials us instead).
            host, port = self.config.connect_host, self.config.connect_port
            side = next(iter(self.sides.values()))
            side.known = (host, [host], port)
            threading.Thread(
                target=self._connect_to_side, args=(side,), daemon=True
            ).start()
            print(
                f"Tandem is running. Peer is to the {side.side}.\n"
                f"Connecting directly to {host}:{port}... (Ctrl+C to quit)"
            )
        else:
            self.discovery.start()
            sides_desc = ", ".join(
                f"{s.side}: {s.name or 'any'}" for s in self.sides.values()
            )
            print(
                f"Tandem is running. Neighbors — {sides_desc}.\n"
                f"Waiting for peer(s) on port {self.config.port}... "
                "(Ctrl+C to quit)"
            )

        log.info(
            "Tandem running — neighbors: %s, port: %d",
            {s.side: s.name or "any" for s in self.sides.values()},
            self.config.port,
        )

        # Live clipboard sync: watch the pasteboard change counter (a cheap
        # integer read) and push changes as they happen, not just at handoff.
        if self.config.clipboard_sync:
            threading.Thread(
                target=self._clipboard_watcher,
                name="tandem-clipboard",
                daemon=True,
            ).start()

        try:
            Quartz.CFRunLoopRun()
        finally:
            self.shutdown()

    def shutdown(self) -> None:
        """Clean shutdown: restore cursor, close connections, stop services."""
        if self._shutting_down:
            return
        self._shutting_down = True
        log.info("Shutting down...")

        # Never leave another machine with stuck input or a hidden cursor
        with contextlib.suppress(Exception):
            self.injector.release_all()
        show_cursor()

        self.capture.destroy()
        for s in self.sides.values():
            if s.connection:
                s.connection.stop()
        with self._pending_lock:
            pending = list(self._pending_conns)
            self._pending_conns.clear()
        for conn in pending:
            conn.stop()
        self.listener.stop()
        self.discovery.stop()
        self.layout.stop_watching()

        log.info("Shutdown complete")

    def _signal_handler(self, signum, frame) -> None:
        log.info("Received signal %d, shutting down", signum)
        Quartz.CFRunLoopStop(Quartz.CFRunLoopGetMain())

    # --- Side helpers ---

    def _side_of(self, conn: PeerConnection) -> _Side | None:
        for s in self.sides.values():
            if s.connection is conn:
                return s
        return None

    def _side_obj(self, side_name: str | None) -> _Side | None:
        if side_name is None:
            return None
        return self.sides.get(side_name)

    def _other(self, side_name: str | None) -> _Side | None:
        if side_name is None:
            return None
        return self.sides.get(_OTHER_SIDE[side_name])

    # --- Discovery callbacks ---

    def _on_peer_found(
        self, name: str, hosts: list[str], port: int, instance: str
    ) -> None:
        """Called when mDNS discovers (or re-resolves) a Tandem peer."""
        side = self._side_for_discovered(name)
        if side is None:
            log.info("Ignoring peer %s (not a configured neighbor)", name)
            return
        side.known = (name, list(hosts), port)
        side.instance = instance

        if side.connection is not None:
            log.debug("Already connected on the %s, noting peer %s", side.side, name)
            return

        # Deterministic tiebreak: only one of a pair initiates, so
        # simultaneous connects (glare) can't produce two half-open
        # connections that each side then rejects. The non-initiator connects
        # anyway after a grace period in case the initiator's discovery is
        # broken.
        if instance and not self._is_initiator_for(instance):
            log.info("Peer %s found; waiting for it to connect to us", name)
            threading.Thread(
                target=self._fallback_connect, args=(side,), daemon=True
            ).start()
            return

        log.info("Attempting to connect to peer %s (%s side)", name, side.side)
        threading.Thread(
            target=self._connect_to_side, args=(side,), daemon=True
        ).start()

    def _side_for_discovered(self, name: str) -> _Side | None:
        n = name.lower()
        for s in self.sides.values():
            if s.name == n:
                return s
        for s in self.sides.values():
            if s.name is None:
                return s
        return None

    def _is_initiator_for(self, peer_instance: str) -> bool:
        return self.instance_id < peer_instance

    def _fallback_connect(self, side: _Side) -> None:
        time.sleep(_NON_INITIATOR_GRACE_S)
        if side.connection is None and not self._shutting_down:
            log.info("Peer never connected to us; trying %s ourselves", side.label())
            self._connect_to_side(side)

    def _on_peer_lost(self, name: str) -> None:
        """Called when a peer's mDNS service disappears."""
        for s in self.sides.values():
            if name in (s.hostname, s.known[0] if s.known else None):
                log.info(
                    "Peer %s lost via mDNS (keeping reconnect attempts alive)", name
                )

    # --- Connection setup ---

    def _dial(self, side: _Side) -> socket.socket | None:
        """Try each candidate address (LAN-ranked) until one connects."""
        known = side.known
        if known is None:
            return None
        name, hosts, port = known
        for host in order_candidate_hosts(hosts):
            if side.connection is not None or self._shutting_down:
                return None
            try:
                return connect_to_peer(host, port, timeout=_DIAL_TIMEOUT_S)
            except OSError as e:
                log.debug("Address %s unreachable for %s: %s", host, name, e)
        log.warning("Could not reach %s on any of: %s", name, ", ".join(hosts))
        return None

    def _connect_to_side(self, side: _Side) -> None:
        """Initiate an outgoing connection to the neighbor on `side`."""
        sock = self._dial(side)
        if sock is None:
            self._schedule_reconnect(side)
            return

        with self._connecting_lock:
            if side.connection is not None:
                sock.close()
                return
            self._setup_connection(sock, is_initiator=True, side=side)

    def _on_incoming_connection(self, sock: socket.socket) -> None:
        """Handle an incoming TCP connection; its side is known at HELLO."""
        with self._connecting_lock:
            self._setup_connection(sock, is_initiator=False, side=None)

    def _setup_connection(
        self, sock: socket.socket, is_initiator: bool, side: _Side | None = None
    ) -> None:
        """Initialize a PeerConnection and start the handshake."""
        # The callbacks need the connection object itself (to know which side
        # a message belongs to), so they close over a cell filled right after
        # construction — nothing can fire before start().
        cell: list[PeerConnection] = []
        conn = PeerConnection(
            sock=sock,
            on_message=lambda msg: self._on_message(cell[0], msg),
            on_disconnect=lambda: self._on_disconnect(cell[0]),
            keepalive_interval=self.config.keepalive_interval_s,
            keepalive_timeout=self.config.keepalive_timeout_s,
        )
        cell.append(conn)

        if side is not None:
            side.auth = _AuthState()
            side.authenticated = False
            side.hostname = None
            side.connection = conn
        else:
            with self._pending_lock:
                self._pending_conns.append(conn)

        conn.start()
        # Keepalive stays paused for the whole handshake (bounded by the
        # pairing timeout). This also guarantees no plaintext ping can cross
        # the moment the channel switches to encrypted framing.
        conn.pause_keepalive(self.config.pairing_timeout_s)

        if is_initiator:
            # Only the initiator sends HELLO; the acceptor waits for it to
            # learn who (and on which side) it is talking to.
            conn.send(
                HelloMessage(hostname=self.config.hostname, direction=side.side)
            )
            log.info("Sent HELLO (initiator, %s side)", side.side)
        else:
            log.info("Accepted connection, waiting for HELLO")

    def _drop_pending(self, conn: PeerConnection) -> None:
        with self._pending_lock:
            if conn in self._pending_conns:
                self._pending_conns.remove(conn)
        conn.stop()

    # --- Message handling ---

    def _on_message(self, conn: PeerConnection, msg: Message) -> None:
        """Route incoming messages to the appropriate handler."""
        if msg.msg_type == MessageType.HELLO:
            self._handle_hello(conn, msg)
            return

        side = self._side_of(conn)
        if side is None:
            log.warning(
                "Dropping %s from connection that never sent HELLO",
                msg.msg_type.name,
            )
            return
        if not side.authenticated and msg.msg_type not in _PRE_AUTH_TYPES:
            log.warning("Dropping %s from unauthenticated peer", msg.msg_type.name)
            return

        handlers = {
            MessageType.HELLO_ACK: self._handle_hello_ack,
            MessageType.AUTH_CHALLENGE: self._handle_auth_challenge,
            MessageType.AUTH_RESPONSE: self._handle_auth_response,
            MessageType.AUTH_OK: self._handle_auth_ok,
            MessageType.AUTH_FAIL: self._handle_auth_fail,
            MessageType.CONTROL_REQUEST: self._handle_control_request,
            MessageType.CONTROL_GRANT: self._handle_control_grant,
            MessageType.CONTROL_RELEASE: self._handle_control_release,
            MessageType.MOUSE_MOVE: self._handle_mouse_move,
            MessageType.MOUSE_DOWN: self._handle_mouse_button,
            MessageType.MOUSE_UP: self._handle_mouse_button,
            MessageType.MOUSE_SCROLL: self._handle_mouse_scroll,
            MessageType.MOUSE_DRAG: self._handle_mouse_drag,
            MessageType.KEY_DOWN: self._handle_key_event,
            MessageType.KEY_UP: self._handle_key_event,
            MessageType.FLAGS_CHANGED: self._handle_flags_changed,
            MessageType.GESTURE_EVENT: self._handle_gesture,
            MessageType.CLIPBOARD_DATA: self._handle_clipboard,
            MessageType.PONG: self._handle_pong,
        }
        handler = handlers.get(msg.msg_type)
        if handler:
            handler(side, msg)
        else:
            log.debug("Unhandled message type: %s", msg.msg_type)

    def _check_peer_compat(
        self, side: _Side, version: int, peer_direction: str
    ) -> bool:
        """Returns False (and reports) when the peer cannot be talked to."""
        if version != PROTOCOL_VERSION:
            # Chain (v4+) and older peers cannot interoperate; a half-working
            # session would be worse than a clear error.
            log.error(
                "Peer speaks protocol v%d, we speak v%d", version, PROTOCOL_VERSION
            )
            print(
                f"The other machine runs an incompatible Tandem version "
                f"(protocol v{version} vs v{PROTOCOL_VERSION}). "
                "Update both machines to the same version.",
                file=sys.stderr,
            )
            return False
        if (
            peer_direction != "unknown"
            and _OTHER_SIDE.get(peer_direction) != side.side
        ):
            print(
                f"⚠  Direction mismatch with {side.label()}: it believes you "
                f"are on its {peer_direction}, but you have it configured on "
                f"your {side.side}. Edge switching will not line up until one "
                "side's configuration is fixed.",
                file=sys.stderr,
            )
        return True

    def _resolve_hello_side(
        self, hostname: str, claimed_direction: str
    ) -> _Side | None:
        """Which side an incoming HELLO belongs to, or None to reject.

        A configured neighbor name is authoritative; wildcard sides
        (two-machine mode) fall back to the sender's claimed direction.
        """
        n = hostname.lower()
        named = [s for s in self.sides.values() if s.name == n]
        wild = [s for s in self.sides.values() if s.name is None]
        if named:
            side = named[0]
        elif wild:
            want = _OTHER_SIDE.get(claimed_direction)
            side = next((w for w in wild if w.side == want), wild[0])
        else:
            return None
        return side if side.connection is None else None

    def _handle_hello(self, conn: PeerConnection, msg: HelloMessage) -> None:
        """Peer sent HELLO — bind it to a side, respond, and start auth."""
        if self._side_of(conn) is not None:
            log.warning("Duplicate HELLO, ignoring")
            return

        with self._connecting_lock:
            side = self._resolve_hello_side(msg.hostname, msg.direction)
            if side is None:
                log.warning(
                    "Rejecting connection from %s (no free matching side)",
                    msg.hostname,
                )
                self._drop_pending(conn)
                return
            with self._pending_lock:
                if conn in self._pending_conns:
                    self._pending_conns.remove(conn)
            side.auth = _AuthState()
            side.authenticated = False
            side.connection = conn

        side.hostname = msg.hostname
        log.info(
            "Peer identified: %s (v%d, %s side)", msg.hostname, msg.version, side.side
        )

        if not self._check_peer_compat(side, msg.version, msg.direction):
            side.known = None  # don't hammer an incompatible peer
            self._drop_connection(conn)
            return

        conn.send(
            HelloAckMessage(hostname=self.config.hostname, direction=side.side)
        )
        self._start_auth_as_server(side)

    def _handle_hello_ack(self, side: _Side, msg: HelloAckMessage) -> None:
        """Received HELLO_ACK; the peer will now send AUTH_CHALLENGE."""
        side.hostname = msg.hostname
        log.info("Peer acknowledged: %s (v%d)", msg.hostname, msg.version)
        if not self._check_peer_compat(side, msg.version, msg.direction):
            side.known = None
            if side.connection:
                self._drop_connection(side.connection)

    # --- Authentication ---

    def _start_auth_as_server(self, side: _Side) -> None:
        """Initiate authentication as the challenger (received HELLO)."""
        conn = side.connection
        if not conn:
            return

        side.auth = _AuthState()
        side.auth.role = "server"

        pairing = load_pairing(side.hostname or "")
        if pairing:
            log.info("Found saved pairing for %s", side.hostname)
            key, salt = pairing
            side.auth.key = key
            side.auth.used_saved = True
            nonce = generate_nonce()
            side.auth.nonce = nonce
            # Give the peer a little slack in case it needs to re-pair
            conn.pause_keepalive(self.config.pairing_timeout_s)
            conn.send(AuthChallengeMessage(nonce=nonce, salt=salt, is_new=False))
        else:
            conn.pause_keepalive(self.config.pairing_timeout_s)
            code = generate_pairing_code()
            print(f"\n{'=' * 50}")
            print(f"  PAIRING CODE for {side.label()}: {code}")
            print("  Enter this code on the other machine when prompted.")
            print(f"{'=' * 50}\n")

            key, salt = derive_key(code)
            side.auth.key = key
            side.auth.salt = salt
            side.auth.is_new_pairing = True
            nonce = generate_nonce()
            side.auth.nonce = nonce
            conn.send(AuthChallengeMessage(nonce=nonce, salt=salt, is_new=True))

    def _handle_auth_challenge(self, side: _Side, msg: AuthChallengeMessage) -> None:
        """Received auth challenge — compute HMAC response."""
        conn = side.connection
        if not conn:
            return

        side.auth = _AuthState()
        side.auth.role = "client"

        peer_hostname = side.hostname or ""

        if not msg.is_new:
            pairing = load_pairing(peer_hostname)
            if pairing:
                key, _ = pairing
                log.info("Using saved pairing for %s", peer_hostname)
                side.auth.key = key
                side.auth.nonce = msg.nonce
                side.auth.used_saved = True
                conn.send(AuthResponseMessage(hmac_digest=compute_hmac(key, msg.nonce)))
            else:
                # We don't know this peer anymore; tell it so it can discard
                # its stale pairing and restart with a fresh pairing code.
                log.info("Peer has a saved pairing for us but we don't; re-pairing")
                conn.send(AuthFailMessage())
            return

        # Fresh pairing: ask the user for the code shown on the other machine.
        # input() runs on its own thread so the recv loop stays live.
        side.auth.is_new_pairing = True
        conn.pause_keepalive(self.config.pairing_timeout_s)
        threading.Thread(
            target=self._prompt_pairing_code,
            args=(side, msg.nonce, msg.salt),
            daemon=True,
        ).start()

    def _prompt_pairing_code(self, side: _Side, nonce: bytes, salt: bytes) -> None:
        """Prompt for pairing code on a separate thread."""
        try:
            while True:
                code = input(
                    f"Enter the pairing code shown on {side.label()}: "
                ).strip()
                if len(code) == 6 and code.isdigit():
                    break
                print("The pairing code is 6 digits. Try again.")
        except EOFError:
            log.warning("Pairing code input cancelled")
            return

        key, _ = derive_key(code, salt=salt)
        side.auth.key = key
        side.auth.salt = salt
        side.auth.nonce = nonce

        conn = side.connection
        if not conn:
            return
        conn.send(AuthResponseMessage(hmac_digest=compute_hmac(key, nonce)))
        # Keepalive stays paused until AUTH_OK arrives and encryption is on;
        # the pairing-timeout deadline still bounds a peer that never answers.

    def _handle_auth_response(self, side: _Side, msg: AuthResponseMessage) -> None:
        """Verify the peer's HMAC response (challenger side)."""
        conn = side.connection
        if not conn:
            return

        key, nonce = side.auth.key, side.auth.nonce
        if not key or not nonce:
            conn.send(AuthFailMessage())
            return

        if verify_hmac(key, nonce, msg.hmac_digest):
            log.info("Authentication successful (%s side)!", side.side)
            # AUTH_OK is the last plaintext frame; everything after it is
            # sealed. The client flips at the same point on receipt.
            conn.send(AuthOkMessage())
            conn.enable_encryption(FrameCipher.for_role("server", key, nonce))
            conn.resume_keepalive()

            if side.auth.is_new_pairing and side.auth.salt and side.hostname:
                save_pairing(side.hostname, key, side.auth.salt)

            side.authenticated = True
            self.state.transition(ControlMode.LOCAL)
            print(f"Connected to {side.hostname} ({side.side})!")
        else:
            log.warning("Authentication failed - bad HMAC")
            if side.auth.is_new_pairing:
                print(
                    "The code entered on the other machine was wrong. "
                    "Reconnecting for another attempt...",
                    file=sys.stderr,
                )
            conn.send(AuthFailMessage())
            self._drop_connection(conn)

    def _handle_auth_ok(self, side: _Side, msg: AuthOkMessage) -> None:
        """Authentication was accepted by the challenger."""
        log.info("Authenticated by peer (%s side)!", side.side)
        conn = side.connection
        if conn:
            if not side.auth.key or not side.auth.nonce:
                # Can't derive session keys — refuse to run unencrypted
                log.error("AUTH_OK without auth material; dropping connection")
                self._drop_connection(conn)
                return
            conn.enable_encryption(
                FrameCipher.for_role("client", side.auth.key, side.auth.nonce)
            )
            conn.resume_keepalive()

        if (
            side.auth.is_new_pairing
            and side.auth.salt
            and side.auth.key
            and side.hostname
        ):
            save_pairing(side.hostname, side.auth.key, side.auth.salt)

        side.authenticated = True
        self.state.transition(ControlMode.LOCAL)
        print(f"Connected to {side.hostname} ({side.side})!")

    def _handle_auth_fail(self, side: _Side, msg: AuthFailMessage) -> None:
        """Authentication was rejected — recover if a stale pairing caused it."""
        if side.auth.role == "server" and side.auth.used_saved:
            # Peer no longer recognizes our saved pairing (fresh install,
            # cleared config, ...). Discard it and restart auth with a new
            # pairing code on the same connection.
            log.info("Peer rejected our saved pairing; starting fresh pairing")
            if side.hostname:
                delete_pairing(side.hostname)
                self._start_auth_as_server(side)
            return

        if side.auth.role == "client" and side.auth.used_saved:
            # Our saved key is stale (peer re-paired or reset). Drop it so the
            # next connection attempt runs a fresh pairing.
            log.warning("Peer rejected our saved pairing; removing it")
            if side.hostname:
                delete_pairing(side.hostname)

        log.error("Authentication failed!")
        print(
            "Authentication failed. Tandem will reconnect and try again.",
            file=sys.stderr,
        )
        if side.connection:
            self._drop_connection(side.connection)

    def _drop_connection(self, conn: PeerConnection) -> None:
        """Deliberately close a connection and run disconnect cleanup.

        stop() alone would suppress the recv loop's disconnect callback (it
        checks the running flag), so cleanup/reconnect is invoked explicitly.
        """
        conn.stop()
        self._on_disconnect(conn)

    # --- Control transfer ---

    def _handle_control_request(self, side: _Side, msg: ControlRequestMessage) -> None:
        """The neighbor on `side` wants to control us."""
        # Glare: both cursors hit their edges at once, both sent requests.
        # Exactly one side must yield; tiebreak on instance id (fall back to
        # hostname when the peer instance is unknown).
        if time.monotonic() - side.pending_request_ts < _PENDING_REQUEST_TTL_S:
            ours = self.instance_id
            theirs = side.instance or (side.hostname or "")
            if ours > theirs:
                log.info("Simultaneous control requests; peer yields to us")
                return
            log.info("Simultaneous control requests; we yield to peer")
            side.pending_request_ts = 0.0

        if self.state.mode != ControlMode.LOCAL:
            log.warning("Got control request in mode %s, ignoring", self.state.mode)
            return

        conn = side.connection
        if not conn:
            return

        self._controlled_from = side.side
        if not self.state.transition(ControlMode.CONTROLLED):
            self._controlled_from = None
            return
        conn.send(ControlGrantMessage())

        # The controller's cursor exited toward us, so it enters at the edge
        # this neighbor sits on.
        self.injector.set_cursor_from_entry(side.side, msg.cursor_y_pct)
        show_cursor()
        log.info("Now being controlled from the %s", side.side)

    def _handle_control_grant(self, side: _Side, msg: ControlGrantMessage) -> None:
        """The neighbor on `side` accepted our control request."""
        side.pending_request_ts = 0.0

        # A grant for a handoff request: the remote cursor walked off our far
        # edge; from here we forward the controller's input downstream.
        if (
            self.state.mode == ControlMode.CONTROLLED
            and self._handoff_side == side.side
        ):
            self._handoff_side = None
            if self.state.transition(ControlMode.RELAYING):
                hide_cursor()
                log.info(
                    "Relaying input: %s -> %s", self._controlled_from, side.side
                )
            return

        self._controlling = side.side
        if not self.state.transition(ControlMode.CONTROLLING):
            self._controlling = None
            log.warning("Got control grant in mode %s, ignoring", self.state.mode)
            return
        self.capture.suppressing = True

        # Park and hide cursor to prevent drift on multi-display setups
        self._park_x, self._park_y = self.layout.park_position(side.side)
        warp_cursor(self._park_x, self._park_y)
        hide_cursor()

        self._send_clipboard()
        log.info("Now controlling the peer on the %s", side.side)

    def _handle_control_release(self, side: _Side, msg: ControlReleaseMessage) -> None:
        """The neighbor on `side` is releasing control back toward us."""
        y_pct = max(0.0, min(1.0, msg.cursor_y_pct))
        mode = self.state.mode

        if mode == ControlMode.CONTROLLING and side.side == self._controlling:
            if self.state.transition(ControlMode.LOCAL):
                self._park_cursor_at_edge(side.side, y_pct)
                log.info("Control released, back to LOCAL")
            return

        if mode == ControlMode.CONTROLLED and side.side == self._controlled_from:
            self.state.transition(ControlMode.LOCAL)
            log.info("Controller released us, back to LOCAL")
            return

        if mode == ControlMode.RELAYING:
            if side.side == self._controlled_from:
                # The session ended while the cursor was downstream; pass the
                # release along so the whole chain unwinds.
                down = self._other(side.side)
                if down and down.connection:
                    down.connection.send(ControlReleaseMessage(cursor_y_pct=y_pct))
                self.state.transition(ControlMode.LOCAL)
                log.info("Session released while relaying, back to LOCAL")
            else:
                # Downstream returned the cursor onto our screen.
                self._handoff_side = None
                if self.state.transition(ControlMode.CONTROLLED):
                    self.injector.set_cursor_from_entry(side.side, y_pct)
                    show_cursor()
                    log.info("Cursor returned from the %s, controlled again", side.side)
            return

        log.warning("Got control release in mode %s, ignoring", mode)

    def _on_edge_trigger(self, side_name: str, cursor_y_pct: float) -> None:
        """Called when an edge detector fires — request control of that side."""
        if self.state.mode != ControlMode.LOCAL:
            return
        side = self._side_obj(side_name)
        if side is None or not side.authenticated or not side.connection:
            return
        if self._local_buttons_down > 0:
            log.debug("Edge hit mid-drag, not switching")
            return

        log.info("Edge triggered (%s), requesting control", side_name)
        side.pending_request_ts = time.monotonic()
        side.connection.send(
            ControlRequestMessage(edge=side_name, cursor_y_pct=cursor_y_pct)
        )

    def _handoff_to(self, side_name: str, cursor_y_pct: float) -> None:
        """While CONTROLLED, pass the session on to the neighbor on `side_name`."""
        if self.state.mode != ControlMode.CONTROLLED:
            return
        far = self._side_obj(side_name)
        if far is None or not far.authenticated or not far.connection:
            return
        now = time.monotonic()
        recently_asked = now - self._handoff_ts < _HANDOFF_RETRY_S
        if self._handoff_side == side_name and recently_asked:
            return
        self._handoff_side = side_name
        self._handoff_ts = now
        far.pending_request_ts = now
        log.info("Cursor hit the far edge; requesting handoff to the %s", side_name)
        far.connection.send(
            ControlRequestMessage(edge=side_name, cursor_y_pct=cursor_y_pct)
        )

    def _return_control_to_peer(self) -> None:
        """Cursor reached the edge facing our controller — release back."""
        up = self._side_obj(self._controlled_from)
        if up is None or not up.connection:
            return

        self._send_clipboard()
        up.connection.send(ControlReleaseMessage(cursor_y_pct=self._cursor_y_pct()))
        self.state.transition(ControlMode.LOCAL)
        log.info("Returned control to the %s", up.side)

    def _cursor_y_pct(self) -> float:
        union = self.layout.union
        if not union.height:
            return 0.5
        y_pct = (self.injector.cursor_y - union.top) / union.height
        return max(0.0, min(1.0, y_pct))

    # --- Input event handling (from CGEventTap) ---

    def _on_input_event(self, event_type: int, event) -> bool:
        """Called for every input event from the event tap.

        Returns True to suppress the event (forward to peer),
        False to pass through normally.
        """
        # Events Tandem itself posted echo back through the tap. Treating
        # them as user input would arm the edge detector at the entry edge
        # (trailing injected moves land after we're back in LOCAL) and skew
        # the local button count — always pass them through untouched.
        if is_injected(event):
            return False

        mode = self.state.mode

        if mode == ControlMode.LOCAL:
            if event_type in MOUSE_MOVE_TYPES:
                loc = Quartz.CGEventGetLocation(event)
                for detector in self._detectors:
                    detector.update(loc.x, loc.y)
            elif event_type in _MOUSE_DOWN_TYPES:
                self._local_buttons_down += 1
            elif event_type in _MOUSE_UP_TYPES:
                self._local_buttons_down = max(0, self._local_buttons_down - 1)
            return False

        if mode == ControlMode.CONTROLLING:
            self._forward_event(event_type, event)
            # Warp cursor back to park position to prevent drift
            if event_type in MOUSE_MOVE_TYPES:
                warp_cursor(self._park_x, self._park_y)
            return True

        # CONTROLLED, RELAYING, or DISCONNECTED — pass through
        return False

    def _forward_event(self, event_type: int, event) -> None:
        """Serialize and send an input event to the controlled side."""
        target = self._side_obj(self._controlling)
        if target is None or not target.connection:
            return
        conn = target.connection

        if event_type in MOUSE_MOVE_TYPES:
            dx = Quartz.CGEventGetDoubleValueField(
                event, Quartz.kCGMouseEventDeltaX
            )
            dy = Quartz.CGEventGetDoubleValueField(
                event, Quartz.kCGMouseEventDeltaY
            )

            if event_type == Quartz.kCGEventMouseMoved:
                conn.send(MouseMoveMessage(dx=dx, dy=dy))
            else:
                button = Quartz.CGEventGetIntegerValueField(
                    event, Quartz.kCGMouseEventButtonNumber
                )
                conn.send(MouseDragMessage(dx=dx, dy=dy, button=button))

        elif event_type in _MOUSE_DOWN_TYPES or event_type in _MOUSE_UP_TYPES:
            button = Quartz.CGEventGetIntegerValueField(
                event, Quartz.kCGMouseEventButtonNumber
            )
            clicks = Quartz.CGEventGetIntegerValueField(
                event, Quartz.kCGMouseEventClickState
            )
            msg_type = (
                MessageType.MOUSE_DOWN
                if event_type in _MOUSE_DOWN_TYPES
                else MessageType.MOUSE_UP
            )
            conn.send(
                MouseButtonMessage(
                    msg_type=msg_type, button=button, click_count=clicks
                )
            )

        elif event_type == Quartz.kCGEventScrollWheel:
            dx = Quartz.CGEventGetDoubleValueField(
                event, Quartz.kCGScrollWheelEventPointDeltaAxis2
            )
            dy = Quartz.CGEventGetDoubleValueField(
                event, Quartz.kCGScrollWheelEventPointDeltaAxis1
            )
            conn.send(MouseScrollMessage(dx=dx, dy=dy))

        elif event_type in (Quartz.kCGEventKeyDown, Quartz.kCGEventKeyUp):
            keycode = Quartz.CGEventGetIntegerValueField(
                event, Quartz.kCGKeyboardEventKeycode
            )
            flags = Quartz.CGEventGetFlags(event)
            msg_type = (
                MessageType.KEY_DOWN
                if event_type == Quartz.kCGEventKeyDown
                else MessageType.KEY_UP
            )
            conn.send(KeyEventMessage(msg_type=msg_type, keycode=keycode, flags=flags))

        elif event_type == Quartz.kCGEventFlagsChanged:
            keycode = Quartz.CGEventGetIntegerValueField(
                event, Quartz.kCGKeyboardEventKeycode
            )
            flags = Quartz.CGEventGetFlags(event)
            conn.send(FlagsChangedMessage(keycode=keycode, flags=flags))

        else:
            # Forward unknown/gesture events as raw serialized CGEvent data
            cf_data = Quartz.CGEventCreateData(None, event)
            if cf_data:
                conn.send(GestureEventMessage(event_data=bytes(cf_data)))

    # --- Input injection handlers (when we're being controlled or relaying) ---

    def _maybe_relay(self, side: _Side, msg: Message) -> bool:
        """Forward a controller's message downstream when we're the relay."""
        if (
            self.state.mode == ControlMode.RELAYING
            and side.side == self._controlled_from
        ):
            down = self._other(side.side)
            if down and down.connection:
                down.connection.send(msg)
            return True
        return False

    def _handle_mouse_move(self, side: _Side, msg: MouseMoveMessage) -> None:
        if self._maybe_relay(side, msg):
            return
        if (
            self.state.mode != ControlMode.CONTROLLED
            or side.side != self._controlled_from
        ):
            return
        self.injector.move_mouse(msg.dx, msg.dy)

        x, y = self.injector.cursor_x, self.injector.cursor_y

        # Return control when the cursor reaches the outer edge facing the
        # controller (multi-monitor aware: monitor seams don't count).
        if self.layout.at_outer_edge(x, y, self._controlled_from):
            self._return_control_to_peer()
            return

        # Walk-through: at the opposite outer edge, hand the session on to
        # the next machine in the chain (if there is one).
        far = self._other(self._controlled_from)
        if far and far.authenticated and self.layout.at_outer_edge(x, y, far.side):
            self._handoff_to(far.side, self._cursor_y_pct())

    def _handle_mouse_button(self, side: _Side, msg: MouseButtonMessage) -> None:
        if self._maybe_relay(side, msg):
            return
        if (
            self.state.mode != ControlMode.CONTROLLED
            or side.side != self._controlled_from
        ):
            return
        if msg.msg_type == MessageType.MOUSE_DOWN:
            self.injector.mouse_down(msg.button, msg.click_count)
        else:
            self.injector.mouse_up(msg.button, msg.click_count)

    def _handle_mouse_scroll(self, side: _Side, msg: MouseScrollMessage) -> None:
        if self._maybe_relay(side, msg):
            return
        if (
            self.state.mode != ControlMode.CONTROLLED
            or side.side != self._controlled_from
        ):
            return
        self.injector.mouse_scroll(msg.dx, msg.dy)

    def _handle_mouse_drag(self, side: _Side, msg: MouseDragMessage) -> None:
        if self._maybe_relay(side, msg):
            return
        if (
            self.state.mode != ControlMode.CONTROLLED
            or side.side != self._controlled_from
        ):
            return
        self.injector.mouse_drag(msg.dx, msg.dy, msg.button)

    def _handle_key_event(self, side: _Side, msg: KeyEventMessage) -> None:
        if self._maybe_relay(side, msg):
            return
        if (
            self.state.mode != ControlMode.CONTROLLED
            or side.side != self._controlled_from
        ):
            return
        if msg.msg_type == MessageType.KEY_DOWN:
            self.injector.key_down(msg.keycode, msg.flags)
        else:
            self.injector.key_up(msg.keycode, msg.flags)

    def _handle_flags_changed(self, side: _Side, msg: FlagsChangedMessage) -> None:
        if self._maybe_relay(side, msg):
            return
        if (
            self.state.mode != ControlMode.CONTROLLED
            or side.side != self._controlled_from
        ):
            return
        self.injector.flags_changed(msg.keycode, msg.flags)

    def _handle_gesture(self, side: _Side, msg: GestureEventMessage) -> None:
        """Inject a raw gesture event from the controller."""
        if self._maybe_relay(side, msg):
            return
        if (
            self.state.mode != ControlMode.CONTROLLED
            or side.side != self._controlled_from
        ):
            return
        cf_data = Quartz.CFDataCreate(None, msg.event_data, len(msg.event_data))
        if cf_data:
            event = Quartz.CGEventCreateFromData(None, cf_data)
            if event:
                # The serialized event carries the sender's cursor location;
                # gestures are routed to the window under that point, so remap
                # it to where our virtual cursor actually is.
                Quartz.CGEventSetLocation(
                    event,
                    Quartz.CGPointMake(
                        self.injector.cursor_x, self.injector.cursor_y
                    ),
                )
                post_injected(event)

    def _handle_clipboard(self, side: _Side, msg: ClipboardDataMessage) -> None:
        """Received clipboard data — apply locally and pass along the chain."""
        if not self.config.clipboard_sync:
            return
        if len(msg.data) > self.config.clipboard_max_bytes:
            log.warning("Clipboard data too large (%d bytes), ignoring", len(msg.data))
            return
        self._last_clipboard_digest = self._clipboard_digest(
            msg.content_type, msg.data
        )
        write_clipboard(msg.content_type, msg.data)
        log.info("Clipboard synced: %s (%d bytes)", msg.content_type, len(msg.data))

        # Forward one hop away from where it came, so every machine in the
        # chain converges on the same clipboard (the digest stops echoes).
        other = self._other(side.side)
        if other and other.authenticated and other.connection:
            other.connection.send(msg)

    def _handle_pong(self, side: _Side, msg: PongMessage) -> None:
        latency = (time.time() - msg.timestamp) * 1000
        log.debug("Pong latency (%s): %.1fms", side.side, latency)

    # --- Mode transitions ---

    def _on_mode_change(self, old: ControlMode, new: ControlMode) -> None:
        """React to mode transitions."""
        if old == ControlMode.CONTROLLED:
            # Never leave injected buttons/keys/modifiers stuck behind
            self.injector.release_all()

        if new in (ControlMode.LOCAL, ControlMode.DISCONNECTED):
            self._controlling = None
            self._controlled_from = None
            self._handoff_side = None

        if new == ControlMode.LOCAL:
            self.capture.suppressing = False
            # Drop any dwell accumulated before control changed hands, so a
            # cursor left at the switch edge can't insta-trigger later.
            for detector in self._detectors:
                detector.reset()
                detector.enabled = True
            show_cursor()
        elif new in (
            ControlMode.CONTROLLING,
            ControlMode.CONTROLLED,
            ControlMode.RELAYING,
        ):
            for detector in self._detectors:
                detector.enabled = False
        elif new == ControlMode.DISCONNECTED:
            self.capture.suppressing = False
            for detector in self._detectors:
                detector.enabled = False
            show_cursor()

    # --- Disconnection and reconnection ---

    def _on_disconnect(self, conn: PeerConnection) -> None:
        """Handle a connection dying (either a bound side or a pending one)."""
        with self._pending_lock:
            if conn in self._pending_conns:
                self._pending_conns.remove(conn)
                return

        side = self._side_of(conn)
        if side is None:
            return  # stale callback from an already-replaced connection

        log.warning("Peer on the %s disconnected", side.side)
        side.connection = None
        side.authenticated = False
        side.auth = _AuthState()
        side.hostname = None

        mode = self.state.mode
        if (mode == ControlMode.CONTROLLING and self._controlling == side.side) or (
            mode == ControlMode.CONTROLLED and self._controlled_from == side.side
        ):
            self.state.transition(ControlMode.LOCAL)
        elif mode == ControlMode.RELAYING:
            if self._controlled_from == side.side:
                # Upstream (the controller) died; unwind the chain downstream.
                down = self._other(side.side)
                if down and down.connection:
                    down.connection.send(ControlReleaseMessage())
                self.state.transition(ControlMode.LOCAL)
            elif self._other(self._controlled_from) is side:
                # Downstream died; the cursor falls back onto our screen and
                # the controller keeps the session without noticing.
                self._handoff_side = None
                if self.state.transition(ControlMode.CONTROLLED):
                    self.injector.set_cursor_from_entry(side.side, 0.5)
                    show_cursor()
                    log.info(
                        "Downstream on the %s died; cursor back on our screen",
                        side.side,
                    )

        if not any(s.connection for s in self.sides.values()):
            self.state.transition(ControlMode.DISCONNECTED)

        if not self._shutting_down:
            print(
                f"Peer on the {side.side} disconnected. "
                "Reconnecting when it comes back..."
            )
            self._schedule_reconnect(side)

    def _schedule_reconnect(self, side: _Side) -> None:
        """Start the reconnect loop for one side (idempotent)."""
        if self._shutting_down or side.known is None:
            return
        with self._reconnect_lock:
            if side.reconnect_thread and side.reconnect_thread.is_alive():
                return
            side.reconnect_thread = threading.Thread(
                target=self._reconnect_loop,
                args=(side,),
                name=f"tandem-reconnect-{side.side}",
                daemon=True,
            )
            side.reconnect_thread.start()

    def _reconnect_loop(self, side: _Side) -> None:
        """Retry connecting to a side's last known peer with backoff.

        mDNS re-announcements also feed _on_peer_found, so whichever path
        succeeds first wins; the connecting lock keeps it single.
        """
        attempt = 0
        # Non-initiators hold back at first so the initiator gets a clean shot
        if side.instance and not self._is_initiator_for(side.instance):
            time.sleep(_NON_INITIATOR_GRACE_S)

        while not self._shutting_down and side.connection is None:
            if side.known is None:
                return
            delay = _RECONNECT_BACKOFF[min(attempt, len(_RECONNECT_BACKOFF) - 1)]
            # Jitter breaks lockstep when both sides reconnect simultaneously
            # (e.g. both configured with --connect at each other)
            time.sleep(delay * (0.75 + random.random() * 0.5))
            if self._shutting_down or side.connection is not None:
                return
            log.info("Reconnect attempt %d to %s", attempt + 1, side.label())
            self._connect_to_side_quiet(side)
            attempt += 1

    def _connect_to_side_quiet(self, side: _Side) -> None:
        """Like _connect_to_side but never reschedules (used by the loop)."""
        sock = self._dial(side)
        if sock is None:
            return
        with self._connecting_lock:
            if side.connection is not None:
                sock.close()
                return
            self._setup_connection(sock, is_initiator=True, side=side)

    # --- Clipboard sync ---

    def _clipboard_watcher(self) -> None:
        """Poll the pasteboard change counter and sync new copies live.

        The counter read is a cheap integer; actual clipboard content is only
        read (and hashed/deduped) when the counter moves.
        """
        try:
            last_count = clipboard_change_count()
        except Exception:
            last_count = -1
        while not self._shutting_down:
            time.sleep(1.0)
            if not self._authenticated or not self.config.clipboard_sync:
                continue
            try:
                count = clipboard_change_count()
            except Exception:
                log.exception("Clipboard change check failed")
                continue
            if count != last_count:
                last_count = count
                try:
                    self._send_clipboard()
                except Exception:
                    log.exception("Live clipboard sync failed")

    @staticmethod
    def _clipboard_digest(content_type: str, data: bytes) -> bytes:
        h = hashlib.sha256(content_type.encode("utf-8"))
        h.update(data)
        return h.digest()

    def _send_clipboard(self) -> None:
        """Read the clipboard and send it to every authenticated neighbor."""
        if not self.config.clipboard_sync:
            return
        targets = [
            s.connection
            for s in self.sides.values()
            if s.authenticated and s.connection
        ]
        if not targets:
            return

        result = read_clipboard()
        if result is None:
            return

        content_type, data = result
        if len(data) > self.config.clipboard_max_bytes:
            log.warning("Clipboard too large to sync (%d bytes)", len(data))
            return

        digest = self._clipboard_digest(content_type, data)
        if digest == self._last_clipboard_digest:
            log.debug("Clipboard unchanged, not resending")
            return
        self._last_clipboard_digest = digest

        for conn in targets:
            conn.send(ClipboardDataMessage(content_type=content_type, data=data))
        log.info("Sent clipboard: %s (%d bytes)", content_type, len(data))

    # --- Cursor parking ---

    def _park_cursor_at_edge(self, side_name: str, y_pct: float = 0.5) -> None:
        """Place the cursor near the edge the session left through."""
        x, y = self.layout.edge_entry_point(side_name, y_pct, margin=20.0)
        warp_cursor(x, y)
