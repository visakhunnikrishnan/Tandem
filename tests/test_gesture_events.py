"""Verify the raw-CGEvent path used for trackpad gesture forwarding.

Creating and mutating CGEvents needs no special permission (only posting
does), so this runs on any macOS session.
"""

import unittest

try:
    import Quartz
except ImportError:  # pragma: no cover - non-macOS CI
    Quartz = None

from tandem.protocol import GestureEventMessage, MessageType, deserialize


@unittest.skipIf(Quartz is None, "Quartz not available")
class TestGestureEventSerialization(unittest.TestCase):
    def test_cgevent_roundtrip_through_protocol(self):
        # Serialize a CGEvent the same way _forward_event does...
        event = Quartz.CGEventCreateKeyboardEvent(None, 55, True)
        cf_data = Quartz.CGEventCreateData(None, event)
        self.assertIsNotNone(cf_data)
        raw = bytes(cf_data)

        # ...through the wire format...
        msg = GestureEventMessage(event_data=raw)
        wire = msg.to_bytes()
        out = deserialize(MessageType.GESTURE_EVENT, 1, wire[9:])
        self.assertEqual(out.event_data, raw)

        # ...and reconstruct + relocate it the same way _handle_gesture does.
        cf2 = Quartz.CFDataCreate(None, out.event_data, len(out.event_data))
        event2 = Quartz.CGEventCreateFromData(None, cf2)
        self.assertIsNotNone(event2)
        self.assertEqual(
            Quartz.CGEventGetType(event2), Quartz.CGEventGetType(event)
        )
        Quartz.CGEventSetLocation(event2, Quartz.CGPointMake(123.0, 456.0))
        loc = Quartz.CGEventGetLocation(event2)
        self.assertEqual((loc.x, loc.y), (123.0, 456.0))


if __name__ == "__main__":
    unittest.main()
