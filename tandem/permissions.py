"""Accessibility permissions check."""

import ctypes
import ctypes.util
import logging
import sys

log = logging.getLogger(__name__)

_appserv_path = ctypes.util.find_library("ApplicationServices")
_appserv = ctypes.cdll.LoadLibrary(_appserv_path)
_appserv.AXIsProcessTrusted.restype = ctypes.c_bool


def check_accessibility() -> bool:
    """Check if the process has Accessibility (AX) permissions.

    Required for CGEventTap to capture and inject input events.
    Returns True if granted, False otherwise.
    """
    trusted = _appserv.AXIsProcessTrusted()
    if not trusted:
        log.warning("Accessibility permission NOT granted.")
        print(
            "\n"
            "╔══════════════════════════════════════════════════════════╗\n"
            "║  Tandem needs Accessibility permissions to work.       ║\n"
            "║                                                        ║\n"
            "║  Go to: System Settings > Privacy & Security >         ║\n"
            "║         Accessibility                                  ║\n"
            "║                                                        ║\n"
            "║  Add and enable your terminal app (Terminal, iTerm2,   ║\n"
            "║  etc.) in the list.                                    ║\n"
            "║                                                        ║\n"
            "║  You may also need to grant Input Monitoring access.   ║\n"
            "╚══════════════════════════════════════════════════════════╝\n",
            file=sys.stderr,
        )
    else:
        log.info("Accessibility permission granted.")
    return trusted
