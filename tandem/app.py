"""TandemApp orchestrator: wires all components together."""

import logging
import signal
import socket
import sys
import threading
import time

import Quartz

from tandem.clipboard import read_clipboard, write_clipboard
from tandem.config import TandemConfig
from tandem.discovery import TandemDiscovery
from tandem.input_capture import EdgeDetector, InputCapture
from tandem.input_inject import InputInjector, hide_cursor, show_cursor, warp_cursor
from tandem.network import ConnectionListener, PeerConnection, connect_to_peer
from tandem.permissions import check_accessibility
from tandem.protocol import (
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
from tandem.screen import get_main_screen_bounds
from tandem.security import (
    compute_hmac,
    derive_key,
    generate_nonce,
    generate_pairing_code,
    load_pairing,
    save_pairing,
    verify_hmac,
)
from tandem.state import ControlMode, StateMachine

log = logging.getLogger(__name__)


class TandemApp:
    """Main application: manages lifecycle and routes events between components."""

    def __init__(self, config: TandemConfig) -> None:
        self.config = config
        self.state = StateMachine()
        self.state.on_transition(self._on_mode_change)

        self.screen_bounds = get_main_screen_bounds()
        self.peer_connection: PeerConnection | None = None
        self.peer_hostname: str | None = None

        # Input capture (created on main thread)
        self.capture = InputCapture(on_event=self._on_input_event)

        # Edge detector
        self.edge_detector = EdgeDetector(
            edge=config.switch_edge,
            screen_bounds=self.screen_bounds,
            dwell_ms=config.edge_dwell_ms,
            cooldown_ms=config.edge_cooldown_ms,
            on_edge_trigger=self._on_edge_trigger,
        )

        # Input injector (for when we're being controlled)
        self.injector = InputInjector(self.screen_bounds)

        # Discovery
        self.discovery = TandemDiscovery(
            hostname=config.hostname,
            port=config.port,
            on_peer_found=self._on_peer_found,
            on_peer_lost=self._on_peer_lost,
        )

        # Listener
        self.listener = ConnectionListener(
            port=config.port,
            on_accept=self._on_incoming_connection,
        )

        self._connecting_lock = threading.Lock()
        self._connected = threading.Event()
        self._is_initiator = False
        self._shutting_down = False

        # Cursor park position (where to lock cursor while CONTROLLING)
        self._park_x = self.screen_bounds.center_x
        self._park_y = self.screen_bounds.center_y

    def run(self) -> None:
        """Start the application. Blocks on CFRunLoop (must be main thread)."""
        # Check accessibility
        if not check_accessibility():
            print("Please grant permissions and restart Tandem.", file=sys.stderr)
            sys.exit(1)

        # Install signal handlers for clean shutdown
        signal.signal(signal.SIGINT, self._signal_handler)
        signal.signal(signal.SIGTERM, self._signal_handler)

        # Create event tap on main thread
        if not self.capture.create_tap():
            sys.exit(1)

        # Start network listener and discovery
        self.listener.start()
        self.discovery.start()

        log.info(
            "Tandem running — peer direction: %s, port: %d",
            self.config.direction,
            self.config.port,
        )
        print(
            f"Tandem is running. Peer is to the {self.config.direction}.\n"
            f"Waiting for peer on port {self.config.port}..."
        )

        # Run the CFRunLoop (blocks, processes event tap callbacks)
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

        # Always show cursor on shutdown
        show_cursor()

        self.capture.destroy()
        if self.peer_connection:
            self.peer_connection.stop()
        self.listener.stop()
        self.discovery.stop()

        log.info("Shutdown complete")

    def _signal_handler(self, signum, frame) -> None:
        log.info("Received signal %d, shutting down", signum)
        # Stop CFRunLoop from signal handler
        Quartz.CFRunLoopStop(Quartz.CFRunLoopGetMain())

    # --- Discovery callbacks ---

    def _on_peer_found(self, name: str, host: str, port: int) -> None:
        """Called when mDNS discovers a Tandem peer."""
        if self.peer_connection is not None:
            log.debug("Already connected, ignoring peer %s", name)
            return

        with self._connecting_lock:
            if self.peer_connection is not None:
                return
            log.info("Attempting to connect to peer %s at %s:%d", name, host, port)
            threading.Thread(
                target=self._connect_to_peer,
                args=(name, host, port),
                daemon=True,
            ).start()

    def _on_peer_lost(self, name: str) -> None:
        """Called when a peer's mDNS service disappears."""
        if self.peer_hostname == name:
            log.info("Peer %s lost via mDNS", name)

    # --- Connection setup ---

    def _connect_to_peer(self, name: str, host: str, port: int) -> None:
        """Initiate an outgoing connection to a discovered peer."""
        try:
            sock = connect_to_peer(host, port)
        except OSError as e:
            log.warning("Failed to connect to %s: %s", name, e)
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
        """Initialize the PeerConnection and perform handshake."""
        self._is_initiator = is_initiator
        conn = PeerConnection(
            sock=sock,
            on_message=self._on_message,
            on_disconnect=self._on_disconnect,
            keepalive_interval=self.config.keepalive_interval_s,
            keepalive_timeout=self.config.keepalive_timeout_s,
        )
        self.peer_connection = conn
        conn.start()

        if is_initiator:
            # Only the initiator sends HELLO; acceptor waits for it
            conn.send(HelloMessage(hostname=self.config.hostname))
            log.info("Sent HELLO (initiator)")
        else:
            log.info("Accepted connection, waiting for HELLO")

    # --- Message handling ---

    def _on_message(self, msg: Message) -> None:
        """Route incoming messages to the appropriate handler."""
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

    def _handle_hello(self, msg: HelloMessage) -> None:
        """Peer sent HELLO - respond with HELLO_ACK and start auth."""
        self.peer_hostname = msg.hostname
        log.info("Peer identified: %s (v%d)", msg.hostname, msg.version)

        conn = self.peer_connection
        if not conn:
            return

        # Send HELLO_ACK
        conn.send(HelloAckMessage(hostname=self.config.hostname))

        # Start authentication
        self._start_auth_as_server(msg.hostname)

    def _handle_hello_ack(self, msg: HelloAckMessage) -> None:
        """Received HELLO_ACK from peer."""
        self.peer_hostname = msg.hostname
        log.info("Peer acknowledged: %s (v%d)", msg.hostname, msg.version)
        # Wait for AUTH_CHALLENGE from peer (they are the server for auth)

    def _start_auth_as_server(self, peer_hostname: str) -> None:
        """Initiate authentication as the server (the one who received HELLO)."""
        conn = self.peer_connection
        if not conn:
            return

        # Check if we have a saved pairing
        pairing = load_pairing(peer_hostname)
        if pairing:
            log.info("Found saved pairing for %s", peer_hostname)
            key, salt = pairing
            nonce = generate_nonce()
            self._auth_nonce = nonce
            self._auth_key = key
            conn.send(AuthChallengeMessage(nonce=nonce, salt=salt))
        else:
            # Need new pairing - pause keepalive while user enters code on peer
            conn.keepalive_paused = True
            code = generate_pairing_code()
            print(f"\n{'='*50}")
            print(f"  PAIRING CODE: {code}")
            print(f"  Enter this code on the other machine when prompted.")
            print(f"{'='*50}\n")

            key, salt = derive_key(code)
            self._auth_key = key
            self._auth_salt = salt
            nonce = generate_nonce()
            self._auth_nonce = nonce
            conn.send(AuthChallengeMessage(nonce=nonce, salt=salt))

    def _handle_auth_challenge(self, msg: AuthChallengeMessage) -> None:
        """Received auth challenge - compute HMAC response."""
        conn = self.peer_connection
        if not conn:
            return

        peer_hostname = self.peer_hostname or ""
        pairing = load_pairing(peer_hostname)

        if pairing:
            key, _ = pairing
            log.info("Using saved pairing for %s", peer_hostname)
            digest = compute_hmac(key, msg.nonce)
            self._auth_key = key
            conn.send(AuthResponseMessage(hmac_digest=digest))
        else:
            # Pause keepalive while waiting for user input
            conn.keepalive_paused = True
            # Run input() in a separate thread so we don't block the recv loop
            threading.Thread(
                target=self._prompt_pairing_code,
                args=(msg.nonce, msg.salt),
                daemon=True,
            ).start()

    def _prompt_pairing_code(self, nonce: bytes, salt: bytes) -> None:
        """Prompt for pairing code on a separate thread."""
        try:
            code = input("Enter the pairing code shown on the other machine: ").strip()
            key, _ = derive_key(code, salt=salt)
            self._auth_key = key
            self._auth_salt = salt

            conn = self.peer_connection
            if not conn:
                return
            digest = compute_hmac(key, nonce)
            conn.send(AuthResponseMessage(hmac_digest=digest))
            conn.keepalive_paused = False
        except EOFError:
            log.warning("Pairing code input cancelled")

    def _handle_auth_response(self, msg: AuthResponseMessage) -> None:
        """Verify the peer's HMAC response."""
        conn = self.peer_connection
        if not conn:
            return

        key = getattr(self, "_auth_key", None)
        nonce = getattr(self, "_auth_nonce", None)
        if not key or not nonce:
            conn.send(AuthFailMessage())
            return

        if verify_hmac(key, nonce, msg.hmac_digest):
            log.info("Authentication successful!")
            conn.keepalive_paused = False
            conn.send(AuthOkMessage())

            # Save pairing if new
            salt = getattr(self, "_auth_salt", None)
            if salt and self.peer_hostname:
                save_pairing(self.peer_hostname, key, salt)

            self.state.transition(ControlMode.LOCAL)
            self._connected.set()
            print(f"Connected to {self.peer_hostname}!")
        else:
            log.warning("Authentication failed - bad HMAC")
            conn.keepalive_paused = False
            conn.send(AuthFailMessage())
            conn.stop()
            self.peer_connection = None

    def _handle_auth_ok(self, msg: AuthOkMessage) -> None:
        """Authentication was accepted by the server."""
        log.info("Authenticated by peer!")

        # Save pairing if new
        salt = getattr(self, "_auth_salt", None)
        key = getattr(self, "_auth_key", None)
        if salt and key and self.peer_hostname:
            save_pairing(self.peer_hostname, key, salt)

        self.state.transition(ControlMode.LOCAL)
        self._connected.set()
        print(f"Connected to {self.peer_hostname}!")

    def _handle_auth_fail(self, msg: AuthFailMessage) -> None:
        """Authentication was rejected."""
        log.error("Authentication failed!")
        print("Authentication failed. Please try again.", file=sys.stderr)
        if self.peer_connection:
            self.peer_connection.stop()
            self.peer_connection = None

    # --- Control transfer ---

    def _handle_control_request(self, msg: ControlRequestMessage) -> None:
        """Peer wants to control us."""
        if self.state.mode != ControlMode.LOCAL:
            log.warning("Got control request in mode %s, ignoring", self.state.mode)
            return

        conn = self.peer_connection
        if not conn:
            return

        # Accept the request
        conn.send(ControlGrantMessage())
        self.state.transition(ControlMode.CONTROLLED)

        # Position cursor at the entry edge
        # If peer's cursor exited their right edge, it enters our left edge
        entry_edge = "left" if msg.edge == "right" else "right"
        self.injector.set_cursor_from_entry(entry_edge, msg.cursor_y_pct)
        show_cursor()
        log.info("Now being controlled by peer (entry: %s)", entry_edge)

    def _handle_control_grant(self, msg: ControlGrantMessage) -> None:
        """Peer accepted our control request."""
        self.state.transition(ControlMode.CONTROLLING)
        self.capture.suppressing = True

        # Park and hide cursor to prevent drift on multi-display setups
        margin = 20.0
        if self.config.switch_edge == "right":
            self._park_x = self.screen_bounds.right - margin
        else:
            self._park_x = self.screen_bounds.left + margin
        self._park_y = self.screen_bounds.center_y
        warp_cursor(self._park_x, self._park_y)
        hide_cursor()

        # Send clipboard
        self._send_clipboard()

        log.info("Now controlling peer")

    def _handle_control_release(self, msg: ControlReleaseMessage) -> None:
        """Peer is releasing control back to us."""
        if self.state.mode == ControlMode.CONTROLLED:
            self.state.transition(ControlMode.LOCAL)
            log.info("Peer released control, back to LOCAL")
        elif self.state.mode == ControlMode.CONTROLLING:
            # Peer signaled us to stop controlling
            self.state.transition(ControlMode.LOCAL)
            self.capture.suppressing = False
            show_cursor()
            # Park cursor at the edge we came from
            self._park_cursor_at_edge()
            log.info("Control released, back to LOCAL")

    # --- Input event handling (from CGEventTap) ---

    def _on_input_event(self, event_type: int, event) -> bool:
        """Called for every input event from the event tap.

        Returns True to suppress the event (forward to peer),
        False to pass through normally.
        """
        mode = self.state.mode

        if mode == ControlMode.LOCAL:
            # In LOCAL mode, only track edge detection for mouse moves
            if event_type in (
                Quartz.kCGEventMouseMoved,
                Quartz.kCGEventLeftMouseDragged,
                Quartz.kCGEventRightMouseDragged,
                Quartz.kCGEventOtherMouseDragged,
            ):
                loc = Quartz.CGEventGetLocation(event)
                self.edge_detector.update(loc.x, loc.y)
            return False  # Don't suppress in LOCAL mode

        if mode == ControlMode.CONTROLLING:
            # Forward all events to peer
            self._forward_event(event_type, event)
            # Warp cursor back to park position to prevent drift on external displays
            if event_type in (
                Quartz.kCGEventMouseMoved,
                Quartz.kCGEventLeftMouseDragged,
                Quartz.kCGEventRightMouseDragged,
                Quartz.kCGEventOtherMouseDragged,
            ):
                warp_cursor(self._park_x, self._park_y)
            return True  # Suppress locally

        # CONTROLLED or DISCONNECTED - pass through
        return False

    def _forward_event(self, event_type: int, event) -> None:
        """Serialize and send an input event to the peer."""
        conn = self.peer_connection
        if not conn:
            return

        if event_type in (
            Quartz.kCGEventMouseMoved,
            Quartz.kCGEventLeftMouseDragged,
            Quartz.kCGEventRightMouseDragged,
            Quartz.kCGEventOtherMouseDragged,
        ):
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

        elif event_type in (
            Quartz.kCGEventLeftMouseDown,
            Quartz.kCGEventRightMouseDown,
            Quartz.kCGEventOtherMouseDown,
        ):
            button = Quartz.CGEventGetIntegerValueField(
                event, Quartz.kCGMouseEventButtonNumber
            )
            clicks = Quartz.CGEventGetIntegerValueField(
                event, Quartz.kCGMouseEventClickState
            )
            conn.send(
                MouseButtonMessage(
                    msg_type=MessageType.MOUSE_DOWN,
                    button=button,
                    click_count=clicks,
                )
            )

        elif event_type in (
            Quartz.kCGEventLeftMouseUp,
            Quartz.kCGEventRightMouseUp,
            Quartz.kCGEventOtherMouseUp,
        ):
            button = Quartz.CGEventGetIntegerValueField(
                event, Quartz.kCGMouseEventButtonNumber
            )
            clicks = Quartz.CGEventGetIntegerValueField(
                event, Quartz.kCGMouseEventClickState
            )
            conn.send(
                MouseButtonMessage(
                    msg_type=MessageType.MOUSE_UP,
                    button=button,
                    click_count=clicks,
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

        # Check if cursor hit the return edge (opposite of entry edge)
        return_edge = self.config.direction  # e.g., "right" means peer is right, so return edge is right
        x = self.injector.cursor_x
        margin = 1.0
        at_return_edge = False
        if return_edge == "right" and x >= self.screen_bounds.right - margin:
            at_return_edge = True
        elif return_edge == "left" and x <= self.screen_bounds.left + margin:
            at_return_edge = True

        if at_return_edge:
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
                Quartz.CGEventPost(Quartz.kCGHIDEventTap, event)

    def _handle_clipboard(self, msg: ClipboardDataMessage) -> None:
        """Received clipboard data from peer."""
        if len(msg.data) > self.config.clipboard_max_bytes:
            log.warning("Clipboard data too large (%d bytes), ignoring", len(msg.data))
            return
        write_clipboard(msg.content_type, msg.data)
        log.info(
            "Clipboard synced: %s (%d bytes)", msg.content_type, len(msg.data)
        )

    def _handle_pong(self, msg: PongMessage) -> None:
        latency = (time.time() - msg.timestamp) * 1000
        log.debug("Pong latency: %.1fms", latency)

    # --- Edge detection + mode transitions ---

    def _on_edge_trigger(self, cursor_y_pct: float) -> None:
        """Called when edge detector fires - request control of peer."""
        if self.state.mode != ControlMode.LOCAL:
            return

        conn = self.peer_connection
        if not conn:
            return

        log.info("Edge triggered, requesting control of peer")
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

        # Send clipboard before releasing
        self._send_clipboard()

        conn.send(ControlReleaseMessage())
        self.state.transition(ControlMode.LOCAL)
        log.info("Returned control to peer")

    def _on_mode_change(self, old: ControlMode, new: ControlMode) -> None:
        """React to mode transitions."""
        if new == ControlMode.LOCAL:
            self.capture.suppressing = False
            self.edge_detector.enabled = True
            show_cursor()
        elif new == ControlMode.CONTROLLING:
            self.edge_detector.enabled = False
        elif new == ControlMode.CONTROLLED:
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
        self._connected.clear()
        self.state.transition(ControlMode.DISCONNECTED)
        print("Peer disconnected. Waiting for reconnection...")

    # --- Clipboard sync ---

    def _send_clipboard(self) -> None:
        """Read clipboard and send to peer."""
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

        conn.send(ClipboardDataMessage(content_type=content_type, data=data))
        log.info("Sent clipboard: %s (%d bytes)", content_type, len(data))

    # --- Cursor parking ---

    def _park_cursor_at_edge(self) -> None:
        """Park the cursor at the edge we switched from."""
        margin = 20.0
        if self.config.switch_edge == "right":
            x = self.screen_bounds.right - margin
        else:
            x = self.screen_bounds.left + margin
        y = self.screen_bounds.center_y
        warp_cursor(x, y)
