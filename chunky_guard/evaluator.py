"""Threshold evaluation with hysteresis, critical stop, and failure safety."""

from __future__ import annotations

from .config import GuardConfig
from .models import EvaluationResult, MetricsSnapshot


def evaluate_metrics(metrics: MetricsSnapshot, config: GuardConfig) -> EvaluationResult:
    """Evaluate metrics against stop (OR) and resume (AND) conditions.

    Never treats missing or failed metrics as healthy values.
    """
    th = config.thresholds
    ctrl = config.control

    missing: list[str] = []
    if metrics.effective_cpu_percent is None:
        missing.append("cpu")
    if metrics.effective_mem_used_percent is None:
        missing.append("memory")
    if metrics.host_iowait_percent is None:
        missing.append("iowait")
    if metrics.storage_free_percent is None:
        missing.append("storage")
    if not metrics.server_running:
        missing.append("server_stopped")
    elif not metrics.rcon_ok:
        missing.append("rcon")
    if metrics.tps is None:
        missing.append("tps")
    if metrics.online_players is None:
        missing.append("online_players")

    breached_stop: list[str] = []
    blocking_resume: list[str] = []
    critical_stop = False

    # Critical storage checks always evaluate even if RCON failed, so disk exhaustion stops ASAP.
    if metrics.storage_free_percent is not None:
        if metrics.storage_free_percent <= th.storage_free_stop_max:
            msg = f"storage_free={metrics.storage_free_percent:.1f}%<={th.storage_free_stop_max:.1f}%"
            breached_stop.append(msg)
            blocking_resume.append(msg)
            critical_stop = True
        elif metrics.storage_free_percent < th.storage_free_resume_min:
            blocking_resume.append(
                f"storage_free={metrics.storage_free_percent:.1f}%<{th.storage_free_resume_min:.1f}%"
            )

    if metrics.effective_cpu_percent is not None:
        if metrics.effective_cpu_percent >= th.cpu_stop_min:
            msg = f"cpu={metrics.effective_cpu_percent:.1f}%>={th.cpu_stop_min:.1f}%"
            breached_stop.append(msg)
            blocking_resume.append(msg)
        elif metrics.effective_cpu_percent > th.cpu_resume_max:
            blocking_resume.append(
                f"cpu={metrics.effective_cpu_percent:.1f}%>{th.cpu_resume_max:.1f}%"
            )

    if metrics.effective_mem_used_percent is not None:
        if metrics.effective_mem_used_percent >= th.mem_stop_min:
            msg = f"mem={metrics.effective_mem_used_percent:.1f}%>={th.mem_stop_min:.1f}%"
            breached_stop.append(msg)
            blocking_resume.append(msg)
        elif metrics.effective_mem_used_percent > th.mem_resume_max:
            blocking_resume.append(
                f"mem={metrics.effective_mem_used_percent:.1f}%>{th.mem_resume_max:.1f}%"
            )

    if metrics.host_iowait_percent is not None:
        if metrics.host_iowait_percent >= th.iowait_stop_min:
            msg = f"iowait={metrics.host_iowait_percent:.1f}%>={th.iowait_stop_min:.1f}%"
            breached_stop.append(msg)
            blocking_resume.append(msg)
        elif metrics.host_iowait_percent > th.iowait_resume_max:
            blocking_resume.append(
                f"iowait={metrics.host_iowait_percent:.1f}%>{th.iowait_resume_max:.1f}%"
            )

    if metrics.tps is not None:
        if metrics.tps < th.tps_stop_below:
            msg = f"tps={metrics.tps:.2f}<{th.tps_stop_below:.2f}"
            breached_stop.append(msg)
            blocking_resume.append(msg)
        elif metrics.tps < th.tps_resume_min:
            blocking_resume.append(f"tps={metrics.tps:.2f}<{th.tps_resume_min:.2f}")

    if metrics.mspt is not None:
        if metrics.mspt >= th.mspt_stop_min:
            msg = f"mspt={metrics.mspt:.1f}ms>={th.mspt_stop_min:.1f}ms"
            breached_stop.append(msg)
            blocking_resume.append(msg)
        elif metrics.mspt > th.mspt_resume_max:
            blocking_resume.append(f"mspt={metrics.mspt:.1f}ms>{th.mspt_resume_max:.1f}ms")

    if metrics.online_players is not None:
        if ctrl.pause_when_players_online and metrics.online_players > 0:
            msg = f"players_online={metrics.online_players}>0(pause_mode)"
            breached_stop.append(msg)
            blocking_resume.append(msg)
        elif ctrl.max_online_players is not None and metrics.online_players > ctrl.max_online_players:
            msg = f"players_online={metrics.online_players}>{ctrl.max_online_players}"
            breached_stop.append(msg)
            blocking_resume.append(msg)

    collection_failed = bool(missing) or bool(
        [e for e in metrics.errors if not e.startswith("tps_unavailable")]
    )
    if missing:
        blocking_resume.extend(f"missing:{m}" for m in missing)

    stop_triggered = bool(breached_stop)
    resume_eligible = (not collection_failed) and (not stop_triggered) and (not blocking_resume)

    if breached_stop:
        reason = "; ".join(breached_stop)
    elif collection_failed:
        reason = "metrics_unavailable: " + ", ".join(missing or metrics.errors)
    elif blocking_resume:
        reason = "hysteresis_hold: " + "; ".join(blocking_resume)
    else:
        reason = "all_metrics_within_resume_thresholds"

    return EvaluationResult(
        stop_triggered=stop_triggered,
        critical_stop=critical_stop,
        resume_eligible=resume_eligible,
        breached_stop_items=breached_stop,
        blocking_resume_items=blocking_resume,
        collection_failed=collection_failed,
        reason=reason,
    )
