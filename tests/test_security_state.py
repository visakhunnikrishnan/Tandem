"""Tests for pairing/key derivation and the control-mode state machine."""

import tempfile
import unittest
from pathlib import Path

import tandem.security as security
from tandem.security import (
    compute_hmac,
    derive_key,
    generate_nonce,
    generate_pairing_code,
    verify_hmac,
)
from tandem.state import ControlMode, StateMachine


class TestCrypto(unittest.TestCase):
    def test_pairing_code_format(self):
        code = generate_pairing_code()
        self.assertEqual(len(code), 6)
        self.assertTrue(code.isdigit())

    def test_derive_key_deterministic_with_salt(self):
        key1, salt = derive_key("123456")
        key2, _ = derive_key("123456", salt=salt)
        self.assertEqual(key1, key2)

    def test_derive_key_differs_by_code(self):
        _, salt = derive_key("123456")
        key_a, _ = derive_key("123456", salt=salt)
        key_b, _ = derive_key("654321", salt=salt)
        self.assertNotEqual(key_a, key_b)

    def test_hmac_verify(self):
        key, _ = derive_key("000000")
        nonce = generate_nonce()
        digest = compute_hmac(key, nonce)
        self.assertTrue(verify_hmac(key, nonce, digest))
        self.assertFalse(verify_hmac(key, nonce, b"\x00" * 32))


class TestPairingStorage(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._old_dir = security.CONFIG_DIR
        self._old_file = security.PAIRING_FILE
        security.CONFIG_DIR = Path(self._tmp.name)
        security.PAIRING_FILE = Path(self._tmp.name) / "pairing.json"

    def tearDown(self):
        security.CONFIG_DIR = self._old_dir
        security.PAIRING_FILE = self._old_file
        self._tmp.cleanup()

    def test_save_load_delete(self):
        security.save_pairing("peer-a", b"k" * 32, b"s" * 16)
        self.assertEqual(security.load_pairing("peer-a"), (b"k" * 32, b"s" * 16))
        self.assertEqual(security.list_pairings(), ["peer-a"])
        self.assertTrue(security.delete_pairing("peer-a"))
        self.assertIsNone(security.load_pairing("peer-a"))
        self.assertFalse(security.delete_pairing("peer-a"))

    def test_corrupted_file(self):
        security.PAIRING_FILE.write_text("{not json")
        self.assertIsNone(security.load_pairing("peer-a"))
        self.assertEqual(security.list_pairings(), [])

    def test_corrupted_entry(self):
        security.PAIRING_FILE.write_text('{"peer-a": {"key": "zz", "salt": "zz"}}')
        self.assertIsNone(security.load_pairing("peer-a"))


class TestStateMachine(unittest.TestCase):
    def test_valid_flow(self):
        sm = StateMachine()
        self.assertTrue(sm.transition(ControlMode.LOCAL))
        self.assertTrue(sm.transition(ControlMode.CONTROLLING))
        self.assertTrue(sm.transition(ControlMode.LOCAL))
        self.assertTrue(sm.transition(ControlMode.CONTROLLED))
        self.assertTrue(sm.transition(ControlMode.LOCAL))
        self.assertTrue(sm.transition(ControlMode.DISCONNECTED))

    def test_invalid_transition_rejected(self):
        sm = StateMachine()
        self.assertFalse(sm.transition(ControlMode.CONTROLLING))
        self.assertEqual(sm.mode, ControlMode.DISCONNECTED)

    def test_controlled_to_controlling_rejected(self):
        sm = StateMachine()
        sm.transition(ControlMode.LOCAL)
        sm.transition(ControlMode.CONTROLLED)
        # A CONTROL_GRANT arriving while already CONTROLLED (glare) must fail
        self.assertFalse(sm.transition(ControlMode.CONTROLLING))

    def test_relay_flow(self):
        # Chain walk-through: controlled -> relaying -> controlled -> local
        sm = StateMachine()
        sm.transition(ControlMode.LOCAL)
        sm.transition(ControlMode.CONTROLLED)
        self.assertTrue(sm.transition(ControlMode.RELAYING))
        self.assertTrue(sm.transition(ControlMode.CONTROLLED))
        self.assertTrue(sm.transition(ControlMode.LOCAL))

    def test_relay_session_teardown(self):
        # The controller vanished while the cursor was downstream
        sm = StateMachine()
        sm.transition(ControlMode.LOCAL)
        sm.transition(ControlMode.CONTROLLED)
        sm.transition(ControlMode.RELAYING)
        self.assertTrue(sm.transition(ControlMode.LOCAL))

    def test_relaying_never_starts_from_local(self):
        # Only a controlled machine can become a relay
        sm = StateMachine()
        sm.transition(ControlMode.LOCAL)
        self.assertFalse(sm.transition(ControlMode.RELAYING))

    def test_listener_called(self):
        sm = StateMachine()
        calls = []
        sm.on_transition(lambda old, new: calls.append((old, new)))
        sm.transition(ControlMode.LOCAL)
        self.assertEqual(calls, [(ControlMode.DISCONNECTED, ControlMode.LOCAL)])


if __name__ == "__main__":
    unittest.main()
