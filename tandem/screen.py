"""Display layout queries via CoreGraphics.

All coordinates are in CoreGraphics global display space: origin at the
top-left corner of the main display, x increasing right, y increasing down.
This matches CGEventGetLocation and CGWarpMouseCursorPosition, so cursor
positions and screen bounds can be compared directly.

(NSScreen.frame uses flipped Cocoa coordinates and must NOT be mixed with
CGEvent locations on multi-display setups.)
"""

import contextlib
import logging
import threading
import time
from dataclasses import dataclass

import Quartz

log = logging.getLogger(__name__)

_MAX_DISPLAYS = 16
_ADJACENCY_TOLERANCE = 2.0  # px slack when testing if two displays touch


@dataclass(frozen=True)
class ScreenBounds:
    """A display rectangle in CG global coordinates."""

    x: float
    y: float
    width: float
    height: float

    @property
    def left(self) -> float:
        return self.x

    @property
    def right(self) -> float:
        return self.x + self.width

    @property
    def top(self) -> float:
        return self.y

    @property
    def bottom(self) -> float:
        return self.y + self.height

    @property
    def center_x(self) -> float:
        return self.x + self.width / 2

    @property
    def center_y(self) -> float:
        return self.y + self.height / 2

    def contains(self, x: float, y: float) -> bool:
        return self.left <= x < self.right and self.top <= y < self.bottom

    def clamp(self, x: float, y: float) -> tuple[float, float]:
        """Clamp a point into this rectangle."""
        cx = max(self.left, min(self.right - 1, x))
        cy = max(self.top, min(self.bottom - 1, y))
        return cx, cy

    def distance_sq(self, x: float, y: float) -> float:
        """Squared distance from a point to this rectangle (0 if inside)."""
        cx, cy = self.clamp(x, y)
        dx, dy = x - cx, y - cy
        return dx * dx + dy * dy


def _query_displays() -> list[ScreenBounds]:
    """Query all active displays from CoreGraphics."""
    err, display_ids, count = Quartz.CGGetActiveDisplayList(_MAX_DISPLAYS, None, None)
    if err != 0 or count == 0:
        log.warning("CGGetActiveDisplayList failed (err=%d), assuming one display", err)
        rect = Quartz.CGDisplayBounds(Quartz.CGMainDisplayID())
        return [
            ScreenBounds(
                rect.origin.x, rect.origin.y, rect.size.width, rect.size.height
            )
        ]
    screens = []
    for did in display_ids[:count]:
        rect = Quartz.CGDisplayBounds(did)
        screens.append(
            ScreenBounds(
                rect.origin.x, rect.origin.y, rect.size.width, rect.size.height
            )
        )
    return screens


def _union_of(screens: list[ScreenBounds]) -> ScreenBounds:
    left = min(s.left for s in screens)
    top = min(s.top for s in screens)
    right = max(s.right for s in screens)
    bottom = max(s.bottom for s in screens)
    return ScreenBounds(left, top, right - left, bottom - top)


