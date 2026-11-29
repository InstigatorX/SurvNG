from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import sqlite3
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from survng.app.config import CameraConfig
from survng.app.event_store import EventStore
from survng.app.object_tracking_lifecycle import ObjectTrackingLifecycle


def bookmark(store, epoch=1000, camera="gate", *, deferred=True):
    event = store.add_event(
        camera_id=camera, kind="motion",
        created_at=datetime.fromtimestamp(epoch, timezone.utc).isoformat(),
        objects_json=json.dumps([{"label": "person", "confidence": .75,
                                 "incident_eligible": False,
                                 "box": {"x1": 10, "y1": 10, "x2": 30, "y2": 70},
                                 "detection_frame_width": 100, "detection_frame_height": 100}]),
    )
    job = store.enqueue_scene_tracking(event["id"], epoch, epoch + 20, deferred=deferred)
    incident = store.scene_incident(event_id=event["id"])
    return event, job, incident["id"]


def checkpoint(store, job, *, state="complete", cursor=1020, reason="", gaps=()):
    tracking = {"scene_analysis_job": {"episode_id": job["episode_id"], "lease_owner": job["lease_owner"]},
                "state": state, "window_end_epoch": job["end_epoch"],
                "scene_cursor_epoch": cursor,
                "analyzed_through": datetime.fromtimestamp(cursor, timezone.utc).isoformat(),
                "completion_reason": reason, "coverage_gaps": list(gaps)}
    with store._lock, store._connect() as conn:
        conn.execute("begin immediate")
        store._checkpoint_scene_tracking(conn, job["event_id"], tracking)


def test_deferred_bookmark_is_searchable_but_get_never_claims(tmp_path):
    store = EventStore(tmp_path)
    _event, _job, incident_id = bookmark(store)
    assert store.scene_incident(incident_id)["labels"] == ["person"]
    for _ in range(2):
        status = store.incident_analysis_status(incident_id)
        assert status["status"] == "deferred"
        assert status["remaining"] == 1
        assert status["episodes"][0]["camera_id"] == "gate"
        assert store.claim_scene_tracking("gate", "worker") is None


def test_default_eager_admission_and_migration_defaults(tmp_path):
    store = EventStore(tmp_path)
    _event, job, _incident = bookmark(store, deferred=False)
    assert job["admission"] == "automatic"
    assert store.claim_scene_tracking("gate", "worker") is not None


def test_pretrial_job_schema_migrates_without_admitting_or_deferring_work():
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute("""create table scene_analysis_jobs (
            episode_id text primary key,event_id integer,camera_id text,event_epoch real,
            start_epoch real,end_epoch real,cursor_epoch real,state text default 'queued',
            lease_owner text default '',lease_expires real default 0,retry_at real default 0,
            attempts integer default 0,last_error text default '')""")
        conn.execute("insert into scene_analysis_jobs(episode_id,camera_id,state) values('old','gate','queued')")
        EventStore._init_scene_tracking_schema(conn)
        assert conn.execute("select state,admission,requested_until,request_end_epoch from scene_analysis_jobs").fetchone() == (
            "queued", "automatic", 0, None,
        )
    finally:
        conn.close()


def test_concurrent_viewers_share_job_and_completed_results(tmp_path):
    store = EventStore(tmp_path)
    _event, _job, incident = bookmark(store)
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: store.request_incident_analysis(incident), range(8)))
    assert all(result["status"] == "queued" for result in results)
    job = store.claim_scene_tracking("gate", "worker")
    assert store.claim_scene_tracking("gate", "other") is None
    assert store.is_demand_scene_tracking({"episode_id": job["episode_id"], "lease_owner": "worker"})
    assert not store.is_demand_scene_tracking({"episode_id": job["episode_id"], "lease_owner": "other"})
    checkpoint(store, job)
    assert store.request_incident_analysis(incident)["status"] == "complete"
    assert store.claim_scene_tracking("gate", "again") is None
    with store._connect() as conn:
        assert conn.execute("select count(*) from scene_analysis_jobs").fetchone()[0] == 1


