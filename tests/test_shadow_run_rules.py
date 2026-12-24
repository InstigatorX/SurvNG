"""Shadow-run rules, written from the step 1 specification's wording."""

from __future__ import annotations

import itertools
import math
import random

import pytest

from survng.app.shadow_run.engine import ShadowEngine, replay
from survng.app.shadow_run.geometry import iou, merge_same_kind
from survng.app.shadow_run.model import LOOK_SHED, Detection, Look
from survng.app.shadow_run.settings import ShadowSettings
from survng.app.shadow_run.sounds import DoorbellFilter
from survng.app.shadow_run.spots import PROVISIONAL, STANDING, STAYING, SpotMemory

T0 = 1_800_000_000.0
CAR = (0.10, 0.50, 0.40, 0.80)
PERSON = (0.60, 0.30, 0.70, 0.70)


class Feed:
    """Drives one engine with looks on fresh capture sequences."""

    def __init__(self, engine: ShadowEngine | None = None, stream: str = "s1") -> None:
        self.engine = engine or ShadowEngine()
        self.seq = itertools.count(1)
        self.stream = stream

    def look(self, camera, t, *dets, seq=None, light="colour", motion=False, status="ok", late=False):
        detections = tuple(
            Detection(label=label, confidence=conf, box=box, zone=zone, reporting=True)
            for label, conf, box, zone in dets
        )
        return self.engine.look(Look(
            camera=camera, t=t, seq=next(self.seq) if seq is None else seq, stream=self.stream,
            light=light, detections=detections, motion=motion, status=status, late=late,
        ))

    def records(self, kind):
        return [r for r in self.engine.records if r["type"] == kind]

    def stretches(self, closed=None):
        latest = {}
        for r in self.records("stretch"):
            latest[r["id"]] = r
        values = list(latest.values())
        if closed is not None:
            values = [r for r in values if (r["closed_t"] is not None) == closed]
        return values

    def sounds(self):
        return self.records("sound")


def person(conf=0.8, box=PERSON, zone="Front door"):
    return ("person", conf, box, zone)


def car(conf=0.8, box=CAR, zone="Driveway"):
    return ("car", conf, box, zone)


def shifted(box, dx):
    return (box[0] + dx, box[1], box[2] + dx, box[3])


def walk(box, t, speed=0.1, span=0.3):
    """A subject pacing left and right: ``speed`` frame widths per second over ``span``."""
    phase = (t * speed) % (2 * span)
    return shifted(box, phase if phase <= span else 2 * span - phase)


def walker(t, conf=0.8, zone="Front door", box=PERSON):
    """A person walking about (activity), for tests about other rules."""
    return person(conf, walk(box, t), zone)


STEP = 0.12  # a step of 0.3 heights for PERSON (0.4 tall), 0.4 heights for CAR


# --------------------------------------------------------------- geometry
def test_same_kind_boxes_overlapping_at_iou_point_eight_merge_first():
    class Item:
        def __init__(self, kind, confidence, box):
            self.kind, self.confidence, self.box = kind, confidence, box

    a = Item("person", 0.6, (0.1, 0.1, 0.5, 0.5))
    b = Item("person", 0.9, (0.11, 0.1, 0.51, 0.5))
    c = Item("vehicle", 0.7, (0.11, 0.1, 0.51, 0.5))
    kept = merge_same_kind([a, b, c], 0.8)
    assert iou(a.box, b.box) >= 0.8
    assert b in kept and c in kept and a not in kept


def test_car_truck_and_bus_are_one_kind():
    s = ShadowSettings()
    assert {s.kind_of("car"), s.kind_of("truck"), s.kind_of("bus")} == {"vehicle"}
    assert s.kind_of("dog") == "animal"
    assert s.kind_of("chair") is None


# ------------------------------------------------------------------- open
def test_one_frame_opens_nothing():
    feed = Feed()
    feed.engine.trigger("door", T0)
    feed.look("door", T0, person(0.95))
    for offset in (0.5, 1.0, 3.0, 5.0, 8.0):
        feed.look("door", T0 + offset)
    feed.engine.tick(T0 + 20)
    assert feed.stretches() == []
    assert feed.sounds() == []


def test_two_strong_frames_must_be_at_least_point_four_seconds_apart():
    feed = Feed()
    feed.look("door", T0, person(0.8))
    feed.look("door", T0 + 0.2, person(0.8, box=shifted(PERSON, STEP)))
    assert feed.engine.stretch_open("door") is None
    feed.look("door", T0 + 0.6, person(0.8, box=shifted(PERSON, 2 * STEP)))
    assert feed.engine.stretch_open("door") is not None


def test_weak_boxes_need_three_of_five_looks():
    # A faint subject that moves (a new place each look): "3 of 5 weak" opens.
    # A faint box standing still at a never-strong place does not (see the
    # bush tests below).
    feed = Feed()
    feed.look("door", T0, person(0.3, box=(0.10, 0.3, 0.18, 0.7)))
    feed.look("door", T0 + 0.5, person(0.3, box=(0.30, 0.3, 0.38, 0.7)))
    assert feed.engine.stretch_open("door") is None
    feed.look("door", T0 + 1.0)
    feed.look("door", T0 + 3.0, person(0.3, box=(0.50, 0.3, 0.58, 0.7)))
    assert feed.engine.stretch_open("door") is not None


def test_weak_boxes_outside_five_consecutive_looks_do_not_open():
    feed = Feed()
    feed.look("door", T0, person(0.3))
    for i in range(1, 5):
        feed.look("door", T0 + i)
    feed.look("door", T0 + 5, person(0.3))
    feed.look("door", T0 + 6, person(0.3))
    assert feed.engine.stretch_open("door") is None


def test_box_outside_reporting_zone_does_not_count():
    feed = Feed()
    for i in range(4):
        feed.engine.look(Look(camera="door", t=T0 + i, seq=i + 1, detections=(
            Detection("person", 0.9, PERSON, zone=None, reporting=False),)))
    assert feed.engine.stretch_open("door") is None


def test_doorbell_press_opens_at_once_and_sounds():
    feed = Feed()
    feed.engine.doorbell("door", T0)
    stretch = feed.engine.stretch_open("door")
    assert stretch is not None and stretch.doorbell
    assert len(feed.sounds()) == 1


# --------------------------------------------------------- extend / close
def _open_person(feed, camera="door", t=T0):
    feed.look(camera, t, person())
    feed.look(camera, t + 0.5, person(box=shifted(PERSON, STEP)))
    assert feed.engine.stretch_open(camera) is not None


def test_weak_single_frame_after_subject_left_does_not_extend():
    feed = Feed()
    _open_person(feed)
    last_presence = T0 + 0.5
    t = last_presence
    for _ in range(7):  # 14 s of empty looks
        t += 2
        feed.look("door", t)
    t += 2
    feed.look("door", t, person(0.3))  # nothing else within 10 s
    stretch = feed.engine.stretch_open("door")
    assert stretch is not None and stretch.last_presence_t == last_presence
    while feed.engine.stretch_open("door") is not None and t < T0 + 120:
        t += 2
        feed.look("door", t)
    closed = feed.stretches(closed=True)[0]
    assert closed["end_reason"] == "quiet"
    assert closed["closed_t"] == pytest.approx(last_presence + 30, abs=2.1)


def test_frozen_or_repeated_frames_are_not_counted_as_quiet():
    feed = Feed()
    _open_person(feed)
    frozen = next(feed.seq) - 1  # the last sequence a look used
    for i in range(1, 61):
        feed.look("door", T0 + 0.5 + i, seq=frozen)
    for i in range(1, 30):
        feed.look("door", T0 + 61 + i, status=LOOK_SHED)
    stretch = feed.engine.stretch_open("door")
    assert stretch is not None and stretch.quiet_s == 0
    assert stretch.paused_looks >= 89
    assert feed.engine.counters["looks_repeat"] == 60
    t = T0 + 92
    while feed.engine.stretch_open("door") is not None:
        t += 2
        feed.look("door", t)
    assert t - (T0 + 92) == pytest.approx(30, abs=2.1)


def test_new_capture_run_restarts_the_sequence_baseline():
    engine = ShadowEngine()
    engine.look(Look(camera="door", t=T0, seq=500, stream="a"))
    assert engine.look(Look(camera="door", t=T0 + 1, seq=3, stream="a")) == "repeat"
    assert engine.look(Look(camera="door", t=T0 + 2, seq=3, stream="b")) == "counted"


def test_ten_minutes_closes_still_going_and_starts_a_follow_on_at_once():
    feed = Feed()
    t = T0
    while t < T0 + 650:
        feed.look("door", t, walker(t))
        t += 2
    closed = feed.stretches(closed=True)
    assert len(closed) == 1
    assert closed[0]["end_reason"] == "bound"
    assert closed[0]["kinds"]["person"]["end"] == "still going"
    follow = feed.engine.stretch_open("door")
    assert follow.follow_on and follow.opened_t == closed[0]["closed_t"]
    assert follow.incident_id == closed[0]["incident_id"]


