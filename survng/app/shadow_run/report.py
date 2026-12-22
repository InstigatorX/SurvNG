"""The daily side-by-side report.

It compares what the shadow rules WOULD have produced with what today's
system produced on the same day. Today's incidents are read read-only from
the main database, and only to count them and their camera windows.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import statistics
import time
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, tzinfo
from pathlib import Path
from typing import Any, Callable

from .settings import ShadowSettings
from .store import ShadowStore

LOGGER = logging.getLogger(__name__)

RealWindows = list[tuple[str, str, float, float]]  # (incident_id, camera, start, end)


def day_bounds(day: date, tz: tzinfo | None = None) -> tuple[float, float]:
    """The day's start and end epochs, in ``tz`` (host-local time when None)."""
    start = datetime(day.year, day.month, day.day, tzinfo=tz).timestamp()
    following = day + timedelta(days=1)
    end = datetime(following.year, following.month, following.day, tzinfo=tz).timestamp()
    return start, end


def read_real_incidents(main_db: Path | str | None, start: float, end: float) -> RealWindows | None:
    """Today's incidents and their camera windows, read-only. None when unreadable."""
    if not main_db:
        return None
    path = Path(main_db)
    if not path.exists():
        return None
    try:
        conn = sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True, timeout=1.0)
    except sqlite3.Error:
        return None
    try:
        rows = conn.execute(
            "select i.id, e.camera_id, e.start_epoch, e.end_epoch from scene_incidents i "
            "join scene_episodes e on e.incident_id = i.id "
            "where i.historical = 0 and i.start_epoch >= ? and i.start_epoch < ?",
            (start, end),
        ).fetchall()
        return [(str(r[0]), str(r[1]), float(r[2]), float(r[3])) for r in rows]
    except sqlite3.Error as error:
        LOGGER.info("shadow report could not read today's incidents: %s", type(error).__name__)
        return None
    finally:
        conn.close()


def _overlaps(a0: float, a1: float, b0: float, b1: float, slack: float) -> bool:
    return a0 - slack <= b1 and b0 - slack <= a1


def _duration_summary(values: list[float]) -> dict[str, float]:
    if not values:
        return {"count": 0}
    ordered = sorted(values)
    return {
        "count": len(ordered),
        "median_s": round(statistics.median(ordered), 1),
        "p90_s": round(ordered[min(len(ordered) - 1, int(0.9 * len(ordered)))], 1),
        "max_s": round(ordered[-1], 1),
    }


