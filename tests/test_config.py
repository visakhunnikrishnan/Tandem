"""Tests for CLI/config-file merging and --connect parsing."""

import tempfile
import unittest
from pathlib import Path

from tandem.config import (
    DEFAULT_PORT,
    build_parser,
    config_from_args,
    load_config_file,
)


def parse(argv):
    return build_parser().parse_args(argv)


class TestPrecedence(unittest.TestCase):
    def test_defaults(self):
        cfg = config_from_args(parse([]), file_cfg={})
        self.assertEqual(cfg.direction, "right")
        self.assertEqual(cfg.port, DEFAULT_PORT)
        self.assertTrue(cfg.clipboard_sync)
        self.assertIsNone(cfg.connect_host)
        self.assertEqual(cfg.log_level, "WARNING")

    def test_debug_flag(self):
        cfg = config_from_args(parse(["--debug"]), file_cfg={})
        self.assertEqual(cfg.log_level, "DEBUG")

    def test_debug_flag_overrides_log_level(self):
        cfg = config_from_args(
            parse(["--debug", "--log-level", "ERROR"]), file_cfg={}
        )
        self.assertEqual(cfg.log_level, "DEBUG")

    def test_log_level_still_configurable(self):
        cfg = config_from_args(parse(["--log-level", "INFO"]), file_cfg={})
        self.assertEqual(cfg.log_level, "INFO")

    def test_file_overrides_defaults(self):
        cfg = config_from_args(
            parse([]),
            file_cfg={"direction": "left", "port": 60123, "clipboard": False},
        )
        self.assertEqual(cfg.direction, "left")
        self.assertEqual(cfg.port, 60123)
        self.assertFalse(cfg.clipboard_sync)

    def test_cli_overrides_file(self):
        cfg = config_from_args(
            parse(["--direction", "right", "--port", "50000"]),
            file_cfg={"direction": "left", "port": 60123},
        )
        self.assertEqual(cfg.direction, "right")
        self.assertEqual(cfg.port, 50000)

    def test_subcommand_style(self):
        cfg = config_from_args(
            parse(["start", "--dwell-ms", "100"]), file_cfg={"cooldown_ms": 900}
        )
        self.assertEqual(cfg.edge_dwell_ms, 100)
        self.assertEqual(cfg.edge_cooldown_ms, 900)

    def test_invalid_file_direction_rejected(self):
        with self.assertRaises(SystemExit):
            config_from_args(parse([]), file_cfg={"direction": "up"})


class TestChainMode(unittest.TestCase):
    def test_direction_mode_has_one_wildcard_side(self):
        cfg = config_from_args(parse(["--direction", "left"]), file_cfg={})
        self.assertFalse(cfg.chain_mode)
        self.assertEqual(cfg.neighbors, {"left": None})

    def test_left_and_right_neighbors(self):
        cfg = config_from_args(
            parse(["--left", "mac-air", "--right", "mac-mini"]), file_cfg={}
        )
        self.assertTrue(cfg.chain_mode)
        self.assertEqual(
            cfg.neighbors, {"left": "mac-air", "right": "mac-mini"}
        )

    def test_single_named_neighbor(self):
        cfg = config_from_args(parse(["--right", "mac-mini"]), file_cfg={})
        self.assertEqual(cfg.neighbors, {"right": "mac-mini"})

    def test_neighbors_from_file(self):
        cfg = config_from_args(
            parse([]), file_cfg={"left": "mac-air", "right": "mac-mini"}
        )
        self.assertTrue(cfg.chain_mode)

    def test_direction_conflicts_with_neighbors(self):
        with self.assertRaises(SystemExit):
            config_from_args(
                parse(["--direction", "right", "--left", "mac-air"]), file_cfg={}
            )

    def test_same_machine_both_sides_rejected(self):
        with self.assertRaises(SystemExit):
            config_from_args(
                parse(["--left", "mac-air", "--right", "MAC-AIR"]), file_cfg={}
            )

    def test_connect_rejected_in_chain_mode(self):
        with self.assertRaises(SystemExit):
            config_from_args(
                parse(["--left", "mac-air", "--connect", "10.0.0.2"]), file_cfg={}
            )


class TestConnectParsing(unittest.TestCase):
    def test_host_only(self):
        cfg = config_from_args(parse(["--connect", "192.168.1.20"]), file_cfg={})
        self.assertEqual(cfg.connect_host, "192.168.1.20")
        self.assertEqual(cfg.connect_port, DEFAULT_PORT)

    def test_host_and_port(self):
        cfg = config_from_args(
            parse(["--connect", "mac-studio.local:60001"]), file_cfg={}
        )
        self.assertEqual(cfg.connect_host, "mac-studio.local")
        self.assertEqual(cfg.connect_port, 60001)

    def test_connect_from_file(self):
        cfg = config_from_args(parse([]), file_cfg={"connect": "10.0.0.5:59483"})
        self.assertEqual(cfg.connect_host, "10.0.0.5")

    def test_invalid_port_rejected(self):
        with self.assertRaises(SystemExit):
            config_from_args(parse(["--connect", "host:99999"]), file_cfg={})

    def test_empty_host_rejected(self):
        with self.assertRaises(SystemExit):
            config_from_args(parse(["--connect", ":59483"]), file_cfg={})


class TestConfigFileLoading(unittest.TestCase):
    def _write(self, text):
        path = Path(tempfile.mkdtemp()) / "config.toml"
        path.write_text(text)
        return path

    def test_missing_file_is_empty(self):
        self.assertEqual(load_config_file(Path("/nonexistent/tandem.toml")), {})

    def test_valid_file(self):
        path = self._write('direction = "left"\nport = 59484\nclipboard = true\n')
        cfg = load_config_file(path)
        self.assertEqual(cfg, {"direction": "left", "port": 59484, "clipboard": True})

    def test_unknown_key_ignored(self):
        path = self._write('direction = "left"\nfrobnicate = 1\n')
        self.assertEqual(load_config_file(path), {"direction": "left"})

    def test_wrong_type_rejected(self):
        path = self._write('port = "not-a-number"\n')
        with self.assertRaises(SystemExit):
            load_config_file(path)

    def test_bool_int_confusion_rejected(self):
        # TOML `clipboard = 1` must not silently pass as a bool
        path = self._write("clipboard = 1\n")
        with self.assertRaises(SystemExit):
            load_config_file(path)

    def test_malformed_toml_rejected(self):
        path = self._write("direction = [unclosed\n")
        with self.assertRaises(SystemExit):
            load_config_file(path)


if __name__ == "__main__":
    unittest.main()
