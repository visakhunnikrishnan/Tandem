"""Pairing code generation, key derivation, and HMAC authentication."""

import hashlib
import hmac
import json
import logging
import os
import secrets
from pathlib import Path

log = logging.getLogger(__name__)

CONFIG_DIR = Path.home() / ".config" / "tandem"
PAIRING_FILE = CONFIG_DIR / "pairing.json"


def generate_pairing_code() -> str:
    """Generate a 6-digit pairing code for display to the user."""
    return f"{secrets.randbelow(1_000_000):06d}"


def derive_key(pairing_code: str, salt: bytes | None = None) -> tuple[bytes, bytes]:
    """Derive a shared secret from a pairing code using PBKDF2.

    Returns (key, salt). If salt is None, generates a new random salt.
    """
    if salt is None:
        salt = os.urandom(16)
    key = hashlib.pbkdf2_hmac(
        "sha256",
        pairing_code.encode("utf-8"),
        salt,
        iterations=100_000,
        dklen=32,
    )
    return key, salt


def compute_hmac(key: bytes, data: bytes) -> bytes:
    """Compute HMAC-SHA256."""
    return hmac.new(key, data, hashlib.sha256).digest()


def verify_hmac(key: bytes, data: bytes, expected: bytes) -> bool:
    """Verify an HMAC-SHA256 digest (constant-time comparison)."""
    computed = hmac.new(key, data, hashlib.sha256).digest()
    return hmac.compare_digest(computed, expected)


def generate_nonce(length: int = 32) -> bytes:
    """Generate a random nonce for auth challenges."""
    return os.urandom(length)


def save_pairing(peer_hostname: str, key: bytes, salt: bytes) -> None:
    """Save pairing data for a peer to disk."""
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    pairings = _load_pairings()
    pairings[peer_hostname] = {
        "key": key.hex(),
        "salt": salt.hex(),
    }
    PAIRING_FILE.write_text(json.dumps(pairings, indent=2))
    # Restrict permissions to owner only
    PAIRING_FILE.chmod(0o600)
    log.info("Saved pairing for %s", peer_hostname)


def load_pairing(peer_hostname: str) -> tuple[bytes, bytes] | None:
    """Load previously saved pairing data for a peer.

    Returns (key, salt) or None if not found.
    """
    pairings = _load_pairings()
    if peer_hostname in pairings:
        entry = pairings[peer_hostname]
        try:
            return bytes.fromhex(entry["key"]), bytes.fromhex(entry["salt"])
        except (KeyError, TypeError, ValueError):
            log.warning("Corrupted pairing entry for %s, ignoring", peer_hostname)
    return None


def delete_pairing(peer_hostname: str) -> bool:
    """Remove a saved pairing. Returns True if one existed."""
    pairings = _load_pairings()
    if peer_hostname not in pairings:
        return False
    del pairings[peer_hostname]
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    PAIRING_FILE.write_text(json.dumps(pairings, indent=2))
    PAIRING_FILE.chmod(0o600)
    log.info("Deleted pairing for %s", peer_hostname)
    return True


def list_pairings() -> list[str]:
    """Return the hostnames of all saved pairings."""
    return sorted(_load_pairings().keys())


def _load_pairings() -> dict:
    """Load the pairings file."""
    if PAIRING_FILE.exists():
        try:
            return json.loads(PAIRING_FILE.read_text())
        except (json.JSONDecodeError, KeyError):
            log.warning("Corrupted pairing file, starting fresh")
    return {}
