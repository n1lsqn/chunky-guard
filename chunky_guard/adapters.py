"""Server implementation adapters for TPS/MSPT, player list, and Chunky."""

from __future__ import annotations

import re
from pathlib import Path

from .models import ChunkySavedTask, ChunkyTaskProgress
from .rcon import CommandRunner, RconError

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
_MC_COLOR_RE = re.compile(r"§[0-9a-fk-orA-FK-OR]")

_LIST_COUNT_RE = re.compile(
    r"There are\s+(\d+)\s+(?:of a max of|out of maximum)\s+\d+\s+players online:(.*)",
    re.IGNORECASE | re.DOTALL,
)
_SPARK_TPS_RE = re.compile(
    r"TPS from last.*?:\s*([0-9.*,\s]+)",
    re.IGNORECASE,
)
_SPARK_MSPT_RE = re.compile(
    r"Tick durations.*?:\s*(.+)",
    re.IGNORECASE,
)
_FORGE_OVERALL_RE = re.compile(
    r"Overall:\s*Mean tick time:\s*([0-9.]+)\s*ms\.\s*Mean TPS:\s*([0-9.]+)",
    re.IGNORECASE,
)
_FORGE_DIM_RE = re.compile(
    r"Dim\s+([^(\s]+).*?Mean tick time:\s*([0-9.]+)\s*ms\.\s*Mean TPS:\s*([0-9.]+)",
    re.IGNORECASE,
)
_BUKKIT_TPS_RE = re.compile(
    r"TPS from last\s+1m,\s*5m,\s*15m:\s*([0-9.*,\s]+)",
    re.IGNORECASE,
)
_PAPER_MSPT_RE = re.compile(
    r"Server tick times.*?:\s*([0-9./,\s]+)",
    re.IGNORECASE,
)
_CHUNKY_RUNNING_RE = re.compile(
    r"Task running for\s+([^\s.]+(?::[^\s.]+)?)\.\s*"
    r"Processed:\s*([\d,]+)\s+chunks\s+\(([0-9.]+)%\),\s*"
    r"ETA:\s*([0-9:]+),\s*Rate:\s*([0-9.]+)\s+cps"
    r"(?:,\s*Current:\s*(-?\d+),\s*(-?\d+))?",
    re.IGNORECASE,
)
_CHUNKY_FINISHED_RE = re.compile(
    r"Task finished for\s+([^\s.]+(?::[^\s.]+)?)\.",
    re.IGNORECASE,
)


def strip_formatting(text: str) -> str:
    """Remove ANSI escape codes and Minecraft § formatting codes."""
    cleaned = _ANSI_RE.sub("", text)
    return _MC_COLOR_RE.sub("", cleaned).strip()


def is_unknown_command_response(text: str) -> bool:
    """Detect common Vanilla/Forge/Paper/Bukkit unknown-command error responses."""
    lower = strip_formatting(text).lower()
    if not lower:
        return True
    unknown_markers = (
        "unknown command",
        "unknown or incomplete command",
        "incorrect argument for command",
        "<--[here]",
    )
    return any(marker in lower for marker in unknown_markers)


def parse_list_output(raw: str) -> tuple[int, list[str]]:
    """Parse `/list` output into (online_count, player_names)."""
    text = strip_formatting(raw)
    match = _LIST_COUNT_RE.search(text)
    if not match:
        raise ValueError(f"Unrecognized /list output: {text!r}")
    count = int(match.group(1))
    names_part = match.group(2).strip()
    if not names_part:
        return count, []
    names = [n.strip() for n in re.split(r"[\s,]+", names_part) if n.strip()]
    return count, names


def parse_spark_tps_output(raw: str) -> tuple[float | None, float | None]:
    """Parse `/spark tps` output into (tps, mspt)."""
    text = strip_formatting(raw)
    if is_unknown_command_response(text):
        return None, None

    tps_val: float | None = None
    mspt_val: float | None = None

    tps_match = _SPARK_TPS_RE.search(text)
    if tps_match:
        nums = [
            float(tok.lstrip("*"))
            for tok in re.findall(r"\*?\d+(?:\.\d+)?", tps_match.group(1))
        ]
        # spark reports 5s, 10s, 1m, 5m, 15m -> prefer 1m (index 2) or 10s/first
        if len(nums) >= 3:
            tps_val = min(20.0, nums[2])
        elif nums:
            tps_val = min(20.0, nums[0])

    mspt_match = _SPARK_MSPT_RE.search(text)
    if mspt_match:
        # Format: "3.2/4.1/6.8/12.3; 3.5/4.2/7.1/15.0" -> median of 1m or 10s
        groups = mspt_match.group(1).split(";")
        target_group = groups[1] if len(groups) >= 2 else groups[0]
        parts = re.findall(r"\d+(?:\.\d+)?", target_group)
        if len(parts) >= 2:
            mspt_val = float(parts[1])  # median
        elif parts:
            mspt_val = float(parts[0])

    return tps_val, mspt_val


