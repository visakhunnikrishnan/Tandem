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
    # Peer disconnects from any state
    ("LOCAL", "DISCONNECTED"),
    ("CONTROLLING", "DISCONNECTED"),
    ("CONTROLLED", "DISCONNECTED"),
}


class ControlMode(enum.Enum):
    """The four operating modes of a Tandem peer."""

    DISCONNECTED = "DISCONNECTED"
    LOCAL = "LOCAL"
    CONTROLLING = "CONTROLLING"
    CONTROLLED = "CONTROLLED"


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