def test_global_demand_cap_does_not_reduce_automatic_capacity(tmp_path):
    store = EventStore(tmp_path)
    _, _, first = bookmark(store)
    _, _, second = bookmark(store, camera="drive")
    bookmark(store, camera="porch", deferred=False)
    store.request_incident_analysis(first)
    store.request_incident_analysis(second)
    first_job = store.claim_scene_tracking("gate", "one")
    assert store.claim_scene_tracking("drive", "two") is None
    assert store.claim_scene_tracking("porch", "automatic") is not None
    checkpoint(store, first_job)
    assert store.claim_scene_tracking("drive", "two") is not None


def test_view_expiry_stops_next_chunk_but_retains_cursor(tmp_path, monkeypatch):
    now = [2000.0]
    monkeypatch.setattr("survng.app.event_store.scene_tracking.time.time", lambda: now[0])
    store = EventStore(tmp_path)
    _, _, incident = bookmark(store)
    store.request_incident_analysis(incident)
    job = store.claim_scene_tracking("gate", "one")
    now[0] += 61
    checkpoint(store, job, state="interrupted", cursor=1005, reason="processing_budget_exhausted")
    assert store.incident_analysis_status(incident)["status"] == "deferred"
    assert store.claim_scene_tracking("gate", "two") is None
    store.request_incident_analysis(incident)
    resumed = store.claim_scene_tracking("gate", "two")
    assert resumed["cursor_epoch"] == 1005


def test_queued_expiry_and_crash_recovery_are_lease_safe(tmp_path, monkeypatch):
    now = [2000.0]
    monkeypatch.setattr("survng.app.event_store.scene_tracking.time.time", lambda: now[0])
    store = EventStore(tmp_path)
    _, _, incident = bookmark(store)
    store.request_incident_analysis(incident)
    now[0] += 61
    assert store.claim_scene_tracking("gate", "expired") is None
    store.request_incident_analysis(incident)
    job = store.claim_scene_tracking("gate", "crashed")
    now[0] += 61
    restarted = EventStore(tmp_path)
    restarted.request_incident_analysis(incident)
    recovered = restarted.claim_scene_tracking("gate", "restarted")
    assert recovered["episode_id"] == job["episode_id"]
    assert recovered["lease_owner"] == "restarted"
    assert not restarted.is_demand_scene_tracking({"episode_id": job["episode_id"], "lease_owner": "crashed"})


def test_active_extension_does_not_expand_inflight_request(tmp_path):
    store = EventStore(tmp_path)
    event, original, incident = bookmark(store)
    store.request_incident_analysis(incident)
    job = store.claim_scene_tracking("gate", "worker")
    store.enqueue_scene_tracking(event["id"], 1000, 1040, deferred=True)
    store.request_incident_analysis(incident)
    with store._connect() as conn:
        row = conn.execute("select * from scene_analysis_jobs").fetchone()
        assert row["request_end_epoch"] == 1020
        conn.execute("update scene_episodes set last_activity_epoch=1100")
    checkpoint(store, job)
    assert store.incident_analysis_status(incident)["status"] == "deferred"
    store.request_incident_analysis(incident)
    next_job = store.claim_scene_tracking("gate", "next")
    assert next_job["end_epoch"] == 1040
    assert next_job["cursor_epoch"] == 1020
    assert next_job["episode_id"] == original["episode_id"]


def test_incomplete_terminal_results_are_not_retried_on_every_open(tmp_path):
    store = EventStore(tmp_path)
    _, _, incident = bookmark(store)
    store.request_incident_analysis(incident)
    job = store.claim_scene_tracking("gate", "worker")
    checkpoint(store, job, gaps=[{"start_epoch": 1005, "end_epoch": 1010, "reason": "missing_recording"}])
    assert store.request_incident_analysis(incident)["status"] == "partial"
    assert store.claim_scene_tracking("gate", "again") is None


def test_disabling_trial_does_not_release_deferred_backlog(tmp_path):
    store = EventStore(tmp_path)
    event, _, incident = bookmark(store)
    store.enqueue_scene_tracking(event["id"], 1000, 1040)
    assert store.incident_analysis_status(incident)["status"] == "deferred"
    assert store.claim_scene_tracking("gate", "worker") is None


