"""Is a close-up from the main stream a sound replacement for the zoomed pass on the sub-stream?

At the same moments and the same region, what the live detector says for:

    A  the sub-stream frame (the normal pass),
    B  a crop of it around the motion box (today's second, zoomed pass),
    C  the same region cropped from the main-stream frame,
    D  the main-stream frame (reference).

The region is the live crop region (runtime._crop_region with crop_margin)
of the replayed motion box at that moment; where the replay has no motion
box there, the region of the detection under test is used and the row says
so. Groups: 1 the cat (new-camera, 23 Dec), 2 the parts that exist only
thanks to the zoomed pass, 3 Gate people only the zoomed pass saw and the
crop-backup rule ignored (a spread sample from the shadow store), 4 Gate
people the normal pass saw at 0.80 or more (controls).

Also measured: decode and detector time per close-up, and the offset
between the streams (where a subject is in A and in D at the same time, in
box heights), which sets the margin a moving subject would need. The extra
delay of reading the newest open main-stream fragment live cannot be
measured from recordings; it is estimated from today's readiness rule.

Pictures (A, B, C, D side by side with boxes) for groups 1 and 2 go to a
folder outside the results. Read-only on the shadow store and recordings.
"""

from __future__ import annotations

import json
import statistics
from contextlib import closing
import time
from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable

import cv2
import numpy as np

from .from_recordings import _ro
from .runtime import _crop_region

PERSON_AT = 0.45  # strong_confidence: a "person" for the comparison

CAT_WINDOWS = (("new-camera", "2026-12-23 03:04:20", "2026-12-23 03:05:25"),
               ("new-camera", "2026-12-23 03:05:40", "2026-12-23 03:08:20"))
ZOOM_ONLY_PARTS = tuple(("new-camera", moment) for moment in (
    "2026-12-20 13:32:33", "2026-12-20 13:36:56", "2026-12-20 13:46:51", "2026-12-20 13:50:03",
    "2026-12-20 14:01:01", "2026-12-20 14:35:06", "2026-12-20 16:35:09", "2026-12-20 16:35:49",
    "2026-12-20 20:55:13", "2026-12-20 21:52:34", "2026-12-21 11:32:58", "2026-12-22 10:55:34",
    "2026-12-22 10:58:14", "2026-12-23 17:15:33", "2026-12-23 21:29:09"))
CONFIRMED_REAL = {"2026-12-23 21:29:09"}
GATE_DAYS = (date(2026, 12, 21), date(2026, 12, 22), date(2026, 12, 23))
SAMPLE_PER_DAY = 40
# Today's readiness rule for an open fragmented segment (motion_pipeline.object_detection).
OPEN_FRAGMENT_ESTIMATE_S = 1.5 + 0.25


def _epoch(text: str) -> float:
    return datetime.strptime(text, "%Y-%m-%d %H:%M:%S").timestamp()


def _spread(items: list[Any], n: int) -> list[Any]:
    if len(items) <= n:
        return items
    step = len(items) / n
    return [items[int(i * step)] for i in range(n)]


def gate_samples(shadow_path: Path, camera: str, days: tuple[date, ...] = GATE_DAYS,
                 per_day: int = SAMPLE_PER_DAY) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """(zoomed-pass-only people ignored as crop_unbacked, normal-pass people at 0.80+) at Gate, read-only.

    Older looks have no found_by: there, a person on a look with a crop pass counts as found by it.
    """
    from .report import day_bounds

    false_people: list[dict[str, Any]] = []
    controls: list[dict[str, Any]] = []
    if not shadow_path.is_file():
        return false_people, controls
    with closing(_ro(shadow_path)) as conn:
        for day in days:
            start, end = day_bounds(day)
            zoomed, strong = [], []
            for row in conn.execute("select t, crop, detections_json from shadow_looks where camera=? and t>=? "
                                    "and t<? and status='ok' order by t", (camera, start, end)):
                for det in json.loads(row["detections_json"] or "[]"):
                    if det.get("label") != "person":
                        continue
                    recorded = "found_by" in det  # looks stored since the crop-backup rule
                    by = det["found_by"] if recorded else ("crop" if row["crop"] else "full")
                    conf = float(det.get("confidence") or 0)
                    item = {"t": float(row["t"]), "box": det.get("box"), "confidence": conf, "day": day.isoformat()}
                    unbacked = det.get("ignored") == "crop_unbacked" if recorded else True
                    if by == "crop" and conf >= PERSON_AT and unbacked:
                        zoomed.append(item)
                    elif by == "full" and conf >= 0.80:
                        strong.append(item)
            false_people += _spread(zoomed, per_day)
            controls += _spread(strong, per_day)
    return false_people, controls


