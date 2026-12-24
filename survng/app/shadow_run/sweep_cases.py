"""Would extra looks around a sweep catch brief visits? A read-only test on recordings.

For each case (a camera and a moment where today's system saw a brief visit
and the shadow run did not), replay a few minutes of that camera from its
recordings exactly as the live shadow run looked then: its own triggers and
its own sweep times (from the shadow store), with today's thresholds. Then
again with follow-up looks after an empty sweep (sweep_followups_s) at
+1, +2 and +4 s, and once more with frames 2 s and 1 s before each sweep as
well. Prints one table: what was seen near the moment, and whether an
incident opens, for each variant. Then the cost: the extra detector passes
the follow-ups would add per hour on each camera, from a whole day's live
sweeps (the shadow store; nothing is decoded for this part).

Read-only: it reads the shadow store, the recording index and the
recordings (the sub-stream where there is one, otherwise the main one; an
open fragmented segment is read up to its last completed fragment, never
waited for) and writes nothing. It pauses while live security work is
waiting on the detector, as from_recordings does.

Run it on the Docker host, inside the SurvNG container as its service user::

    docker exec -u survng survng nice -n 19 python -m survng.app.shadow_run.sweep_cases
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable, Iterable

from .from_recordings import (
    CameraFacts,
    CameraReplay,
    RecordingFrames,
    ReplaySettings,
    _ro,
    camera_ends,
    continuous_from_shadow,
    inputs_from_shadow,
    live_admission,
    sweeps_from_shadow,
    widths_from_shadow,
)
from .replay import parse_overrides
from .report import day_bounds
from .settings import ShadowSettings


@dataclass(frozen=True)
class Case:
    camera: str
    at: float  # the moment of the brief visit (local time)
    name: str


# The owner's cases: brief visits today's system caught and the shadow run
# missed, where the live sweeps 10 s apart all found nothing.
DEFAULT_CASES = (
    ("new-camera", "2026-12-21 09:51:29", "Downstairs 21 Dec 09:51:29"),
    ("gate", "2026-12-21 11:32:16", "Gate 21 Dec 11:32:16"),
    ("new-camera", "2026-12-22 10:21:50", "Downstairs 22 Dec 10:21:50"),
    ("new-camera", "2026-12-22 10:25:22", "Downstairs 22 Dec 10:25:22"),
    ("new-camera", "2026-12-22 10:27:04", "Downstairs 22 Dec 10:27:04"),
)

VARIANTS = (
    ("none", ()),
    ("+1,+2,+4 s", (1.0, 2.0, 4.0)),
    ("-2,-1 and +1,+2,+4 s", (-2.0, -1.0, 1.0, 2.0, 4.0)),
)

BEFORE_S = 90.0  # replayed before the moment (the engine's state warms up)
AFTER_S = 90.0
SEEN_S = 15.0  # "seen near the moment": looks within this of it
OPENS_BEFORE_S = 30.0  # an incident starting this close to the moment counts as catching it
OPENS_AFTER_S = 60.0


def parse_cases(values: Iterable[str]) -> list[Case]:
    """``camera@YYYY-MM-DD HH:MM:SS`` each; the defaults when none."""
    items = list(values) or [f"{camera}@{at}@{name}" for camera, at, name in DEFAULT_CASES]
    cases = []
    for item in items:
        camera, _, rest = item.partition("@")
        at, _, name = rest.partition("@")
        when = datetime.strptime(at.strip(), "%Y-%m-%d %H:%M:%S").timestamp()
        cases.append(Case(camera.strip(), when, name.strip() or f"{camera.strip()} {at.strip()}"))
    return cases


def _qualifies(det: dict[str, Any], settings: ShadowSettings) -> bool:
    return bool(settings.kind_of(det.get("label", "")) and det.get("reporting", True)
                and float(det.get("confidence") or 0) >= settings.floor_confidence)


def summarise_case(case: Case, looks: list[dict[str, Any]], records: list[dict[str, Any]],
                   settings: ShadowSettings) -> dict[str, Any]:
    """What was seen near the moment, how many looks ran, and whether an incident opened for it."""
    near = [look for look in looks if abs(float(look["t"]) - case.at) <= SEEN_S]
    best: dict[str, float] = {}
    for look in near:
        for det in look.get("detections") or ():
            if _qualifies(det, settings):
                kind = settings.kind_of(det["label"]) or det["label"]
                best[kind] = max(best.get(kind, 0.0), float(det["confidence"]))
    opened = [r for r in records if r["type"] == "incident"
              and case.at - OPENS_BEFORE_S <= float(r["start_t"]) <= case.at + OPENS_AFTER_S]
    return {
        "looks_near": len(near),
        "seen": ", ".join(f"{kind} {conf:.2f}" for kind, conf in sorted(best.items(), key=lambda kv: -kv[1])) or "nothing",
        "opens": bool(opened),
        "looks": len(looks),
    }


def run_case(case: Case, settings: ShadowSettings, replay: ReplaySettings, facts: CameraFacts,
             inputs: list[Any], sweep_times: list[float], frames: Callable, detect: Callable,
             admission: Callable[[], bool]) -> dict[str, dict[str, Any]]:
    result = {}
    for label, followups in VARIANTS:
        variant = ShadowSettings.from_record({**settings.as_record(), "sweep_followups_s": list(followups)})
        looks: list[dict[str, Any]] = []

        def emit(record: dict[str, Any]) -> None:
            if record["type"] == "look":
                looks.append(record)

        sim = CameraReplay(case.camera, variant, replay, inputs, facts, frames, detect, admission, emit,
                           sweep_times=sweep_times)
        sim.run(case.at - BEFORE_S, case.at + AFTER_S)
        result[label] = summarise_case(case, looks, sim.engine.records, variant)
    return result


def sweep_cost(shadow_path: Path, day: date, cameras: Iterable[str], settings: ShadowSettings) -> dict[str, Any]:
    """Extra detector passes per hour from follow-ups, from the day's live sweeps (read-only, no decoding).

    Each live sweep whose look found nothing at or above the floor in zone
    would add one pass per positive offset; the frames before a sweep add
    one per negative offset on every sweep. Follow-ups that themselves find
    something start a look window (not counted: those are the visits it is
    meant to catch).
    """
    start, end = day_bounds(day)
    wanted = set(cameras)
    hours = (end - start) / 3600.0
    per_camera: dict[str, dict[str, Any]] = {}
    with closing(_ro(shadow_path)) as conn:
        rows = conn.execute(
            "select w.camera, w.t, l.detections_json from shadow_windows w left join shadow_looks l "
            "on l.camera = w.camera and abs(l.t - w.t) < 0.01 "
            "where w.outcome = 'sweep' and w.t >= ? and w.t < ?", (start, end)).fetchall()
    for row in rows:
        camera = row["camera"]
        if camera not in wanted:
            continue
        entry = per_camera.setdefault(camera, {"sweeps": 0, "empty": 0, "by_hour": [0] * 24})
        entry["sweeps"] += 1
        dets = json.loads(row["detections_json"] or "[]")
        if not any(_qualifies(det, settings) for det in dets):
            entry["empty"] += 1
            entry["by_hour"][min(23, int((float(row["t"]) - start) // 3600))] += 1
    out: dict[str, Any] = {}
    for camera in sorted(wanted):
        entry = per_camera.get(camera, {"sweeps": 0, "empty": 0, "by_hour": [0] * 24})
        after = 3 * entry["empty"]  # +1, +2, +4 s
        before = 2 * entry["sweeps"]  # -2, -1 s on every sweep
        out[camera] = {
            "sweeps": entry["sweeps"], "empty_sweeps": entry["empty"],
            "extra_per_hour_after": round(after / hours, 1),
            "extra_per_hour_after_and_before": round((after + before) / hours, 1),
            "busiest_hour_extra_after": 3 * max(entry["by_hour"]),
        }
    return out


def render(cases: list[Case], results: list[dict[str, dict[str, Any]]], cost: dict[str, Any], cost_day: date) -> str:
    lines = ["Extra looks around sweeps: does an incident open for the brief visit?", ""]
    header = f"{'case':30} | {'seen near it (no follow-ups)':30} | " + " | ".join(f"{label:>22}" for label, _ in VARIANTS)
    lines += [header, "-" * len(header)]
    for case, result in zip(cases, results):
        cells = []
        for label, _ in VARIANTS:
            item = result[label]
            cells.append(f"{('opens' if item['opens'] else 'no') + ' (' + item['seen'] + ')':>22}")
        lines.append(f"{case.name[:30]:30} | {result[VARIANTS[0][0]]['seen'][:30]:30} | " + " | ".join(cells))
    lines += ["", f"Cost on {cost_day.isoformat()} (live sweeps from the shadow store):", ""]
    lines.append(f"{'camera':14} | {'sweeps':>6} | {'empty':>6} | {'extra/h +1,+2,+4':>17} | "
                 f"{'extra/h with -2,-1':>18} | {'busiest hour +1,+2,+4':>22}")
    for camera, item in cost.items():
        lines.append(f"{camera:14} | {item['sweeps']:>6} | {item['empty_sweeps']:>6} | "
                     f"{item['extra_per_hour_after']:>17} | {item['extra_per_hour_after_and_before']:>18} | "
                     f"{item['busiest_hour_extra_after']:>22}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--config", type=Path, default=Path("/config/config.json"))
    parser.add_argument("--database-dir", type=Path, default=Path("/data/database"))
    parser.add_argument("--recording-index", type=Path, default=Path("/data/recording-index/recordings.sqlite3"))
    parser.add_argument("--case", action="append", default=[], metavar="CAMERA@YYYY-MM-DD HH:MM:SS[@NAME]",
                        help="a case to test (default: the owner's five)")
    parser.add_argument("--cost-day", type=date.fromisoformat, default=date(2026, 12, 23))
    parser.add_argument("--set", action="append", default=[], metavar="NAME=VALUE", help="a shadow run threshold")
    parser.add_argument("--device", default="CPU", help="OpenVINO device for the detector")
    parser.add_argument("--socket", type=Path, help="SurvNG's observability socket (default: the service socket)")
    parser.add_argument("--no-live-check", action="store_true", help="do not pause for live work")
    parser.add_argument("--json", action="store_true", help="print the results as JSON instead of the table")
    args = parser.parse_args(argv)

    from ..config import AppConfig
    from ..scene_zone_admission import establishment_zone_policy

    config = AppConfig.model_validate(json.loads(args.config.read_text()))
    settings = ShadowSettings.from_record({**dict(config.shadow_run.thresholds), **parse_overrides(args.set)})
    replay = ReplaySettings()
    cases = parse_cases(args.case)
    cameras = sorted({case.camera for case in cases})
    by_id = {c.id: c for c in config.cameras}
    missing = [camera for camera in cameras if camera not in by_id]
    if missing:
        parser.error(f"unknown camera ids: {', '.join(missing)} (known: {', '.join(sorted(by_id))})")
    shadow_path = args.database_dir / "shadow-run.sqlite3"
    continuous = continuous_from_shadow(shadow_path, cameras)
    facts = {}
    for camera in cameras:
        try:
            policy = establishment_zone_policy(by_id[camera])
        except Exception:
            policy = None
        facts[camera] = CameraFacts(policy=policy, trusted=True, continuous=camera in continuous)
    fragmented = {c for c in cameras if by_id[c].recording_fragmented}
    now = time.time()
    ends, notes = camera_ends(cameras, fragmented, now, now, args.recording_index)

    os.nice(19)
    from ..detector import OpenVinoDetector

    detector = OpenVinoDetector(config.detector.model_copy(update={"device": args.device, "cache_enabled": False}))

    def detect(image):
        objects = detector.detect(image, confidence_threshold=settings.floor_confidence)
        return [item for item in objects if isinstance(item, dict) and "box" in item]

    frames = RecordingFrames(args.recording_index, config.ffmpeg_path or "ffmpeg", widths_from_shadow(shadow_path),
                             replay, open_until={c: ends[c] for c in notes if c in fragmented})
    admission = (lambda: True) if args.no_live_check else live_admission(args.socket)
    started = time.monotonic()
    results = []
    for case in cases:
        window = (case.at - BEFORE_S, case.at + AFTER_S)
        inputs = (inputs_from_shadow(shadow_path, *window, [case.camera]) or {}).get(case.camera, [])
        sweeps = sweeps_from_shadow(shadow_path, *window, [case.camera])[case.camera]
        results.append(run_case(case, settings, replay, facts[case.camera], inputs, sweeps, frames.frame_at,
                                detect, admission))
        print(f"{case.name}: done ({time.monotonic() - started:.0f} s)", file=sys.stderr)
    cost = sweep_cost(shadow_path, args.cost_day, cameras, settings)
    if args.json:
        print(json.dumps({"cases": [{"case": c.name, "camera": c.camera, "at": c.at, **r}
                                    for c, r in zip(cases, results)],
                          "cost": cost, "decode_errors": frames.errors[:20]}, indent=1))
    else:
        print(render(cases, results, cost, args.cost_day))
        if frames.errors:
            print(f"\ndecode errors: {len(frames.errors)} (first: {frames.errors[0]})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
