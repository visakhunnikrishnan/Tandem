"""Session encryption: ChaCha20-Poly1305 framing keyed from the pairing secret.

After the HMAC handshake proves both sides hold the paired key, every
subsequent frame is encrypted and authenticated. Session keys are derived
per-connection with HKDF-SHA256 from the pairing key and the fresh challenge
nonce, so each session uses new keys (no cross-session replay) and each
direction uses its own key (no reflection).

Nonces are deterministic counters — never random — which makes nonce reuse
impossible within a session and keeps frames 12 bytes + 16-byte tag overhead.
"""

import hashlib
import hmac
import struct
import threading

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305

_KEY_LEN = 32
_NONCE_LEN = 12
TAG_LEN = 16
OVERHEAD = _NONCE_LEN + TAG_LEN


class DecryptError(Exception):
    """Raised when a frame fails authentication/decryption (tampering, key
    mismatch, or replay). Callers must drop the connection."""


def _hkdf_sha256(key: bytes, salt: bytes, info: bytes, length: int) -> bytes:
    """HKDF (RFC 5869) extract-and-expand with SHA-256."""
    prk = hmac.new(salt, key, hashlib.sha256).digest()
    okm = b""
    block = b""
    counter = 1
    while len(okm) < length:
        block = hmac.new(prk, block + info + bytes([counter]), hashlib.sha256).digest()
        okm += block
        counter += 1
    return okm[:length]


def derive_session_keys(
    pairing_key: bytes, challenge_nonce: bytes
) -> tuple[bytes, bytes]:
    """Derive per-direction session keys for this connection.

    Returns (server_send_key, client_send_key). "Server" is the auth
    challenger (the side that received HELLO); both sides know their role.
    """
    material = _hkdf_sha256(
        pairing_key,
        salt=challenge_nonce,
        info=b"tandem-session-v1",
        length=2 * _KEY_LEN,
    )
    return material[:_KEY_LEN], material[_KEY_LEN:]


class FrameCipher:
    """Seals outgoing and opens incoming frame bodies for one connection.

    seal() is safe to call under the connection's send lock (the counter is
    additionally guarded so misuse can't reuse a nonce); open() is only called
    from the single recv thread.
    """

    def __init__(self, send_key: bytes, recv_key: bytes) -> None:
        self._sender = ChaCha20Poly1305(send_key)
        self._receiver = ChaCha20Poly1305(recv_key)
        self._counter = 0
        self._counter_lock = threading.Lock()

    @classmethod
    def for_role(
        cls, role: str, pairing_key: bytes, challenge_nonce: bytes
    ) -> "FrameCipher":
        """Build the cipher for "server" (challenger) or "client" (responder)."""
        server_key, client_key = derive_session_keys(pairing_key, challenge_nonce)
        if role == "server":
            return cls(send_key=server_key, recv_key=client_key)
        if role == "client":
            return cls(send_key=client_key, recv_key=server_key)
        raise ValueError(f"unknown role: {role!r}")

    def seal(self, plaintext: bytes) -> bytes:
        """Encrypt a frame body. Returns nonce + ciphertext(+tag)."""
        with self._counter_lock:
            counter = self._counter
            self._counter += 1
        nonce = struct.pack("!IQ", 0, counter)
        return nonce + self._sender.encrypt(nonce, plaintext, None)

    def open(self, sealed: bytes) -> bytes:
        """Decrypt a frame body. Raises DecryptError on any failure."""
        if len(sealed) < OVERHEAD:
            raise DecryptError("sealed frame too short")
        nonce, ciphertext = sealed[:_NONCE_LEN], sealed[_NONCE_LEN:]
        try:
            return self._receiver.decrypt(nonce, ciphertext, None)
        except InvalidTag as e:
            raise DecryptError("frame failed authentication") from e
