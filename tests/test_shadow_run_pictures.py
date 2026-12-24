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


def shifted(box, dx):
    return (box[0] + dx, box[1], box[2] + dx, box[3])


def walk(box, t, speed=0.1, span=0.3):
    """Pacing left and right (activity, not presence): the stretch stays open."""
    phase = (t * speed) % (2 * span)
    return shifted(box, phase if phase <= span else 2 * span - phase)


STEP = 0.12  # 0.27 heights for PERSON, 0.4 for CAR


def test_first_before_and_after_are_the_frames_the_looks_judged():
    feed = Feed()
    feed.engine.trigger("drive", T0)
    feed.look("drive", T0 - 2)
    feed.look("drive", T0 - 1)
    feed.look("drive", T0, person())
    feed.look("drive", T0 + 0.5, person(box=shifted(PERSON, STEP)))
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
    while t < T0 + 4:  # the car pulls in
        feed.look("drive", t, ("car", 0.95, shifted(CAR, 0.06 * (4 - (t - T0))), "Driveway"))
        t += 1
    while t < T0 + 14:  # the driver steps out; the car is still there and scores higher
        feed.look("drive", t, car(0.95), person(0.5, box=walk(PERSON, t)))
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
    def one(t):  # everyone walks about
        return (person(box=walk(PERSON, t)),)

    def two(t):
        return one(t) + (person(box=walk((0.0, 0.2, 0.08, 0.7), t)),)

    def three(t):
        return two(t) + (person(box=walk((0.62, 0.2, 0.70, 0.7), t)),)

    while t <= T0 + 250:
        feed.look("yard", t, *one(t))
        t += 2
    stretch = feed.engine.stretch_open("yard")
    middles = [r for r in feed.pictures(stretch.id) if r["slot"] == "middle"]
    assert [r["reason"] for r in middles] == ["sound", "10 s", "60 s"]  # the 240 s window found no slot
    feed.look("yard", t, *two(t))  # count rise: reserves the best frame of the next 3 s
    feed.look("yard", t + 1, *three(t + 1))  # another rise
    feed.look("yard", t + 2, *three(t + 2))
    feed.look("yard", t + 5, *three(t + 5))
    feed.engine.tick(t + 8)
    replaced = [r for r in feed.pictures(stretch.id) if r["slot"] == "middle" and r["replace"]]
    assert replaced and replaced[0]["key"] == "middle-3" and replaced[0]["reason"].startswith("count rise")
    assert len(feed.final(stretch.id)) <= 7


def test_stretch_ending_at_the_ten_minute_bound():
    feed = Feed()
    t = T0
    while t < T0 + 605:
        feed.look("yard", t, person(box=walk(PERSON, t)))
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
        feed.look("yard", t, person(box=walk(PERSON, t)))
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
    feed.look("door", T0 - 0.4)  # the look already in hand when the bell rings
    feed.engine.doorbell("door", T0)
    feed.look("door", T0 + 0.6)
    first = [r for r in feed.pictures() if r["slot"] == "first"]
    assert len(first) == 1 and first[0]["reason"] == "doorbell" and first[0]["payload"] == "frame-1"


def test_doorbell_without_a_recent_look_takes_the_next_one():
    feed = Feed()
    feed.engine.doorbell("door", T0)
    feed.look("door", T0 + 0.3)
    first = [r for r in feed.pictures() if r["slot"] == "first"]
    assert first and first[0]["payload"] == "frame-1" and first[0]["detections"] == []


def test_follow_on_first_waits_for_a_look_with_a_subject():
    feed = Feed()
    t = T0
    while t < T0 + 601:  # opened at T0+2, so the bound falls at T0+602
        feed.look("yard", t, person(box=walk(PERSON, t)))
        t += 2
    feed.engine.tick(T0 + 602.1)
    follow = feed.engine.stretch_open("yard")
    assert follow.follow_on
    feed.look("yard", T0 + 602.5)  # empty look right after the hand-over
    feed.look("yard", T0 + 604, person(box=walk(PERSON, T0 + 604)))
    first = [r for r in feed.pictures(follow.id) if r["slot"] == "first"]
    assert len(first) == 1 and first[0]["t"] == T0 + 604
    assert first[0]["detections"][0]["kind"] == "person"


def test_before_keeps_its_frame_at_a_high_look_rate():
    feed = Feed()
    t = T0 - 6
    while t < T0:  # four empty looks a second before the subject appears
        feed.look("door", t)
        t += 0.25
    # (A clearly seen person: a faint one standing still at a never-strong
    # place opens nothing since the weak-opening change.)
    feed.look("door", T0, person(0.8))
    feed.look("door", T0 + 0.5, person(0.8, box=shifted(PERSON, STEP)))
    before = [r for r in feed.pictures() if r["slot"] == "before"]
    assert before and before[0]["payload"] is not None and before[0]["t"] <= T0 - 2


