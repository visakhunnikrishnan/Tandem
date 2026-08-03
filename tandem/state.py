"""Control mode state machine with thread-safe transitions."""

import enum
import logging
import threading
from collections.abc import Callable

log = logging.getLogger(__name__)

# Valid transitions: (from_mode, to_mode)
_VALID_TRANSITIONS: set[tuple["ControlMode", "ControlMode"]] = {
    # Peer connects
    ("DISCONNECTED", "LOCAL"),
    # User's cursor hits edge -> start controlling peer
    ("LOCAL", "CONTROLLING"),
    # Peer sends control-transfer back to us
    ("CONTROLLING", "LOCAL"),
    # Peer takes control of us
    ("LOCAL", "CONTROLLED"),
    # Peer releases control
    ("CONTROLLED", "LOCAL"),
    # The remote cursor walks off our far edge onto the next machine in the
    # chain; we keep receiving the controller's input and forward it along
    ("CONTROLLED", "RELAYING"),
    # The downstream machine releases back; the cursor is on our screen again
    ("RELAYING", "CONTROLLED"),
    # The controlling session ended while the cursor was downstream
    ("RELAYING", "LOCAL"),
    # Peer disconnects from any state
    ("LOCAL", "DISCONNECTED"),
    ("CONTROLLING", "DISCONNECTED"),
    ("CONTROLLED", "DISCONNECTED"),
    ("RELAYING", "DISCONNECTED"),
}


class ControlMode(enum.Enum):
    """The operating modes of a Tandem peer."""

    DISCONNECTED = "DISCONNECTED"
    LOCAL = "LOCAL"
    CONTROLLING = "CONTROLLING"
    CONTROLLED = "CONTROLLED"
    # Chain relay: input arrives from the neighbor on one side and is
    # forwarded to the neighbor on the other; our own screen is not involved
    RELAYING = "RELAYING"


class StateMachine:
    """Thread-safe state machine for control mode transitions."""

    def __init__(self) -> None:
        self._mode = ControlMode.DISCONNECTED
        self._lock = threading.Lock()
        self._listeners: list[Callable[[ControlMode, ControlMode], None]] = []

    @property
    def mode(self) -> ControlMode:
        return self._mode

    def on_transition(
        self, callback: Callable[[ControlMode, ControlMode], None]
    ) -> None:
        """Register a callback for mode transitions. Called as callback(old, new)."""
        self._listeners.append(callback)

    def transition(self, new_mode: ControlMode) -> bool:
        """Attempt a state transition. Returns True if successful."""
        with self._lock:
            old = self._mode
            if old == new_mode:
                return True
            if (old.value, new_mode.value) not in _VALID_TRANSITIONS:
                log.warning(
                    "Invalid transition: %s -> %s", old.value, new_mode.value
                )
                return False
            self._mode = new_mode
            log.info("Mode: %s -> %s", old.value, new_mode.value)

        # Call listeners outside the lock to avoid deadlocks
        for cb in self._listeners:
            try:
                cb(old, new_mode)
            except Exception:
                log.exception("Error in transition listener")
        return True