def test_request_resolves_alias_and_rejects_unknown(tmp_path):
    store = EventStore(tmp_path)
    event, _, incident = bookmark(store)
    alias = f"incident-gate-{event['id']}"
    assert store.request_incident_analysis(alias) == store.incident_analysis_status(incident)
    with pytest.raises(KeyError):
        store.incident_analysis_status("not-found")
    with pytest.raises(KeyError):
        store.request_incident_analysis("not-found")


def test_merged_incident_renews_at_most_eight_outstanding_episodes(tmp_path):
    store = EventStore(tmp_path)
    incidents = [bookmark(store, 1000 + index * 1000)[2] for index in range(11)]
    root = store.scene_incident(incidents[0])
    store.correct_scene_incident(root["id"], root["revision"], {
        "operation": "merge", "incident_ids": incidents[1:],
        "expected_revisions": {key: store.scene_incident(key)["revision"] for key in incidents[1:]},
    })
    for _ in range(3):
        status = store.request_incident_analysis(incidents[-1])
        assert sum(episode["status"] == "queued" for episode in status["episodes"]) == 8
        assert status["remaining"] == 3


def test_automatic_work_is_claimed_before_demand_on_same_camera(tmp_path):
    store = EventStore(tmp_path)
    _, _, deferred = bookmark(store)
    _, automatic, _ = bookmark(store, 2000, deferred=False)
    store.request_incident_analysis(deferred)
    claimed = store.claim_scene_tracking("gate", "worker")
    assert claimed["episode_id"] == automatic["episode_id"]


def test_request_camera_allowlist_does_not_queue_unavailable_camera(tmp_path):
    store = EventStore(tmp_path)
    _, _, first = bookmark(store)
    _, _, second = bookmark(store, camera="drive")
    root = store.scene_incident(first)
    store.correct_scene_incident(first, root["revision"], {
        "operation": "merge", "incident_ids": [second],
        "expected_revisions": {second: store.scene_incident(second)["revision"]},
    })
    status = store.request_incident_analysis(first, camera_ids={"drive"})
    assert {episode["camera_id"]: episode["status"] for episode in status["episodes"]} == {
        "gate": "deferred", "drive": "queued",
    }


def test_expired_unavailable_camera_requests_do_not_block_eligible_episodes(tmp_path, monkeypatch):
    now = [20000.0]
    monkeypatch.setattr("survng.app.event_store.scene_tracking.time.time", lambda: now[0])
    store = EventStore(tmp_path)
    incidents = [bookmark(store, 1000 + index * 1000, "gate" if index < 8 else "drive")[2]
                 for index in range(9)]
    root = store.scene_incident(incidents[0])
    store.correct_scene_incident(root["id"], root["revision"], {
        "operation": "merge", "incident_ids": incidents[1:],
        "expected_revisions": {key: store.scene_incident(key)["revision"] for key in incidents[1:]},
    })
    store.request_incident_analysis(root["id"])
    now[0] += 61
    status = store.request_incident_analysis(root["id"], camera_ids={"drive"})
    assert next(episode for episode in status["episodes"] if episode["camera_id"] == "drive")["status"] == "queued"


def test_long_demand_lease_is_not_shortened_by_progress(tmp_path, monkeypatch):
    now = [2000.0]
    monkeypatch.setattr("survng.app.event_store.scene_tracking.time.time", lambda: now[0])
    store = EventStore(tmp_path)
    _, _, first = bookmark(store)
    _, _, second = bookmark(store, camera="drive")
    store.request_incident_analysis(first)
    store.request_incident_analysis(second)
    job = store.claim_scene_tracking("gate", "slow", demand_lease_seconds=340)
    checkpoint(store, job, state="active", cursor=1005)
    now[0] += 61
    store.request_incident_analysis(second)
    assert store.claim_scene_tracking("drive", "must-wait") is None
    with store._connect() as conn:
        assert conn.execute("select lease_expires from scene_analysis_jobs where episode_id=?",
                            (job["episode_id"],)).fetchone()[0] == 2340


