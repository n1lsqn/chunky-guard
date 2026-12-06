"""Configuration loading, secret resolution, and validation."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


class ConfigError(ValueError):
    """Raised when configuration is missing, malformed, or invalid."""


@dataclass(frozen=True)
class RconConfig:
    mode: str = "tcp"  # "tcp" | "rcon-cli" | "mcrcon"
    host: str = "127.0.0.1"
    port: int = 25576
    timeout_seconds: float = 5.0
    password_env_file: str = "/etc/chunky-guard/rcon.env"
    password_env_key: str = "RCON_PASSWORD"
    password_env_var: str = "RCON_PASSWORD"
    cli_command: list[str] = field(
        default_factory=lambda: ["docker", "exec", "minecraft", "rcon-cli"]
    )


@dataclass(frozen=True)
class RuntimeConfig:
    mode: str = "docker"  # "docker" | "local"
    container_name: str = "minecraft"
    world_path: str = "/srv/minecraft/data/world_modded"
    chunky_tasks_dir: str = "/srv/minecraft/data/config/chunky/tasks"
    latest_log_path: str = "/srv/minecraft/data/logs/latest.log"
    state_file: str = "/var/lib/geko-chunky-guard/state.json"
    lock_file: str = "/var/lib/geko-chunky-guard/guard.lock"
    server_flavor: str = "auto"  # "auto" | "arclight" | "forge" | "neoforge" | "fabric" | "paper"
    target_worlds: list[str] = field(default_factory=lambda: ["*"])
    cpu_sample_fallback_seconds: float = 0.25


@dataclass(frozen=True)
class ThresholdsConfig:
    cpu_resume_max: float = 50.0
    cpu_stop_min: float = 80.0
    mem_resume_max: float = 70.0
    mem_stop_min: float = 85.0
    tps_resume_min: float = 19.8
    tps_stop_below: float = 19.0
    mspt_resume_max: float = 25.0
    mspt_stop_min: float = 45.0
    iowait_resume_max: float = 5.0
    iowait_stop_min: float = 15.0
    storage_free_resume_min: float = 20.0
    storage_free_stop_max: float = 10.0


@dataclass(frozen=True)
class ControlConfig:
    enabled: bool = True
    dry_run: bool = False
    check_interval_seconds: int = 30
    consecutive_stop_count: int = 2
    consecutive_resume_count: int = 3
    cooldown_seconds: int = 120
    max_cooldown_seconds: int = 900
    flap_window_seconds: int = 300
    max_online_players: int | None = None
    pause_when_players_online: bool = False
    cpu_scope: str = "max"  # "host" | "container" | "max"
    memory_scope: str = "max"  # "host" | "container" | "max"
    log_level: str = "INFO"


@dataclass(frozen=True)
class GuardConfig:
    rcon: RconConfig
    runtime: RuntimeConfig
    thresholds: ThresholdsConfig
    control: ControlConfig


def _parse_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        values[key] = val
    return values


def resolve_rcon_password(rcon: RconConfig) -> str:
    """Resolve RCON password from process env or external env file (never hardcoded)."""
    if rcon.password_env_var:
        env_val = os.environ.get(rcon.password_env_var)
        if env_val:
            return env_val
    if rcon.password_env_file:
        env_map = _parse_env_file(Path(rcon.password_env_file))
        file_val = env_map.get(rcon.password_env_key)
        if file_val:
            return file_val
    raise ConfigError(
        f"RCON password not found in env '{rcon.password_env_var}' "
        f"or file '{rcon.password_env_file}' key '{rcon.password_env_key}'."
    )


def _merge_dataclass(cls: type[Any], raw: dict[str, Any], section: str) -> Any:
    if not isinstance(raw, dict):
        raise ConfigError(f"Section '{section}' must be a JSON object.")
    valid_fields = cls.__dataclass_fields__.keys()
    unknown = set(raw.keys()) - set(valid_fields)
    if unknown:
        raise ConfigError(f"Unknown keys in '{section}': {sorted(unknown)}")
    return cls(**raw)


def load_config(path: str | Path) -> GuardConfig:
    """Load and validate configuration from a JSON file."""
    cfg_path = Path(path)
    if not cfg_path.is_file():
        raise ConfigError(f"Config file not found: {cfg_path}")
    try:
        raw = json.loads(cfg_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ConfigError(f"Invalid JSON in config file {cfg_path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ConfigError("Top-level config must be a JSON object.")

    allowed_sections = {"rcon", "runtime", "thresholds", "control"}
    unknown_sections = set(raw.keys()) - allowed_sections
    if unknown_sections:
        raise ConfigError(f"Unknown top-level config sections: {sorted(unknown_sections)}")

    rcon = _merge_dataclass(RconConfig, raw.get("rcon", {}), "rcon")
    runtime = _merge_dataclass(RuntimeConfig, raw.get("runtime", {}), "runtime")
    thresholds = _merge_dataclass(ThresholdsConfig, raw.get("thresholds", {}), "thresholds")
    control = _merge_dataclass(ControlConfig, raw.get("control", {}), "control")

    config = GuardConfig(rcon=rcon, runtime=runtime, thresholds=thresholds, control=control)
    validate_config(config)
    return config


def validate_config(config: GuardConfig) -> None:
    """Validate ranges, hysteresis invariants, paths, and enum options."""
    rcon = config.rcon
    if rcon.mode not in {"tcp", "rcon-cli", "mcrcon"}:
        raise ConfigError(f"Invalid rcon.mode: {rcon.mode}")
    if not (1 <= rcon.port <= 65535):
        raise ConfigError(f"rcon.port out of range: {rcon.port}")
    if rcon.timeout_seconds <= 0:
        raise ConfigError("rcon.timeout_seconds must be > 0")
    if rcon.mode in {"rcon-cli", "mcrcon"} and not rcon.cli_command:
        raise ConfigError("rcon.cli_command must not be empty in CLI mode")

    rt = config.runtime
    if rt.mode not in {"docker", "local"}:
        raise ConfigError(f"Invalid runtime.mode: {rt.mode}")
    if rt.mode == "docker" and not rt.container_name.strip():
        raise ConfigError("runtime.container_name must not be empty when runtime.mode='docker'")
    if rt.server_flavor not in {"auto", "arclight", "forge", "neoforge", "fabric", "paper"}:
        raise ConfigError(f"Invalid runtime.server_flavor: {rt.server_flavor}")
    if not rt.target_worlds or not all(isinstance(w, str) and w.strip() for w in rt.target_worlds):
        raise ConfigError("runtime.target_worlds must contain at least one non-empty string")
    if rt.cpu_sample_fallback_seconds < 0.05 or rt.cpu_sample_fallback_seconds > 5.0:
        raise ConfigError("runtime.cpu_sample_fallback_seconds must be between 0.05 and 5.0")

    th = config.thresholds
    _validate_percent_pair("cpu", th.cpu_resume_max, th.cpu_stop_min)
    _validate_percent_pair("mem", th.mem_resume_max, th.mem_stop_min)
    _validate_percent_pair("iowait", th.iowait_resume_max, th.iowait_stop_min)

    if not (0.0 < th.tps_stop_below < th.tps_resume_min <= 20.0):
        raise ConfigError(
            "Invalid TPS thresholds: require 0 < tps_stop_below < tps_resume_min <= 20"
        )
    if not (0.0 < th.mspt_resume_max < th.mspt_stop_min):
        raise ConfigError(
            "Invalid MSPT thresholds: require 0 < mspt_resume_max < mspt_stop_min"
        )
    if not (0.0 < th.storage_free_stop_max < th.storage_free_resume_min < 100.0):
        raise ConfigError(
            "Invalid storage_free thresholds: require 0 < storage_free_stop_max < storage_free_resume_min < 100"
        )

    ctrl = config.control
    if ctrl.check_interval_seconds < 5:
        raise ConfigError("control.check_interval_seconds must be >= 5")
    if ctrl.consecutive_stop_count < 1:
        raise ConfigError("control.consecutive_stop_count must be >= 1")
    if ctrl.consecutive_resume_count < 1:
        raise ConfigError("control.consecutive_resume_count must be >= 1")
    if ctrl.cooldown_seconds < 0:
        raise ConfigError("control.cooldown_seconds must be >= 0")
    if ctrl.max_cooldown_seconds < ctrl.cooldown_seconds:
        raise ConfigError("control.max_cooldown_seconds must be >= control.cooldown_seconds")
    if ctrl.flap_window_seconds < 0:
        raise ConfigError("control.flap_window_seconds must be >= 0")
    if ctrl.max_online_players is not None and ctrl.max_online_players < 0:
        raise ConfigError("control.max_online_players must be >= 0 or null")
    if ctrl.cpu_scope not in {"host", "container", "max"}:
        raise ConfigError(f"Invalid control.cpu_scope: {ctrl.cpu_scope}")
    if ctrl.memory_scope not in {"host", "container", "max"}:
        raise ConfigError(f"Invalid control.memory_scope: {ctrl.memory_scope}")
    if ctrl.log_level.upper() not in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
        raise ConfigError(f"Invalid control.log_level: {ctrl.log_level}")


def _validate_percent_pair(name: str, resume_max: float, stop_min: float) -> None:
    if not (0.0 <= resume_max < stop_min <= 100.0):
        raise ConfigError(
            f"Invalid {name} thresholds: require 0 <= {name}_resume_max < {name}_stop_min <= 100"
        )
