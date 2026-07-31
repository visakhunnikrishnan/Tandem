"""EdgeDetector dwell/cooldown behavior with controlled time."""

import unittest
from unittest import mock

from tandem.input_capture import EdgeDetector
from tandem.screen import DisplayLayout, ScreenBounds

MAIN = ScreenBounds(0, 0, 1920, 1080)
RIGHT_EXT = ScreenBounds(1920, 0, 2560, 1440)


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def advance(self, seconds):
        self.now += seconds

    def __call__(self):
        return self.now


class TestEdgeDetector(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        patcher = mock.patch(
            "tandem.input_capture.time.monotonic", side_effect=self.clock
        )
        patcher.start()
        self.addCleanup(patcher.stop)

        self.triggers = []
        self.detector = EdgeDetector(
            edge="right",
            layout=DisplayLayout(screens=[MAIN]),
            dwell_ms=50,
            cooldown_ms=500,
            on_edge_trigger=self.triggers.append,
        )

    def test_trigger_after_dwell(self):
        self.detector.update(1919.5, 540)
        self.assertEqual(self.triggers, [])  # dwell not yet satisfied
        self.clock.advance(0.06)
        self.detector.update(1919.5, 540)
        self.assertEqual(self.triggers, [0.5])

    def test_no_trigger_when_cursor_leaves_edge(self):
        self.detector.update(1919.5, 540)
        self.detector.update(900, 540)  # left the edge; dwell resets
        self.clock.advance(0.06)
        self.detector.update(1919.5, 540)
        self.assertEqual(self.triggers, [])

    def test_cooldown_blocks_rapid_retrigger(self):
        self.detector.update(1919.5, 540)
        self.clock.advance(0.06)
        self.detector.update(1919.5, 540)
        self.assertEqual(len(self.triggers), 1)

        self.clock.advance(0.1)  # within cooldown
        self.detector.update(1919.5, 540)
        self.clock.advance(0.06)
        self.detector.update(1919.5, 540)
        self.assertEqual(len(self.triggers), 1)

        self.clock.advance(0.5)  # cooldown expired
        self.detector.update(1919.5, 540)
        self.clock.advance(0.06)
        self.detector.update(1919.5, 540)
        self.assertEqual(len(self.triggers), 2)

    def test_event_gap_resets_dwell(self):
        # A cursor parked at the edge produces no events; the first event
        # after a long silence must NOT satisfy the dwell on its own
        # (regression: phantom switch from a nudge after idle time).
        self.detector.update(1919.5, 540)
        self.clock.advance(300.0)  # idle at the edge
        self.detector.update(1919.5, 540)
        self.assertEqual(self.triggers, [])
        # Continuous pushing from here on triggers normally
        self.clock.advance(0.06)
        self.detector.update(1919.5, 540)
        self.assertEqual(len(self.triggers), 1)

    def test_reset_discards_accumulated_dwell(self):
        # Simulates control changing hands mid-dwell (mode leaves LOCAL)
        self.detector.update(1919.5, 540)
        self.clock.advance(0.06)
        self.detector.reset()
        self.detector.update(1919.5, 540)
        self.assertEqual(self.triggers, [])
        self.clock.advance(0.06)
        self.detector.update(1919.5, 540)
        self.assertEqual(len(self.triggers), 1)

    def test_disabled_never_triggers(self):
        self.detector.enabled = False
        self.detector.update(1919.5, 540)
        self.clock.advance(1.0)
        self.detector.update(1919.5, 540)
        self.assertEqual(self.triggers, [])

    def test_y_pct_relative_to_union(self):
        detector = EdgeDetector(
            edge="right",
            layout=DisplayLayout(screens=[MAIN, RIGHT_EXT]),
            dwell_ms=50,
            cooldown_ms=0,
            on_edge_trigger=self.triggers.append,
        )
        detector.update(4479.5, 720)  # outer right edge, halfway down 1440 union
        self.clock.advance(0.06)
        detector.update(4479.5, 720)
        self.assertEqual(self.triggers, [0.5])

    def test_monitor_seam_never_triggers(self):
        detector = EdgeDetector(
            edge="right",
            layout=DisplayLayout(screens=[MAIN, RIGHT_EXT]),
            dwell_ms=50,
            cooldown_ms=0,
            on_edge_trigger=self.triggers.append,
        )
        detector.update(1919.5, 540)  # seam between the two monitors
        self.clock.advance(1.0)
        detector.update(1919.5, 540)
        self.assertEqual(self.triggers, [])


if __name__ == "__main__":
    unittest.main()