def test_no_follow_on_when_nothing_was_seen_before_the_bound():
    feed = Feed()
    _open_person(feed)
    t = T0 + 0.5
    while t < T0 + 300:  # seen for five minutes
        feed.look("door", t, walker(t))
        t += 2
    while t < T0 + 590:  # then the feed stalls: every look fails
        feed.look("door", t, status="failed")
        t += 2
    feed.engine.tick(T0 + 601)
    closed = feed.stretches(closed=True)
    assert len(closed) == 1 and closed[0]["end_reason"] == "bound_unseen"
    assert closed[0]["kinds"]["person"]["end"] == "no longer seen in Front door"
    assert feed.engine.stretch_open("door") is None


def test_at_least_n_is_the_highest_count_reached_in_two_frames():
    feed = Feed()
    two = (person(box=PERSON), person(box=(0.1, 0.1, 0.2, 0.5)))
    three = two + (person(box=(0.3, 0.1, 0.4, 0.5)),)
    def step(boxes, n):  # everyone walks a step between looks
        return tuple(person(box=(b[2][0], b[2][1] + STEP * n, b[2][2], b[2][3] + STEP * n)) for b in boxes)
    feed.look("door", T0, *step(two, 0))
    feed.look("door", T0 + 1, *step(three, 1))  # three seen once only
    feed.look("door", T0 + 2, *step(two, 2))
    stretch = feed.engine.stretch_open("door")
    assert stretch.kinds["person"].at_least == 2


def test_start_fact_appeared_needs_an_earlier_empty_frame_two_seconds_before():
    feed = Feed()
    feed.engine.trigger("door", T0)
    feed.look("door", T0 - 2)  # ring frame, nobody
    feed.look("door", T0 - 1)
    feed.look("door", T0, person())
    feed.look("door", T0 + 0.5, person(box=shifted(PERSON, STEP)))
    assert feed.engine.stretch_open("door").kinds["person"].start_fact == "appeared in Front door"

    other = Feed()
    other.look("door", T0 - 2, person())
    other.look("door", T0 - 1, person(box=shifted(PERSON, STEP)))
    assert other.engine.stretch_open("door").kinds["person"].start_fact == "already in view"


# ---------------------------------------------------------------- spots
def test_spot_match_rules():
    s = ShadowSettings()
    memory = SpotMemory(s)
    matches, _ = memory.observe(t=T0, clock=0, light="colour", loose=False, detections=[("vehicle", CAR)])
    assert matches[0].spot_status == PROVISIONAL
    inside = (0.07, 0.50, 0.23, 0.80)  # 81% inside, area ratio 0.53, IoU ~0.37
    matches, _ = memory.observe(t=T0 + 1, clock=1, light="colour", loose=False, detections=[("vehicle", inside)])
    assert matches[0].spot_id == 1
    assert memory.spots[0].boxes["colour"] == CAR  # box moves only on an IoU 0.5 match
    matches, _ = memory.observe(t=T0 + 2, clock=2, light="infrared", loose=False, detections=[("vehicle", CAR)])
    assert matches[0].spot_id == 1 and "infrared" in memory.spots[0].boxes


def test_each_spot_explains_at_most_one_detection_per_frame():
    memory = SpotMemory(ShadowSettings())
    memory.observe(t=T0, clock=0, light="colour", loose=False, detections=[("vehicle", CAR)])
    matches, _ = memory.observe(t=T0 + 1, clock=1, light="colour", loose=False,
                                detections=[("vehicle", CAR), ("vehicle", shifted(CAR, 0.01))])
    assert [m.spot_id for m in matches].count(1) == 1


def test_provisional_never_evicts_standing_and_full_memory_leaves_a_subject():
    s = ShadowSettings(spots_max=2, spots_provisional_max=2)
    memory = SpotMemory(s)
    boxes = [(0.0, 0.0, 0.1, 0.1), (0.5, 0.5, 0.6, 0.6)]
    clock = 0.0
    for _ in range(160):
        memory.observe(t=T0 + clock, clock=clock, light="colour", loose=False,
                       detections=[("vehicle", b) for b in boxes])
        clock += 2
    assert {spot.status for spot in memory.spots} == {STANDING}
    matches, _ = memory.observe(t=T0 + clock, clock=clock, light="colour", loose=False,
                                detections=[("vehicle", (0.3, 0.3, 0.4, 0.4))])
    assert matches[0].spot_id is None and not matches[0].masked


def test_clocks_only_advance_with_looks():
    s = ShadowSettings()
    memory = SpotMemory(s)
    memory.observe(t=T0, clock=0, light="colour", loose=False, detections=[("vehicle", CAR)])
    memory.spots[0].status = STANDING
    # Ten hours of wall time pass with no looks: the looked clock barely moves.
    _, events = memory.observe(t=T0 + 36000, clock=4, light="colour", loose=False, detections=[])
    assert events == [] and memory.spots


def test_person_at_one_spot_for_thirty_minutes_becomes_staying():
    memory = SpotMemory(ShadowSettings())
    clock = 0.0
    while clock <= 1800:
        memory.observe(t=T0 + clock, clock=clock, light="colour", loose=False, detections=[("person", PERSON)])
        clock += 2
    assert memory.spots[0].status == STAYING


# ------------------------------------------------------------ field cases
def _car_arrives_and_parks(feed, camera="drive", t=T0, minutes=6.0):
    """A car drives in over 10 s and stops at CAR, then stays in view, still."""
    feed.engine.trigger(camera, t)
    feed.look(camera, t - 2)
    feed.look(camera, t - 1)
    end = t + minutes * 60
    for i in range(10):
        feed.look(camera, t, car(box=shifted(CAR, 0.05 * (9 - i))))
        t += 1
    while t < end:
        feed.look(camera, t, car())
        t += 2
    while feed.engine.stretch_open(camera) is not None:
        feed.look(camera, t, car())
        t += 2
    return t


def test_parked_car_closes_parked_and_does_not_re_raise_across_an_outage():
    feed = Feed()
    t = _car_arrives_and_parks(feed)
    closed = feed.stretches(closed=True)
    assert len(closed) == 1
    # Activity, not presence: the stretch ends about 30 s after the car
    # stopped (T0 + 9), while it is still in view. Its place becomes a
    # standing spot later, from the looks that keep seeing it.
    assert closed[0]["kinds"]["vehicle"]["end"] == "stopped in Driveway"
    assert closed[0]["kinds"]["vehicle"]["start"] == "appeared in Driveway"
    assert closed[0]["closed_t"] - (T0 + 9) == pytest.approx(30, abs=2.1)
    assert any(r["event"] == "promoted" for r in feed.records("spot"))
    assert len(feed.sounds()) == 1

    state = feed.engine.export_state()
    after = Feed(ShadowEngine(), stream="s2")
    after.engine.import_state(state)
    back = t + 6 * 3600  # a six-hour outage
    after.engine.gap("drive", t, back, "SurvNG restarting")
    after.engine.trigger("drive", back)
    for i in range(30):
        after.look("drive", back + i, car(), light="infrared")
    after.engine.tick(back + 200)
    assert after.stretches() == []
    assert after.sounds() == []


def test_one_to_four_minute_drop_off_is_one_stretch_no_longer_seen():
    feed = Feed()
    feed.engine.trigger("drive", T0)
    feed.look("drive", T0 - 2)
    feed.look("drive", T0 - 1)
    t = T0
    while t < T0 + 150:  # manoeuvring about the drive
        feed.look("drive", t, car(box=walk(CAR, t, speed=0.05)))
        t += 1 if t < T0 + 20 else 2
    while feed.engine.stretch_open("drive") is not None:
        feed.look("drive", t)
        t += 2
    closed = feed.stretches(closed=True)
    assert len(closed) == 1
    vehicle = closed[0]["kinds"]["vehicle"]
    assert vehicle["start"] == "appeared in Driveway"
    assert vehicle["end"] == "no longer seen in Driveway"


def test_car_leaving_and_returning_within_two_hours_is_an_honest_arrival():
    feed = Feed()
    t = _car_arrives_and_parks(feed)
    # The car pulls out: its box slides away from the spot, then is gone.
    feed.engine.trigger("drive", t)
    for dx in (0.15, 0.3, 0.45):
        feed.look("drive", t, car(box=shifted(CAR, dx)))
        t += 0.5
    while feed.engine.stretch_open("drive") is not None or t < T0 + 3000:
        feed.look("drive", t)
        t += 2
        if t > T0 + 4000:
            break
    departures = [r for r in feed.records("spot") if r["event"] == "departed"]
    assert len(departures) == 1
    assert "is no longer seen" in departures[0]["fact"]
    sounds_before = len(feed.sounds())
    # One hour later it comes back.
    back = t + 3600
    feed.engine.trigger("drive", back)
    feed.look("drive", back - 2)
    feed.look("drive", back - 1)
    feed.look("drive", back, car(box=shifted(CAR, 0.25)))
    feed.look("drive", back + 0.5, car(box=shifted(CAR, 0.12)))
    stretch = feed.engine.stretch_open("drive")
    assert stretch is not None
    assert stretch.kinds["vehicle"].start_fact == "appeared in Driveway"
    assert len(feed.sounds()) == sounds_before + 1


