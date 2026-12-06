"""Unit tests for server command adapters and MOD dimension support."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from chunky_guard.adapters import (
    detect_recent_chunky_finishes,
    parse_bukkit_tps_output,
    parse_chunky_progress,
    parse_forge_tps_output,
    parse_list_output,
    parse_paper_mspt_output,
    parse_spark_tps_output,
    query_tps_mspt,
    read_chunky_saved_tasks,
)


class FakeRunner:
    def __init__(self, responses: dict[str, str]) -> None:
        self.responses = responses
        self.calls: list[str] = []

    def execute(self, command: str) -> str:
        self.calls.append(command)
        return self.responses.get(command, "Unknown command")


class AdapterTests(unittest.TestCase):
    def test_parse_list_output(self) -> None:
        self.assertEqual(
            parse_list_output("There are 1 of a max of 20 players online: ryujin000"),
            (1, ["ryujin000"]),
        )
        self.assertEqual(
            parse_list_output("There are 0 of a max of 20 players online:"),
            (0, []),
        )
        self.assertEqual(
            parse_list_output("There are 2 out of maximum 20 players online: Alice, Bob"),
            (2, ["Alice", "Bob"]),
        )

    def test_parse_forge_tps_and_fallback(self) -> None:
        raw = (
            "Dim minecraft:overworld (minecraft:overworld): Mean tick time: 3.840 ms. Mean TPS: 20.000\n"
            "Dim twilightforest:twilight_forest (twilightforest:twilight_forest): Mean tick time: 11.200 ms. Mean TPS: 19.500\n"
            "Overall: Mean tick time: 4.091 ms. Mean TPS: 20.000"
        )
        tps, mspt = parse_forge_tps_output(raw)
        self.assertAlmostEqual(tps or 0.0, 20.0)
        self.assertAlmostEqual(mspt or 0.0, 4.091)

    def test_parse_spark_tps(self) -> None:
        raw = (
            "§6TPS from last 5s, 10s, 1m, 5m, 15m:\n"
            " *20.0, 20.0, 19.85, 19.90, 20.0\n"
            "§6Tick durations (min/med/95%ile/max ms) from last 10s, 1m:\n"
            " 3.2/4.1/6.8/12.3; 3.5/4.8/7.1/15.0"
        )
        tps, mspt = parse_spark_tps_output(raw)
        self.assertAlmostEqual(tps or 0.0, 19.85)
        self.assertAlmostEqual(mspt or 0.0, 4.8)

    def test_parse_paper_tps_and_mspt(self) -> None:
        self.assertAlmostEqual(
            parse_bukkit_tps_output("TPS from last 1m, 5m, 15m: *20.0, *20.0, *20.0") or 0.0,
            20.0,
        )
        self.assertAlmostEqual(
            parse_paper_mspt_output(
                "Server tick times (avg/min/max) from last 5s, 1m, 5m: 3.8/2.1/9.4, 4.5/2.0/11.1, 4.9/2.0/15.0"
            )
            or 0.0,
            4.5,
        )

    def test_query_tps_mspt_auto_fallbacks_for_paper_and_spark(self) -> None:
        paper_runner = FakeRunner(
            {
                "forge tps": "Unknown command",
                "neoforge tps": "Unknown command",
                "spark tps": "Unknown command",
                "tps": "TPS from last 1m, 5m, 15m: 19.95, 20.0, 20.0",
                "mspt": "Server tick times (avg/min/max) from last 5s, 1m, 5m: 10.0/5.0/20.0, 12.4/5.0/25.0, 13.0/5.0/30.0",
            }
        )
        tps, mspt, src = query_tps_mspt(paper_runner, server_flavor="auto", prefer_spark=False)
        self.assertEqual(src, "tps+mspt")
        self.assertAlmostEqual(tps or 0.0, 19.95)
        self.assertAlmostEqual(mspt or 0.0, 12.4)

    def test_parse_chunky_progress_including_mod_dimensions(self) -> None:
        self.assertEqual(parse_chunky_progress("[Chunky] No tasks running."), [])
        raw = (
            "[Chunky] Task running for minecraft:overworld. Processed: 1,234 chunks (12.50%), "
            "ETA: 0:10:20, Rate: 18.5 cps, Current: 120, -45\n"
            "[Chunky] Task running for twilightforest:twilight_forest. Processed: 500 chunks (50.00%), "
            "ETA: 0:01:00, Rate: 10.0 cps, Current: 10, 20"
        )
        tasks = parse_chunky_progress(raw)
        self.assertEqual(len(tasks), 2)
        self.assertEqual(tasks[0].world, "minecraft:overworld")
        self.assertEqual(tasks[0].processed_chunks, 1234)
        self.assertEqual(tasks[1].world, "twilightforest:twilight_forest")

    def test_read_saved_tasks_and_detect_finishes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp) / "tasks"
            (tdir / "minecraft").mkdir(parents=True)
            (tdir / "moddim").mkdir(parents=True)
            (tdir / "minecraft" / "overworld.properties").write_text(
                "world=minecraft:overworld\ncancelled=false\nchunks=100\n",
                encoding="utf-8",
            )
            (tdir / "moddim" / "custom.properties").write_text(
                "world=moddim:custom\ncancelled=true\nchunks=200\n",
                encoding="utf-8",
            )
            saved = read_chunky_saved_tasks(tdir, ["*"])
            self.assertEqual(len(saved), 2)
            self.assertFalse(saved[0].cancelled)
            self.assertTrue(saved[1].cancelled)

            log = Path(tmp) / "latest.log"
            log.write_text(
                "[Server thread/INFO]: [Chunky] Task finished for minecraft:overworld. Processed: 100 chunks (100.00%), Total time: 0:00:10\n",
                encoding="utf-8",
            )
            self.assertEqual(detect_recent_chunky_finishes(log), {"minecraft:overworld"})


if __name__ == "__main__":
    unittest.main()
