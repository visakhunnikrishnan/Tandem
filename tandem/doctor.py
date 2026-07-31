"""`tandem doctor`: check permissions, displays, and network prerequisites."""

import platform
import socket
import sys

from tandem.config import DEFAULT_PORT
from tandem.permissions import check_accessibility
from tandem.security import list_pairings

_OK = "\033[32m✓\033[0m"
_FAIL = "\033[31m✗\033[0m"
_WARN = "\033[33m!\033[0m"


def run_doctor(port: int = DEFAULT_PORT) -> int:
    """Run all checks. Returns 0 if everything required passes."""
    ok = True

    # Platform
    if sys.platform == "darwin":
        print(f"  {_OK} macOS {platform.mac_ver()[0]}")
    else:
        print(f"  {_FAIL} Not macOS ({sys.platform}) — Tandem only runs on macOS")
        ok = False

    # Python version
    # Deliberate runtime check: source checkouts can run on any Python
    if sys.version_info >= (3, 11):  # noqa: UP036
        print(f"  {_OK} Python {platform.python_version()}")
    else:
        print(f"  {_FAIL} Python {platform.python_version()} — need 3.11+")
        ok = False

    # Encryption backend
    try:
        from cryptography.hazmat.primitives.ciphers.aead import (  # noqa: F401
            ChaCha20Poly1305,
        )

        print(f"  {_OK} Encryption backend (cryptography) available")
    except ImportError:
        print(f"  {_FAIL} 'cryptography' package missing — reinstall Tandem")
        ok = False

    # Config file
    from tandem.config import CONFIG_FILE, load_config_file

    if CONFIG_FILE.exists():
        try:
            keys = sorted(load_config_file().keys())
            print(f"  {_OK} Config file loaded: {CONFIG_FILE}")
            if keys:
                print(f"      keys: {', '.join(keys)}")
        except SystemExit as e:
            print(f"  {_FAIL} {e}")
            ok = False
    else:
        print(f"  {_WARN} No config file (optional): {CONFIG_FILE}")

    # PyObjC / displays
    try:
        from tandem.screen import DisplayLayout

        layout = DisplayLayout()
        screens = layout.screens
        print(f"  {_OK} {len(screens)} display(s) detected:")
        for s in screens:
            print(
                f"      {s.width:.0f}x{s.height:.0f} at ({s.x:.0f}, {s.y:.0f})"
            )
    except Exception as e:
        print(f"  {_FAIL} Could not query displays: {e}")
        ok = False

    # Accessibility permission
    if check_accessibility(verbose=False):
        print(f"  {_OK} Accessibility permission granted")
    else:
        print(
            f"  {_FAIL} Accessibility permission missing\n"
            "      System Settings > Privacy & Security > Accessibility\n"
            "      Add and enable your terminal app, then restart Tandem."
        )
        ok = False

    # Port availability
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("", port))
        s.close()
        print(f"  {_OK} Port {port} is available")
    except OSError:
        print(
            f"  {_WARN} Port {port} is in use "
            "(another Tandem instance running, or pick another with --port)"
        )

    # Saved pairings
    pairings = list_pairings()
    if pairings:
        print(f"  {_OK} Saved pairings: {', '.join(pairings)}")
    else:
        print(f"  {_WARN} No saved pairings yet (you'll pair on first connect)")

    print()
    print("All checks passed." if ok else "Some checks failed — see above.")
    return 0 if ok else 1
