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
    python -m survng.app.shadow_run.replay day.jsonl --into /tmp/shadow-db --synthetic-pictures

``--into`` writes the replayed records into a shadow store in that directory
(for trying the comparison page offline); ``--synthetic-pictures`` draws a
plain stand-in frame for each look so pictures exist without a camera.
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

from .engine import ShadowEngine, replay
from .model import Look
from .report import day_bounds
from .settings import ShadowSettings
from .store import ShadowStore, write_picture_files

KIND_COLOURS = {"person": (60, 90, 220), "vehicle": (200, 140, 40), "animal": (60, 170, 90)}


def synthetic_frame(record: dict[str, Any], width: int = 960, height: int = 540) -> bytes | None:
    """A stand-in frame: flat scene, a filled shape per detected object (no camera, no overlay)."""
    import cv2
    import numpy as np

    from .settings import DEFAULT_SETTINGS

    night = record.get("light") == "infrared"
    base = 70 if night else 150
    image = np.full((height, width, 3), base, dtype=np.uint8)
    image[int(height * 0.62):, :] = (base - 25, base - 15, base - 20) if not night else (base - 20,) * 3
    for det in record.get("detections") or ():
        kind = DEFAULT_SETTINGS.kind_of(det.get("label", ""))
        x1, y1, x2, y2 = (float(v) for v in det.get("box") or (0, 0, 0, 0))
        colour = KIND_COLOURS.get(kind or "", (120, 120, 120))
        if night:
            colour = (int(sum(colour) / 3) + 40,) * 3
        cv2.rectangle(image, (int(x1 * width), int(y1 * height)), (int(x2 * width), int(y2 * height)), colour, -1)
    stamp = time.strftime("%H:%M:%S", time.localtime(float(record.get("t") or 0)))
    cv2.putText(image, f"{record.get('camera')} {stamp} (synthetic)", (16, 32), cv2.FONT_HERSHEY_SIMPLEX, 0.8,
                (235, 235, 235), 2)
    ok, encoded = cv2.imencode(".jpg", image, [int(cv2.IMWRITE_JPEG_QUALITY), 80])
    return encoded.tobytes() if ok else None


def replay_into_store(
    records: Iterable[dict[str, Any]], directory: Path, settings: ShadowSettings, *, synthetic_pictures: bool,
) -> ShadowStore:
    """Replay inputs and write everything they produce into a shadow store."""
    store = ShadowStore(directory)
    engine = ShadowEngine(settings)
    picture_dir = Path(directory) / "shadow-run-pictures"
    gaps: list[dict[str, Any]] = []
    for record in records:
        kind = record.get("type")
        t = float(record.get("t") or 0.0)
        if kind == "look":
            look = Look.from_record(record)
            if synthetic_pictures:
                look = Look(**{**look.__dict__, "payload": synthetic_frame(record)})
            engine.look(look)
        elif kind == "trigger":
            engine.trigger(str(record["camera"]), t, str(record.get("source") or ""))
        elif kind == "doorbell":
            engine.doorbell(str(record["camera"]), t)
        elif kind == "tick":
            engine.tick(t)
        elif kind == "restart":
            engine.interrupt_all(t)
        elif kind == "gap":
            end = record.get("end")
            engine.gap(str(record["camera"]), t, float(end) if end is not None else None)
            gaps.append(record)
        fresh = engine.drain()
        if fresh:
            write_picture_files(fresh, picture_dir, store.ledger)
            store.write(fresh)
    for gap in gaps:
        store.open_gap(str(gap["camera"]), float(gap["t"]), str(gap.get("reason") or "camera feed stalled"),
                       end_t=gap.get("end"))
    store.save_state("engine", engine.export_state())
    return store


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
    parser.add_argument("--into", type=Path, help="write the replayed records into a shadow store in this directory")
    parser.add_argument("--synthetic-pictures", action="store_true", help="with --into: draw stand-in frames")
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
    if args.into:
        store = replay_into_store(inputs, args.into, settings, synthetic_pictures=args.synthetic_pictures)
        counts = {table: store.rows(f"select count(*) n from {table}")[0]["n"]
                  for table in ("shadow_looks", "shadow_stretches", "shadow_incidents", "shadow_pictures")}
        print(json.dumps({"inputs": len(inputs), "store": str(store.path), **counts}, indent=1))
        return 0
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
