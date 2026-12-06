"""Unit tests for the Chunky guard state machine, restarts, and safeguards."""

from __future__ import annotations

import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from chunky_guard.config import ControlConfig, GuardConfig, RconConfig, RuntimeConfig, ThresholdsConfig
from chunky_guard.controller import admin_continue, admin_disable, admin_enable, admin_pause, run_tick
from chunky_guard.models import ChunkySavedTask, ChunkyTaskProgress, GuardStatus, MetricsSnapshot
from chunky_guard.rcon import RconConnectionError
from chunky_guard.state import LockBusyError, acquire_lock


class RecordingRunner:
    def __init__(self, fail_pause: bool = False) -> None:
        self.commands: list[str] = []
        self.fail_pause = fail_pause

    def execute(self, command: str) -> str:
        self.commands.append(command)
        if command.startswith("chunky pause"):
            if self.fail_pause:
                raise RconConnectionError("timeout")
            return "[Chunky] Task paused for minecraft:overworld."
        if command.startswith("chunky continue"):
            return "[Chunky] Task continuing for minecraft:overworld."
        return ""


class StateMachineTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.tasks_dir = root / "tasks"
        (self.tasks_dir / "minecraft").mkdir(parents=True)
        self.log_path = root / "latest.log"
        self.log_path.write_text("", encoding="utf-8")
        self.state_file = root / "state.json"
        self.lock_file = root / "guard.lock"
        self.cfg = GuardConfig(
            rcon=RconConfig(mode="tcp", password_env_file="", password_env_var=""),
            runtime=RuntimeConfig(
                mode="local",
                world_path=str(root),
                chunky_tasks_dir=str(self.tasks_dir),
                latest_log_path=str(self.log_path),
                state_file=str(self.state_file),
                lock_file=str(self.lock_file),
            ),
            thresholds=ThresholdsConfig(),
            control=ControlConfig(
                consecutive_stop_count=2,
                consecutive_resume_count=3,
                cooldown_seconds=120,
                max_cooldown_seconds=600,
                flap_window_seconds=300,
            ),
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _snap(
        self,
        *,
        cpu: float = 20.0,
        mem: float = 40.0,
        iowait: float = 1.0,
        disk_free: float = 50.0,
        tps: float = 20.0,
        mspt: float = 10.0,
        players: int = 0,
        active: bool = False,
        saved_cancelled: bool | None = False,
        instance_id: str = "boot-1",
        rcon_ok: bool = True,
        server_running: bool = True,
        errors: list[str] | None = None,
    ) -> MetricsSnapshot:
        active_list = (
            [
                ChunkyTaskProgress(
                    world="minecraft:overworld",
                    processed_chunks=100,
                    percent=10.0,
                    eta="0:10:00",
                    rate_cps=10.0,
                )
            ]
            if active
            else []
        )
        saved_list = (
            [
                ChunkySavedTask(
                    world="minecraft:overworld",
                    file_path=str(self.tasks_dir / "minecraft/overworld.properties"),
                    cancelled=saved_cancelled,
                )
            ]
            if saved_cancelled is not None
            else []
        )
        return MetricsSnapshot(
            timestamp=1000.0,
            host_cpu_percent=cpu,
            host_iowait_percent=iowait,
            host_mem_used_percent=mem,
            effective_cpu_percent=cpu,
            effective_mem_used_percent=mem,
            storage_free_percent=disk_free,
            tps=tps if rcon_ok else None,
            mspt=mspt if rcon_ok else None,
            online_players=players if rcon_ok else None,
            server_running=server_running,
            rcon_ok=rcon_ok,
            server_instance_id=instance_id,
            active_tasks=active_list,
            saved_tasks=saved_list,
            errors=list(errors or []),
        )

    def test_consecutive_stop_cooldown_backoff_and_resume(self) -> None:
        runner = RecordingRunner()
        clock = [1000.0]

        def now_fn() -> float:
            return clock[0]

        with patch("chunky_guard.controller.collect_metrics") as mock_collect:
            # Running healthy initially
            mock_collect.return_value = self._snap(cpu=20.0, active=True)
            out = run_tick(self.cfg, runner=runner, now_fn=now_fn)
            self.assertEqual(out.state.status, GuardStatus.RUNNING)

            # High load 1st time -> still running (confirming 1/2)
            clock[0] += 30
            mock_collect.return_value = self._snap(cpu=85.0, active=True)
            out = run_tick(self.cfg, runner=runner, now_fn=now_fn)
            self.assertEqual(out.state.status, GuardStatus.RUNNING)
            self.assertEqual(out.state.stop_breach_count, 1)
            self.assertEqual(runner.commands, [])

            # High load 2nd time -> pauses and enters COOLDOWN (120s)
            clock[0] += 30
            out = run_tick(self.cfg, runner=runner, now_fn=now_fn)
            self.assertEqual(out.state.status, GuardStatus.COOLDOWN)
            self.assertEqual(runner.commands, ["chunky pause minecraft:overworld"])

            # Still in cooldown even if load drops
            clock[0] += 60
            mock_collect.return_value = self._snap(cpu=20.0, active=False, saved_cancelled=False)
            out = run_tick(self.cfg, runner=runner, now_fn=now_fn)
            self.assertEqual(out.state.status, GuardStatus.COOLDOWN)

            # Cooldown expired -> needs 3 consecutive healthy checks
            clock[0] += 70  # 130s since pause
            out = run_tick(self.cfg, runner=runner, now_fn=now_fn)
            self.assertEqual(out.state.status, GuardStatus.PAUSED_BY_LOAD)
            self.assertEqual(out.state.resume_ok_count, 1)

            clock[0] += 30
            out = run_tick(self.cfg, runner=runner, now_fn=now_fn)
            self.assertEqual(out.state.resume_ok_count, 2)

            clock[0] += 30
            out = run_tick(self.cfg, runner=runner, now_fn=now_fn)
            self.assertEqual(out.state.status, GuardStatus.RUNNING)
            self.assertEqual(
                runner.commands,
                ["chunky pause minecraft:overworld", "chunky continue minecraft:overworld"],
            )

            # Quick re-spike within flap_window -> cooldown doubles to 240s
            clock[0] += 30
            mock_collect.return_value = self._snap(cpu=90.0, active=True)
            run_tick(self.cfg, runner=runner, now_fn=now_fn)
            clock[0] += 30
            out = run_tick(self.cfg, runner=runner, now_fn=now_fn)
            self.assertEqual(out.state.status, GuardStatus.COOLDOWN)
            self.assertEqual(out.state.flap_count, 1)
            self.assertEqual(out.state.current_cooldown_seconds, 240)

    def test_critical_storage_stops_immediately(self) -> None:
        runner = RecordingRunner()
        with patch("chunky_guard.controller.collect_metrics") as mock_collect:
            mock_collect.return_value = self._snap(cpu=20.0, disk_free=9.5, active=True)
            out = run_tick(self.cfg, runner=runner)
            self.assertEqual(out.state.status, GuardStatus.COOLDOWN)
            self.assertEqual(runner.commands, ["chunky pause minecraft:overworld"])

    def test_admin_pause_never_auto_resumes_even_after_restart(self) -> None:
        runner = RecordingRunner()
        with patch("chunky_guard.controller.collect_metrics") as mock_collect:
            st, _ = admin_pause(self.cfg, runner=runner)
            self.assertEqual(st.status, GuardStatus.PAUSED_BY_ADMIN)

            mock_collect.return_value = self._snap(cpu=10.0, active=False, saved_cancelled=False, instance_id="boot-1")
            for _ in range(5):
                out = run_tick(self.cfg, runner=runner)
                self.assertEqual(out.state.status, GuardStatus.PAUSED_BY_ADMIN)

            # Server restarts -> still PAUSED_BY_ADMIN
            mock_collect.return_value = self._snap(cpu=10.0, active=False, saved_cancelled=False, instance_id="boot-2")
            for _ in range(5):
                out = run_tick(self.cfg, runner=runner)
                self.assertEqual(out.state.status, GuardStatus.PAUSED_BY_ADMIN)

            self.assertEqual(runner.commands, ["chunky pause"])

    def test_external_pause_detected_as_admin_pause(self) -> None:
        runner = RecordingRunner()
        with patch("chunky_guard.controller.collect_metrics") as mock_collect:
            mock_collect.return_value = self._snap(cpu=20.0, active=True, instance_id="boot-1")
            run_tick(self.cfg, runner=runner)

            # Stops in same server instance without guard pausing & without finish log -> external pause
            mock_collect.return_value = self._snap(cpu=20.0, active=False, saved_cancelled=False, instance_id="boot-1")
            out = run_tick(self.cfg, runner=runner)
            self.assertEqual(out.state.status, GuardStatus.PAUSED_BY_ADMIN)

    def test_completed_and_unregistered_tasks_never_started(self) -> None:
        runner = RecordingRunner()
        with patch("chunky_guard.controller.collect_metrics") as mock_collect:
            mock_collect.return_value = self._snap(cpu=10.0, active=True)
            run_tick(self.cfg, runner=runner)

            self.log_path.write_text("[Chunky] Task finished for minecraft:overworld.\n", encoding="utf-8")
            mock_collect.return_value = self._snap(cpu=10.0, active=False, saved_cancelled=True)
            for _ in range(5):
                out = run_tick(self.cfg, runner=runner)
                self.assertEqual(out.state.status, GuardStatus.COMPLETED)
            self.assertEqual(runner.commands, [])

    def test_server_restart_restores_paused_by_load_and_resumes(self) -> None:
        runner = RecordingRunner()
        with patch("chunky_guard.controller.collect_metrics") as mock_collect:
            mock_collect.return_value = self._snap(cpu=20.0, active=True, instance_id="boot-1")
            run_tick(self.cfg, runner=runner)

            # Server restarted (continueOnRestart=false -> Chunky inactive, saved_cancelled=false)
            mock_collect.return_value = self._snap(cpu=20.0, active=False, saved_cancelled=False, instance_id="boot-2")
            out = run_tick(self.cfg, runner=runner)
            self.assertEqual(out.state.status, GuardStatus.PAUSED_BY_LOAD)
            self.assertEqual(out.state.resume_ok_count, 1)

            run_tick(self.cfg, runner=runner)
            out = run_tick(self.cfg, runner=runner)
            self.assertEqual(out.state.status, GuardStatus.RUNNING)
            self.assertEqual(runner.commands, ["chunky continue minecraft:overworld"])

    def test_rcon_failure_enters_error_and_recovers_safely(self) -> None:
        runner = RecordingRunner()
        with patch("chunky_guard.controller.collect_metrics") as mock_collect:
            mock_collect.return_value = self._snap(cpu=20.0, active=True, instance_id="boot-1")
            run_tick(self.cfg, runner=runner)

            # RCON fails
            mock_collect.return_value = self._snap(
                rcon_ok=False, server_running=True, active=False, errors=["rcon_list_failed: timeout"]
            )
            out = run_tick(self.cfg, runner=runner)
            self.assertEqual(out.state.status, GuardStatus.ERROR)

            # RCON recovers -> restored as PAUSED_BY_LOAD until consecutive healthy checks
            mock_collect.return_value = self._snap(cpu=20.0, active=False, saved_cancelled=False, instance_id="boot-1")
            out = run_tick(self.cfg, runner=runner)
            self.assertEqual(out.state.status, GuardStatus.PAUSED_BY_LOAD)

    def test_corrupted_state_file_fails_safe(self) -> None:
        runner = RecordingRunner()
        self.state_file.write_text("{corrupt-json", encoding="utf-8")
        with patch("chunky_guard.controller.collect_metrics") as mock_collect:
            mock_collect.return_value = self._snap(cpu=10.0, active=False, saved_cancelled=False)
            for _ in range(4):
                out = run_tick(self.cfg, runner=runner)
                self.assertEqual(out.state.status, GuardStatus.ERROR)
            self.assertEqual(runner.commands, [])

    def test_enable_disable_and_lock_exclusivity(self) -> None:
        st = admin_disable(self.cfg)
        self.assertEqual(st.status, GuardStatus.DISABLED)
        st = admin_enable(self.cfg)
        self.assertEqual(st.status, GuardStatus.COMPLETED)

        with acquire_lock(self.lock_file):
            with self.assertRaises(LockBusyError):
                with acquire_lock(self.lock_file):
                    pass

    def test_dry_run_does_not_mutate_state_or_send_commands(self) -> None:
        runner = RecordingRunner()
        with patch("chunky_guard.controller.collect_metrics") as mock_collect:
            mock_collect.return_value = self._snap(cpu=95.0, active=True)
            out = run_tick(self.cfg, runner=runner, dry_run_override=True)
            self.assertTrue(out.dry_run)
            self.assertFalse(self.state_file.exists())
            self.assertEqual(runner.commands, [])

    def test_admin_continue_requires_resumable_task(self) -> None:
        runner = RecordingRunner()
        with patch("chunky_guard.controller.collect_metrics") as mock_collect:
            mock_collect.return_value = self._snap(active=False, saved_cancelled=True)
            with self.assertRaises(RuntimeError):
                admin_continue(self.cfg, runner=runner)

            mock_collect.return_value = self._snap(active=False, saved_cancelled=False)
            st, _ = admin_continue(self.cfg, runner=runner)
            self.assertEqual(st.status, GuardStatus.RUNNING)
            self.assertEqual(runner.commands, ["chunky continue minecraft:overworld"])


if __name__ == "__main__":
    unittest.main()
