"""Configuration: CLI argument parsing merged with the optional config file.

Precedence: CLI flags > ~/.config/tandem/config.toml > built-in defaults.
"""

import argparse
import socket
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from tandem import __version__

DEFAULT_PORT = 59483
CONFIG_FILE = Path.home() / ".config" / "tandem" / "config.toml"

# Allowed config-file keys and their required TOML types
_FILE_KEYS = {
    "direction": str,
    "left": str,
    "right": str,
    "port": int,
    "hostname": str,
    "connect": str,
    "dwell_ms": int,
    "cooldown_ms": int,
    "clipboard": bool,
    "log_level": str,
}


@dataclass
class TandemConfig:
    """Runtime configuration for a Tandem peer."""

    direction: str = "right"  # Two-machine mode: which side the peer is on
    # Chain mode: named neighbor per edge. Setting either switches Tandem to
    # named-neighbor matching; `direction` is then ignored.
    left_neighbor: str | None = None
    right_neighbor: str | None = None
    port: int = DEFAULT_PORT
    hostname: str = field(default_factory=socket.gethostname)
    connect_host: str | None = None  # manual peer address (disables mDNS)
    connect_port: int = DEFAULT_PORT
    edge_dwell_ms: int = 50
    edge_cooldown_ms: int = 500
    keepalive_interval_s: float = 2.0
    keepalive_timeout_s: float = 6.0
    pairing_timeout_s: float = 120.0
    clipboard_max_bytes: int = 10 * 1024 * 1024  # 10 MB
    clipboard_sync: bool = True
    log_level: str = "WARNING"

    @property
    def chain_mode(self) -> bool:
        """True when neighbors are configured by name (--left/--right)."""
        return self.left_neighbor is not None or self.right_neighbor is not None

    @property
    def neighbors(self) -> dict[str, str | None]:
        """Active sides -> configured neighbor hostname (None = accept any).

        Two-machine mode has one wildcard side (from `direction`); chain mode
        has one entry per named neighbor.
        """
        if self.chain_mode:
            sides: dict[str, str | None] = {}
            if self.left_neighbor:
                sides["left"] = self.left_neighbor
            if self.right_neighbor:
                sides["right"] = self.right_neighbor
            return sides
        return {self.direction: None}

    @property
    def switch_edge(self) -> str:
        """Two-machine mode: the screen edge that triggers a switch."""
        return self.direction


def load_config_file(path: Path | None = None) -> dict:
    """Load and validate the TOML config file. Missing file -> {}."""
    path = path or CONFIG_FILE
    if not path.exists():
        return {}
    try:
        with open(path, "rb") as f:
            data = tomllib.load(f)
    except (tomllib.TOMLDecodeError, OSError) as e:
        raise SystemExit(f"error: could not read {path}: {e}") from e

    cfg = {}
    for key, value in data.items():
        expected = _FILE_KEYS.get(key)
        if expected is None:
            print(f"warning: unknown key {key!r} in {path}, ignoring", file=sys.stderr)
            continue
        if not isinstance(value, expected) or isinstance(value, bool) != (
            expected is bool
        ):
            raise SystemExit(
                f"error: {path}: {key!r} must be a {expected.__name__}"
            )
        cfg[key] = value
    return cfg


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="tandem",
        description="Control multiple Macs with one keyboard and trackpad.",
    )
    parser.add_argument(
        "--version", action="version", version=f"tandem {__version__}"
    )
    sub = parser.add_subparsers(dest="command")

    start = sub.add_parser(
        "start", help="Run Tandem (default when no command is given)"
    )
    _add_start_args(start)

    sub.add_parser("pairings", help="List saved peer pairings")

    unpair = sub.add_parser("unpair", help="Remove a saved pairing")
    group = unpair.add_mutually_exclusive_group(required=True)
    group.add_argument("hostname", nargs="?", help="Peer hostname to unpair")
    group.add_argument(
        "--all", action="store_true", help="Remove all saved pairings"
    )

    sub.add_parser(
        "doctor", help="Check permissions, displays, and network prerequisites"
    )

    # Allow `tandem --direction left` with no subcommand
    _add_start_args(parser)
    return parser


