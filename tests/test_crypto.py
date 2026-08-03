"""Tests for session key derivation and frame encryption."""

import unittest

from tandem.crypto import DecryptError, FrameCipher, derive_session_keys

KEY = b"k" * 32
NONCE = b"n" * 32


class TestKeyDerivation(unittest.TestCase):
    def test_deterministic(self):
        self.assertEqual(
            derive_session_keys(KEY, NONCE), derive_session_keys(KEY, NONCE)
        )

    def test_directions_differ(self):
        s2c, c2s = derive_session_keys(KEY, NONCE)
        self.assertNotEqual(s2c, c2s)
        self.assertEqual(len(s2c), 32)
        self.assertEqual(len(c2s), 32)

    def test_fresh_nonce_fresh_keys(self):
        self.assertNotEqual(
            derive_session_keys(KEY, b"a" * 32), derive_session_keys(KEY, b"b" * 32)
        )

    def test_different_pairing_key(self):
        self.assertNotEqual(
            derive_session_keys(b"x" * 32, NONCE), derive_session_keys(b"y" * 32, NONCE)
        )


class TestFrameCipher(unittest.TestCase):
    def _pair(self):
        return (
            FrameCipher.for_role("server", KEY, NONCE),
            FrameCipher.for_role("client", KEY, NONCE),
        )

    def test_roundtrip_both_directions(self):
        server, client = self._pair()
        self.assertEqual(client.open(server.seal(b"hello")), b"hello")
        self.assertEqual(server.open(client.seal(b"world")), b"world")

    def test_nonces_never_repeat(self):
        server, client = self._pair()
        sealed = [server.seal(b"x") for _ in range(50)]
        self.assertEqual(len({s[:12] for s in sealed}), 50)
        for s in sealed:
            self.assertEqual(client.open(s), b"x")

    def test_tampering_detected(self):
        server, client = self._pair()
        sealed = bytearray(server.seal(b"important input event"))
        sealed[-1] ^= 0x01
        with self.assertRaises(DecryptError):
            client.open(bytes(sealed))

    def test_wrong_key_detected(self):
        server, _ = self._pair()
        other = FrameCipher.for_role("client", b"z" * 32, NONCE)
        with self.assertRaises(DecryptError):
            other.open(server.seal(b"data"))

    def test_reflection_rejected(self):
        # A frame we sealed must not decrypt with our own recv key
        # (per-direction keys prevent an attacker echoing our traffic back).
        server, _ = self._pair()
        with self.assertRaises(DecryptError):
            server.open(server.seal(b"echo"))

    def test_short_frame_rejected(self):
        _, client = self._pair()
        with self.assertRaises(DecryptError):
            client.open(b"tiny")

    def test_bad_role(self):
        with self.assertRaises(ValueError):
            FrameCipher.for_role("middlebox", KEY, NONCE)


if __name__ == "__main__":
    unittest.main()
