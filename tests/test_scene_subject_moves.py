"""Moving single sightings between subjects, demoted keys, and the alert queue. Synthetic sightings only."""
import json
import re
import sqlite3
import time
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from survng.app.appearance_index import AppearanceIndex
from survng.app.event_store import EventStore
from survng.app.event_store.scenes import (
    INCIDENT_DIRTY_EVENTS_SQL,
    JOIN_SUBJECT_DEMOTED_KEYS_SQL,
    KEY_SUBJECTS_SQL,
    UNITED_MARKS_TAGGED_SQL,
)
from survng.app.evidence_projection import EvidenceProjection
from survng.app.manager import AppManager

BASE = 1800000000


def iso(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat()


def obs(second, key="recorded:R", x=10, **extra):
    """A sighting; ``key=None`` has no analysis key."""
    item = {"label": "person", "confidence": .9, "captured_at_epoch": BASE + second,
            "scene_track_key": key, "frame_source": "recorded_main", "frame_timestamp_exact": True,
            "recording_path": "recordings/gate.mp4", "detection_frame_width": 100,
            "detection_frame_height": 100, "box": {"x1": x, "y1": 10, "x2": x + 20, "y2": 60}, **extra}
    if key is None:
        del item["scene_track_key"]
    return item


def person(second, x=70, track=9, **extra):
    """A top-level event object; it marks the sighting of its frame and place as the event's own."""
    return {"label": "person", "confidence": .9, "track_id": track, "captured_at_epoch": BASE + second,
            "frame_source": "recorded_main", "detection_frame_width": 100, "detection_frame_height": 100,
            "box": {"x1": x, "y1": 10, "x2": x + 20, "y2": 60}, **extra}


def legacy(second, key, x, eligible):
    """A sighting with only a legacy decision, and the event object that makes it one."""
    return obs(second, key, x, incident_eligible=eligible), person(second, x)


def add(store, observations, *, camera="gate", created=BASE, top=()):
    objects = [*top, {"status": "scene_observations", "observations": observations}]
    return store.add_event(camera, "motion", created_at=iso(created), objects_json=json.dumps(objects))


def query(store, sql, parameters=()):
    with store._connect() as conn:
        return [tuple(row) for row in conn.execute(sql, parameters)]


def sighting(store, second, x=10, camera="gate"):
    """(observation id, subject) of the sighting at that time and place."""
    rows = query(store, "select id,object_id from scene_observations where camera_id=? and captured_epoch=? "
                        "and json_extract(payload_json,'$.box.x1')=?", (camera, BASE + second, x))
    assert len(rows) == 1, rows
    return rows[0]


def subject_at(store, second, x=10, camera="gate"):
    return sighting(store, second, x, camera)[1]


def new_subject(store, like):
    with store._connect() as conn:
        episode = conn.execute("select episode_id from scene_objects where id=?", (like,)).fetchone()[0]
        subject = f"object-new-{conn.execute('select count(*) from scene_objects').fetchone()[0]}"
        conn.execute("insert into scene_objects(id,episode_id,facet_label) values(?,?,'person')", (subject, episode))
    return subject


def move(store, observation_ids, target, authority="automatic", demote=None):
    with store._lock, store._connect() as conn:
        conn.execute("begin immediate")
        return store._scene_move_sightings(conn, observation_ids, target, authority=authority, demote=demote)


def join(store, retained, duplicate, authority="automatic"):
    with store._lock, store._connect() as conn:
        conn.execute("begin immediate")
        return store._scene_join_subjects(conn, retained, duplicate, authority=authority)


def alias(store, key):
    return query(store, "select object_id from scene_track_aliases where track_key like ?", ("%:" + key,))


def demoted(store, key):
    return query(store, "select track_key from scene_demoted_track_keys where track_key like ?", ("%:" + key,))


def dirty(store):
    return {row[0] for row in query(store, "select event_id from scene_alert_dirty_events")}


def incident(store, event):
    return store.scene_incident(event_id=event["id"])


def audit(store):
    """The I7 counts: each must be zero; ``split_keys`` is reported only."""
    counts = {
        "stray_aliases": query(store, "select count(*) from scene_track_aliases a where not exists("
                                      "select 1 from scene_observations o where o.episode_id=a.episode_id "
                                      "and o.track_key=a.track_key and o.object_id=a.object_id)")[0][0],
        "aliased_demoted_keys": query(store, "select count(*) from scene_demoted_track_keys d join scene_track_aliases a "
                                             "on a.episode_id=d.episode_id and a.track_key=d.track_key")[0][0],
        "split_keys": query(store, "select count(*) from (select 1 from scene_observations where track_key!='' "
                                   "group by episode_id,track_key having count(distinct object_id)>1)")[0][0],
        "stray_embeddings": 0,
    }
    if query(store, "select 1 from sqlite_master where name='appearance_embeddings'"):
        counts["stray_embeddings"] = query(store, "select count(*) from appearance_embeddings e join scene_observations o "
                                                  "on o.id=e.observation_id where e.scene_object_id!=o.object_id")[0][0]
    return counts


def assert_audit_clean(store, *, queued=()):
    counts = audit(store)
    assert {name: value for name, value in counts.items() if name != "split_keys"} == {
        "stray_aliases": 0, "aliased_demoted_keys": 0, "stray_embeddings": 0}
    assert dirty(store) == set(queued)
    return counts


def split(tmp_path, *, top=(), key="recorded:R"):
    """One refinement key's four sightings, the last two moved to another unlocked subject automatically."""
    store = EventStore(tmp_path)
    event = add(store, [obs(t, key) for t in (0, 1, 2, 3)], top=top)
    first = subject_at(store, 0)
    assert {subject_at(store, t) for t in (0, 1, 2, 3)} == {first}
    target = new_subject(store, first)
    moved = move(store, [sighting(store, t)[0] for t in (2, 3)], target)
    assert sorted(moved) == sorted(sighting(store, t)[0] for t in (2, 3))
    return store, event, first, target


def assert_still_split(store, first, key="recorded:R"):
    assert subject_at(store, 0) == subject_at(store, 1) == first
    assert subject_at(store, 2) == subject_at(store, 3) != first
    assert alias(store, key) == []
    assert len(demoted(store, key)) == 1


# The move primitive.

def test_an_automatic_move_splits_a_refinement_key_and_demotes_it(tmp_path):
    store, event, first, target = split(tmp_path)
    assert_still_split(store, first)
    assert dirty(store) == {event["id"]}
    with store._connect() as conn:
        # The move does not touch the subjects' locks.
        assert {row[0] for row in conn.execute("select association_locked from scene_objects where id in (?,?)",
                                               (first, target))} == {0}
    assert store.scene_association_counts()["refused_move_locked_attempts"] == 0


@pytest.mark.parametrize("change", ["locked_source", "relabelled_target"])
def test_an_automatic_move_refuses_a_corrected_subject_and_counts_it(tmp_path, change):
    store = EventStore(tmp_path)
    add(store, [obs(t) for t in (0, 1, 2, 3)])
    first = subject_at(store, 0)
    target = new_subject(store, first)
    with store._connect() as conn:
        if change == "locked_source":
            conn.execute("update scene_objects set association_locked=1 where id=?", (first,))
        else:
            conn.execute("update scene_objects set label_override='dog' where id=?", (target,))
    assert move(store, [sighting(store, 2)[0]], target) is None
    assert {subject_at(store, t) for t in (0, 1, 2, 3)} == {first}
    assert store.scene_association_counts()["refused_move_locked_attempts"] == 1
    assert dirty(store) == set()


def test_an_operator_move_passes_locks_and_locks_both_sides_without_a_marker(tmp_path):
    store = EventStore(tmp_path)
    add(store, [obs(t) for t in (0, 1, 2, 3)])
    first = subject_at(store, 0)
    target = new_subject(store, first)
    with store._connect() as conn:
        conn.execute("update scene_objects set association_locked=1 where id=?", (first,))
    assert len(move(store, [sighting(store, 2)[0]], target, authority="operator")) == 1
    assert subject_at(store, 2) == target
    assert {row[0] for row in query(store, "select association_locked from scene_objects where id in (?,?)",
                                    (first, target))} == {1}
    assert alias(store, "recorded:R") == [] and demoted(store, "recorded:R") == []


def test_a_key_moved_whole_is_repointed_and_sightings_already_there_are_skipped(tmp_path):
    store = EventStore(tmp_path)
    add(store, [obs(t) for t in (0, 1, 2, 3)])
    first = subject_at(store, 0)
    target = new_subject(store, first)
    ids = [sighting(store, t)[0] for t in (0, 1, 2, 3)]
    assert len(move(store, ids, target)) == 4
    assert alias(store, "recorded:R") == [(target,)] and demoted(store, "recorded:R") == []
    assert move(store, ids, target) == []
    assert_audit_clean(store, queued=dirty(store))


@pytest.mark.parametrize("authority", ["automatic", "operator"])
def test_a_split_tracking_key_loses_its_alias_and_is_never_demoted(tmp_path, authority):
    store = EventStore(tmp_path)
    add(store, [obs(t, "tracking:run:1") for t in (0, 1, 2, 3)])
    first = subject_at(store, 0)
    target = new_subject(store, first)
    move(store, [sighting(store, 3)[0]], target, authority=authority)
    assert alias(store, "tracking:run:1") == [] and demoted(store, "tracking:run:1") == []


def test_embeddings_with_an_observation_follow_the_move_and_others_stay(tmp_path):
    store = EventStore(tmp_path)
    add(store, [obs(t) for t in (0, 1, 2, 3)])
    index = AppearanceIndex(store.db_path)
    first = subject_at(store, 0)
    moved_id = sighting(store, 3)[0]
    vector = [1.0, 0.0, 0.0]
    index.append_event(1, "gate", [
        {"embedding": vector, "model_fingerprint": "f", "model_kind": "person", "label": "person",
         "track_id": 1, "observation_id": moved_id, "scene_object_id": first},
        {"embedding": vector, "model_fingerprint": "f", "model_kind": "person", "label": "person",
         "track_id": 2, "scene_object_id": first}])
    target = new_subject(store, first)
    move(store, [moved_id], target)
    assert sorted(query(store, "select track_id,scene_object_id from appearance_embeddings")) == [(1, target), (2, first)]
    assert_audit_clean(store, queued=dirty(store))


# The marker through every path that projects stored sightings again.

def test_without_the_marker_replay_joins_the_halves_back(tmp_path):
    # Why the marker exists: the rebuilt alias sends the second half back.
    store, event, first, target = split(tmp_path)
    with store._connect() as conn:
        conn.execute("delete from scene_demoted_track_keys")
        objects = conn.execute("select objects_json from events where id=?", (event["id"],)).fetchone()[0]
    store.update_objects(event["id"], objects)
    assert len({subject_at(store, t) for t in (0, 1, 2, 3)}) == 1


def replay_add_event(store, event):
    # A new event of the episode is projected with the episode's markers.
    add(store, [obs(4, "recorded:N", x=70)], created=BASE + 4)


def replay_objects_updated(store, event):
    objects = query(store, "select objects_json from events where id=?", (event["id"],))[0][0]
    assert store.update_objects(event["id"], objects) is not None


def replay_object_tracking(store, event):
    store.enqueue_scene_tracking(event["id"], BASE, BASE + 45)
    job = store.claim_scene_tracking("gate", "worker")
    identity = {"episode_id": job["episode_id"], "lease_owner": "worker"}
    # Both passes: the checkpoint extends the window and projects again.
    store._checkpoint_scene_tracking = Mock(wraps=store._checkpoint_scene_tracking, return_value=True)
    store.update_object_tracking(event["id"], {
        "scene_analysis_job": identity, "state": "complete", "window_end_epoch": BASE + 45,
        "scene_cursor_epoch": BASE + 45, "scene_observations": [obs(2), obs(3), obs(0)]})
    assert store._checkpoint_scene_tracking.called


def replay_tracking_cover(store, event):
    cover = store.storage_dir / "cover.webp"
    cover.write_bytes(b"cover")
    assert store.promote_tracking_cover(
        event["id"], snapshot_path=str(cover), captured_at=BASE + 20, frame_width=100, frame_height=100,
        tracked_objects=[{"track_id": 9, "box": {"x1": 70, "y1": 10, "x2": 90, "y2": 60}, "confidence": .9}],
        cover_metrics={}) is not None


def replay_best_cover(store, event):
    cover = store.storage_dir / "best.webp"
    cover.write_bytes(b"best")
    now = time.time()
    with store._connect() as conn:
        episode = conn.execute("select episode_id from scene_event_membership where event_id=?", (event["id"],)).fetchone()[0]
        conn.execute("insert into event_best_cover_jobs(event_id,episode_id,camera_id,state,available_at_epoch,"
                     "deadline_epoch,lease_owner,lease_expires_at_epoch,created_at,updated_at) "
                     "values(?,?,'gate','pending',0,?,'pass',?,?,?)", (event["id"], episode, now + 600, now + 600, now, now))
        revision = conn.execute("select evidence_revision from events where id=?", (event["id"],)).fetchone()[0]
    assert store.promote_best_cover(
        event["id"], snapshot_path=str(cover), captured_at=BASE + 20, frame_width=100, frame_height=100,
        subject={"label": "person", "confidence": .9, "box": {"x1": 70, "y1": 10, "x2": 90, "y2": 60}},
        cover_metrics={"snapshot_subject_area_ratio": .3, "snapshot_edge_clearance_ratio": .2,
                       "snapshot_quality_score": .9},
        expected_revision=revision, lease_owner="pass") is not None


def replay_record_scene_observations(store, event):
    store.record_scene_observations(event["id"], [obs(0), obs(2), obs(3)])


def replay_pending_context(store, event):
    # An acquired frame of the key's track, projected with the event as anchor.
    store.acquire_scene_sample(sample_id="context-1", camera_id="gate", captured_epoch=BASE + 4,
                               source="recorded_main", status="complete", observations=[obs(4)])
    with store._connect() as conn:
        episode = conn.execute("select episode_id from scene_event_membership where event_id=?", (event["id"],)).fetchone()[0]
        conn.execute("insert or replace into scene_context_projection_jobs"
                     "(episode_id,anchor_event_id,context_start,context_end,created_at,notify,retrospective) "
                     "values(?,?,?,?,?,1,0)", (episode, event["id"], BASE, BASE + 45, time.time()))
    store.project_pending_scene_context()
    assert query(store, "select count(*) from scene_observations where captured_epoch=?", (BASE + 4,))[0][0] == 1


def shared_frame_elsewhere(store):
    """Another incident on another camera whose sighting reports the second half's first frame."""
    other = add(store, [obs(1.9, "recorded:Y")], camera="yard")
    shared = sighting(store, 2)[0]
    source = query(store, "select json_extract(payload_json,'$.source_observation_id') from scene_observations "
                          "where id=?", (shared,))[0][0]
    with store._connect() as conn:
        conn.execute("update scene_observations set payload_json=json_set(payload_json,'$.source_observation_id',?) "
                     "where camera_id='yard'", (source,))
    return other


def replay_operator_merge(store, event):
    other = shared_frame_elsewhere(store)
    current, merged = incident(store, event), incident(store, other)
    store.correct_scene_incident(current["id"], current["revision"], {
        "operation": "merge", "incident_ids": [merged["id"]], "expected_revisions": {merged["id"]: merged["revision"]}})
    # The shared frame joined the yard subject and the second half.
    assert subject_at(store, 1.9, camera="yard") == subject_at(store, 2)


def replay_identity_connection(store, event):
    other = shared_frame_elsewhere(store)
    current, merged = incident(store, event), incident(store, other)
    with store._lock, store._connect() as conn:
        conn.execute("begin immediate")
        store._connect_scene_incidents(conn, current["id"], merged["id"])
    assert subject_at(store, 1.9, camera="yard") == subject_at(store, 2)


@pytest.mark.parametrize("replay", [
    replay_add_event, replay_objects_updated, replay_object_tracking, replay_tracking_cover, replay_best_cover,
    replay_record_scene_observations, replay_pending_context, replay_operator_merge, replay_identity_connection,
])
def test_a_demoted_key_survives_replay(tmp_path, replay):
    store, event, first, target = split(tmp_path, top=[person(20)])
    replay(store, event)
    assert_still_split(store, first)


def test_a_demoted_key_of_the_frame_is_not_a_rival(tmp_path):
    # Two new detections of one frame at the second half's place: the one
    # with the demoted key is judged keyless and is no rival of the other.
    store, event, first, target = split(tmp_path)
    store.record_scene_observations(event["id"], [obs(3.5, "recorded:P"), obs(3.5, x=12)])
    assert subject_at(store, 3.5) == target
    # It is judged by place, and the frame already holds the second half.
    assert subject_at(store, 3.5, x=12) != target
    assert alias(store, "recorded:R") == [] and len(demoted(store, "recorded:R")) == 1


def test_without_the_marker_that_detection_would_be_a_rival(tmp_path):
    store, event, first, target = split(tmp_path)
    with store._connect() as conn:
        conn.execute("delete from scene_demoted_track_keys")
    store.record_scene_observations(event["id"], [obs(3.5, "recorded:P"), obs(3.5, x=12)])
    assert subject_at(store, 3.5) != target


@pytest.mark.parametrize("how", ["gated_join", "operator_associate"])
def test_bringing_the_key_together_removes_the_marker_and_restores_the_alias(tmp_path, how):
    store, event, first, target = split(tmp_path)
    if how == "gated_join":
        assert join(store, first, target) is True
    else:
        current = incident(store, event)
        store.correct_scene_incident(current["id"], current["revision"],
                                     {"operation": "associate", "object_ids": [first, target]})
    assert {subject_at(store, t) for t in (0, 1, 2, 3)} == {first}
    assert alias(store, "recorded:R") == [(first,)]
    assert demoted(store, "recorded:R") == []
    assert_audit_clean(store, queued=dirty(store) if how == "gated_join" else ())


# The alert queue and its drain.

def decision(**extra):
    return {"alert_reasons": [], "zones": [], **extra}


def drain_scene(tmp_path):
    """Subject B spans three events; a later sighting of B's key shares a frame with subject A."""
    store = EventStore(tmp_path)
    first = add(store, [obs(0, "recorded:B", **decision(alert_eligible=False)),
                        obs(6, None, **decision(alert_eligible=True))])
    second = add(store, [obs(1, "recorded:B", **decision(alert_eligible=False))], created=BASE + 1)
    third = add(store, [obs(2, "recorded:K", **decision(alert_eligible=False))], created=BASE + 2)
    b, a = subject_at(store, 0), subject_at(store, 6)
    assert {subject_at(store, t) for t in (0, 1, 2)} == {b} != {a}
    assert dirty(store) == set()
    return store, (first, second, third), a, b


def full_rebuild(store, event_id):
    with store._lock, store._connect() as conn:
        conn.execute("begin immediate")
        conn.execute("delete from scene_alert_state where event_id=?", (event_id,))
        store._scene_refresh_alerts(conn, event_id)
        payload = conn.execute("select payload_json from scene_alert_decisions where event_id=?", (event_id,)).fetchone()[0]
        conn.rollback()
    return payload


def stored(store, event_id):
    return query(store, "select payload_json from scene_alert_decisions where event_id=?", (event_id,))[0][0]


def revision(store, event):
    return incident(store, event)["revision"]


def test_the_drain_rebuilds_the_other_events_of_a_projection_join_once(tmp_path):
    store, (first, second, third), a, b = drain_scene(tmp_path)
    with store._connect() as conn:
        conn.execute("delete from scene_notification_outbox")
    # The third event's key K names B; its new sighting reports A's frame.
    store.record_scene_observations(third["id"], [obs(6, "recorded:K", **decision(alert_eligible=False))])
    assert {row[0] for row in query(store, "select object_id from scene_observations")} == {a}
    # The projection refreshed its own event; the join queued the two others.
    assert dirty(store) == {first["id"], second["id"]}
    assert stored(store, first["id"]) != full_rebuild(store, first["id"])
    with store._connect() as conn:
        conn.execute("delete from scene_notification_outbox")
    before = revision(store, first)
    assert store.refresh_dirty_scene_alerts() == 2
    assert dirty(store) == set()
    for event in (first, second, third):
        assert stored(store, event["id"]) == full_rebuild(store, event["id"])
    assert revision(store, first) == before + 1
    assert query(store, "select count(*) from scene_notification_outbox")[0][0] == 0
    assert_audit_clean(store)
    assert store.refresh_dirty_scene_alerts() == 0
    assert revision(store, first) == before + 1


def test_the_drain_takes_one_incident_a_transaction_and_drops_an_event_in_no_episode(tmp_path):
    store = EventStore(tmp_path)
    first = add(store, [obs(0, **decision(alert_eligible=True))])
    second = add(store, [obs(0, **decision(alert_eligible=True))], camera="yard")
    loose = store.add_event("porch", "motion", created_at=iso(BASE), objects_json="[]")
    with store._connect() as conn:
        conn.execute("delete from scene_event_membership where event_id=?", (loose["id"],))
        conn.executemany("insert into scene_alert_dirty_events values(?)",
                         [(first["id"],), (second["id"],), (loose["id"],)])
    assert store.refresh_dirty_scene_alerts(incidents=1) == 1
    assert dirty(store) == {second["id"], loose["id"]}
    assert store.refresh_dirty_scene_alerts() == 1
    assert dirty(store) == set()


def test_a_failing_incident_is_passed_over_and_the_others_drain(tmp_path, monkeypatch, caplog):
    store = EventStore(tmp_path)
    first = add(store, [obs(0, **decision(alert_eligible=True))])
    second = add(store, [obs(0, **decision(alert_eligible=True))], camera="yard")
    third = add(store, [obs(0, **decision(alert_eligible=True))], camera="porch")
    with store._connect() as conn:
        conn.executemany("insert into scene_alert_dirty_events values(?)",
                         [(first["id"],), (second["id"],), (third["id"],)])
    poisoned = {first["id"], third["id"]}
    rebuild = store._scene_refresh_alerts

    def failing(conn, event_id):
        if event_id in poisoned:
            raise ValueError("corrupt decision")
        return rebuild(conn, event_id)

    monkeypatch.setattr(store, "_scene_refresh_alerts", failing)
    with caplog.at_level("ERROR", logger="survng.app.event_store.scenes"):
        assert store.refresh_dirty_scene_alerts() == 1
    assert dirty(store) == poisoned
    assert store.scene_association_counts()["alert_drain_failures"] == 2
    # Logged once a minute, not once a failure.
    assert len([r for r in caplog.records if "alert rebuild failed" in r.getMessage()]) == 1
    # Passed over: the next polls take neither the writer nor a retry.
    monkeypatch.setattr(store, "_connect", Mock(side_effect=AssertionError("took the writer")))
    assert store.refresh_dirty_scene_alerts() == 0
    monkeypatch.undo()
    assert store.scene_association_counts()["alert_drain_failures"] == 2
    # After the pause they are tried again.
    store._scene_alert_drain_passed.update({event_id: 0.0 for event_id in poisoned})
    assert store.refresh_dirty_scene_alerts() == 2
    assert dirty(store) == set()


def test_a_busy_writer_blames_no_event(tmp_path, monkeypatch):
    store = EventStore(tmp_path)
    event = add(store, [obs(0, **decision(alert_eligible=True))])
    with store._connect() as conn:
        conn.execute("insert into scene_alert_dirty_events values(?)", (event["id"],))
    monkeypatch.setattr(store, "_connect", Mock(side_effect=sqlite3.OperationalError("database is locked")))
    with pytest.raises(sqlite3.OperationalError):
        store.refresh_dirty_scene_alerts()
    monkeypatch.undo()
    assert store._scene_alert_drain_passed == {}
    assert store.scene_association_counts()["alert_drain_failures"] == 0
    assert store.refresh_dirty_scene_alerts() == 1


def test_an_empty_queue_takes_neither_the_lock_nor_the_writer(tmp_path, monkeypatch):
    store = EventStore(tmp_path)
    add(store, [obs(0)])
    assert dirty(store) == set()
    monkeypatch.setattr(store, "_connect", Mock(side_effect=AssertionError("took the writer")))
    monkeypatch.setattr(store, "_lock", Mock(__enter__=Mock(side_effect=AssertionError("took the lock"))))
    assert store.refresh_dirty_scene_alerts() == 0


def test_the_projection_worker_drains_after_pending_context():
    events = Mock()
    events.pending_evidence_updates.return_value = []
    projection = EvidenceProjection(events, lambda: SimpleNamespace(config=SimpleNamespace(enabled=False)),
                                    Mock(), Mock())
    projection.run_once()
    calls = [call[0] for call in events.mock_calls]
    assert calls.index("refresh_dirty_scene_alerts") == calls.index("project_pending_scene_context") + 1
    # A failing drain is logged and does not stop the batch.
    events.reset_mock()
    events.refresh_dirty_scene_alerts.side_effect = RuntimeError("database is locked")
    projection.run_once()
    assert events.pending_evidence_updates.called


def notifying_outcomes(store, event_id):
    payload = json.loads(stored(store, event_id))
    subjects = [item for item in payload["objects"] if not item.get("retrospective")]
    subjects += payload.get("live_superseded_objects") or []
    return {json.dumps({key: item[key] for key in ("eligible", "reasons", "zones")}, sort_keys=True)
            for item in subjects}


def alert_enabled(store, event, *, exclude_motion=False):
    """The notifier's rule on the page's decisions, visibility and fallback included."""
    manager = SimpleNamespace(config=SimpleNamespace(
        cameras=[], integration_notifications=SimpleNamespace(exclude_motion=exclude_motion)))
    page = incident(store, event)
    decision = next(item for item in page["alert_decisions"] if item["event_id"] == event["id"])
    return AppManager._scene_alert_enabled(manager, decision, {"kind": "object", "events": []})


def retrospective(store, second, x=10):
    with store._lock, store._connect() as conn:
        conn.execute("begin immediate")
        observation, _ = sighting(store, second, x)
        conn.execute("insert into scene_retrospective_decisions select id from scene_observation_decisions "
                     "where observation_id=? and source='explicit'", (observation,))
        conn.execute("delete from scene_alert_state")
        for (event_id,) in conn.execute("select id from events").fetchall():
            store._scene_refresh_alerts(conn, event_id)


@pytest.mark.parametrize("case", ["explicit_against_legacy", "retrospective_explicit_with_live_legacy",
                                  "legacy_on_both_sides", "explicit_on_both_sides"])
def test_a_join_never_raises_the_stored_notifying_set(tmp_path, case):
    store = EventStore(tmp_path)
    left, top = legacy(0, "recorded:A", 10, True)
    if case == "explicit_against_legacy":
        observations, tops = [left, obs(5, "recorded:B", x=70, **decision(alert_eligible=False))], [top]
    elif case == "retrospective_explicit_with_live_legacy":
        observations, tops = [left, obs(5, "recorded:B", x=70, **decision(alert_eligible=True))], [top]
    elif case == "legacy_on_both_sides":
        right, other = legacy(5, "recorded:B", 70, False)
        observations, tops = [left, right], [top, other]
    else:
        observations, tops = [obs(0, "recorded:A", **decision(alert_eligible=True)),
                              obs(5, "recorded:B", x=70, **decision(alert_eligible=False))], []
    event = add(store, observations, top=tops)
    if case == "retrospective_explicit_with_live_legacy":
        retrospective(store, 5, 70)
    left, right = subject_at(store, 0), subject_at(store, 5, 70)
    assert left != right
    before, enabled = notifying_outcomes(store, event["id"]), alert_enabled(store, event)
    assert join(store, left, right) is True
    store.refresh_dirty_scene_alerts()
    assert notifying_outcomes(store, event["id"]) <= before
    assert alert_enabled(store, event) <= enabled


def test_known_case_a_join_raises_through_the_visible_filter_and_the_fallback(tmp_path):
    # Pre-existing and outside this slice: the joined subject's entry carries
    # its latest sighting, here one below the display threshold, so the page
    # drops the only decision and the notifier falls back to the motion
    # setting. A fix for this follow-up changes this test.
    store = EventStore(tmp_path)
    blocked = decision(alert_eligible=False, alert_reasons=["outside_incident_zone"])
    event = add(store, [obs(0, "recorded:A", **blocked),
                        obs(5, "recorded:B", x=70, confidence=.3, confidence_threshold=.5, **blocked)])
    left, right = subject_at(store, 0), subject_at(store, 5, 70)
    assert alert_enabled(store, event) is False
    assert join(store, left, right) is True
    store.refresh_dirty_scene_alerts()
    assert alert_enabled(store, event) is True


def test_operator_separate_may_raise_eligibility_and_says_so_at_once(tmp_path):
    # Questions 12 (a) and 14 (a): the explicit refusal supersedes the legacy
    # outcome while both are one subject; separated, the legacy outcome stands.
    store = EventStore(tmp_path)
    eligible, top = legacy(0, None, 10, True)
    event = add(store, [eligible, obs(1, None, x=10, **decision(alert_eligible=False,
                                                                 alert_reasons=["outside_incident_zone"]))],
                top=[top])
    subject = subject_at(store, 0)
    assert subject_at(store, 1) == subject
    assert alert_enabled(store, event, exclude_motion=True) is False
    current = incident(store, event)
    with store._connect() as conn:
        conn.execute("delete from scene_notification_outbox")
    page = store.correct_scene_incident(current["id"], current["revision"],
                                        {"operation": "separate", "observation_ids": [sighting(store, 0)[0]]})
    decision_now = next(item for item in page["alert_decisions"] if item["event_id"] == event["id"])
    assert any(item["eligible"] for item in decision_now["objects"])
    assert query(store, "select incident_id,revision from scene_notification_outbox") == [(current["id"], page["revision"])]
    notification = store.scene_pending_notifications()
    assert len(notification) == 1 and notification[0]["revision"] == page["revision"]
    # The notifier's rule on the snapshot built from that marker allows it.
    payload = notification[0]["payload"]
    built = next(item for item in payload["alert_decisions"] if item["event_id"] == event["id"])
    manager = SimpleNamespace(config=SimpleNamespace(
        cameras=[], integration_notifications=SimpleNamespace(exclude_motion=True)))
    assert AppManager._scene_alert_enabled(manager, built, payload) is True
    assert_audit_clean(store)


@pytest.mark.parametrize("operation", ["associate", "separate", "split", "label"])
def test_every_correction_refreshes_its_incidents_queued_events(tmp_path, operation):
    store = EventStore(tmp_path)
    event = add(store, [obs(t) for t in (0, 1, 2, 3)])
    other = add(store, [obs(0, x=70)], camera="yard")
    first = subject_at(store, 0)
    target = new_subject(store, first)
    move(store, [sighting(store, 3)[0]], target)
    current, merged = incident(store, event), incident(store, other)
    current = store.correct_scene_incident(current["id"], current["revision"], {
        "operation": "merge", "incident_ids": [merged["id"]], "expected_revisions": {merged["id"]: merged["revision"]}})
    assert dirty(store) == set()
    move(store, [sighting(store, 2)[0]], target)
    with store._connect() as conn:
        conn.execute("insert or ignore into scene_alert_dirty_events values(?)", (other["id"],))
    assert dirty(store) == {event["id"], other["id"]}
    correction = {
        "associate": {"operation": "associate", "object_ids": [first, target]},
        "separate": {"operation": "separate", "observation_ids": [sighting(store, 1)[0]]},
        "split": {"operation": "split", "episode_ids": [query(store, "select id from scene_episodes where camera_id='yard'")[0][0]]},
        "label": {"operation": "label", "object_id": first, "label": "dog"},
    }[operation]
    store.correct_scene_incident(current["id"], current["revision"], correction)
    assert_audit_clean(store)


def test_operator_associate_keeps_its_validation(tmp_path):
    store = EventStore(tmp_path)
    event = add(store, [obs(t) for t in (0, 1)])
    add(store, [obs(0, x=70)], camera="yard")
    current = incident(store, event)
    with pytest.raises(ValueError, match="at least two objects"):
        store.correct_scene_incident(current["id"], current["revision"], {
            "operation": "associate", "object_ids": [subject_at(store, 0), subject_at(store, 0, 70, "yard")]})


def test_operator_associate_corrects_an_embedding_stored_under_the_wrong_subject(tmp_path):
    # Three subjects seen apart at one instant. An embedding of T's sighting
    # stored under S (as the pre-slice-2 backfill race could leave it) takes
    # T when S is associated, instead of following S.
    store = EventStore(tmp_path)
    event = add(store, [obs(t, key, x) for t in (0, 1) for key, x in (("recorded:R", 10), ("recorded:S", 40),
                                                                      ("recorded:T", 70))])
    r, s, t = (subject_at(store, 0, x) for x in (10, 40, 70))
    assert len({r, s, t}) == 3
    index = AppearanceIndex(store.db_path)
    index.append_event(event["id"], "gate", [
        {"embedding": [1.0, 0.0, 0.0], "model_fingerprint": "f", "model_kind": "person", "label": "person",
         "track_id": 1, "observation_id": sighting(store, 0, 70)[0]}])
    with store._connect() as conn:
        conn.execute("update appearance_embeddings set scene_object_id=?", (s,))
    current = incident(store, event)
    store.correct_scene_incident(current["id"], current["revision"], {"operation": "associate", "object_ids": [r, s]})
    assert query(store, "select scene_object_id from appearance_embeddings") == [(t,)]
    assert_audit_clean(store)


def test_operator_separate_keeps_todays_aliases(tmp_path):
    # A key whose sightings end in two subjects loses its alias; one wholly
    # in a subject keeps it. Nothing is demoted.
    store = EventStore(tmp_path)
    add(store, [*[obs(t) for t in (0, 1, 2, 3)], *[obs(t, "recorded:S", x=70) for t in (0, 1)]])
    first = subject_at(store, 0)
    current = store.list_scene_incidents()[0]
    page = store.scene_incident(incident_id=current["incident_id"])
    store.correct_scene_incident(page["id"], page["revision"], {
        "operation": "separate", "observation_ids": [sighting(store, 3)[0]]})
    assert alias(store, "recorded:R") == [] and demoted(store, "recorded:R") == []
    assert alias(store, "recorded:S") == [(subject_at(store, 0, 70),)]
    assert subject_at(store, 0) == first
    assert_audit_clean(store)


# Classifier ignore marks (question 9).

def with_classifiers(store, *ids):
    with store._connect() as conn:
        for classifier in ids:
            conn.execute("insert into object_classifiers(id,key,name,labels_json,noun,other_prompts_json,background,"
                         "updated_at) values(?,?,?,'[\"person\"]','person','[]','','now')",
                         (classifier, f"c{classifier}", f"C{classifier}"))


def ignore(store, classifier, subject):
    with store._connect() as conn:
        conn.execute("insert into object_classifier_ignored values(?,?,'now')", (classifier, subject))


def marks(store):
    return sorted(query(store, "select classifier_id,object_id from object_classifier_ignored where classifier_id>100"))


def test_a_join_unites_ignore_marks_except_where_the_subject_now_has_a_tag(tmp_path):
    store, event, first, target = split(tmp_path)
    with_classifiers(store, 101, 102, 103)
    ignore(store, 101, target)
    ignore(store, 102, first)
    ignore(store, 102, target)
    ignore(store, 103, target)
    with store._connect() as conn:
        # A tag on the retained subject answers classifier 103.
        conn.execute("insert into object_classifier_samples(classifier_id,class_key,observation_id,camera_id,"
                     "captured_epoch,model_fingerprint,preprocessing_fingerprint,embedding_blob,created_at) "
                     "values(103,'ups',?,'gate',?,'m','p',x'00','now')", (sighting(store, 0)[0], BASE))
    assert join(store, first, target) is True
    assert marks(store) == [(101, first), (102, first)]


def test_a_move_leaves_ignore_marks_with_the_source(tmp_path):
    store = EventStore(tmp_path)
    add(store, [obs(t) for t in (0, 1, 2, 3)])
    with_classifiers(store, 101)
    first = subject_at(store, 0)
    ignore(store, 101, first)
    target = new_subject(store, first)
    move(store, [sighting(store, 3)[0]], target)
    assert marks(store) == [(101, first)]


def test_operator_associate_unites_ignore_marks(tmp_path):
    store, event, first, target = split(tmp_path)
    with_classifiers(store, 101)
    ignore(store, 101, target)
    current = incident(store, event)
    store.correct_scene_incident(current["id"], current["revision"],
                                 {"operation": "associate", "object_ids": [first, target]})
    assert marks(store) == [(101, first)]


# Embeddings.

def test_a_backfill_insert_after_a_move_takes_the_observations_current_subject(tmp_path):
    store = EventStore(tmp_path)
    add(store, [obs(t) for t in (0, 1, 2, 3)])
    index = AppearanceIndex(store.db_path)
    first = subject_at(store, 0)
    moved_id = sighting(store, 3)[0]
    target = new_subject(store, first)
    move(store, [moved_id], target)
    # The backfill read the subject before the move.
    record = {"embedding": [0.0, 1.0], "model_fingerprint": "f", "model_kind": "person", "label": "person",
              "observation_id": moved_id, "scene_object_id": first}
    index.append_event(1, "gate", [{**record, "track_id": 1}])
    index.replace_event(1, "gate", [{**record, "track_id": 2}, {**record, "track_id": 3, "observation_id": ""}])
    assert sorted(query(store, "select track_id,scene_object_id from appearance_embeddings")) == [
        (1, target), (2, target), (3, first)]


def test_the_index_alone_still_takes_the_subject_it_is_given(tmp_path):
    with sqlite3.connect(tmp_path / "alone.sqlite3") as conn:
        conn.execute("create table events(id integer primary key)")
        conn.execute("insert into events values(1)")
    index = AppearanceIndex(tmp_path / "alone.sqlite3")
    index.append_event(1, "gate", [{"embedding": [1.0, 0.0], "model_fingerprint": "f", "model_kind": "person",
                                    "label": "person", "track_id": 1, "observation_id": "o", "scene_object_id": "s"}])
    with sqlite3.connect(tmp_path / "alone.sqlite3") as conn:
        assert conn.execute("select scene_object_id from appearance_embeddings").fetchall() == [("s",)]


# Query plans of the new statements.

def plan(store, sql, parameters):
    with store._connect() as conn:
        return " ".join(row[3] for row in conn.execute("explain query plan " + sql, parameters))


@pytest.mark.parametrize("sql,parameters,expected", [
    (JOIN_SUBJECT_DEMOTED_KEYS_SQL, ("a",), ["INDEX scene_observation_object", "d USING PRIMARY KEY"]),
    (KEY_SUBJECTS_SQL, ("e", '["a","b"]'), ["INDEX scene_observation_episode (episode_id=?)"]),
    (UNITED_MARKS_TAGGED_SQL, ("a", "a"), ["INDEX scene_observation_object", "INDEX object_classifier_samples_observation"]),
    ("select 1 from object_classifier_ignored where object_id in (?,?) limit 1", ("a", "b"),
     ["INDEX object_classifier_ignored_object"]),
    ("insert or ignore into object_classifier_ignored(classifier_id,object_id,created_at) "
     "select classifier_id,?,created_at from object_classifier_ignored where object_id=?", ("a", "b"),
     ["INDEX object_classifier_ignored_object"]),
    ("delete from object_classifier_ignored where object_id=?", ("a",), ["INDEX object_classifier_ignored_object"]),
    ("select track_key from scene_demoted_track_keys where episode_id=?", ("e",), ["PRIMARY KEY (episode_id=?)"]),
    (INCIDENT_DIRTY_EVENTS_SQL, ("i",), ["INDEX scene_episode_incident", "INDEX scene_members_episode",
                                         "d USING INTEGER PRIMARY KEY"]),
    ("select p.incident_id from scene_event_membership m join scene_episodes p on p.id=m.episode_id "
     "where m.event_id=?", (1,), ["m USING INTEGER PRIMARY KEY"]),
    ("select episode_id,track_key from scene_track_aliases where object_id in (?,?)", ("a", "b"),
     ["INDEX scene_track_alias_object"]),
])
def test_every_new_statement_uses_its_index(tmp_path, sql, parameters, expected):
    found = plan(EventStore(tmp_path), sql, parameters)
    assert all(part in found for part in expected), found
    # Only the queue's oldest-first read walks a table, in key order, and stops at its first row.
    # Walking a JSON argument or a subquery's own result reads no table.
    assert "SCAN" not in re.sub(r"SCAN (json_each VIRTUAL TABLE|\(subquery-\d+\))", "", found)


def test_the_queue_is_read_oldest_first_in_key_order(tmp_path):
    found = plan(EventStore(tmp_path), "select event_id from scene_alert_dirty_events order by event_id limit 1", ())
    assert found == "SCAN scene_alert_dirty_events"