def test_garden_afternoon_follow_ons_and_one_would_be_sound():
    feed = Feed()
    positions = [(0.1 + 0.1 * i, 0.3, 0.18 + 0.1 * i, 0.7) for i in range(6)]
    t = T0
    end = T0 + 3.5 * 3600
    i = 0
    while t < end:
        feed.look("garden", t, person(box=positions[i % 6], zone="Back yard"))
        i += 1
        t += 2
    while feed.engine.stretch_open("garden") is not None:
        feed.look("garden", t)
        t += 2
    feed.engine.tick(t + 700)
    stretches = feed.stretches(closed=True)
    assert len(stretches) >= 7
    assert sum(1 for s in stretches if s["follow_on"]) == len(stretches) - 1
    assert len({s["incident_id"] for s in stretches}) == 1
    assert len(feed.sounds()) == 1
    described = [s for s in stretches if s["would_describe"]]
    assert len(described) == 2  # the first part, then again after 2 hours


def test_two_camera_delivery_joins_by_anchor():
    feed = Feed()
    feed.look("drive", T0, car())
    feed.look("drive", T0 + 0.5, car(box=shifted(CAR, STEP)))
    feed.look("door", T0 + 5, person())
    feed.look("door", T0 + 5.5, person(box=shifted(PERSON, STEP)))
    drive = feed.engine.stretch_open("drive")
    door = feed.engine.stretch_open("door")
    assert door.incident_id == drive.incident_id
    assert door.joined_by.startswith("drive")
    assert len(feed.sounds()) == 1  # the second cause waits out the 10 s spacing
    feed.engine.tick(T0 + 11)
    assert len(feed.sounds()) == 2
    assert feed.sounds()[1]["t"] == pytest.approx(T0 + 10.5)


def test_join_within_sixty_seconds_of_a_subject_ceasing_to_be_seen():
    feed = Feed()
    _open_person(feed, "front")
    t = T0 + 0.5
    for _ in range(25):  # front stops seeing its subject at T0+0.5
        t += 2
        feed.look("front", t)
    assert t - T0 > 30
    front = feed.stretches(closed=True)[0]
    assert front["camera"] == "front"
    feed.look("side", T0 + 45, person())
    feed.look("side", T0 + 45.5, person(box=shifted(PERSON, STEP)))
    side = feed.engine.stretch_open("side")
    assert side.incident_id == front["incident_id"]
    assert "ceased person" in side.joined_by


def test_unrelated_camera_during_long_open_stretch_does_not_join():
    feed = Feed()
    t = T0
    while t < T0 + 240:
        feed.look("garden", t, walker(t, zone="Back yard"))
        t += 2
    feed.look("door", t, person())
    feed.look("door", t + 0.5, person(box=shifted(PERSON, STEP)))
    garden = feed.engine.stretch_open("garden")
    door = feed.engine.stretch_open("door")
    assert door.incident_id != garden.incident_id


@pytest.mark.parametrize("rejoin_s, back_after", [(0.0, 2.0), (60.0, 60.0)])
def test_same_camera_never_joins_its_own_earlier_stretch(rejoin_s, back_after):
    # With the same-camera rejoin off (today's behaviour before it), or once
    # its window from the last presence look has passed.
    feed = Feed(ShadowEngine(ShadowSettings(same_camera_rejoin_s=rejoin_s)))
    _open_person(feed)
    t = T0 + 0.5
    while feed.engine.stretch_open("door") is not None:
        t += 2
        feed.look("door", t)
    first = feed.stretches(closed=True)[0]["incident_id"]
    feed.look("door", t + back_after, person())
    feed.look("door", t + back_after + 0.5, person(box=shifted(PERSON, STEP)))
    assert feed.engine.stretch_open("door").incident_id != first


def test_restart_mid_stretch_closes_interrupted_and_does_not_sound_again():
    feed = Feed()
    _open_person(feed)
    for i in range(1, 10):
        feed.look("door", T0 + 0.5 + i, walker(T0 + 0.5 + i))
    stop = T0 + 10
    state = feed.engine.export_state()
    feed.engine.interrupt_all(stop)
    closed = feed.stretches(closed=True)
    assert closed[0]["end_reason"] == "interrupted"
    assert len(feed.sounds()) == 1

    after = Feed(ShadowEngine(), stream="s2")
    after.engine.import_state(state)
    start = stop + 40
    after.engine.gap("door", stop, start, "SurvNG restarting")
    after.look("door", start, person())  # the start-up look
    after.look("door", start + 1, person(box=shifted(PERSON, STEP)))
    assert after.engine.stretch_open("door") is not None
    assert after.sounds() == []


# -------------------------------------------------------------- Movement
def test_movement_opens_when_window_ends_with_no_kind_and_motion_on_two_frames():
    feed = Feed()
    feed.engine.trigger("yard", T0)
    feed.look("yard", T0, motion=True)
    feed.look("yard", T0 + 0.5, motion=True)
    feed.look("yard", T0 + 1)
    feed.engine.tick(T0 + 13)
    stretch = feed.engine.stretch_open("yard")
    assert stretch is not None and stretch.movement
    feed.engine.tick(T0 + 8 + 61)
    closed = feed.stretches(closed=True)
    assert closed[0]["movement"] and closed[0]["end_reason"] == "movement_end"
    assert feed.sounds() == []


def test_movement_promotes_under_the_same_id_when_a_kind_qualifies():
    feed = Feed()
    feed.engine.trigger("yard", T0)
    feed.look("yard", T0, motion=True)
    feed.look("yard", T0 + 1, motion=True)
    feed.engine.tick(T0 + 13)
    movement_id = feed.engine.stretch_open("yard").id
    feed.look("yard", T0 + 14, person(zone="Yard"))
    feed.look("yard", T0 + 15, person(box=shifted(PERSON, STEP), zone="Yard"))
    stretch = feed.engine.stretch_open("yard")
    assert stretch.id == movement_id and not stretch.movement
    assert stretch.incident_id is not None
    assert len(feed.sounds()) == 1


def test_movement_rows_capped_per_camera_hour():
    feed = Feed(ShadowEngine(ShadowSettings(movement_rows_per_camera_hour=2)))
    t = T0 - (T0 % 3600) + 1
    for _ in range(4):
        feed.engine.trigger("yard", t)
        feed.look("yard", t, motion=True)
        feed.look("yard", t + 1, motion=True)
        feed.engine.tick(t + 70)
        t += 80
    assert len(feed.stretches()) == 2
    assert feed.engine.counters["movement_unrecorded"] == 2


def test_triggers_on_an_open_camera_are_absorbed():
    feed = Feed()
    _open_person(feed)
    feed.engine.trigger("door", T0 + 2)
    assert feed.engine.counters["triggers_absorbed"] == 1
    assert len(feed.stretches()) == 1


# ---------------------------------------------------------------- sounds
def test_doorbell_copies_cooldown_and_rate():
    bell = DoorbellFilter(ShadowSettings())
    assert bell.press(0) == "sound"
    assert bell.press(1) == "copy"
    assert bell.press(10) == "cooldown"
    verdicts = [bell.press(40 + 31 * i) for i in range(6)]
    assert verdicts[:4] == ["sound"] * 4
    assert "rate" in verdicts


def test_kind_absent_for_five_minutes_sounds_again():
    feed = Feed()
    _open_person(feed)
    t = T0 + 0.5
    while feed.engine.stretch_open("door") is not None:
        t += 2
        feed.look("door", t)
    feed.look("door", t + 60, person())
    feed.look("door", t + 61, person(box=shifted(PERSON, STEP)))
    assert len(feed.sounds()) == 1  # back within 5 minutes
    while feed.engine.stretch_open("door") is not None:
        t += 2
        feed.look("door", t + 61)
    feed.look("door", t + 500, person())
    feed.look("door", t + 501, person(box=shifted(PERSON, STEP)))
    assert len(feed.sounds()) == 2


# ------------------------------------------------- review regressions
def _parked(feed, camera="drive"):
    t = _car_arrives_and_parks(feed, camera)
    assert any(r["event"] == "promoted" for r in feed.records("spot"))
    return t


def test_a_passing_car_elsewhere_never_departs_a_parked_one():
    feed = Feed()
    t = _parked(feed)
    passing = (0.70, 0.10, 0.95, 0.30)  # far from the parked car's place
    feed.engine.trigger("drive", t)
    for i in range(40):  # the parked car is hidden (no box), a car passes elsewhere
        feed.look("drive", t, car(box=shifted(passing, -0.01 * (i % 5))))
        t += 2
    assert not [r for r in feed.records("spot") if r["event"] == "departed"]


def test_a_parked_car_whose_box_keeps_failing_the_match_is_not_departed():
    feed = Feed()
    t = _parked(feed)
    nudged = (0.10, 0.62, 0.40, 0.97)  # overlaps its place but under IoU 0.5
    for _ in range(40):
        feed.look("drive", t, car(box=nudged))
        t += 2
    assert not [r for r in feed.records("spot") if r["event"] == "departed"]