def test_pictures_can_be_turned_off():
    feed = Feed(ShadowSettings(pictures_enabled=False))
    feed.look("door", T0, person())
    feed.look("door", T0 + 1, person())
    assert feed.pictures() == []


def test_a_duplicate_picture_never_leaves_an_orphan_file(tmp_path):
    store = ShadowStore(tmp_path)
    base = {"type": "picture", "stretch_id": "s", "camera": "c", "slot": "first", "key": "first", "reason": "",
            "t": T0, "seq": 1, "source": "live", "width": 1, "height": 1, "light": "colour", "detections": []}
    kept, spare = tmp_path / "a.jpg", tmp_path / "b.jpg"
    kept.write_bytes(b"a")
    spare.write_bytes(b"b")
    store.write([dict(base, path=str(kept), bytes=1)])
    store.write([dict(base, seq=2, path=str(spare), bytes=1)])  # not a replace: refused
    assert kept.exists() and not spare.exists()
    assert store.rows("select path from shadow_pictures")[0]["path"] == str(kept)


def test_restart_mid_stretch_keeps_pictures_already_written(tmp_path):
    store = ShadowStore(tmp_path)
    feed = Feed()
    feed.engine.trigger("door", T0)
    feed.look("door", T0 - 2)
    feed.look("door", T0, person())
    feed.look("door", T0 + 1, person(box=shifted(PERSON, STEP)))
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


# ------------------------------------------------- review regressions
def _picture_row(store, tmp_path, key, t, size):
    path = tmp_path / f"{key}.jpg"
    path.write_bytes(b"x" * size)
    store.write([{"type": "picture", "stretch_id": key, "camera": "c", "slot": "first", "key": "first",
                  "reason": "", "t": t, "seq": 1, "source": "live", "width": 1, "height": 1, "light": "colour",
                  "detections": [], "path": str(path), "bytes": size}])
    return path


def test_prune_pictures_by_age(tmp_path):
    store = ShadowStore(tmp_path)
    old = _picture_row(store, tmp_path, "old", T0 - 30 * 86400, 10)
    new = _picture_row(store, tmp_path, "new", T0, 10)
    removed, freed = store.prune_pictures(T0 - 21 * 86400, 10**9)
    assert (removed, freed) == (1, 10)
    assert not old.exists() and new.exists()
    assert [r["stretch_id"] for r in store.rows("select stretch_id from shadow_pictures")] == ["new"]


def test_prune_pictures_by_size_drops_the_oldest_first(tmp_path):
    store = ShadowStore(tmp_path)
    paths = [_picture_row(store, tmp_path, f"p{i}", T0 + i, 100) for i in range(5)]
    removed, freed = store.prune_pictures(T0 - 86400, 250)
    assert (removed, freed) == (3, 300)
    assert [p.exists() for p in paths] == [False, False, False, True, True]


def test_byte_cap_is_enforced_near_write_time_not_only_by_the_daily_report(tmp_path):
    from types import SimpleNamespace

    from survng.app.shadow_run.runtime import ShadowRuntime

    manager = SimpleNamespace(database_dir=tmp_path, workers={}, detector=None, camera_fleet=None,
                              state_events=None, events=None)
    runtime = ShadowRuntime(manager, ShadowSettings(picture_max_bytes=30_000))
    for i in range(6):
        runtime.engine.records.append({
            "type": "picture", "stretch_id": f"s{i}", "camera": "c", "slot": "first", "key": "first",
            "reason": "", "t": T0 + i, "seq": i + 1, "source": "live", "width": 1, "height": 1,
            "light": "colour", "detections": [], "payload": b"j" * 10_000,
        })
        runtime._flush()
    total = runtime.store.rows("select coalesce(sum(bytes), 0) b from shadow_pictures")[0]["b"]
    assert total <= 30_000
    assert runtime.ledger.totals()["picture_prune"]["count"] >= 3


def test_a_quiet_camera_releases_its_frames_by_age():
    feed = Feed()
    for i in range(10):
        feed.look("yard", T0 + i * 0.5)  # empty looks; their frames are held for a Before pick
    cam = feed.engine.camera("yard")
    assert any(summary.payload is not None for summary in cam.history)
    feed.engine.tick(T0 + 40)  # no further looks on this camera
    assert all(summary.payload is None for summary in cam.history)


def test_a_failed_prune_never_writes_records_twice(tmp_path):
    from types import SimpleNamespace
    from unittest.mock import Mock

    from survng.app.shadow_run.runtime import ShadowRuntime

    manager = SimpleNamespace(database_dir=tmp_path, workers={}, detector=None, camera_fleet=None,
                              state_events=None, events=None)
    runtime = ShadowRuntime(manager, ShadowSettings(picture_max_bytes=1_000))
    runtime.store.prune_pictures = Mock(side_effect=OSError("disk"))
    runtime.engine.trigger("door", T0)
    runtime.engine.records.append({
        "type": "picture", "stretch_id": "s", "camera": "door", "slot": "first", "key": "first", "reason": "",
        "t": T0, "seq": 1, "source": "live", "width": 1, "height": 1, "light": "colour", "detections": [],
        "payload": b"j" * 5_000,
    })
    runtime._flush()  # the write succeeds; the prune after it fails
    runtime._flush()
    assert runtime.store.rows("select count(*) n from shadow_triggers")[0]["n"] == 1
    assert runtime._unwritten == []
    assert runtime.ledger.totals()["loop_error"]["failed"] >= 1  # counted (and retried on the next flush)


