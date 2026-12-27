"""Replay whole recorded days through the shadow run, in several variants, for testing rules.

    python -m survng.app.shadow_run.replay_days --days all

Run it detached on the test host (it survives a closed terminal, resumes
after a stop, and writes each finished day's results at once)::

    docker exec -d -u survng survng python -m survng.app.shadow_run.replay_days --days all
    docker exec survng tail -f /data/shadow-replays/progress.log

What it does, in order:

1. Finds the days that still have recordings, per camera, and says which it
   skips or has only partly. Refuses to start if free space is low.
2. Moves back recording labels that crept during delayed delivery
   (segment_times; the recordings and the index are not written), logs each
   such episode, and checks it on a few live looks: if the recorded frames
   still do not match live, it stops. Then it times one recorded hour and
   prints the projected total for every day found.
3. Calibration (default 23 Dec, --calibration-hours plus the busiest hour of
   each other camera): replays those hours from the recordings with the live
   motion and compares them with the live looks the shadow store holds.
   Twice: with the stored sweep times, and with sweeps from the replayed
   change signal (the honest test for days without a store). The normal pass
   must agree with live to within 3 points of how well the replay agrees
   with itself 0.2 s apart, per camera and overall; otherwise every table is
   marked "not calibrated" with the reason; nothing is tuned.
   With --shift-looks-to-live, each camera's looks first move by how far its
   recorded time is from live's, measured on that day's other hours.
4. Every other day (22, 21, 20 Dec first, then the rest: oldest first when
   the recordings volume is nearly full, since those expire next), in every
   variant: current rules; sweep follow-ups +1, +2, +4 s; look-back -2, -1,
   -0.5 s after every sweep, and only when a sweep finds something; the
   second pass from the main stream; no second pass. Each picture is
   detected once and reused by every variant.
5. Ends with one .tgz: a table per day and variant, the raw looks (with
   found_by) per variant, the calibration, and the brief-visit cases.

Days before the shadow run existed have no shadow store: their triggers are
today's stored motion decisions and events, and today's incidents there come
from the build of the time (v3.0: tracking and a 5 s lead-in), which the
tables say. Opening delays are measured on the replay's clock; live delay
cannot be proven by a replay and is marked estimated.

Read-only on the databases, the recordings and the live shadow store; never
deletes or pins a recording. Writes only under --out-dir (default
/data/shadow-replays). Gives way to live security work on the detector, but
for at most --max-wait-s at a time.
"""

from __future__ import annotations

import argparse
import bisect
import gzip
import logging
import traceback
import hashlib
import json
import os
import shutil
import sqlite3
import statistics
import sys
import tarfile
import threading
import time
from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Iterable

import numpy as np

from . import segment_times
from .engine import replay as replay_engine
from .from_recordings import (
    CameraFacts,
    CameraReplay,
    RecordingFrames,
    ReplaySettings,
    SequentialFrames,
    _ro,
    continuous_from_shadow,
    inputs_from_events,
    inputs_from_shadow,
    sweeps_from_shadow,
    widths_from_shadow,
)
from .motion_replay import MotionTrack, motion_pass
from .replay import read_store, summarise
from .report import day_bounds, read_real_incidents
from .settings import ShadowSettings

DEFAULT_OUT = Path("/data/shadow-replays")
CALIBRATION_DAY = date(2026, 12, 23)
PRIORITY_DAYS = (date(2026, 12, 22), date(2026, 12, 21), date(2026, 12, 20))
V31_SINCE = date(2026, 12, 23)  # today's incidents before this came from v3.0 (tracking, 5 s lead-in)
# v3.0's tracking window kept every part at least ~45 s long; a much shorter one is v3.1's.
V31_SHORT_PART_S = 2.0
CALIBRATION_HOURS = "12:00-15:00,17:00-18:00"  # a corrected delay and a clean stretch
CALIBRATION_MARGIN = 0.03  # how far below the replay's own agreement 0.2 s apart the normal pass may be
MATCH_SLACK_S = 30.0
LONG_PART_S = 150.0
PARTLY_SHARE = 0.9  # a camera-day with less recording than this is "partly"
LOW_MEDIA_FREE = 0.10  # below this the oldest days go first (they expire next)


@dataclass(frozen=True)
class Variant:
    name: str
    followups: tuple[float, ...] = ()
    lookback_on_hit: tuple[float, ...] = ()
    crop_source: str = "zoom"
    settings: tuple[tuple[str, Any], ...] = ()  # threshold overrides, for this variant only


VARIANTS = (
    Variant("current"),
    Variant("followups_1_2_4", followups=(1.0, 2.0, 4.0)),
    Variant("lookback_every_sweep", followups=(-2.0, -1.0, -0.5)),
    Variant("lookback_on_hit", lookback_on_hit=(-2.0, -1.0, -0.5)),
    Variant("main_closeup", crop_source="main"),
    Variant("no_second_pass", crop_source="none"),
    # A trigger during a running window also looks at once (test only; live is unchanged).
    Variant("look_on_retrigger", settings=(("extend_offsets_s", (0.0, 3.0, 5.0, 8.0)),)),
)


# ------------------------------------------------------------------ days
def recorded_days(index_path: Path, cameras: list[str]) -> dict[date, dict[str, float]]:
    """Seconds of recording per local day and camera (sub-stream, else main), read-only."""
    out: dict[date, dict[str, float]] = {}
    with closing(_ro(index_path)) as conn:
        for row in conn.execute("select camera_id, source, start_epoch, end_epoch from recordings "
                                "where end_epoch > start_epoch order by start_epoch"):
            camera = str(row["camera_id"])
            if camera not in cameras:
                continue
            start, end = float(row["start_epoch"]), float(row["end_epoch"])
            while start < end:
                day = datetime.fromtimestamp(start).date()
                day_end = day_bounds(day)[1]
                piece = min(end, day_end) - start
                per = out.setdefault(day, {})
                key = f"{camera}:{row['source']}"
                per[key] = per.get(key, 0.0) + piece
                start = min(end, day_end)
    return {day: {camera: max(per.get(f"{camera}:live", 0.0), per.get(f"{camera}:main", 0.0)) for camera in cameras}
            for day, per in out.items()}


def plan_days(found: dict[date, dict[str, float]], wanted: str, today: date, media_free: float | None,
              calibration: date = CALIBRATION_DAY) -> tuple[list[date], list[str]]:
    """The days to replay in order, and notes on skipped, partial and ordering decisions."""
    notes: list[str] = []
    days = sorted(day for day in found if day < today)
    if wanted != "all":
        chosen: set[date] = set()
        for part in wanted.split(","):
            if ".." in part:
                a, b = (date.fromisoformat(x) for x in part.split(".."))
                chosen |= {a + timedelta(days=i) for i in range((b - a).days + 1)}
            elif part:
                chosen.add(date.fromisoformat(part))
        missing = sorted(chosen - set(days))
        if missing:
            notes.append("no recordings for: " + ", ".join(d.isoformat() for d in missing))
        days = [d for d in days if d in chosen]
    for day in days:
        thin = [f"{camera} {seconds / 3600:.1f} h" for camera, seconds in found[day].items()
                if seconds < 86400 * PARTLY_SHARE]
        if thin:
            notes.append(f"{day.isoformat()}: partly recorded ({', '.join(thin)})")
    first = [calibration] if calibration in days else []
    if calibration not in days:
        notes.append(f"calibration day {calibration.isoformat()} has no recordings: results are not calibrated")
    priority = [d for d in PRIORITY_DAYS if d in days and d not in first]
    rest = [d for d in days if d not in first and d not in priority]
    if media_free is not None and media_free < LOW_MEDIA_FREE:
        rest.sort()
        notes.append(f"recordings volume {media_free:.0%} free: the oldest days go first (they expire next)")
    else:
        rest.sort(reverse=True)
    return first + priority + rest, notes