def _two_parked_side_by_side():
    a, b = (0.10, 0.60, 0.40, 0.95), (0.34, 0.60, 0.64, 0.95)  # IoU 0.11
    memory = SpotMemory(ShadowSettings())
    clock = 0.0
    for _ in range(160):
        memory.observe(t=T0 + clock, clock=clock, light="colour", loose=False,
                       detections=[("vehicle", a), ("vehicle", b)])
        clock += 2
    assert {spot.status for spot in memory.spots} == {STANDING}
    return memory, clock, a, b


def test_a_neighbour_parked_beside_it_is_no_evidence_either_way():
    # One really drives away while its neighbour stays: it departs.
    memory, clock, a, b = _two_parked_side_by_side()
    for dx in (0.15, 0.3, 0.45):
        memory.observe(t=T0 + clock, clock=clock, light="colour", loose=False,
                       detections=[("vehicle", (a[0] - dx, a[1], a[2] - dx, a[3])), ("vehicle", b)])
        clock += 1
    departed = []
    for _ in range(30):
        _, events = memory.observe(t=T0 + clock, clock=clock, light="colour", loose=False, detections=[("vehicle", b)])
        departed += [e for e in events if e.kind == "departed"]
        clock += 2
    assert len(departed) == 1 and departed[0].spot["boxes"]["colour"] == [round(v, 5) for v in a]
    # Nothing moves, one car is simply not seen for a while: nobody departs.
    memory, clock, a, b = _two_parked_side_by_side()
    memory.observe(t=T0 + clock, clock=clock, light="colour", loose=False, detections=[("vehicle", b)])
    clock += 2
    departed = []
    for _ in range(20):
        _, events = memory.observe(t=T0 + clock, clock=clock, light="colour", loose=False, detections=[])
        departed += [e for e in events if e.kind == "departed"]
        clock += 2
    assert departed == []


def test_a_vehicle_back_at_a_just_departed_place_is_counted():
    feed = Feed()
    t = _parked(feed)
    for dx in (0.15, 0.3, 0.45):  # it pulls out of its place...
        feed.look("drive", t, car(box=shifted(CAR, dx)))
        t += 1
    for _ in range(25):  # ...the place stays vacant...
        feed.look("drive", t)
        t += 2
    assert [r for r in feed.records("spot") if r["event"] == "departed"]
    feed.look("drive", t + 60, car())  # ...and a car is back there a minute later
    reappeared = [r for r in feed.records("spot") if r["event"] == "reappeared"]
    assert len(reappeared) == 1


def test_unrecorded_movement_is_kept_for_the_report():
    feed = Feed(ShadowEngine(ShadowSettings(movement_rows_per_camera_hour=1)))
    t = T0 - (T0 % 3600) + 1
    for _ in range(3):
        feed.engine.trigger("yard", t)
        feed.look("yard", t, motion=True)
        feed.look("yard", t + 1, motion=True)
        feed.engine.tick(t + 80)
        t += 90
    unrecorded = [r for r in feed.records("window") if r["outcome"] == "movement_unrecorded"]
    assert len(unrecorded) == 2 and unrecorded[0]["camera"] == "yard"

def test_spots_never_follow_a_slowly_moving_subject():
    feed = Feed()
    box = (0.10, 0.40, 0.20, 0.70)
    t = T0
    for i in range(420):  # a dog drifting 0.0006 per look crosses its own width
        drift = 0.0006 * i
        feed.look("yard", t, ("dog", 0.8, (box[0] + drift, box[1], box[2] + drift, box[3]), "Yard"))
        t += 1
    # This test is about spots. A drift this slow (a quarter of its height
    # takes about two minutes) is not activity, so no stretch is held open.
    assert all(spot.status != STAYING for spot in feed.engine.camera("yard").spots.spots)


def test_looks_hours_apart_never_pair_to_open():
    feed = Feed()
    feed.look("door", T0, person(0.5))
    feed.look("door", T0 + 6 * 3600, person(0.5))
    assert feed.engine.stretch_open("door") is None
    for i in range(3):
        feed.look("door", T0 + 7 * 3600 + i * 3600, person(0.3))
    assert feed.engine.stretch_open("door") is None


def test_time_under_shed_looks_is_neither_quiet_nor_looked():
    feed = Feed()
    _open_person(feed)
    t = T0 + 0.5
    for _ in range(20):  # shed at +3.5 s, then a counted empty look 0.5 s later
        feed.look("door", t + 3.5, status=LOOK_SHED)
        feed.look("door", t + 4.0)
        t += 4.0
    stretch = feed.engine.stretch_open("door")
    assert stretch is not None and stretch.quiet_s == pytest.approx(10.0)


def test_doorbell_copies_are_not_counted_as_presses():
    feed = Feed()
    feed.engine.doorbell("door", T0)
    feed.engine.doorbell("door", T0 + 1)
    feed.engine.doorbell("door", T0 + 40)
    assert feed.engine.stretch_open("door").presses == 2


def test_replay_from_records_reproduces_the_run():
    feed = Feed()
    feed.engine.trigger("door", T0)
    _open_person(feed)
    inputs = [r for r in feed.engine.records if r["type"] in ("look", "trigger")]
    again = replay(inputs)
    assert [r["id"] for r in again.records if r["type"] == "stretch"] == \
        [r["id"] for r in feed.engine.records if r["type"] == "stretch"]


# -------------------------------------------- strong keeps it going (live day 1)
BUSH = (0.02, 0.62, 0.10, 0.92)  # lower left: a bush and fence read as a faint person


def _gate_case(feed, t0=T0):
    """The owner's Gate camera, 19 Dec 12:23: a car at 97% on two looks, gone in
    seconds; then 'person 28%' / 'person 32%' on and off at the bush."""
    feed.engine.trigger("gate", t0)
    feed.look("gate", t0 - 2)
    feed.look("gate", t0 - 1)
    feed.look("gate", t0, car(0.97, zone="Drive"))
    feed.look("gate", t0 + 0.5, car(0.97, box=shifted(CAR, STEP), zone="Drive"))  # driving through
    t, i = t0 + 1.0, 0
    while feed.engine.stretch_open("gate") is not None and t < t0 + 1800:
        weak = ("person", 0.28 if i % 2 else 0.32, BUSH, "Drive")
        feed.look("gate", t, *((weak,) if i % 3 != 2 else ()))  # on and off
        i += 1
        t += 1.0 if t - t0 < 20 else 2.0
    return t


def test_weak_detections_at_one_place_do_not_keep_a_vehicle_incident_open():
    feed = Feed()
    _gate_case(feed)
    stretches = feed.stretches()
    assert len(stretches) == 1
    stretch = stretches[0]
    assert set(stretch["kinds"]) == {"vehicle"}  # the faint person never joined
    assert stretch["end_reason"] == "quiet"
    assert stretch["closed_t"] - (T0 + 0.5) == pytest.approx(30, abs=2.1)  # 30 s after the car was last seen
    assert len(feed.sounds()) == 1  # the car only; no "count rise (person)" sound
    assert feed.engine.counters["looks_weak_ignored"] > 10  # the cost, counted


def test_a_weak_only_kind_never_joins_an_open_stretch_or_sounds():
    feed = Feed()
    _open_person(feed)
    t = T0 + 0.5
    for i in range(20):
        t += 1
        feed.look("door", t, walker(t), ("dog", 0.3, walk((0.1, 0.6, 0.2, 0.8), t), "Front door"))
    stretch = feed.engine.stretch_open("door")
    assert set(stretch.kinds) == {"person"}
    assert len(feed.sounds()) == 1
    feed.look("door", t + 1, walker(t + 1), ("dog", 0.8, walk((0.1, 0.6, 0.2, 0.8), t + 1), "Front door"))
    assert set(feed.engine.stretch_open("door").kinds) == {"person", "animal"}  # strong: it joins


def test_weak_looks_extend_only_near_a_strong_look_of_the_same_kind():
    feed = Feed()
    _open_person(feed)  # strong at T0 and T0+0.5
    feed.look("door", T0 + 5, person(0.3))  # within 10 s of a strong look: present
    assert feed.engine.stretch_open("door").last_presence_t == T0 + 5
    feed.look("door", T0 + 12, person(0.3))  # weak again, 11.5 s after the last strong look
    feed.look("door", T0 + 14, person(0.3))  # two weak looks no longer make presence
    assert feed.engine.stretch_open("door").last_presence_t == T0 + 5


def test_at_the_bound_a_kind_gone_minutes_earlier_ends_with_its_own_fact():
    feed = Feed()
    feed.look("yard", T0, car(), person())
    feed.look("yard", T0 + 0.5, car(box=shifted(CAR, STEP)), person(box=shifted(PERSON, STEP)))
    t = T0 + 1
    while t < T0 + 605:  # the car is gone at once, the person stays (walking about)
        feed.look("yard", t, walker(t))
        t += 2
    closed = feed.stretches(closed=True)[0]
    assert closed["end_reason"] == "bound"
    assert closed["kinds"]["person"]["end"] == "still going"
    assert closed["kinds"]["vehicle"]["end"] == "no longer seen in Driveway"
    follow = feed.engine.stretch_open("yard")
    assert follow.follow_on and set(follow.kinds) == {"person"}