def test_gate_0814_the_cover_shows_the_car_not_the_still_treetop_box():
    # The owner's Gate camera, 20 Dec: the car leaves at 08:14:29; a tiny,
    # confident "person" sits still in the treetops throughout (nobody was
    # there). It must not win a picture or the cover.
    import math
    import random

    from survng.app.shadow_run.routes import cover_picture

    rng = random.Random(814)
    treetop = (0.80, 0.01, 0.84, 0.05)

    def tree():
        if rng.random() > 0.7:
            return ()
        r, angle = 0.12 * 0.04 * rng.random() ** 0.5, rng.uniform(0, 2 * math.pi)
        dx, dy = r * math.cos(angle), r * math.sin(angle)
        return (("person", rng.uniform(0.28, 0.73), (treetop[0] + dx, treetop[1] + dy, treetop[2] + dx, treetop[3] + dy), "Drive"),)

    feed = Feed()
    t = T0
    feed.engine.trigger("gate", t)
    feed.look("gate", t - 2, *tree())
    feed.look("gate", t - 1, *tree())
    x = 0.0
    while t <= T0 + 19:  # driving out
        feed.look("gate", t, ("car", 0.9, shifted(CAR, x), "Drive"), *tree())
        t, x = t + 1.0, x + 0.03
    while feed.engine.stretch_open("gate") is not None and t < T0 + 900:
        t += 2.0
        feed.look("gate", t, *tree())
    stretch = next(r for r in reversed(feed.engine.records) if r["type"] == "stretch")
    assert set(stretch["kinds"]) == {"vehicle"} and stretch["closed_t"] - (T0 + 19) <= 32.1
    kept = [dict(r, available=True) for r in feed.final(stretch["id"]).values()]
    for picture in kept:
        if picture["slot"] in ("first", "middle", "last"):
            assert any(d["kind"] == "vehicle" for d in picture["detections"]), picture["slot"]
    cover = cover_picture(kept, kinds=set(stretch["kinds"]))
    assert cover is not None and any(d["kind"] == "vehicle" for d in cover["detections"])


def _passes(feed, camera, t, *dets):
    """A look whose detections name their pass: (label, conf, box, zone, found_by)."""
    detections = tuple(Detection(label, conf, box, zone, found_by=found_by) for label, conf, box, zone, found_by in dets)
    seq = next(feed.seq)
    return feed.engine.look(Look(camera=camera, t=t, seq=seq, detections=detections, crop=True,
                                 width=1280, height=720, payload=f"frame-{seq}"))


def test_pictures_rank_a_normal_pass_person_above_a_backed_crop_pass_one():
    # Downstairs, 21-22 Dec: the incident was real, but the picture showed the
    # zoomed pass's (higher-scoring) box, not the person.
    feed = Feed()
    t = T0
    while t < T0 + 20:
        _passes(feed, "down", t, ("person", 0.55, walk(PERSON, t), "Hall", "full"))
        _passes(feed, "down", t + 0.5, ("person", 0.95, walk((0.1, 0.1, 0.4, 0.9), t), "Hall", "crop"))  # backed, bigger
        t += 1
    stretch = feed.engine.stretch_open("down")
    chosen = [r for r in feed.final(stretch.id).values() if r["slot"] in ("middle", "last")]
    assert chosen
    assert all(d["found_by"] == "full" for r in chosen for d in r["detections"])


def test_a_crop_only_person_after_the_car_is_stored_marked_and_never_a_picture_subject():
    # Gate, 22 Dec 04:00: the cover showed a false person 18 s after the car had gone.
    from survng.app.shadow_run.routes import cover_picture

    feed = Feed()
    t = T0
    while t < T0 + 6:  # the car drives through (normal pass)
        _passes(feed, "gate", t, ("car", 0.95, shifted(CAR, 0.06 * (t - T0)), "Driveway", "full"))
        t += 1
    while t < T0 + 40:  # gone; the zoomed pass sees a "person" in the hedge
        _passes(feed, "gate", t, ("person", 0.9, shifted(PERSON, 0.1 * (int(t) % 3)), "Driveway", "crop"))
        t += 1
    pictures = list(feed.final().values())
    marked = [d for r in pictures for d in r["detections"] if d["kind"] == "person"]
    assert marked and all(d.get("ignored") == "crop_unbacked" for d in marked)
    shown = [{**r, "id": i, "available": True} for i, r in enumerate(pictures)]
    cover = cover_picture(shown)
    assert {d["kind"] for d in cover["detections"] if not d.get("ignored")} == {"vehicle"}
