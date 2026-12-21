"""Path 8 bounded to the finishing event, and why it stays in the finishing write (slice 4).

See docs/engineering/subject-association-gate-and-split.md, "Slice 4 design".
"""
import json
import sqlite3

import pytest

from survng.app.event_store import EventStore
from tests.test_scene_repair import (
    BASE, add, allowed, explicit, finish, hidden, obs, query, repair_all, steps, top, track_subject,
)


def subject_count(store):
    return len({row[0] for row in query(store, "select object_id from scene_observations")})


# Path 8 decides before the finishing write commits (review of the first slice 4 design).

@pytest.mark.parametrize("gap", [0.2, 0.5, 0.9])
def test_the_next_events_sightings_continue_the_joined_subject(tmp_path, gap):
    # Eager order: event 2's refinement arrives just after event 1's track
    # ends. Path 8 has joined event 1's two bursts, so event 2 continues the
    # one subject; with a duplicate left, it would start a third, and its
    # track would keep that subject apart for good.
    store = EventStore(tmp_path)
    first = add(store, [obs(0.2, "recorded:A", 10), obs(0.7, "recorded:A", 10),
                        obs(3.3, "recorded:B", 10), obs(3.8, "recorded:B", 10)])
    finish(store, first, [obs(s, f"tracking:{first['id']}:run:1", 10, source="tracking") for s in steps(0.0, 4.0)])
    assert subject_count(store) == 1
    second = add(store, [obs(4.0 + gap, "recorded:C", 10), obs(4.3 + gap, "recorded:C", 10)], created=BASE + 4)
    assert subject_count(store) == 1
    finish(store, second, [obs(s, f"tracking:{second['id']}:run:1", 10, source="tracking")
                           for s in steps(4.0 + gap, 7.0)])
    assert subject_count(store) == 1
    repair_all(store)
    assert subject_count(store) == 1
    assert track_subject(store, first, 1) == track_subject(store, second, 1)


def test_the_finishing_write_does_not_allow_a_notification_through_a_duplicate(tmp_path):
    # The second burst carries the event's legacy eligible decision; the
    # track's explicit decisions say not eligible. Joined, the explicit
    # decisions supersede it; left apart, it would stand alone and allow one.
    store = EventStore(tmp_path)
    event = add(store, [obs(0.2, "recorded:A", 10), obs(0.7, "recorded:A", 10),
                        obs(3.3, "recorded:B", 10, incident_eligible=True), obs(3.8, "recorded:B", 10)],
                top=[top(3.3, 10)])
    assert subject_count(store) == 2
    with store._connect() as conn:
        conn.execute("delete from scene_notification_outbox")
    finish(store, event, [obs(s, f"tracking:{event['id']}:run:1", 10, source="tracking", **explicit(False))
                          for s in steps(0.0, 4.5)])
    assert subject_count(store) == 1
    assert query(store, "select count(*) from scene_notification_outbox")[0][0] == 1
    assert not allowed(store, event)
    assert [(r["result"], r["moved"]) for r in repair_all(store)] == [("done", 0)]
    assert subject_count(store) == 1 and not allowed(store, event)


def test_the_finishing_write_does_not_allow_a_notification_through_a_hidden_last_sighting(tmp_path):
    # The second burst's sightings are below the display threshold. Left
    # apart, its entry's last sighting is hidden and the visible list changes.
    store = EventStore(tmp_path)
    below = {**explicit(True), **hidden()}
    event = add(store, [obs(0.2, "recorded:A", 10), obs(0.7, "recorded:A", 10), obs(3.3, "recorded:B", 10, **below),
                        obs(3.8, "recorded:B", 10, **below), obs(4.2, "recorded:B", 10, **below)])
    assert subject_count(store) == 2 and not allowed(store, event, exclude_motion=True)
    with store._connect() as conn:
        conn.execute("delete from scene_notification_outbox")
    finish(store, event, [obs(s, f"tracking:{event['id']}:run:1", 10, source="tracking", **explicit(True))
                          for s in steps(0.0, 4.0)])
    assert subject_count(store) == 1 and not allowed(store, event, exclude_motion=True)
    assert query(store, "select count(*) from scene_notification_outbox")[0][0] == 1
    assert [(r["result"], r["moved"]) for r in repair_all(store)] == [("done", 0)]
    assert subject_count(store) == 1 and not allowed(store, event, exclude_motion=True)


# The bound: what path 8 reads around the finishing event.