def test_failed_demand_is_terminal_and_identified_as_unavailable(tmp_path):
    store = EventStore(tmp_path)
    _, _, incident = bookmark(store)
    store.request_incident_analysis(incident)
    job = store.claim_scene_tracking("gate", "worker")
    checkpoint(store, job, state="failed", reason="decoder_failed")
    with store._connect() as conn:
        conn.execute("update scene_analysis_jobs set analyzed_epoch=null")
    assert store.request_incident_analysis(incident)["status"] == "unavailable"
    assert store.claim_scene_tracking("gate", "again") is None


def test_on_demand_lifecycle_skips_prewarm_and_preserves_bookmark(tmp_path):
    store = EventStore(tmp_path)
    event, _, incident = bookmark(store)
    session = Mock()
    session.config = SimpleNamespace(enabled=True, analysis_mode="on_demand", max_session_seconds=20)
    session.window_provider = lambda *_: (1000, 1020)
    session.running.return_value = False
    factory, prewarm = Mock(), Mock()
    factory.create.return_value = session
    lifecycle = ObjectTrackingLifecycle(
        camera=CameraConfig(id="gate", name="Gate", stream_url="rtsp://example.invalid/main"),
        factory=factory, frame_provider=Mock(), catchup_frame_provider=Mock(),
        prewarm_frame_provider=prewarm, history=Mock(), accepting=lambda: True,
        lifecycle_lock=threading.RLock(), scene_job_store=store,
    )
    lifecycle._trackable_objects = Mock(return_value=[])
    assert lifecycle.prewarm() is None
    prewarm.assert_not_called()
    assert lifecycle.start_incident(event["id"], datetime.fromtimestamp(1000, timezone.utc), [])
    session.start.assert_not_called()
    assert store.incident_analysis_status(incident)["status"] == "deferred"


def test_detection_off_review_claims_only_requested_saved_evidence(tmp_path):
    store = EventStore(tmp_path)
    _, automatic, _ = bookmark(store, epoch=900, deferred=False)
    _, deferred, incident = bookmark(store, epoch=1100)
    assert store.claim_scene_tracking("gate", "review", demand_only=True) is None
    store.request_incident_analysis(incident)
    job = store.claim_scene_tracking("gate", "review", demand_only=True)
    assert job["episode_id"] == deferred["episode_id"]
    assert job["end_epoch"] <= job["request_end_epoch"]
    checkpoint(store, job, cursor=1120)
    assert store.incident_analysis_status(incident)["status"] == "complete"
    assert store.claim_scene_tracking("gate", "review", demand_only=True) is None
    assert store.claim_scene_tracking("gate", "live")["episode_id"] == automatic["episode_id"]


def test_detection_off_drain_does_not_terminalize_requested_analysis(tmp_path):
    store = EventStore(tmp_path)
    bookmark(store, epoch=900, deferred=False)
    _, deferred, incident = bookmark(store, epoch=1100)
    store.request_incident_analysis(incident)
    assert store.close_scene_tracking("gate", "camera_disabled") == 1
    assert store.incident_analysis_status(incident)["status"] == "queued"
    assert store.claim_scene_tracking("gate", "review", demand_only=True)["episode_id"] == deferred["episode_id"]


def test_detection_off_drain_does_not_truncate_requested_evidence(tmp_path):
    store = EventStore(tmp_path)
    _, _, incident = bookmark(store)
    store.request_incident_analysis(incident)
    job = store.claim_scene_tracking("gate", "drain", end_limit=1010)
    assert job["end_epoch"] == 1020
    assert job["end_limit_epoch"] is None


def test_lapsed_unstarted_demand_returns_to_deferred(tmp_path, monkeypatch):
    now = [20000.0]
    monkeypatch.setattr("survng.app.event_store.scene_tracking.time.time", lambda: now[0])
    store = EventStore(tmp_path)
    _, first_job, first = bookmark(store)
    _, second_job, second = bookmark(store, 3000)
    _, third_job, third = bookmark(store, 5000)

    def state(job):
        with store._connect() as conn:
            return conn.execute("select state from scene_analysis_jobs where episode_id=?",
                                (job["episode_id"],)).fetchone()[0]

    # A viewer clicks through two incidents; neither chunk starts.
    store.request_incident_analysis(first)
    store.request_incident_analysis(second)
    now[0] += 61
    store.request_incident_analysis(third)
    assert (state(first_job), state(second_job), state(third_job)) == ("deferred", "deferred", "queued")
    # Reopening resumes it like any deferred episode.
    assert store.request_incident_analysis(first)["status"] == "queued"
    assert store.claim_scene_tracking("gate", "worker")["episode_id"] == first_job["episode_id"]

    now[0] += 61
    EventStore(tmp_path)  # a restart tidies the ones nobody reopened
    assert state(third_job) == "deferred"



