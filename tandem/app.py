"""TandemApp orchestrator: wires all components together."""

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
_DIAL_TIMEOUT_S = 3.0  # per-address; multiple candidates are tried in turn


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

        self.peer_connection: PeerConnection | None = None
        self.peer_hostname: str | None = None
        self.peer_instance: str = ""
        # (hostname, candidate_ips, port)
        self._known_peer: tuple[str, list[str], int] | None = None
        self._authenticated = False
        self._auth = _AuthState()

        self.capture = InputCapture(on_event=self._on_input_event)

        self.edge_detector = EdgeDetector(
            edge=config.switch_edge,
            layout=self.layout,
            dwell_ms=config.edge_dwell_ms,
            cooldown_ms=config.edge_cooldown_ms,
            on_edge_trigger=self._on_edge_trigger,
        )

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
        self._reconnect_thread: threading.Thread | None = None
        self._shutting_down = False

        # Local physical button state; a switch is never triggered mid-drag
        self._local_buttons_down = 0
        # Timestamp of our last unanswered CONTROL_REQUEST (glare tiebreak)
        self._pending_request_ts = 0.0

        # Cursor park position while CONTROLLING
        self._park_x, self._park_y = self.layout.park_position(config.switch_edge)

        # Clipboard dedup: don't resend content the peer already has
        self._last_clipboard_digest: bytes | None = None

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
            self._known_peer = (host, [host], port)
            threading.Thread(
                target=self._connect_to_peer,
                args=(host, [host], port),
                daemon=True,
            ).start()
            print(
                f"Tandem is running. Peer is to the {self.config.direction}.\n"
                f"Connecting directly to {host}:{port}... (Ctrl+C to quit)"
            )
        else:
            self.discovery.start()
            print(
                f"Tandem is running. Peer is to the {self.config.direction}.\n"
                f"Waiting for peer on port {self.config.port}... (Ctrl+C to quit)"
            )

        log.info(
            "Tandem running — peer direction: %s, port: %d",
            self.config.direction,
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

        # Never leave the other machine with stuck input or a hidden cursor
        with contextlib.suppress(Exception):
            self.injector.release_all()
        show_cursor()

        self.capture.destroy()
        if self.peer_connection:
            self.peer_connection.stop()
        self.listener.stop()
        self.discovery.stop()
        self.layout.stop_watching()

        log.info("Shutdown complete")

    def _signal_handler(self, signum, frame) -> None:
        log.info("Received signal %d, shutting down", signum)
        Quartz.CFRunLoopStop(Quartz.CFRunLoopGetMain())

    # --- Discovery callbacks ---

    def _on_peer_found(
        self, name: str, hosts: list[str], port: int, instance: str
    ) -> None:
        """Called when mDNS discovers (or re-resolves) a Tandem peer."""
        self._known_peer = (name, list(hosts), port)
        self.peer_instance = instance

        if self.peer_connection is not None:
            log.debug("Already connected, noting peer %s", name)
            return

        # Deterministic tiebreak: only one side initiates, so simultaneous
        # connects (glare) can't produce two half-open connections that each
        # side then rejects. The non-initiator connects anyway after a grace
        # period in case the initiator's discovery is broken.
        if instance and not self._is_initiator_for(instance):
            log.info("Peer %s found; waiting for it to connect to us", name)
            threading.Thread(
                target=self._fallback_connect,
                args=(name, hosts, port),
                daemon=True,
            ).start()
            return

        log.info("Attempting to connect to peer %s", name)
        threading.Thread(
            target=self._connect_to_peer,
            args=(name, hosts, port),
            daemon=True,
        ).start()

    def _is_initiator_for(self, peer_instance: str) -> bool:
        return self.instance_id < peer_instance

    def _fallback_connect(self, name: str, hosts: list[str], port: int) -> None:
        time.sleep(_NON_INITIATOR_GRACE_S)
        if self.peer_connection is None and not self._shutting_down:
            log.info("Peer never connected to us; trying %s ourselves", name)
            self._connect_to_peer(name, hosts, port)

    def _on_peer_lost(self, name: str) -> None:
        """Called when a peer's mDNS service disappears."""
        if self.peer_hostname == name or (
            self._known_peer and self._known_peer[0] == name
        ):
            log.info("Peer %s lost via mDNS (keeping reconnect attempts alive)", name)

    # --- Connection setup ---

    def _dial(self, name: str, hosts: list[str], port: int) -> socket.socket | None:
        """Try each candidate address (LAN-ranked) until one connects."""
        for host in order_candidate_hosts(hosts):
            if self.peer_connection is not None or self._shutting_down:
                return None
            try:
                return connect_to_peer(host, port, timeout=_DIAL_TIMEOUT_S)
            except OSError as e:
                log.debug("Address %s unreachable for %s: %s", host, name, e)
        log.warning("Could not reach %s on any of: %s", name, ", ".join(hosts))
        return None

    def _connect_to_peer(self, name: str, hosts: list[str], port: int) -> None:
        """Initiate an outgoing connection to a discovered peer."""
        sock = self._dial(name, hosts, port)
        if sock is None:
            self._schedule_reconnect()
            return

        with self._connecting_lock:
            if self.peer_connection is not None:
                sock.close()
                return
            self._setup_connection(sock, is_initiator=True)

    def _on_incoming_connection(self, sock: socket.socket) -> None:
        """Handle an incoming TCP connection from a peer."""
        with self._connecting_lock:
            if self.peer_connection is not None:
                log.info("Already connected, rejecting incoming connection")
                sock.close()
                return
            self._setup_connection(sock, is_initiator=False)

    def _setup_connection(self, sock: socket.socket, is_initiator: bool) -> None:
        """Initialize the PeerConnection and start the handshake."""
        self._authenticated = False
        self._auth = _AuthState()
        conn = PeerConnection(
            sock=sock,
            on_message=self._on_message,
            on_disconnect=self._on_disconnect,
            keepalive_interval=self.config.keepalive_interval_s,
            keepalive_timeout=self.config.keepalive_timeout_s,
        )
        self.peer_connection = conn
        conn.start()
        # Keepalive stays paused for the whole handshake (bounded by the
        # pairing timeout). This also guarantees no plaintext ping can cross
        # the moment the channel switches to encrypted framing.
        conn.pause_keepalive(self.config.pairing_timeout_s)

        if is_initiator:
            # Only the initiator sends HELLO; acceptor waits for it
            conn.send(
                HelloMessage(
                    hostname=self.config.hostname, direction=self.config.direction
                )
            )
            log.info("Sent HELLO (initiator)")
        else:
            log.info("Accepted connection, waiting for HELLO")

    # --- Message handling ---

    def _on_message(self, msg: Message) -> None:
        """Route incoming messages to the appropriate handler."""
        if not self._authenticated and msg.msg_type not in _PRE_AUTH_TYPES:
            log.warning(
                "Dropping %s from unauthenticated peer", msg.msg_type.name
            )
            return

        handlers = {
            MessageType.HELLO: self._handle_hello,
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
            handler(msg)
        else:
            log.debug("Unhandled message type: %s", msg.msg_type)

    def _check_peer_compat(self, version: int, peer_direction: str) -> bool:
        """Returns False (and reports) when the peer cannot be talked to."""
        if version != PROTOCOL_VERSION:
            # Encrypted (v3+) and plaintext peers cannot interoperate; a
            # half-working session would be worse than a clear error.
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
        if peer_direction != "unknown" and peer_direction == self.config.direction:
            print(
                f"⚠  Both machines are configured with --direction "
                f"{self.config.direction}. One of them should use --direction "
                f"{'left' if self.config.direction == 'right' else 'right'} "
                "or edge switching will not line up.",
                file=sys.stderr,
            )
        return True

    def _handle_hello(self, msg: HelloMessage) -> None:
        """Peer sent HELLO - respond with HELLO_ACK and start auth."""
        if self.peer_hostname is not None:
            log.warning("Duplicate HELLO, ignoring")
            return
        self.peer_hostname = msg.hostname
        log.info("Peer identified: %s (v%d)", msg.hostname, msg.version)

        conn = self.peer_connection
        if not conn:
            return

        if not self._check_peer_compat(msg.version, msg.direction):
            self._known_peer = None  # don't hammer an incompatible peer
            self._drop_connection(conn)
            return

        conn.send(
            HelloAckMessage(
                hostname=self.config.hostname, direction=self.config.direction
            )
        )
        self._start_auth_as_server(msg.hostname)

    def _handle_hello_ack(self, msg: HelloAckMessage) -> None:
        """Received HELLO_ACK from peer; it will now send AUTH_CHALLENGE."""
        self.peer_hostname = msg.hostname
        log.info("Peer acknowledged: %s (v%d)", msg.hostname, msg.version)
        if not self._check_peer_compat(msg.version, msg.direction):
            self._known_peer = None
            if self.peer_connection:
                self._drop_connection(self.peer_connection)

    # --- Authentication ---

    def _start_auth_as_server(self, peer_hostname: str) -> None:
        """Initiate authentication as the challenger (received HELLO)."""
        conn = self.peer_connection
        if not conn:
            return

        self._auth = _AuthState()
        self._auth.role = "server"

        pairing = load_pairing(peer_hostname)
        if pairing:
            log.info("Found saved pairing for %s", peer_hostname)
            key, salt = pairing
            self._auth.key = key
            self._auth.used_saved = True
            nonce = generate_nonce()
            self._auth.nonce = nonce
            # Give the peer a little slack in case it needs to re-pair
            conn.pause_keepalive(self.config.pairing_timeout_s)
            conn.send(AuthChallengeMessage(nonce=nonce, salt=salt, is_new=False))
        else:
            conn.pause_keepalive(self.config.pairing_timeout_s)
            code = generate_pairing_code()
            print(f"\n{'=' * 50}")
            print(f"  PAIRING CODE: {code}")
            print("  Enter this code on the other machine when prompted.")
            print(f"{'=' * 50}\n")

            key, salt = derive_key(code)
            self._auth.key = key
            self._auth.salt = salt
            self._auth.is_new_pairing = True
            nonce = generate_nonce()
            self._auth.nonce = nonce
            conn.send(AuthChallengeMessage(nonce=nonce, salt=salt, is_new=True))

    def _handle_auth_challenge(self, msg: AuthChallengeMessage) -> None:
        """Received auth challenge - compute HMAC response."""
        conn = self.peer_connection
        if not conn:
            return

        self._auth = _AuthState()
        self._auth.role = "client"

        peer_hostname = self.peer_hostname or ""

        if not msg.is_new:
            pairing = load_pairing(peer_hostname)
            if pairing:
                key, _ = pairing
                log.info("Using saved pairing for %s", peer_hostname)
                self._auth.key = key
                self._auth.nonce = msg.nonce
                self._auth.used_saved = True
                conn.send(AuthResponseMessage(hmac_digest=compute_hmac(key, msg.nonce)))
            else:
                # We don't know this peer anymore; tell it so it can discard
                # its stale pairing and restart with a fresh pairing code.
                log.info("Peer has a saved pairing for us but we don't; re-pairing")
                conn.send(AuthFailMessage())
            return

        # Fresh pairing: ask the user for the code shown on the other machine.
        # input() runs on its own thread so the recv loop stays live.
        self._auth.is_new_pairing = True
        conn.pause_keepalive(self.config.pairing_timeout_s)
        threading.Thread(
            target=self._prompt_pairing_code,
            args=(msg.nonce, msg.salt),
            daemon=True,
        ).start()

    def _prompt_pairing_code(self, nonce: bytes, salt: bytes) -> None:
        """Prompt for pairing code on a separate thread."""
        try:
            while True:
                code = input(
                    "Enter the pairing code shown on the other machine: "
                ).strip()
                if len(code) == 6 and code.isdigit():
                    break
                print("The pairing code is 6 digits. Try again.")
        except EOFError:
            log.warning("Pairing code input cancelled")
            return

        key, _ = derive_key(code, salt=salt)
        self._auth.key = key
        self._auth.salt = salt
        self._auth.nonce = nonce

        conn = self.peer_connection
        if not conn:
            return
        conn.send(AuthResponseMessage(hmac_digest=compute_hmac(key, nonce)))
        # Keepalive stays paused until AUTH_OK arrives and encryption is on;
        # the pairing-timeout deadline still bounds a peer that never answers.

    def _handle_auth_response(self, msg: AuthResponseMessage) -> None:
        """Verify the peer's HMAC response (challenger side)."""
        conn = self.peer_connection
        if not conn:
            return

        key, nonce = self._auth.key, self._auth.nonce
        if not key or not nonce:
            conn.send(AuthFailMessage())
            return

        if verify_hmac(key, nonce, msg.hmac_digest):
            log.info("Authentication successful!")
            # AUTH_OK is the last plaintext frame; everything after it is
            # sealed. The client flips at the same point on receipt.
            conn.send(AuthOkMessage())
            conn.enable_encryption(FrameCipher.for_role("server", key, nonce))
            conn.resume_keepalive()

            if self._auth.is_new_pairing and self._auth.salt and self.peer_hostname:
                save_pairing(self.peer_hostname, key, self._auth.salt)

            self._authenticated = True
            self.state.transition(ControlMode.LOCAL)
            print(f"Connected to {self.peer_hostname}!")
        else:
            log.warning("Authentication failed - bad HMAC")
            if self._auth.is_new_pairing:
                print(
                    "The code entered on the other machine was wrong. "
                    "Reconnecting for another attempt...",
                    file=sys.stderr,
                )
            conn.send(AuthFailMessage())
            self._drop_connection(conn)

    def _handle_auth_ok(self, msg: AuthOkMessage) -> None:
        """Authentication was accepted by the challenger."""
        log.info("Authenticated by peer!")
        conn = self.peer_connection
        if conn:
            if not self._auth.key or not self._auth.nonce:
                # Can't derive session keys — refuse to run unencrypted
                log.error("AUTH_OK without auth material; dropping connection")
                self._drop_connection(conn)
                return
            conn.enable_encryption(
                FrameCipher.for_role("client", self._auth.key, self._auth.nonce)
            )
            conn.resume_keepalive()

        if (
            self._auth.is_new_pairing
            and self._auth.salt
            and self._auth.key
            and self.peer_hostname
        ):
            save_pairing(self.peer_hostname, self._auth.key, self._auth.salt)

        self._authenticated = True
        self.state.transition(ControlMode.LOCAL)
        print(f"Connected to {self.peer_hostname}!")

    def _handle_auth_fail(self, msg: AuthFailMessage) -> None:
        """Authentication was rejected — recover if a stale pairing caused it."""
        if self._auth.role == "server" and self._auth.used_saved:
            # Peer no longer recognizes our saved pairing (fresh install,
            # cleared config, ...). Discard it and restart auth with a new
            # pairing code on the same connection.
            log.info("Peer rejected our saved pairing; starting fresh pairing")
            if self.peer_hostname:
                delete_pairing(self.peer_hostname)
                self._start_auth_as_server(self.peer_hostname)
            return

        if self._auth.role == "client" and self._auth.used_saved:
            # Our saved key is stale (peer re-paired or reset). Drop it so the
            # next connection attempt runs a fresh pairing.
            log.warning("Peer rejected our saved pairing; removing it")
            if self.peer_hostname:
                delete_pairing(self.peer_hostname)

        log.error("Authentication failed!")
        print(
            "Authentication failed. Tandem will reconnect and try again.",
            file=sys.stderr,
        )
        if self.peer_connection:
            self._drop_connection(self.peer_connection)

    def _drop_connection(self, conn: PeerConnection) -> None:
        """Deliberately close a connection and run disconnect cleanup.

        stop() alone would suppress the recv loop's disconnect callback (it
        checks the running flag), so cleanup/reconnect is invoked explicitly.
        """
        conn.stop()
        self._on_disconnect()

    # --- Control transfer ---

    def _handle_control_request(self, msg: ControlRequestMessage) -> None:
        """Peer wants to control us."""
        # Glare: both cursors hit their edges at once, both sent requests.
        # Exactly one side must yield; tiebreak on instance id (fall back to
        # hostname when the peer instance is unknown).
        if time.monotonic() - self._pending_request_ts < _PENDING_REQUEST_TTL_S:
            ours = self.instance_id
            theirs = self.peer_instance or (self.peer_hostname or "")
            if ours > theirs:
                log.info("Simultaneous control requests; peer yields to us")
                return
            log.info("Simultaneous control requests; we yield to peer")
            self._pending_request_ts = 0.0

        if self.state.mode != ControlMode.LOCAL:
            log.warning("Got control request in mode %s, ignoring", self.state.mode)
            return

        conn = self.peer_connection
        if not conn:
            return

        if not self.state.transition(ControlMode.CONTROLLED):
            return
        conn.send(ControlGrantMessage())

        # If the peer's cursor exited its right edge, it enters our left edge
        entry_edge = "left" if msg.edge == "right" else "right"
        self.injector.set_cursor_from_entry(entry_edge, msg.cursor_y_pct)
        show_cursor()
        log.info("Now being controlled by peer (entry: %s)", entry_edge)

    def _handle_control_grant(self, msg: ControlGrantMessage) -> None:
        """Peer accepted our control request."""
        self._pending_request_ts = 0.0
        if not self.state.transition(ControlMode.CONTROLLING):
            log.warning("Got control grant in mode %s, ignoring", self.state.mode)
            return
        self.capture.suppressing = True

        # Park and hide cursor to prevent drift on multi-display setups
        self._park_x, self._park_y = self.layout.park_position(
            self.config.switch_edge
        )
        warp_cursor(self._park_x, self._park_y)
        hide_cursor()

        self._send_clipboard()
        log.info("Now controlling peer")

    def _handle_control_release(self, msg: ControlReleaseMessage) -> None:
        """Peer is releasing control back to us."""
        if self.state.mode == ControlMode.CONTROLLED:
            self.state.transition(ControlMode.LOCAL)
            log.info("Peer released control, back to LOCAL")
        elif self.state.mode == ControlMode.CONTROLLING:
            self.state.transition(ControlMode.LOCAL)
            self._park_cursor_at_edge()
            log.info("Control released, back to LOCAL")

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
                self.edge_detector.update(loc.x, loc.y)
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

        # CONTROLLED or DISCONNECTED - pass through
        return False

    def _forward_event(self, event_type: int, event) -> None:
        """Serialize and send an input event to the peer."""
        conn = self.peer_connection
        if not conn:
            return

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

    # --- Input injection handlers (when we're being controlled) ---

    def _handle_mouse_move(self, msg: MouseMoveMessage) -> None:
        if self.state.mode != ControlMode.CONTROLLED:
            return
        self.injector.move_mouse(msg.dx, msg.dy)

        # Return control when the cursor reaches the outer edge facing the
        # controller (multi-monitor aware: monitor seams don't count).
        return_edge = self.config.direction
        if self.layout.at_outer_edge(
            self.injector.cursor_x, self.injector.cursor_y, return_edge
        ):
            self._return_control_to_peer()

    def _handle_mouse_button(self, msg: MouseButtonMessage) -> None:
        if self.state.mode != ControlMode.CONTROLLED:
            return
        if msg.msg_type == MessageType.MOUSE_DOWN:
            self.injector.mouse_down(msg.button, msg.click_count)
        else:
            self.injector.mouse_up(msg.button, msg.click_count)

    def _handle_mouse_scroll(self, msg: MouseScrollMessage) -> None:
        if self.state.mode != ControlMode.CONTROLLED:
            return
        self.injector.mouse_scroll(msg.dx, msg.dy)

    def _handle_mouse_drag(self, msg: MouseDragMessage) -> None:
        if self.state.mode != ControlMode.CONTROLLED:
            return
        self.injector.mouse_drag(msg.dx, msg.dy, msg.button)

    def _handle_key_event(self, msg: KeyEventMessage) -> None:
        if self.state.mode != ControlMode.CONTROLLED:
            return
        if msg.msg_type == MessageType.KEY_DOWN:
            self.injector.key_down(msg.keycode, msg.flags)
        else:
            self.injector.key_up(msg.keycode, msg.flags)

    def _handle_flags_changed(self, msg: FlagsChangedMessage) -> None:
        if self.state.mode != ControlMode.CONTROLLED:
            return
        self.injector.flags_changed(msg.keycode, msg.flags)

    def _handle_gesture(self, msg: GestureEventMessage) -> None:
        """Inject a raw gesture event from peer."""
        if self.state.mode != ControlMode.CONTROLLED:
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

    def _handle_clipboard(self, msg: ClipboardDataMessage) -> None:
        """Received clipboard data from peer."""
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

    def _handle_pong(self, msg: PongMessage) -> None:
        latency = (time.time() - msg.timestamp) * 1000
        log.debug("Pong latency: %.1fms", latency)

    # --- Edge detection + mode transitions ---

    def _on_edge_trigger(self, cursor_y_pct: float) -> None:
        """Called when edge detector fires - request control of peer."""
        if self.state.mode != ControlMode.LOCAL or not self._authenticated:
            return
        if self._local_buttons_down > 0:
            log.debug("Edge hit mid-drag, not switching")
            return

        conn = self.peer_connection
        if not conn:
            return

        log.info("Edge triggered, requesting control of peer")
        self._pending_request_ts = time.monotonic()
        conn.send(
            ControlRequestMessage(
                edge=self.config.switch_edge,
                cursor_y_pct=cursor_y_pct,
            )
        )

    def _return_control_to_peer(self) -> None:
        """When cursor hits the return edge while being controlled, release back."""
        conn = self.peer_connection
        if not conn:
            return

        self._send_clipboard()
        conn.send(ControlReleaseMessage())
        self.state.transition(ControlMode.LOCAL)
        log.info("Returned control to peer")

    def _on_mode_change(self, old: ControlMode, new: ControlMode) -> None:
        """React to mode transitions."""
        if old == ControlMode.CONTROLLED:
            # Never leave injected buttons/keys/modifiers stuck behind
            self.injector.release_all()

        if new == ControlMode.LOCAL:
            self.capture.suppressing = False
            # Drop any dwell accumulated before control changed hands, so a
            # cursor left at the switch edge can't insta-trigger later.
            self.edge_detector.reset()
            self.edge_detector.enabled = True
            show_cursor()
        elif new in (ControlMode.CONTROLLING, ControlMode.CONTROLLED):
            self.edge_detector.enabled = False
        elif new == ControlMode.DISCONNECTED:
            self.capture.suppressing = False
            self.edge_detector.enabled = False
            show_cursor()

    def _on_disconnect(self) -> None:
        """Handle peer disconnection."""
        log.warning("Peer disconnected")
        self.peer_connection = None
        self.peer_hostname = None
        self._authenticated = False
        self._auth = _AuthState()
        self.state.transition(ControlMode.DISCONNECTED)
        if not self._shutting_down:
            print("Peer disconnected. Reconnecting when it comes back...")
            self._schedule_reconnect()

    # --- Reconnection ---

    def _schedule_reconnect(self) -> None:
        """Start the reconnect loop (idempotent)."""
        if self._shutting_down or self._known_peer is None:
            return
        with self._reconnect_lock:
            if self._reconnect_thread and self._reconnect_thread.is_alive():
                return
            self._reconnect_thread = threading.Thread(
                target=self._reconnect_loop, name="tandem-reconnect", daemon=True
            )
            self._reconnect_thread.start()

    def _reconnect_loop(self) -> None:
        """Retry connecting to the last known peer with backoff.

        mDNS re-announcements also feed _on_peer_found, so whichever path
        succeeds first wins; the connecting lock keeps it single.
        """
        attempt = 0
        # Non-initiators hold back at first so the initiator gets a clean shot
        if self.peer_instance and not self._is_initiator_for(self.peer_instance):
            time.sleep(_NON_INITIATOR_GRACE_S)

        while not self._shutting_down and self.peer_connection is None:
            known = self._known_peer
            if known is None:
                return
            delay = _RECONNECT_BACKOFF[min(attempt, len(_RECONNECT_BACKOFF) - 1)]
            # Jitter breaks lockstep when both sides reconnect simultaneously
            # (e.g. both configured with --connect at each other)
            time.sleep(delay * (0.75 + random.random() * 0.5))
            if self._shutting_down or self.peer_connection is not None:
                return
            name, hosts, port = known
            log.info("Reconnect attempt %d to %s", attempt + 1, name)
            self._connect_to_peer_quiet(name, hosts, port)
            attempt += 1

    def _connect_to_peer_quiet(self, name: str, hosts: list[str], port: int) -> None:
        """Like _connect_to_peer but never reschedules (used by the loop)."""
        sock = self._dial(name, hosts, port)
        if sock is None:
            return
        with self._connecting_lock:
            if self.peer_connection is not None:
                sock.close()
                return
            self._setup_connection(sock, is_initiator=True)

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
        """Read clipboard and send to peer (skipped if unchanged)."""
        if not self.config.clipboard_sync:
            return
        conn = self.peer_connection
        if not conn:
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

        conn.send(ClipboardDataMessage(content_type=content_type, data=data))
        log.info("Sent clipboard: %s (%d bytes)", content_type, len(data))

    # --- Cursor parking ---

    def _park_cursor_at_edge(self) -> None:
        """Park the cursor at the edge we switched from."""
        x, y = self.layout.park_position(self.config.switch_edge)
        warp_cursor(x, y)