def test_a_faint_box_that_never_moves_becomes_scenery_after_two_minutes():
    memory = SpotMemory(ShadowSettings())
    clock = 0.0
    while clock <= 118:
        memory.observe(t=T0 + clock, clock=clock, light="colour", loose=False,
                       detections=[("person", BUSH)], confidences=[0.3])
        clock += 2
    assert memory.spots[0].status == PROVISIONAL
    matches, _ = memory.observe(t=T0 + 122, clock=122, light="colour", loose=False,
                                detections=[("person", BUSH)], confidences=[0.3])
    assert memory.spots[0].status == STAYING and memory.spots[0].max_confidence < 0.45
    # A subject that has been strong keeps the 30-minute rule.
    strong = SpotMemory(ShadowSettings())
    clock = 0.0
    while clock <= 300:
        strong.observe(t=T0 + clock, clock=clock, light="colour", loose=False,
                       detections=[("person", PERSON)], confidences=[0.9 if clock == 0 else 0.3])
        clock += 2
    assert strong.spots[0].status == PROVISIONAL


def test_the_bush_never_opens_an_incident_or_sounds_before_or_after_it_is_scenery():
    feed = Feed()
    t = _gate_case(feed)
    # Trigger windows go on looking at the bush; after about 2 minutes of looked
    # time it is scenery and opens nothing more.
    opened_before = len(feed.stretches())
    for window in range(12):
        t += 300
        feed.engine.trigger("gate", t)
        for offset, on in ((0, True), (0.5, True), (1, False), (3, True), (5, True), (8, True)):
            feed.look("gate", t + offset, *((("person", 0.3, BUSH, "Drive"),) if on else ()))
        watch, i = t + 9, 0
        while feed.engine.stretch_open("gate") is not None and watch < t + 200:  # watched like the runtime does
            feed.look("gate", watch, *((("person", 0.3, BUSH, "Drive"),) if i % 3 != 2 else ()))
            watch, i = watch + 2, i + 1
        feed.engine.tick(t + 250)
    # The bush never opens anything: not in the first windows (its place has
    # never had a strong detection) and not after it becomes scenery.
    assert len(feed.stretches()) == opened_before
    assert feed.engine.counters["weak_open_refused"] >= 1


# ------------------------------------------- weak opening at never-strong places
def _bush_windows(feed, t, windows=12):
    for _ in range(windows):
        t += 300
        feed.engine.trigger("gate", t)
        for offset, on in ((0, True), (0.5, True), (1, False), (3, True), (5, True), (8, True)):
            feed.look("gate", t + offset, *((("person", 0.28 if offset % 2 else 0.32, BUSH, "Drive"),) if on else ()))
        feed.engine.tick(t + 250)
    return t


def test_a_look_that_ignored_a_kind_as_not_moving_says_so():
    # The comparison page explains a missed pair from look rows.
    feed = Feed()
    for i in range(4):  # a confident box that never moves
        feed.look("gate", T0 + i, person(0.8, zone="Drive"))
    looks = feed.records("look")
    assert feed.stretches() == []
    assert [look["still"] for look in looks] == [False, True, True, True]
    assert looks[-1]["role"] == "window"


def test_the_look_that_refused_a_weak_opening_says_so():
    # The comparison page explains a missed pair from look rows; the refusal
    # must be on the look that made it, not only in a day counter.
    feed = Feed()
    _bush_windows(feed, T0, windows=1)
    looks = feed.records("look")
    refused = [look for look in looks if look["weak_refused"]]
    assert refused and all(look["camera"] == "gate" for look in refused)
    assert len(refused) < len(looks)


def test_a_look_records_which_boxes_were_at_a_staying_spot():
    feed = Feed()
    t = T0
    _bush_windows(feed, t, windows=12)  # the bush becomes scenery
    last = feed.records("look")[-1]
    if last["at_spot"]:
        assert len(last["spot_boxes"]) == last["at_spot"]
        assert all(len(box) == 4 for box in last["spot_boxes"])
    assert any(look["spot_boxes"] for look in feed.records("look"))


def test_a_faint_box_standing_still_opens_nothing_from_the_very_first_window():
    feed = Feed()
    t = _bush_windows(feed, T0, windows=1)
    # The place is decided on the second faint look of the first window: the
    # first look created the spot, every later look matches a never-strong place.
    assert feed.stretches() == [] and feed.engine.counters["weak_open_refused"] == 1
    _bush_windows(feed, t, windows=11)
    assert feed.stretches() == []
    assert feed.sounds() == []
    # Counted once per refused window (until the bush is scenery and nothing is
    # left to refuse), so the shadow week measures the cost.
    assert 2 <= feed.engine.counters["weak_open_refused"] <= 12


def test_a_place_that_gets_a_strong_detection_opens_normally_from_then_on():
    feed = Feed()
    t = _bush_windows(feed, T0, windows=1)
    assert feed.stretches() == []
    feed.look("gate", t + 300, ("person", 0.9, BUSH, "Drive"))  # seen clearly once at that place
    feed.engine.tick(t + 400)
    t += 600
    feed.engine.trigger("gate", t)
    # A faint person moving about at that place (up and down by a quarter of
    # its height, still matching the place).
    for offset, dy in ((0, 0.0), (0.5, 0.04), (1, 0.08), (3, 0.04)):
        feed.look("gate", t + offset, ("person", 0.3, (BUSH[0], BUSH[1] - dy, BUSH[2], BUSH[3] - dy), "Drive"))
    stretch = feed.engine.stretch_open("gate")
    assert stretch is not None and "person" in stretch.kinds


def test_a_faint_person_moving_across_the_frame_still_opens_on_three_of_five():
    feed = Feed()
    feed.engine.trigger("gate", T0)
    for i, offset in enumerate((0, 0.5, 1, 3, 5)):
        x = 0.1 + 0.15 * i  # a new place on every look
        feed.look("gate", T0 + offset, ("person", 0.3, (x, 0.3, x + 0.08, 0.75), "Drive"))
    assert feed.engine.stretch_open("gate") is not None
    assert feed.engine.counters["weak_open_refused"] == 0


# ------------------------------------- activity, not presence (live day 2)
# The owner's Gate camera, 20 Dec (the owner checked the pictures: nobody was
# there), and a real person on Downstairs the same morning. Boxes are
# normalised (x1, y1, x2, y2); movement is the centre shift in box heights.
TREETOP = (0.80, 0.01, 0.84, 0.05)  # 3% x 4% of the frame, at the top edge, in the trees


def _treetop(rng):
    """The treetop 'person': 0.28-0.73, seen on and off, jittering within 0.12
    of its height of one place, so any two boxes differ by at most 0.24
    heights, as observed (0.02-0.25 between looks)."""
    if rng.random() > 0.7:
        return ()
    h = TREETOP[3] - TREETOP[1]
    r, angle = 0.12 * h * rng.random() ** 0.5, rng.uniform(0, 2 * math.pi)
    dx, dy = r * math.cos(angle), r * math.sin(angle)
    box = (TREETOP[0] + dx, TREETOP[1] + dy, TREETOP[2] + dx, TREETOP[3] + dy)
    return (("person", rng.uniform(0.28, 0.73), box, "Drive"),)


def _at(hh, mm, ss=0.0):
    return T0 - (T0 % 86400) + hh * 3600 + mm * 60 + ss


def test_gate_0709_the_treetop_box_opens_nothing():
    rng = random.Random(709)
    feed = Feed()
    t = _at(7, 9, 14)
    feed.engine.trigger("gate", t)
    # 07:09:14-31: a box at 0.64-0.85 wobbling 0.02-0.05 heights per look.
    # Assumed back and forth (a detector wobble); its net drift is not in the
    # evidence.
    box, h, i = (0.58, 0.17, 0.68, 0.42), 0.25, 0
    while t <= _at(7, 9, 31):
        dy = (0.02 + 0.03 * rng.random()) * h * (1 if i % 2 else -1) / 2
        feed.look("gate", t, ("person", rng.uniform(0.64, 0.85), (box[0], box[1] + dy, box[2], box[3] + dy), "Drive"))
        t, i = t + 1.0, i + 1
    # 07:09:44 onwards the treetop box, under trigger windows every 30 s
    # (wind in the trees) and the looks they buy.
    t = _at(7, 9, 44)
    while t < _at(7, 16, 0):
        feed.engine.trigger("gate", t)
        for offset in (0, 0.5, 1, 3, 5, 8):
            feed.look("gate", t + offset, *_treetop(rng))
        feed.engine.tick(t + 20)
        t += 30
    assert feed.stretches() == []
    assert feed.sounds() == []
    assert feed.engine.counters["looks_still_ignored"] > 0  # the cost, counted