# --------------------------------------------------------------- compare
def stretch_rows(records: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """The final record of each non-Movement stretch."""
    last: dict[str, dict[str, Any]] = {}
    for record in records:
        if record.get("type") == "stretch" and not record.get("movement"):
            last[record["id"]] = record
    return list(last.values())


def _end(row: dict[str, Any], fallback: float) -> float:
    return float(row.get("closed_t") or row.get("last_presence_t") or fallback)


def match_parts(live: list[dict[str, Any]], replayed: list[dict[str, Any]], day_end: float,
                slack: float = MATCH_SLACK_S) -> dict[str, Any]:
    """Pair live and replayed parts on the same camera whose times overlap (within slack), one to one."""
    used: set[int] = set()
    matched = 0
    by_slack = 0
    differences: list[float] = []
    only_live = []
    for a in sorted(live, key=lambda r: r["opened_t"]):
        a0, a1 = float(a["opened_t"]), _end(a, day_end)
        best = None
        for i, b in enumerate(replayed):
            if i in used or b["camera"] != a["camera"]:
                continue
            b0, b1 = float(b["opened_t"]), _end(b, day_end)
            if b0 <= a1 + slack and a0 <= b1 + slack:
                gap = abs(b0 - a0)
                if best is None or gap < best[0]:
                    best = (gap, i)
        if best is None:
            only_live.append(a)
        else:
            used.add(best[1])
            matched += 1
            b = replayed[best[1]]
            b0, b1 = float(b["opened_t"]), _end(b, day_end)
            differences.append(abs(b0 - a0))
            if not (b0 <= a1 and a0 <= b1):
                by_slack += 1  # matched only thanks to the slack, not by overlapping
    only_replay = [b for i, b in enumerate(replayed) if i not in used]
    share = matched / len(live) if live else 1.0
    replay_share = matched / len(replayed) if replayed else 1.0
    differences.sort()
    return {"live": len(live), "replay": len(replayed), "matched": matched, "only_live": len(only_live),
            "only_replay": len(only_replay), "matched_share": round(share, 3),
            "replay_matched_share": round(replay_share, 3), "matched_by_slack_only": by_slack,
            "opened_difference_median_s": round(statistics.median(differences), 2) if differences else None,
            "opened_difference_p90_s": round(differences[int(0.9 * (len(differences) - 1))], 2) if differences else None,
            "only_live_parts": [_brief(r) for r in only_live[:50]],
            "only_replay_parts": [_brief(r) for r in only_replay[:50]]}


def _brief(row: dict[str, Any]) -> dict[str, Any]:
    return {"camera": row["camera"], "opened": _clock(row["opened_t"]), "kinds": sorted(row.get("kinds") or {}),
            "rule": row.get("open_rule")}


def _clock(t: Any) -> str:
    return datetime.fromtimestamp(float(t)).strftime("%H:%M:%S") if t is not None else ""


def today_parts(main_db: Path | None, start: float, end: float) -> list[dict[str, Any]]:
    """Today's camera parts with their object labels ([] = motion only; None = unknown), read-only."""
    real = read_real_incidents(main_db, start, end) or []
    labels: dict[tuple[str, str], set[str]] | None = {}
    if main_db is not None and real:
        try:
            with closing(_ro(main_db)) as conn:
                marks = ",".join("?" for _ in real)
                for row in conn.execute(
                        f"select e.incident_id, e.camera_id, ev.objects_json from scene_episodes e "
                        f"join scene_event_membership m on m.episode_id = e.id join events ev on ev.id = m.event_id "
                        f"where e.incident_id in ({marks})", tuple(r[0] for r in real)):
                    found = labels.setdefault((str(row["incident_id"]), str(row["camera_id"])), set())  # type: ignore[union-attr]
                    for item in json.loads(row["objects_json"] or "[]"):
                        if isinstance(item, dict) and item.get("label") and item.get("incident_eligible", True) is not False:
                            found.add(str(item["label"]))
        except (sqlite3.Error, ValueError):
            labels = None
    return [{"incident": inc, "camera": cam, "start": s, "end": e,
             "labels": None if labels is None else sorted(labels.get((inc, cam), set()))} for inc, cam, s, e in real]


def today_build(day: date, today: list[dict[str, Any]]) -> str:
    """Which build made today's incidents that day: v3.1, v3.0, or mixed (from the first v3.1-style part)."""
    if day >= V31_SINCE:
        return "v3.1"
    short = sorted(w["start"] for w in today if w["end"] - w["start"] < V31_SHORT_PART_S)
    if short:
        return f"mixed (v3.1-style parts from {_clock(short[0])}, v3.0 before)"
    return "v3.0 (tracking and a 5 s lead-in)"


def day_table(records: list[dict[str, Any]], today: list[dict[str, Any]], gate: str, day_end: float,
              passes: int, base_passes: int | None) -> dict[str, Any]:
    """One row of the results: a variant on a day."""
    parts = stretch_rows(records)
    summary = summarise(records)
    delays = [float(p["opened_t"]) - float(p.get("seen_t") or p["opened_t"]) for p in parts]

    def overlaps(part: dict[str, Any], window: dict[str, Any]) -> bool:
        return (part["camera"] == window["camera"] and float(part["opened_t"]) <= window["end"] + MATCH_SLACK_S
                and window["start"] <= _end(part, day_end) + MATCH_SLACK_S)

    labelled = [w for w in today if w["labels"]]
    missed = [w for w in labelled if not any(overlaps(p, w) for p in parts)]
    shadow_only = [p for p in parts if not any(overlaps(p, w) for w in today)]
    gate_people = [p for p in shadow_only if p["camera"] == gate and "person" in (p.get("kinds") or {})]
    return {
        "parts": len(parts), "sounds": summary["would_be_sounds"], "movement": summary["movement"],
        "missed_labelled": len(missed), "today_labelled": len(labelled),
        "motion_only_today": sum(1 for w in today if w["labels"] == []),
        "shadow_only": len(shadow_only),
        "long_parts": sum(1 for p in parts if _end(p, day_end) - float(p["opened_t"]) > LONG_PART_S),
        "gate_people_without_today": len(gate_people),
        "detector_passes": passes,
        "extra_passes": None if base_passes is None else passes - base_passes,
        "crop_passes": sum(1 for r in records if r.get("type") == "look" and r.get("crop")),
        "opening_delay_median_s": round(statistics.median(delays), 2) if delays else None,
        "opening_delay_p90_s": round(sorted(delays)[int(0.9 * (len(delays) - 1))], 2) if delays else None,
        "missed_parts": [{"camera": w["camera"], "start": _clock(w["start"]), "labels": w["labels"]} for w in missed],
    }


# ------------------------------------------------------------- running
class BriefAdmission:
    """Give way to live security work on the detector: never for long at a time, never more than
    budget_share of the elapsed time in all, and never on a missing socket."""

    def __init__(self, socket: Path | None, max_wait_s: float, log: Callable[[str], None],
                 sleep: Callable[[float], None] = time.sleep, budget_share: float = 0.10,
                 clock: Callable[[], float] = time.monotonic) -> None:
        from ...ctl import default_socket_path

        self.path = socket or default_socket_path()
        self.max_wait_s = max_wait_s
        self.log = log
        self.sleep = sleep
        self.checked = 0.0
        self.busy = False
        self.unavailable_logged = False
        self.waited_s = 0.0
        self.day_waited_s = 0.0
        self.budget_share = budget_share
        self.clock = clock
        self.started = clock()
        self.budget_logged = False

    def _busy(self) -> bool:
        from ...ctl import request_runtime_status

        now = time.monotonic()
        if now - self.checked < 2.0:
            return self.busy
        self.checked = now
        try:
            status = request_runtime_status(self.path, timeout=1.0)
        except (OSError, RuntimeError, ValueError) as error:
            if not self.unavailable_logged:
                self.log(f"live status not readable ({type(error).__name__}): not waiting for live work")
                self.unavailable_logged = True
            self.busy = False
            return False
        gate = ((status.get("detector") or {}).get("device_gate") or {})
        queue = gate.get("optional_object_queue") or {}
        self.busy = bool(gate.get("security_waiting") or gate.get("security_active") or gate.get("initial_waiting")
                         or int(queue.get("waiting") or 0) > 0)
        return self.busy

    def __call__(self) -> bool:
        waited = 0.0
        while self._busy() and waited < self.max_wait_s:
            if self.waited_s + waited >= self.budget_share * (self.clock() - self.started):
                if not self.budget_logged:
                    self.log(f"waiting for live work reached {self.budget_share:.0%} of the elapsed time: "
                             "going on without waiting until it is back under")
                    self.budget_logged = True
                break
            self.sleep(0.5)
            waited += 0.5
            self.checked = 0.0
        self.waited_s += waited
        self.day_waited_s += waited
        return True


# Whole days run these; the two costly look-more variants run only around the brief visits
# (unless --full-variants): they took most of the passes and opened nothing more in the trial.
DAY_VARIANT_NAMES = ("current", "lookback_on_hit", "main_closeup", "no_second_pass", "look_on_retrigger")
CASE_WINDOW_S = 600.0  # each side of a brief visit


def day_variants(full: bool) -> tuple[Variant, ...]:
    return VARIANTS if full else tuple(v for v in VARIANTS if v.name in DAY_VARIANT_NAMES)


def variant_named(name: str) -> Variant:
    return next(v for v in VARIANTS if v.name == name)


# The brief visits the live shadow run missed or caught late (owner's cases).
BRIEF_CASES = (
    ("new-camera", "2026-12-21 09:51:29", "Downstairs 21 Dec 09:51:29"),
    ("gate", "2026-12-21 11:32:16", "Gate 21 Dec 11:32:16"),
    ("new-camera", "2026-12-22 10:21:50", "Downstairs 22 Dec 10:21:50"),
    ("new-camera", "2026-12-22 10:25:22", "Downstairs 22 Dec 10:25:22"),
    ("new-camera", "2026-12-22 10:27:04", "Downstairs 22 Dec 10:27:04"),
    ("new-camera", "2026-12-23 21:29:09", "Downstairs 23 Dec 21:29:09 (caught late)"),
)
CASE_VARIANTS = ("current", "followups_1_2_4", "lookback_every_sweep", "lookback_on_hit")


def case_rows(day: date, looks_by_variant: dict[str, list[dict[str, Any]]],
              records_by_variant: dict[str, list[dict[str, Any]]], settings: ShadowSettings,
              only: str | None = None) -> list[dict[str, Any]]:
    """Per brief-visit case on this day: what each variant saw near the moment and whether an incident opened."""
    out = []
    for camera, at_text, name in BRIEF_CASES:
        if only is not None and name != only:
            continue
        at = datetime.strptime(at_text, "%Y-%m-%d %H:%M:%S").timestamp()
        if datetime.fromtimestamp(at).date() != day:
            continue
        row: dict[str, Any] = {"case": name, "camera": camera}
        for variant in CASE_VARIANTS:
            looks = [r for r in looks_by_variant.get(variant, []) if r.get("type") == "look" and r["camera"] == camera
                     and abs(float(r["t"]) - at) <= 15.0]
            seen: dict[str, float] = {}
            best = None
            for look in looks:
                for det in look.get("detections") or ():
                    kind = settings.kind_of(det.get("label", ""))
                    if not kind or not det.get("reporting", True) or float(det["confidence"]) < settings.floor_confidence:
                        continue
                    seen[kind] = max(seen.get(kind, 0.0), float(det["confidence"]))
                    if det.get("found_by", "full") != "crop" and (best is None or det["confidence"] > best[1]):
                        box = det["box"]
                        best = (float(look["t"]), float(det["confidence"]), round(box[3] - box[1], 3))
            opened = [r for r in records_by_variant.get(variant, []) if r.get("type") == "incident"
                      and camera in (r.get("cameras") or []) and at - 30 <= float(r["start_t"]) <= at + 60]
            row[variant] = {
                "opens": bool(opened),
                "seen": ", ".join(f"{k} {v:.2f}" for k, v in sorted(seen.items(), key=lambda kv: -kv[1])) or "nothing",
                "best_normal_pass": None if best is None else
                {"t": _clock(best[0]) + f".{int((best[0] % 1) * 10)}", "confidence": round(best[1], 2),
                 "box_height": best[2]},
            }
        out.append(row)
    return out


def _file_stamp(path: str) -> list[Any]:
    try:
        stat = Path(path).stat()
        return [path, stat.st_size, int(stat.st_mtime)]
    except OSError:
        return [path, None, None]


def detector_fingerprint(config: Any) -> dict[str, Any]:
    """The detector as it shapes raw detections: its settings and the model files (size, mtime)."""
    detector = config.detector.model_dump(mode="json")
    files = [_file_stamp(str(detector.get(name))) for name in ("model_path", "model_xml", "labels_path")
             if detector.get(name)]
    return {"detector": detector, "files": files}


def build_fingerprint() -> str:
    """A hash of the shadow run's code (this build's rules, replay and motion replay)."""
    digest = hashlib.sha256()
    for path in sorted(Path(__file__).parent.glob("*.py")):
        digest.update(path.name.encode())
        digest.update(path.read_bytes())
    return digest.hexdigest()[:12]


def run_key(window: str | None, settings: ShadowSettings, config: Any, variants: Iterable[Variant]) -> str:
    """What makes a replay's results: a change to any of these makes a new run (done days are not reused)."""
    payload = {"window": window or "", "settings": settings.as_record(),
               "variants": [vars(v) if not hasattr(v, "__dataclass_fields__") else
                            {f: getattr(v, f) for f in v.__dataclass_fields__} for v in variants],
               "detector": detector_fingerprint(config), "build": build_fingerprint(),
               "motion": config.motion_qualification.model_dump(mode="json")}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()[:12]


def detections_key(config: Any, floor: float, rows: list[dict[str, Any]], widths: Any,
                   main_rows: Iterable[dict[str, Any]] = ()) -> str:
    """Raw detections are reusable while the detector, its floor, the recordings, their label corrections
    (the main stream's too, for close-ups) and the frame widths stay."""
    payload = {"detector": detector_fingerprint(config), "floor": floor, "widths": widths,
               "files": [_file_stamp(str(row["path"])) for row in rows]}
    corrected = [[str(row["path"]), row["label_correction_s"]] for row in (*rows, *main_rows)
                 if row.get("label_correction_s")]
    if corrected:  # corrected labels move the frame times the detections are keyed by
        payload["label_corrections"] = corrected
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()[:12]


def load_detections(path: Path) -> dict[tuple, Any]:
    if not path.is_file():
        return {}
    out: dict[tuple, Any] = {}
    with gzip.open(path, "rt") as handle:
        for line in handle:
            key, objects = json.loads(line)
            out[tuple(key[:3]) + ((tuple(key[3]),) if len(key) > 3 else ())] = objects
    return out


def save_detections(path: Path, cache: dict[tuple, Any]) -> None:
    write_jsonl_gz_raw(path, ([list(key[:3]) + ([list(key[3])] if len(key) > 3 else []), objects]
                              for key, objects in cache.items()))


def write_jsonl_gz_raw(path: Path, items: Iterable[Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    with gzip.open(tmp, "wt") as handle:
        for item in items:
            handle.write(json.dumps(item, separators=(",", ":")) + "\n")
    tmp.replace(path)


def recordings_free_share(config: Any, override: str | None, log: Callable[[str], None]) -> float | None:
    """The lowest free share among the volumes that hold recordings (the config's media storage), or None."""
    if override:
        paths = [override]
    else:
        paths = [loc.path for loc in config.media_storage.locations if loc.enabled and "recordings" in loc.roles]
    shares = {}
    for path in paths:
        share = free_share(Path(path))
        if share is None:
            log(f"recordings volume {path}: free space cannot be read")
        else:
            shares[path] = share
    if not shares:
        log("no recordings volume readable: days go newest first")
        return None
    log("recordings volumes free: " + ", ".join(f"{p} {v:.0%}" for p, v in shares.items()))
    return min(shares.values())


def _hours_per_day(measured: dict[str, Any] | None) -> float | None:
    """The measured hours per recorded day; None (unknown, never "under the limit") when missing or zero."""
    try:
        value = float((measured or {}).get("hours_per_recorded_day") or 0.0)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def _memory() -> str:
    """Total and available memory, from /proc/meminfo (Linux)."""
    try:
        info = dict(line.split(":", 1) for line in Path("/proc/meminfo").read_text().splitlines() if ":" in line)
        total = int(info["MemTotal"].split()[0]) / 1e6
        available = int(info["MemAvailable"].split()[0]) / 1e6
        return f"{total:.1f} GB total, {available:.1f} GB available"
    except (OSError, KeyError, ValueError):
        return "unknown"


def free_share(path: Path) -> float | None:
    try:
        usage = shutil.disk_usage(path)
    except OSError:
        return None
    return usage.free / usage.total if usage.total else None


def span(day: date, window: str | None) -> tuple[float, float]:
    """The part of a day to replay: all of it, or --window HH:MM-HH:MM."""
    start, end = day_bounds(day)
    if not window:
        return start, end
    a, _, b = window.partition("-")

    def at(text: str) -> float:
        hours, _, minutes = text.partition(":")
        return datetime(day.year, day.month, day.day, int(hours), int(minutes or 0)).timestamp()
    return at(a), (at(b) if b not in ("", "24:00") else end)


def parse_hours(day: date, text: str) -> list[tuple[float, float]]:
    return [span(day, part.strip()) for part in text.split(",") if part.strip()]


def merge_windows(windows: Iterable[tuple[float, float]]) -> list[tuple[float, float]]:
    out: list[tuple[float, float]] = []
    for a, b in sorted(windows):
        if out and a <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], b))
        else:
            out.append((a, b))
    return out


def within(windows: Iterable[tuple[float, float]], t: float) -> bool:
    return any(a <= t < b for a, b in windows)