def jobless_view(store, epoch=1000, camera="gate"):
    event = store.add_event(camera_id=camera, kind="motion",
                            created_at=datetime.fromtimestamp(epoch, timezone.utc).isoformat(), objects_json="[]")
    store.settle_scene_incidents()
    return event, store.scene_incident(event_id=event["id"])["id"]


def lifecycle_for(store, **window):
    session = SimpleNamespace(config=SimpleNamespace(enabled=True, max_session_seconds=30, analysis_mode="eager"),
                              window_provider=lambda event_id, event_at: (event_at.timestamp() - 5, event_at.timestamp() + 20))
    factory = Mock()
    factory.create.return_value = session
    return ObjectTrackingLifecycle(
        camera=CameraConfig(id="gate", name="Gate", stream_url="rtsp://example.invalid/main"),
        factory=factory, frame_provider=Mock(), catchup_frame_provider=Mock(),
        prewarm_frame_provider=Mock(), history=Mock(), accepting=lambda: True,
        lifecycle_lock=threading.RLock(), scene_job_store=store,
    )


def test_a_view_that_never_had_a_job_can_be_given_its_first_one(tmp_path):
    store = EventStore(tmp_path)
    event, incident = jobless_view(store)
    status = store.incident_analysis_status(incident)
    assert status["status"] == "unavailable" and status["episodes"][0]["startable"] is True
    assert store.incident_unanalyzed_views(incident) == [
        {"episode_id": status["episodes"][0]["episode_id"], "camera_id": "gate", "event_id": event["id"], "last_activity_epoch": 1000}]
    assert store.incident_unanalyzed_views(incident, camera_ids={"yard"}) == []
    # Asking for analysis alone creates nothing: there is no job to admit.
    assert store.request_incident_analysis(incident)["status"] == "unavailable"
    assert store.claim_scene_tracking("gate", "worker") is None
    # The lifecycle bookmarks it with the window a new incident would get, deferred.
    lifecycle = lifecycle_for(store)
    assert lifecycle.bookmark_scene_view(event["id"], datetime.fromtimestamp(1000, timezone.utc)) is True
    waiting = store.incident_analysis_status(incident)
    assert waiting["status"] == "deferred" and waiting["episodes"][0]["startable"] is False
    assert store.incident_unanalyzed_views(incident) == []
    assert store.claim_scene_tracking("gate", "worker") is None, "deferred until someone asks"
    assert store.request_incident_analysis(incident)["status"] == "queued"
    job = store.claim_scene_tracking("gate", "worker")
    # A single event still gets a real window: five seconds before, at least 45 after.
    assert (job["event_id"], job["admission"], job["start_epoch"], job["end_epoch"]) == (event["id"], "demand", 995, 1045)


def test_work_that_ran_is_never_started_again(tmp_path):
    store = EventStore(tmp_path)
    _, _, incident = bookmark(store)
    store.request_incident_analysis(incident)
    job = store.claim_scene_tracking("gate", "worker")
    checkpoint(store, job, cursor=1012, gaps=[{"start_epoch": 1005, "end_epoch": 1010, "reason": "missing_recording"}])
    status = store.incident_analysis_status(incident)
    assert status["status"] == "partial" and status["episodes"][0]["startable"] is False
    assert store.incident_unanalyzed_views(incident) == []
    # Nor is queued automatic work, or evidence with no recording behind it.
    _, _, pending = bookmark(store, 5000, deferred=False)
    assert store.incident_analysis_status(pending)["episodes"][0]["startable"] is False
    # A bookmark against a view that has a job changes nothing about it.
    with store._connect() as conn:
        before = dict(conn.execute("select * from scene_analysis_jobs where episode_id=?", (job["episode_id"],)).fetchone())
    assert lifecycle_for(store).bookmark_scene_view(job["event_id"], datetime.fromtimestamp(1000, timezone.utc), 1500) is False
    with store._connect() as conn:
        assert dict(conn.execute("select * from scene_analysis_jobs where episode_id=?", (job["episode_id"],)).fetchone()) == before
    _, old = jobless_view(store, 9000, "yard")
    with store._connect() as conn:
        conn.execute("update scene_episodes set coverage_json=json_set(coverage_json,'$.state','historical') "
                     "where incident_id=?", (old,))
    assert store.incident_analysis_status(old)["episodes"][0]["startable"] is False