def _gate_0814(feed, rng):
    """The car leaves at 08:14:29; the treetop box is there throughout."""
    t = _at(8, 14, 10)
    feed.engine.trigger("gate", t)
    feed.look("gate", t - 2, *_treetop(rng))
    feed.look("gate", t - 1, *_treetop(rng))
    x = 0.0
    while t <= _at(8, 14, 29):  # driving out: 0.03 of the frame per second
        feed.look("gate", t, car(0.9, box=shifted(CAR, x), zone="Drive"), *_treetop(rng))
        t, x = t + 1.0, x + 0.03
    while feed.engine.stretch_open("gate") is not None and t < _at(8, 30):
        t += 2.0
        feed.look("gate", t, *_treetop(rng))
    return t


def test_gate_0814_the_treetop_box_neither_joins_nor_extends_the_car_stretch():
    feed = Feed()
    _gate_0814(feed, random.Random(814))
    stretches = feed.stretches()
    assert len(stretches) == 1
    stretch = stretches[0]
    assert set(stretch["kinds"]) == {"vehicle"}  # the treetop "person" never joined
    assert stretch["end_reason"] == "quiet"
    assert stretch["closed_t"] - _at(8, 14, 29) == pytest.approx(30, abs=2.1)
    assert len(feed.sounds()) == 1  # the car only
    assert feed.engine.counters["looks_still_ignored"] > 0


def test_a_walking_person_like_downstairs_0936_opens_on_two_strong_frames():
    # Boxes about 0.10 x 0.35 at 0.42-0.97, moving 0.06-0.45 heights per
    # 0.3-1 s, 1.23 heights over 2.2 s.
    feed = Feed()
    t0 = _at(9, 36, 46)
    path = ((0.0, 0.62, 0.32), (0.6, 0.97, 0.42), (1.3, 0.91, 0.50), (1.9, 0.88, 0.66), (2.2, 0.85, 0.73))
    for i, (offset, conf, x) in enumerate(path):
        feed.look("downstairs", t0 + offset, person(conf, box=(x, 0.40, x + 0.10, 0.75), zone="Lounge"))
        if i == 0:
            assert feed.engine.stretch_open("downstairs") is None
        if i == 1:  # 0.29 heights between two strong frames 0.6 s apart: open
            assert feed.engine.stretch_open("downstairs") is not None
    assert feed.engine.stretch_open("downstairs").opened_t == t0 + 0.6


def test_a_small_person_far_away_walking_across_the_gate_still_opens():
    # Assumed (no real-person boxes from Gate): 0.03 x 0.08 of the frame,
    # 0.50-0.60 confident, walking 0.2 heights per second across the drive.
    feed = Feed()
    t0 = _at(10, 0)
    h = 0.08

    def far(t, conf):
        x = 0.20 + 0.2 * h * (t - t0)
        return ("person", conf, (x, 0.55, x + 0.03, 0.55 + h), "Drive")

    feed.engine.trigger("gate", t0)
    for i, offset in enumerate((0, 0.5, 1, 3, 5, 8)):
        feed.look("gate", t0 + offset, far(t0 + offset, 0.5 + 0.02 * i))
    stretch = feed.engine.stretch_open("gate")
    assert stretch is not None and stretch.opened_t == t0 + 3  # 0.6 heights from the first look
    t = t0 + 8
    while t < t0 + 60:  # watched while it walks on
        t += 2
        feed.look("gate", t, far(t, 0.55))
    assert feed.engine.stretch_open("gate") is not None


def _walk_stand_walk(feed, stand_s):
    """Walks in for 10 s, stands still for stand_s, walks on for 10 s."""
    t = T0
    while t < T0 + 10:
        feed.look("door", t, person(box=walk(PERSON, t)))
        t += 1
    stop = t - 1
    still = walk(PERSON, stop)
    while t < stop + stand_s:
        feed.look("door", t, person(box=still))
        t += 2
    resume = t
    while t < resume + 10:
        feed.look("door", t, person(box=walk(PERSON, stop + (t - resume) + 0.01)))
        t += 1
    return stop, resume


def test_someone_who_stands_still_for_two_minutes_ends_the_stretch_and_starts_a_new_one():
    feed = Feed()
    stop, resume = _walk_stand_walk(feed, 120)
    first, second = sorted(feed.stretches(), key=lambda r: r["opened_t"])
    assert first["end_reason"] == "quiet"
    assert first["closed_t"] - stop == pytest.approx(30, abs=2.1)
    assert first["kinds"]["person"]["end"] == "stopped in Front door"  # still in view
    assert resume <= second["opened_t"] <= resume + 3  # a new stretch once they move again
    # They moved again 90 s after the close: outside the 60 s join window.
    assert second["incident_id"] != first["incident_id"]


def test_someone_who_moves_again_within_the_join_window_stays_one_incident():
    feed = Feed()
    stop, resume = _walk_stand_walk(feed, 50)
    first, second = sorted(feed.stretches(), key=lambda r: r["opened_t"])
    assert first["closed_t"] - stop == pytest.approx(30, abs=2.1)
    assert second["opened_t"] - first["closed_t"] < 60
    assert second["incident_id"] == first["incident_id"]
    assert second["joined_by"] == "door stopped person"


def test_the_doorbell_still_opens_with_nobody_moving():
    feed = Feed()
    feed.look("door", T0 - 1, person())  # someone standing at the door, still
    feed.engine.doorbell("door", T0)
    stretch = feed.engine.stretch_open("door")
    assert stretch is not None and stretch.doorbell
    assert len(feed.sounds()) == 1


def test_a_walking_person_beside_a_still_false_box_of_the_same_kind_still_moves():
    # Several boxes of one kind: each is matched to its nearest anchor,
    # nearest pairs first, so a still box never hides a moving one.
    feed = Feed()
    still = ("person", 0.7, TREETOP, "Drive")
    for i in range(4):
        feed.look("gate", T0 + i, still, person(box=shifted(PERSON, -0.15 * i), zone="Drive"))
    stretch = feed.engine.stretch_open("gate")
    assert stretch is not None and "person" in stretch.kinds
    assert feed.engine.camera("gate").last_moved["person"] >= T0 + 1


# ------------------------------- a clearly seen, large person (live day 3)
def test_downstairs_2213_a_clearly_seen_person_opens_without_moving_enough():
    # Downstairs, 21 Dec 22:13 (today's system: person, 55 s). Three looks,
    # then gone; they moved 0.24 heights, just under movement_min_heights.
    def run(settings=None):
        feed = Feed(ShadowEngine(settings))
        t0 = _at(22, 13, 51)
        feed.engine.trigger("downstairs", t0)
        feed.look("downstairs", t0 - 2)
        feed.look("downstairs", t0 - 1)
        for offset, conf, box in ((1.0, 0.96, (0.66, 0.34, 0.77, 0.73)), (1.5, 0.97, (0.66, 0.32, 0.77, 0.69)),
                                  (2.0, 0.95, (0.70, 0.31, 0.78, 0.58))):
            feed.look("downstairs", t0 + offset, person(conf, box=box, zone="Lounge"))
        t = t0 + 2.0
        while t < t0 + 60:
            t += 1 if t < t0 + 20 else 2
            feed.look("downstairs", t)
        return feed

    feed = run()
    stretches = feed.stretches()
    assert len(stretches) == 1 and set(stretches[0]["kinds"]) == {"person"}
    assert stretches[0]["open_rule"] == "two clear frames (person)"
    assert feed.engine.counters["clear_person_opened"] == 1
    # Without the clear-person rule the centre-shift rule alone opens nothing here.
    assert run(ShadowSettings(clear_person_confidence=1.01, movement_min_size_change=1.01)).stretches() == []
    # The size-change rule also sees it move, on the third look (0.39 -> 0.27 tall).
    late = run(ShadowSettings(clear_person_confidence=1.01)).stretches()
    assert len(late) == 1 and late[0]["opened_t"] == _at(22, 13, 51) + 2.0


def test_a_seated_person_seen_by_sweep_after_sweep_opens_at_most_once():
    # 0.95, a box 0.25 of the frame tall, barely moving, a sweep every 10 s
    # for 10 minutes (each sweep that sees them starts a look window).
    rng = random.Random(25)
    feed = Feed()
    seat = (0.40, 0.45, 0.50, 0.70)
    t = _at(20, 0)
    end = t + 600
    while t < end:
        if feed.engine.stretch_open("lounge") is None:
            feed.engine.trigger("lounge", t, "sweep")
        for offset in (0, 0.5, 1, 3, 5, 8):
            d = rng.uniform(-0.01, 0.01) * 0.25
            feed.look("lounge", t + offset, person(0.95, box=(seat[0] + d, seat[1] + d, seat[2] + d, seat[3] + d), zone="Lounge"))
        feed.engine.tick(t + 9.9)
        t += 10
    stretches = feed.stretches()
    assert len(stretches) == 1  # when they first appeared, not once per sweep
    assert feed.engine.counters["clear_person_opened"] == 1
    # Joining and extending still need movement: still, it ends 30 s later.
    assert stretches[0]["end_reason"] == "quiet"
    assert stretches[0]["closed_t"] - stretches[0]["opened_t"] == pytest.approx(30, abs=2.1)


