"""Domain models and state definitions for chunky_guard."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class GuardStatus(str, Enum):
    """Managed lifecycle states for Chunky auto-control."""

    RUNNING = "RUNNING"
    PAUSED_BY_LOAD = "PAUSED_BY_LOAD"
    PAUSED_BY_ADMIN = "PAUSED_BY_ADMIN"
    COOLDOWN = "COOLDOWN"
    COMPLETED = "COMPLETED"
    DISABLED = "DISABLED"
    ERROR = "ERROR"


@dataclass(frozen=True)
class CpuSample:
    """Raw cumulative /proc/stat sample for interval CPU and iowait calculation."""

    timestamp: float
    total_jiffies: int
    idle_jiffies: int
    iowait_jiffies: int
    container_usage_usec: int | None = None
    container_cpu_quota_cores: float | None = None


@dataclass(frozen=True)
class ChunkyTaskProgress:
    """Parsed progress for a single Chunky generation task."""

    world: str
    processed_chunks: int
    percent: float
    eta: str
    rate_cps: float
    current_x: int | None = None
    current_z: int | None = None


@dataclass(frozen=True)
class ChunkySavedTask:
    """Metadata read from Chunky's tasks/<namespace>/<world>.properties."""

    world: str
    file_path: str
    cancelled: bool
    shape: str | None = None
    pattern: str | None = None
    center_x: float | None = None
    center_z: float | None = None
    radius: float | None = None
    chunks: int | None = None
    time_ms: int | None = None


@dataclass
class MetricsSnapshot:
    """Collected host, container, and Minecraft runtime metrics."""

    timestamp: float
    host_cpu_percent: float | None = None
    host_iowait_percent: float | None = None
    host_mem_used_percent: float | None = None
    host_mem_available_mb: float | None = None
    host_mem_total_mb: float | None = None
    container_cpu_percent: float | None = None
    container_mem_used_percent: float | None = None
    container_mem_available_mb: float | None = None
    container_mem_limit_mb: float | None = None
    effective_cpu_percent: float | None = None
    effective_mem_used_percent: float | None = None
    storage_free_percent: float | None = None
    storage_free_gb: float | None = None
    storage_total_gb: float | None = None
    tps: float | None = None
    mspt: float | None = None
    tps_source: str | None = None
    online_players: int | None = None
    player_names: list[str] = field(default_factory=list)
    server_running: bool = False
    rcon_ok: bool = False
    server_instance_id: str | None = None
    active_tasks: list[ChunkyTaskProgress] = field(default_factory=list)
    saved_tasks: list[ChunkySavedTask] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    new_cpu_sample: CpuSample | None = None

    def to_summary_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable summary without raw transient handles."""
        return {
            "timestamp": self.timestamp,
            "host_cpu_percent": _round_opt(self.host_cpu_percent),
            "host_iowait_percent": _round_opt(self.host_iowait_percent),
            "host_mem_used_percent": _round_opt(self.host_mem_used_percent),
            "host_mem_available_mb": _round_opt(self.host_mem_available_mb),
            "container_cpu_percent": _round_opt(self.container_cpu_percent),
            "container_mem_used_percent": _round_opt(self.container_mem_used_percent),
            "effective_cpu_percent": _round_opt(self.effective_cpu_percent),
            "effective_mem_used_percent": _round_opt(self.effective_mem_used_percent),
            "storage_free_percent": _round_opt(self.storage_free_percent),
            "storage_free_gb": _round_opt(self.storage_free_gb),
            "tps": _round_opt(self.tps, 2),
            "mspt": _round_opt(self.mspt, 2),
            "tps_source": self.tps_source,
            "online_players": self.online_players,
            "player_names": self.player_names,
            "server_running": self.server_running,
            "rcon_ok": self.rcon_ok,
            "server_instance_id": self.server_instance_id,
            "active_tasks": [
                {
                    "world": t.world,
                    "processed_chunks": t.processed_chunks,
                    "percent": t.percent,
                    "eta": t.eta,
                    "rate_cps": t.rate_cps,
                }
                for t in self.active_tasks
            ],
            "saved_tasks": [
                {
                    "world": t.world,
                    "cancelled": t.cancelled,
                    "chunks": t.chunks,
                }
                for t in self.saved_tasks
            ],
            "errors": self.errors,
        }


@dataclass(frozen=True)
class EvaluationResult:
    """Result of evaluating current metrics against configured thresholds."""

    stop_triggered: bool
    critical_stop: bool
    resume_eligible: bool
    breached_stop_items: list[str]
    blocking_resume_items: list[str]
    collection_failed: bool
    reason: str


@dataclass
class GuardState:
    """Persisted state of the Chunky guard across timer invocations."""

    status: GuardStatus = GuardStatus.COMPLETED
    enabled: bool = True
    stop_breach_count: int = 0
    resume_ok_count: int = 0
    cooldown_until: float = 0.0
    current_cooldown_seconds: int = 120
    flap_count: int = 0
    last_paused_at: float = 0.0
    last_resumed_at: float = 0.0
    last_updated_at: float = 0.0
    last_reason: str = "initialized"
    last_error: str | None = None
    last_server_instance_id: str | None = None
    pre_error_status: GuardStatus | None = None
    tracked_worlds: list[str] = field(default_factory=list)
    idle_detail: str = "no_active_task"
    last_cpu_sample: CpuSample | None = None
    last_metrics: dict[str, Any] = field(default_factory=dict)


def _round_opt(value: float | None, digits: int = 2) -> float | None:
    return None if value is None else round(value, digits)
