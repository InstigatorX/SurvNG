"""A fixture day for the shadow run comparison page.

``inputs(day)`` returns replayable shadow inputs (triggers, looks, gaps) for:

- 10:42 a two-camera delivery (Driveway vehicle, then Front door person)
- 13:00-14:00 a garden afternoon (Back yard person, moving about)
- 17:55 a car that comes home and parks while the driver walks around it for
  about five minutes (Driveway), then a quiet trigger later sees it parked
- 02:14 a single-frame false detection (Side gate)
- 03:10-03:14 a could-not-look gap (Garage)
- 04:05 movement with nothing recognised (Side gate)

``today(day)`` returns matching rows for a stand-in main database, shaped as
today's system stores incidents, with deliberate differences (a split garden
afternoon, an incident only today's system has).

Run it to write both::

    python tests/fixtures/shadow_run_day.py 2026-12-18 out/
"""

from __future__ import annotations

import itertools
import json
import sqlite3
import sys
from datetime import date, datetime
from pathlib import Path

CAR = [0.10, 0.50, 0.40, 0.85]


def _slide(box, dx):
    return [box[0] + dx, box[1], box[2] + dx, box[3]]


def _pace(box, t, speed=0.1, span=0.3):
    """Walking or manoeuvring about (the shadow run counts activity, not presence)."""
    phase = (t * speed) % (2 * span)
    return _slide(box, phase if phase <= span else 2 * span - phase)
PERSON = [0.55, 0.25, 0.63, 0.80]


def _at(day: date, hh: int, mm: int, ss: float = 0.0) -> float:
    return datetime(day.year, day.month, day.day, hh, mm).timestamp() + ss


class _Builder:
    def __init__(self) -> None:
        self.records: list[dict] = []
        self.seq = {camera: itertools.count(1) for camera in ("driveway", "front_door", "back_yard", "side_gate", "garage")}

    def trigger(self, camera, t):
        self.records.append({"type": "trigger", "camera": camera, "t": t, "source": "onvif:motion"})

    def look(self, camera, t, *dets, source="live", light="colour", motion=False):
        self.records.append({
            "type": "look", "camera": camera, "t": round(t, 3), "seq": next(self.seq[camera]), "stream": "fixture",
            "status": "ok", "source": source, "width": 640 if source == "ring" else 1280,
            "height": 360 if source == "ring" else 720, "light": light, "motion": motion, "late": False, "crop": False,
            "detections": [
                {"label": label, "confidence": conf, "box": box, "zone": zone, "reporting": True, "zone_checked": True}
                for label, conf, box, zone in dets
            ],
        })

    def window(self, camera, t0, *dets, light="colour", motion=False):
        self.trigger(camera, t0)
        self.look(camera, t0 - 2, source="ring", light=light)
        self.look(camera, t0 - 1, source="ring", light=light)
        for offset in (0.0, 0.5, 1.0):
            self.look(camera, t0 + offset, *dets, light=light, motion=motion)

    def watch(self, camera, start, end, dets_at, step=2.0, light="colour"):
        t = start
        while t < end:
            self.look(camera, t, *dets_at(t), light=light)
            t += step
        return t


