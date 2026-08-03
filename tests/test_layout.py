"""DisplayLayout geometry tests using injected (fake) screen arrangements."""

import unittest

from tandem.screen import DisplayLayout, ScreenBounds

MAIN = ScreenBounds(0, 0, 1920, 1080)
RIGHT_EXT = ScreenBounds(1920, 0, 2560, 1440)  # external to the right
ABOVE = ScreenBounds(200, -1200, 1920, 1200)  # external above (CG y grows down)


class TestSingleDisplay(unittest.TestCase):
    def setUp(self):
        self.layout = DisplayLayout(screens=[MAIN])

    def test_outer_edges(self):
        self.assertTrue(self.layout.at_outer_edge(1919.5, 500, "right"))
        self.assertTrue(self.layout.at_outer_edge(0.5, 500, "left"))
        self.assertFalse(self.layout.at_outer_edge(960, 500, "right"))

    def test_clamp_inside(self):
        self.assertEqual(self.layout.clamp(100, 100), (100, 100))

    def test_clamp_outside(self):
        x, y = self.layout.clamp(5000, -50)
        self.assertLessEqual(x, MAIN.right - 1)
        self.assertGreaterEqual(y, MAIN.top)

    def test_entry_point(self):
        x, y = self.layout.edge_entry_point("left", 0.5)
        self.assertAlmostEqual(x, 5.0)
        self.assertAlmostEqual(y, 540.0)


class TestSideBySide(unittest.TestCase):
    """Main display with a larger external to its right."""

    def setUp(self):
        self.layout = DisplayLayout(screens=[MAIN, RIGHT_EXT])

    def test_seam_is_not_an_edge(self):
        # Cursor at the boundary between the two monitors must NOT trigger
        self.assertFalse(self.layout.at_outer_edge(1919.5, 500, "right"))

    def test_true_outer_right_edge(self):
        self.assertTrue(self.layout.at_outer_edge(4479.5, 700, "right"))

    def test_seam_beyond_smaller_screen_height(self):
        # The external is taller (1440); at y=1300 only the external exists,
        # so its left edge at x=1920 IS an outer edge there.
        self.assertTrue(self.layout.at_outer_edge(1920.5, 1300, "left"))

    def test_union(self):
        u = self.layout.union
        self.assertEqual(u.left, 0)
        self.assertEqual(u.right, 4480)
        self.assertEqual(u.height, 1440)

    def test_entry_snaps_to_edge_screen(self):
        # Entering from the right must land on the external display
        x, y = self.layout.edge_entry_point("right", 0.9)
        self.assertGreater(x, RIGHT_EXT.left)
        self.assertTrue(RIGHT_EXT.contains(x, y))

    def test_clamp_never_lands_in_dead_zone(self):
        # Below the main display (only the external reaches y=1200+)
        x, y = self.layout.clamp(500, 1300)
        self.assertIsNotNone(self.layout.screen_at(x, y))


class TestStacked(unittest.TestCase):
    """External display above the main one — left/right edges everywhere."""

    def setUp(self):
        self.layout = DisplayLayout(screens=[MAIN, ABOVE])

    def test_right_edge_of_each_screen_is_outer(self):
        self.assertTrue(self.layout.at_outer_edge(1919.5, 500, "right"))
        self.assertTrue(self.layout.at_outer_edge(2119.5, -600, "right"))

    def test_union_spans_both(self):
        u = self.layout.union
        self.assertEqual(u.top, -1200)
        self.assertEqual(u.bottom, 1080)


if __name__ == "__main__":
    unittest.main()
