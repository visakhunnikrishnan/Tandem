"""Screen bounds queries via NSScreen."""

import logging
from dataclasses import dataclass

from AppKit import NSScreen

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class ScreenBounds:
    """Screen rectangle in macOS global coordinates."""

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


def get_main_screen_bounds() -> ScreenBounds:
    """Return the bounds of the main display."""
    screen = NSScreen.mainScreen()
    frame = screen.frame()
    bounds = ScreenBounds(
        x=frame.origin.x,
        y=frame.origin.y,
        width=frame.size.width,
        height=frame.size.height,
    )
    log.debug("Main screen bounds: %s", bounds)
    return bounds


def get_all_screen_bounds() -> list[ScreenBounds]:
    """Return bounds for all connected displays."""
    screens = NSScreen.screens()
    result = []
    for s in screens:
        frame = s.frame()
        result.append(
            ScreenBounds(
                x=frame.origin.x,
                y=frame.origin.y,
                width=frame.size.width,
                height=frame.size.height,
            )
        )
    return result