def parse_forge_tps_output(raw: str) -> tuple[float | None, float | None]:
    """Parse `/forge tps` or `/neoforge tps` output into (tps, mspt)."""
    text = strip_formatting(raw)
    if is_unknown_command_response(text):
        return None, None

    overall = _FORGE_OVERALL_RE.search(text)
    if overall:
        mspt_val = float(overall.group(1))
        tps_val = min(20.0, float(overall.group(2)))
        return tps_val, mspt_val

    dims = _FORGE_DIM_RE.findall(text)
    if dims:
        mspts = [float(d[1]) for d in dims]
        tpss = [min(20.0, float(d[2])) for d in dims]
        return min(tpss), max(mspts)

    return None, None


def parse_bukkit_tps_output(raw: str) -> float | None:
    """Parse Spigot/Paper/Arclight `/tps` output (1m window)."""
    text = strip_formatting(raw)
    if is_unknown_command_response(text):
        return None
    match = _BUKKIT_TPS_RE.search(text)
    if not match:
        return None
    nums = [
        float(tok.lstrip("*"))
        for tok in re.findall(r"\*?\d+(?:\.\d+)?", match.group(1))
    ]
    return min(20.0, nums[0]) if nums else None


def parse_paper_mspt_output(raw: str) -> float | None:
    """Parse Paper `/mspt` output (1m avg or 5s avg)."""
    text = strip_formatting(raw)
    if is_unknown_command_response(text):
        return None
    match = _PAPER_MSPT_RE.search(text)
    if not match:
        return None
    groups = match.group(1).split(",")
    target = groups[1] if len(groups) >= 2 else groups[0]
    nums = re.findall(r"\d+(?:\.\d+)?", target)
    return float(nums[0]) if nums else None


def spark_installed_on_disk(world_path: str | Path) -> bool:
    """Best-effort check whether spark jar exists in sibling mods/ or plugins/."""
    data_dir = Path(world_path).parent
    for sub in ("mods", "plugins"):
        folder = data_dir / sub
        if folder.is_dir():
            for item in folder.iterdir():
                if "spark" in item.name.lower() and item.suffix == ".jar":
                    return True
    return False


def query_tps_mspt(
    runner: CommandRunner,
    server_flavor: str = "auto",
    prefer_spark: bool = False,
) -> tuple[float | None, float | None, str | None]:
    """Query TPS and MSPT using the best available server command.

    Returns (tps, mspt, source_name). Raises RconError on transport/auth errors.
    """
    candidates: list[str]
    if server_flavor == "paper":
        candidates = ["spark", "paper_tps_mspt"] if prefer_spark else ["paper_tps_mspt", "spark"]
    elif server_flavor == "forge":
        candidates = ["spark", "forge_tps"] if prefer_spark else ["forge_tps", "spark"]
    elif server_flavor == "neoforge":
        candidates = ["spark", "neoforge_tps"] if prefer_spark else ["neoforge_tps", "spark"]
    elif server_flavor == "fabric":
        candidates = ["spark", "tps"]
    elif server_flavor == "arclight":
        candidates = ["spark", "forge_tps", "paper_tps_mspt"] if prefer_spark else ["forge_tps", "paper_tps_mspt", "spark"]
    else:  # auto
        if prefer_spark:
            candidates = ["spark", "forge_tps", "neoforge_tps", "paper_tps_mspt"]
        else:
            candidates = ["forge_tps", "neoforge_tps", "spark", "paper_tps_mspt"]

    for method in candidates:
        if method == "spark":
            tps, mspt = parse_spark_tps_output(runner.execute("spark tps"))
            if tps is not None:
                return tps, mspt, "spark"
        elif method == "forge_tps":
            tps, mspt = parse_forge_tps_output(runner.execute("forge tps"))
            if tps is not None:
                return tps, mspt, "forge_tps"
        elif method == "neoforge_tps":
            tps, mspt = parse_forge_tps_output(runner.execute("neoforge tps"))
            if tps is not None:
                return tps, mspt, "neoforge_tps"
        elif method == "paper_tps_mspt":
            tps = parse_bukkit_tps_output(runner.execute("tps"))
            if tps is not None:
                mspt: float | None = None
                try:
                    mspt = parse_paper_mspt_output(runner.execute("mspt"))
                except RconError:
                    mspt = None
                return tps, mspt, "tps+mspt" if mspt is not None else "tps"

    return None, None, None


