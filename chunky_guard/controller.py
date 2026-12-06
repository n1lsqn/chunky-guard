"""Core state machine and operational actions for chunky_guard."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Any

from .adapters import (
    detect_recent_chunky_finishes,
    send_chunky_continue,
    send_chunky_pause,
)
from .config import GuardConfig, validate_config
from .evaluator import evaluate_metrics
from .metrics import collect_metrics
from .models import EvaluationResult, GuardState, GuardStatus, MetricsSnapshot
from .rcon import CommandRunner, RconError, create_rcon_client
from .state import acquire_lock, load_state, save_state

LOGGER = logging.getLogger("chunky_guard")


@dataclass(frozen=True)
class TickOutcome:
    """Structured result of a single guard evaluation cycle."""

    state: GuardState
    metrics: MetricsSnapshot
    evaluation: EvaluationResult
    actions_taken: list[str]
    dry_run: bool


def _resumable_worlds(metrics: MetricsSnapshot, state: GuardState) -> list[str]:
    """Return worlds that have a non-cancelled Chunky save file on disk."""
    saved_map = {t.world: t for t in metrics.saved_tasks if not t.cancelled}
    if not saved_map:
        return []
    if state.tracked_worlds:
        matched = [w for w in state.tracked_worlds if w in saved_map]
        if matched:
            return matched
    return sorted(saved_map.keys())


def _apply_server_restart_recovery(
    state: GuardState,
    metrics: MetricsSnapshot,
    actions: list[str],
) -> bool:
    """Handle server restart detection. Returns True if a restart occurred."""
    if not metrics.server_instance_id:
        return False
    if state.last_server_instance_id is None:
        state.last_server_instance_id = metrics.server_instance_id
        return False
    if state.last_server_instance_id == metrics.server_instance_id:
        return False

    prev_id = state.last_server_instance_id
    state.last_server_instance_id = metrics.server_instance_id
    actions.append(f"server_restart_detected:{prev_id}->{metrics.server_instance_id}")
    LOGGER.warning(
        "Minecraft server restart detected (instance %s -> %s); previous state=%s",
        prev_id,
        metrics.server_instance_id,
        state.status.value,
    )

    if state.status == GuardStatus.ERROR and state.last_reason == "state_file_corrupted":
        return True

    effective_prev = state.pre_error_status if state.status == GuardStatus.ERROR else state.status

    if effective_prev == GuardStatus.PAUSED_BY_ADMIN:
        state.status = GuardStatus.PAUSED_BY_ADMIN
        state.pre_error_status = None
        state.last_reason = "preserved_admin_pause_after_restart"
        return True

    if effective_prev == GuardStatus.COMPLETED:
        state.status = GuardStatus.COMPLETED
        state.pre_error_status = None
        state.last_reason = "preserved_completed_after_restart"
        return True

    if effective_prev == GuardStatus.DISABLED or not state.enabled:
        state.status = GuardStatus.DISABLED
        state.pre_error_status = None
        state.last_reason = "preserved_disabled_after_restart"
        return True

    # Recoverable prior state (RUNNING / PAUSED_BY_LOAD / COOLDOWN)
    state.pre_error_status = None
    state.stop_breach_count = 0
    state.resume_ok_count = 0
    if metrics.active_tasks:
        state.status = GuardStatus.RUNNING
        state.tracked_worlds = [t.world for t in metrics.active_tasks]
        state.last_reason = "resumed_running_after_restart"
    elif _resumable_worlds(metrics, state):
        state.status = GuardStatus.PAUSED_BY_LOAD
        state.last_reason = "restored_paused_after_restart"
    else:
        state.status = GuardStatus.COMPLETED
        state.idle_detail = "no_resumable_task_after_restart"
        state.last_reason = "no_resumable_task_after_restart"
    return True


def _recover_from_transient_error(
    state: GuardState,
    metrics: MetricsSnapshot,
    config: GuardConfig,
    actions: list[str],
) -> None:
    """Restore state once transient collection/RCON errors clear."""
    if state.status != GuardStatus.ERROR:
        return
    if state.last_reason == "state_file_corrupted":
        # Never auto-resume when persisted state was corrupted.
        return

    prior = state.pre_error_status
    state.pre_error_status = None
    state.last_error = None
    actions.append(f"recovered_from_error:prior={prior.value if prior else 'unknown'}")

    if not state.enabled or not config.control.enabled:
        state.status = GuardStatus.DISABLED
        state.last_reason = "disabled"
        return

    if prior == GuardStatus.PAUSED_BY_ADMIN:
        state.status = GuardStatus.PAUSED_BY_ADMIN
        state.last_reason = "restored_admin_pause_after_error"
    elif prior == GuardStatus.COMPLETED:
        state.status = GuardStatus.COMPLETED
        state.last_reason = "restored_completed_after_error"
    elif prior in (GuardStatus.RUNNING, GuardStatus.PAUSED_BY_LOAD, GuardStatus.COOLDOWN):
        if metrics.active_tasks:
            state.status = GuardStatus.RUNNING
            state.last_reason = "restored_running_after_error"
        elif _resumable_worlds(metrics, state):
            state.status = GuardStatus.PAUSED_BY_LOAD
            state.stop_breach_count = 0
            state.resume_ok_count = 0
            state.last_reason = "restored_paused_after_error"
        else:
            state.status = GuardStatus.COMPLETED
            state.idle_detail = "no_resumable_task"
            state.last_reason = "no_resumable_task"
    else:
        # Unknown prior status -> fail safe, never auto-resume
        if metrics.active_tasks:
            state.status = GuardStatus.RUNNING
            state.last_reason = "observed_running_after_error"
        elif _resumable_worlds(metrics, state):
            state.status = GuardStatus.PAUSED_BY_ADMIN
            state.last_reason = "unknown_prior_state_fail_safe"
        else:
            state.status = GuardStatus.COMPLETED
            state.idle_detail = "no_resumable_task"
            state.last_reason = "no_resumable_task"


def _sync_with_observed_chunky_state(
    state: GuardState,
    metrics: MetricsSnapshot,
    config: GuardConfig,
    actions: list[str],
) -> None:
    """Synchronize guard state with actual Chunky task activity."""
    active_worlds = [t.world for t in metrics.active_tasks]
    resumable = _resumable_worlds(metrics, state)

    if active_worlds:
        state.tracked_worlds = active_worlds
        state.idle_detail = "active"
        if state.status != GuardStatus.RUNNING:
            LOGGER.info(
                "Detected active Chunky tasks (%s) while guard state was %s; syncing to RUNNING.",
                ",".join(active_worlds),
                state.status.value,
            )
            actions.append(f"synced_external_running:{state.status.value}->RUNNING")
            state.status = GuardStatus.RUNNING
            state.stop_breach_count = 0
            state.resume_ok_count = 0
            state.last_reason = "synced_active_chunky_task"
        return

    # No active tasks currently running in Chunky.
    if state.status == GuardStatus.RUNNING:
        finished = detect_recent_chunky_finishes(config.runtime.latest_log_path)
        if any(w in finished for w in state.tracked_worlds) or (
            finished and not resumable
        ):
            state.status = GuardStatus.COMPLETED
            state.idle_detail = "task_finished"
            state.stop_breach_count = 0
            state.resume_ok_count = 0
            state.last_reason = "chunky_task_completed"
            actions.append("detected_task_completion")
            LOGGER.info("Chunky generation task finished for %s.", ",".join(sorted(finished)))
        elif resumable:
            # Stopped unexpectedly during same server session -> treat as external admin pause!
            state.status = GuardStatus.PAUSED_BY_ADMIN
            state.stop_breach_count = 0
            state.resume_ok_count = 0
            state.last_reason = "external_manual_pause_detected"
            actions.append("detected_external_pause->PAUSED_BY_ADMIN")
            LOGGER.warning(
                "Chunky task stopped without guard command; treating as PAUSED_BY_ADMIN to prevent unwanted auto-resume."
            )
        else:
            state.status = GuardStatus.COMPLETED
            state.idle_detail = "cancelled_or_removed"
            state.stop_breach_count = 0
            state.resume_ok_count = 0
            state.last_reason = "task_cancelled_or_finished"
            actions.append("detected_no_resumable_task->COMPLETED")
    elif state.status in (GuardStatus.PAUSED_BY_LOAD, GuardStatus.COOLDOWN):
        if not resumable:
            state.status = GuardStatus.COMPLETED
            state.idle_detail = "cancelled_or_removed"
            state.stop_breach_count = 0
            state.resume_ok_count = 0
            state.last_reason = "saved_task_missing_or_cancelled"
            actions.append("saved_task_gone->COMPLETED")


def _send_pause_safely(
    runner: CommandRunner | None,
    metrics: MetricsSnapshot,
    worlds: list[str] | None,
    dry_run: bool,
    actions: list[str],
) -> tuple[bool, str | None]:
    if dry_run:
        actions.append(f"dry_run:chunky_pause({worlds or ['all']})")
        return True, None
    if runner is None or not metrics.rcon_ok:
        msg = "Cannot send 'chunky pause': RCON unavailable."
        LOGGER.error(msg)
        actions.append("pause_failed_rcon_unavailable")
        return False, msg
    try:
        responses = send_chunky_pause(runner, worlds)
        actions.append("sent:chunky_pause:" + "|".join(responses))
        LOGGER.info("Sent chunky pause -> %s", "; ".join(responses))
        return True, None
    except RconError as exc:
        msg = f"Failed to send 'chunky pause': {exc}"
        LOGGER.error(msg)
        actions.append("pause_failed_rcon_error")
        return False, msg


def _send_continue_safely(
    runner: CommandRunner | None,
    worlds: list[str],
    dry_run: bool,
    actions: list[str],
) -> tuple[bool, str | None]:
    if not worlds:
        actions.append("skip_continue_no_resumable_worlds")
        return False, "No resumable Chunky task found."
    if dry_run:
        actions.append(f"dry_run:chunky_continue({worlds})")
        return True, None
    if runner is None:
        msg = "Cannot send 'chunky continue': RCON client unavailable."
        LOGGER.error(msg)
        return False, msg
    try:
        responses = send_chunky_continue(runner, worlds)
        actions.append("sent:chunky_continue:" + "|".join(responses))
        LOGGER.info("Sent chunky continue -> %s", "; ".join(responses))
        return True, None
    except RconError as exc:
        msg = f"Failed to send 'chunky continue': {exc}"
        LOGGER.error(msg)
        return False, msg


def run_tick(
    config: GuardConfig,
    runner: CommandRunner | None = None,
    dry_run_override: bool = False,
    now_fn: Any = time.time,
) -> TickOutcome:
    """Execute one monitoring & control tick safely under an exclusive lock."""
    validate_config(config)
    dry_run = dry_run_override or config.control.dry_run

    with acquire_lock(config.runtime.lock_file):
        state, corrupt_msg = load_state(
            config.runtime.state_file, default_cooldown=config.control.cooldown_seconds
        )
        if corrupt_msg:
            LOGGER.error(corrupt_msg)

        if runner is None and config.rcon:
            try:
                runner = create_rcon_client(config.rcon)
            except Exception as exc:
                LOGGER.error("Failed to create RCON client: %s", exc)
                runner = None

        metrics = collect_metrics(config, runner, prev_cpu_sample=state.last_cpu_sample)
        evaluation = evaluate_metrics(metrics, config)
        now = float(now_fn())
        actions: list[str] = []

        if metrics.new_cpu_sample is not None:
            state.last_cpu_sample = metrics.new_cpu_sample
        state.last_metrics = metrics.to_summary_dict()
        state.last_updated_at = now

        prev_status = state.status
        prev_stop_cnt = state.stop_breach_count
        prev_res_cnt = state.resume_ok_count

        # 1. Check disabled state first
        if not state.enabled or not config.control.enabled:
            state.status = GuardStatus.DISABLED
            state.last_reason = "auto_control_disabled"
            if not dry_run:
                save_state(config.runtime.state_file, state)
            return TickOutcome(state=state, metrics=metrics, evaluation=evaluation, actions_taken=actions, dry_run=dry_run)

        # 2. Check corrupted state lock (fail-safe until admin intervention)
        if state.status == GuardStatus.ERROR and state.last_reason == "state_file_corrupted":
            if metrics.active_tasks and evaluation.stop_triggered:
                _send_pause_safely(runner, metrics, None, dry_run, actions)
            if not dry_run:
                save_state(config.runtime.state_file, state)
            return TickOutcome(state=state, metrics=metrics, evaluation=evaluation, actions_taken=actions, dry_run=dry_run)

        # 3. Check server restart
        _apply_server_restart_recovery(state, metrics, actions)

        # 4. Handle metric/RCON collection failures safely
        if evaluation.collection_failed:
            if state.status != GuardStatus.ERROR:
                state.pre_error_status = state.status
            state.status = GuardStatus.ERROR
            state.stop_breach_count = 0
            state.resume_ok_count = 0
            state.last_error = "; ".join(metrics.errors) or evaluation.reason
            state.last_reason = evaluation.reason

            if metrics.active_tasks or state.pre_error_status == GuardStatus.RUNNING:
                _, pause_err = _send_pause_safely(runner, metrics, None, dry_run, actions)
                if pause_err:
                    state.last_error = f"{state.last_error}; {pause_err}"

            LOGGER.error(
                "Metrics/RCON error (%s); auto-resume suppressed. Errors: %s",
                state.last_reason,
                state.last_error,
            )
            if not dry_run:
                save_state(config.runtime.state_file, state)
            return TickOutcome(state=state, metrics=metrics, evaluation=evaluation, actions_taken=actions, dry_run=dry_run)

        # 5. Recover from transient errors & sync with observed Chunky state
        _recover_from_transient_error(state, metrics, config, actions)
        _sync_with_observed_chunky_state(state, metrics, config, actions)

        # 6. Apply load control state machine
        ctrl = config.control
        resumable = _resumable_worlds(metrics, state)

        if state.status == GuardStatus.RUNNING:
            if (
                state.last_resumed_at > 0
                and (now - state.last_resumed_at) >= ctrl.flap_window_seconds
                and not evaluation.stop_triggered
                and state.flap_count > 0
            ):
                state.flap_count = 0
                state.current_cooldown_seconds = ctrl.cooldown_seconds

            if evaluation.stop_triggered:
                state.stop_breach_count += 1
                state.resume_ok_count = 0
                if evaluation.critical_stop or state.stop_breach_count >= ctrl.consecutive_stop_count:
                    if state.last_resumed_at > 0 and (now - state.last_resumed_at) < ctrl.flap_window_seconds:
                        state.flap_count += 1
                        cooldown_sec = min(
                            ctrl.cooldown_seconds * (2 ** state.flap_count),
                            ctrl.max_cooldown_seconds,
                        )
                    else:
                        cooldown_sec = ctrl.cooldown_seconds

                    ok, pause_err = _send_pause_safely(
                        runner, metrics, state.tracked_worlds or None, dry_run, actions
                    )
                    if ok:
                        state.status = GuardStatus.COOLDOWN
                        state.cooldown_until = now + cooldown_sec
                        state.current_cooldown_seconds = cooldown_sec
                        state.last_paused_at = now
                        state.stop_breach_count = 0
                        state.last_reason = f"load_stop: {evaluation.reason}"
                    else:
                        state.pre_error_status = GuardStatus.RUNNING
                        state.status = GuardStatus.ERROR
                        state.last_error = pause_err
                        state.last_reason = "pause_command_failed"
                else:
                    state.last_reason = (
                        f"stop_confirming ({state.stop_breach_count}/{ctrl.consecutive_stop_count}): "
                        f"{evaluation.reason}"
                    )
            else:
                state.stop_breach_count = 0
                state.last_reason = "running_healthy"

        elif state.status == GuardStatus.COOLDOWN:
            if now < state.cooldown_until:
                remaining = int(state.cooldown_until - now)
                state.resume_ok_count = 0
                state.last_reason = f"cooldown_remaining_{remaining}s"
            else:
                if evaluation.resume_eligible:
                    state.resume_ok_count += 1
                    if state.resume_ok_count >= ctrl.consecutive_resume_count:
                        ok, cont_err = _send_continue_safely(runner, resumable, dry_run, actions)
                        if ok:
                            state.status = GuardStatus.RUNNING
                            state.last_resumed_at = now
                            state.resume_ok_count = 0
                            state.stop_breach_count = 0
                            state.last_reason = "auto_resumed_after_cooldown"
                        else:
                            state.pre_error_status = GuardStatus.PAUSED_BY_LOAD
                            state.status = GuardStatus.ERROR
                            state.last_error = cont_err
                            state.last_reason = "continue_command_failed"
                    else:
                        state.status = GuardStatus.PAUSED_BY_LOAD
                        state.last_reason = (
                            f"resume_confirming ({state.resume_ok_count}/{ctrl.consecutive_resume_count})"
                        )
                else:
                    state.status = GuardStatus.PAUSED_BY_LOAD
                    state.resume_ok_count = 0
                    state.last_reason = f"awaiting_recovery: {evaluation.reason}"

        elif state.status == GuardStatus.PAUSED_BY_LOAD:
            if not resumable:
                state.status = GuardStatus.COMPLETED
                state.idle_detail = "no_resumable_task"
                state.last_reason = "no_resumable_task"
            elif evaluation.resume_eligible:
                state.resume_ok_count += 1
                if state.resume_ok_count >= ctrl.consecutive_resume_count:
                    ok, cont_err = _send_continue_safely(runner, resumable, dry_run, actions)
                    if ok:
                        state.status = GuardStatus.RUNNING
                        state.last_resumed_at = now
                        state.resume_ok_count = 0
                        state.stop_breach_count = 0
                        state.last_reason = "auto_resumed_after_recovery"
                    else:
                        state.pre_error_status = GuardStatus.PAUSED_BY_LOAD
                        state.status = GuardStatus.ERROR
                        state.last_error = cont_err
                        state.last_reason = "continue_command_failed"
                else:
                    state.last_reason = (
                        f"resume_confirming ({state.resume_ok_count}/{ctrl.consecutive_resume_count})"
                    )
            else:
                state.resume_ok_count = 0
                state.last_reason = f"paused_by_load: {evaluation.reason}"

        # Concise logging: INFO only on meaningful state/counter transitions; DEBUG otherwise
        changed = (
            state.status != prev_status
            or state.stop_breach_count != prev_stop_cnt
            or state.resume_ok_count != prev_res_cnt
            or bool(actions)
        )
        log_fn = LOGGER.info if changed else LOGGER.debug
        log_fn(
            "status=%s cpu=%.1f%% mem=%.1f%% iowait=%.1f%% disk_free=%.1f%% tps=%s mspt=%s players=%s reason=%s",
            state.status.value,
            metrics.effective_cpu_percent or -1.0,
            metrics.effective_mem_used_percent or -1.0,
            metrics.host_iowait_percent or -1.0,
            metrics.storage_free_percent or -1.0,
            f"{metrics.tps:.2f}" if metrics.tps is not None else "N/A",
            f"{metrics.mspt:.1f}ms" if metrics.mspt is not None else "N/A",
            metrics.online_players if metrics.online_players is not None else "N/A",
            state.last_reason,
        )

        if not dry_run:
            save_state(config.runtime.state_file, state)

        return TickOutcome(
            state=state,
            metrics=metrics,
            evaluation=evaluation,
            actions_taken=actions,
            dry_run=dry_run,
        )


def admin_enable(config: GuardConfig) -> GuardState:
    """Enable automatic control and restore safe non-running state."""
    validate_config(config)
    with acquire_lock(config.runtime.lock_file):
        state, _ = load_state(
            config.runtime.state_file, default_cooldown=config.control.cooldown_seconds
        )
        state.enabled = True
        if state.status in (GuardStatus.DISABLED, GuardStatus.ERROR):
            state.status = GuardStatus.PAUSED_BY_LOAD if state.tracked_worlds else GuardStatus.COMPLETED
            state.pre_error_status = None
            state.last_error = None
        state.stop_breach_count = 0
        state.resume_ok_count = 0
        state.last_updated_at = time.time()
        state.last_reason = "enabled_by_admin"
        save_state(config.runtime.state_file, state)
        return state


def admin_disable(config: GuardConfig) -> GuardState:
    """Disable automatic control without altering Chunky tasks."""
    validate_config(config)
    with acquire_lock(config.runtime.lock_file):
        state, _ = load_state(
            config.runtime.state_file, default_cooldown=config.control.cooldown_seconds
        )
        state.enabled = False
        state.status = GuardStatus.DISABLED
        state.stop_breach_count = 0
        state.resume_ok_count = 0
        state.last_updated_at = time.time()
        state.last_reason = "disabled_by_admin"
        save_state(config.runtime.state_file, state)
        return state


def admin_pause(config: GuardConfig, runner: CommandRunner | None = None) -> tuple[GuardState, list[str]]:
    """Manually pause Chunky and lock state to PAUSED_BY_ADMIN."""
    validate_config(config)
    with acquire_lock(config.runtime.lock_file):
        state, _ = load_state(
            config.runtime.state_file, default_cooldown=config.control.cooldown_seconds
        )
        if runner is None:
            runner = create_rcon_client(config.rcon)
        worlds = None if "*" in config.runtime.target_worlds else config.runtime.target_worlds
        responses = send_chunky_pause(runner, worlds)
        state.status = GuardStatus.PAUSED_BY_ADMIN
        state.pre_error_status = None
        state.last_error = None
        state.stop_breach_count = 0
        state.resume_ok_count = 0
        state.last_paused_at = time.time()
        state.last_updated_at = state.last_paused_at
        state.last_reason = "paused_by_admin_command"
        save_state(config.runtime.state_file, state)
        return state, responses


def admin_continue(config: GuardConfig, runner: CommandRunner | None = None) -> tuple[GuardState, list[str]]:
    """Manually resume saved Chunky tasks via RCON."""
    validate_config(config)
    with acquire_lock(config.runtime.lock_file):
        state, _ = load_state(
            config.runtime.state_file, default_cooldown=config.control.cooldown_seconds
        )
        if runner is None:
            runner = create_rcon_client(config.rcon)
        metrics = collect_metrics(config, runner, prev_cpu_sample=state.last_cpu_sample)
        resumable = _resumable_worlds(metrics, state)
        if not resumable:
            raise RuntimeError("No resumable (non-cancelled) Chunky task found to continue.")
        responses = send_chunky_continue(runner, resumable)
        state.status = GuardStatus.RUNNING
        state.enabled = True
        state.pre_error_status = None
        state.last_error = None
        state.stop_breach_count = 0
        state.resume_ok_count = 0
        state.last_resumed_at = time.time()
        state.last_updated_at = state.last_resumed_at
        state.tracked_worlds = resumable
        state.last_reason = "resumed_by_admin_command"
        save_state(config.runtime.state_file, state)
        return state, responses


def get_live_status(config: GuardConfig, runner: CommandRunner | None = None) -> dict[str, Any]:
    """Read persisted state and live metrics without mutating state or sending control commands."""
    validate_config(config)
    state, corrupt_msg = load_state(
        config.runtime.state_file, default_cooldown=config.control.cooldown_seconds
    )
    if runner is None:
        try:
            runner = create_rcon_client(config.rcon)
        except Exception:
            runner = None
    metrics = collect_metrics(config, runner, prev_cpu_sample=state.last_cpu_sample)
    evaluation = evaluate_metrics(metrics, config)
    return {
        "state": {
            "status": state.status.value,
            "enabled": state.enabled,
            "stop_breach_count": state.stop_breach_count,
            "resume_ok_count": state.resume_ok_count,
            "cooldown_until": state.cooldown_until,
            "current_cooldown_seconds": state.current_cooldown_seconds,
            "flap_count": state.flap_count,
            "tracked_worlds": state.tracked_worlds,
            "last_reason": state.last_reason,
            "last_error": corrupt_msg or state.last_error,
            "last_updated_at": state.last_updated_at,
        },
        "metrics": metrics.to_summary_dict(),
        "evaluation": {
            "stop_triggered": evaluation.stop_triggered,
            "critical_stop": evaluation.critical_stop,
            "resume_eligible": evaluation.resume_eligible,
            "collection_failed": evaluation.collection_failed,
            "breached_stop_items": evaluation.breached_stop_items,
            "blocking_resume_items": evaluation.blocking_resume_items,
            "reason": evaluation.reason,
        },
    }
