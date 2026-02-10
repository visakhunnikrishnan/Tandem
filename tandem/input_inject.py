"""Input injection: create and post CGEvents for mouse and keyboard."""

import logging

import Quartz

from tandem.screen import ScreenBounds

log = logging.getLogger(__name__)


class InputInjector:
    """Injects mouse and keyboard events by creating and posting CGEvents.

    Maintains a virtual cursor position since we receive relative deltas.
    """

    def __init__(self, screen_bounds: ScreenBounds) -> None:
        self._bounds = screen_bounds
        # Start cursor at screen center
        self._cursor_x = screen_bounds.center_x
        self._cursor_y = screen_bounds.center_y
        self._buttons_down: set[int] = set()

    @property
    def cursor_x(self) -> float:
        return self._cursor_x

    @property
    def cursor_y(self) -> float:
        return self._cursor_y

    def set_cursor_position(self, x: float, y: float) -> None:
        """Set the virtual cursor to an absolute position."""
        self._cursor_x = self._clamp_x(x)
        self._cursor_y = self._clamp_y(y)

    def set_cursor_from_entry(self, edge: str, y_pct: float) -> None:
        """Position cursor at the entry edge at the given Y percentage."""
        margin = 5.0
        if edge == "left":
            self._cursor_x = self._bounds.left + margin
        else:
            self._cursor_x = self._bounds.right - margin
        self._cursor_y = self._bounds.top + y_pct * self._bounds.height
        self._cursor_y = self._clamp_y(self._cursor_y)

        # Warp the actual cursor to this position
        point = Quartz.CGPointMake(self._cursor_x, self._cursor_y)
        Quartz.CGWarpMouseCursorPosition(point)
        log.debug(
            "Cursor positioned at entry: edge=%s y_pct=%.2f -> (%.0f, %.0f)",
            edge,
            y_pct,
            self._cursor_x,
            self._cursor_y,
        )

    def move_mouse(self, dx: float, dy: float) -> None:
        """Apply a relative mouse movement delta."""
        self._cursor_x = self._clamp_x(self._cursor_x + dx)
        self._cursor_y = self._clamp_y(self._cursor_y + dy)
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

        Quartz.CGEventPost(Quartz.kCGHIDEventTap, event)

    def mouse_down(self, button: int, click_count: int = 1) -> None:
        """Inject a mouse button press."""
        self._buttons_down.add(button)
        point = Quartz.CGPointMake(self._cursor_x, self._cursor_y)
        event_type = _down_type_for_button(button)
        event = Quartz.CGEventCreateMouseEvent(None, event_type, point, button)
        Quartz.CGEventSetIntegerValueField(
            event, Quartz.kCGMouseEventClickState, click_count
        )
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, event)

    def mouse_up(self, button: int, click_count: int = 1) -> None:
        """Inject a mouse button release."""
        self._buttons_down.discard(button)
        point = Quartz.CGPointMake(self._cursor_x, self._cursor_y)
        event_type = _up_type_for_button(button)
        event = Quartz.CGEventCreateMouseEvent(None, event_type, point, button)
        Quartz.CGEventSetIntegerValueField(
            event, Quartz.kCGMouseEventClickState, click_count
        )
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, event)

    def mouse_scroll(self, dx: float, dy: float) -> None:
        """Inject a scroll wheel event."""
        # CGEventCreateScrollWheelEvent takes integer units
        event = Quartz.CGEventCreateScrollWheelEvent(
            None,
            Quartz.kCGScrollEventUnitPixel,
            2,  # wheel count
            int(dy),
            int(dx),
        )
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, event)

    def mouse_drag(self, dx: float, dy: float, button: int) -> None:
        """Inject a mouse drag movement."""
        self._buttons_down.add(button)
        self._cursor_x = self._clamp_x(self._cursor_x + dx)
        self._cursor_y = self._clamp_y(self._cursor_y + dy)
        point = Quartz.CGPointMake(self._cursor_x, self._cursor_y)
        event_type = _drag_type_for_button(button)
        event = Quartz.CGEventCreateMouseEvent(None, event_type, point, button)
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, event)

    def key_down(self, keycode: int, flags: int) -> None:
        """Inject a key press event."""
        event = Quartz.CGEventCreateKeyboardEvent(None, keycode, True)
        Quartz.CGEventSetFlags(event, flags)
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, event)

    def key_up(self, keycode: int, flags: int) -> None:
        """Inject a key release event."""
        event = Quartz.CGEventCreateKeyboardEvent(None, keycode, False)
        Quartz.CGEventSetFlags(event, flags)
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, event)

    def flags_changed(self, keycode: int, flags: int) -> None:
        """Inject a modifier flags changed event."""
        event = Quartz.CGEventCreateKeyboardEvent(None, keycode, True)
        event.setType_(Quartz.kCGEventFlagsChanged)
        Quartz.CGEventSetFlags(event, flags)
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, event)

    def _clamp_x(self, x: float) -> float:
        return max(self._bounds.left, min(self._bounds.right - 1, x))

    def _clamp_y(self, y: float) -> float:
        return max(self._bounds.top, min(self._bounds.bottom - 1, y))


def hide_cursor() -> None:
    """Hide the mouse cursor."""
    Quartz.CGDisplayHideCursor(Quartz.kCGDirectMainDisplay)


def show_cursor() -> None:
    """Show the mouse cursor."""
    Quartz.CGDisplayShowCursor(Quartz.kCGDirectMainDisplay)


def warp_cursor(x: float, y: float) -> None:
    """Move the cursor to an absolute position."""
    point = Quartz.CGPointMake(x, y)
    Quartz.CGWarpMouseCursorPosition(point)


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
