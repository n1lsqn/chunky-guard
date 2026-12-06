"""Unit tests for threshold evaluation, hysteresis, and failure handling."""

from __future__ import annotations

import unittest
from pathlib import Path

from chunky_guard.config import load_config
from chunky_guard.evaluator import evaluate_metrics
from chunky_guard.models import MetricsSnapshot


class EvaluatorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.config = load_config((Path(__file__).resolve().parents[1] / "config.example.json"))

    def _healthy_metrics(self, **overrides) -> MetricsSnapshot:
        base = MetricsSnapshot(
            timestamp=1000.0,
            host_cpu_percent=25.0,
            host_iowait_percent=1.0,
            host_mem_used_percent=50.0,
            container_cpu_percent=20.0,
            container_mem_used_percent=45.0,
            effective_cpu_percent=25.0,
            effective_mem_used_percent=50.0,
            storage_free_percent=40.0,
            tps=20.0,
            mspt=12.0,
            online_players=2,
            server_running=True,
            rcon_ok=True,
        )
        for k, v in overrides.items():
            setattr(base, k, v)
        return base

    def test_healthy_metrics_allow_resume_even_with_players_online(self) -> None:
        res = evaluate_metrics(self._healthy_metrics(online_players=3), self.config)
        self.assertFalse(res.stop_triggered)
        self.assertTrue(res.resume_eligible)
        self.assertFalse(res.collection_failed)

    def test_hysteresis_band_holds_without_stop_or_resume(self) -> None:
        # CPU 65% is between resume(50%) and stop(80%)
        res = evaluate_metrics(self._healthy_metrics(effective_cpu_percent=65.0), self.config)
        self.assertFalse(res.stop_triggered)
        self.assertFalse(res.resume_eligible)

    def test_or_stop_triggers_on_any_threshold(self) -> None:
        for field, val in (
            ("effective_cpu_percent", 80.0),
            ("effective_mem_used_percent", 85.0),
            ("tps", 18.9),
            ("mspt", 45.0),
            ("host_iowait_percent", 15.0),
        ):
            res = evaluate_metrics(self._healthy_metrics(**{field: val}), self.config)
            self.assertTrue(res.stop_triggered, f"Expected stop for {field}={val}")
            self.assertFalse(res.critical_stop)

    def test_storage_low_triggers_critical_immediate_stop(self) -> None:
        res = evaluate_metrics(self._healthy_metrics(storage_free_percent=10.0), self.config)
        self.assertTrue(res.stop_triggered)
        self.assertTrue(res.critical_stop)
        self.assertFalse(res.resume_eligible)

    def test_missing_metric_never_counts_as_healthy(self) -> None:
        res = evaluate_metrics(self._healthy_metrics(tps=None), self.config)
        self.assertTrue(res.collection_failed)
        self.assertFalse(res.resume_eligible)

    def test_pause_when_players_online_mode(self) -> None:
        cfg = self.config
        from dataclasses import replace

        cfg = replace(cfg, control=replace(cfg.control, pause_when_players_online=True))
        res = evaluate_metrics(self._healthy_metrics(online_players=1), cfg)
        self.assertTrue(res.stop_triggered)
        self.assertFalse(res.resume_eligible)


if __name__ == "__main__":
    unittest.main()
