"""Unit tests for configuration loading and validation."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from chunky_guard.config import ConfigError, load_config, resolve_rcon_password, validate_config


class ConfigTests(unittest.TestCase):
    def _base_dict(self) -> dict:
        return json.loads(
            (Path(__file__).resolve().parents[1] / "config.example.json").read_text(encoding="utf-8")
        )

    def test_valid_example_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            cfg_path.write_text(json.dumps(self._base_dict()), encoding="utf-8")
            cfg = load_config(cfg_path)
            self.assertEqual(cfg.control.check_interval_seconds, 30)
            self.assertEqual(cfg.thresholds.cpu_stop_min, 80.0)

    def test_rejects_inverted_hysteresis(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data = self._base_dict()
            data["thresholds"]["cpu_resume_max"] = 85.0
            data["thresholds"]["cpu_stop_min"] = 80.0
            cfg_path = Path(tmp) / "config.json"
            cfg_path.write_text(json.dumps(data), encoding="utf-8")
            with self.assertRaises(ConfigError):
                load_config(cfg_path)

    def test_rejects_invalid_tps_and_storage(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data = self._base_dict()
            data["thresholds"]["tps_resume_min"] = 21.0
            cfg_path = Path(tmp) / "config.json"
            cfg_path.write_text(json.dumps(data), encoding="utf-8")
            with self.assertRaises(ConfigError):
                load_config(cfg_path)

            data = self._base_dict()
            data["thresholds"]["storage_free_stop_max"] = 25.0
            cfg_path.write_text(json.dumps(data), encoding="utf-8")
            with self.assertRaises(ConfigError):
                load_config(cfg_path)

    def test_rejects_unknown_keys(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data = self._base_dict()
            data["control"]["unknown_flag"] = True
            cfg_path = Path(tmp) / "config.json"
            cfg_path.write_text(json.dumps(data), encoding="utf-8")
            with self.assertRaises(ConfigError):
                load_config(cfg_path)

    def test_resolve_password_from_env_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / ".env"
            env_file.write_text("RCON_PASSWORD='secret_value'\n", encoding="utf-8")
            data = self._base_dict()
            data["rcon"]["password_env_file"] = str(env_file)
            data["rcon"]["password_env_var"] = "NONEXISTENT_VAR_FOR_TEST"
            cfg_path = Path(tmp) / "config.json"
            cfg_path.write_text(json.dumps(data), encoding="utf-8")
            cfg = load_config(cfg_path)
            validate_config(cfg)
            self.assertEqual(resolve_rcon_password(cfg.rcon), "secret_value")


if __name__ == "__main__":
    unittest.main()