@pytest.mark.parametrize("label, conf, box", [
    ("person", 0.73, (0.81, 0.01, 0.85, 0.06)),  # the camera clock overlay, 4-5% tall
    ("person", 0.85, (0.58, 0.17, 0.68, 0.42)),  # the dawn Gate box, 25% tall
    ("cat", 0.95, (0.00, 0.60, 0.03, 0.71)),     # the fence-post "cat": not a person
])
def test_the_owners_false_boxes_never_open_by_the_clear_person_rule(label, conf, box):
    feed = Feed()
    t = _at(6, 0)
    for _ in range(20):  # trigger windows, the box still and confident
        feed.engine.trigger("gate", t)
        for offset in (0, 0.5, 1, 3, 5, 8):
            feed.look("gate", t + offset, (label, conf, box, "Drive"))
        feed.engine.tick(t + 20)
        t += 30
    assert feed.stretches() == []
    assert feed.engine.counters["clear_person_opened"] == 0


# ------------------------------------ size change counts as movement (latency)
def _toward_camera(feed, t0, conf=0.95):
    """Walking straight toward the camera: height 0.25 -> 0.45 over 2 s, centre shifting under 0.1 heights a look."""
    feed.engine.trigger("downstairs", t0)
    for i in range(5):
        h = 0.25 + 0.05 * i
        cx, cy = 0.50 + 0.004 * i, 0.55
        box = (cx - h * 0.2, cy - h / 2, cx + h * 0.2, cy + h / 2)
        feed.look("downstairs", t0 + 0.5 * i, person(conf, box=box, zone="Lounge"), motion=True)


def test_someone_walking_toward_the_camera_opens_on_two_strong_frames_without_a_movement_row():
    feed = Feed(ShadowEngine(ShadowSettings(clear_person_confidence=1.01)))  # the size change alone
    _toward_camera(feed, T0)
    stretch = feed.engine.stretch_open("downstairs")
    assert stretch is not None and not stretch.movement and "person" in stretch.kinds
    assert stretch.opened_t == T0 + 1.5  # 0.40 tall against the 0.25 anchor: 37% larger
    assert not any(r["movement"] for r in feed.records("stretch"))
    # Without the size rule the centre barely moves: nothing opens in these 2 s.
    still = Feed(ShadowEngine(ShadowSettings(clear_person_confidence=1.01, movement_min_size_change=1.01)))
    _toward_camera(still, T0)
    assert still.engine.stretch_open("downstairs") is None


@pytest.mark.parametrize("label, conf, box, heights", [
    ("person", 0.73, (0.81, 0.01, 0.85, None), (0.036, 0.048)),  # the clock overlay: at most 25% apart
    ("person", 0.85, (0.58, 0.17, 0.68, None), (0.241, 0.254)),  # the dawn Gate box
    ("cat", 0.95, (0.00, 0.60, 0.03, 0.71), None),               # the fence-post "cat": identical boxes
])
def test_the_owners_false_boxes_never_move_by_size(label, conf, box, heights):
    rng = random.Random(2412)
    feed = Feed()
    t = _at(6, 0)
    for _ in range(30):
        feed.engine.trigger("gate", t)
        for offset in (0, 0.5, 1, 3, 5, 8):
            if heights:
                h = rng.uniform(*heights)
                b = (box[0], box[1], box[2], box[1] + h)
            else:
                b = box
            feed.look("gate", t + offset, (label, conf, b, "Drive"))
        feed.engine.tick(t + 20)
        t += 30
    assert feed.stretches() == []
    assert "person" not in feed.engine.camera("gate").last_moved and "animal" not in feed.engine.camera("gate").last_moved


# ------------------------------------------------- first sight, for display
def test_a_stretch_dates_from_the_earliest_ring_look_that_saw_the_kind():
    feed = Feed()
    feed.engine.trigger("door", T0)
    feed.engine.look(Look(camera="door", t=T0 - 2, seq=1, source="ring",
                          detections=(Detection("person", 0.8, PERSON, "Front door"),)))
    feed.engine.look(Look(camera="door", t=T0 - 1, seq=2, source="ring"))
    feed.engine.look(Look(camera="door", t=T0, seq=3, detections=(Detection("person", 0.8, PERSON, "Front door"),)))
    feed.engine.look(Look(camera="door", t=T0 + 0.5, seq=4,
                          detections=(Detection("person", 0.8, shifted(PERSON, STEP), "Front door"),)))
    stretch = feed.engine.stretch_open("door")
    assert stretch.opened_t == T0 + 0.5  # decided when it had moved
    record = feed.records("stretch")[-1]
    assert record["seen_t"] == T0 - 2 and record["opened_t"] == T0 + 0.5  # first seen on the ring look
    assert feed.records("stretch")[0]["id"] == record["id"]


def test_first_sight_changes_no_sound_and_no_grouping():
    feed = Feed()
    feed.engine.trigger("drive", T0)
    feed.engine.look(Look(camera="drive", t=T0 - 2, seq=1, source="ring", detections=(Detection("car", 0.9, CAR, "Driveway"),)))
    feed.engine.look(Look(camera="drive", t=T0, seq=2, detections=(Detection("car", 0.9, CAR, "Driveway"),)))
    feed.engine.look(Look(camera="drive", t=T0 + 0.5, seq=3,
                          detections=(Detection("car", 0.9, shifted(CAR, STEP), "Driveway"),)))
    drive = feed.engine.stretch_open("drive")
    assert drive.seen_t == T0 - 2 and drive.opened_t == T0 + 0.5
    assert feed.sounds()[0]["t"] == T0 + 0.5  # the would-be sound keeps the decision time
    # Another camera opening 30 s after the decision (32 s after first sight) still joins:
    # grouping keeps the decision time (join_after_open_s 30).
    feed.look("door", T0 + 30, person())
    feed.look("door", T0 + 30.5, person(box=shifted(PERSON, STEP)))
    door = feed.engine.stretch_open("door")
    assert door.incident_id == drive.incident_id and door.joined_by.startswith("drive opened")


# --------------------------------------------- same-camera rejoin (Downstairs 11:49)
def _around_the_room(feed, t, seen_s=20.0, out_s=35.0, back_s=10.0, camera="door"):
    """Seen walking, out of view (behind the counter) for out_s of empty looks, seen walking again."""
    end = t + seen_s
    while t < end:
        feed.look(camera, t, walker(t))
        t += 1
    last_seen = t - 1
    end = t + out_s
    while t < end:
        feed.look(camera, t)
        t += 2
    end = t + back_s
    while t < end:
        feed.look(camera, t, walker(t))
        t += 1
    return last_seen


def test_someone_out_of_view_for_half_a_minute_stays_one_incident():
    feed = Feed()
    last_seen = _around_the_room(feed, T0)
    parts = sorted(feed.stretches(), key=lambda r: r["opened_t"])
    assert len(parts) == 2 and parts[0]["end_reason"] == "quiet"  # the first part closed after 30 s without them
    assert parts[1]["incident_id"] == parts[0]["incident_id"]
    assert parts[1]["joined_by"] == "door rejoin" and parts[1]["opened_t"] - last_seen < 60
    assert len(feed.sounds()) == 1  # the 5-minute rule: no extra sound
    assert feed.engine.counters["same_camera_rejoins"] == 1


def test_a_return_after_ninety_seconds_is_a_new_incident():
    feed = Feed()
    _around_the_room(feed, T0, out_s=90.0)
    parts = sorted(feed.stretches(), key=lambda r: r["opened_t"])
    assert len(parts) == 2 and parts[1]["incident_id"] != parts[0]["incident_id"]
    assert feed.engine.counters["same_camera_rejoins"] == 0


@pytest.mark.parametrize("settings", [ShadowSettings(incident_join_age_s=40.0), ShadowSettings(incident_max_stretches=1)])
def test_the_incidents_take_window_and_part_cap_still_stop_a_rejoin(settings):
    feed = Feed(ShadowEngine(settings))
    _around_the_room(feed, T0)
    parts = sorted(feed.stretches(), key=lambda r: r["opened_t"])
    assert len(parts) == 2 and parts[1]["incident_id"] != parts[0]["incident_id"]


def test_an_incident_that_went_on_as_a_follow_on_is_not_rejoined():
    feed = Feed()
    t = T0
    while t < T0 + 610:  # past the 10-minute bound: a follow-on goes on
        feed.look("door", t, walker(t))
        t += 2
    _around_the_room(feed, t, seen_s=4.0)
    incidents = {r["incident_id"] for r in feed.stretches()}
    assert any(r["follow_on"] for r in feed.stretches())
    assert len(incidents) == 2 and feed.engine.counters["same_camera_rejoins"] == 0