def test_a_first_job_covers_the_whole_view_not_only_its_first_event(tmp_path):
    store = EventStore(tmp_path)
    first = None
    for at in (1000, 1040, 1080, 1120):
        event = store.add_event(camera_id="gate", kind="motion",
                                created_at=datetime.fromtimestamp(at, timezone.utc).isoformat(), objects_json="[]")
        first = first or event
    store.settle_scene_incidents()
    incident = store.scene_incident(event_id=first["id"])["id"]
    (view,) = store.incident_unanalyzed_views(incident)
    assert (view["event_id"], view["last_activity_epoch"]) == (first["id"], 1120)
    assert lifecycle_for(store).bookmark_scene_view(view["event_id"], datetime.fromtimestamp(1000, timezone.utc), view["last_activity_epoch"])
    store.request_incident_analysis(incident)
    job = store.claim_scene_tracking("gate", "worker")
    assert (job["start_epoch"], job["end_epoch"]) == (995, 1165), "through the last activity plus the quiet boundary"
    checkpoint(store, job, cursor=1165)
    assert store.incident_analysis_status(incident)["status"] == "complete"
    # A view longer than an episode may be analyzed keeps its real end, so a
    # request admits the limit and the rest is reported as cut off, not complete.
    late = store.add_event(camera_id="yard", kind="motion",
                           created_at=datetime.fromtimestamp(5000, timezone.utc).isoformat(), objects_json="[]")
    store.settle_scene_incidents()
    long_view = store.scene_incident(event_id=late["id"])["id"]
    yard = lifecycle_for(store)
    assert yard.bookmark_scene_view(late["id"], datetime.fromtimestamp(5000, timezone.utc), 5000 + 1200)
    store.request_incident_analysis(long_view)
    with store._connect() as conn:
        row = dict(conn.execute("select * from scene_analysis_jobs where event_id=?", (late["id"],)).fetchone())
    assert (row["start_epoch"], row["end_epoch"], row["request_end_epoch"]) == (4995, 6245, 4995 + 900)
    claimed = store.claim_scene_tracking("yard", "worker")
    checkpoint(store, {**claimed, "end_epoch": row["request_end_epoch"]}, cursor=row["request_end_epoch"])
    assert store.incident_analysis_status(long_view)["status"] in {"partial", "unavailable"}
    with store._connect() as conn:
        assert conn.execute("select last_error from scene_analysis_jobs where event_id=?", (late["id"],)).fetchone()[0] == "analysis_window_limit"

def test_an_incident_that_has_not_settled_offers_nothing_to_start(tmp_path):
    store = EventStore(tmp_path)
    event = store.add_event(camera_id="gate", kind="motion",
                            created_at=datetime.fromtimestamp(1000, timezone.utc).isoformat(), objects_json="[]")
    incident = store.scene_incident(event_id=event["id"])["id"]
    # Still active: the live path owns making this view's job.
    assert store.incident_analysis_status(incident)["episodes"][0]["startable"] is False
    assert store.incident_unanalyzed_views(incident) == []
    store.settle_scene_incidents()
    assert store.incident_analysis_status(incident)["episodes"][0]["startable"] is True
    # Settled, but a trigger could still join this view inside the quiet boundary.
    with store._connect() as conn:
        conn.execute("update scene_episodes set last_activity_epoch=?", (time.time() - 10,))
    assert store.incident_unanalyzed_views(incident) == []
    with store._connect() as conn:
        conn.execute("update scene_episodes set last_activity_epoch=1000")
        conn.execute("update scene_incidents set state='unconfirmed'")
    assert store.incident_unanalyzed_views(incident) == []