def _best(objects: list[dict[str, Any]] | None) -> dict[str, float]:
    best: dict[str, float] = {}
    for item in objects or ():
        label = str(item.get("label") or "")
        best[label] = max(best.get(label, 0.0), float(item.get("confidence") or 0.0))
    return best


def _person(best: dict[str, float]) -> bool:
    return best.get("person", 0.0) >= PERSON_AT


def _say(best: dict[str, float]) -> str:
    return ", ".join(f"{k} {v:.2f}" for k, v in sorted(best.items(), key=lambda kv: -kv[1])[:3]) or "nothing"


def _person_box(objects: list[dict[str, Any]] | None, width: int, height: int) -> tuple[float, ...] | None:
    people = [o for o in objects or () if o.get("label") == "person"]
    if not people:
        return None
    b = max(people, key=lambda o: o.get("confidence", 0))["box"]
    return (b["x1"] / width, b["y1"] / height, b["x2"] / width, b["y2"] / height)


class Closeups:
    def __init__(self, sub_frames: Callable, main_frames: Callable, detect: Callable, motion_for: Callable,
                 crop_margin: float, max_age_s: float, pictures: Path | None, log: Callable[[str], None]) -> None:
        self.sub_frames = sub_frames
        self.main_frames = main_frames
        self.detect = detect
        self.motion_for = motion_for  # (camera, day) -> MotionTrack or None
        self.margin = crop_margin
        self.max_age_s = max_age_s
        self.pictures = pictures
        self.log = log
        self.timings: list[float] = []
        self.offsets: list[float] = []
        self.stream_gaps: list[float] = []

    def moment(self, camera: str, t: float, fallback_box: Any = None, picture_name: str | None = None) -> dict[str, Any]:
        sub = self.sub_frames(camera, t)
        if sub is None:
            return {"t": t, "missing": "sub-stream recording not on disk"}
        sub_t, sub_img = sub
        day = datetime.fromtimestamp(t).date()
        track = self.motion_for(camera, day)
        box = track.motion_box(sub_t, self.max_age_s) if track is not None else None
        region_from = "motion box"
        if box is None and fallback_box:
            box, region_from = tuple(fallback_box), "the detection (no replayed motion box then)"
        h, w = sub_img.shape[:2]
        a = self.detect(sub_img)
        out: dict[str, Any] = {"t": round(sub_t, 2), "A": _say(_best(a)), "region_from": region_from if box else None}
        b = c = d = None
        crops = {}
        if box is not None:
            region = _crop_region(box, w, h, self.margin)
            if region is not None:
                x1, y1, x2, y2 = region
                crops["B"] = sub_img[y1:y2, x1:x2]
                b = self.detect(np.ascontiguousarray(crops["B"]))
        started = time.monotonic()
        main = self.main_frames(camera, sub_t)
        if main is None:
            out["main_missing"] = "main-stream recording not on disk"
        else:
            main_t, main_img = main
            self.stream_gaps.append(abs(main_t - sub_t))
            mh, mw = main_img.shape[:2]
            if box is not None:
                region = _crop_region(box, mw, mh, self.margin)
                if region is not None:
                    x1, y1, x2, y2 = region
                    crops["C"] = main_img[y1:y2, x1:x2]
                    c = self.detect(np.ascontiguousarray(crops["C"]))
            self.timings.append(time.monotonic() - started)
            d = self.detect(main_img)
            pa, pd = _person_box(a, w, h), _person_box(d, mw, mh)
            if pa and pd:
                height = max(pa[3] - pa[1], 1e-6)
                self.offsets.append(abs((pa[0] + pa[2] - pd[0] - pd[2]) / 2) / height)
            if self.pictures is not None and picture_name:
                self._picture(picture_name, sub_img, crops, main_img, a, b, c, d)
        out.update({"B": _say(_best(b)) if b is not None else None, "C": _say(_best(c)) if c is not None else None,
                    "D": _say(_best(d)) if d is not None else None,
                    "B_person": _person(_best(b)), "C_person": _person(_best(c)), "A_person": _person(_best(a))})
        out["B_best"], out["C_best"] = _best(b), _best(c)
        return out

    def _picture(self, name: str, sub: np.ndarray, crops: dict, main: np.ndarray, *passes: Any) -> None:
        tiles = []
        for label, image, objects in (("A sub", sub, passes[0]), ("B zoom", crops.get("B"), passes[1]),
                                      ("C main crop", crops.get("C"), passes[2]), ("D main", main, passes[3])):
            if image is None or not image.size:
                image = np.zeros((90, 160, 3), np.uint8)
            tile = image.copy()
            for o in objects or ():
                bx = o["box"]
                cv2.rectangle(tile, (int(bx["x1"]), int(bx["y1"])), (int(bx["x2"]), int(bx["y2"])), (0, 255, 255), 2)
                cv2.putText(tile, f"{o['label']} {o['confidence']:.2f}", (int(bx["x1"]), max(12, int(bx["y1"]) - 4)),
                            cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 255, 255), 1)
            scale = 360 / tile.shape[0]
            tile = cv2.resize(tile, (max(1, int(tile.shape[1] * scale)), 360))
            cv2.putText(tile, label, (6, 20), cv2.FONT_HERSHEY_SIMPLEX, 0.6, (255, 255, 255), 2)
            tiles.append(tile)
        folder = self.pictures
        if folder is None:
            return
        folder.mkdir(parents=True, exist_ok=True)
        cv2.imwrite(str(folder / f"{name}.jpg"), np.hstack(tiles), [cv2.IMWRITE_JPEG_QUALITY, 85])