def test_with_the_rejoin_off_the_stopped_exception_still_works():
    feed = Feed(ShadowEngine(ShadowSettings(same_camera_rejoin_s=0.0)))
    stop, resume = _walk_stand_walk(feed, 50)
    first, second = sorted(feed.stretches(), key=lambda r: r["opened_t"])
    assert second["incident_id"] == first["incident_id"] and second["joined_by"] == "door stopped person"
    off = Feed(ShadowEngine(ShadowSettings(same_camera_rejoin_s=0.0)))
    _around_the_room(off, T0)
    parts = sorted(off.stretches(), key=lambda r: r["opened_t"])
    assert parts[1]["incident_id"] != parts[0]["incident_id"]  # out of view briefly: two incidents, as before


def test_another_cameras_rejoin_anchor_never_pulls_a_camera_in():
    feed = Feed(ShadowEngine(ShadowSettings(same_camera_rejoin_s=120.0)))  # longer than join_after_ceased_s (60)
    _open_person(feed, "front")
    t = T0 + 0.5
    while feed.engine.stretch_open("front") is not None:
        t += 2
        feed.look("front", t)
    # The side camera opens 70 s after front's last presence: beyond join_after_ceased_s (60),
    # inside front's own rejoin window (120 s), which is front's alone.
    feed.engine.tick(T0 + 70)
    feed.look("side", T0 + 70.5, person())
    feed.look("side", T0 + 71, person(box=shifted(PERSON, STEP)))
    assert feed.engine.stretch_open("side").incident_id != feed.stretches(closed=True)[0]["incident_id"]


# ------------------------------------- a crop-pass sighting needs backing up
def _look(feed, camera, t, *dets, crop=False):
    """A look whose detections say which pass found them: (label, conf, box, zone, found_by)."""
    detections = tuple(Detection(label=label, confidence=conf, box=box, zone=zone, reporting=True, found_by=found_by)
                       for label, conf, box, zone, found_by in dets)
    return feed.engine.look(Look(camera=camera, t=t, seq=next(feed.seq), stream=feed.stream,
                                 detections=detections, crop=crop or any(d.found_by == "crop" for d in detections)))


@pytest.mark.parametrize("hopping", [False, True])
def test_a_person_only_the_zoomed_pass_sees_opens_nothing(hopping):
    # Gate, 21-22 Dec: clock digits, leaves, a post's shadow seen only by the crop pass.
    feed = Feed()
    t = T0
    for i in range(120):  # two minutes of looks
        box = shifted(PERSON, (i % 4) * 0.12) if hopping else PERSON
        _look(feed, "gate", t, ("person", 0.86, box, "Drive", "crop"))
        t += 1
    assert feed.stretches() == [] and feed.sounds() == []
    assert feed.engine.camera("gate").spots.spots == []  # no spot made or refreshed
    assert "person" not in feed.engine.camera("gate").anchors  # no movement anchor
    assert feed.engine.counters["crop_unbacked"] == 120
    looks = feed.records("look")
    assert looks[0]["detections"][0]["ignored"] == "crop_unbacked"  # still stored, marked
    assert looks[0]["detections"][0]["found_by"] == "crop"


def test_crop_sightings_within_ten_seconds_of_a_normal_one_count():
    feed = Feed()
    _open_person(feed)  # normal pass, strong, at T0 and T0 + 0.5
    t = T0 + 0.5
    for i in range(1, 6):  # crop-only, walking, up to 10 s after the last normal sighting
        _look(feed, "door", t + 2 * i, ("person", 0.8, walk(PERSON, t + 2 * i), "Front door", "crop"))
    stretch = feed.engine.stretch_open("door")
    assert stretch is not None and stretch.last_presence_t == t + 10  # held open by backed crop sightings
    assert feed.engine.counters["crop_unbacked"] == 0
    # From 11 s after the last normal sighting they no longer hold it.
    for i in range(6, 30):
        _look(feed, "door", t + 2 * i, ("person", 0.8, walk(PERSON, t + 2 * i), "Front door", "crop"))
    closed = feed.stretches(closed=True)
    assert closed and closed[0]["end_reason"] == "quiet"
    assert closed[0]["closed_t"] - (t + 10) == pytest.approx(30, abs=2.1)
    assert feed.engine.counters["crop_unbacked"] > 0


def test_a_weak_normal_sighting_does_not_back_up_a_crop_one():
    feed = Feed()
    for i in range(6):
        t = T0 + i
        _look(feed, "door", t, ("person", 0.40, shifted(PERSON, 0.12 * (i % 3)), "Front door", "full"),
              ("person", 0.9, shifted(PERSON, 0.3 + 0.12 * (i % 3)), "Front door", "crop"))
    assert feed.engine.counters["crop_unbacked"] == 6
    assert all(r["detections"][1].get("ignored") == "crop_unbacked" for r in feed.records("look"))


def test_a_car_followed_by_a_crop_only_person_is_a_vehicle_incident_with_one_sound():
    feed = Feed()
    _look(feed, "gate", T0, ("car", 0.95, CAR, "Drive", "full"))
    _look(feed, "gate", T0 + 0.5, ("car", 0.95, shifted(CAR, STEP), "Drive", "full"))
    for i in range(1, 30):  # the car gone; a crop-only "person" in the trees
        _look(feed, "gate", T0 + 0.5 + i, ("person", 0.9, shifted(PERSON, 0.12 * (i % 3)), "Drive", "crop"))
    stretches = feed.stretches()
    assert len(stretches) == 1 and set(stretches[0]["kinds"]) == {"vehicle"}
    assert len(feed.sounds()) == 1


def test_with_the_crop_backup_off_crop_sightings_count_as_before():
    feed = Feed(ShadowEngine(ShadowSettings(crop_backup_s=0)))
    for i in range(4):
        _look(feed, "gate", T0 + i, ("person", 0.86, shifted(PERSON, 0.12 * i), "Drive", "crop"))
    assert feed.engine.stretch_open("gate") is not None and feed.engine.counters["crop_unbacked"] == 0


def test_an_old_stored_look_without_the_pass_replays_as_crop_pass():
    old = {"type": "look", "camera": "gate", "t": T0, "seq": 1, "crop": True,
           "detections": [{"label": "person", "confidence": 0.9, "box": list(PERSON), "zone": "Drive"},
                          {"label": "car", "confidence": 0.9, "box": list(CAR), "zone": "Drive"}]}
    assert {d.found_by for d in Look.from_record(old).detections} == {"crop"}
    assert {d.found_by for d in Look.from_record({**old, "crop": False}).detections} == {"full"}
    new = {**old, "detections": [{**old["detections"][0], "found_by": "full"}, {**old["detections"][1], "found_by": "crop"}]}
    assert [d.found_by for d in Look.from_record(new).detections] == ["full", "crop"]
    engine = replay([{**old, "seq": i + 1, "t": T0 + i} for i in range(6)])
    assert engine.counters["crop_unbacked"] == 12 and not [r for r in engine.records if r["type"] == "stretch"]


# ------------------------------------------------ a looser size limit for opening
# Gate, 23 Dec 15:28: a car leaving through the gate, seen twice on the normal
# pass. Its box shrank from 0.19 to 0.09 high as it went, more than 2x, so the
# strict size limit took the two boxes for different subjects and nothing moved.
GATE_CAR = [(T0 + 1, 0.98, (0.50, 0.51, 0.74, 0.70)), (T0 + 3, 0.96, (0.78, 0.56, 0.89, 0.65))]


def _gate_car(feed, start=T0, quiet_until=None):
    feed.engine.trigger("gate", start)
    t = start + 1
    for at, conf, box in GATE_CAR:
        while t < at:
            feed.look("gate", t)
            t += 1
        feed.look("gate", at - T0 + start, ("car", conf, box, "Drive"))
        t = at - T0 + start + 1
    while t < (quiet_until or start + 60):
        feed.look("gate", t)
        t += 1


def test_a_car_shrinking_as_it_leaves_opens_one_vehicle_stretch():
    feed = Feed()
    _gate_car(feed)
    stretches = feed.stretches()
    assert len(stretches) == 1 and set(stretches[0]["kinds"]) == {"vehicle"}
    assert len(feed.sounds()) == 1


def test_the_opening_size_limit_at_the_strict_value_restores_todays_behaviour():
    feed = Feed(ShadowEngine(ShadowSettings(movement_open_size_ratio_max=2.0)))
    _gate_car(feed)
    assert feed.stretches() == [] and feed.sounds() == []


def test_the_looser_limit_does_not_extend_an_open_stretch():
    # An already open vehicle stretch, then the same two size-jumping boxes:
    # joining and extending keep the strict limit, so the part ends exactly
    # as it does today.
    def run(ratio):
        feed = Feed(ShadowEngine(ShadowSettings(movement_open_size_ratio_max=ratio)))
        feed.engine.trigger("gate", T0 - 10)
        for i in range(4):  # a car driving in, opening the part
            feed.look("gate", T0 - 9 + i, ("car", 0.95, shifted(CAR, STEP * i), "Drive"))
        _gate_car(feed, start=T0, quiet_until=T0 + 90)
        return [(r["opened_t"], r["closed_t"], r["end_reason"]) for r in feed.stretches(closed=True)]

    assert run(3.0) == run(2.0) and run(3.0)
