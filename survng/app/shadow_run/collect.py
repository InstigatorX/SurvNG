"""One day of the shadow run, collected into one .tgz for evaluation. Read-only.

    python -m survng.app.shadow_run.collect [--day YYYY-MM-DD] [--out FILE|-]

Inside, for the day (default: yesterday in SurvNG's local time):

- parts.tsv: every pair from the comparison page, today's camera parts
  beside the shadow parts, with both sides' times, today's labels (or
  "motion only"), the shadow kinds, and the owner's verdict and note;
- shadow_only.tsv: shadow parts today's system did not have;
- missed.tsv: for each labelled part only today's system had, what the
  shadow run saw around it on each camera and why nothing opened;
  motion_only.tsv: today's parts with no object label (motion only), listed
  apart and not counted as missed;
- sounds.tsv: the shadow run's would-be sounds;
- delays.tsv: per shadow incident, first sight -> opening -> decision, and
  today's start where the pair has one;
- verdicts.tsv: the owner's verdicts and notes for the day, both sides' times;
- replay_incidents.txt and replay_summary.json: the stored looks replayed
  through this build's engine;
- report.md: the daily report; status.json: the shadow run's status from
  the observability socket (allowlisted), when it can be read;
- day.json and pairs.json: the comparison page's own data;
- looks.jsonl: the raw stored inputs (triggers, presses, gaps, looks).

No pictures, stream URLs or secrets. It reads a snapshot of the shadow
store (taken with SQLite's backup from a read-only connection) and the main
database read-only; it changes nothing. Progress goes to stderr.

On the Docker host, leaving the file on the host::

    docker exec -u survng survng python -m survng.app.shadow_run.collect > shadow-run-$(date -d yesterday +%F).tgz
"""

from __future__ import annotations

import argparse
import io
import json
import sqlite3
import sys
import tarfile
import tempfile
import threading
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable

from ...ctl import default_socket_path, request_runtime_status
from .report import build_report, day_bounds, render_markdown
from .replay import incident_lines, read_store, replay, summarise
from .routes import ShadowRunRouteDependencies, create_shadow_run_router
from .settings import ShadowSettings
from .store import ShadowStore

STORE_NAME = "shadow-run.sqlite3"
MAIN_NAME = "survng.sqlite3"