def _add_start_args(parser: argparse.ArgumentParser) -> None:
    # Defaults are None so we can tell "flag given" from "use config file"
    parser.add_argument(
        "--direction",
        choices=["left", "right"],
        default=None,
        help="Which side the peer machine is on (two-machine mode, "
        "default: right)",
    )
    parser.add_argument(
        "--left",
        metavar="NAME",
        default=None,
        help="Hostname of the machine on your left (chain mode; combine "
        "with --right on middle machines)",
    )
    parser.add_argument(
        "--right",
        metavar="NAME",
        default=None,
        help="Hostname of the machine on your right (chain mode)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help=f"TCP port for communication (default: {DEFAULT_PORT})",
    )
    parser.add_argument(
        "--connect",
        metavar="HOST[:PORT]",
        default=None,
        help="Connect directly to a peer address, skipping mDNS discovery "
        "(for networks that block Bonjour)",
    )
    parser.add_argument(
        "--hostname",
        default=None,
        help="Override the advertised hostname (default: system hostname)",
    )
    parser.add_argument(
        "--dwell-ms",
        type=int,
        default=None,
        help="How long the cursor must rest at the edge before switching (default: 50)",
    )
    parser.add_argument(
        "--cooldown-ms",
        type=int,
        default=None,
        help="Minimum time between edge switches (default: 500)",
    )
    parser.add_argument(
        "--no-clipboard",
        action="store_const",
        const=False,
        default=None,
        dest="clipboard",
        help="Disable clipboard sync between machines",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="Verbose logging of every connection and control event "
        "(shorthand for --log-level DEBUG)",
    )
    parser.add_argument(
        "--log-level",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        default=None,
        help="Logging level (default: WARNING — important events are always "
        "printed regardless)",
    )


def _parse_connect(value: str) -> tuple[str, int]:
    """Parse HOST[:PORT] into (host, port)."""
    host, sep, port_str = value.rpartition(":")
    if sep and port_str.isdigit():
        host, port = host, int(port_str)
    else:
        host, port = value, DEFAULT_PORT
    if not host:
        raise SystemExit(f"error: invalid --connect target {value!r}")
    if not 1 <= port <= 65535:
        raise SystemExit(f"error: invalid port in --connect target {value!r}")
    return host, port


def config_from_args(
    args: argparse.Namespace, file_cfg: dict | None = None
) -> TandemConfig:
    """Build a TandemConfig: CLI flags > config file > defaults."""
    if file_cfg is None:
        file_cfg = load_config_file()

    def pick(cli_value, file_key, default):
        if cli_value is not None:
            return cli_value
        return file_cfg.get(file_key, default)

    left = pick(getattr(args, "left", None), "left", None)
    right = pick(getattr(args, "right", None), "right", None)
    if (left or right) and args.direction is not None:
        raise SystemExit(
            "error: --direction is for two-machine mode; with --left/--right "
            "the sides are already explicit — drop --direction"
        )
    if left and right and left.lower() == right.lower():
        raise SystemExit("error: --left and --right cannot name the same machine")

    direction = pick(args.direction, "direction", "right")
    if direction not in ("left", "right"):
        raise SystemExit(
            f"error: direction must be 'left' or 'right', got {direction!r}"
        )

    port = pick(args.port, "port", DEFAULT_PORT)
    if not 1 <= port <= 65535:
        raise SystemExit(f"error: invalid port {port} (must be 1-65535)")

    dwell_ms = pick(args.dwell_ms, "dwell_ms", 50)
    cooldown_ms = pick(args.cooldown_ms, "cooldown_ms", 500)
    if dwell_ms < 0 or cooldown_ms < 0:
        raise SystemExit("error: dwell_ms and cooldown_ms must be >= 0")

    if args.debug:
        log_level = "DEBUG"
    else:
        log_level = pick(args.log_level, "log_level", "WARNING").upper()
    if log_level not in ("DEBUG", "INFO", "WARNING", "ERROR"):
        raise SystemExit(f"error: invalid log_level {log_level!r}")

    config = TandemConfig(
        direction=direction,
        left_neighbor=left,
        right_neighbor=right,
        port=port,
        edge_dwell_ms=dwell_ms,
        edge_cooldown_ms=cooldown_ms,
        clipboard_sync=pick(args.clipboard, "clipboard", True),
        log_level=log_level,
    )

    hostname = pick(args.hostname, "hostname", None)
    if hostname:
        config.hostname = hostname

    connect = pick(args.connect, "connect", None)
    if connect:
        if config.chain_mode:
            raise SystemExit(
                "error: --connect is for two-machine --direction mode; "
                "chains rely on Bonjour discovery"
            )
        config.connect_host, config.connect_port = _parse_connect(connect)

    return config