def parse_chunky_progress(raw: str) -> list[ChunkyTaskProgress]:
    """Parse `chunky progress` output across one or multiple dimensions."""
    text = strip_formatting(raw)
    if not text or "No tasks running" in text:
        return []

    tasks: list[ChunkyTaskProgress] = []
    for line in text.splitlines():
        cleaned = re.sub(r"^\[Chunky\]\s*", "", line.strip())
        match = _CHUNKY_RUNNING_RE.search(cleaned)
        if not match:
            continue
        cur_x = int(match.group(6)) if match.group(6) is not None else None
        cur_z = int(match.group(7)) if match.group(7) is not None else None
        tasks.append(
            ChunkyTaskProgress(
                world=match.group(1),
                processed_chunks=int(match.group(2).replace(",", "")),
                percent=float(match.group(3)),
                eta=match.group(4),
                rate_cps=float(match.group(5)),
                current_x=cur_x,
                current_z=cur_z,
            )
        )
    return tasks


def matches_target_world(world: str, target_worlds: list[str]) -> bool:
    """Check whether a world/dimension identifier matches configured targets."""
    if "*" in target_worlds:
        return True
    normalized = world.strip().lower()
    return any(t.strip().lower() == normalized for t in target_worlds)


def read_chunky_saved_tasks(tasks_dir: str | Path, target_worlds: list[str]) -> list[ChunkySavedTask]:
    """Scan Chunky's tasks/<namespace>/<dimension>.properties files safely."""
    base = Path(tasks_dir)
    if not base.is_dir():
        return []

    tasks: list[ChunkySavedTask] = []
    for prop_path in sorted(base.rglob("*.properties")):
        props: dict[str, str] = {}
        try:
            for line in prop_path.read_text(encoding="utf-8", errors="replace").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                props[k.strip()] = v.strip()
        except OSError:
            continue

        rel = prop_path.relative_to(base)
        fallback_world = (
            f"{rel.parts[0]}:{prop_path.stem}" if len(rel.parts) >= 2 else prop_path.stem
        )
        world = props.get("world") or fallback_world
        if not matches_target_world(world, target_worlds):
            continue

        cancelled = props.get("cancelled", "false").lower() == "true"
        tasks.append(
            ChunkySavedTask(
                world=world,
                file_path=str(prop_path),
                cancelled=cancelled,
                shape=props.get("shape"),
                pattern=props.get("pattern"),
                center_x=_float_opt(props.get("center-x")),
                center_z=_float_opt(props.get("center-z")),
                radius=_float_opt(props.get("radius")),
                chunks=_int_opt(props.get("chunks")),
                time_ms=_int_opt(props.get("time")),
            )
        )
    return tasks


def detect_recent_chunky_finishes(log_path: str | Path, tail_bytes: int = 65536) -> set[str]:
    """Inspect the tail of latest.log for recently finished Chunky worlds."""
    path = Path(log_path)
    if not path.is_file():
        return set()
    try:
        with path.open("rb") as fh:
            fh.seek(0, 2)
            size = fh.tell()
            fh.seek(max(0, size - tail_bytes))
            raw = fh.read().decode("utf-8", errors="replace")
    except OSError:
        return set()

    finished: set[str] = set()
    for match in _CHUNKY_FINISHED_RE.finditer(strip_formatting(raw)):
        finished.add(match.group(1))
    return finished


def send_chunky_pause(runner: CommandRunner, worlds: list[str] | None = None) -> list[str]:
    """Execute `chunky pause` (globally or per target world) and return responses."""
    if not worlds or "*" in worlds:
        return [strip_formatting(runner.execute("chunky pause"))]
    return [strip_formatting(runner.execute(f"chunky pause {w}")) for w in worlds]


def send_chunky_continue(runner: CommandRunner, worlds: list[str] | None = None) -> list[str]:
    """Execute `chunky continue` (globally or per target world) and return responses."""
    if not worlds or "*" in worlds:
        return [strip_formatting(runner.execute("chunky continue"))]
    return [strip_formatting(runner.execute(f"chunky continue {w}")) for w in worlds]


def _float_opt(val: str | None) -> float | None:
    if val is None or val == "":
        return None
    try:
        return float(val)
    except ValueError:
        return None


def _int_opt(val: str | None) -> int | None:
    if val is None or val == "":
        return None
    try:
        return int(val)
    except ValueError:
        return None
