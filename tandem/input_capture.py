"""Input capture via CGEventTap and edge detection."""

import logging
import time
from typing import Callable

import Quartz

from tandem.screen import ScreenBounds

log = logging.getLogger(__name__)

# CGEvent types we care about
_TAP_EVENTS = (
    Quartz.kCGEventMouseMoved,
    Quartz.kCGEventLeftMouseDown,
    Quartz.kCGEventLeftMouseUp,
    Quartz.kCGEventRightMouseDown,
    Quartz.kCGEventRightMouseUp,
    Quartz.kCGEventOtherMouseDown,
    Quartz.kCGEventOtherMouseUp,
    Quartz.kCGEventLeftMouseDragged,
    Quartz.kCGEventRightMouseDragged,
    Quartz.kCGEventOtherMouseDragged,
    Quartz.kCGEventScrollWheel,
    Quartz.kCGEventKeyDown,
    Quartz.kCGEventKeyUp,
    Quartz.kCGEventFlagsChanged,
)

# Trackpad gesture event types (semi-private, correspond to NSEvent types)
_GESTURE_EVENT_TYPES = (
    29,  # NSEventTypeGesture (generic trackpad gesture)
    30,  # NSEventTypeMagnify (pinch to zoom)
    31,  # NSEventTypeSwipe (three/four-finger swipe)
    18,  # NSEventTypeRotate (two-finger rotate)
    19,  # NSEventTypeBeginGesture
    20,  # NSEventTypeEndGesture
    32,  # NSEventTypeSmartMagnify (double-tap zoom)
    34,  # NSEventTypePressure (force touch)
)


class EdgeDetector:
    """Detects when the cursor dwells at a screen edge.

    Triggers a callback after the cursor stays at the edge for `dwell_ms`
    milliseconds. Has a cooldown to prevent rapid toggling.
    """

    def __init__(
        self,
        edge: str,
        screen_bounds: ScreenBounds,
        dwell_ms: int = 50,
        cooldown_ms: int = 500,
        on_edge_trigger: Callable[[float], None] | None = None,
    ) -> None:
        """
        Args:
            edge: "left" or "right" - which edge triggers the switch.
            screen_bounds: The screen rectangle to detect edges on.
            dwell_ms: How long cursor must stay at edge before triggering.
            cooldown_ms: Minimum time between triggers.
            on_edge_trigger: Callback(cursor_y_pct) when edge is triggered.
        """
        self.edge = edge
        self.screen_bounds = screen_bounds
        self.dwell_ms = dwell_ms
        self.cooldown_ms = cooldown_ms
        self.on_edge_trigger = on_edge_trigger

        self._at_edge_since: float | None = None
        self._last_trigger_time: float = 0.0
        self.enabled = True

    def update(self, x: float, y: float) -> None:
        """Called on every mouse move with the current cursor position."""
        if not self.enabled:
            self._at_edge_since = None
            return

        at_edge = self._is_at_edge(x)
        now = time.monotonic()

        if at_edge:
            if self._at_edge_since is None:
                self._at_edge_since = now
            elif (now - self._at_edge_since) * 1000 >= self.dwell_ms:
                # Check cooldown
                if (now - self._last_trigger_time) * 1000 >= self.cooldown_ms:
                    self._last_trigger_time = now
                    self._at_edge_since = None
                    # Compute cursor Y as percentage of screen height
                    y_pct = (y - self.screen_bounds.top) / self.screen_bounds.height
                    y_pct = max(0.0, min(1.0, y_pct))
                    log.info("Edge triggered at y_pct=%.2f", y_pct)
                    if self.on_edge_trigger:
                        self.on_edge_trigger(y_pct)
        else:
            self._at_edge_since = None

    def _is_at_edge(self, x: float) -> bool:
        """Check if x coordinate is at the configured edge."""
        margin = 1.0  # pixels
        if self.edge == "right":
            return x >= self.screen_bounds.right - margin
        else:  # left
            return x <= self.screen_bounds.left + margin


class InputCapture:
    """Captures input events via CGEventTap.

    Must be created and run on the main thread (requires CFRunLoop).
    """

    def __init__(
        self,
        on_event: Callable[[int, "Quartz.CGEventRef"], bool] | None = None,
    ) -> None:
        """
        Args:
            on_event: Callback(event_type, event) -> should_suppress.
                     Return True to suppress the event (swallow it).
                     Return False to let it pass through normally.
        """
        self._on_event = on_event
        self._tap = None
        self._run_loop_source = None
        self._suppressing = False

    @property
    def suppressing(self) -> bool:
        """Whether events are currently being suppressed (forwarded to peer)."""
        return self._suppressing

    @suppressing.setter
    def suppressing(self, value: bool) -> None:
        self._suppressing = value

    def create_tap(self) -> bool:
        """Create the CGEventTap. Must be called from the main thread.

        Returns True if successful.
        """
        # Build event mask from all event types we care about
        mask = 0
        for etype in _TAP_EVENTS:
            mask |= 1 << etype
        for etype in _GESTURE_EVENT_TYPES:
            mask |= 1 << etype

        self._tap = Quartz.CGEventTapCreate(
            Quartz.kCGSessionEventTap,
            Quartz.kCGHeadInsertEventTap,
            Quartz.kCGEventTapOptionDefault,  # active tap (can suppress events)
            mask,
            self._tap_callback,
            None,
        )

        if self._tap is None:
            log.error(
                "Failed to create CGEventTap. "
                "Ensure Accessibility permissions are granted."
            )
            return False

        self._run_loop_source = Quartz.CFMachPortCreateRunLoopSource(
            None, self._tap, 0
        )
        Quartz.CFRunLoopAddSource(
            Quartz.CFRunLoopGetCurrent(),
            self._run_loop_source,
            Quartz.kCFRunLoopCommonModes,
        )
        Quartz.CGEventTapEnable(self._tap, True)
        log.info("CGEventTap created and enabled")
        return True

    def destroy(self) -> None:
        """Remove the event tap."""
        if self._tap:
            Quartz.CGEventTapEnable(self._tap, False)
            if self._run_loop_source:
                Quartz.CFRunLoopRemoveSource(
                    Quartz.CFRunLoopGetCurrent(),
                    self._run_loop_source,
                    Quartz.kCFRunLoopCommonModes,
                )
            self._tap = None
            self._run_loop_source = None
            log.info("CGEventTap destroyed")

    def _tap_callback(self, proxy, event_type, event, refcon):
        """CGEventTap callback. Called for every captured event."""
        # Re-enable tap if it was disabled by the system (happens under high load)
        if event_type == Quartz.kCGEventTapDisabledByTimeout:
            log.warning("Event tap disabled by timeout, re-enabling")
            if self._tap:
                Quartz.CGEventTapEnable(self._tap, True)
            return event

        if event_type == Quartz.kCGEventTapDisabledByUserInput:
            log.warning("Event tap disabled by user input, re-enabling")
            if self._tap:
                Quartz.CGEventTapEnable(self._tap, True)
            return event

        if self._on_event:
            try:
                should_suppress = self._on_event(event_type, event)
                if should_suppress:
                    return None  # Suppress the event
            except Exception:
                log.exception("Error in event callback")

        return event