def inputs(day: date) -> list[dict]:
    b = _Builder()
    # 02:14 one false person frame on the side gate, at night.
    t0 = _at(day, 2, 14)
    b.trigger("side_gate", t0)
    b.look("side_gate", t0 - 2, source="ring", light="infrared")
    b.look("side_gate", t0, ("person", 0.62, PERSON, "Gate"), light="infrared")
    for offset in (0.5, 1, 3, 5, 8):
        b.look("side_gate", t0 + offset, light="infrared")
    b.records.append({"type": "tick", "t": t0 + 30})

    # 03:10-03:14 the garage feed stalls.
    b.records.append({"type": "gap", "camera": "garage", "t": _at(day, 3, 10), "end": _at(day, 3, 14),
                      "reason": "camera feed stalled"})

    # 04:05 movement, nothing recognised.
    t0 = _at(day, 4, 5)
    b.trigger("side_gate", t0)
    for offset in (0.0, 0.5, 1.0, 3.0, 5.0, 8.0):
        b.look("side_gate", t0 + offset, light="infrared", motion=True)
    b.records.append({"type": "tick", "t": t0 + 14})
    b.watch("side_gate", t0 + 14, t0 + 75, lambda t: (), light="infrared")
    b.records.append({"type": "tick", "t": t0 + 90})

    # 10:42 delivery: a van on the driveway, the driver at the front door.
    t0 = _at(day, 10, 42)
    van_box = [0.30, 0.40, 0.75, 0.90]
    van = ("truck", 0.88, van_box, "Driveway")
    b.window("driveway", t0, van)
    b.trigger("front_door", t0 + 20)
    b.look("front_door", t0 + 18, source="ring")
    def door_person(t):  # the driver walks up, waits about, leaves
        return ("person", 0.86, _pace(PERSON, t, speed=0.05, span=0.2), "Porch")
    looks = sorted(
        [("driveway", t) for t in [t0 + 2 + 2 * i for i in range(80)]]
        + [("front_door", t) for t in [t0 + 20 + 2 * i for i in range(50)]],
        key=lambda item: item[1],
    )
    for camera, t in looks:
        if camera == "driveway":  # the van manoeuvres on the drive, then leaves
            dets = (("truck", 0.88, _pace(van_box, t, speed=0.05, span=0.2), "Driveway"),) if t < t0 + 110 else ()
            b.look(camera, t, *dets)
        else:
            dets = (door_person(t),) if t < t0 + 70 else ()
            b.look(camera, t, *dets)
    b.records.append({"type": "tick", "t": t0 + 200})

    # 13:00-14:00 the garden: a person moving about.
    t0 = _at(day, 13, 0)
    spots = [[0.1 + 0.12 * i, 0.3, 0.18 + 0.12 * i, 0.75] for i in range(6)]
    b.window("back_yard", t0, ("person", 0.8, spots[0], "Lawn"))
    end = b.watch("back_yard", t0 + 2, t0 + 3600,
                  lambda t: (("person", 0.8, spots[int(t) // 7 % 6], "Lawn"),))
    b.watch("back_yard", end, end + 40, lambda t: ())
    b.records.append({"type": "tick", "t": end + 60})

    # 17:55 the car comes home and parks; a later trigger sees it standing.
    t0 = _at(day, 17, 55)
    car = ("car", 0.9, CAR, "Driveway")
    b.trigger("driveway", t0)
    b.look("driveway", t0 - 2, source="ring")
    b.look("driveway", t0 - 1, source="ring")
    for i, offset in enumerate((0.0, 0.5, 1.0, 1.5, 2.0)):  # pulling in
        b.look("driveway", t0 + offset, ("car", 0.9, _slide(CAR, 0.05 * (4 - i)), "Driveway"))
    end = b.watch("driveway", t0 + 3, t0 + 300,
                  lambda t: (car,) + ((("person", 0.7, _pace(PERSON, t, speed=0.05, span=0.25), "Driveway"),)
                                      if t0 + 20 < t < t0 + 290 else ()))
    end = b.watch("driveway", end, end + 60, lambda t: (car,))
    b.records.append({"type": "tick", "t": end + 30})
    t1 = _at(day, 22, 30)
    b.window("driveway", t1, car, light="infrared")
    for offset in (3, 5, 8):
        b.look("driveway", t1 + offset, car, light="infrared")
    b.records.append({"type": "tick", "t": t1 + 30})
    return b.records


def today(day: date) -> list[tuple[str, str, float, float]]:
    """(incident_id, camera, start, end) rows for the stand-in main database."""
    return [
        ("incident-fixture-delivery", "driveway", _at(day, 10, 42, 3), _at(day, 10, 44, 0)),
        ("incident-fixture-delivery", "front_door", _at(day, 10, 42, 24), _at(day, 10, 43, 20)),
        ("incident-fixture-garden-1", "back_yard", _at(day, 13, 0, 5), _at(day, 13, 20)),
        ("incident-fixture-garden-2", "back_yard", _at(day, 13, 25), _at(day, 13, 50)),
        ("incident-fixture-car", "driveway", _at(day, 17, 55, 5), _at(day, 17, 56, 30)),
        ("incident-fixture-morning", "front_door", _at(day, 8, 10), _at(day, 8, 11)),
    ]


def write_main_db(path: Path, rows: list[tuple[str, str, float, float]]) -> None:
    with sqlite3.connect(path) as conn:
        conn.executescript(
            "create table if not exists scene_incidents (id text primary key, revision integer, start_epoch real, "
            "end_epoch real, state text, historical integer);"
            "create table if not exists scene_episodes (id text primary key, incident_id text, camera_id text, "
            "start_epoch real, end_epoch real, last_activity_epoch real, coverage_json text, boundary_locked integer);"
        )
        incidents: dict[str, list[float]] = {}
        for index, (incident, camera, start, end) in enumerate(rows):
            span = incidents.setdefault(incident, [start, end])
            span[0], span[1] = min(span[0], start), max(span[1], end)
            conn.execute("insert or replace into scene_episodes values (?,?,?,?,?,?,?,?)",
                         (f"episode-{index}", incident, camera, start, end, end, "{}", 0))
        for incident, (start, end) in incidents.items():
            conn.execute("insert or replace into scene_incidents values (?,?,?,?,?,?)", (incident, 0, start, end, "closed", 0))
    conn.close()


def main(argv: list[str]) -> int:
    day = date.fromisoformat(argv[1])
    out = Path(argv[2])
    out.mkdir(parents=True, exist_ok=True)
    with (out / "inputs.jsonl").open("w") as handle:
        for record in inputs(day):
            handle.write(json.dumps(record) + "\n")
    write_main_db(out / "events.db", today(day))
    print(out / "inputs.jsonl", out / "events.db")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