class DisplayLayout:
    """Tracks all connected displays and answers geometry queries.

    Thread-safe; refreshed automatically when the display configuration
    changes (monitor plugged/unplugged, resolution change, rearrangement).
    """

    def __init__(self, screens: list[ScreenBounds] | None = None) -> None:
        self._lock = threading.Lock()
        self._reconfig_cb = None
        self._poll_thread: threading.Thread | None = None
        self._watching = False
        if screens is not None:
            # Injected layout (used by tests)
            self._screens = list(screens)
            self._union = _union_of(self._screens)
        else:
            self._screens = _query_displays()
            self._union = _union_of(self._screens)
        log.info(
            "Display layout: %d display(s), union=%s", len(self._screens), self._union
        )

    @property
    def screens(self) -> list[ScreenBounds]:
        with self._lock:
            return list(self._screens)

    @property
    def union(self) -> ScreenBounds:
        with self._lock:
            return self._union

    def refresh(self) -> None:
        """Re-query the display configuration."""
        screens = _query_displays()
        with self._lock:
            self._screens = screens
            self._union = _union_of(screens)
        log.info(
            "Display layout refreshed: %d display(s), union=%s",
            len(screens),
            self._union,
        )

    # --- Change watching ---

    def start_watching(self) -> None:
        """Watch for display configuration changes.

        Uses the CG reconfiguration callback (delivered on the main run loop);
        falls back to slow polling if registration fails.
        """
        if self._watching:
            return
        self._watching = True

        def _on_reconfig(display, flags, user_info):
            # Only act when the change is finished, not on begin notifications
            if not (flags & Quartz.kCGDisplayBeginConfigurationFlag):
                self.refresh()

        try:
            err = Quartz.CGDisplayRegisterReconfigurationCallback(_on_reconfig, None)
            if err == 0:
                self._reconfig_cb = _on_reconfig  # keep a reference alive
                log.debug("Display reconfiguration callback registered")
                return
            log.warning("Reconfig callback registration failed (err=%d)", err)
        except Exception:
            log.exception("Reconfig callback registration raised")

        # Fallback: poll every few seconds (cheap: one CG call)
        def _poll():
            while self._watching:
                time.sleep(5.0)
                if not self._watching:
                    return
                try:
                    self.refresh()
                except Exception:
                    log.exception("Display poll refresh failed")

        self._poll_thread = threading.Thread(
            target=_poll, name="tandem-display-poll", daemon=True
        )
        self._poll_thread.start()

    def stop_watching(self) -> None:
        self._watching = False
        if self._reconfig_cb is not None:
            with contextlib.suppress(Exception):
                Quartz.CGDisplayRemoveReconfigurationCallback(self._reconfig_cb, None)
            self._reconfig_cb = None

    # --- Geometry queries ---

    def screen_at(self, x: float, y: float) -> ScreenBounds | None:
        """The display containing the point, or None."""
        with self._lock:
            for s in self._screens:
                if s.contains(x, y):
                    return s
        return None

    def nearest_screen(self, x: float, y: float) -> ScreenBounds:
        """The display containing the point, or the closest one to it."""
        with self._lock:
            return min(self._screens, key=lambda s: s.distance_sq(x, y))

    def clamp(self, x: float, y: float) -> tuple[float, float]:
        """Clamp a point onto the nearest display.

        Unlike clamping to the union rectangle, this never leaves the cursor
        in a "dead zone" of an L-shaped multi-monitor arrangement.
        """
        screen = self.screen_at(x, y)
        if screen is not None:
            return x, y
        return self.nearest_screen(x, y).clamp(x, y)

    def at_outer_edge(self, x: float, y: float, edge: str, margin: float = 1.0) -> bool:
        """True if (x, y) sits on the given edge of the overall arrangement.

        The point must be at the edge of the display it is on, AND no other
        display may sit adjacent on that side (otherwise the cursor is just
        crossing between two monitors and should not trigger a switch).
        """
        screen = self.screen_at(x, y) or self.nearest_screen(x, y)
        if edge == "right":
            if x < screen.right - margin:
                return False
            boundary = screen.right
        else:  # left
            if x > screen.left + margin:
                return False
            boundary = screen.left

        with self._lock:
            for s in self._screens:
                if s is screen or s == screen:
                    continue
                overlaps_y = (
                    s.top - _ADJACENCY_TOLERANCE <= y < s.bottom + _ADJACENCY_TOLERANCE
                )
                if not overlaps_y:
                    continue
                if edge == "right":
                    touches = abs(s.left - boundary) <= _ADJACENCY_TOLERANCE
                else:
                    touches = abs(s.right - boundary) <= _ADJACENCY_TOLERANCE
                if touches:
                    return False  # A neighbor continues past this edge
        return True

    def edge_entry_point(
        self, edge: str, y_pct: float, margin: float = 5.0
    ) -> tuple[float, float]:
        """Where the cursor should appear when entering from `edge`.

        y_pct is a fraction of the *sender's* union height; we map it onto our
        union height, then snap onto the display actually present at that edge.
        """
        union = self.union
        y = union.top + y_pct * union.height

        # Candidate displays that reach the outer edge of the arrangement
        with self._lock:
            if edge == "left":
                extreme = min(s.left for s in self._screens)
                candidates = [
                    s
                    for s in self._screens
                    if abs(s.left - extreme) <= _ADJACENCY_TOLERANCE
                ]
            else:
                extreme = max(s.right for s in self._screens)
                candidates = [
                    s
                    for s in self._screens
                    if abs(s.right - extreme) <= _ADJACENCY_TOLERANCE
                ]

        # Prefer the candidate whose vertical span contains y; else the nearest
        screen = min(
            candidates,
            key=lambda s: 0 if s.top <= y < s.bottom else s.distance_sq(extreme, y),
        )
        x = screen.left + margin if edge == "left" else screen.right - margin
        _, y = screen.clamp(x, y)
        return x, y

    def park_position(self, edge: str, margin: float = 20.0) -> tuple[float, float]:
        """A safe position near the given outer edge to park the cursor."""
        x, y = self.edge_entry_point(edge, 0.5, margin=margin)
        return x, y
