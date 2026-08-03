"""Accessibility permissions check."""

import ctypes
import ctypes.util
import logging
import sys

log = logging.getLogger(__name__)

_APPSERV_FALLBACK = (
    "/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices"
)

PERMISSION_HELP = """
Tandem needs Accessibility permission to capture and inject input.

  1. Open System Settings > Privacy & Security > Accessibility
  2. Add and enable the app you run Tandem from
     (Terminal, iTerm2, or your Python interpreter)
  3. You may also need to enable it under Input Monitoring
  4. Restart Tandem after granting permission
"""


def _load_appserv():
    path = ctypes.util.find_library("ApplicationServices") or _APPSERV_FALLBACK
    lib = ctypes.cdll.LoadLibrary(path)
    lib.AXIsProcessTrusted.restype = ctypes.c_bool
    return lib


def check_accessibility(verbose: bool = True) -> bool:
    """Check if the process has Accessibility (AX) permissions.

    Required for CGEventTap to capture and inject input events.
    Returns True if granted, False otherwise.
    """
    try:
        trusted = bool(_load_appserv().AXIsProcessTrusted())
    except OSError:
        log.exception("Could not load ApplicationServices framework")
        return False

    if trusted:
        log.info("Accessibility permission granted.")
    else:
        log.warning("Accessibility permission NOT granted.")
        if verbose:
            print(PERMISSION_HELP, file=sys.stderr)
    return trusted