def _rate(rows: list[dict[str, Any]], key: str) -> float | None:
    usable = [r for r in rows if "missing" not in r and r.get(key) is not None]
    return round(sum(1 for r in usable if r[key]) / len(usable), 3) if usable else None


def run_groups(c: Closeups, shadow_path: Path, gate: str, save: Callable[[dict[str, Any]], None],
               zoom_passes_per_day: int = 2609) -> dict[str, Any]:
    """All four groups; results are saved after each, so an interruption keeps what is done."""
    out: dict[str, Any] = {}
    cat = []
    for camera, a, b in CAT_WINDOWS:
        t = _epoch(a)
        while t <= _epoch(b):
            cat.append({**c.moment(camera, t, picture_name=f"cat-{datetime.fromtimestamp(t):%H%M%S}"), "camera": camera})
            t += 1.0
    out["1_cat"] = {"rows": cat, "moments": len(cat),
                    "B_person": sum(1 for r in cat if r.get("B_person")),
                    "C_person_where_B_person": sum(1 for r in cat if r.get("B_person") and r.get("C_person")),
                    "pass": "C says cat or nothing where B says person"}
    save(out)
    c.log(f"close-ups: group 1 (cat) {len(cat)} moments")
    parts = []
    for camera, moment in ZOOM_ONLY_PARTS:
        at = _epoch(moment)
        rows = [c.moment(camera, at + dt, picture_name=f"part-{moment.replace(' ', '_').replace(':', '')}-{dt:+d}")
                for dt in range(-10, 11)]
        present = [r for r in rows if "missing" not in r]
        parts.append({"part": moment, "camera": camera, "confirmed_real": moment in CONFIRMED_REAL,
                      "on_disk": bool(present), "B_person_moments": sum(1 for r in present if r.get("B_person")),
                      "C_person_moments": sum(1 for r in present if r.get("C_person")),
                      "C_says": _strongest(present, "C"), "rows": rows})
    out["2_zoom_only_parts"] = {"parts": parts, "note": "the room has a TV once taken for a person: these are "
                                "the shadow run's labels, not truth (only 21:29:09 is confirmed real)"}
    save(out)
    c.log(f"close-ups: group 2 ({len(parts)} parts)")
    false_people, controls = gate_samples(shadow_path, gate)
    g3 = [{**c.moment(gate, s["t"], s["box"]), "stored_confidence": s["confidence"], "day": s["day"]}
          for s in false_people]
    out["3_gate_false_people"] = {"rows": g3, "sampled": len(g3), "B_person_rate": _rate(g3, "B_person"),
                                  "C_person_rate": _rate(g3, "C_person"), "pass": "C does not say person at 0.45+"}
    save(out)
    c.log(f"close-ups: group 3 (Gate zoomed-only people) {len(g3)}")
    g4 = [{**c.moment(gate, s["t"], s["box"]), "stored_confidence": s["confidence"], "day": s["day"]} for s in controls]
    out["4_gate_controls"] = {"rows": g4, "sampled": len(g4), "C_person_rate": _rate(g4, "C_person"),
                              "pass": "C still finds them"}
    timing = statistics.median(c.timings) if c.timings else None
    offsets = sorted(c.offsets)
    out["measurements"] = {
        "main_closeup_decode_and_detect_s_median": round(timing, 3) if timing is not None else None,
        "closeups_per_day_at_todays_zoom_rate": zoom_passes_per_day,
        "detector_and_decode_hours_per_day": round(timing * zoom_passes_per_day / 3600, 2) if timing else None,
        "stream_offset_heights_median": round(statistics.median(offsets), 3) if offsets else None,
        "stream_offset_heights_p90": round(offsets[int(0.9 * (len(offsets) - 1))], 3) if offsets else None,
        "margin_needed_note": "a crop margin of at least the p90 offset (in box heights) keeps a moving subject inside",
        "recorded_frame_gap_main_vs_sub_s_median": round(statistics.median(c.stream_gaps), 3) if c.stream_gaps else None,
        "live_extra_delay_s_estimated": OPEN_FRAGMENT_ESTIMATE_S,
        "live_delay_note": ("estimated, not measured: live would read the newest open main-stream fragment, "
                            "ready about 1.5 s + 0.25 s after capture (today's readiness rule); a recording "
                            "replay cannot measure live delay"),
    }
    save(out)
    c.log(f"close-ups: group 4 (Gate controls) {len(g4)}; measurements done")
    return out