def calibration_windows(day: date, args: argparse.Namespace, live_looks: list[dict[str, Any]],
                        settings: ShadowSettings) -> list[tuple[float, float]]:
    """--window if given, else --calibration-hours plus the busiest hour of every camera but the gate, and up to
    two more for a camera whose live looks there would be too few to judge."""
    if args.window:
        return [span(day, args.window)]
    windows = merge_windows(parse_hours(day, args.calibration_hours))
    seen: dict[str, list[float]] = defaultdict(list)
    for look in live_looks:
        if look.get("status", "ok") == "ok" and _strong_kinds(look, settings, "full"):
            seen[look["camera"]].append(float(look["t"]))
    day_start = day_bounds(day)[0]
    for camera, times in sorted(seen.items()):
        for extra in range(3):
            left = [t for t in times if not within(windows, t)]
            enough = len(times) - len(left) >= 1.2 * args.min_calibration_pairs
            if not left or (enough and (extra or camera == args.gate_camera)):
                break
            hours: dict[int, int] = defaultdict(int)
            for t in left:
                hours[int((t - day_start) // 3600)] += 1
            busiest = max(sorted(hours), key=lambda h: hours[h])
            windows = merge_windows([*windows, (day_start + 3600 * busiest, day_start + 3600 * (busiest + 1))])
    return windows


class Runner:
    def __init__(self, args: argparse.Namespace, config: Any, log: Callable[[str], None]) -> None:
        self.args = args
        self.config = config
        self.log = log
        self.out = args.out_dir
        thresholds = dict(config.shadow_run.thresholds)
        self.settings = ShadowSettings.from_record(thresholds)
        self.replay = ReplaySettings(looks_per_minute=args.looks_per_minute, max_pause_s=1e9)
        self.shadow_path = args.database_dir / "shadow-run.sqlite3"
        main_db = args.database_dir / "survng.sqlite3"
        self.main_db = main_db if main_db.is_file() else None
        self.by_id = {c.id: c for c in config.cameras}
        self.cameras = list(self.by_id) if args.cameras == "all" else [c for c in args.cameras.split(",") if c]
        self.gate = args.gate_camera
        from ..scene_zone_admission import establishment_zone_policy

        self.facts = {}
        continuous = continuous_from_shadow(self.shadow_path, self.cameras)
        for camera in self.cameras:
            try:
                policy = establishment_zone_policy(self.by_id[camera])
            except Exception:
                policy = None
            self.facts[camera] = CameraFacts(policy=policy, trusted=True, continuous=camera in continuous)
        hardware = config.hardware_acceleration if args.hw_decode else None
        widths = widths_from_shadow(self.shadow_path)
        ffmpeg = config.ffmpeg_path or "ffmpeg"
        self.ffmpeg = ffmpeg
        # Looks move forward through a day: one decoder per camera streams on (SequentialFrames).
        self.frames = SequentialFrames(args.recording_index, ffmpeg, widths, self.replay, hardware=hardware)
        # Main-stream frames only at the moment a close-up needs one.
        main_replay = ReplaySettings(default_width=args.main_width, frame_tolerance_s=self.replay.frame_tolerance_s,
                                     decode_ahead_s=0.25)
        self.main_frames = RecordingFrames(args.recording_index, ffmpeg, {}, main_replay, hardware=hardware,
                                           sources=("main",))
        self.admission = BriefAdmission(args.socket, args.max_wait_s, log)
        self.stages: dict[str, float] = defaultdict(float)
        self._detect_lock = threading.Lock()
        self.last_stats: dict[str, dict[str, Any]] = {}
        self.live_offsets: dict[str, float] = {}  # recorded minus live time per camera (--shift-looks-to-live)
        self.cache_files: dict[str, tuple[Path, dict]] = {}
        self.cache_saved: dict[str, float] = {}
        self._raw_detect = self._detector()

    def detect(self, image: Any) -> list[dict[str, Any]]:
        """The detector, one call at a time (cameras run side by side), timed."""
        with self._detect_lock:
            began = time.monotonic()
            try:
                return self._raw_detect(image)
            finally:
                self.stages["detector_s"] += time.monotonic() - began
                self.stages["detector_calls"] += 1

    def close(self) -> None:
        self.frames.close()

    def frame_at(self, camera: str, t: float) -> Any:
        began = time.monotonic()
        try:
            return self.frames.frame_at(camera, t)
        finally:
            self.stages["decode_s"] += time.monotonic() - began

    def main_frame_at(self, camera: str, t: float) -> Any:
        began = time.monotonic()
        try:
            return self.main_frames.frame_at(camera, t)
        finally:
            self.stages["main_decode_s"] += time.monotonic() - began
            self.stages["main_decode_calls"] += 1

    def _detector(self) -> Callable[[Any], list[dict[str, Any]]]:
        from ..detector import OpenVinoDetector

        device = self.args.device or self.config.detector.device
        detector = OpenVinoDetector(self.config.detector.model_copy(update={"device": device, "cache_enabled": False}))
        floor = self.settings.floor_confidence

        def detect(image):
            objects = detector.detect(image, confidence_threshold=floor)
            return [item for item in objects if isinstance(item, dict) and "box" in item]
        return detect

    def motion(self, camera: str, day: date, start: float, end: float) -> MotionTrack:
        rows = self.frames._rows(camera, start, end)
        began = time.monotonic()
        try:
            return motion_pass(self.by_id[camera], self.config.motion_qualification, rows, start, end,
                               self.out / "motion-cache", day.isoformat(), self.ffmpeg, log=self.log,
                               chunks=self.args.motion_workers, warmup_s=self.args.motion_warmup_s,
                               uncorrected_rows=self.frames._rows(camera, start, end, corrected=False))
        finally:
            self.stages["motion_s"] += time.monotonic() - began

    def run_variant(self, variant: Variant, camera: str, start: float, end: float, inputs: list[Any],
                    sweep_times: list[float] | None, track: MotionTrack | None,
                    cache: dict, look_shift_s: float = 0.0) -> tuple[list[dict], list[dict], int]:
        """(the inputs it produced: looks and triggers; that camera's engine records; detector passes run)."""
        records: list[dict[str, Any]] = []
        settings = ShadowSettings.from_record({**self.settings.as_record(), "sweep_followups_s": list(variant.followups),
                                               **{k: list(v) if isinstance(v, tuple) else v for k, v in variant.settings}})
        sim = CameraReplay(camera, settings, self.replay, inputs, self.facts[camera], self.frame_at,
                           self.detect, self.admission, records.append, sweep_times=sweep_times, motion=track,
                           crop_source=variant.crop_source, main_frames=self.main_frame_at,
                           lookback_on_hit=variant.lookback_on_hit, detections_cache=cache,
                           look_shift_s=look_shift_s, live_offset_s=self.live_offsets.get(camera, 0.0),
                           checkpoint=lambda: self.checkpoint(camera))
        sim.run(start, end)
        self.last_stats[camera] = {"frame_offsets": sim.frame_offsets, "missing_frames": sim.missing_frames,
                                   "missing_ring_frames": sim.missing_ring_frames}
        return records, list(sim.engine.records), sim.passes

    def run_windows(self, camera: str, windows: list[tuple[float, float]], inputs: list[Any],
                    sweep_times: list[float] | None, track: MotionTrack | None, cache: dict,
                    look_shift_s: float = 0.0) -> dict[str, Any]:
        """The current rules on one camera over the calibration hours, each from a fresh start."""
        out: dict[str, Any] = {"records": [], "engine": [], "passes": 0, "frame_offsets": [], "missing_frames": 0,
                               "missing_ring_frames": 0}
        for a, b in windows:
            records, engine_records, passes = self.run_variant(
                VARIANTS[0], camera, a, b, [i for i in inputs if a <= float(i.t) < b],
                None if sweep_times is None else [t for t in sweep_times if a <= t < b], track, cache, look_shift_s)
            out["records"] += records
            out["engine"] += engine_records
            out["passes"] += passes
            for name in ("frame_offsets", "missing_frames", "missing_ring_frames"):
                out[name] += self.last_stats[camera][name]
        return out

    def each_camera(self, work: Callable[[str], Any]) -> dict[str, Any]:
        """work(camera) for every camera side by side (threads; the detector is one call at a time)."""
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=max(1, len(self.cameras))) as pool:
            futures = {camera: pool.submit(work, camera) for camera in self.cameras}
            return {camera: future.result() for camera, future in futures.items()}

    def run_variants(self, camera: str, start: float, end: float, inputs: list[Any],
                     sweep_times: list[float] | None, track: MotionTrack | None, cache: dict,
                     variants: Iterable[Variant] = VARIANTS) -> dict[str, list[dict[str, Any]]]:
        """Every variant on one camera, in order, sharing the camera's detections (saved after each)."""
        out = {}
        for variant in variants:
            out[variant.name] = self.run_variant(variant, camera, start, end, inputs, sweep_times, track, cache)[0]
            self.save_cache(camera)
        return out

    def day_caches(self, day: date, start: float, end: float) -> dict[str, dict]:
        """The day's detections per camera, from the detections cache (shared by calibration and the day)."""
        caches: dict[str, dict] = {}
        for camera in self.cameras:
            rows = self.frames._rows(camera, start, end)
            main_rows = self.main_frames._rows(camera, start, end)
            widths = [self.frames.widths.get(camera), self.args.main_width]

            def cache_path(rows: list[dict[str, Any]], main_rows: Iterable[dict[str, Any]] = (),
                           camera: str = camera, widths: list[Any] = widths) -> Path:
                dkey = detections_key(self.config, self.settings.floor_confidence, rows, widths, main_rows)
                return self.out / "detections-cache" / f"{camera}-{day.isoformat()}-{dkey}.jsonl.gz"

            path = cache_path(rows, main_rows)
            caches[camera] = load_detections(path)
            spans = segment_times.corrected_spans([*rows, *main_rows], 2 * self.replay.frame_tolerance_s)
            if spans and not path.is_file():
                # Detections made under the uncorrected labels stay good away from the corrected times.
                old = load_detections(cache_path(self.frames._rows(camera, start, end, corrected=False)))
                caches[camera] = {key: objects for key, objects in old.items()
                                  if not any(a <= float(key[1]) <= b for a, b in spans)}
            self.cache_files[camera] = (path, caches[camera])
            self.cache_saved[camera] = time.monotonic()
            if caches[camera]:
                self.log(f"{camera} {day.isoformat()}: {len(caches[camera])} detections reused")
        return caches

    def save_cache(self, camera: str) -> None:
        entry = self.cache_files.get(camera)
        if entry is not None:
            save_detections(entry[0], entry[1])
            self.cache_saved[camera] = time.monotonic()

    def checkpoint(self, camera: str) -> None:
        """Save a camera's detections at least every 30 minutes, so a restart does not lose hours."""
        if time.monotonic() - self.cache_saved.get(camera, time.monotonic()) >= 1800:
            self.save_cache(camera)

    def all_cameras(self, start: float, end: float, inputs: dict[str, list[Any]],
                    sweeps: dict[str, list[float]] | None, tracks: dict[str, Any],
                    caches: dict[str, dict], variants: Iterable[Variant] = VARIANTS) -> dict[str, dict[str, list]]:
        """The cameras side by side (one thread each; the detector is shared, one call at a time)."""
        from concurrent.futures import ThreadPoolExecutor

        variants = list(variants)
        with ThreadPoolExecutor(max_workers=max(1, len(self.cameras))) as pool:
            futures = {camera: pool.submit(self.run_variants, camera, start, end, inputs.get(camera, []),
                                           None if sweeps is None else sweeps.get(camera, []), tracks.get(camera),
                                           caches.setdefault(camera, {}), variants) for camera in self.cameras}
            return {camera: future.result() for camera, future in futures.items()}

    def day_inputs(self, day: date, start: float, end: float) -> tuple[dict[str, list[Any]], str, bool]:
        stored = inputs_from_shadow(self.shadow_path, start, end, self.cameras)
        if stored is not None:
            return stored, "shadow store", True
        return inputs_from_events(self.args.database_dir / "survng.sqlite3", start, end, self.cameras), \
            "today's stored motion decisions and events", False


def _merge_cameras(per_camera: dict[str, list[dict[str, Any]]],
                   settings: ShadowSettings) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """One day's records across cameras, regrouped by one engine over the looks in time order (cross-camera joins)."""
    inputs = []
    for records in per_camera.values():
        inputs += [r for r in records if r.get("type") in ("look", "trigger", "doorbell", "gap")]
    inputs.sort(key=lambda r: float(r["t"]))
    return list(replay_engine(inputs, settings).records), inputs


def write_jsonl_gz(path: Path, records: Iterable[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    with gzip.open(tmp, "wt") as handle:
        for record in records:
            handle.write(json.dumps(record, separators=(",", ":"), default=str) + "\n")
    tmp.replace(path)


def pack(results: Path, target: Path) -> None:
    """One run's results into one .tgz (no pictures, no stream URLs or secrets are ever written there)."""
    with tarfile.open(target.with_suffix(".tmp"), "w:gz") as archive:
        archive.add(results, arcname="shadow-replays")
    target.with_suffix(".tmp").replace(target)


def render_tables(results: dict[str, Any]) -> str:
    lines = []
    columns = ("parts", "sounds", "missed_labelled", "shadow_only", "long_parts", "gate_people_without_today",
               "extra_passes", "opening_delay_median_s", "opening_delay_p90_s")
    for day, body in sorted(results.items()):
        lines.append(f"{day}  run {body.get('run', '')}  ({body['note']}){'' if body['calibrated'] else '  NOT CALIBRATED: ' + body['why']}")
        lines.append("  " + f"{'variant':22}" + "".join(f"{c[:14]:>15}" for c in columns))
        for name, row in body["variants"].items():
            luck_marks = row.get("within_luck") or {}
            cells = [f"{str(row.get(c, '')) + ('~' if name != 'current' and luck_marks.get(c) else ''):>15}"
                     for c in columns]
            lines.append("  " + f"{name:22}" + "".join(cells))
        spread = body.get("luck_spread")
        if spread:
            lines.append("  luck spread (looks 0.2 s later or earlier, calibration hours only): "
                         + ", ".join(f"{k} {v}" for k, v in spread.items())
                         + "; ~ marks a difference from current no larger than that")
        lines.append("")
    lines.append("Opening delays are on the replay's clock; live delay is estimated, not measured.")
    return "\n".join(lines)


LOOK_PAIR_S = 0.3
LUCK_SHIFT_S = 0.2
LUCK_METRICS = ("parts", "sounds", "missed_labelled", "shadow_only")


NORMAL_MIN_PAIRS = 50
CAMERA_WARN_SHARE = 0.90


def _found_by(det: dict[str, Any], look: dict[str, Any]) -> str:
    """found_by as recorded; for older looks without it, every detection on a crop look counts as crop."""
    return str(det.get("found_by") or ("crop" if look.get("crop") else "full"))


def _strong_kinds(look: dict[str, Any], settings: ShadowSettings, found_by: str | None = None) -> frozenset[str]:
    return frozenset(kind for d in look.get("detections") or ()
                     if (kind := settings.kind_of(d.get("label", ""))) and d.get("reporting", True)
                     and float(d.get("confidence") or 0) >= settings.strong_confidence
                     and (found_by is None or _found_by(d, look) == found_by))


def pair_looks(live_looks: list[dict[str, Any]], replay_looks: list[dict[str, Any]],
               within: float = LOOK_PAIR_S) -> dict[str, dict[str, Any]]:
    """Per camera: live and replayed looks paired one to one within ``within`` s, nearest first."""
    out: dict[str, dict[str, Any]] = {}
    for camera in sorted({r["camera"] for r in live_looks} | {r["camera"] for r in replay_looks}):
        live = sorted((r for r in live_looks if r["camera"] == camera and r.get("status", "ok") == "ok"),
                      key=lambda r: float(r["t"]))
        replay = sorted((r for r in replay_looks if r["camera"] == camera and r.get("status", "ok") == "ok"),
                        key=lambda r: float(r["t"]))
        times = [float(r["t"]) for r in replay]
        candidates = []
        for i, a in enumerate(live):
            t = float(a["t"])
            lo = bisect.bisect_left(times, t - within)
            for j in range(lo, len(replay)):
                if times[j] > t + within:
                    break
                candidates.append((abs(times[j] - t), i, j))
        candidates.sort()
        used_live: set[int] = set()
        used_replay: set[int] = set()
        pairs = []
        for _gap, i, j in candidates:
            if i in used_live or j in used_replay:
                continue
            used_live.add(i)
            used_replay.add(j)
            pairs.append((live[i], replay[j]))
        out[camera] = {"pairs": pairs, "live_only": len(live) - len(pairs), "replay_only": len(replay) - len(pairs)}
    return out


def _measure(pairs: list[tuple[dict, dict]], settings: ShadowSettings, found_by: str | None,
             both_ran_crop: bool = False, nonempty: bool = True) -> dict[str, Any]:
    considered = agree = 0
    for a, b in pairs:
        if both_ran_crop and not (a.get("crop") and b.get("crop")):
            continue
        ka, kb = _strong_kinds(a, settings, found_by), _strong_kinds(b, settings, found_by)
        if nonempty and not (ka or kb):
            continue
        considered += 1
        agree += int(ka == kb)
    return {"pairs": considered, "agree": agree, "share": round(agree / considered, 3) if considered else None}


def look_agreement(live_looks: list[dict[str, Any]], replay_looks: list[dict[str, Any]],
                   settings: ShadowSettings, within: float = LOOK_PAIR_S,
                   min_pairs: int = NORMAL_MIN_PAIRS) -> dict[str, Any]:
    """Live and replayed looks paired one to one within ``within`` s, compared three ways:

    - normal: the normal (full-frame) pass's strong kinds, on pairs where either side saw something:
      the pass mark (see judge; at least NORMAL_MIN_PAIRS such pairs);
    - zoom: the zoomed pass's strong kinds, on pairs where both ran it and either saw something:
      reported, no pass mark;
    - overall: every pair, all kinds; for information only (mostly empty looks on both sides).
    """
    paired = pair_looks(live_looks, replay_looks, within)
    per_camera: dict[str, Any] = {}
    every: list[tuple[dict, dict]] = []
    disagreements = []
    for camera, item in paired.items():
        pairs = item["pairs"]
        every += pairs
        offsets = [float(b["t"]) - float(a["t"]) for a, b in pairs]
        per_camera[camera] = {
            "normal": _measure(pairs, settings, "full"), "zoom": _measure(pairs, settings, "crop", both_ran_crop=True),
            "overall": _measure(pairs, settings, None, nonempty=False),
            "live_only": item["live_only"], "replay_only": item["replay_only"],
            "offset_median_s": round(statistics.median(offsets), 3) if offsets else None}
        for a, b in pairs:
            ka, kb = _strong_kinds(a, settings, "full"), _strong_kinds(b, settings, "full")
            if ka != kb:
                disagreements.append({"type": "normal_pass_disagreement", "camera": camera,
                                      "live_frame_t": _clock_ms(a["t"]), "replay_frame_t": _clock_ms(b["t"]),
                                      "gap_s": round(float(b["t"]) - float(a["t"]), 3),
                                      "live_saw": sorted(ka), "replay_saw": sorted(kb),
                                      "live_width": a.get("width"), "replay_width": b.get("width"),
                                      "live": _look_line(a, settings), "replay": _look_line(b, settings)})
    normal = _measure(every, settings, "full")
    warnings = [f"{camera}: normal pass agrees on {c['normal']['share']:.0%} ({c['normal']['agree']}/"
                f"{c['normal']['pairs']})" for camera, c in per_camera.items()
                if c["normal"]["share"] is not None and c["normal"]["share"] < CAMERA_WARN_SHARE]
    overall = _measure(every, settings, None, nonempty=False)
    return {
        "normal": normal, "zoom": _measure(every, settings, "crop", both_ran_crop=True),
        "overall": {**overall, "note": "information only: mostly empty looks on both sides"},
        "share": normal["share"], "pairs": normal["pairs"], "agree": normal["agree"],
        "enough_pairs": normal["pairs"] >= min_pairs, "min_pairs": min_pairs, "camera_warnings": warnings,
        "live_only": sum(c["live_only"] for c in per_camera.values()),
        "replay_only": sum(c["replay_only"] for c in per_camera.values()),
        "unpaired": sum(c["live_only"] + c["replay_only"] for c in per_camera.values()),
        "per_camera": per_camera, "normal_pass_disagreements": disagreements[:200],
    }


def _clock_ms(t: Any) -> str:
    return datetime.fromtimestamp(float(t)).strftime("%H:%M:%S.%f")[:-4]


def part_coverage(live_parts: list[dict[str, Any]], replay_parts: list[dict[str, Any]],
                  day_end: float) -> dict[str, Any]:
    """Parts by coverage, both ways: covered when a part on the other side shares a kind and overlaps it."""
    def covers(a: dict[str, Any], b: dict[str, Any]) -> bool:
        return (a["camera"] == b["camera"] and bool(set(a.get("kinds") or {}) & set(b.get("kinds") or {}))
                and float(a["opened_t"]) <= _end(b, day_end) and float(b["opened_t"]) <= _end(a, day_end))

    live_by = [[j for j, b in enumerate(replay_parts) if covers(a, b)] for a in live_parts]
    replay_by = [[i for i, a in enumerate(live_parts) if covers(a, b)] for b in replay_parts]
    return {
        "live_parts": len(live_parts), "live_covered": sum(1 for c in live_by if c),
        "replay_parts": len(replay_parts), "replay_covered": sum(1 for c in replay_by if c),
        "splits": [_brief(live_parts[i]) | {"into": len(c)} for i, c in enumerate(live_by) if len(c) > 1],
        "merges": [_brief(replay_parts[j]) | {"of": len(c)} for j, c in enumerate(replay_by) if len(c) > 1],
        "live_not_covered": [_brief(live_parts[i]) for i, c in enumerate(live_by) if not c],
        "replay_not_covered": [_brief(replay_parts[j]) for j, c in enumerate(replay_by) if not c],
        "note": "for information: a small sample, not a pass mark",
    }


def within_luck(row: dict[str, Any], current: dict[str, Any], spread: dict[str, float] | None) -> dict[str, bool]:
    """Per metric: is this variant's difference from current no larger than the luck spread?"""
    if not spread:
        return {}
    return {m: abs((row.get(m) or 0) - (current.get(m) or 0)) <= spread.get(m, 0) for m in LUCK_METRICS}


def brief_visit_windows(runner: Runner, day: date, start: float, end: float, inputs: dict[str, list[Any]],
                        sweeps: dict[str, list[float]] | None, tracks: dict[str, Any],
                        caches: dict[str, dict]) -> list[dict[str, Any]]:
    """The case variants only around each brief visit on this day: the same window and start for all."""
    rows = []
    for camera, at_text, name in BRIEF_CASES:
        at = datetime.strptime(at_text, "%Y-%m-%d %H:%M:%S").timestamp()
        if datetime.fromtimestamp(at).date() != day or camera not in runner.cameras:
            continue
        a, b = max(start, at - CASE_WINDOW_S), min(end, at + CASE_WINDOW_S)
        if b <= a:
            continue
        window_inputs = [i for i in inputs.get(camera, []) if a <= float(i.t) < b]
        window_sweeps = None if sweeps is None else [t for t in sweeps.get(camera, []) if a <= t < b]
        per_variant = runner.run_variants(camera, a, b, window_inputs, window_sweeps, tracks.get(camera),
                                          caches.setdefault(camera, {}),
                                          [variant_named(n) for n in CASE_VARIANTS])
        looks_by_variant, records_by_variant = {}, {}
        for name_, records in per_variant.items():
            merged, looks = _merge_cameras({camera: records}, runner.settings)
            looks_by_variant[name_], records_by_variant[name_] = looks, merged
        for row in case_rows(day, looks_by_variant, records_by_variant, runner.settings, only=name):
            rows.append(row | {"window": f"{_clock(a)}-{_clock(b)}", "brief_visits_only": True})
    return rows


def calibrate(runner: Runner, day: date) -> dict[str, Any]:
    """23 Dec from recordings against the live looks in the shadow store."""
    start, end = span(day, runner.args.window)  # motion and detections are the whole day's, which reuses them
    stored = read_store(runner.shadow_path, day) if runner.shadow_path.is_file() else []
    windows = calibration_windows(day, runner.args, [r for r in stored if r["type"] == "look"], runner.settings)
    live_inputs = [r for r in stored if within(windows, float(r["t"]))]
    if not live_inputs:
        return {"calibrated": False, "why": f"no live looks for {day.isoformat()} in the shadow store"}
    live_records = list(replay_engine(live_inputs, runner.settings).records)
    live_parts = stretch_rows(live_records)
    live_sounds = sum(1 for r in live_records if r["type"] == "sound")
    live_looks = [r for r in live_inputs if r["type"] == "look"]
    inputs, _source, _stored = runner.day_inputs(day, start, end)
    stored_sweeps = sweeps_from_shadow(runner.shadow_path, start, end, runner.cameras)
    out: dict[str, Any] = {
        "day": day.isoformat(), "hours": [f"{_clock(a)}-{_clock(b)}" for a, b in windows], "live": {
            "parts": len(live_parts), "sounds": live_sounds,
            "zoomed_passes": sum(1 for r in live_looks if r.get("crop")),
            "sweeps": sum(within(windows, t) for v in stored_sweeps.values() for t in v)}}
    runner.log(f"calibration hours: {', '.join(out['hours'])}")
    tracks = {camera: runner.motion(camera, day, start, end) for camera in runner.cameras}
    caches = runner.day_caches(day, start, end)  # the day's detections: calibration and the day share them

    def motion_flags(offsets: dict[str, float]) -> float | None:
        agree = total = 0
        for look in live_looks:
            track = tracks.get(look["camera"])
            if track is None or look.get("status") != "ok":
                continue
            t = float(look["t"]) + offsets.get(look["camera"], 0.0)
            agree += int((track.motion_box(t, runner.settings.motion_max_age_s) is not None) == bool(look.get("motion")))
            total += 1
        return round(agree / total, 3) if total else None

    if runner.args.shift_looks_to_live:
        out["live_offset"] = measure_live_offsets(runner, [r for r in stored if r["type"] == "look"], windows)
        runner.live_offsets = applied_offsets(out)
        out["motion_flag_agreement_unshifted"] = motion_flags({})
        for camera, item in out["live_offset"]["per_camera"].items():
            runner.log(live_offset_line(camera, item))
    out["motion_flag_agreement"] = motion_flags(runner.live_offsets)
    for label, sweeps in (("stored_sweeps", stored_sweeps), ("replayed_sweeps", None)):
        # The cameras side by side, as on a day (and as the projection assumes).
        def calibration_run(camera: str, sweeps: dict[str, list[float]] | None = sweeps) -> Any:
            return runner.run_windows(camera, windows, inputs.get(camera, []),
                                      None if sweeps is None else sweeps.get(camera, []), tracks[camera],
                                      caches[camera])

        runs = runner.each_camera(calibration_run)
        per_camera = {camera: runs[camera]["records"] for camera in runner.cameras}
        engines: list[dict[str, Any]] = [r for camera in runner.cameras for r in runs[camera]["engine"]]
        passes = sum(runs[camera]["passes"] for camera in runner.cameras)
        merged, looks = _merge_cameras(per_camera, runner.settings)
        replay_parts = stretch_rows(merged)
        match = match_parts(live_parts, replay_parts, end)
        offsets = sorted(abs(o) for stats in runs.values() for o in stats["frame_offsets"])
        match["frames"] = {
            "offset_median_s": round(statistics.median(offsets), 3) if offsets else None,
            "offset_p90_s": round(offsets[int(0.9 * (len(offsets) - 1))], 3) if offsets else None,
            "offset_max_s": round(offsets[-1], 3) if offsets else None,
            "looks_without_a_recorded_frame": sum(s["missing_frames"] for s in runs.values()),
            "ring_looks_without_a_recorded_frame": sum(s["missing_ring_frames"] for s in runs.values()),
        }
        replay_looks = [r for r in looks if r.get("type") == "look"]
        match["looks"] = look_agreement(live_looks, replay_looks, runner.settings,
                                        min_pairs=runner.args.min_calibration_pairs)
        match["coverage"] = part_coverage(live_parts, replay_parts, end)
        if label == "stored_sweeps":
            out["only_live_detail"] = only_live_detail(live_parts, replay_parts, live_looks, replay_looks, end,
                                                       runner.settings) + match["looks"]["normal_pass_disagreements"]
            out["stability"] = pass_stability(runner, replay_looks, tracks, runner.live_offsets)
            out["clock_offset"] = clock_offset(runner, live_looks)
        out[label] = {**match, "sounds": sum(1 for r in merged if r["type"] == "sound"),
                      "zoomed_passes": sum(1 for r in looks if r.get("type") == "look" and r.get("crop")),
                      "sweeps": sum(1 for r in engines if r.get("type") == "window" and r.get("outcome") == "sweep"),
                      "detector_passes": passes}
    out["luck"] = luck(runner, windows, inputs, stored_sweeps, tracks, caches)
    # The pass mark is look agreement: looks paired within 0.3 s seeing the same kinds at strong
    # confidence, against how well the replay agrees with itself 0.2 s apart in the same hours.
    # Parts are for information (a brief subject seen 0.2 s apart can make or lose one).
    # Days with a shadow store use the stored-sweeps verdict, days without one the replayed one.
    for label in ("stored_sweeps", "replayed_sweeps"):
        out[label]["calibrated"], out[label]["why"] = judge(out[label]["looks"], out["luck"]["self_agreement"]["normal"])
    out["calibrated"] = out["stored_sweeps"]["calibrated"]
    out["why"] = out["stored_sweeps"]["why"]
    for camera in runner.cameras:
        runner.save_cache(camera)
    return out


def judge(looks: dict[str, Any], itself: dict[str, Any]) -> tuple[bool, str]:
    """(calibrated, why not): the normal pass within CALIBRATION_MARGIN of the replay's own agreement 0.2 s
    apart, overall and on every camera where either side saw something, each on enough pairs."""
    needs = looks["min_pairs"]
    checks = [("the normal pass", looks["share"], looks["pairs"], itself["overall"])]
    checks += [(f"{camera}'s normal pass", c["normal"]["share"], c["normal"]["pairs"],
                itself["per_camera"].get(camera) or {"share": None})
               for camera, c in looks["per_camera"].items() if c["normal"]["pairs"]]
    problems = []
    for name, share, pairs, own in checks:
        if pairs < needs or share is None or own["share"] is None:
            problems.append(f"{name}: too few to judge, {pairs} pairs where either side saw something (needs {needs})")
        elif share < own["share"] - CALIBRATION_MARGIN - 1e-9:
            problems.append(f"{name} agrees on {share:.1%} of {pairs} pairs where either side saw something (needs "
                            f"{own['share'] - CALIBRATION_MARGIN:.1%}: the replay agrees with itself on "
                            f"{own['share']:.1%} at 0.2 s)")
    return not problems, "; ".join(problems)


JITTERS = ((4, 0, 1.0), (-4, 0, 1.0), (0, 4, 1.0), (0, -4, 1.0), (0, 0, 1.05), (0, 0, 0.95))  # px at 640 wide


def _raw_strong(objects: list[dict[str, Any]] | None, settings: ShadowSettings) -> frozenset[str]:
    """Strong kinds straight from the detector (no zone rule: the same region is compared with itself)."""
    return frozenset(kind for o in objects or () if (kind := settings.kind_of(str(o.get("label") or "")))
                     and float(o.get("confidence") or 0) >= settings.strong_confidence)


def _jitter(region: tuple[int, int, int, int], dx: float, dy: float, scale: float, width: int,
            height: int) -> tuple[int, int, int, int]:
    x1, y1, x2, y2 = region
    cx, cy = (x1 + x2) / 2 + dx, (y1 + y2) / 2 + dy
    hw, hh = (x2 - x1) * scale / 2, (y2 - y1) * scale / 2
    return (max(0, int(cx - hw)), max(0, int(cy - hh)), min(width, int(cx + hw + 0.999)),
            min(height, int(cy + hh + 0.999)))


def pass_stability(runner: Runner, replay_looks: list[dict[str, Any]], tracks: dict[str, Any],
                   offsets: dict[str, float] | None = None) -> dict[str, Any]:
    """Is the second pass itself steady? At moments where the replay ran the zoomed pass: the same region
    0.2 s earlier and later, and the region moved by a few pixels or scaled 5 % either way, for the zoomed
    pass (sub-stream) and the main-stream close-up alike. Agreement counts pairs where either saw something."""
    from .runtime import _crop_region

    settings = runner.settings
    moments = sorted((r for r in replay_looks if r.get("crop")), key=lambda r: (r["camera"], float(r["t"])))
    n = runner.args.stability_moments
    if len(moments) > n:
        step = len(moments) / n
        moments = [moments[int(i * step)] for i in range(n)]
    tally: dict[str, dict[str, Any]] = {name: {"time": [0, 0], "jitter": [0, 0], "missing_frames": 0}
                                        for name in ("zoom", "main_closeup")}
    skipped = 0

    def record(name: str, check: str, base: frozenset[str], other: frozenset[str]) -> None:
        if base or other:
            tally[name][check][0] += 1
            tally[name][check][1] += int(base == other)

    for look in moments:
        camera = look["camera"]
        t = float(look["t"]) + (offsets or {}).get(camera, 0.0)  # the recorded time of the look's picture
        track = tracks.get(camera)
        box = track.motion_box(t, settings.motion_max_age_s) if track is not None else None
        if box is None:
            skipped += 1
            continue
        for name, reader in (("zoom", runner.frame_at), ("main_closeup", runner.main_frame_at)):
            before = reader(camera, t - LUCK_SHIFT_S)
            found = reader(camera, t)
            after = reader(camera, t + LUCK_SHIFT_S)
            if found is None:
                tally[name]["missing_frames"] += 1
                continue
            image = found[1]
            height, width = image.shape[:2]
            region = _crop_region(box, width, height, settings.crop_margin)
            if region is None:
                continue

            def kinds(picture: Any, r: tuple[int, int, int, int]) -> frozenset[str]:
                x1, y1, x2, y2 = r
                return _raw_strong(runner.detect(np.ascontiguousarray(picture[y1:y2, x1:x2])), settings)

            base = kinds(image, region)
            for other in (before, after):
                if other is not None and other[1].shape[:2] == image.shape[:2]:
                    record(name, "time", base, kinds(other[1], region))
            for dx, dy, scale in JITTERS:
                moved = _jitter(region, dx * width / 640, dy * width / 640, scale, width, height)
                if moved[2] - moved[0] >= 16 and moved[3] - moved[1] >= 16:
                    record(name, "jitter", base, kinds(image, moved))

    def share(pair: list[int]) -> dict[str, Any]:
        return {"pairs": pair[0], "agree": pair[1], "share": round(pair[1] / pair[0], 3) if pair[0] else None}

    return {
        "moments": len(moments), "skipped_no_motion_box": skipped, "shift_s": LUCK_SHIFT_S,
        "jitter": "4 px each way (at 640 px wide, scaled to the frame) and 5 % larger or smaller",
        **{name: {"time": share(t["time"]), "jitter": share(t["jitter"]), "missing_frames": t["missing_frames"]}
           for name, t in tally.items()},
        "live_region_overlap": ("not recoverable: live stores only that a look ran the zoomed pass and what it "
                                "found, not the motion box or the crop region"),
        "note": "kinds straight from the detector at strong confidence, without the zone rule",
    }


def _iou(a: tuple[float, ...], b: tuple[float, ...]) -> float:
    ix = max(0.0, min(a[2], b[2]) - max(a[0], b[0]))
    iy = max(0.0, min(a[3], b[3]) - max(a[1], b[1]))
    inter = ix * iy
    union = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter
    return inter / union if union > 0 else 0.0


def clock_offset(runner: Runner, live_looks: list[dict[str, Any]], samples: int = 30,
                 reach_s: float = 1.0, step_s: float = 0.1) -> dict[str, Any]:
    """Which recorded frame matches a live frame? For live looks with one strong normal-pass box, the
    recorded frames from reach_s before to reach_s after: the offset whose box overlaps live's most.
    Live stamps a frame when it arrives; the recording by its own clock, so they can slip apart."""
    settings = runner.settings
    chosen = []
    for look in sorted(live_looks, key=lambda r: (r["camera"], float(r["t"]))):
        boxes = [d for d in look.get("detections") or () if _found_by(d, look) == "full"
                 and float(d.get("confidence") or 0) >= settings.strong_confidence and settings.kind_of(d.get("label", ""))]
        if look.get("status", "ok") == "ok" and len(boxes) == 1 and boxes[0].get("box"):
            chosen.append((look, boxes[0]))
    if len(chosen) > samples:
        step = len(chosen) / samples
        chosen = [chosen[int(i * step)] for i in range(samples)]
    found: dict[str, list[float]] = {}
    steps = int(round(reach_s / step_s))
    for look, det in chosen:
        kind = settings.kind_of(det["label"])
        live_box = tuple(float(v) for v in det["box"])
        best = (0.0, None)
        for k in range(-steps, steps + 1):
            frame = runner.frame_at(look["camera"], float(look["t"]) + k * step_s)
            if frame is None:
                continue
            height, width = frame[1].shape[:2]
            for o in runner.detect(frame[1]):
                if settings.kind_of(str(o.get("label") or "")) != kind:
                    continue
                b = o["box"]
                overlap = _iou(live_box, (b["x1"] / width, b["y1"] / height, b["x2"] / width, b["y2"] / height))
                if overlap > best[0]:
                    best = (overlap, frame[0] - float(look["t"]))
        if best[1] is not None and best[0] >= 0.3:
            found.setdefault(look["camera"], []).append(round(best[1], 2))

    def summary(values: list[float]) -> dict[str, Any]:
        values = sorted(values)
        return {"n": len(values), "median_s": statistics.median(values) if values else None,
                "p25_s": values[len(values) // 4] if values else None,
                "p75_s": values[(3 * len(values)) // 4] if values else None}

    return {"overall": summary([v for vs in found.values() for v in vs]),
            "per_camera": {camera: summary(vs) for camera, vs in found.items()}, "looked_at": len(chosen),
            "note": ("recorded frame time minus live frame time where the boxes overlap best; a steady non-zero "
                     "median is a timestamp slip between live capture and the recording")}


PROOF_REACH_S = 15.0
PROOF_MIN_SHIFT_S = 1.5  # a smaller correction cannot be told from a live frame's own lateness
PROOF_LOOKS = 12  # live looks tried per episode
PROOF_MIN_MATCHES = 3
PROOF_WITHIN_S = 1.0


def best_match(reader: Callable[[str, float], Any], detect: Callable[[Any], list[dict[str, Any]]], camera: str,
               t: float, kind: str, live_box: tuple[float, ...], settings: ShadowSettings,
               reach_s: float = PROOF_REACH_S, step_s: float = 0.5, alike_s: float = 2.0) -> float | None:
    """The time of the recorded frame whose box of this kind overlaps the live one most, within reach_s; None when
    nothing overlaps well, or when frames more than alike_s apart match alike (someone standing still)."""
    def overlap(at: float) -> tuple[float, float]:
        frame = reader(camera, at)
        if frame is None:
            return 0.0, at
        height, width = frame[1].shape[:2]
        return max((_iou(live_box, (o["box"]["x1"] / width, o["box"]["y1"] / height, o["box"]["x2"] / width,
                                    o["box"]["y2"] / height)) for o in detect(frame[1])
                    if settings.kind_of(str(o.get("label") or "")) == kind), default=0.0), frame[0]

    steps = int(round(reach_s / step_s))
    coarse = [overlap(t + step_s * k) for k in range(-steps, steps + 1)]
    top, near = max(coarse, key=lambda item: item[0])
    alike = [at for share, at in coarse if share >= 0.9 * top]
    if top < 0.3 or max(alike) - min(alike) > alike_s:
        return None
    share, at = max(((top, near), *(overlap(near + 0.1 * k) for k in range(-4, 5) if k)), key=lambda item: item[0])
    return at if share >= 0.5 else None


def prove_corrections(runner: Runner, episodes: list[segment_times.Episode]) -> list[dict[str, Any]]:
    """For each corrected episode, live looks with one strong box against the recorded frame that matches best,
    before and after the correction. A camera clock that really jumped leaves the same trace in the index as
    delayed delivery, and only this tells them apart."""
    settings = runner.settings
    out = []
    looks_by_day: dict[date, list[dict[str, Any]]] = {}
    for episode in episodes:
        reader, frames = ((runner.frame_at, runner.frames) if episode.source == "live"
                          else (runner.main_frame_at, runner.main_frames))
        a, b = episode.start - episode.largest, episode.end
        chosen = []
        day = datetime.fromtimestamp(a).date()
        while day <= datetime.fromtimestamp(b).date():
            if day not in looks_by_day:
                looks_by_day[day] = [r for r in read_store(runner.shadow_path, day) if r["type"] == "look"] \
                    if runner.shadow_path.is_file() else []
            for look in looks_by_day[day]:
                boxes = [d for d in look.get("detections") or () if _found_by(d, look) == "full" and d.get("box")
                         and float(d.get("confidence") or 0) >= settings.strong_confidence
                         and settings.kind_of(d.get("label", ""))]
                if (look["camera"] == episode.camera and look.get("status", "ok") == "ok" and len(boxes) == 1
                        and a <= float(look["t"]) <= b):
                    chosen.append((float(look["t"]), boxes[0]))
            day += timedelta(days=1)
        chosen = [item for item in chosen if frames.correction_at(episode.camera, item[0]) >= PROOF_MIN_SHIFT_S]
        if len(chosen) > PROOF_LOOKS:
            chosen = [chosen[int(i * len(chosen) / PROOF_LOOKS)] for i in range(PROOF_LOOKS)]
        matches = []
        before: list[float] = []
        after: list[float] = []
        for t, det in chosen:
            at = best_match(reader, runner.detect, episode.camera, t, str(settings.kind_of(det["label"])),
                            tuple(float(v) for v in det["box"]), settings)
            if at is not None:
                shift = frames.correction_at(episode.camera, at)
                before.append(round(at + shift - t, 2))
                after.append(round(at - t, 2))
                matches.append({"live": _clock_ms(t), "correction_s": round(shift, 2), "before_s": before[-1],
                                "after_s": after[-1]})
        if len(matches) < PROOF_MIN_MATCHES:
            result = "not shown"
        else:
            result = "holds" if (abs(statistics.median(after)) <= PROOF_WITHIN_S
                                 and sum(abs(v) <= PROOF_WITHIN_S for v in after) * 3 >= 2 * len(after)) else "fails"
        out.append({**episode.to_record(), "result": result, "looks_tried": len(chosen), "looks_matched": len(matches),
                    "before_median_s": round(statistics.median(before), 2) if before else None,
                    "after_median_s": round(statistics.median(after), 2) if after else None, "matches": matches})
    return out


LIVE_OFFSET_LOOKS = 80  # live looks tried per camera
LIVE_OFFSET_REACH_S = 3.0
LIVE_OFFSET_STEP_S = 0.2
LIVE_OFFSET_ALIKE_S = 0.8
LIVE_OFFSET_APART_S = 60.0  # how far a measured look stays from the hours the pass mark is judged on
LIVE_OFFSET_MIN_MATCHES = 20
LIVE_OFFSET_MIN_HOURS = 2
LIVE_OFFSET_MAX_SPREAD_S = LOOK_PAIR_S  # the middle half, and each hour's median from the whole
LIVE_OFFSET_HOUR_MATCHES = 5  # an hour with fewer says nothing by itself


def _spread_over_hours(items: list[Any], count: int, at: Callable[[Any], float]) -> list[Any]:
    """Up to ``count`` of the items, as evenly over their hours as they allow, evenly spaced within each."""
    hours: dict[int, list[Any]] = defaultdict(list)
    for item in sorted(items, key=at):
        hours[int(at(item) // 3600)].append(item)
    out: list[Any] = []
    left = count
    for number, found in enumerate(sorted(hours.values(), key=len)):  # what a quiet hour lacks goes to the busy ones
        share = min(len(found), left // (len(hours) - number))
        out += [found[int(i * len(found) / share)] for i in range(share)]
        left -= share
    return sorted(out, key=at)


def judge_live_offset(matches: list[tuple[float, float]]) -> dict[str, Any]:
    """Is recorded minus live time (live time, offset) steady enough to shift a camera's looks by its median?"""
    values = sorted(offset for _t, offset in matches)
    hours: dict[int, list[float]] = defaultdict(list)
    for t, offset in matches:
        hours[int(t // 3600)].append(offset)
    out: dict[str, Any] = {
        "matched": len(values), "median_s": round(statistics.median(values), 2) if values else None,
        "p25_s": values[len(values) // 4] if values else None, "p75_s": values[(3 * len(values)) // 4] if values else None,
        "by_hour": {_clock(3600 * hour)[:5]: {"n": len(found), "median_s": round(statistics.median(found), 2)}
                    for hour, found in sorted(hours.items())}}
    why = ""
    if len(values) < LIVE_OFFSET_MIN_MATCHES or len(hours) < LIVE_OFFSET_MIN_HOURS:
        why = (f"too few matches: {len(values)} in {len(hours)} hours (needs {LIVE_OFFSET_MIN_MATCHES} in "
               f"{LIVE_OFFSET_MIN_HOURS})")
    elif out["p75_s"] - out["p25_s"] > LIVE_OFFSET_MAX_SPREAD_S:
        why = f"spread too wide: the middle half covers {out['p75_s'] - out['p25_s']:.2f} s (at most {LIVE_OFFSET_MAX_SPREAD_S} s)"
    elif abs(out["median_s"]) > LIVE_OFFSET_REACH_S - 0.5:
        why = f"at the edge of the {LIVE_OFFSET_REACH_S} s searched"
    else:
        astray = [name for name, hour in out["by_hour"].items() if hour["n"] >= LIVE_OFFSET_HOUR_MATCHES
                  and abs(hour["median_s"] - out["median_s"]) > LIVE_OFFSET_MAX_SPREAD_S]
        if astray:
            why = f"not steady over the day: {', '.join(astray)} differs by more than {LIVE_OFFSET_MAX_SPREAD_S} s"
    return {**out, "steady": not why, "why": why, "applied_s": out["median_s"] if not why else 0.0}


def measure_live_offsets(runner: Runner, live_looks: list[dict[str, Any]],
                         judged: list[tuple[float, float]]) -> dict[str, Any]:
    """Recorded minus live time per camera, from live looks outside the ``judged`` hours, so that the pass mark
    is never judged on looks its shift was fitted to. For each look with one strong normal-pass box: the recorded
    frame within LIVE_OFFSET_REACH_S whose box matches it best (none for someone standing still)."""
    settings = runner.settings
    apart = [(a - LIVE_OFFSET_APART_S, b + LIVE_OFFSET_APART_S) for a, b in judged]
    looks: dict[str, list[tuple[float, dict[str, Any]]]] = {camera: [] for camera in runner.cameras}
    for look in live_looks:
        boxes = [d for d in look.get("detections") or () if _found_by(d, look) == "full" and d.get("box")
                 and float(d.get("confidence") or 0) >= settings.strong_confidence and settings.kind_of(d.get("label", ""))]
        if look["camera"] in looks and look.get("status", "ok") == "ok" and len(boxes) == 1 \
                and not within(apart, float(look["t"])):
            looks[look["camera"]].append((float(look["t"]), boxes[0]))

    def measure(camera: str) -> dict[str, Any]:
        chosen = _spread_over_hours(looks[camera], LIVE_OFFSET_LOOKS, lambda item: item[0])
        matches = []
        for t, det in chosen:
            at = best_match(runner.frame_at, runner.detect, camera, t, str(settings.kind_of(det["label"])),
                            tuple(float(v) for v in det["box"]), settings, LIVE_OFFSET_REACH_S, LIVE_OFFSET_STEP_S,
                            LIVE_OFFSET_ALIKE_S)
            if at is not None:
                matches.append((t, round(at - t, 2)))
        return {"looks": len(looks[camera]), "tried": len(chosen), **judge_live_offset(matches),
                "matches": [{"live": _clock_ms(t), "offset_s": offset} for t, offset in matches]}

    return {"per_camera": runner.each_camera(measure), "measured_outside": [f"{_clock(a)}-{_clock(b)}" for a, b in judged],
            "note": ("recorded minus live time of the same picture, measured outside the judged hours; applied_s is "
                     "how far this camera's looks were shifted (0 when not steady)")}


def applied_offsets(calibration: dict[str, Any] | None) -> dict[str, float]:
    """The shift per camera a calibration measured and applied (empty without --shift-looks-to-live)."""
    measured = ((calibration or {}).get("live_offset") or {}).get("per_camera") or {}
    return {camera: float(item["applied_s"]) for camera, item in measured.items() if item["applied_s"]}


def live_offset_line(camera: str, item: dict[str, Any]) -> str:
    seen = f"{item['matched']} of {item['tried']} looks outside the calibration hours matched"
    if item["matched"]:
        seen = (f"recorded minus live {item['median_s']} s (median; middle half {item['p25_s']} to {item['p75_s']} s), "
                + seen)
    return f"live offset, {camera}: {seen}; " + (f"looks shifted by {item['applied_s']:+.2f} s" if item["steady"]
                                                 else f"looks NOT shifted: {item['why']}")


def _when(t: float) -> str:
    return datetime.fromtimestamp(t).strftime("%d %b %H:%M:%S")


def luck(runner: Runner, windows: list[tuple[float, float]], inputs: dict[str, list[Any]],
         sweeps: dict[str, list[float]], tracks: dict[str, Any], caches: dict[str, dict] | None = None) -> dict[str, Any]:
    """How far the calibration hours' numbers move when every look is LUCK_SHIFT_S later or earlier: two live runs
    looking a fraction of a second apart differ this much, so smaller differences are noise."""
    today = [part for a, b in windows for part in today_parts(runner.main_db, a, b)]
    rows = {}
    looks_by_shift: dict[float, list[dict[str, Any]]] = {}
    caches = caches if caches is not None else {}
    for shift in (0.0, LUCK_SHIFT_S, -LUCK_SHIFT_S):
        for camera in runner.cameras:
            caches.setdefault(camera, {})
        def luck_run(camera: str, shift: float = shift) -> list[dict[str, Any]]:
            return runner.run_windows(camera, windows, inputs.get(camera, []), sweeps.get(camera, []),
                                      tracks[camera], caches[camera], look_shift_s=shift)["records"]

        per_camera = runner.each_camera(luck_run)
        merged, looks = _merge_cameras(per_camera, runner.settings)
        looks_by_shift[shift] = [r for r in looks if r.get("type") == "look"]
        table = day_table(merged, today, runner.gate, windows[-1][1], 0, None)
        rows[f"{shift:+.1f} s"] = {m: table[m] for m in LUCK_METRICS}
    spread = {m: max(r[m] for r in rows.values()) - min(r[m] for r in rows.values()) for m in LUCK_METRICS}
    # The replay against itself 0.2 s apart: how steady each pass is from look timing alone.
    pairs: dict[str, list[tuple[dict, dict]]] = defaultdict(list)
    for shift in (LUCK_SHIFT_S, -LUCK_SHIFT_S):
        for camera, item in pair_looks(looks_by_shift[0.0], looks_by_shift[shift], LOOK_PAIR_S + 0.05).items():
            pairs[camera] += item["pairs"]
    every = [pair for found in pairs.values() for pair in found]
    self_agreement = {
        "normal": {"overall": _measure(every, runner.settings, "full"),
                   "per_camera": {camera: _measure(found, runner.settings, "full") for camera, found in pairs.items()}},
        "zoom": _measure(every, runner.settings, "crop", both_ran_crop=True)}
    return {"runs": rows, "spread": spread, "shift_s": LUCK_SHIFT_S, "self_agreement": self_agreement}


def calibration_text(calibration: dict[str, Any]) -> str:
    """A short calibration summary, to judge the zoomed pass against the main close-up at once."""
    lines = [f"Calibration {calibration.get('day', '')}: " + ("calibrated" if calibration.get("calibrated")
                                                              else f"NOT calibrated ({calibration.get('why')})"),
             f"  hours: {', '.join(calibration.get('hours') or [])}"]
    for label in ("stored_sweeps", "replayed_sweeps"):
        run = calibration.get(label) or {}
        looks = run.get("looks") or {}
        zoom = looks.get("zoom") or {}
        lines.append(f"  {label}: normal pass {looks.get('agree')}/{looks.get('pairs')} ({looks.get('share')}); "
                     f"zoomed pass {zoom.get('agree')}/{zoom.get('pairs')} ({zoom.get('share')}); "
                     f"camera warnings: {', '.join(looks.get('camera_warnings') or []) or 'none'}")
    stability = calibration.get("stability") or {}
    for name in ("zoom", "main_closeup"):
        item = stability.get(name) or {}
        lines.append(f"  stability {name}: time ±{stability.get('shift_s')} s {item.get('time')}, "
                     f"region jitter {item.get('jitter')}, missing frames {item.get('missing_frames')}")
    offset = (calibration.get("clock_offset") or {}).get("overall") or {}
    lines.append(f"  recorded minus live frame time: median {offset.get('median_s')} s over {offset.get('n')} looks")
    lines += [f"  {live_offset_line(camera, item)}"
              for camera, item in ((calibration.get("live_offset") or {}).get("per_camera") or {}).items()]
    luck_run = calibration.get("luck") or {}
    lines.append(f"  the replay against itself 0.2 s apart: {(luck_run.get('self_agreement') or {}).get('normal')}")
    lines.append(f"  luck spread: {luck_run.get('spread')}")
    return "\n".join(lines) + "\n"


def _look_line(look: dict[str, Any], settings: ShadowSettings) -> dict[str, Any]:
    found = sorted({f"{settings.kind_of(d.get('label', '')) or d.get('label')} {float(d['confidence']):.2f}"
                    f"{' zoom' if d.get('found_by') == 'crop' else ''}"
                    for d in look.get("detections") or ()
                    if float(d.get("confidence") or 0) >= settings.floor_confidence})
    return {"t": datetime.fromtimestamp(float(look["t"])).strftime("%H:%M:%S.%f")[:-4], "source": look.get("source"),
            "motion": bool(look.get("motion")), "crop": bool(look.get("crop")), "seen": found}


def only_live_detail(live_parts: list[dict[str, Any]], replay_parts: list[dict[str, Any]],
                     live_looks: list[dict[str, Any]], replay_looks: list[dict[str, Any]], day_end: float,
                     settings: ShadowSettings) -> list[dict[str, Any]]:
    """For each part only live had: live's looks beside what the replay looked at, around it."""
    matched = match_parts(live_parts, replay_parts, day_end)
    missing = {(p["camera"], p["opened"]) for p in matched["only_live_parts"]}
    out = []
    for part in live_parts:
        if (part["camera"], _clock(part["opened_t"])) not in missing:
            continue
        a, b = float(part.get("seen_t") or part["opened_t"]) - 10, _end(part, day_end) + 10
        out.append({
            "camera": part["camera"], "opened": _clock(part["opened_t"]), "rule": part.get("open_rule"),
            "kinds": sorted(part.get("kinds") or {}),
            "live_looks": [_look_line(r, settings) for r in live_looks
                           if r["camera"] == part["camera"] and a <= float(r["t"]) <= b][:60],
            "replay_looks": [_look_line(r, settings) for r in replay_looks
                             if r["camera"] == part["camera"] and a <= float(r["t"]) <= b][:60],
        })
    return out


def verdict(calibration: dict[str, Any] | None, stored: bool) -> tuple[bool, str]:
    """(calibrated, why) for a day: the stored-sweeps verdict with a shadow store, else the replayed-sweeps one."""
    if not calibration:
        return False, "no calibration day"
    if "stored_sweeps" not in calibration:
        return False, calibration.get("why") or "calibration did not run"
    run = calibration["stored_sweeps" if stored else "replayed_sweeps"]
    return bool(run["calibrated"]), ("" if run["calibrated"] else
                                     ("stored sweeps: " if stored else "replayed sweeps: ") + run["why"])


def timing(runner: Runner, day: date, days: int) -> dict[str, Any]:
    """Up to one recorded hour, done exactly as a day is (motion in chunks, every variant, cameras side
    by side), with the time per stage, scaled per recorded hour, and the projected total."""
    start, end = span(day, runner.args.window)
    if not runner.args.window:
        start += 12 * 3600
    end = min(end, start + 3600)
    hours = max(1e-9, (end - start) / 3600)
    runner.stages.clear()
    began = time.monotonic()
    tracks = {}
    for camera in runner.cameras:
        rows = runner.frames._rows(camera, start, end)
        tracks[camera] = motion_pass(runner.by_id[camera], runner.config.motion_qualification, rows, start, end,
                                     runner.out / "timing-cache", f"timing-{day.isoformat()}", runner.ffmpeg,
                                     chunks=runner.args.motion_workers, warmup_s=runner.args.motion_warmup_s)
    # The analysis time stored with each track: the same whether the hour was analysed now or found in
    # timing-cache from an earlier run (the cameras are analysed one after the other, as on a day).
    motion_wall = sum(track.seconds if track.seconds is not None else 0.0 for track in tracks.values()) \
        or (time.monotonic() - began)
    inputs, _src, _stored = runner.day_inputs(day, start, end)
    caches: dict[str, dict] = {}
    variants = day_variants(runner.args.full_variants)
    # With the motion just analysed, so change-driven sweeps and the second pass are counted.
    began = time.monotonic()
    runner.all_cameras(start, end, inputs, None, tracks, caches, variants[:1])
    current_wall = time.monotonic() - began
    began = time.monotonic()
    runner.all_cameras(start, end, inputs, None, tracks, caches, variants[1:])
    rest_wall = time.monotonic() - began
    variants_wall = current_wall + rest_wall
    per_hour = (motion_wall + variants_wall) / hours
    stages = dict(runner.stages)
    detect_call = stages.get("detector_s", 0.0) / max(1.0, stages.get("detector_calls", 0.0))
    main_call = stages.get("main_decode_s", 0.0) / max(1.0, stages.get("main_decode_calls", 0.0))
    return {"measured": f"{_clock(start)}-{_clock(end)} on {day.isoformat()} ({hours * 60:.0f} recorded min)",
            "motion_s_per_recorded_hour": round(motion_wall / hours, 1),
            "current_s_per_recorded_hour": round(current_wall / hours, 1),
            "variants_s_per_recorded_hour": round(variants_wall / hours, 1),
            "stages_s_per_recorded_hour": {k: round(v / hours, 1) for k, v in stages.items()
                                           if not k.endswith("_calls")},
            "detection_s": round(detect_call, 4), "main_decode_s": round(main_call, 4),
            "hours_per_recorded_day": round(per_hour * 24 / 3600, 2), "days": days,
            "note": "the day's variants as a day runs them; busier periods take longer"}


def projection(measured: dict[str, Any], days: list[date], args: argparse.Namespace,
               calibration_done: bool, closeups_done: bool, day_hours: float,
               calibration_hours: float, cameras: int = 1) -> dict[str, float]:
    """Estimated hours for each step left: calibration (its extra runs; the day's own current run reuses
    its detections), the close-ups, the days, and the brief-visit windows."""
    per_day = float(measured["hours_per_recorded_day"]) * day_hours / 24
    current_h = float(measured.get("current_s_per_recorded_hour") or 0) / 3600  # hours per recorded hour
    detection = float(measured.get("detection_s") or 0)
    main = float(measured.get("main_decode_s") or 0)
    calibration = 0.0
    if not calibration_done and days and days[0] == args.calibration_day:
        calibration = (3 * current_h * calibration_hours  # replayed sweeps and the two luck runs
                       + (30 * 21 * detection  # clock offset
                          + args.stability_moments * (18 * detection + 3 * main)) / 3600)
        if args.shift_looks_to_live:  # per camera: every step of the search, and two seconds to seek to each look
            steps = 2 * LIVE_OFFSET_REACH_S / LIVE_OFFSET_STEP_S + 9
            calibration += cameras * LIVE_OFFSET_LOOKS * (steps * detection + 2.0) / 3600
    closeups = 0.0 if closeups_done or args.skip_closeups else 780 * (4 * detection + main) / 3600
    cases = sum(1 for _c, at, _n in BRIEF_CASES if date.fromisoformat(at[:10]) in days)
    windows = 0.0 if args.full_variants else cases * (2 * CASE_WINDOW_S / 3600) * 3 * current_h
    total = calibration + closeups + per_day * len(days) + windows
    return {"calibration_h": round(calibration, 2), "closeups_h": round(closeups, 2), "per_day_h": round(per_day, 2),
            "brief_visit_windows_h": round(windows, 2), "total_h": round(total, 1)}


def _finish(hours: float) -> str:
    return (datetime.now() + timedelta(hours=hours)).strftime("%a %H:%M")


def run(args: argparse.Namespace) -> int:
    from ..config import AppConfig

    out: Path = args.out_dir
    out.mkdir(parents=True, exist_ok=True)
    (out / "results").mkdir(exist_ok=True)
    progress = (out / "progress.log").open("a", buffering=1)

    def log(text: str) -> None:
        line = f"{datetime.now().strftime('%H:%M:%S')} {text}"
        print(line, flush=True)
        progress.write(line + "\n")

    free = free_share(out)
    if free is not None and (free < args.min_free_share or shutil.disk_usage(out).free < args.min_free_gb * 1e9):
        log(f"refusing to start: {free:.1%} free on the volume of {out} "
            f"(needs {args.min_free_share:.0%} and {args.min_free_gb} GB)")
        return 2
    config = AppConfig.model_validate(json.loads(args.config.read_text()))
    runner = Runner(args, config, log)
    found = recorded_days(args.recording_index, runner.cameras)
    media_free = recordings_free_share(config, args.recordings_dir, log)
    days, notes = plan_days(found, args.days, date.today(), media_free, args.calibration_day)
    for note in notes:
        log(note)
    if not days:
        log("no days to replay")
        return 1
    state_path = out / "state.json"
    state = json.loads(state_path.read_text()) if state_path.is_file() else {}
    # Results belong to a run: the window, rules, variants, detector and build. Any change is a new run,
    # so nothing finished under other rules is reused (the motion and detection caches are).
    key = run_key((args.window or f"calibration hours {args.calibration_hours}")
                  + (", looks shifted to live" if args.shift_looks_to_live else ""), runner.settings, config, day_variants(args.full_variants)
                  + ((Variant("brief_visit_windows"),) if not args.full_variants else ()))
    run_state = state.setdefault("runs", {}).setdefault(key, {"done": {}})
    results = out / "results" / key
    results.mkdir(parents=True, exist_ok=True)
    log(f"run {key} (window {args.window or 'whole days'}, build {build_fingerprint()})")
    log(f"host: {os.cpu_count()} cores, memory {_memory()}")

    def save_state() -> None:
        state_path.with_suffix(".tmp").write_text(json.dumps(state, indent=1))
        state_path.with_suffix(".tmp").replace(state_path)

    episodes = [e for camera in runner.cameras for source in ("live", "main")
                for e in runner.frames.corrected_episodes(camera, source)
                if any(e.start - e.largest < b and e.end > a for a, b in (span(day, args.window) for day in days))]
    for e in episodes:
        log(f"recording labels corrected: {e.camera} {e.source}, {_when(e.start)} to {_when(e.end)}, up to "
            f"{e.largest:.1f} s earlier (delivery fell up to {e.delay:.1f} s behind; recorder {e.generation[:8]})")
    if not episodes:
        log("recording labels corrected: none in these days")
    if "label_proof" not in run_state:
        run_state["label_proof"] = prove_corrections(runner, episodes)
        save_state()
        (results / "label-corrections.json").write_text(json.dumps(run_state["label_proof"], indent=1))
    for proof in run_state["label_proof"]:
        log(f"check against live, {proof['camera']} {proof['stream']} from {_when(proof['from'])}: {proof['result']}; "
            f"{proof['looks_matched']} of {proof['looks_tried']} live looks matched a recorded frame, recorded minus "
            f"live {proof['before_median_s']} s before the correction, {proof['after_median_s']} s after (medians)")
    if any(proof["result"] == "fails" for proof in run_state["label_proof"]) and not args.continue_uncalibrated:
        runner.close()
        pack(results, out / "replay-results.tgz")
        log("stopping before calibration: the corrected recordings still do not match the live looks (see "
            f"label-corrections.json in {out / 'replay-results.tgz'}). Nothing else was started.")
        return 5

    # The timing belongs to this run, worker count and decoding: another build or setting measures again.
    timing_key = f"{key}-w{args.motion_workers}-hw{int(args.hw_decode)}-lpm{args.looks_per_minute}"
    timings = run_state.setdefault("timing", {})
    measured = timings.get(timing_key)
    if not args.calibrate_only and not _hours_per_day(measured):
        measured = timing(runner, days[0], len(days))
        timings[timing_key] = measured
        save_state()
    if measured is not None:
        log(f"timing: {json.dumps(measured)}")
    if not args.calibrate_only:
        per_day = _hours_per_day(measured)
        if per_day and measured is not None:
            live = [r for r in read_store(runner.shadow_path, args.calibration_day) if r["type"] == "look"] \
                if runner.shadow_path.is_file() else []
            hours = sum(b - a for a, b in calibration_windows(args.calibration_day, args, live, runner.settings)) / 3600
            plan = projection(measured, days, args, run_state.get("calibration") is not None,
                              "closeups" in run_state, (span(days[0], args.window)[1] - span(days[0], args.window)[0])
                              / 3600, hours, len(runner.cameras))
            run_state["projection"] = plan
            log(f"projection: {per_day:.1f} h per recorded day; calibration about {plan['calibration_h']} h, "
                f"close-ups about {plan['closeups_h']} h, then {plan['per_day_h']} h per day for {len(days)} day(s), "
                f"brief-visit windows about {plan['brief_visit_windows_h']} h: total about {plan['total_h']} h, "
                f"finishing about {_finish(plan['total_h'])}")
        if (per_day is None or per_day > args.max_hours_per_day) and not args.allow_slow:
            runner.close()
            if per_day is None:
                log("stopping: the time per recorded day could not be measured, so the run cannot be shown to stay "
                    f"under {args.max_hours_per_day:g} h. Nothing else was started. Rerun with --allow-slow to go "
                    "ahead anyway.")
            else:
                log(f"stopping: {per_day:.1f} h per recorded day is over {args.max_hours_per_day:g} h, so the run "
                    f"would take about {per_day * len(days):.0f} h. Nothing else was started. Rerun with "
                    "--allow-slow to go ahead anyway.")
            return 4
    calibration = run_state.get("calibration")
    if calibration is None and days[0] == args.calibration_day:
        log(f"calibration on {args.calibration_day.isoformat()}: replaying from recordings")
        calibration = calibrate(runner, args.calibration_day)
        run_state["calibration"] = calibration
        save_state()
        (results / "calibration.json").write_text(json.dumps(calibration, indent=1, default=str))
        (results / "calibration.txt").write_text(calibration_text(calibration))
        pack(results, out / "replay-results.tgz")
        log(f"calibration written and packed: {out / 'replay-results.tgz'} (the days follow)")
    runner.live_offsets = applied_offsets(calibration)  # also when this calibration was done before a restart
    if args.shift_looks_to_live:
        log("looks shifted to live time: " + (", ".join(f"{c} {v:+.2f} s" for c, v in runner.live_offsets.items())
                                              or "none"))
    if calibration:
        for label in ("stored_sweeps", "replayed_sweeps"):
            run = calibration.get(label)
            if run:
                looks = run.get("looks") or {}
                coverage = run.get("coverage") or {}
                zoom = looks.get("zoom") or {}
                overall = looks.get("overall") or {}
                log(f"calibration {label}: normal pass agrees {looks.get('agree')}/{looks.get('pairs')} "
                    f"({looks.get('share')}) where either saw something (the pass mark); zoomed pass "
                    f"{zoom.get('agree')}/{zoom.get('pairs')} ({zoom.get('share')}), no pass mark; all looks "
                    f"{overall.get('agree')}/{overall.get('pairs')} (mostly empty, information only); "
                    f"camera warnings {looks.get('camera_warnings') or 'none'}; live only {looks.get('live_only')}, "
                    f"replay only "
                    f"{looks.get('replay_only')}; parts covered live {coverage.get('live_covered')}/"
                    f"{coverage.get('live_parts')}, replay {coverage.get('replay_covered')}/"
                    f"{coverage.get('replay_parts')}, splits {len(coverage.get('splits') or [])}, merges "
                    f"{len(coverage.get('merges') or [])}; frames {run.get('frames')}: "
                    + ("calibrated" if run["calibrated"] else "NOT calibrated"))
        if calibration.get("clock_offset"):
            log(f"recorded versus live frame time: {json.dumps(calibration['clock_offset'])}")
        if calibration.get("stability"):
            log(f"stability of the second pass: {json.dumps(calibration['stability'])}")
        if calibration.get("luck"):
            log(f"luck spread (looks {LUCK_SHIFT_S} s later or earlier): {json.dumps(calibration['luck'])}")
    if args.calibrate_only:
        runner.close()
        log(f"calibration only: {results / 'calibration.json'}")
        return 0 if calibration and calibration.get("calibrated") else 3
    if not (calibration and calibration.get("calibrated")) and not args.continue_uncalibrated:
        runner.close()
        log("stopping: calibration failed or did not run ("
            + ((calibration or {}).get("why") or "no calibration") + "). "
            "Look at calibration.json (only_live_detail), or rerun with --continue-uncalibrated.")
        return 3
    if "closeups" not in run_state and not args.skip_closeups:
        # Before the other days: these recordings expire soonest.
        from .closeups import Closeups, render, run_groups

        log("close-ups: main stream versus the zoomed pass")
        closeup_tracks: dict[tuple[str, date], Any] = {}

        def motion_for(camera: str, day: date) -> Any:
            if camera not in runner.by_id:
                return None
            if (camera, day) not in closeup_tracks:
                start, end = day_bounds(day)
                closeup_tracks[(camera, day)] = runner.motion(camera, day, start, end) \
                    if runner.frames._rows(camera, start, end) else None
            return closeup_tracks[(camera, day)]

        def save(result: dict[str, Any]) -> None:
            (results / "closeups.json").write_text(json.dumps(result, indent=1, default=str))
            (results / "closeups.txt").write_text(render(result))

        def live_frame_at(camera: str, t: float) -> Any:
            return runner.frames.frame_at(camera, t + runner.live_offsets.get(camera, 0.0))

        closeups = Closeups(live_frame_at, runner.main_frames.frame_at, runner.detect, motion_for,
                            runner.settings.crop_margin, runner.settings.motion_max_age_s, out / "pictures", log)
        run_groups(closeups, runner.shadow_path, runner.gate, save)
        run_state["closeups"] = "done"
        save_state()
        log(f"close-ups done: results/closeups.txt; pictures in {out / 'pictures'} (not in the .tgz)")
    log("calibration: " + json.dumps({k: v for k, v in (calibration or {}).items()
                                      if not isinstance(v, (list, dict)) or k in ("live",)}, default=str))
    started = time.monotonic()
    for number, day in enumerate(days, 1):
        if day.isoformat() in run_state["done"]:
            continue
        day_started = time.monotonic()
        start, end = span(day, args.window)
        inputs, source, stored = runner.day_inputs(day, start, end)
        sweeps = sweeps_from_shadow(runner.shadow_path, start, end, runner.cameras) if stored else None
        today = today_parts(runner.main_db, start, end)
        note = f"triggers from {source}; today = {today_build(day, today)}"
        if runner.live_offsets:
            note += (f"; looks shifted to live time as measured on {args.calibration_day.isoformat()}: "
                     + ", ".join(f"{c} {v:+.2f} s" for c, v in runner.live_offsets.items()))
        runner.admission.day_waited_s = 0.0
        log(f"day {number}/{len(days)} {day.isoformat()}: {note}")
        runner.stages.clear()
        tracks = {camera: runner.motion(camera, day, start, end) for camera in runner.cameras}
        caches = runner.day_caches(day, start, end)
        variants_today = day_variants(args.full_variants)
        calibrated, why = verdict(calibration, stored)
        body: dict[str, Any] = {"run": key, "note": note, "calibrated": calibrated, "why": why, "variants": {},
                                "luck_spread": ((calibration or {}).get("luck") or {}).get("spread"),
                                "gaps": {c: tracks[c].gaps for c in tracks}}
        looks_by_variant: dict[str, list[dict[str, Any]]] = {}
        records_by_variant: dict[str, list[dict[str, Any]]] = {}
        by_camera = runner.all_cameras(start, end, inputs, sweeps, tracks, caches, variants_today)
        for variant in variants_today:
            per_camera = {camera: by_camera[camera][variant.name] for camera in runner.cameras}
            merged, looks = _merge_cameras(per_camera, runner.settings)
            # Cached detections make later variants' own passes small: count what each would cost alone.
            alone = sum(1 for r in looks if r.get("type") == "look") + \
                sum(1 for r in looks if r.get("type") == "look" and r.get("crop"))
            body["variants"][variant.name] = day_table(merged, today, runner.gate, end, alone,
                                                       None if variant.name == "current" else body["variants"]
                                                       ["current"]["detector_passes"])
            if variant.name != "current":
                body["variants"][variant.name]["within_luck"] = within_luck(
                    body["variants"][variant.name], body["variants"]["current"], body.get("luck_spread"))
            write_jsonl_gz(results / day.isoformat() / f"looks-{variant.name}.jsonl.gz", looks)
            if variant.name in CASE_VARIANTS:
                looks_by_variant[variant.name] = looks
                records_by_variant[variant.name] = merged
        if args.full_variants:
            body["cases"] = case_rows(day, looks_by_variant, records_by_variant, runner.settings)
            body["cases_note"] = "whole-day runs of every variant"
        else:
            body["cases"] = brief_visit_windows(runner, day, start, end, inputs, sweeps, tracks, caches)
            body["cases_note"] = (f"brief visits only: every case variant over {CASE_WINDOW_S / 60:.0f} min either "
                                  "side of each case, each from the same start")
        body["frame_width_note"] = ("looks read the recording at the live look width (the shadow store's), "
                                    "as live reads its ring")
        for camera in caches:
            runner.save_cache(camera)
        body["waited_for_live_s"] = round(runner.admission.day_waited_s, 1)
        body["stages_s"] = {k: round(v, 1) for k, v in runner.stages.items()}
        body["stages_s"]["wall"] = round(time.monotonic() - day_started, 1)
        log(f"{day.isoformat()} stages: " + ", ".join(f"{k} {v:.0f}" + ("" if k.endswith("_calls") else " s")
                                                     for k, v in body["stages_s"].items())
            + f", waiting for live {body['waited_for_live_s']:.0f} s")
        (results / day.isoformat()).mkdir(parents=True, exist_ok=True)
        (results / day.isoformat() / "tables.json").write_text(json.dumps(body, indent=1, default=str))
        run_state["done"][day.isoformat()] = body
        save_state()
        elapsed = time.monotonic() - started
        finished = sum(1 for d in days if d.isoformat() in run_state["done"])
        left = (elapsed / max(1, number)) * (len(days) - finished) / 3600
        log(f"{day.isoformat()} done in {(time.monotonic() - day_started) / 60:.0f} min; "
            f"{len(days) - finished} days left, about {left:.1f} h, finishing about {_finish(left)}")
        (results / "tables.txt").write_text(render_tables(run_state["done"]))
    (results / "tables.txt").write_text(render_tables(run_state["done"]))
    runner.close()
    target = out / "replay-results.tgz"
    pack(results, target)
    log(f"finished: {target} (copy it out with: docker cp survng:{target} .)")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--days", default="all", help="all, or dates: 2026-12-23,2026-12-15..2026-12-20")
    parser.add_argument("--config", type=Path, default=Path("/config/config.json"))
    parser.add_argument("--database-dir", type=Path, default=Path("/data/database"))
    parser.add_argument("--recording-index", type=Path, default=Path("/data/recording-index/recordings.sqlite3"))
    parser.add_argument("--recordings-dir", default=None,
                        help="the recordings volume, to check its free space (default: the config's media storage)")
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--cameras", default="all")
    parser.add_argument("--window", help="replay only this part of each day, e.g. 12:00-13:00")
    parser.add_argument("--calibration-day", type=date.fromisoformat, default=CALIBRATION_DAY)
    parser.add_argument("--calibration-hours", default=CALIBRATION_HOURS,
                        help="hours of the calibration day to compare with live; the busiest hour of every camera but "
                             "the gate is added (--window, if given, is used instead)")
    parser.add_argument("--gate-camera", default="gate", help="the camera whose shadow-only people are counted")
    parser.add_argument("--device", help="detector device (default: the live detector's)")
    parser.add_argument("--no-hw-decode", dest="hw_decode", action="store_false")
    parser.add_argument("--looks-per-minute", type=int, default=1_000_000, help="cap on detector passes (default none)")
    parser.add_argument("--max-wait-s", type=float, default=15.0, help="longest wait for live security work")
    parser.add_argument("--motion-workers", type=int, default=max(1, min(8, (os.cpu_count() or 2))),
                        help="processes for motion analysis (a camera-day is split into this many chunks)")
    parser.add_argument("--motion-warmup-s", type=float, default=120.0,
                        help="each motion chunk starts this early to warm up (results are the same as one pass)")
    parser.add_argument("--main-width", type=int, default=1920, help="main-stream width read for close-ups")
    parser.add_argument("--socket", type=Path)
    parser.add_argument("--skip-closeups", action="store_true", help="leave out the main-stream close-up groups")
    parser.add_argument("--full-variants", action="store_true",
                        help="run every variant on whole days (by default the follow-up and look-back-every-sweep "
                             "variants run only around the brief visits)")
    parser.add_argument("--shift-looks-to-live", action="store_true",
                        help="shift each camera's looks by how far its recorded time is from live's, where that is "
                             "steady; measured on the calibration day outside the hours the pass mark is judged on")
    parser.add_argument("--calibrate-only", action="store_true",
                        help="only the calibration day, current rules, no other variants or close-ups")
    parser.add_argument("--continue-uncalibrated", action="store_true",
                        help="go on even if calibration, or the check of corrected labels, fails")
    parser.add_argument("--min-free-gb", type=float, default=2.0)
    parser.add_argument("--min-free-share", type=float, default=0.02)
    parser.add_argument("--min-calibration-pairs", type=int, default=NORMAL_MIN_PAIRS,
                        help="pairs where either side's normal pass saw something, needed to judge calibration")
    parser.add_argument("--stability-moments", type=int, default=120,
                        help="moments for the zoomed-pass and close-up stability checks")
    parser.add_argument("--max-hours-per-day", type=float, default=3.0,
                        help="stop before the days if the projection is over this many hours per recorded day")
    parser.add_argument("--allow-slow", action="store_true", help="go ahead even if the projection is over the limit")
    args = parser.parse_args(argv)
    try:
        os.nice(10)
    except OSError:
        pass
    # Detached (docker exec -d) there is no terminal: every warning, library log and error goes to
    # errors.log beside progress.log, and a crash is also noted in progress.log.
    args.out_dir.mkdir(parents=True, exist_ok=True)
    errors = (args.out_dir / "errors.log").open("a", buffering=1)
    previous_stderr = sys.stderr
    sys.stderr = errors
    handler = logging.StreamHandler(errors)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger()
    root.addHandler(handler)
    if root.level > logging.WARNING or root.level == logging.NOTSET:
        root.setLevel(logging.WARNING)
    try:
        return run(args)
    except Exception:
        text = traceback.format_exc()
        errors.write(f"{datetime.now().isoformat(timespec='seconds')} the run stopped on an error:\n{text}\n")
        with (args.out_dir / "progress.log").open("a") as progress:
            progress.write(f"{datetime.now().strftime('%H:%M:%S')} stopped on an error: "
                           f"{text.strip().splitlines()[-1]} (details in {args.out_dir / 'errors.log'}); "
                           "rerun the same command to resume\n")
        return 1
    finally:
        root.removeHandler(handler)
        sys.stderr = previous_stderr
        errors.close()


if __name__ == "__main__":
    raise SystemExit(main())