class Scene:
    """Two events of one episode, with subjects stored as given, past the rules that would group them."""

    def __init__(self, tmp_path):
        self.store = EventStore(tmp_path)
        self.first = add(self.store, [obs(-60, "recorded:Z", 90)])
        self.second = add(self.store, [obs(-59, "recorded:Y", 90)])
        self.episode = query(self.store, "select episode_id from scene_observations where event_id=?",
                             (self.second["id"],))[0][0]
        assert query(self.store, "select episode_id from scene_observations where event_id=?",
                     (self.first["id"],))[0][0] == self.episode
        self.rows = 0

    def put(self, subject, event, seconds, key, x=10, **extra):
        source = "tracking" if ":tracking:" in key else "recorded_main"
        with self.store._connect() as conn:
            conn.execute("insert or ignore into scene_objects(id,episode_id) values(?,?)", (subject, self.episode))
            for second in seconds:
                self.rows += 1
                item = obs(second, key, x, source=source, **extra)
                conn.execute(
                    "insert into scene_observations(id,event_id,episode_id,object_id,camera_id,captured_epoch,"
                    "track_key,payload_json,snapshot_path,recording_path) values(?,?,?,?,?,?,?,?,'','')",
                    (f"o{self.rows}", event["id"], self.episode, subject, "gate", BASE + second,
                     f"{event['id']}:{key}", json.dumps(item)))

    def track(self, subject, event, seconds, **extra):
        self.put(subject, event, seconds, f"tracking:{event['id']}:run:1", **extra)

    def absorb(self, event):
        with self.store._lock, self.store._connect() as conn:
            conn.execute("begin immediate")
            return self.store._scene_absorb_explained_subjects(conn, self.episode, event["id"], ())

    def members(self, subject):
        return [row[0] for row in query(self.store, "select id from scene_observations where object_id=?", (subject,))]


def test_dense_track_decodes_only_sightings_consulted_by_the_rules(tmp_path, monkeypatch):
    scene = Scene(tmp_path)
    scene.track("T", scene.first, steps(0.0, 30.0, 0.25))
    scene.put("C", scene.second, (1.125, 1.375), "recorded:C")
    with scene.store._connect() as conn:
        window = scene.store._explained_window(conn, scene.episode, scene.first["id"])
    payloads = set(window.payloads.split("\0"))
    loads, consulted = json.loads, []

    def decode(raw):
        if raw in payloads:
            consulted.append(raw)
        return loads(raw)

    monkeypatch.setattr(json, "loads", decode)
    assert scene.store._explained_proposals(window, (), {}) == [("T", "C", 2)]
    assert len(consulted) == len(set(consulted))
    assert 0 < len(consulted) < len(payloads) // 2


@pytest.mark.parametrize("encoding", ["UTF-16le", "UTF-16be", "UTF-8"])
def test_finishing_track_payloads_follow_the_archive_encoding(tmp_path, encoding):
    with sqlite3.connect(tmp_path / "survng.sqlite3") as setup:
        setup.execute(f"pragma encoding='{encoding}'")
        setup.execute("create table origin(id integer)")
        setup.execute("drop table origin")
    scene = Scene(tmp_path)
    scene.track("T", scene.first, steps(0.0, 4.0, 0.5), note="entrée\0車")
    scene.put("C", scene.second, (1.25, 1.75), "recorded:C")
    assert scene.absorb(scene.first) is True
    assert scene.members("C") == []


