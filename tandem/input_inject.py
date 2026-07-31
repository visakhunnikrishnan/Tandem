"""Input injection: create and post CGEvents for mouse and keyboard."""

import logging

import Quartz

from tandem.screen import DisplayLayout

log = logging.getLogger(__name__)

# Stamped into kCGEventSourceUserData on every event Tandem posts. Injected
# events echo back through our own CGEventTap; without the tag they are
# indistinguishable from the user's input, and a move injected at the switch
# edge would arm edge detection and trigger a phantom switch-back.
INJECTED_EVENT_TAG = 0x54444D  # "TDM"


def is_injected(event) -> bool:
    """True if this CGEvent was posted by Tandem itself."""
    return (
        Quartz.CGEventGetIntegerValueField(event, Quartz.kCGEventSourceUserData)
        == INJECTED_EVENT_TAG
    )


def post_injected(event) -> None:
    """Tag a CGEvent as Tandem's own and post it to the HID event tap."""
    Quartz.CGEventSetIntegerValueField(
        event, Quartz.kCGEventSourceUserData, INJECTED_EVENT_TAG
    )
    Quartz.CGEventPost(Quartz.kCGHIDEventTap, event)


class InputInjector:
    """Injects mouse and keyboard events by creating and posting CGEvents.

    Maintains a virtual cursor position since we receive relative deltas.
    The virtual cursor is clamped onto real displays (never a dead zone of an
    L-shaped arrangement). Held buttons and keys are tracked so they can be
    force-released if the controller disconnects mid-drag or mid-keypress.
    """

    def __init__(self, layout: DisplayLayout) -> None:
        self._layout = layout
        union = layout.union
        self._cursor_x = union.center_x
        self._cursor_y = union.center_y
        self._buttons_down: set[int] = set()
        self._keys_down: set[int] = set()
        self._flags: int = 0
        # Fractional scroll remainders (trackpads send sub-pixel deltas;
        # truncating them made slow scrolling feel dead)
        self._scroll_rx = 0.0
        self._scroll_ry = 0.0

    @property
    def cursor_x(self) -> float:
        return self._cursor_x

    @property
    def cursor_y(self) -> float:
        return self._cursor_y

    def set_cursor_from_entry(self, edge: str, y_pct: float) -> None:
        """Position cursor at the entry edge at the given Y fraction.

        y_pct is relative to the peer's desktop union; mapped onto ours by
        DisplayLayout.edge_entry_point, which also snaps onto the display
        actually present at that edge.
        """
        self._cursor_x, self._cursor_y = self._layout.edge_entry_point(edge, y_pct)
        Quartz.CGWarpMouseCursorPosition(
            Quartz.CGPointMake(self._cursor_x, self._cursor_y)
        )
        log.debug(
            "Cursor positioned at entry: edge=%s y_pct=%.2f -> (%.0f, %.0f)",
            edge,
            y_pct,
            self._cursor_x,
            self._cursor_y,
        )

    def _apply_delta(self, dx: float, dy: float) -> None:
        self._cursor_x, self._cursor_y = self._layout.clamp(
            self._cursor_x + dx, self._cursor_y + dy
        )

    def move_mouse(self, dx: float, dy: float) -> None:
        """Apply a relative mouse movement delta."""
        self._apply_delta(dx, dy)
        point = Quartz.CGPointMake(self._cursor_x, self._cursor_y)

        if self._buttons_down:
            # If any button is held, this is a drag
            button = min(self._buttons_down)
            event_type = _drag_type_for_button(button)
            event = Quartz.CGEventCreateMouseEvent(None, event_type, point, button)
        else:
            event = Quartz.CGEventCreateMouseEvent(
                None, Quartz.kCGEventMouseMoved, point, 0
            )

        post_injected(event)

    def mouse_down(self, button: int, click_count: int = 1) -> None:
        """Inject a mouse button press."""
        self._buttons_down.add(button)
        point = Quartz.CGPointMake(self._cursor_x, self._cursor_y)
        event = Quartz.CGEventCreateMouseEvent(
            None, _down_type_for_button(button), point, button
        )
        Quartz.CGEventSetIntegerValueField(
            event, Quartz.kCGMouseEventClickState, click_count
        )
        post_injected(event)

    def mouse_up(self, button: int, click_count: int = 1) -> None:
        """Inject a mouse button release."""
        self._buttons_down.discard(button)
        point = Quartz.CGPointMake(self._cursor_x, self._cursor_y)
        event = Quartz.CGEventCreateMouseEvent(
            None, _up_type_for_button(button), point, button
        )
        Quartz.CGEventSetIntegerValueField(
            event, Quartz.kCGMouseEventClickState, click_count
        )
        post_injected(event)

    def mouse_scroll(self, dx: float, dy: float) -> None:
        """Inject a scroll wheel event, carrying fractional remainders."""
        self._scroll_rx += dx
        self._scroll_ry += dy
        ix, iy = int(self._scroll_rx), int(self._scroll_ry)
        if ix == 0 and iy == 0:
            return
        self._scroll_rx -= ix
        self._scroll_ry -= iy
        event = Quartz.CGEventCreateScrollWheelEvent(
            None,
            Quartz.kCGScrollEventUnitPixel,
            2,  # wheel count (vertical + horizontal)
            iy,
            ix,
        )
        post_injected(event)

    def mouse_drag(self, dx: float, dy: float, button: int) -> None:
        """Inject a mouse drag movement."""
        self._buttons_down.add(button)
        self._apply_delta(dx, dy)
        point = Quartz.CGPointMake(self._cursor_x, self._cursor_y)
        event = Quartz.CGEventCreateMouseEvent(
            None, _drag_type_for_button(button), point, button
        )
        post_injected(event)

    def key_down(self, keycode: int, flags: int) -> None:
        """Inject a key press event."""
        self._keys_down.add(keycode)
        self._flags = flags
        event = Quartz.CGEventCreateKeyboardEvent(None, keycode, True)
        Quartz.CGEventSetFlags(event, flags)
        post_injected(event)

    def key_up(self, keycode: int, flags: int) -> None:
        """Inject a key release event."""
        self._keys_down.discard(keycode)
        self._flags = flags
        event = Quartz.CGEventCreateKeyboardEvent(None, keycode, False)
        Quartz.CGEventSetFlags(event, flags)
        post_injected(event)

    def flags_changed(self, keycode: int, flags: int) -> None:
        """Inject a modifier flags changed event."""
        self._flags = flags
        event = Quartz.CGEventCreateKeyboardEvent(None, keycode, True)
        Quartz.CGEventSetType(event, Quartz.kCGEventFlagsChanged)
        Quartz.CGEventSetFlags(event, flags)
        post_injected(event)

    def release_all(self) -> None:
        """Force-release any held buttons, keys, and modifiers.

        Called on disconnect/control-release so the controlled machine is
        never left with a stuck drag, a repeating key, or a phantom modifier.
        """
        for button in list(self._buttons_down):
            try:
                self.mouse_up(button)
            except Exception:
                log.exception("Failed to release button %d", button)
        for keycode in list(self._keys_down):
            try:
                event = Quartz.CGEventCreateKeyboardEvent(None, keycode, False)
                post_injected(event)
            except Exception:
                log.exception("Failed to release key %d", keycode)
        self._keys_down.clear()
        if self._flags:
            try:
                # Clear modifiers with a synthetic flags-changed event
                event = Quartz.CGEventCreateKeyboardEvent(None, 0, True)
                Quartz.CGEventSetType(event, Quartz.kCGEventFlagsChanged)
                Quartz.CGEventSetFlags(event, 0)
                post_injected(event)
            except Exception:
                log.exception("Failed to clear modifier flags")
            self._flags = 0
        self._scroll_rx = self._scroll_ry = 0.0


def hide_cursor() -> None:
    """Hide the mouse cursor."""
    Quartz.CGDisplayHideCursor(Quartz.CGMainDisplayID())


def show_cursor() -> None:
    """Show the mouse cursor."""
    Quartz.CGDisplayShowCursor(Quartz.CGMainDisplayID())


def warp_cursor(x: float, y: float) -> None:
    """Move the cursor to an absolute position."""
    Quartz.CGWarpMouseCursorPosition(Quartz.CGPointMake(x, y))


# --- Helpers ---


def _down_type_for_button(button: int) -> int:
    if button == 0:
        return Quartz.kCGEventLeftMouseDown
    if button == 1:
        return Quartz.kCGEventRightMouseDown
    return Quartz.kCGEventOtherMouseDown


def _up_type_for_button(button: int) -> int:
    if button == 0:
        return Quartz.kCGEventLeftMouseUp
    if button == 1:
        return Quartz.kCGEventRightMouseUp
    return Quartz.kCGEventOtherMouseUp


def _drag_type_for_button(button: int) -> int:
    if button == 0:
        return Quartz.kCGEventLeftMouseDragged
    if button == 1:
        return Quartz.kCGEventRightMouseDragged
    return Quartz.kCGEventOtherMouseDragged
