"""Host, cgroup v2 container, storage, and Minecraft metrics collection."""

from __future__ import annotations

import os
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from .adapters import (
    matches_target_world,
    parse_chunky_progress,
    parse_list_output,
    query_tps_mspt,
    read_chunky_saved_tasks,
    spark_installed_on_disk,
)
from .config import GuardConfig
from .models import CpuSample, MetricsSnapshot
from .rcon import CommandRunner, RconError


@dataclass(frozen=True)
class ContainerRuntimeInfo:
    """Resolved runtime metadata for Docker-hosted Minecraft servers."""

    running: bool
    container_id: str | None = None
    started_at: str | None = None
    cgroup_dir: Path | None = None
    cpu_quota_cores: float | None = None
    mem_limit_bytes: int | None = None


def _read_proc_stat_jiffies() -> tuple[int, int, int]:
    """Return (total_jiffies, idle_jiffies, iowait_jiffies) from /proc/stat."""
    with open("/proc/stat", "r", encoding="utf-8") as fh:
        for line in fh:
            if line.startswith("cpu "):
                parts = [int(x) for x in line.split()[1:]]
                # user nice system idle iowait irq softirq steal [guest guest_nice]
                total = sum(parts[:8]) if len(parts) >= 8 else sum(parts)
                idle = parts[3] if len(parts) > 3 else 0
                iowait = parts[4] if len(parts) > 4 else 0
                return total, idle, iowait
    raise RuntimeError("Missing aggregate 'cpu ' line in /proc/stat")


def _read_host_meminfo() -> tuple[float, float, float]:
    """Return (used_percent, available_mb, total_mb) from /proc/meminfo."""
    values: dict[str, int] = {}
    with open("/proc/meminfo", "r", encoding="utf-8") as fh:
        for line in fh:
            if ":" not in line:
                continue
            key, rest = line.split(":", 1)
            tokens = rest.strip().split()
            if tokens:
                values[key] = int(tokens[0])  # KiB
    total_kb = values["MemTotal"]
    avail_kb = values.get("MemAvailable", values.get("MemFree", 0))
    used_pct = ((total_kb - avail_kb) / total_kb) * 100.0 if total_kb > 0 else 0.0
    return used_pct, avail_kb / 1024.0, total_kb / 1024.0


def _read_storage_metrics(path: str | Path) -> tuple[float, float, float]:
    """Return (free_percent, free_gb, total_gb) for the filesystem backing `path`."""
    target = Path(path)
    probe = target if target.exists() else target.parent
    st = os.statvfs(probe)
    total_bytes = st.f_blocks * st.f_frsize
    avail_bytes = st.f_bavail * st.f_frsize
    if total_bytes <= 0:
        raise RuntimeError(f"Invalid filesystem size for {probe}")
    free_pct = (avail_bytes / total_bytes) * 100.0
    gib = 1024.0 ** 3
    return free_pct, avail_bytes / gib, total_bytes / gib


def _resolve_cgroup_dir(container_id: str) -> Path | None:
    candidates = [
        Path(f"/sys/fs/cgroup/system.slice/docker-{container_id}.scope"),
        Path(f"/sys/fs/cgroup/docker/{container_id}"),
    ]
    for cand in candidates:
        if cand.is_dir():
            return cand
    return None


def _inspect_docker_container(container_name: str) -> ContainerRuntimeInfo:
    cmd = [
        "docker",
        "inspect",
        "-f",
        "{{.State.Running}}|{{.Id}}|{{.State.StartedAt}}|{{.HostConfig.NanoCpus}}|{{.HostConfig.Memory}}",
        container_name,
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=5, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(f"docker inspect failed: {exc}") from exc

    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout).strip()
        raise RuntimeError(f"docker inspect error for {container_name}: {err}")

    parts = proc.stdout.strip().split("|")
    if len(parts) != 5:
        raise RuntimeError(f"Unexpected docker inspect output: {proc.stdout!r}")

    running = parts[0].lower() == "true"
    cid = parts[1]
    started_at = parts[2]
    nano_cpus = int(parts[3]) if parts[3].isdigit() else 0
    mem_limit = int(parts[4]) if parts[4].isdigit() else 0

    cgroup_dir = _resolve_cgroup_dir(cid) if running else None
    quota_cores = (nano_cpus / 1e9) if nano_cpus > 0 else None
    if quota_cores is None and cgroup_dir is not None:
        cpu_max_file = cgroup_dir / "cpu.max"
        if cpu_max_file.is_file():
            raw = cpu_max_file.read_text(encoding="utf-8").strip().split()
            if len(raw) == 2 and raw[0] != "max" and raw[1].isdigit() and int(raw[1]) > 0:
                quota_cores = int(raw[0]) / int(raw[1])

    return ContainerRuntimeInfo(
        running=running,
        container_id=cid,
        started_at=started_at,
        cgroup_dir=cgroup_dir,
        cpu_quota_cores=quota_cores,
        mem_limit_bytes=mem_limit if mem_limit > 0 else None,
    )