@pytest.mark.parametrize("change", ["none", "gap", "correction", "payload", "outside", "rival", "pending", "lease"])
def test_finishing_plan_rechecks_current_evidence_and_ownership(tmp_path, monkeypatch, change):
    scene = Scene(tmp_path)
    scene.track("T", scene.first, steps(0.0, 4.0, 0.5))
    scene.put("C", scene.second, (1.25, 1.75), "recorded:C")
    store = scene.store
    event_id = scene.first["id"]
    store.enqueue_scene_tracking(event_id, BASE, BASE + 4)
    job = store.claim_scene_tracking("gate", "worker", end_limit=BASE + 4)
    assert job["episode_id"] == scene.episode
    calls = []
    propose = store._explained_proposals
    prefetch = store._prefetch_tracking_pages

    def plan(window, gaps, decoded):
        calls.append((gaps, len(decoded)))
        return propose(window, gaps, decoded)

    def edit_during_analysis(conn, event, tracking):
        prefetch(conn, event, tracking)
        assert not conn.in_transaction and not conn._writer_lock_held
        assert bool(conn.explained_plan.proposals) == (change != "pending")
        if change == "outside":
            scene.put("C", scene.second, (200.0,), "recorded:C")
        if change == "rival":
            scene.track("R", scene.first, steps(0.0, 4.0, 0.5))
        with store._lock, store._connect() as writer:
            if change == "gap":
                writer.execute("update scene_analysis_jobs set coverage_gaps_json=?",
                               (json.dumps([{"start_epoch": BASE + 1.0, "end_epoch": BASE + 1.2}]),))
            if change == "correction":
                writer.execute("update scene_objects set association_locked=1 where id='C'")
            if change == "payload":
                writer.execute("update scene_observations set payload_json=json_set(payload_json,'$.label','car') "
                               "where object_id='C'")
            if change == "lease":
                writer.execute("update scene_analysis_jobs set lease_owner='replacement'")

    monkeypatch.setattr(store, "_explained_proposals", plan)
    monkeypatch.setattr(store, "_prefetch_tracking_pages", edit_during_analysis)
    incoming = [obs(3.75, "tracking:9:other:1", 80, source="tracking")] if change == "pending" else []
    finish(store, scene.first, incoming, scene_analysis_job={"episode_id": scene.episode, "lease_owner": "worker"},
           scene_cursor_epoch=BASE + 4, completion_reason="tracking_window_complete")
    assert bool(scene.members("C")) == (change not in {"none", "pending"})
    assert len(calls) == (2 if change in {"gap", "correction", "payload", "rival"} else 1)
    if change == "pending":
        assert calls[0][1] > 0
    if change == "lease":
        assert query(store, "select lease_owner from scene_analysis_jobs") == [("replacement",)]


@pytest.mark.parametrize("earlier_end", [7.9, 9.3])
def test_an_earlier_event_cannot_extend_the_finishing_track(tmp_path, earlier_end):
    # Both sightings are just before the start of this event's track. An
    # earlier run of the same subject cannot turn them into interpolations.
    scene = Scene(tmp_path)
    scene.track("T", scene.first, [*steps(0.0, 7.5, 0.5), earlier_end])
    scene.track("T", scene.second, steps(10.0, 14.0, 0.5))
    scene.put("C", scene.second, (9.75, 9.85), "recorded:C")
    assert scene.absorb(scene.second)
    assert not scene.members("C")


@pytest.mark.parametrize("rival", [7.995, 8.0, None])
def test_no_interpolation_between_events_at_the_window_edge(tmp_path, rival):
    scene = Scene(tmp_path)
    scene.track("T", scene.first, (8,))
    scene.track("T", scene.second, (10, 10.5))
    scene.put("C", scene.second, (9,), "recorded:C")
    if rival is not None:
        scene.put("R", scene.first, (rival,), "tracking:1:run:2")
    assert not scene.absorb(scene.second)
    assert len(scene.members("C")) == 1


def test_a_subject_seen_outside_the_window_is_left_to_the_repair(tmp_path):
    # One refinement key saw the person during both events' tracks. Path 8
    # judges only subjects that lie within reach of the finishing event's
    # track, so it no longer joins this one; the repair places each sighting
    # on its own track afterwards.
    scene = Scene(tmp_path)
    scene.track("T", scene.first, steps(0.0, 4.0, 0.5))
    scene.track("T", scene.second, steps(10.0, 14.0, 0.5))
    scene.put("C", scene.second, (3.25, 11.25), "recorded:C")
    assert scene.absorb(scene.second) is False
    with scene.store._connect() as conn:
        for event in (scene.first, scene.second):
            conn.execute("update events set objects_json=? where id=?", (json.dumps(
                [{"status": "object_tracking", "object_tracking": {"state": "complete"}}]), event["id"]))
    result = scene.store.repair_scene_subjects(scene.episode)
    assert result["moved"] == 2 and scene.members("C") == []


def test_a_track_is_labelled_by_its_first_sample_in_the_finishing_event(tmp_path):
    scene = Scene(tmp_path)
    scene.track("T", scene.first, steps(-30.0, -29.0, 0.5), label="car")
    scene.track("T", scene.second, steps(10.0, 14.0, 0.5), label="truck")
    scene.put("C", scene.second, (11.25, 11.75), "recorded:C", label="car")
    scene.put("D", scene.second, (12.25, 12.75), "recorded:D", label="truck")
    assert scene.absorb(scene.second) is True
    assert len(scene.members("C")) == 2 and scene.members("D") == []
