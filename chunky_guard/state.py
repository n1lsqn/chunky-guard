"""Atomic state persistence, corruption handling, and single-instance locking."""

from __future__ import annotations

import fcntl
import json
import os
import time
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path
from typing import Iterator

from .models import CpuSample, GuardState, GuardStatus


class LockBusyError(RuntimeError):
    """Raised when another guard invocation already holds the execution lock."""


@contextmanager
def acquire_lock(lock_file: str | Path) -> Iterator[None]:
    """Acquire a non-blocking exclusive flock to prevent overlapping runs."""
    path = Path(lock_file)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+", encoding="utf-8") as fh:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise LockBusyError(f"Another chunky-guard process holds {path}") from exc
        try:
            fh.seek(0)
            fh.truncate()
            fh.write(f"{os.getpid()}\n")
            fh.flush()
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def load_state(state_file: str | Path, default_cooldown: int = 120) -> tuple[GuardState, str | None]:
    """Load persisted GuardState.

    If the state file is corrupted, backs it up and returns a safe ERROR state
    so auto-resume is suppressed until verified.
    """
    path = Path(state_file)
    if not path.exists():
        return GuardState(current_cooldown_seconds=default_cooldown), None

    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("State JSON must be an object")

        status = GuardStatus(raw["status"])
        pre_err_raw = raw.get("pre_error_status")
        pre_err = GuardStatus(pre_err_raw) if pre_err_raw else None

        cpu_raw = raw.get("last_cpu_sample")
        cpu_sample: CpuSample | None = None
        if isinstance(cpu_raw, dict):
            cpu_sample = CpuSample(
                timestamp=float(cpu_raw["timestamp"]),
                total_jiffies=int(cpu_raw["total_jiffies"]),
                idle_jiffies=int(cpu_raw["idle_jiffies"]),
                iowait_jiffies=int(cpu_raw["iowait_jiffies"]),
                container_usage_usec=cpu_raw.get("container_usage_usec"),
                container_cpu_quota_cores=cpu_raw.get("container_cpu_quota_cores"),
            )

        state = GuardState(
            status=status,
            enabled=bool(raw.get("enabled", True)),
            stop_breach_count=int(raw.get("stop_breach_count", 0)),
            resume_ok_count=int(raw.get("resume_ok_count", 0)),
            cooldown_until=float(raw.get("cooldown_until", 0.0)),
            current_cooldown_seconds=int(raw.get("current_cooldown_seconds", default_cooldown)),
            flap_count=int(raw.get("flap_count", 0)),
            last_paused_at=float(raw.get("last_paused_at", 0.0)),
            last_resumed_at=float(raw.get("last_resumed_at", 0.0)),
            last_updated_at=float(raw.get("last_updated_at", 0.0)),
            last_reason=str(raw.get("last_reason", "")),
            last_error=raw.get("last_error"),
            last_server_instance_id=raw.get("last_server_instance_id"),
            pre_error_status=pre_err,
            tracked_worlds=list(raw.get("tracked_worlds", [])),
            idle_detail=str(raw.get("idle_detail", "no_active_task")),
            last_cpu_sample=cpu_sample,
            last_metrics=dict(raw.get("last_metrics", {})),
        )
        return state, None
    except Exception as exc:
        backup_path = path.with_name(f"{path.name}.corrupt.{int(time.time())}")
        try:
            path.rename(backup_path)
            corrupt_msg = f"Corrupted state file backed up to {backup_path}: {exc}"
        except OSError as rename_exc:
            corrupt_msg = f"Corrupted state file (backup failed: {rename_exc}): {exc}"

        safe_state = GuardState(
            status=GuardStatus.ERROR,
            enabled=True,
            current_cooldown_seconds=default_cooldown,
            last_updated_at=time.time(),
            last_reason="state_file_corrupted",
            last_error=corrupt_msg,
        )
        return safe_state, corrupt_msg


def save_state(state_file: str | Path, state: GuardState) -> None:
    """Persist GuardState atomically via temporary file + os.replace."""
    path = Path(state_file)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = asdict(state)
    payload["status"] = state.status.value
    payload["pre_error_status"] = state.pre_error_status.value if state.pre_error_status else None

    tmp_path = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    with tmp_path.open("w", encoding="utf-8") as fh:
        json.dump(payload, fh, indent=2, ensure_ascii=False)
        fh.write("\n")
        fh.flush()
        os.fsync(fh.fileno())
    os.chmod(tmp_path, 0o600)
    os.replace(tmp_path, path)