def _ro(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    return conn


def snapshot_store(source: Path, directory: Path) -> Path:
    """A consistent copy of the shadow store, read through a read-only connection."""
    target = directory / STORE_NAME
    src = _ro(source)
    try:
        dst = sqlite3.connect(target)
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()
    return target


def today_labels(main_db: Path | None, incident_ids: list[str]) -> dict[tuple[str, str], list[str]] | None:
    """Object labels per (today's incident, camera), from its events; None when the database cannot tell."""
    if main_db is None or not Path(main_db).is_file() or not incident_ids:
        return None if main_db is None or not Path(main_db).is_file() else {}
    out: dict[tuple[str, str], set[str]] = {}
    try:
        conn = _ro(Path(main_db))
    except sqlite3.Error:
        return None
    try:
        marks = ",".join("?" for _ in incident_ids)
        rows = conn.execute(
            f"select e.incident_id, e.camera_id, ev.objects_json from scene_episodes e "
            f"join scene_event_membership m on m.episode_id = e.id join events ev on ev.id = m.event_id "
            f"where e.incident_id in ({marks})", tuple(incident_ids)).fetchall()
    except sqlite3.Error:
        return None
    finally:
        conn.close()
    for row in rows:
        labels = out.setdefault((str(row["incident_id"]), str(row["camera_id"])), set())
        try:
            objects = json.loads(row["objects_json"] or "[]")
        except ValueError:
            continue
        for item in objects if isinstance(objects, list) else ():
            if isinstance(item, dict) and item.get("label") and item.get("incident_eligible", True) is not False:
                labels.add(str(item["label"]))
    return {key: sorted(value) for key, value in out.items()}


def socket_status(socket: Path | None) -> dict[str, Any]:
    """The shadow run's allowlisted status from the observability socket, or why it could not be read."""
    try:
        status = request_runtime_status(socket or default_socket_path(), timeout=3.0)
    except (OSError, RuntimeError, ValueError) as error:
        # The socket is absent, not ours to read, or answered badly: say so in
        # the collection, never fail it. Anything else (a bug) is raised.
        return {"available": False, "reason": type(error).__name__}
    return {"available": True, "shadow_run": status.get("shadow_run"), "at": status.get("generated_at")}


class _Runtime:
    """What the comparison page's routes read from a running shadow run, over the snapshot."""

    def __init__(self, store: ShadowStore, settings: ShadowSettings, directory: Path) -> None:
        self.store = store
        self.settings = settings
        self.picture_dir = directory / "no-pictures"

    def live(self) -> dict[str, Any]:
        return {"stretches": [], "incidents": [], "at": time.time()}

    def status(self) -> dict[str, Any]:
        return {"running": True}


def _endpoints(config: Any, runtime: _Runtime, main_db: Path | None) -> dict[str, Callable[..., Any]]:
    manager = SimpleNamespace(shadow_run=runtime, events=SimpleNamespace(db_path=main_db))
    router = create_shadow_run_router(ShadowRunRouteDependencies(
        get_config=lambda: config, get_manager=lambda: manager, manager_lock=threading.RLock()))
    return {route.path: route.endpoint for route in router.routes if "GET" in getattr(route, "methods", ())}


def _clock(t: Any, tz: Any = None) -> str:
    if t is None:
        return ""
    return datetime.fromtimestamp(float(t), tz).strftime("%H:%M:%S")


def _tsv(header: list[str], rows: list[list[Any]]) -> str:
    def cell(value: Any) -> str:
        return str("" if value is None else value).replace("\t", " ").replace("\n", " ")
    return "\n".join(["\t".join(header)] + ["\t".join(cell(v) for v in row) for row in rows]) + "\n"


def collect(database_dir: Path, day: date, config: Any, *, time_zone: str | None = None,
            socket: Path | None = None, log: Callable[[str], None] = lambda text: None) -> dict[str, bytes]:
    """Every file of the collection, by name."""
    from zoneinfo import ZoneInfo

    tz = ZoneInfo(time_zone) if time_zone else None
    source = database_dir / STORE_NAME
    if not source.is_file():
        raise SystemExit(f"no shadow store at {source}")
    main_path = database_dir / MAIN_NAME
    main_db: Path | None = main_path if main_path.is_file() else None
    settings = ShadowSettings.from_record(dict(getattr(getattr(config, "shadow_run", None), "thresholds", {}) or {}))
    with tempfile.TemporaryDirectory(prefix="shadow-collect-") as scratch:
        directory = Path(scratch)
        log("snapshot of the shadow store")
        snapshot = snapshot_store(source, directory)
        store = ShadowStore(directory)
        runtime = _Runtime(store, settings, directory)
        get = _endpoints(config, runtime, main_db)
        names = {camera.id: camera.name for camera in getattr(config, "cameras", ()) or ()}
        log("comparison page data")
        day_body = get["/api/shadow-run/day"](day=day.isoformat(), time_zone=time_zone)
        pairs_body = get["/api/shadow-run/pairs"](day=day.isoformat(), time_zone=time_zone)
        pairs = pairs_body["pairs"]
        cards = {card["id"]: card for card in day_body.get("incidents", [])}
        stretches = {row["id"]: row for row in day_body.get("stretches", [])}
        labels = today_labels(main_db, sorted({side["id"] for pair in pairs for side in pair["today"]}))

        def today_text(side: dict[str, Any]) -> str:
            if labels is None:
                return "labels unknown"
            found = sorted({label for camera in side["cameras"] for label in labels.get((side["id"], camera), [])})
            return ", ".join(found) if found else "motion only"

        def shadow_kinds(side: dict[str, Any]) -> str:
            card = side.get("card") or cards.get(side["id"]) or {}
            kinds = sorted({kind for part in card.get("parts", []) for kind in part.get("kinds", [])})
            return ", ".join(kinds) or ("doorbell" if any(p.get("doorbell") for p in card.get("parts", [])) else "Movement")

        part_rows, shadow_only, missed, motion_only, verdicts = [], [], [], [], []
        for pair in pairs:
            verdict = pair.get("verdict") or {}
            today = "; ".join(f"{', '.join(names.get(c, c) for c in s['cameras'])} {_clock(s['start'], tz)}-"
                              f"{_clock(s['end'], tz)} ({today_text(s)})" for s in pair["today"])
            shadow = "; ".join(f"{', '.join(names.get(c, c) for c in s['cameras'])} {_clock(s['start'], tz)}-"
                               f"{_clock(s['end'], tz)} ({shadow_kinds(s)})" for s in pair["shadow"])
            part_rows.append([pair["key"], pair["class"], "yes" if pair.get("different_shape") else "",
                              _clock(pair["start"], tz), _clock(pair["end"], tz), today, shadow,
                              verdict.get("verdict", ""), verdict.get("note", "")])
            if verdict.get("verdict"):
                verdicts.append([pair["key"], verdict["verdict"], verdict.get("note", ""), pair["class"], today, shadow,
                                 _clock(verdict.get("updated_t"), tz)])
            if pair["class"] == "only_shadow":
                shadow_only.append([pair["key"], shadow, verdict.get("verdict", ""), verdict.get("note", "")])
            if pair["class"] == "only_today":
                for side in pair["today"]:
                    text = today_text(side)
                    if text == "motion only":
                        motion_only.append([pair["key"], side["id"], ", ".join(names.get(c, c) for c in side["cameras"]),
                                            _clock(side["start"], tz), _clock(side["end"], tz)])
                        continue
                    for window in side.get("windows", []):
                        activity = get["/api/shadow-run/cameras/{camera}/activity"](
                            camera=window["camera"], start=window["start"], end=window["end"])
                        seen = sorted({f"{d['kind']} {d['confidence']:.2f}"
                                       for look in activity["looks"] for d in look["detections"]
                                       if d.get("kind") and not d.get("out_of_zone")
                                       and d["confidence"] >= activity["floor_confidence"]},
                                      key=lambda text: -float(text.rsplit(" ", 1)[1]))[:6]
                        missed.append([pair["key"], side["id"], names.get(window["camera"], window["camera"]),
                                       _clock(window["start"], tz), _clock(window["end"], tz), text,
                                       activity["reason"]["code"], activity["reason"]["text"],
                                       len(activity["triggers"]), len(activity["sweeps"]), len(activity["looks"]),
                                       ", ".join(seen) or "nothing"])
        today_start = {side["id"]: pair for pair in pairs for side in pair["shadow"]}
        delay_rows = []
        for card in cards.values():
            parts = [stretches[sid] for sid in card.get("stretch_ids", []) if sid in stretches]
            seen = min((p.get("seen_t") or p["opened_t"] for p in parts), default=card.get("start"))
            opened = min((p["opened_t"] for p in parts), default=card.get("start"))
            pair = today_start.get(card["id"])
            first_today = min((s["start"] for s in pair["today"]), default=None) if pair else None
            decided = card.get("decided") or opened
            delay_rows.append([
                card["id"], ", ".join(sorted({names.get(p["camera"], p["camera"]) for p in parts})),
                _clock(seen, tz), _clock(opened, tz), _clock(decided, tz),
                round(opened - seen, 1) if seen is not None else "", round(decided - opened, 1),
                _clock(first_today, tz), round(decided - first_today, 1) if first_today is not None else "",
                "; ".join(sorted({str(p.get("open_rule") or "") for p in parts} - {""})),
            ])
        delay_rows.sort(key=lambda row: row[2])
        sounds = [[_clock(s["t"], tz), s["incident_id"],
                   "; ".join(f"{names.get(c['camera'], c['camera'])} {c.get('kind', '')}" for c in s.get("causes", []))]
                  for s in day_body.get("sounds", [])]
        log("daily report")
        report_md = render_markdown(build_report(store, day, settings, tz=tz, **_real(main_db, day, tz)))
        log("replay of the stored looks")
        inputs = read_store(snapshot, day)
        engine = replay(inputs, settings)
        files = {
            "README.txt": _readme(day, time_zone, labels is not None).encode(),
            "parts.tsv": _tsv(["pair", "class", "different shape", "start", "end", "today", "shadow", "verdict", "note"],
                              part_rows).encode(),
            "shadow_only.tsv": _tsv(["pair", "shadow", "verdict", "note"], shadow_only).encode(),
            "missed.tsv": _tsv(["pair", "today incident", "camera", "start", "end", "today labels", "why (code)",
                                "why", "triggers", "sweeps", "looks", "seen in zone"], missed).encode(),
            "motion_only.tsv": _tsv(["pair", "today incident", "cameras", "start", "end"], motion_only).encode(),
            "sounds.tsv": _tsv(["time", "shadow incident", "causes"], sounds).encode(),
            "delays.tsv": _tsv(["shadow incident", "cameras", "first sight", "opened", "decided", "sight->open s",
                                "open->decided s", "today start", "decided-today s", "opening rules"], delay_rows).encode(),
            "verdicts.tsv": _tsv(["pair", "verdict", "note", "class", "today", "shadow", "marked"], verdicts).encode(),
            "replay_incidents.txt": ("\n".join(incident_lines(engine.records)) + "\n").encode(),
            "replay_summary.json": json.dumps({"inputs": len(inputs), **summarise(engine.records)}, indent=1).encode(),
            "report.md": report_md.encode(),
            "status.json": json.dumps(socket_status(socket), indent=1, default=str).encode(),
            "day.json": json.dumps(day_body, indent=1, default=str).encode(),
            "pairs.json": json.dumps(pairs_body, indent=1, default=str).encode(),
            "looks.jsonl": "".join(json.dumps(record, separators=(",", ":")) + "\n" for record in inputs).encode(),
        }
    return files


def _real(main_db: Path | None, day: date, tz: Any) -> dict[str, Any]:
    from .report import read_real_incidents

    start, end = day_bounds(day, tz)
    return {"real": read_real_incidents(main_db, start, end)} if main_db is not None else {}


def _readme(day: date, time_zone: str | None, labelled: bool) -> str:
    return (f"Shadow run collection for {day.isoformat()} ({time_zone or 'SurvNG local time'}), made "
            f"{datetime.now().isoformat(timespec='seconds')}.\n"
            "Read-only. Times are local clock times. Today's parts with no object label are 'motion only' "
            "(motion_only.tsv) and are not counted as missed."
            + ("" if labelled else " Today's labels could not be read from the main database.") + "\n"
            "Files: parts.tsv, shadow_only.tsv, missed.tsv, motion_only.tsv, sounds.tsv, delays.tsv, verdicts.tsv, "
            "replay_incidents.txt, replay_summary.json, report.md, status.json, day.json, pairs.json, looks.jsonl.\n")


def write_tgz(files: dict[str, bytes], prefix: str, handle: Any) -> None:
    with tarfile.open(fileobj=handle, mode="w:gz") as archive:
        for name, data in files.items():
            info = tarfile.TarInfo(f"{prefix}/{name}")
            info.size = len(data)
            info.mtime = int(time.time())
            info.mode = 0o644
            archive.addfile(info, io.BytesIO(data))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--day", type=date.fromisoformat, default=None, help="default: yesterday (local time)")
    parser.add_argument("--config", type=Path, default=Path("/config/config.json"))
    parser.add_argument("--database-dir", type=Path, default=Path("/data/database"))
    parser.add_argument("--time-zone", help="IANA time zone for the day and the clock times (default: local)")
    parser.add_argument("--socket", type=Path, help="SurvNG's observability socket (default: the service socket)")
    parser.add_argument("--out", default="-", help="the .tgz to write, or - for stdout (default)")
    args = parser.parse_args(argv)

    from ..config import AppConfig

    config = AppConfig.model_validate(json.loads(args.config.read_text()))
    if args.day is None:
        from zoneinfo import ZoneInfo

        now = datetime.now(ZoneInfo(args.time_zone)) if args.time_zone else datetime.now()
        day = now.date() - timedelta(days=1)
    else:
        day = args.day

    def log(text: str) -> None:
        print(f"collect {day.isoformat()}: {text}", file=sys.stderr)

    files = collect(args.database_dir, day, config, time_zone=args.time_zone, socket=args.socket, log=log)
    prefix = f"shadow-run-{day.isoformat()}"
    if args.out == "-":
        if sys.stdout.isatty():
            parser.error("refusing to write a .tgz to a terminal: redirect it, or give --out FILE")
        write_tgz(files, prefix, sys.stdout.buffer)
        sys.stdout.buffer.flush()
    else:
        with open(args.out, "wb") as handle:
            write_tgz(files, prefix, handle)
    log(f"{len(files)} files written")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
