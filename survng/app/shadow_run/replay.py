"""Re-run recorded shadow inputs offline, with other thresholds.

Inputs come from a JSONL file (one record per line: ``look``, ``trigger``,
``doorbell``, ``gap``, ``gap_end``, ``tick`` or ``restart``) or straight from
a shadow store for one day. Nothing upstream is needed: no camera, no
detector, no database other than the file read.

Examples::

    python -m survng.app.shadow_run.replay looks.jsonl --set close_quiet_s=45
    python -m survng.app.shadow_run.replay --store /var/lib/survng/shadow-run.sqlite3 --day 2026-12-18
    python -m survng.app.shadow_run.replay --store shadow-run.sqlite3 --day 2026-12-18 --incidents --set same_camera_rejoin_s=0
    python -m survng.app.shadow_run.replay --store shadow-run.sqlite3 --day 2026-12-18 --export day.jsonl
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from collections import Counter
from datetime import date
from pathlib import Path
from typing import Any, Iterable, Iterator

from .engine import replay
from .report import day_bounds
from .settings import ShadowSettings


def read_jsonl(path: Path) -> Iterator[dict[str, Any]]:
    with path.open() as handle:
        for line in handle:
            line = line.strip()
            if line:
                yield json.loads(line)


def read_store(path: Path, day: date) -> list[dict[str, Any]]:
    """Recorded inputs for one day, ordered by time (read-only)."""
    start, end = day_bounds(day)
    conn = sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        records: list[tuple[float, int, dict[str, Any]]] = []
        order = 0
        for row in conn.execute("select * from shadow_triggers where t>=? and t<? order by rowid", (start, end)):
            records.append((row["t"], order, {"type": "trigger", "camera": row["camera"], "t": row["t"], "source": row["source"]}))
            order += 1
        for row in conn.execute("select * from shadow_doorbells where t>=? and t<? order by rowid", (start, end)):
            records.append((row["t"], order, {"type": "doorbell", "camera": row["camera"], "t": row["t"]}))
            order += 1
        for row in conn.execute("select * from shadow_gaps where start_t<? and coalesce(end_t, ?)>=?", (end, end, start)):
            records.append((row["start_t"], order, {"type": "gap", "camera": row["camera"], "t": row["start_t"],
                                                    "end": row["end_t"], "reason": row["reason"]}))
            order += 1
        for row in conn.execute("select * from shadow_looks where t>=? and t<? order by rowid", (start, end)):
            records.append((row["t"], order, {
                "type": "look", "camera": row["camera"], "t": row["t"], "seq": row["seq"], "stream": row["stream"],
                "status": row["status"], "source": row["source"], "width": row["width"], "height": row["height"],
                "light": row["light"], "motion": bool(row["motion"]), "late": bool(row["late"]),
                "crop": bool(row["crop"]), "detections": json.loads(row["detections_json"]),
            }))
            order += 1
    finally:
        conn.close()
    # Looks keep their recorded order per camera (capture sequence order);
    # the rest interleave by time.
    records.sort(key=lambda item: (item[0], item[1]))
    return [record for _t, _order, record in records]


def parse_overrides(values: Iterable[str]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for item in values:
        name, _, raw = item.partition("=")
        if not name or not raw:
            raise SystemExit(f"--set expects name=value, got {item!r}")
        result[name.strip()] = json.loads(raw) if raw.strip().startswith(("[", "{")) else float(raw)
    return result


def summarise(records: list[dict[str, Any]]) -> dict[str, Any]:
    stretches: dict[str, dict[str, Any]] = {}
    incidents: set[str] = set()
    sounds = 0
    outcomes: Counter[str] = Counter()
    for record in records:
        kind = record["type"]
        if kind == "stretch":
            stretches[record["id"]] = record
        elif kind == "incident":
            incidents.add(record["id"])
        elif kind == "sound":
            sounds += 1
        elif kind == "look":
            outcomes[record.get("outcome", "")] += 1
    normal = [s for s in stretches.values() if not s["movement"]]
    parts_per = Counter(s["incident_id"] for s in normal if s.get("incident_id"))
    return {
        "looks": dict(outcomes),
        "stretches": len(normal),
        "follow_ons": sum(1 for s in normal if s["follow_on"]),
        "movement": sum(1 for s in stretches.values() if s["movement"]),
        "incidents": len(incidents),
        "would_be_sounds": sounds,
        "would_be_ai_calls": sum(1 for s in normal if s.get("would_describe")),
        "parts_per_incident": round(sum(parts_per.values()) / len(parts_per), 2) if parts_per else 0.0,
        "same_camera_rejoins": sum(1 for s in normal if str(s.get("joined_by") or "").endswith(" rejoin")
                                   and str(s.get("joined_by")).startswith(f"{s['camera']} ")),
    }


def incident_lines(records: list[dict[str, Any]]) -> list[str]:
    """One line per incident with its parts (camera, local times, how each joined), for comparing runs."""
    stretches: dict[str, dict[str, Any]] = {}
    for record in records:
        if record["type"] == "stretch" and not record.get("movement"):
            stretches[record["id"]] = record
    by_incident: dict[str, list[dict[str, Any]]] = {}
    for stretch in stretches.values():
        if stretch.get("incident_id"):
            by_incident.setdefault(stretch["incident_id"], []).append(stretch)

    def clock(t: Any) -> str:
        return time.strftime("%H:%M:%S", time.localtime(float(t))) if t is not None else "open"

    lines = []
    for incident_id, parts in sorted(by_incident.items(), key=lambda item: min(p["opened_t"] for p in item[1])):
        parts.sort(key=lambda p: p["opened_t"])
        described = ", ".join(
            f"{p['camera']} {clock(p['opened_t'])}-{clock(p.get('closed_t'))}"
            + (" (follow-on)" if p.get("follow_on") else f" (joined: {p['joined_by']})" if p.get("joined_by") else "")
            for p in parts)
        lines.append(f"{incident_id}: {len(parts)} part(s): {described}")
    return lines


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("jsonl", nargs="?", type=Path, help="recorded inputs, one JSON record per line")
    parser.add_argument("--store", type=Path, help="a shadow-run.sqlite3 file to read inputs from")
    parser.add_argument("--day", type=date.fromisoformat, help="the day to read from --store (YYYY-MM-DD)")
    parser.add_argument("--set", action="append", default=[], metavar="NAME=VALUE", help="override a threshold")
    parser.add_argument("--export", type=Path, help="write the inputs as JSONL instead of replaying")
    parser.add_argument("--records", action="store_true", help="print every produced record as JSONL")
    parser.add_argument("--incidents", action="store_true",
                        help="also print each incident with its parts (to compare runs, e.g. --set same_camera_rejoin_s=0)")
    args = parser.parse_args(argv)
    if args.store:
        if args.day is None:
            parser.error("--store needs --day")
        inputs = read_store(args.store, args.day)
    elif args.jsonl:
        inputs = list(read_jsonl(args.jsonl))
    else:
        parser.error("give a JSONL file or --store with --day")
    if args.export:
        with args.export.open("w") as handle:
            for record in inputs:
                handle.write(json.dumps(record, separators=(",", ":")) + "\n")
        print(f"wrote {len(inputs)} records to {args.export}")
        return 0
    settings = ShadowSettings.from_record(parse_overrides(args.set))
    engine = replay(inputs, settings)
    records = engine.records
    if args.records:
        for record in records:
            sys.stdout.write(json.dumps(record, separators=(",", ":"), default=str) + "\n")
    else:
        if args.incidents:
            print("\n".join(incident_lines(records)))
        print(json.dumps({"inputs": len(inputs), **summarise(records)}, indent=1))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