def _read_cgroup_cpu_usage_usec(cgroup_dir: Path | None) -> int | None:
    if cgroup_dir is None:
        return None
    cpu_stat = cgroup_dir / "cpu.stat"
    if not cpu_stat.is_file():
        return None
    for line in cpu_stat.read_text(encoding="utf-8").splitlines():
        if line.startswith("usage_usec "):
            return int(line.split()[1])
    return None


def _read_cgroup_memory(cgroup_dir: Path | None, fallback_limit: int | None) -> tuple[float | None, float | None, float | None]:
    """Return (mem_used_pct, mem_avail_mb, mem_limit_mb) from cgroup v2."""
    if cgroup_dir is None:
        return None, None, None
    cur_file = cgroup_dir / "memory.current"
    max_file = cgroup_dir / "memory.max"
    if not cur_file.is_file():
        return None, None, None
    current = int(cur_file.read_text(encoding="utf-8").strip())
    limit: int | None = fallback_limit
    if max_file.is_file():
        raw_max = max_file.read_text(encoding="utf-8").strip()
        if raw_max != "max" and raw_max.isdigit():
            limit = int(raw_max)
    if not limit or limit <= 0:
        return None, None, None
    # Subtract inactive_file cache when available so page cache does not falsely trigger high mem.
    reclaimable = 0
    stat_file = cgroup_dir / "memory.stat"
    if stat_file.is_file():
        for line in stat_file.read_text(encoding="utf-8").splitlines():
            if line.startswith("inactive_file "):
                reclaimable = int(line.split()[1])
                break
    working_set = max(0, current - reclaimable)
    used_pct = (working_set / limit) * 100.0
    avail_mb = max(0, limit - working_set) / (1024.0 ** 2)
    limit_mb = limit / (1024.0 ** 2)
    return used_pct, avail_mb, limit_mb


def _combine_scope(scope: str, host_val: float | None, container_val: float | None) -> float | None:
    if scope == "host":
        return host_val
    if scope == "container":
        return container_val
    # "max": consider both host and container limits when available
    vals = [v for v in (host_val, container_val) if v is not None]
    return max(vals) if vals else None


