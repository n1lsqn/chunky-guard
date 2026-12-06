"""Command-line interface for chunky_guard."""

from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

from .config import ConfigError, load_config, resolve_rcon_password
from .controller import (
    admin_continue,
    admin_disable,
    admin_enable,
    admin_pause,
    get_live_status,
    run_tick,
)
from .state import LockBusyError

DEFAULT_CONFIG_PATH = str(Path(__file__).resolve().parents[1] / "config.json")


def _setup_logging(level_name: str) -> None:
    level = getattr(logging, level_name.upper(), logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="chunky-guard",
        description="Load-aware Chunky pre-generation controller for Minecraft.",
    )
    parser.add_argument(
        "-c",
        "--config",
        default=DEFAULT_CONFIG_PATH,
        help=f"Path to configuration JSON (default: {DEFAULT_CONFIG_PATH})",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON output where supported.",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("tick", help="Run a single monitoring and control cycle (used by systemd timer).")
    sub.add_parser("dry-run", help="Evaluate live metrics without writing state or sending pause/continue.")
    sub.add_parser("status", help="Display current guard state, live metrics, and Chunky progress.")
    sub.add_parser("enable", help="Enable automatic Chunky control.")
    sub.add_parser("disable", help="Disable automatic Chunky control.")
    sub.add_parser("pause", help="Manually pause Chunky (sets PAUSED_BY_ADMIN; no auto-resume).")
    sub.add_parser("continue", help="Manually resume a saved Chunky task.")
    sub.add_parser("validate", help="Validate configuration file and RCON credential resolution.")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        config = load_config(Path(args.config))
    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2

    _setup_logging(config.control.log_level)

    try:
        if args.command == "validate":
            resolve_rcon_password(config.rcon)
            print(f"Configuration OK: {args.config}")
            return 0

        if args.command == "tick":
            outcome = run_tick(config, dry_run_override=False)
            if args.json:
                print(
                    json.dumps(
                        {
                            "status": outcome.state.status.value,
                            "reason": outcome.state.last_reason,
                            "actions": outcome.actions_taken,
                            "metrics": outcome.metrics.to_summary_dict(),
                        },
                        indent=2,
                        ensure_ascii=False,
                    )
                )
            return 0

        if args.command == "dry-run":
            outcome = run_tick(config, dry_run_override=True)
            payload = {
                "dry_run": True,
                "simulated_status": outcome.state.status.value,
                "reason": outcome.state.last_reason,
                "actions": outcome.actions_taken,
                "evaluation": {
                    "stop_triggered": outcome.evaluation.stop_triggered,
                    "critical_stop": outcome.evaluation.critical_stop,
                    "resume_eligible": outcome.evaluation.resume_eligible,
                    "collection_failed": outcome.evaluation.collection_failed,
                    "breached_stop_items": outcome.evaluation.breached_stop_items,
                    "blocking_resume_items": outcome.evaluation.blocking_resume_items,
                },
                "metrics": outcome.metrics.to_summary_dict(),
            }
            print(json.dumps(payload, indent=2, ensure_ascii=False))
            return 0

        if args.command == "status":
            report = get_live_status(config)
            if args.json:
                print(json.dumps(report, indent=2, ensure_ascii=False))
            else:
                _print_human_status(report)
            return 0

        if args.command == "enable":
            st = admin_enable(config)
            print(f"Auto-control enabled (status={st.status.value}, reason={st.last_reason}).")
            return 0

        if args.command == "disable":
            st = admin_disable(config)
            print(f"Auto-control disabled (status={st.status.value}, reason={st.last_reason}).")
            return 0

        if args.command == "pause":
            st, resps = admin_pause(config)
            print(f"Paused by admin (status={st.status.value}): {'; '.join(resps)}")
            return 0

        if args.command == "continue":
            st, resps = admin_continue(config)
            print(f"Continued by admin (status={st.status.value}): {'; '.join(resps)}")
            return 0

    except LockBusyError as exc:
        print(f"Lock busy: {exc}", file=sys.stderr)
        return 3
    except Exception as exc:
        print(f"Command failed: {exc}", file=sys.stderr)
        return 1

    return 0


def _print_human_status(report: dict) -> None:
    st = report["state"]
    m = report["metrics"]
    ev = report["evaluation"]
    print(f"Guard Status     : {st['status']} (enabled={st['enabled']})")
    print(f"Reason           : {st['last_reason']}")
    if st.get("last_error"):
        print(f"Last Error       : {st['last_error']}")
    print(
        f"Counters         : stop_breach={st['stop_breach_count']}, "
        f"resume_ok={st['resume_ok_count']}, flap={st['flap_count']}"
    )
    print(
        f"CPU / IO Wait    : host_cpu={m['host_cpu_percent']}% container_cpu={m['container_cpu_percent']}% "
        f"effective={m['effective_cpu_percent']}% iowait={m['host_iowait_percent']}%"
    )
    print(
        f"Memory           : host={m['host_mem_used_percent']}% (avail={m['host_mem_available_mb']}MB) "
        f"container={m['container_mem_used_percent']}% effective={m['effective_mem_used_percent']}%"
    )
    print(f"Storage Free     : {m['storage_free_percent']}% ({m['storage_free_gb']} GiB)")
    print(
        f"Minecraft        : running={m['server_running']} rcon={m['rcon_ok']} "
        f"tps={m['tps']} mspt={m['mspt']}ms (src={m['tps_source']}) players={m['online_players']}"
    )
    if m["active_tasks"]:
        for t in m["active_tasks"]:
            print(
                f"Active Task      : {t['world']} {t['percent']}% ({t['processed_chunks']} chunks, "
                f"rate={t['rate_cps']} cps, eta={t['eta']})"
            )
    else:
        print("Active Task      : none")
    if m["saved_tasks"]:
        for t in m["saved_tasks"]:
            print(f"Saved Task       : {t['world']} cancelled={t['cancelled']} chunks={t['chunks']}")
    print(f"Evaluation       : stop={ev['stop_triggered']} resume_ok={ev['resume_eligible']} ({ev['reason']})")


if __name__ == "__main__":
    raise SystemExit(main())
