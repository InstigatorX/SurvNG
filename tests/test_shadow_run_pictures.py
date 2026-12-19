"""The shadow picture rule, written from its wording."""

from __future__ import annotations

import itertools

from survng.app.shadow_run.engine import ShadowEngine
from survng.app.shadow_run.model import Detection, Look
from survng.app.shadow_run.settings import ShadowSettings
from survng.app.shadow_run.store import ShadowStore

T0 = 1_800_000_000.0
CAR = (0.10, 0.50, 0.40, 0.80)
PERSON = (0.45, 0.30, 0.52, 0.75)


class Feed:
    def __init__(self, settings=None):
        self.engine = ShadowEngine(settings)
        self.seq = itertools.count(1)

    def look(self, camera, t, *dets, motion=False):
        detections = tuple(Detection(label, conf, box, zone) for label, conf, box, zone in dets)
        seq = next(self.seq)
        return self.engine.look(Look(camera=camera, t=t, seq=seq, detections=detections, motion=motion,
                                     width=1280, height=720, payload=f"frame-{seq}"))

    def pictures(self, stretch_id=None):
        rows = [r for r in self.engine.records if r["type"] == "picture"]
        return [r for r in rows if stretch_id is None or r["stretch_id"] == stretch_id]

    def final(self, stretch_id=None):
        """Pictures as the store would hold them: replaced keys keep the newest."""
        kept = {}
        for r in self.pictures(stretch_id):
            kept[(r["stretch_id"], r["key"])] = r
        return kept


def car(conf=0.8):
    return ("car", conf, CAR, "Driveway")


def person(conf=0.8, box=PERSON):
    return ("person", conf, box, "Driveway")


def test_first_before_and_after_are_the_frames_the_looks_judged():
    feed = Feed()
    feed.engine.trigger("drive", T0)
    feed.look("drive", T0 - 2)
    feed.look("drive", T0 - 1)
    feed.look("drive", T0, person())
    feed.look("drive", T0 + 0.5, person())
    t = T0 + 1
    while feed.engine.stretch_open("drive") is not None:
        feed.look("drive", t)
        t += 2
    kept = feed.final()
    slots = {key[1]: r for key, r in kept.items()}
    assert slots["before"]["payload"] == "frame-1"  # newest look at least 2 s before, nobody in it
    assert slots["first"]["payload"] == "frame-4"  # the confirming look
    assert slots["last"]["payload"] in {"frame-3", "frame-4"}
    assert slots["after"]["seq"] == max(r["seq"] for r in feed.engine.records if r["type"] == "look")
    assert len(kept) <= 7
    first = slots["first"]
    assert first["width"] == 1280 and first["detections"][0]["kind"] == "person"
    assert first["detections"][0]["in_zone"] is True and first["detections"][0]["at_spot"] is False


def test_car_then_person_stepping_out_the_person_ranks_first():
    feed = Feed()
    t = T0
    while t < T0 + 4:
        feed.look("drive", t, car(0.95))
        t += 1
    while t < T0 + 12:  # the driver steps out; the car is still there and scores higher
        feed.look("drive", t, car(0.95), person(0.5))
        t += 1
    stretch = feed.engine.stretch_open("drive")
    middles = [r for r in feed.pictures(stretch.id) if r["slot"] == "middle"]
    later = [r for r in middles if r["t"] >= T0 + 4]
    assert later, "a picture must be chosen once the person is there"
    # The car scores higher (bigger, more confident); the person still wins.
    assert all(any(d["kind"] == "person" for d in r["detections"]) for r in later)