def collect_metrics(
    config: GuardConfig,
    runner: CommandRunner | None,
    prev_cpu_sample: CpuSample | None = None,
) -> MetricsSnapshot:
    """Collect host, container, storage, and Minecraft metrics safely."""
    now = time.time()
    snap = MetricsSnapshot(timestamp=now)

    # 1. Container / server runtime inspection
    container_info: ContainerRuntimeInfo | None = None
    if config.runtime.mode == "docker":
        try:
            container_info = _inspect_docker_container(config.runtime.container_name)
            snap.server_running = container_info.running
            snap.server_instance_id = container_info.started_at
        except Exception as exc:
            snap.errors.append(f"container_inspect_failed: {exc}")
    else:
        snap.server_running = True

    # 2. Host & container CPU / iowait (two-point delta)
    try:
        t1, idle1, iowait1 = _read_proc_stat_jiffies()
        c_usec1 = _read_cgroup_cpu_usage_usec(container_info.cgroup_dir if container_info else None)
        c_cores = container_info.cpu_quota_cores if container_info else None

        sample_a = prev_cpu_sample
        sample_b = CpuSample(
            timestamp=now,
            total_jiffies=t1,
            idle_jiffies=idle1,
            iowait_jiffies=iowait1,
            container_usage_usec=c_usec1,
            container_cpu_quota_cores=c_cores,
        )

        if sample_a is None or (sample_b.total_jiffies - sample_a.total_jiffies) <= 0:
            time.sleep(config.runtime.cpu_sample_fallback_seconds)
            now2 = time.time()
            t2, idle2, iowait2 = _read_proc_stat_jiffies()
            c_usec2 = _read_cgroup_cpu_usage_usec(container_info.cgroup_dir if container_info else None)
            sample_a = sample_b
            sample_b = CpuSample(
                timestamp=now2,
                total_jiffies=t2,
                idle_jiffies=idle2,
                iowait_jiffies=iowait2,
                container_usage_usec=c_usec2,
                container_cpu_quota_cores=c_cores,
            )

        snap.new_cpu_sample = sample_b
        dt_jiffies = sample_b.total_jiffies - sample_a.total_jiffies
        if dt_jiffies > 0:
            d_idle = sample_b.idle_jiffies - sample_a.idle_jiffies
            d_iowait = sample_b.iowait_jiffies - sample_a.iowait_jiffies
            snap.host_iowait_percent = max(0.0, min(100.0, (d_iowait / dt_jiffies) * 100.0))
            # idle + iowait are non-busy CPU time in Linux /proc/stat
            snap.host_cpu_percent = max(0.0, min(100.0, ((dt_jiffies - d_idle - d_iowait) / dt_jiffies) * 100.0))
        else:
            snap.errors.append("cpu_delta_zero")

        elapsed_sec = sample_b.timestamp - sample_a.timestamp
        if (
            elapsed_sec > 0
            and sample_a.container_usage_usec is not None
            and sample_b.container_usage_usec is not None
            and sample_b.container_usage_usec >= sample_a.container_usage_usec
        ):
            cores = c_cores or float(os.cpu_count() or 1)
            d_usec = sample_b.container_usage_usec - sample_a.container_usage_usec
            snap.container_cpu_percent = max(0.0, min(100.0, (d_usec / (elapsed_sec * 1_000_000.0 * cores)) * 100.0))
    except Exception as exc:
        snap.errors.append(f"cpu_collect_failed: {exc}")

    # 3. Host & container memory
    try:
        h_pct, h_avail, h_total = _read_host_meminfo()
        snap.host_mem_used_percent = h_pct
        snap.host_mem_available_mb = h_avail
        snap.host_mem_total_mb = h_total
    except Exception as exc:
        snap.errors.append(f"host_mem_collect_failed: {exc}")

    if container_info and container_info.running:
        try:
            c_pct, c_avail, c_limit = _read_cgroup_memory(
                container_info.cgroup_dir, container_info.mem_limit_bytes
            )
            snap.container_mem_used_percent = c_pct
            snap.container_mem_available_mb = c_avail
            snap.container_mem_limit_mb = c_limit
        except Exception as exc:
            snap.errors.append(f"container_mem_collect_failed: {exc}")

    snap.effective_cpu_percent = _combine_scope(
        config.control.cpu_scope, snap.host_cpu_percent, snap.container_cpu_percent
    )
    snap.effective_mem_used_percent = _combine_scope(
        config.control.memory_scope, snap.host_mem_used_percent, snap.container_mem_used_percent
    )

    # 4. World storage free space
    try:
        free_pct, free_gb, total_gb = _read_storage_metrics(config.runtime.world_path)
        snap.storage_free_percent = free_pct
        snap.storage_free_gb = free_gb
        snap.storage_total_gb = total_gb
    except Exception as exc:
        snap.errors.append(f"storage_collect_failed: {exc}")

    # 5. Saved Chunky tasks on disk
    try:
        snap.saved_tasks = read_chunky_saved_tasks(
            config.runtime.chunky_tasks_dir, config.runtime.target_worlds
        )
    except Exception as exc:
        snap.errors.append(f"chunky_tasks_read_failed: {exc}")

    # 6. Minecraft RCON queries (only if server is running and runner is provided)
    if not snap.server_running:
        snap.errors.append("minecraft_server_stopped")
        return snap

    if runner is None:
        snap.errors.append("rcon_client_unavailable")
        return snap

    try:
        list_raw = runner.execute("list")
        count, names = parse_list_output(list_raw)
        snap.online_players = count
        snap.player_names = names
        snap.rcon_ok = True
    except (RconError, ValueError) as exc:
        snap.errors.append(f"rcon_list_failed: {exc}")
        return snap

    try:
        prefer_spark = spark_installed_on_disk(config.runtime.world_path)
        tps, mspt, tps_src = query_tps_mspt(
            runner, server_flavor=config.runtime.server_flavor, prefer_spark=prefer_spark
        )
        snap.tps = tps
        snap.mspt = mspt
        snap.tps_source = tps_src
        if tps is None:
            snap.errors.append("tps_unavailable")
    except RconError as exc:
        snap.errors.append(f"rcon_tps_failed: {exc}")

    try:
        progress_raw = runner.execute("chunky progress")
        parsed_tasks = parse_chunky_progress(progress_raw)
        snap.active_tasks = [
            t for t in parsed_tasks if matches_target_world(t.world, config.runtime.target_worlds)
        ]
    except RconError as exc:
        snap.errors.append(f"rcon_chunky_progress_failed: {exc}")

    return snap
