"""Configuration and CLI argument parsing."""

import argparse
import socket
from dataclasses import dataclass, field


@dataclass
class TandemConfig:
    """Runtime configuration for a Tandem peer."""

    direction: str = "right"  # Which side the peer is on: "left" or "right"
    port: int = 59483
    hostname: str = field(default_factory=socket.gethostname)
    edge_dwell_ms: int = 50
    edge_cooldown_ms: int = 500
    keepalive_interval_s: float = 2.0
    keepalive_timeout_s: float = 6.0
    clipboard_max_bytes: int = 10 * 1024 * 1024  # 10 MB
    log_level: str = "INFO"

    @property
    def switch_edge(self) -> str:
        """The screen edge that triggers a switch to the peer.

        If the peer is to the right, we switch when cursor hits the right edge.
        """
        return self.direction


def parse_args(argv: list[str] | None = None) -> TandemConfig:
    """Parse command-line arguments into a TandemConfig."""
    parser = argparse.ArgumentParser(
        prog="tandem",
        description="Control multiple Macs with one keyboard and trackpad.",
    )
    parser.add_argument(
        "--direction",
        choices=["left", "right"],
        default="right",
        help="Which side the peer machine is on (default: right)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=59483,
        help="TCP port for communication (default: 59483)",
    )
    parser.add_argument(
        "--log-level",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        default="INFO",
        help="Logging level (default: INFO)",
    )
    args = parser.parse_args(argv)
    return TandemConfig(
        direction=args.direction,
        port=args.port,
        log_level=args.log_level,
    )