def test_count_rise_with_no_free_slot_overwrites_a_time_window_pick():
    feed = Feed()
    t = T0
    one = (person(box=PERSON),)
    two = one + (person(box=(0.1, 0.2, 0.18, 0.7)),)
    three = two + (person(box=(0.7, 0.2, 0.78, 0.7)),)
    while t <= T0 + 250:
        feed.look("yard", t, *one)
        t += 2
    stretch = feed.engine.stretch_open("yard")
    middles = [r for r in feed.pictures(stretch.id) if r["slot"] == "middle"]
    assert [r["reason"] for r in middles] == ["sound", "10 s", "60 s"]  # the 240 s window found no slot
    feed.look("yard", t, *two)  # count rise: reserves the best frame of the next 3 s
    feed.look("yard", t + 1, *three)  # another rise
    feed.look("yard", t + 2, *three)
    feed.look("yard", t + 5, *three)
    feed.engine.tick(t + 8)
    replaced = [r for r in feed.pictures(stretch.id) if r["slot"] == "middle" and r["replace"]]
    assert replaced and replaced[0]["key"] == "middle-3" and replaced[0]["reason"].startswith("count rise")
    assert len(feed.final(stretch.id)) <= 7


def test_stretch_ending_at_the_ten_minute_bound():
    feed = Feed()
    t = T0
    while t < T0 + 605:
        feed.look("yard", t, person())
        t += 2
    kept = feed.final()
    first_stretch = next(r["stretch_id"] for r in feed.pictures())
    slots = sorted(key[1] for key in kept if key[0] == first_stretch)
    assert slots == ["after", "first", "last", "middle-1", "middle-2", "middle-3"]
    follow = feed.engine.stretch_open("yard")
    assert follow.follow_on
    assert any(r["slot"] == "first" for r in feed.pictures(follow.id))  # its first look


def test_every_picture_keeps_its_frame_even_after_memory_moves_on():
    feed = Feed()
    t = T0
    while t < T0 + 120:  # far more looks than the frame memory holds
        feed.look("yard", t, person())
        t += 1
    while feed.engine.stretch_open("yard") is not None:
        feed.look("yard", t)
        t += 2
    pictures = feed.pictures()
    assert pictures and all(r["payload"] == f"frame-{r['seq']}" for r in pictures)


def test_movement_stretch_keeps_three():
    feed = Feed()
    feed.engine.trigger("yard", T0)
    feed.look("yard", T0, motion=True)
    feed.look("yard", T0 + 1, motion=True)
    feed.engine.tick(T0 + 13)
    t = T0 + 13
    while t < T0 + 75:
        feed.look("yard", t, motion=True)
        t += 2
    feed.engine.tick(T0 + 80)
    stretch_id = next(r["id"] for r in feed.engine.records if r["type"] == "stretch")
    kept = feed.final(stretch_id)
    assert sorted(key[1] for key in kept) == ["after", "first", "middle-1"]


def test_doorbell_first_is_the_look_at_press_time():
    feed = Feed()
    feed.engine.doorbell("door", T0)
    feed.look("door", T0 + 0.3)
    first = [r for r in feed.pictures() if r["slot"] == "first"]
    assert first and first[0]["reason"] == "doorbell" and first[0]["detections"] == []


def test_pictures_can_be_turned_off():
    feed = Feed(ShadowSettings(pictures_enabled=False))
    feed.look("door", T0, person())
    feed.look("door", T0 + 1, person())
    assert feed.pictures() == []


def test_restart_mid_stretch_keeps_pictures_already_written(tmp_path):
    store = ShadowStore(tmp_path)
    feed = Feed()
    feed.engine.trigger("door", T0)
    feed.look("door", T0 - 2)
    feed.look("door", T0, person())
    feed.look("door", T0 + 1, person())
    records = feed.engine.drain()
    for record in records:
        if record["type"] == "picture":
            path = tmp_path / f"{record['key']}.jpg"
            path.write_bytes(b"jpg")
            record["path"] = str(path)
            record["bytes"] = 3
    store.write(records)
    before = store.rows("select slot from shadow_pictures order by id")
    assert [r["slot"] for r in before] == ["before", "first", "last"]
    store.interrupt_open(T0 + 5)
    after = store.rows("select slot from shadow_pictures order by id")
    assert after == before
