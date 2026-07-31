"""InputInjector state tracking with event posting stubbed out."""

import unittest
from unittest import mock

import Quartz

from tandem.input_inject import InputInjector, is_injected
from tandem.screen import DisplayLayout, ScreenBounds

MAIN = ScreenBounds(0, 0, 1920, 1080)
RIGHT_EXT = ScreenBounds(1920, 0, 2560, 1440)


class TestInputInjector(unittest.TestCase):
    def setUp(self):
        # Never post synthetic events at the real session during tests
        patcher = mock.patch.object(Quartz, "CGEventPost")
        self.post = patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch.object(Quartz, "CGWarpMouseCursorPosition")
        patcher.start()
        self.addCleanup(patcher.stop)

        self.injector = InputInjector(DisplayLayout(screens=[MAIN, RIGHT_EXT]))

    def test_cursor_clamped_to_displays(self):
        self.injector.move_mouse(-10_000, 0)
        self.assertEqual(self.injector.cursor_x, MAIN.left)

        self.injector.move_mouse(10_000, 0)
        self.assertEqual(self.injector.cursor_x, RIGHT_EXT.right - 1)

    def test_cursor_never_lands_in_dead_zone(self):
        # Below the main display only the taller external exists; a diagonal
        # move into that region must resolve onto a real display.
        self.injector.move_mouse(-1000, 10_000)
        layout = DisplayLayout(screens=[MAIN, RIGHT_EXT])
        self.assertIsNotNone(
            layout.screen_at(self.injector.cursor_x, self.injector.cursor_y)
        )

    def test_entry_positions_on_edge_screen(self):
        self.injector.set_cursor_from_entry("right", 0.5)
        self.assertGreater(self.injector.cursor_x, RIGHT_EXT.left)

    def test_scroll_accumulates_fractional_deltas(self):
        # Four 0.3px scrolls: nothing posted until the integer part appears
        self.injector.mouse_scroll(0.0, 0.3)
        self.injector.mouse_scroll(0.0, 0.3)
        self.injector.mouse_scroll(0.0, 0.3)
        self.assertEqual(self.post.call_count, 0)
        self.injector.mouse_scroll(0.0, 0.3)
        self.assertEqual(self.post.call_count, 1)

    def test_drag_state_tracked(self):
        self.injector.mouse_down(0)
        self.assertEqual(self.injector._buttons_down, {0})
        self.injector.mouse_up(0)
        self.assertEqual(self.injector._buttons_down, set())

    def test_release_all_clears_held_input(self):
        self.injector.mouse_down(0)
        self.injector.mouse_down(1)
        self.injector.key_down(55, flags=0x100000)
        self.injector.release_all()
        self.assertEqual(self.injector._buttons_down, set())
        self.assertEqual(self.injector._keys_down, set())
        self.assertEqual(self.injector._flags, 0)
        # 3 downs + 2 button-ups + 1 key-up + 1 flags-clear posted
        self.assertEqual(self.post.call_count, 7)

    def test_release_all_idempotent_when_nothing_held(self):
        self.injector.release_all()
        self.assertEqual(self.post.call_count, 0)

    def test_all_posted_events_tagged_as_injected(self):
        # Everything the injector posts must carry the injected tag, or the
        # local event tap would mistake the echo for real user input
        # (regression: trailing edge-moves armed a phantom switch-back).
        self.injector.move_mouse(5, 5)
        self.injector.mouse_down(0)
        self.injector.mouse_up(0)
        self.injector.mouse_drag(1, 1, button=0)
        self.injector.mouse_scroll(0, 3)
        self.injector.key_down(0, flags=0)
        self.injector.key_up(0, flags=0)
        self.injector.flags_changed(56, flags=0x20000)
        self.assertGreater(self.post.call_count, 0)
        for call in self.post.call_args_list:
            _, event = call.args
            self.assertTrue(is_injected(event))


if __name__ == "__main__":
    unittest.main()