def build_report(
    store: ShadowStore,
    day: date,
    settings: ShadowSettings,
    *,
    real: RealWindows | None = None,
    camera_facts: dict[str, Any] | None = None,
    tz: tzinfo | None = None,
) -> dict[str, Any]:
    start, end = day_bounds(day, tz)
    q = store.rows

    triggers = q("select camera, count(*) n, sum(absorbed) a from shadow_triggers where t>=? and t<? group by camera", (start, end))
    looks = q("select outcome, source, crop, late, count(*) n from shadow_looks where t>=? and t<? group by outcome, source, crop, late", (start, end))
    look_counts: Counter[str] = Counter()
    for row in looks:
        look_counts[row["outcome"]] += row["n"]
        look_counts[f"source_{row['source']}"] += row["n"]
        if row["crop"]:
            look_counts["crop"] += row["n"]
        if row["late"]:
            look_counts["late"] += row["n"]

    stretches = q("select * from shadow_stretches where opened_t>=? and opened_t<?", (start, end))
    normal = [r for r in stretches if not r["movement"]]
    movement = [r for r in stretches if r["movement"]]
    durations = [r["closed_t"] - r["opened_t"] for r in normal if r["closed_t"] is not None]
    incidents = q("select * from shadow_incidents where start_t>=? and start_t<?", (start, end))
    cams_per_incident = Counter(len(json.loads(r["cameras_json"])) for r in incidents)
    sounds = q("select t, causes_json from shadow_sounds where t>=? and t<?", (start, end))
    sounds_by_camera: Counter[str] = Counter()
    for row in sounds:
        for cause in json.loads(row["causes_json"]):
            sounds_by_camera[str(cause.get("camera"))] += 1
    busiest = q(
        "select camera, cast(t/3600 as integer) hour, count(*) n from shadow_looks "
        "where t>=? and t<? and outcome='counted' group by camera, hour order by n desc limit 1",
        (start, end),
    )
    gaps = q(
        "select camera, reason, count(*) n, sum(coalesce(end_t, ?) - start_t) s from shadow_gaps "
        "where start_t < ? and coalesce(end_t, ?) >= ? group by camera, reason",
        (end, end, end, start),
    )
    departures = q("select camera, t, fact from shadow_spot_events where event='departed' and t>=? and t<?", (start, end))
    ledger = q(
        "select stage, sum(count) count, sum(seconds) seconds, sum(shed) shed, sum(failed) failed "
        "from shadow_ledger where hour>=? and hour<? group by stage",
        (int(start // 3600), int(end // 3600) + 1),
    )
    windows = q("select count(*) n from shadow_windows where t>=? and t<? and outcome='nothing'", (start, end))
    unrecorded = q(
        "select camera, count(*) n from shadow_windows where t>=? and t<? and outcome='movement_unrecorded' "
        "group by camera", (start, end),
    )
    reappeared = q("select count(*) n from shadow_spot_events where event='reappeared' and t>=? and t<?", (start, end))
    pictures = q("select count(*) n, coalesce(sum(bytes), 0) b from shadow_pictures where t>=? and t<?", (start, end))
    pictures_total = q("select count(*) n, coalesce(sum(bytes), 0) b from shadow_pictures")
    sweeps = q("select camera, count(*) n from shadow_windows where t>=? and t<? and outcome='sweep' group by camera",
               (start, end))
    sweep_windows = q("select camera, count(*) n from shadow_triggers where t>=? and t<? and source='sweep' group by camera",
                      (start, end))

    report: dict[str, Any] = {
        "day": day.isoformat(),
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "settings": settings.as_record(),
        "triggers": {
            "total": sum(r["n"] for r in triggers),
            "absorbed_by_open_stretch": sum(r["a"] or 0 for r in triggers),
            "by_camera": {r["camera"]: r["n"] for r in triggers},
        },
        "looks": {
            "run": look_counts["counted"],
            "shed": look_counts["shed"],
            "repeated": look_counts["repeat"],
            "failed": look_counts["failed"],
            "late": look_counts["late"],
            "crop_passes": look_counts["crop"],
            "ring": look_counts["source_ring"],
            "live": look_counts["source_live"],
            "empty_windows": windows[0]["n"] if windows else 0,
        },
        "stretches": {
            "opened": len(normal),
            "follow_ons": sum(1 for r in normal if r["follow_on"]),
            "interrupted": sum(1 for r in normal if r["end_reason"] == "interrupted"),
            "durations": _duration_summary(durations),
            "zone_not_checked": sum(1 for r in normal if r["zone_not_checked"]),
            "by_camera": dict(Counter(r["camera"] for r in normal)),
        },
        "incidents": {
            "opened": len(incidents),
            "cameras_per_incident": {str(k): v for k, v in sorted(cams_per_incident.items())},
        },
        "movement": {
            "recorded": len(movement),
            "share": round(len(movement) / len(stretches), 3) if stretches else 0.0,
            # Watched beyond the hourly row cap and not in "recorded" or "share".
            "unrecorded": sum(r["n"] for r in unrecorded),
            "unrecorded_by_camera": {r["camera"]: r["n"] for r in unrecorded},
        },
        "would_be_sounds": {"total": len(sounds), "by_camera": dict(sounds_by_camera)},
        "would_be_ai_calls": sum(1 for r in normal if r["would_describe"]),
        "busiest_camera_hour": (
            {"camera": busiest[0]["camera"], "hour": time.strftime("%H:00", time.localtime(busiest[0]["hour"] * 3600)),
             "looks": busiest[0]["n"]} if busiest else None
        ),
        "could_not_look": [
            {"camera": r["camera"], "reason": r["reason"], "gaps": r["n"], "seconds": round(r["s"] or 0.0, 1)}
            for r in gaps
        ],
        "departures": [{"camera": r["camera"], "t": r["t"], "fact": r["fact"]} for r in departures],
        # The background sweep: what it ran, what it started, what it opened.
        "sweep": {
            "looks": sum(r["n"] for r in sweeps),
            "windows": sum(r["n"] for r in sweep_windows),
            "stretches": sum(1 for r in normal if json.loads(r["record_json"] or "{}").get("trigger_source") == "sweep"),
            "by_camera": {
                camera: {
                    "looks": next((r["n"] for r in sweeps if r["camera"] == camera), 0),
                    "windows": next((r["n"] for r in sweep_windows if r["camera"] == camera), 0),
                    "stretches": sum(1 for r in normal if r["camera"] == camera
                                     and json.loads(r["record_json"] or "{}").get("trigger_source") == "sweep"),
                }
                for camera in sorted({r["camera"] for r in sweeps} | {r["camera"] for r in sweep_windows})
            },
        },
        # Departures followed by a vehicle at the same place within reappear_window_s.
        "departures_reappeared": reappeared[0]["n"] if reappeared else 0,
        "ledger": {
            r["stage"]: {"count": r["count"], "seconds": round(r["seconds"] or 0.0, 3), "shed": r["shed"], "failed": r["failed"]}
            for r in ledger
        },
        "cameras": camera_facts or {},
        "pictures": {
            "written": pictures[0]["n"] if pictures else 0,
            "bytes": pictures[0]["b"] if pictures else 0,
            "kept_total": pictures_total[0]["n"] if pictures_total else 0,
            "kept_bytes": pictures_total[0]["b"] if pictures_total else 0,
        },
    }
    report["comparison"] = compare(real, normal, settings.recall_slack_s)
    return report


def compare(real: RealWindows | None, shadow_rows, slack: float) -> dict[str, Any]:
    """Fast-look recall: today's incidents vs shadow stretches, by camera and time."""
    if real is None:
        return {"available": False}
    by_camera: dict[str, list[tuple[float, float]]] = defaultdict(list)
    for row in shadow_rows:
        by_camera[row["camera"]].append((row["opened_t"], row["closed_t"] or row["opened_t"] + 600))
    real_by_camera: dict[str, list[tuple[float, float]]] = defaultdict(list)
    for _incident, camera, s, e in real:
        real_by_camera[camera].append((s, e))
    incidents = {incident for incident, *_rest in real}
    matched_incidents = {
        incident for incident, camera, s, e in real
        if any(_overlaps(s, e, a, b, slack) for a, b in by_camera.get(camera, ()))
    }
    shadow_hits = sum(
        1 for row in shadow_rows
        if any(_overlaps(row["opened_t"], row["closed_t"] or row["opened_t"] + 600, s, e, slack)
               for s, e in real_by_camera.get(row["camera"], ()))
    )
    windows = len(real)
    windows_hit = sum(
        1 for _incident, camera, s, e in real
        if any(_overlaps(s, e, a, b, slack) for a, b in by_camera.get(camera, ()))
    )
    return {
        "available": True,
        "real_incidents": len(incidents),
        "real_camera_windows": windows,
        "real_windows_with_shadow_stretch": windows_hit,
        "real_incidents_with_shadow_stretch": len(matched_incidents),
        "real_incidents_missed_by_shadow": len(incidents) - len(matched_incidents),
        "shadow_stretches": len(shadow_rows),
        "shadow_stretches_with_real_incident": shadow_hits,
        "shadow_stretches_without_real_incident": len(shadow_rows) - shadow_hits,
    }


def render_markdown(report: dict[str, Any]) -> str:
    r = report
    lines = [f"# Shadow run, {r['day']}", ""]
    c = r["comparison"]
    lines += ["## Side by side", "", "| | Shadow (would be) | Today |", "| --- | --- | --- |"]
    lines.append(f"| Incidents | {r['incidents']['opened']} | {c['real_incidents'] if c.get('available') else 'n/a'} |")
    lines.append(f"| Camera stretches | {r['stretches']['opened']} | {c['real_camera_windows'] if c.get('available') else 'n/a'} |")
    lines.append(f"| Sounds | {r['would_be_sounds']['total']} | (not compared) |")
    lines.append(f"| AI calls | {r['would_be_ai_calls']} | (not compared) |")
    lines.append("")
    if c.get("available"):
        lines += [
            "## Fast-look recall",
            "",
            f"- Today's incidents with a shadow stretch on the same camera at an overlapping time: "
            f"{c['real_incidents_with_shadow_stretch']} of {c['real_incidents']} "
            f"(missed: {c['real_incidents_missed_by_shadow']}).",
            f"- Shadow stretches with a matching incident today: {c['shadow_stretches_with_real_incident']} of "
            f"{c['shadow_stretches']} (without: {c['shadow_stretches_without_real_incident']}).",
            "",
        ]
    else:
        lines += ["## Fast-look recall", "", "Today's incidents could not be read for this day.", ""]
    lost = int((r["ledger"].get("trigger_lost") or {}).get("count") or 0)
    if lost:
        lines += [f"Note: {lost} upstream event(s) were lost before the shadow run saw them (counted, not misses "
                  "of the rules); some may have been triggers.", ""]
    t, lk, st = r["triggers"], r["looks"], r["stretches"]
    lines += [
        "## Work",
        "",
        f"- Triggers: {t['total']} ({t['absorbed_by_open_stretch']} absorbed by an open stretch).",
        f"- Looks run: {lk['run']} (ring {lk['ring']}, live {lk['live']}, crop passes {lk['crop_passes']}); "
        f"shed {lk['shed']}, repeated {lk['repeated']}, failed {lk['failed']}, late {lk['late']}.",
        f"- Look windows that found nothing: {lk['empty_windows']}.",
        f"- Stretches: {st['opened']} (follow-ons {st['follow_ons']}, interrupted {st['interrupted']}, "
        f"zone not checked {st['zone_not_checked']}). Durations: {st['durations']}.",
        f"- Cameras per incident: {r['incidents']['cameras_per_incident']}.",
        f"- Movement: {r['movement']['recorded']} rows ({r['movement']['share']:.0%} of stretches); "
        f"{r['movement']['unrecorded']} more watched beyond the hourly row cap and not counted in that share"
        f" {r['movement']['unrecorded_by_camera'] or ''}.".replace(" .", "."),
        f"- Would-be sounds by camera: {r['would_be_sounds']['by_camera']}.",
        f"- Busiest camera-hour: {r['busiest_camera_hour']}.",
        f"- Pictures: {r['pictures']['written']} written ({r['pictures']['bytes']} bytes); "
        f"{r['pictures']['kept_total']} kept in all ({r['pictures']['kept_bytes']} bytes).",
        f"- Background sweep: {r['sweep']['looks']} looks, {r['sweep']['windows']} started a look window, "
        f"{r['sweep']['stretches']} stretches opened from a sweep. Per camera: {r['sweep']['by_camera'] or '{}'}.",
        f"- Looks where a weak-only kind was ignored inside an open stretch: "
        f"{int((r['ledger'].get('weak_ignored') or {}).get('count') or 0)} (a faint real subject no longer extends "
        "or joins an incident; this measures how often that happened).",
        f"- Looks where a present kind was ignored because it did not move: "
        f"{int((r['ledger'].get('still_ignored') or {}).get('count') or 0)} (a detector error that sits still, or a "
        "subject standing still, no longer opens, joins or extends an incident; this measures how often that happened).",
        f"- Detections only the zoomed (crop) pass saw, with no normal pass to back them up, ignored: "
        f"{int((r['ledger'].get('crop_unbacked') or {}).get('count') or 0)}.",
        f"- Parts that rejoined their camera's previous incident (the subject out of view briefly): "
        f"{int((r['ledger'].get('same_camera_rejoin') or {}).get('count') or 0)}.",
        f"- Stretches opened by a clearly seen, large person that had not moved yet: "
        f"{int((r['ledger'].get('clear_person') or {}).get('count') or 0)}.",
        f"- Look windows where a weak opening was refused at a place that never had a strong detection: "
        f"{int((r['ledger'].get('weak_open_refused') or {}).get('count') or 0)} (a faint subject standing still "
        "opens nothing until seen clearly; this measures how often that happened).",
        "",
    ]
    if r["could_not_look"]:
        lines += ["## Could not look", ""]
        lines += [f"- {g['camera']}: {g['reason']}, {g['gaps']} gap(s), {g['seconds']} s" for g in r["could_not_look"]]
        lines.append("")
    if r["departures"]:
        lines += ["## Departures", "",
                  f"- Followed by a vehicle at the same place within minutes: {r['departures_reappeared']} "
                  "(possible false departures)."]
        lines += [f"- {d['camera']} {time.strftime('%H:%M', time.localtime(d['t']))}: {d['fact']}" for d in r["departures"]]
        lines.append("")
    cams = r.get("cameras") or {}
    if cams:
        lines += ["## Cameras", ""]
        unchecked = cams.get("zoned_without_proven_alignment", 0)
        lines.append(f"- Zoned cameras without proven sub/main stream alignment: {unchecked}.")
        sizes = cams.get("sub_stream") or {}
        modes = cams.get("recording") or {}
        for camera in sorted(set(sizes) | set(modes)):
            lines.append(f"- {camera}: " + " · ".join(camera_line(sizes.get(camera), modes.get(camera) or {})))
        lines.append("")
    lines += ["## Ledger", "", "| Stage | Count | Seconds | Shed | Failed |", "| --- | --- | --- | --- | --- |"]
    for stage, v in sorted(r["ledger"].items()):
        lines.append(f"| {stage} | {v['count']} | {v['seconds']} | {v['shed']} | {v['failed']} |")
    lines += ["", "## Thresholds in force", "", "```json", json.dumps(r["settings"], indent=1, sort_keys=True), "```", ""]
    return "\n".join(lines)


def write_report(
    store: ShadowStore,
    day: date,
    settings: ShadowSettings,
    out_dir: Path,
    *,
    real_reader: Callable[[float, float], RealWindows | None] | None = None,
    camera_facts: dict[str, Any] | None = None,
) -> dict[str, Any]:
    start, end = day_bounds(day)
    real = real_reader(start, end) if real_reader else None
    report = build_report(store, day, settings, real=real, camera_facts=camera_facts)
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / f"{day.isoformat()}.json").write_text(json.dumps(report, indent=1, sort_keys=True, default=str))
    (out_dir / f"{day.isoformat()}.md").write_text(render_markdown(report))
    store.save_report(day.isoformat(), report)
    return report


def camera_line(size: Any, mode: dict[str, Any]) -> list[str]:
    """"sub-stream 896x672 · main recorded fragmented · sub-stream recorded" (unknown where not known)."""
    parts = [f"sub-stream {size}"] if size else []
    main, fragmented, sub = mode.get("main_recorded"), mode.get("main_fragmented"), mode.get("sub_recorded")
    if main is False:
        parts.append("main not recorded")
    elif fragmented is True:
        parts.append("main recorded fragmented")
    elif fragmented is False:
        parts.append("main recorded, not fragmented")
    else:
        parts.append("main recording unknown")
    parts.append("sub-stream recorded" if sub is True else "sub-stream not recorded" if sub is False
                 else "sub-stream recording unknown")
    return parts


def _recording_digest(report: dict[str, Any]) -> dict[str, dict[str, bool | None]]:
    modes = (report.get("cameras") or {}).get("recording") or {}
    return {
        str(camera): {key: (mode.get(key) if isinstance(mode.get(key), bool) else None)
                      for key in ("main_recorded", "main_fragmented", "sub_recorded")}
        for camera, mode in modes.items() if isinstance(mode, dict)
    }


def summary(report: dict[str, Any] | None) -> dict[str, Any]:
    """The small allowlisted digest shown in the observability snapshot."""
    if not report:
        return {}
    c = report.get("comparison") or {}
    return {
        "day": str(report.get("day") or "")[:10],
        "triggers": int(report["triggers"]["total"]),
        "looks_run": int(report["looks"]["run"]),
        "looks_shed": int(report["looks"]["shed"]),
        "looks_repeated": int(report["looks"]["repeated"]),
        "stretches": int(report["stretches"]["opened"]),
        "follow_ons": int(report["stretches"]["follow_ons"]),
        "incidents": int(report["incidents"]["opened"]),
        "movement_share": float(report["movement"]["share"]),
        "movement_unrecorded": int(report["movement"].get("unrecorded", 0)),
        "departures_reappeared": int(report.get("departures_reappeared", 0)),
        "would_be_sounds": int(report["would_be_sounds"]["total"]),
        "would_be_ai_calls": int(report["would_be_ai_calls"]),
        "weak_ignored": int((report["ledger"].get("weak_ignored") or {}).get("count") or 0),
        "weak_open_refused": int((report["ledger"].get("weak_open_refused") or {}).get("count") or 0),
        "still_ignored": int((report["ledger"].get("still_ignored") or {}).get("count") or 0),
        "clear_person_openings": int((report["ledger"].get("clear_person") or {}).get("count") or 0),
        "same_camera_rejoins": int((report["ledger"].get("same_camera_rejoin") or {}).get("count") or 0),
        "crop_unbacked": int((report["ledger"].get("crop_unbacked") or {}).get("count") or 0),
        "sweeps": int((report.get("sweep") or {}).get("looks", 0)),
        "sweep_windows": int((report.get("sweep") or {}).get("windows", 0)),
        "sweep_stretches": int((report.get("sweep") or {}).get("stretches", 0)),
        "real_incidents": int(c["real_incidents"]) if c.get("available") else None,
        "real_incidents_missed": int(c["real_incidents_missed_by_shadow"]) if c.get("available") else None,
        # Per camera: main recorded and fragmented, sub-stream recorded (which cameras the fast main-stream steps can use).
        "recording": _recording_digest(report),
    }