def _strongest(rows: list[dict[str, Any]], key: str) -> str:
    best: dict[str, float] = {}
    for row in rows:
        for label, conf in (row.get(f"{key}_best") or {}).items():
            best[label] = max(best.get(label, 0.0), conf)
    return _say(best)


def render(result: dict[str, Any]) -> str:
    lines = ["Main-stream close-up (C) versus the zoomed pass (B)", ""]
    g1 = result.get("1_cat")
    if g1:
        lines.append(f"1 cat: {g1['moments']} moments; B said person on {g1['B_person']}; "
                     f"C also said person on {g1['C_person_where_B_person']} of those  (pass: {g1['pass']})")
    g2 = result.get("2_zoom_only_parts")
    if g2:
        lines.append("2 zoomed-pass-only parts (moments of 21 with person at 0.45+):")
        for p in g2["parts"]:
            lines.append(f"   {p['part']} {'(confirmed real) ' if p['confirmed_real'] else ''}"
                         + ("not on disk" if not p["on_disk"] else
                            f"B {p['B_person_moments']}  C {p['C_person_moments']}  C saw: {p['C_says']}"))
    for key in ("3_gate_false_people", "4_gate_controls"):
        g = result.get(key)
        if g:
            lines.append(f"{key[0]} {key[2:].replace('_', ' ')}: {g['sampled']} sampled; "
                         + (f"B person rate {g['B_person_rate']}; " if "B_person_rate" in g else "")
                         + f"C person rate {g['C_person_rate']}  (pass: {g['pass']})")
    m = result.get("measurements")
    if m:
        lines.append("measurements: " + json.dumps(m))
    return "\n".join(lines)
