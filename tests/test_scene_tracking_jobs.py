from datetime import datetime, timezone
import json
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest

from survng.app.config import CameraConfig, ObjectTrackingConfig
from survng.app.event_store import EventStore
from survng.app.object_tracking import ObjectTrackingSession


def person():
    return {"label": "person", "confidence": .75, "incident_eligible": False,
            "box": {"x1": 10, "y1": 10, "x2": 30, "y2": 70},
            "detection_frame_width": 100, "detection_frame_height": 100}


def create_event(store, epoch):
    return store.add_event(camera_id="gate", kind="motion",
                           created_at=datetime.fromtimestamp(epoch, timezone.utc).isoformat(),
                           objects_json=json.dumps([person()]))


def make_session(store, *, interrupt_after_first=False, limiter=None, requests=None, observations=None):
    frame = np.zeros((100, 100, 3), dtype=np.uint8)
    requests = requests if requests is not None else []

    def frames(start, end, fps, width, *, after_epoch=None):
        requests.append((start, end, after_epoch))
        return [(epoch, frame) for epoch in (1000,1000.5,1001,1001.5,1002)
                if start <= epoch <= end]

    def update(event_id, payload, objects):
        result = store.update_object_tracking(event_id, payload, objects)
        if interrupt_after_first and payload["frames_processed"] == 1:
            session._deadline = time.monotonic() - 1
        return result

    session = ObjectTrackingSession(
        camera=CameraConfig(id="gate", name="Gate", stream_url="rtsp://example.invalid/main"),
        config=ObjectTrackingConfig(capacity_wait_seconds=0, persist_interval_seconds=0),
        detector=SimpleNamespace(config=SimpleNamespace(confidence_threshold=.45, require_incident_zone=False),
                                 detect=lambda *_args, **_kwargs: observations if observations is not None else [person()]),
        frame_provider=lambda: None, catchup_frame_provider=frames,
        update_event=update, publisher=None, limiter=limiter or threading.BoundedSemaphore(1),
    )
    session.set_accepting(True)
    return session


def run_job(session, job, owner, *, resume=None):
    assert session.start(job["event_id"], datetime.fromtimestamp(job["event_epoch"], timezone.utc),
                         [], None, recorded_window=(job["start_epoch"],job["end_epoch"]),
                         resume_after=job["cursor_epoch"],
                         scene_analysis_job={"episode_id":job["episode_id"],"lease_owner":owner,
                                             "analyzed_through_epoch":job.get("analyzed_epoch")},
                         scene_track_resume=resume)
    try:
        assert session.wait_stopped(3)
    finally:
        session.stop()


@pytest.mark.parametrize(("state", "gap", "analysis", "coverage_state", "reason"), [
    ("complete", False, "complete", "sampled", "complete"),
    ("complete", True, "partial", "incomplete", "recording gaps"),
    ("failed", False, "partial", "incomplete", "decode_failed"),
    ("interrupted", False, "queued", "incomplete", "processing_budget_exhausted"),
])
def test_demand_checkpoint_reconciles_episode_coverage(tmp_path, state, gap, analysis, coverage_state, reason):
    store = EventStore(tmp_path)
    event = create_event(store, 1000)
    store.enqueue_scene_tracking(event["id"], 1000, 1020, deferred=True)
    incident = store.scene_incident(event_id=event["id"])["id"]
    store.request_incident_analysis(incident)
    job = store.claim_scene_tracking("gate", "viewer")
    lease = {"episode_id": job["episode_id"], "lease_owner": "viewer"}
    gaps = [{"start_epoch": 1001, "end_epoch": 1002, "reason": "decode_failed"}] if gap else []
    store.update_object_tracking(event["id"], {
        "scene_analysis_job": lease, "state": "active", "coverage_gaps": gaps,
    })
    # A finite window can finish between frames. Earlier gaps may be absent
    # from the last update, but must survive the checkpoint.
    through = datetime.fromtimestamp(1019.75, timezone.utc).isoformat()
    store.update_object_tracking(event["id"], {
        "scene_analysis_job": lease, "state": state, "window_end_epoch": 1020,
        "analyzed_through": through, "completion_reason": "tracking_window_complete" if state == "complete" else reason,
    })
    assert store.incident_analysis_status(incident)["status"] == analysis
    scene = store.scene_incident(incident)
    assert scene["coverage"]["state"] == coverage_state
    assert scene["episodes"][0]["coverage"] == {
        "state": coverage_state, "reason": reason, "gaps": gaps, "analyzed_through": through,
    }


@pytest.mark.parametrize(("demand", "status", "reason"), [
    (False, "queued", "recorded analysis queued"),
    (True, "deferred", "recorded analysis deferred until viewed"),
])
def test_completed_chunk_does_not_close_extended_coverage(tmp_path, demand, status, reason):
    store = EventStore(tmp_path)
    event = create_event(store, 1000)
    store.enqueue_scene_tracking(event["id"], 1000, 1020, deferred=demand)
    incident = store.scene_incident(event_id=event["id"])["id"]
    if demand:
        store.request_incident_analysis(incident)
    job = store.claim_scene_tracking("gate", "worker")
    store.enqueue_scene_tracking(event["id"], 1000, 1040, deferred=demand)
    store.update_object_tracking(event["id"], {
        "scene_analysis_job": {"episode_id": job["episode_id"], "lease_owner": "worker"},
        "state": "complete", "window_end_epoch": 1020, "completion_reason": "tracking_window_complete",
        "analyzed_through": datetime.fromtimestamp(1020, timezone.utc).isoformat(),
    })
    assert store.incident_analysis_status(incident)["status"] == status
    coverage = store.scene_incident(incident)["episodes"][0]["coverage"]
    assert coverage["state"] == "incomplete"
    assert coverage["reason"] == reason
    # A later projection reads the durable job reason again.
    with store._connect() as conn:
        row = conn.execute("select last_error from scene_analysis_jobs where episode_id=?", (job["episode_id"],)).fetchone()
        assert row["last_error"] == reason


def test_processing_budget_cursor_survives_restart_and_resumes_exclusively(tmp_path):
    store = EventStore(tmp_path)
    event = create_event(store, 1000)
    queued = store.enqueue_scene_tracking(event["id"], 1000, 1002)
    first = store.claim_scene_tracking("gate", "worker-one")
    run_job(make_session(store, interrupt_after_first=True), first, "worker-one")
    restarted = EventStore(tmp_path)
    resumed = restarted.claim_scene_tracking("gate", "worker-two")
    assert resumed["episode_id"] == queued["episode_id"]
    assert resumed["cursor_epoch"] == 1000
    requests = []
    run_job(make_session(restarted, requests=requests), resumed, "worker-two")
    assert requests[0][2] == 1000
    assert requests[0][0] > 1000
    assert restarted.claim_scene_tracking("gate", "worker-three") is None
    with restarted._connect() as conn:
        final = conn.execute("select * from scene_analysis_jobs").fetchone()
        assert final["state"] == "complete"
        assert final["cursor_epoch"] == 1002
        times = [row[0] for row in conn.execute("select distinct captured_epoch from scene_observations "
                                               "where captured_epoch between 1000 and 1002 order by captured_epoch")]
    assert times == [1000,1000.5,1001,1001.5,1002]


def test_capacity_saturation_retains_job_for_later_claim(tmp_path):
    store = EventStore(tmp_path)
    event = create_event(store, 1000)
    store.enqueue_scene_tracking(event["id"], 1000, 1002)
    job = store.claim_scene_tracking("gate", "capacity-worker")
    limiter = threading.BoundedSemaphore(1)
    assert limiter.acquire(blocking=False)
    run_job(make_session(store, limiter=limiter), job, "capacity-worker")
    with store._connect() as conn:
        persisted = conn.execute("select * from scene_analysis_jobs").fetchone()
        assert persisted["state"] == "queued"
        assert persisted["cursor_epoch"] is None
        assert persisted["last_error"] == "tracking_capacity"
        conn.execute("update scene_analysis_jobs set retry_at=0")
    limiter.release()
    resumed = store.claim_scene_tracking("gate", "available-worker")
    run_job(make_session(store, limiter=limiter), resumed, "available-worker")
    assert store.claim_scene_tracking("gate", "finished") is None


def test_capacity_skip_keeps_the_tracks_already_saved(tmp_path):
    store = EventStore(tmp_path)
    event = create_event(store, 1000)
    store.enqueue_scene_tracking(event["id"], 1000, 1002)
    first = make_session(store)

    def update(event_id, payload, objects):
        result = store.update_object_tracking(event_id, payload, objects)
        if payload["frames_processed"] >= 3:
            first._deadline = time.monotonic() - 1
        return result

    first.update_event = update
    run_job(first, store.claim_scene_tracking("gate", "first"), "first")
    saved = _saved_tracking(store, event["id"])
    resume = store.scene_track_resume(event["id"])
    assert len(saved["tracks"][0]["box_history"]) == 3

    limiter = threading.BoundedSemaphore(1)
    assert limiter.acquire(blocking=False)
    run_job(make_session(store, limiter=limiter), store.claim_scene_tracking("gate", "busy"), "busy", resume=resume)
    skipped = _saved_tracking(store, event["id"])
    assert skipped["state"] == "skipped_capacity"
    assert skipped["coverage_interruption"] == "tracking_capacity"
    for key in ("tracks", "scene_track_resume", "analyzed_from", "analyzed_through", "updated_at"):
        assert skipped[key] == saved[key]
    assert store.scene_track_resume(event["id"]) == resume
    with store._connect() as conn:
        job = conn.execute("select * from scene_analysis_jobs").fetchone()
        assert (job["state"], job["last_error"], job["cursor_epoch"]) == ("queued", "tracking_capacity", 1001)
        conn.execute("update scene_analysis_jobs set retry_at=0")

    limiter.release()
    last = store.claim_scene_tracking("gate", "last")
    run_job(make_session(store, limiter=limiter), last, "last", resume=store.scene_track_resume(event["id"]))
    final = _saved_tracking(store, event["id"])
    assert final["state"] == "complete"
    history = [sample[0] for track in final["tracks"] for sample in track["box_history"]]
    assert history == [1000, 1000.5, 1001, 1001.5, 1002]
    keys, _states = _track_keys(store)
    assert len(set(keys)) == 1


@pytest.mark.parametrize("broken", ["tracker", "detector"])
def test_failed_run_keeps_the_tracks_already_saved(tmp_path, broken):
    store = EventStore(tmp_path)
    event = create_event(store, 1000)
    store.enqueue_scene_tracking(event["id"], 1000, 1002)
    first = make_session(store)

    def update(event_id, payload, objects):
        result = store.update_object_tracking(event_id, payload, objects)
        if payload["frames_processed"] >= 3:
            first._deadline = time.monotonic() - 1
        return result

    first.update_event = update
    run_job(first, store.claim_scene_tracking("gate", "first"), "first")
    saved = _saved_tracking(store, event["id"])

    second = make_session(store)
    if broken == "tracker":
        second.tracker_registry = Mock(create=Mock(side_effect=RuntimeError("no tracker")))
    else:
        second.detector.detect = Mock(side_effect=RuntimeError("no detector"))
    run_job(second, store.claim_scene_tracking("gate", "second"), "second",
            resume=store.scene_track_resume(event["id"]))
    failed = _saved_tracking(store, event["id"])
    assert failed["state"] == "failed"
    assert broken in failed["error"]
    for tracks in (failed["tracks"], saved["tracks"]):
        assert [[sample[0] for sample in track["box_history"]] for track in tracks] == [[1000, 1000.5, 1001]]
    with store._connect() as conn:
        job = conn.execute("select * from scene_analysis_jobs").fetchone()
        assert (job["state"], job["cursor_epoch"]) == ("queued", 1001)
        conn.execute("update scene_analysis_jobs set retry_at=0")

    run_job(make_session(store), store.claim_scene_tracking("gate", "last"), "last",
            resume=store.scene_track_resume(event["id"]))
    final = _saved_tracking(store, event["id"])
    assert final["state"] == "complete"
    history = [sample[0] for track in final["tracks"] for sample in track["box_history"]]
    assert history == [1000, 1000.5, 1001, 1001.5, 1002]
    keys, _states = _track_keys(store)
    assert len(set(keys)) == 1


def test_failed_run_keeps_tracks_it_had_not_saved_yet(tmp_path):
    store = EventStore(tmp_path)
    event = create_event(store, 1000)
    resume = {"tracks": [{"track_id": 1}]}
    store.update_object_tracking(event["id"], {
        "state": "active", "tracks": [{"track_id": 1, "box_history": [[1000]]}], "scene_track_resume": resume,
    })
    # A failed on-demand analysis is not run again, so this is its only record.
    newer = [{"track_id": 1, "box_history": [[1000], [1000.5]]}]
    store.update_object_tracking(event["id"], {"state": "failed", "tracks": newer})
    failed = _saved_tracking(store, event["id"])
    assert (failed["state"], failed["tracks"], failed["scene_track_resume"]) == ("failed", newer, resume)


def test_capacity_skip_does_not_undo_an_extended_window(tmp_path):
    store = EventStore(tmp_path)
    event = create_event(store, 1000)
    store.enqueue_scene_tracking(event["id"], 1001, 1002)
    run_job(make_session(store), store.claim_scene_tracking("gate", "first"), "first")
    saved = _saved_tracking(store, event["id"])
    assert saved["completion_reason"]

    # An earlier trigger widens the window, so analysis starts over.
    store.enqueue_scene_tracking(event["id"], 1000, 1002)
    limiter = threading.BoundedSemaphore(1)
    assert limiter.acquire(blocking=False)
    run_job(make_session(store, limiter=limiter), store.claim_scene_tracking("gate", "busy"), "busy")
    skipped = _saved_tracking(store, event["id"])
    assert skipped["tracks"] == saved["tracks"]
    assert "completion_reason" not in skipped
    with store._connect() as conn:
        assert conn.execute("select cursor_epoch from scene_analysis_jobs").fetchone()[0] is None
        conn.execute("update scene_analysis_jobs set retry_at=0")

    limiter.release()
    run_job(make_session(store, limiter=limiter), store.claim_scene_tracking("gate", "last"), "last",
            resume=store.scene_track_resume(event["id"]))
    with store._connect() as conn:
        assert conn.execute("select state from scene_analysis_jobs").fetchone()[0] == "complete"
        times = {row[0] for row in conn.execute("select captured_epoch from scene_observations")}
    assert times >= {1000, 1000.5, 1001, 1001.5, 1002}


def test_slow_physical_movement_accumulates_across_tracking_samples(tmp_path):
    store=EventStore(tmp_path)
    event=create_event(store,1000)
    store.enqueue_scene_tracking(event['id'],1000,1002)
    job=store.claim_scene_tracking('gate','slow-motion')
    session=make_session(store)
    pictures=[]
    for index in range(11):
        frame=np.zeros((100,100,3),dtype=np.uint8)
        frame[10:70,10+index:60+index]=220
        pictures.append((1000+index/5,frame))
    session.catchup_frame_provider=lambda *_args,**_kwargs:pictures
    def detect(frame,*_args,**_kwargs):
        left=int(np.nonzero(frame[20,:,0])[0][0])
        return [{**person(),'box':{'x1':left,'y1':10,'x2':left+50,'y2':70}}]
    session.detector.detect=detect
    run_job(session,job,'slow-motion')
    incident=store.scene_incident(event_id=event['id'])
    assert datetime.fromisoformat(incident['episodes'][0]['last_activity_at']).timestamp()>1001
    assert incident['establishment']['reason']=='video_verified_activity'


def test_new_activity_extends_same_episode_job_and_old_lease_cannot_advance_it(tmp_path):
    store = EventStore(tmp_path)
    first_event = create_event(store, 1000)
    first = store.enqueue_scene_tracking(first_event["id"], 995, 1045)
    claimed = store.claim_scene_tracking("gate", "current")
    second_event = create_event(store, 1020)
    extended = store.enqueue_scene_tracking(second_event["id"], 1015, 1065)
    assert extended["episode_id"] == first["episode_id"]
    assert extended["event_id"] == first_event["id"]
    assert extended["end_epoch"] == 1065
    store.update_object_tracking(first_event["id"], {
        "scene_analysis_job":{"episode_id":claimed["episode_id"],"lease_owner":"obsolete"},
        "state":"complete", "window_end_epoch":1065,
        "analyzed_through":datetime.fromtimestamp(1065,timezone.utc).isoformat(),
    })
    with store._connect() as conn:
        persisted = conn.execute("select * from scene_analysis_jobs").fetchone()
    assert persisted["state"] == "running"
    assert persisted["cursor_epoch"] is None
    assert store.scene_incident(event_id=first_event["id"])["coverage"]["state"] == "incomplete"


def test_detection_off_caps_recorded_analysis_until_it_is_back_on(tmp_path):
    store = EventStore(tmp_path)
    event = create_event(store, 1000)
    store.enqueue_scene_tracking(event["id"], 995, 1045)
    job = store.claim_scene_tracking("gate", "drain", end_limit=1030)
    assert job["end_epoch"] == 1030
    store.update_object_tracking(event["id"], {
        "scene_analysis_job":{"episode_id":job["episode_id"],"lease_owner":"drain"},
        "state":"complete", "window_end_epoch":1030,
        "analyzed_through":datetime.fromtimestamp(1030,timezone.utc).isoformat(),
    })
    # A refinement finishing during the drain cannot reopen time after the cutoff.
    later = create_event(store, 1020)
    assert store.enqueue_scene_tracking(later["id"], 1015, 1065)["end_epoch"] == 1030
    assert store.claim_scene_tracking("gate", "drain", end_limit=1030) is None
    assert not store.scene_tracking_pending("gate")

    store.clear_scene_tracking_limit("gate")
    store.enqueue_scene_tracking(later["id"], 1015, 1065)
    resumed = store.claim_scene_tracking("gate", "live")
    assert (resumed["end_epoch"], resumed["cursor_epoch"]) == (1065, 1030)


def test_closing_out_unfinished_recorded_analysis_explains_the_gap(tmp_path):
    store = EventStore(tmp_path)
    event = create_event(store, 1000)
    store.enqueue_scene_tracking(event["id"], 995, 1045)
    assert store.scene_tracking_pending("gate")

    assert store.close_scene_tracking("gate", "camera_disabled") == 1

    assert not store.scene_tracking_pending("gate")
    assert store.claim_scene_tracking("gate", "late") is None
    coverage = store.scene_incident(event_id=event["id"])["episodes"][0]["coverage"]
    assert coverage["state"] == "incomplete"
    assert coverage["reason"] == "detection turned off before recorded analysis finished"


def test_recorded_only_session_refuses_live_tracking(tmp_path):
    store = EventStore(tmp_path)
    session = make_session(store)
    session.set_accepting(True, recorded_only=True)
    assert not session.start(1, datetime.fromtimestamp(1000, timezone.utc), [person()],
                             np.zeros((100, 100, 3), dtype=np.uint8))
    event = create_event(store, 1000)
    store.enqueue_scene_tracking(event["id"], 1000, 1002)
    run_job(session, store.claim_scene_tracking("gate", "drain", end_limit=1002), "drain")
    assert not store.scene_tracking_pending("gate")


def test_measured_motion_extends_analysis_without_another_trigger(tmp_path):
    store = EventStore(tmp_path)
    event = create_event(store, 1000)
    store.enqueue_scene_tracking(event["id"], 1000, 1045)
    job = store.claim_scene_tracking("gate", "moving-worker")
    observed = {**person(), "captured_at_epoch":1044, "frame_source":"recorded_main",
                "box":{"x1":60,"y1":10,"x2":80,"y2":70}}
    from survng.app.motion_pipeline.object_detection import _RecordedDetectionSample, _scene_sample_records
    earlier = {**person(), "captured_at_epoch":1043, "frame_source":"recorded_main"}
    frames = []
    for item in (earlier, observed):
        frame = np.zeros((100,100,3),dtype=np.uint8)
        b=item["box"]; frame[b["y1"]:b["y2"],b["x1"]:b["x2"]]=220
        frames.append(_RecordedDetectionSample(item["captured_at_epoch"],frame,[item],"main.mp4",exact_timestamp=True))
    measured = _scene_sample_records(frames,[earlier,observed],0,"gate")
    store.update_object_tracking(event["id"], {
        "scene_analysis_job":{"episode_id":job["episode_id"],"lease_owner":"moving-worker"},
        "scene_observations":[earlier,observed], "scene_samples":measured, "state":"complete", "window_end_epoch":1045,
        "analyzed_through":datetime.fromtimestamp(1044,timezone.utc).isoformat(),
    })
    resumed = store.claim_scene_tracking("gate", "continuing-worker")
    assert resumed["episode_id"] == job["episode_id"]
    assert resumed["event_id"] == event["id"]
    assert resumed["end_epoch"] == 1089
    assert resumed["cursor_epoch"] == 1044
    scene=store.scene_incident(event_id=event["id"])
    assert scene["last_epoch"] == 1089
    assert scene["coverage"]["state"] == "incomplete"
    assert datetime.fromisoformat(scene["episodes"][0]["end_at"]).timestamp() == 1089
    with store._connect() as conn:
        assert conn.execute("select count(*) from events").fetchone()[0] == 1


def _measured_tracking_payload(job, owner, *, analyzed_through):
    from survng.app.motion_pipeline.object_detection import _RecordedDetectionSample, _scene_sample_records
    earlier = {**person(), "captured_at_epoch":1043, "frame_source":"recorded_main"}
    observed = {**person(), "captured_at_epoch":1044, "frame_source":"recorded_main",
                "box":{"x1":60,"y1":10,"x2":80,"y2":70}}
    frames = []
    for item in (earlier, observed):
        frame = np.zeros((100,100,3),dtype=np.uint8)
        b=item["box"]; frame[b["y1"]:b["y2"],b["x1"]:b["x2"]]=220
        frames.append(_RecordedDetectionSample(item["captured_at_epoch"],frame,[item],"main.mp4",exact_timestamp=True))
    return {
        "scene_analysis_job":{"episode_id":job["episode_id"],"lease_owner":owner},
        "scene_observations":[earlier,observed],
        "scene_samples":_scene_sample_records(frames,[earlier,observed],0,"gate"),
        "state":"active", "analyzed_through":datetime.fromtimestamp(analyzed_through,timezone.utc).isoformat(),
    }


@pytest.mark.parametrize("progress", [False, True])
def test_checkpoint_warms_prior_evidence_but_projects_the_current_row(tmp_path, monkeypatch, progress):
    from survng.app.event_store.store import TRACKING_CHILD_PAGES_SQL, TRACKING_PAGES_SQL
    from survng.app.scene_identity import observation_identity

    store = EventStore(tmp_path)
    frame = {"id": "earlier", "captured_epoch": 1000, "metadata": {"source": "recorded_main"}}
    original = dict(person(), frame_source="recorded_main", captured_at_epoch=1000)
    objects = [{"status": "scene_observations", "observations": [original], "samples": [frame]},
               {"status": "motion_qualification", "motion_qualification": {"scene_sample_ids": ["retained"]}}]
    event = store.add_event(camera_id="gate", kind="motion",
                            created_at=datetime.fromtimestamp(1000, timezone.utc).isoformat(),
                            objects_json=json.dumps(objects))
    store.enqueue_scene_tracking(event["id"], 1000, 1045)
    job = store.claim_scene_tracking("gate", "worker")
    prefetch = store._prefetch_tracking_pages
    hints, children = [], []
    changed = dict(person(), label="car", frame_source="recorded_main", captured_at_epoch=1001)

    def revise(conn, event_id, tracking):
        execute = conn.execute

        def observe(sql, *args):
            if sql in (TRACKING_PAGES_SQL, TRACKING_CHILD_PAGES_SQL):
                assert not conn.in_transaction and not conn._writer_lock_held
                (hints if sql == TRACKING_PAGES_SQL else children).append(args[0])
            return execute(sql, *args)

        conn.execute = observe
        prior = prefetch(conn, event_id, tracking)
        assert prior[0] == event["objects_json"]
        # A metadata-only change is possible without a new evidence revision.
        # The earlier read must never be used as the input to the write.
        objects[0]["observations"].append(changed)
        with store._connect() as other:
            other.execute("update events set objects_json=? where id=?", (json.dumps(objects), event_id))
        return prior

    monkeypatch.setattr(store, "_prefetch_tracking_pages", revise)
    payload = {"state": "active", "scene_samples": [], "scene_observations": [],
               "scene_analysis_job": {"episode_id": job["episode_id"], "lease_owner": "worker"}}
    if progress:
        payload.update(_tracking_frames(3))
    updated = store.update_object_tracking(event["id"], payload)
    page, = hints
    if progress:
        assert "frame-1" in json.loads(page["samples"])
        child_page, = children
        assert set(json.loads(child_page["samples"])) == {"earlier", "retained"}
    assert "earlier" in json.loads(page["samples"])
    assert observation_identity("gate", 1000, original) in json.loads(page["observations"])
    assert json.loads(updated["objects_json"])[0]["observations"][-1] == changed
    with store._connect() as conn:
        assert conn.execute("select 1 from scene_observations where id=?",
                            (observation_identity("gate", 1001, changed),)).fetchone()


@pytest.mark.parametrize("change", ["none", "created_at", "recording_path", "snapshot_path", "projected_json"])
@pytest.mark.parametrize("count", [1, 5])
def test_tracking_only_uses_prepared_acquisition_for_the_current_event(tmp_path, monkeypatch, change, count):
    store = EventStore(tmp_path)
    event = create_event(store, 1000)
    store.enqueue_scene_tracking(event["id"], 1000, 1045)
    job = store.claim_scene_tracking("gate", "worker")
    payload = _tracking_frames(count)
    payload["scene_analysis_job"] = {"episode_id": job["episode_id"], "lease_owner": "worker"}
    payload["scene_samples"][0]["metadata"]["activity_witnesses"] = [{"key": 1}, {"key": 1}]
    prepare = store._prepare_tracking_acquisition
    acquire = store._acquire_new_frames
    used = []

    def change_row(row, objects):
        plan = prepare(row, objects)
        assert len(plan.encoded) == count
        if change == "none":
            return plan
        # A concurrent writer changes only another field, or a trigger
        # rewrites the proposed tracking JSON after the lease was checked.
        with store._connect() as db:
            if change == "projected_json":
                db.execute("create trigger change_tracking after update of objects_json on events "
                           "begin update events set objects_json=json_set(new.objects_json,"
                           "'$[#-1].object_tracking.scene_observations[0].label','car') where id=new.id; end")
            else:
                value = datetime.fromtimestamp(1001, timezone.utc).isoformat() if change == "created_at" else "new.mp4"
                db.execute(f"update events set {change}=? where id=?", (value, event["id"]))
        return plan

    def record(*args, **kwargs):
        used.append(args[-1] is not None)
        return acquire(*args, **kwargs)

    monkeypatch.setattr(store, "_prepare_tracking_acquisition", change_row)
    monkeypatch.setattr(store, "_acquire_new_frames", record)
    store.update_object_tracking(event["id"], payload)
    # Moving the event also extends the episode. Both ingests must
    # rebuild from the current row, including the second context pass.
    assert used == ([False, False] if change == "created_at" else [change == "none"])
    frame = store.scene_sample("frame-0")
    assert frame["observations"][0]["label"] == ("car" if change == "projected_json" else "person")
    assert frame["recording_path"] == ("new.mp4" if change == "recording_path" else "")
    assert frame["metadata"]["activity_witnesses"] == [{"key": 1}]


def test_checkpoint_repairs_established_sample_link_lost_after_prefetch(tmp_path, monkeypatch):
    from survng.app.event_store.store import TRACKING_ADMISSION_PAGES_SQL

    store = EventStore(tmp_path)
    event = create_event(store, 1000)
    store.enqueue_scene_tracking(event["id"], 1000, 1045)
    job = store.claim_scene_tracking("gate", "worker")
    # Only the earlier decision references this sample, outside the replay window.
    store.acquire_scene_sample(sample_id="prior", camera_id="gate", captured_epoch=990,
                               source="recorded_main", status="complete", observations=[])
    with store._connect() as conn:
        conn.execute("update scene_activity_decisions set sample_ids_json="
                     "json_insert(sample_ids_json, '$[#]', 'prior')")
        conn.execute("insert into acquired_sample_events values('prior',?)", (event["id"],))
    prefetch = store._prefetch_tracking_pages

    def unlink(conn, event_id, tracking):
        execute = conn.execute
        probes = []

        def observe(sql, *args):
            if sql == TRACKING_ADMISSION_PAGES_SQL:
                assert not conn.in_transaction and not conn._writer_lock_held
                probes.append(args[0])
            return execute(sql, *args)

        monkeypatch.setattr(conn, "execute", observe)
        result = prefetch(conn, event_id, tracking)
        assert probes == [{"event_id": event_id}]
        with store._connect() as other:
            assert other.execute("delete from acquired_sample_events where sample_id='prior'").rowcount == 1
        return result

    monkeypatch.setattr(store, "_prefetch_tracking_pages", unlink)
    lease = {"episode_id": job["episode_id"], "lease_owner": "worker"}
    store.update_object_tracking(event["id"], {**_tracking_frames(3), "scene_analysis_job": lease})
    with store._connect() as conn:
        assert conn.execute("select 1 from acquired_sample_events where sample_id='prior' and event_id=?",
                            (event["id"],)).fetchone()


@pytest.mark.parametrize("malformed", [None, "coordinate", "geometry"])
def test_tracking_rechecks_lease_after_reading_index_pages(tmp_path, monkeypatch, malformed):
    store = EventStore(tmp_path)
    event = create_event(store, 1000)
    store.enqueue_scene_tracking(event["id"], 1000, 1045)
    job = store.claim_scene_tracking("gate", "worker")
    payload = _measured_tracking_payload(job, "worker", analyzed_through=1044)
    # Either ledger encoding or cover matching would fail. An obsolete
    # request still returns the current event without applying its input.
    if malformed == "coordinate":
        payload["scene_observations"][0]["box"]["x1"] = "bad"
    elif malformed == "geometry":
        payload["scene_observations"][0].update(captured_at_epoch=1000, snapshot_visible=True,
                                                detection_frame_width="0")
        payload["scene_samples"][0]["captured_epoch"] = 1000
    prefetch = store._prefetch_tracking_pages

    def replace_owner(conn, event_id, tracking):
        original_text = prefetch(conn, event_id, tracking)
        with store._connect() as other:
            other.execute("update scene_analysis_jobs set lease_owner='new-worker' where episode_id=?",
                          (job["episode_id"],))
        return original_text

    monkeypatch.setattr(store, "_prefetch_tracking_pages", replace_owner)
    with store._connect() as conn:
        original = conn.execute("select objects_json from events where id=?", (event["id"],)).fetchone()[0]
    result = store.update_object_tracking(event["id"], payload, None)
    assert result["objects_json"] == original
    assert all(store.scene_sample(sample["id"]) is None for sample in payload["scene_samples"])
    with store._connect() as conn:
        saved = conn.execute("select * from scene_analysis_jobs").fetchone()
        assert saved["lease_owner"] == "new-worker"
        assert saved["cursor_epoch"] == job["cursor_epoch"]


@pytest.mark.parametrize("finished", [False, True])
def test_tracking_extension_attaches_context_inside_the_new_window(tmp_path, finished):
    store = EventStore(tmp_path)
    event = create_event(store, 1000)
    store.enqueue_scene_tracking(event["id"], 1000, 1045)
    job = store.claim_scene_tracking("gate", "worker")
    store.acquire_scene_sample(sample_id="later-context", camera_id="gate", captured_epoch=1070,
                               source="recorded_main", status="complete", observations=[])
    payload = _measured_tracking_payload(job, "worker", analyzed_through=1044)
    if finished:
        payload.update(state="complete", window_end_epoch=1089, scene_cursor_epoch=1089)
    store.update_object_tracking(event["id"], payload)
    with store._connect() as conn:
        state = conn.execute("select state from scene_analysis_jobs where episode_id=?", (job["episode_id"],)).fetchone()
        assert state[0] == ("complete" if finished else "running")
        cached = conn.execute("select 1 from scene_tracking_context where episode_id=?", (job["episode_id"],)).fetchone()
        assert bool(cached) == (not finished)
        assert conn.execute("select end_epoch from scene_episodes where id=?",
                            (job["episode_id"],)).fetchone()[0] == 1089
        assert conn.execute("select 1 from acquired_sample_episodes where sample_id='later-context' "
                            "and episode_id=?", (job["episode_id"],)).fetchone()


def test_tracking_update_without_extension_ingests_once(tmp_path):
    store = EventStore(tmp_path)
    event = create_event(store, 1000)
    store.enqueue_scene_tracking(event["id"], 1000, 1045)
    job = store.claim_scene_tracking("gate", "worker")
    store.update_object_tracking(event["id"], _measured_tracking_payload(job, "worker", analyzed_through=1044))
    revision = store.scene_incident(event_id=event["id"])["revision"]
    store._scene_ingest = Mock(wraps=store._scene_ingest)
    store.update_object_tracking(event["id"], {
        "scene_analysis_job":{"episode_id":job["episode_id"],"lease_owner":"worker"},
        "state":"active", "analyzed_through":datetime.fromtimestamp(1045,timezone.utc).isoformat(),
    })
    assert store._scene_ingest.call_count == 1
    assert store.scene_incident(event_id=event["id"])["revision"] > revision


def test_tracking_commit_decodes_the_stored_objects_once(tmp_path, monkeypatch):
    from survng.app.event_store import evidence, scene_admission, scenes

    decoded = []
    for module in (evidence, scene_admission, scenes):
        original = module._objects
        monkeypatch.setattr(module, "_objects", lambda raw, original=original: decoded.append(raw) or original(raw))
    store = EventStore(tmp_path)
    event = create_event(store, 1000)
    store.enqueue_scene_tracking(event["id"], 1000, 1002)
    job = store.claim_scene_tracking("gate", "worker")
    session = make_session(store)
    commits = []

    def update(event_id, payload, objects):
        decoded.clear()
        result = store.update_object_tracking(event_id, payload, objects)
        with store._connect() as conn:
            stored = conn.execute("select objects_json from events where id=?", (event_id,)).fetchone()[0]
        commits.append(decoded.count(stored))
        return result

    session.update_event = update
    run_job(session, job, "worker")
    assert commits and commits == [1] * len(commits)


def test_scene_ingest_only_reads_the_decoded_objects(tmp_path):
    import copy

    store = EventStore(tmp_path)
    event = create_event(store, 1000)
    store.enqueue_scene_tracking(event["id"], 1000, 1045)
    job = store.claim_scene_tracking("gate", "worker")
    gap = {"start_epoch": 1010, "end_epoch": 1020, "reason": "recording_unavailable"}
    payload = {**_measured_tracking_payload(job, "worker", analyzed_through=1044),
               "coverage_gaps": [{"start_epoch": 1030, "end_epoch": 1031, "reason": "decode_failed"}]}
    with store._connect() as conn:
        conn.execute("update scene_analysis_jobs set coverage_gaps_json=? where episode_id=?",
                     (json.dumps([gap]), job["episode_id"]))
    store.update_object_tracking(event["id"], payload)
    with store._lock, store._connect() as conn:
        row = dict(conn.execute("select * from events where id=?", (event["id"],)).fetchone())
        objects = json.loads(row["objects_json"])
        before = copy.deepcopy(objects)
        store._scene_ingest(conn, row, force_revision=True, objects=objects)
        conn.rollback()
    assert objects == before


def test_historical_decisions_backfill_once_per_event(tmp_path):
    store = EventStore(tmp_path)
    event = create_event(store, 1000)
    store.enqueue_scene_tracking(event["id"], 1000, 1045)
    job = store.claim_scene_tracking("gate", "worker")
    lease = {"episode_id":job["episode_id"],"lease_owner":"worker"}
    eligible = {"alert_eligible": True, "alert_reasons": [], "zones": []}
    store.update_object_tracking(event["id"], {
        "scene_analysis_job":lease, "state":"active",
        "scene_observations":[{**person(), **eligible, "captured_at_epoch":1001+i/2} for i in range(4)],
    })
    observation_ids = ("select id from scene_observations where event_id=? "
                       "and json_type(payload_json,'$.alert_eligible') is not null")
    with store._connect() as conn:
        observations = conn.execute(observation_ids, (event["id"],)).fetchall()
        assert len(observations) == 4
        conn.execute("delete from scene_observation_decisions where observation_id in "
                     "(select id from scene_observations where event_id=?)", (event["id"],))
        conn.execute("delete from scene_event_decision_backfill where event_id=?", (event["id"],))

    store.update_object_tracking(event["id"], {"scene_analysis_job":lease, "state":"active"})
    decisions = ("select count(distinct observation_id) from scene_observation_decisions where source='explicit' "
                 "and observation_id in (select id from scene_observations where event_id=?)")
    with store._connect() as conn:
        assert conn.execute(decisions, (event["id"],)).fetchone()[0] == len(observations)

    store._scene_record_decision = Mock(wraps=store._scene_record_decision)
    store.update_object_tracking(event["id"], {
        "scene_analysis_job":lease, "state":"active",
        "scene_observations":[{**person(), **eligible, "captured_at_epoch":1010}],
    })
    recorded = {call.args[1] for call in store._scene_record_decision.call_args_list}
    assert not recorded & {row[0] for row in observations}
    with store._connect() as conn:
        assert conn.execute(decisions, (event["id"],)).fetchone()[0] == len(observations) + 1


def test_tracking_commit_refreshes_alert_decisions_once(tmp_path):
    store = EventStore(tmp_path)
    event = create_event(store, 1000)
    store.enqueue_scene_tracking(event["id"], 1000, 1045)
    job = store.claim_scene_tracking("gate", "worker")
    lease = {"episode_id":job["episode_id"],"lease_owner":"worker"}
    eligible = {"alert_eligible": True, "alert_reasons": [], "zones": []}
    store.update_object_tracking(event["id"], {"scene_analysis_job":lease, "state":"active"})
    refresh = store._scene_refresh_alerts
    store._scene_refresh_alerts = Mock(wraps=refresh)
    store.update_object_tracking(event["id"], {
        "scene_analysis_job":lease, "state":"active",
        "scene_observations":[{**person(), **eligible, "captured_at_epoch":1002}],
        "scene_samples":[{"captured_epoch":1002, "status":"complete", "metadata":{"source":"recorded_main"}}],
    })
    assert store._scene_refresh_alerts.call_count == 1
    alerts = "select payload_json from scene_alert_decisions where event_id=?"
    with store._connect() as conn:
        stored = conn.execute(alerts, (event["id"],)).fetchone()[0]
        assert json.loads(stored)["eligible"] is True
        assert refresh(conn, event["id"]) is False


def test_notification_snapshot_matches_lifecycle_payloads_without_history(tmp_path):
    store = EventStore(tmp_path)
    event = create_event(store, 1000)
    store.enqueue_scene_tracking(event["id"], 1000, 1045)
    job = store.claim_scene_tracking("gate", "worker")
    store.update_object_tracking(event["id"], {
        "scene_analysis_job": {"episode_id": job["episode_id"], "lease_owner": "worker"}, "state": "active",
        "scene_observations": [{**person(), "captured_at_epoch": 1001 + i} for i in range(6)],
    })
    full = store.list_scene_incidents()
    assert max(len(subject["observations"]) for subject in full[0]["scene_objects"]) > 1
    pending = {item["incident_id"]: item["payload"] for item in store.scene_pending_notifications()}
    snapshot = store.list_scene_incident_notifications()
    assert [item["id"] for item in snapshot] == [item["id"] for item in full]
    assert all(len(subject["observations"]) == 1 for subject in snapshot[0]["scene_objects"])
    assert snapshot[0] == pending[snapshot[0]["id"]]


def test_long_activity_continues_the_incident_in_a_bounded_episode(tmp_path):
    from survng.app.event_store.scenes import MAX_SCENE_EPISODE_SECONDS
    store = EventStore(tmp_path)
    events = [create_event(store, 1000 + offset) for offset in range(0, int(MAX_SCENE_EPISODE_SECONDS) + 120, 40)]
    with store._connect() as conn:
        rows = conn.execute("select m.event_id,p.id,p.incident_id,p.start_epoch,p.boundary_locked from scene_event_membership m "
                            "join scene_episodes p on p.id=m.episode_id order by m.event_id").fetchall()
    episodes = list(dict.fromkeys(row["id"] for row in rows))
    assert len(rows) == len(events)
    assert len(episodes) == 2
    assert len({row["incident_id"] for row in rows}) == 1
    first = [row for row in rows if row["id"] == episodes[0]]
    assert max(row["event_id"] for row in first) < min(row["event_id"] for row in rows if row["id"] == episodes[1])
    assert all(row["boundary_locked"] == 1 for row in first)
    assert {row["boundary_locked"] for row in rows if row["id"] == episodes[1]} == {0}
    with store._connect() as conn:
        second_start = conn.execute("select start_epoch from scene_episodes where id=?", (episodes[1],)).fetchone()[0]
    assert second_start - 1000 >= MAX_SCENE_EPISODE_SECONDS


def test_activity_cannot_extend_a_tracking_job_past_the_episode_bound(tmp_path):
    from survng.app.event_store.scenes import MAX_SCENE_EPISODE_SECONDS
    store = EventStore(tmp_path)
    event = create_event(store, 1000)
    store.enqueue_scene_tracking(event["id"], 1000, 1045)
    job = store.claim_scene_tracking("gate", "worker")
    with store._connect() as conn:
        conn.execute("update scene_episodes set last_activity_epoch=? where id=?", (1000 + 4 * MAX_SCENE_EPISODE_SECONDS, job["episode_id"]))
        conn.commit()
    store.update_object_tracking(event["id"], {
        "scene_analysis_job": {"episode_id": job["episode_id"], "lease_owner": "worker"}, "state": "active",
    })
    with store._connect() as conn:
        end = conn.execute("select end_epoch from scene_analysis_jobs where episode_id=?", (job["episode_id"],)).fetchone()[0]
    assert end == job["start_epoch"] + MAX_SCENE_EPISODE_SECONDS


def _reference_alerts(conn, event_id):
    def canonical(value):
        return json.dumps(value, sort_keys=True, separators=(",", ":"))
    policy = conn.execute("select o.id,o.object_id,d.source,d.payload_json "
                          "from scene_observation_decisions d join scene_observations o on o.id=d.observation_id "
                          "where o.event_id=? order by o.captured_epoch,coalesce(o.object_index,2147483647),o.id,d.rowid",
                          (event_id,)).fetchall()
    explicit = {o["object_id"] for o in policy if o["source"] == "explicit"}
    decisions = {}
    for o in policy:
        if o["source"] != "explicit" and o["object_id"] in explicit:
            continue
        decision = {**json.loads(o["payload_json"]), "object_id": o["object_id"], "observation_id": o["id"]}
        decisions[(decision["object_id"], decision["eligible"], canonical(decision["reasons"]),
                   canonical(decision["zones"]))] = decision
    return list(decisions.values())


def test_alert_decisions_keep_first_position_and_latest_observation(tmp_path):
    store = EventStore(tmp_path)
    event = create_event(store, 1000)
    store.enqueue_scene_tracking(event["id"], 1000, 1045)
    job = store.claim_scene_tracking("gate", "worker")
    lease = {"episode_id":job["episode_id"],"lease_owner":"worker"}
    store.update_object_tracking(event["id"], {
        "scene_analysis_job":lease, "state":"active",
        "scene_observations":[{**person(), "alert_eligible": True, "alert_reasons": [], "zones": [],
                               "captured_at_epoch":1001+i} for i in range(3)] + [
                              {**person(), "label": "car", "box": {"x1": 60, "y1": 60, "x2": 95, "y2": 95},
                               "alert_eligible": True, "alert_reasons": [], "zones": [],
                               "captured_at_epoch":1001.5}],
    })
    with store._connect() as conn:
        rows = conn.execute("select id,object_id from scene_observations where event_id=? "
                            "order by captured_epoch", (event["id"],)).fetchall()
        assert len({row["object_id"] for row in rows}) >= 2
        for index, row in enumerate(rows):
            conn.execute("insert into scene_observation_decisions values(?,?,?,?)", (
                f"legacy-{index}", row["id"], "legacy",
                json.dumps({"eligible": index % 2 == 0, "label": "person", "reasons": ["legacy"], "zones": []},
                           sort_keys=True, separators=(",", ":"))))
            conn.execute("insert into scene_observation_decisions values(?,?,?,?)", (
                f"relabel-{index}", row["id"], "explicit",
                json.dumps({"eligible": index < 2, "label": f"label-{index}", "reasons": ["zone"], "zones": ["a"]},
                           sort_keys=True, separators=(",", ":"))))
        conn.commit()
        conn.execute("begin immediate")
        store._scene_refresh_alerts(conn, event["id"])
        stored = json.loads(conn.execute("select payload_json from scene_alert_decisions where event_id=?",
                                         (event["id"],)).fetchone()[0])
        reference = _reference_alerts(conn, event["id"])
        conn.rollback()
    assert stored["objects"] == reference
    assert stored["eligible"] is any(item["eligible"] for item in reference)


def test_incremental_alert_decisions_match_a_full_recompute(tmp_path):
    import random
    store = EventStore(tmp_path)
    rng = random.Random(7)
    events = [create_event(store, 1000), create_event(store, 5000)]
    counter = iter(range(1, 10**6))
    with store._connect() as conn:
        scope = {}
        for event in events:
            episode = conn.execute("select episode_id from scene_event_membership where event_id=?",
                                   (event["id"],)).fetchone()[0]
            objects = [f"object-{event['id']}-{n}" for n in range(3)]
            conn.executemany("insert into scene_objects(id,episode_id) values(?,?)", [(o, episode) for o in objects])
            scope[event["id"]] = (episode, objects)
        conn.commit()
        incremental = 0
        for _step in range(400):
            event_id = rng.choice(list(scope))
            episode, objects = scope[event_id]
            observations = [r[0] for r in conn.execute("select id from scene_observations where event_id=? "
                                                       "and id like 'obs-%'", (event_id,))]
            decisions = [r[0] for r in conn.execute(
                "select d.id from scene_observation_decisions d join scene_observations o on o.id=d.observation_id "
                "where o.event_id=? and d.id like 'decision-%'", (event_id,))]
            operation = rng.choices(["observe", "decide", "move", "retime", "undecide", "unobserve"],
                                    weights=[3, 8, 1, 1, 1, 1])[0]
            if operation == "observe" or not observations:
                conn.execute("insert into scene_observations(id,event_id,episode_id,object_id,camera_id,captured_epoch,"
                             "track_key,object_index,payload_json,snapshot_path,recording_path) values(?,?,?,?,?,?,?,?,?,?,?)",
                             (f"obs-{next(counter)}", event_id, episode, rng.choice(objects), "gate",
                              rng.choice([1001.0, 1002.0, 1003.0]), "track", rng.choice([None, 0, 1]), "{}", "", ""))
            elif operation == "decide":
                payload = {"label": rng.choice(["person", "car"]), "eligible": rng.random() < .5,
                           "reasons": rng.choice([[], ["zone"]]), "zones": rng.choice([[], ["a"]])}
                # Repeated decisions on one observation exercise rowid tie-breaks.
                observation = rng.choice(observations[:3] if rng.random() < .7 else observations)
                conn.execute("insert into scene_observation_decisions values(?,?,?,?)", (
                    f"decision-{next(counter)}", observation, rng.choice(["explicit", "legacy"]),
                    json.dumps(payload, sort_keys=True, separators=(",", ":"))))
            elif operation == "move":
                conn.execute("update scene_observations set object_id=? where id=?", (rng.choice(objects), rng.choice(observations)))
            elif operation == "retime":
                conn.execute("update scene_observations set captured_epoch=? where id=?",
                             (rng.choice([1001.0, 1002.0, 1003.0]), rng.choice(observations)))
            elif operation == "undecide" and decisions:
                conn.execute("delete from scene_observation_decisions where id=?", (rng.choice(decisions),))
            elif operation == "unobserve":
                conn.execute("delete from scene_observations where id=?", (rng.choice(observations),))
            for refreshed in scope:
                incremental += conn.execute("select count(*) from scene_alert_state where event_id=?", (refreshed,)).fetchone()[0]
                store._scene_refresh_alerts(conn, refreshed)
                stored = json.loads(conn.execute("select payload_json from scene_alert_decisions where event_id=?",
                                                 (refreshed,)).fetchone()[0])
                assert stored["objects"] == _reference_alerts(conn, refreshed)
            conn.commit()
        assert incremental > 400


def test_checkpoint_ignores_empty_saves_and_restores_feedback_after_errors():
    from survng.app.object_track.session import _RecordedCheckpoint
    from survng.app.perf_samples import tracking_writer_ms

    batch = _RecordedCheckpoint()
    initial = batch.sighting_limit
    with batch.measure(0):
        assert tracking_writer_ms.get() is None
    with batch.measure(12):
        pass
    with pytest.raises(RuntimeError, match="rollback"), batch.measure(12):
        tracking_writer_ms.set(300.0)
        raise RuntimeError("rollback")
    assert tracking_writer_ms.get() is None
    assert batch.sighting_limit == initial
    for _ in range(10):
        with batch.measure(12):
            tracking_writer_ms.set(250.0)
    assert batch.sighting_limit == 6
    assert _RecordedCheckpoint().sighting_limit == initial


def test_crowded_batches_adapt_to_their_own_writer_time(tmp_path, monkeypatch):
    from survng.app import main_database
    from survng.app.object_track import session as tracking

    # The rest after a costly save must not depend on this machine's disk.
    monkeypatch.setattr(tracking, "TRACKING_PERSIST_COST_MULTIPLIER", 0)
    store = EventStore(tmp_path)
    event = create_event(store, 1000)
    store.enqueue_scene_tracking(event["id"], 1000, 1050)
    job = store.claim_scene_tracking("gate", "worker")
    session = make_session(store, observations=[person(), {**person(), "box": {
        "x1": 65, "y1": 10, "x2": 90, "y2": 70,
    }}])
    session.config = session.config.model_copy(update={
        "persist_interval_seconds": 60, "max_catchup_frames_per_tick": 120,
    })
    frame = np.zeros((100, 100, 3), dtype=np.uint8)
    session.catchup_frame_provider = lambda start, end, *_args, **_kwargs: [
        (at, frame) for i in range(101) if start <= (at := 1000 + i / 2) <= end]
    record = main_database._record_transaction_safely
    batches = []
    writes = []

    def measured(domain, started, error, site=None, timings_ms=None, slowest_site=""):
        if site and site.endswith(" update_object_tracking") and timings_ms:
            # One costly full checkpoint, followed by consistently cheap
            # ones. Time waiting for another writer must not affect sizing.
            n = batches[-1]
            cost = 180.0 if n >= 8 and not writes else 20.0
            if n >= 8:
                writes.append(cost)
            timings_ms = dict(timings_ms, write_lock_ms=cost, write_lock_wait_ms=900.0)
        record(domain, started, error, site, timings_ms, slowest_site)

    monkeypatch.setattr(main_database, "_record_transaction_safely", measured)

    def update(event_id, payload, objects):
        batches.append(len(payload["scene_observations"]))
        return store.update_object_tracking(event_id, payload, objects)

    session.update_event = update
    run_job(session, job, "worker")
    full = batches.index(next(n for n in batches if n >= 8))
    assert batches[full + 1] < batches[full]
    assert max(batches[full + 2:]) == 12
    assert sum(batches) == 202
    assert all(n % 2 == 0 for n in batches)


@pytest.mark.parametrize("per_frame", [0, 1, 2])
def test_recorded_checkpoints_bound_samples_and_sightings_without_splitting_frames(
        tmp_path, monkeypatch, per_frame):
    from survng.app.object_track import session as tracking

    # The rest after a costly save must not depend on this machine's disk.
    monkeypatch.setattr(tracking, "TRACKING_PERSIST_COST_MULTIPLIER", 0)
    store = EventStore(tmp_path)
    event = create_event(store, 1000)
    store.enqueue_scene_tracking(event["id"], 1000, 1050)
    job = store.claim_scene_tracking("gate", "worker", end_limit=1050)
    frame = np.zeros((100, 100, 3), dtype=np.uint8)
    pictures = [(1000 + index / 2, frame) for index in range(101)]
    observations = [person(), {**person(), "box": {"x1": 65, "y1": 10, "x2": 90, "y2": 70}}]
    session = make_session(store, observations=observations[:per_frame])
    session.config = session.config.model_copy(update={
        "persist_interval_seconds": 60, "max_catchup_frames_per_tick": 120,
    })
    session.catchup_frame_provider = lambda start, end, *_args, **_kwargs: [
        item for item in pictures if start <= item[0] <= end]
    checkpoints = []

    def save(event_id, payload, objects):
        checkpoints.append(payload)
        return store.update_object_tracking(event_id, payload, objects)

    session.update_event = save
    run_job(session, job, "worker")
    assert checkpoints[-1]["state"] == "complete"
    seen = []
    for checkpoint in checkpoints:
        epochs = [sample["captured_epoch"] for sample in checkpoint["scene_samples"]]
        assert len(epochs) <= 24
        sightings = checkpoint["scene_observations"]
        assert len(sightings) <= 12 + max(0, per_frame - 1)
        # Finish the triggering frame even when it crosses the combined limit.
        assert len(epochs) + len(sightings) <= 30 + per_frame
        # A measurement can reference a previously saved witness frame.
        new = [at for at in epochs if at not in seen]
        assert [o["captured_at_epoch"] for o in sightings] == [at for at in new for _ in range(per_frame)]
        if new:
            assert checkpoint["scene_cursor_epoch"] >= new[-1]
        seen.extend(new)
    assert seen == [at for at, _ in pictures]


@pytest.mark.parametrize("save_seconds, per_frame, seconds_per_frame, frames, largest", [
    (0.3, 0, 0.1, 301, 40),  # The batch grows until the disk has rested.
    (0.3, 2, 0.01, 201, 42),  # A crowded view reaches the limit first.
    (0.05, 2, 0.01, 61, 32),  # A healthy disk keeps its small batches.
])
def test_costly_full_batches_leave_the_disk_time_to_rest(
        tmp_path, monkeypatch, save_seconds, per_frame, seconds_per_frame, frames, largest):
    from survng.app.object_track import session as tracking

    clock = Mock(wraps=time)
    elapsed = 0.0
    clock.monotonic.side_effect = lambda: elapsed
    monkeypatch.setattr(tracking, "time", clock)
    store = EventStore(tmp_path)
    event = create_event(store, 1000)
    end = 1000 + (frames - 1) / 2
    store.enqueue_scene_tracking(event["id"], 1000, end)
    job = store.claim_scene_tracking("gate", "worker", end_limit=end)
    frame = np.zeros((100, 100, 3), dtype=np.uint8)
    pictures = [(1000 + index / 2, frame) for index in range(frames)]
    session = make_session(store)
    session.config = session.config.model_copy(update={
        "persist_interval_seconds": 60, "max_catchup_frames_per_tick": 120,
    })
    session.catchup_frame_provider = lambda start, end, *_args, **_kwargs: [
        item for item in pictures if start <= item[0] <= end]
    observations = [person(), {**person(), "box": {"x1": 65, "y1": 10, "x2": 90, "y2": 70}}][:per_frame]

    def detect(*_args, **_kwargs):
        nonlocal elapsed
        elapsed += seconds_per_frame
        return observations

    session.detector.detect = detect
    saves = []

    def save(event_id, payload, objects):
        nonlocal elapsed
        started = elapsed
        elapsed += save_seconds
        saves.append((started, elapsed, len(payload["scene_samples"]) + len(payload["scene_observations"]),
                      [sample["captured_epoch"] for sample in payload["scene_samples"]], payload["state"]))
        return store.update_object_tracking(event_id, payload, objects)

    session.update_event = save
    run_job(session, job, "worker")
    assert saves[-1][-1] == "complete"
    assert sorted({at for save in saves for at in save[3]}) == [at for at, _ in pictures]
    sizes = [size for _started, _ended, size, _epochs, state in saves if state == "active"]
    assert max(sizes) <= largest
    # Only the first saves, which announce the job and new tracks, never wait.
    routine = [(started - before[1], size) for before, (started, _ended, size, _epochs, state)
               in zip(saves[1:], saves[2:]) if state == "active" and size >= 10]
    assert len(routine) >= 4
    if save_seconds >= 0.125:
        assert all(rest >= 10 * save_seconds - 1e-6 or size >= 40 for rest, size in routine)
    else:
        assert max(rest for rest, _size in routine) < 10 * save_seconds


@pytest.mark.parametrize("interval, seconds_per_frame, expected", [(0, 0, 11), (60, 0, 0), (60, 3, 2)])
def test_small_decode_batches_respect_progress_cadence_and_keep_all_frames(
        tmp_path, monkeypatch, interval, seconds_per_frame, expected):
    from survng.app.object_track import session as tracking

    clock = Mock(wraps=time)
    elapsed = 0
    clock.monotonic.side_effect = lambda: elapsed
    monkeypatch.setattr(tracking, "time", clock)
    store = EventStore(tmp_path)
    event = create_event(store, 1000)
    store.enqueue_scene_tracking(event["id"], 1000, 1005)
    job = store.claim_scene_tracking("gate", "worker")
    session = make_session(store, observations=[])
    session.config = session.config.model_copy(update={
        "persist_interval_seconds": interval, "max_catchup_frames_per_tick": 1,
    })
    frame = np.zeros((100, 100, 3), dtype=np.uint8)

    def read(start, end, *_args, **_kwargs):
        nonlocal elapsed
        elapsed += seconds_per_frame
        return [(start, frame)]

    session.catchup_frame_provider = read
    session.update_event = Mock(wraps=session.update_event)
    run_job(session, job, "worker")
    updates = [call.args[1] for call in session.update_event.call_args_list]
    assert updates[-1]["state"] == "complete"
    assert updates[-1]["scene_cursor_epoch"] == 1005
    progress = [u for u in updates if u["state"] == "active" and u["scene_samples"]]
    epochs = {s["captured_epoch"] for u in updates for s in u["scene_samples"]}
    assert epochs == {1000 + i * .5 for i in range(11)}
    assert len(progress) == expected
    if seconds_per_frame:
        # A long configured interval must still refresh a recorded lease.
        assert [p["frames_processed"] for p in progress] == [5, 10]


@pytest.mark.parametrize("interval", [0, 60])
@pytest.mark.parametrize("gap", [False, True])
def test_batching_preserves_each_motion_measurement_but_never_spans_a_gap(tmp_path, interval, gap):
    store = EventStore(tmp_path)
    event = create_event(store, 1000)
    store.enqueue_scene_tracking(event["id"], 1000, 1005)
    job = store.claim_scene_tracking("gate", "worker")
    session = make_session(store)
    session.config = session.config.model_copy(update={
        "persist_interval_seconds": interval, "max_catchup_frames_per_tick": 11 if gap else 1,
        "lost_timeout_seconds": 2,
    })
    # Every adjacent pair changes inside the person box. A baseline
    # repeated on the next call must retain its own incoming measurement.
    dark = np.zeros((100, 100, 3), dtype=np.uint8)
    bright = dark.copy()
    bright[10:70, 10:30] = 255
    if gap:
        pictures = [(1000, dark), (1000.5, bright), (1004.5, dark), (1005, bright)]
    else:
        pictures = [(1000 + i * .5, bright if i % 2 else dark) for i in range(11)]
    session.catchup_frame_provider = lambda start, end, *_args, **_kwargs: [
        pair for pair in pictures if start <= pair[0] <= end]
    run_job(session, job, "worker")
    with store._connect() as conn:
        measured = conn.execute(
            "select json_extract(m.payload_json,'$.from_epoch'),s.captured_epoch "
            "from scene_activity_measurements m join acquired_samples s on s.id=m.sample_id "
            "where s.id=json_extract(m.payload_json,'$.to_sample_id') order by s.captured_epoch").fetchall()
        gaps = json.loads(conn.execute("select coverage_gaps_json from scene_analysis_jobs").fetchone()[0])
    assert [(g["start_epoch"], g["end_epoch"]) for g in gaps] == ([(1000.5, 1004.5)] if gap else [])
    assert list(map(tuple, measured)) == [
        (a[0], b[0]) for a, b in zip(pictures, pictures[1:]) if b[0] - a[0] == .5]


def test_slow_progress_commits_back_off_routine_persistence(tmp_path):
    store = EventStore(tmp_path)
    event = create_event(store, 1000)
    store.enqueue_scene_tracking(event["id"], 1000, 1030)
    job = store.claim_scene_tracking("gate", "worker")
    frame = np.zeros((100, 100, 3), dtype=np.uint8)
    pictures = [(1000 + index / 2, frame) for index in range(60)]
    states = []
    session = make_session(store)
    session.config = session.config.model_copy(update={"persist_interval_seconds": 0.01})
    session.catchup_frame_provider = lambda start, end, *_args, **_kwargs: [
        item for item in pictures if start <= item[0] <= end]

    def slow_update(event_id, payload, objects):
        time.sleep(0.05)
        states.append(payload["state"])
        return store.update_object_tracking(event_id, payload, objects)

    session.update_event = slow_update
    run_job(session, job, "worker")
    assert states[-1] == "complete"
    assert states.count("active") < 10


def test_expired_lease_can_be_recovered_after_process_crash(tmp_path):
    store = EventStore(tmp_path)
    event = create_event(store, 1000)
    store.enqueue_scene_tracking(event["id"], 1000, 1002)
    first = store.claim_scene_tracking("gate", "crashed-worker")
    assert store.claim_scene_tracking("gate", "other-worker") is None
    with store._connect() as conn:
        conn.execute("update scene_analysis_jobs set lease_expires=0")
    recovered = EventStore(tmp_path).claim_scene_tracking("gate", "restarted-worker")
    assert recovered["episode_id"] == first["episode_id"]
    assert recovered["cursor_epoch"] is None
    assert recovered["lease_owner"] == "restarted-worker"


def test_classes_excluded_from_tracking_remain_in_full_scene_acquisition(tmp_path):
    store = EventStore(tmp_path)
    event = create_event(store, 1000)
    store.enqueue_scene_tracking(event["id"], 1000, 1002)
    job = store.claim_scene_tracking("gate", "scene-worker")
    run_job(make_session(store, observations=[{**person(), "label":"face"}]), job, "scene-worker")
    with store._connect() as conn:
        observations = [json.loads(row[0]) for row in conn.execute("select payload_json from scene_observations")]
        state = conn.execute("select state from scene_analysis_jobs").fetchone()[0]
    assert sum(item["label"] == "face" for item in observations) == 5
    assert state == "complete"


def test_tracking_confirmation_uses_scene_confidence_not_alert_threshold(tmp_path):
    store = EventStore(tmp_path)
    event = create_event(store, 1000)
    store.enqueue_scene_tracking(event["id"], 1000, 1002)
    job = store.claim_scene_tracking("gate", "independent-worker")
    session = make_session(store)
    session.detector.config.confidence_threshold = .99
    session.config.confirmation_confidence_threshold = .65
    run_job(session, job, "independent-worker")
    objects = json.loads(store.get(event["id"])["objects_json"])
    tracking = next(item["object_tracking"] for item in objects if item.get("status") == "object_tracking")
    assert len(tracking["tracks"]) == 1
    with store._connect() as conn:
        acquired = [json.loads(row[0]) for row in conn.execute("select payload_json from scene_observations")]
    assert any(item.get("scene_confirmation_threshold") == .65 for item in acquired)
    assert all(item.get("alert_eligible") is False for item in acquired if item.get("frame_source") == "tracking")


def test_tracking_low_threshold_does_not_lower_scene_acquisition_floor(tmp_path):
    store=EventStore(tmp_path)
    event=create_event(store,1000)
    store.enqueue_scene_tracking(event["id"],1000,1002)
    job=store.claim_scene_tracking("gate","floor-worker")
    below={**person(),"confidence":.2}
    at_floor={**person(),"confidence":.25,"box":{"x1":60,"y1":10,"x2":80,"y2":70}}
    session=make_session(store,observations=[below,at_floor])
    session.config.low_confidence_threshold=.1
    session.detector.config.event_candidate_confidence_threshold=.25
    run_job(session,job,"floor-worker")
    with store._connect() as conn:
        acquired=[json.loads(row[0]) for row in conn.execute("select payload_json from scene_observations")]
    tracking=[item for item in acquired if item.get("frame_source")=="tracking"]
    assert len(tracking)==5
    assert all(item["confidence"]==.25 for item in tracking)
    assert all(item["temporal_candidate_threshold"]==.25 for item in tracking)


def test_person_arriving_after_cover_can_alert_after_temporal_confirmation(tmp_path):
    store = EventStore(tmp_path)
    event = store.add_event(camera_id="gate",kind="motion",objects_json="[]",
                            created_at=datetime.fromtimestamp(1000,timezone.utc).isoformat())
    store.enqueue_scene_tracking(event["id"],1000,1002)
    job = store.claim_scene_tracking("gate","late-person-worker")
    session = make_session(store)
    session.detector.detect = Mock(side_effect=[[],[person()],[person()],[person()],[person()]])
    run_job(session,job,"late-person-worker")
    with store._connect() as conn:
        acquired = [json.loads(row[0]) for row in conn.execute("select payload_json from scene_observations order by captured_epoch")]
    assert acquired[0]["alert_eligible"] is False
    assert acquired[0]["captured_at_epoch"] == 1000.5
    assert any(item["alert_eligible"] is True for item in acquired[1:])
    incident=store.scene_incident(event_id=event["id"])
    assert len(incident["scene_objects"]) == 1
    assert incident["alert_decisions"][0]["eligible"] is True
    assert any(item["eligible"] for item in incident["alert_decisions"][0]["objects"])


def test_outside_alert_zone_observations_never_gain_alert_eligibility_from_tracking(tmp_path):
    store = EventStore(tmp_path)
    event = create_event(store,1000)
    store.enqueue_scene_tracking(event["id"],1000,1002)
    job = store.claim_scene_tracking("gate","outside-worker")
    session = make_session(store)
    session.detector.config.require_incident_zone = True
    session.camera = CameraConfig(id="gate",name="Gate",stream_url="rtsp://example.invalid/main", zones=[{
        "name":"Door","behavior":"incident","points":[{"x":.8,"y":0},{"x":1,"y":0},{"x":1,"y":1},{"x":.8,"y":1}],
    }])
    run_job(session,job,"outside-worker")
    with store._connect() as conn:
        acquired = [json.loads(row[0]) for row in conn.execute("select payload_json from scene_observations")]
    observations = [item for item in acquired if item.get("frame_source") == "tracking"]
    assert len(observations) == 5
    assert all(item["alert_eligible"] is False for item in observations)
    assert observations[-1]["alert_confirmation_observations"] >= 2
    incident=store.scene_incident(event_id=event["id"])
    assert incident["scene_objects"]
    assert incident["alert_decisions"][0]["eligible"] is False


def test_recorded_analysis_window_extends_playback_through_empty_roll(tmp_path):
    store=EventStore(tmp_path)
    event=create_event(store,1000)
    before=store.scene_incident(event_id=event["id"])
    store.enqueue_scene_tracking(event["id"],990,1045)
    incident=store.scene_incident(event_id=event["id"])
    assert incident["revision"] > before["revision"]
    assert incident["start_epoch"] == 990
    assert incident["last_epoch"] == 1045
    assert datetime.fromisoformat(incident["episodes"][0]["start_at"]).timestamp() == 990
    assert datetime.fromisoformat(incident["episodes"][0]["end_at"]).timestamp() == 1045
    with store._connect() as conn:
        episode=conn.execute("select * from scene_episodes").fetchone()
        parent=conn.execute("select * from scene_incidents").fetchone()
        assert (episode["start_epoch"],episode["end_epoch"])==(990,1045)
        assert (parent["start_epoch"],parent["end_epoch"])==(990,1045)
        assert json.loads(episode["coverage_json"])["state"]=="incomplete"


def _track_keys(store):
    with store._connect() as conn:
        rows = conn.execute("select payload_json from scene_observations").fetchall()
    keys = []
    states = []
    for (payload,) in rows:
        item = json.loads(payload)
        if item.get("scene_track_key"):
            keys.append(item["scene_track_key"])
            states.append(item.get("track_state"))
    return keys, states


def _saved_tracking(store, event_id):
    row = store.get(int(event_id))
    for item in json.loads(row["objects_json"] or "[]"):
        if isinstance(item, dict) and item.get("status") == "object_tracking":
            return item["object_tracking"]
    raise AssertionError("tracking summary missing")


def test_abutting_ten_second_files_keep_one_confirmed_track(tmp_path):
    from survng.app.tracking_frames import CameraFrameTimeline
    store = EventStore(tmp_path)
    event = create_event(store, 1000)
    store.enqueue_scene_tracking(event["id"], 999, 1002)
    job = store.claim_scene_tracking("gate", "seam-worker")
    recorder = Mock()
    recorder.ffmpeg_path = "/usr/bin/ffmpeg"
    recorder.timestamp_health.return_value = {
        ("gate", "main"): {"last_rollover_at": "1970-01-01T00:16:40+00:00"}
    }
    recorder.recording_rows_between.return_value = [
        {"start_epoch": 990.0, "end_epoch": 1000.0, "path": "/no/such/a.mp4"},
        {"start_epoch": 1000.0, "end_epoch": 1010.0, "path": "/no/such/b.mp4"},
    ]
    timeline = CameraFrameTimeline(
        camera=CameraConfig(id="gate", name="Gate", stream_url="rtsp://example.invalid/main"),
        capture=Mock(), recorder=recorder, stop_event=threading.Event(), sample_fps=lambda: 2.0,
    )
    frame = np.zeros((100, 100, 3), dtype=np.uint8)
    timeline.remember(frame, 999.5, source="live")
    timeline.remember(frame, 1000.5, source="live")
    timeline.remember(frame, 1001.5, source="live")
    session = make_session(store)
    session.catchup_frame_provider = timeline.read_recorded_frames
    run_job(session, job, "seam-worker")
    keys, states = _track_keys(store)
    assert len(keys) == 3
    assert len(set(keys)) == 1
    assert "confirmed" in states
    scene = store.scene_incident(event_id=event["id"])
    assert scene["coverage"]["gaps"] == []


def test_open_file_pause_shorter_than_one_sample_keeps_the_track(tmp_path):
    from survng.app.object_track.types import TrackingFrameBatch
    store = EventStore(tmp_path)
    event = create_event(store, 1000)
    store.enqueue_scene_tracking(event["id"], 1000, 1002)
    job = store.claim_scene_tracking("gate", "pause-worker")
    session = make_session(store)
    frame = np.zeros((100, 100, 3), dtype=np.uint8)

    def frames(start, end, fps, width, *, after_epoch=None):
        if after_epoch is None or after_epoch < 1000.2:
            return TrackingFrameBatch(((1000.0, frame),), 1000.0, "missing_recording", 1000.2)
        return TrackingFrameBatch(
            tuple((t, frame) for t in (1000.5, 1001.0, 1001.5, 1002.0) if start <= t <= end and t > after_epoch),
            1002.0,
        )

    session.catchup_frame_provider = frames
    run_job(session, job, "pause-worker")
    keys, _states = _track_keys(store)
    assert keys
    assert len(set(keys)) == 1
    assert store.scene_incident(event_id=event["id"])["coverage"]["gaps"] == []


def test_hole_longer_than_lost_timeout_starts_a_new_track(tmp_path):
    store = EventStore(tmp_path)
    event = create_event(store, 1000)
    store.enqueue_scene_tracking(event["id"], 1000, 1006)
    job = store.claim_scene_tracking("gate", "hole-worker")
    session = make_session(store)
    frame = np.zeros((100, 100, 3), dtype=np.uint8)
    session.catchup_frame_provider = lambda start, end, fps, width, after_epoch=None: [
        (epoch, frame) for epoch in (1000.0, 1004.0) if start <= epoch <= end
    ]
    run_job(session, job, "hole-worker")
    keys, _states = _track_keys(store)
    assert len(keys) >= 2
    assert len({key.split(":")[2] for key in keys}) == 2
    gaps = store.scene_incident(event_id=event["id"])["coverage"]["gaps"]
    assert gaps and gaps[0]["reason"] == "missing_recording"


def test_reclaimed_scene_job_reseeds_the_confirmed_track(tmp_path):
    store = EventStore(tmp_path)
    event = create_event(store, 1000)
    store.enqueue_scene_tracking(event["id"], 1000, 1002)
    job = store.claim_scene_tracking("gate", "first-claim")
    session = make_session(store)

    def update(event_id, payload, objects):
        result = store.update_object_tracking(event_id, payload, objects)
        if payload["frames_processed"] >= 2:
            session._deadline = time.monotonic() - 1
        return result

    session.update_event = update
    run_job(session, job, "first-claim")
    resume = store.scene_track_resume(event["id"])
    assert resume["tracks"][0]["track_id"] == 1
    restarted = EventStore(tmp_path)
    resumed = restarted.claim_scene_tracking("gate", "second-claim")
    assert resumed is not None
    second = make_session(restarted)
    run_job(second, resumed, "second-claim", resume=restarted.scene_track_resume(event["id"]))
    keys, _states = _track_keys(restarted)
    assert keys
    assert len(set(keys)) == 1
    assert resume["scene_run_key"] in keys[0]
    saved = _saved_tracking(restarted, event["id"])
    assert datetime.fromisoformat(saved["analyzed_from"]).timestamp() <= 1000.5
    epochs = [sample[0] for sample in saved["tracks"][0]["box_history"]]
    assert min(epochs) <= 1000.5
    assert max(epochs) >= 1001.5


def test_scene_analysis_continues_after_recording_boundary(tmp_path):
    from survng.app.object_track.types import TrackingFrameBatch
    store=EventStore(tmp_path);event=create_event(store,1000)
    store.enqueue_scene_tracking(event['id'],1000,1002)
    job=store.claim_scene_tracking('gate','boundary-worker')
    session=make_session(store)
    frame=np.zeros((100,100,3),dtype=np.uint8)
    def frames(start,end,fps,width,*,after_epoch=None):
        if after_epoch is None or after_epoch<1001:
            return TrackingFrameBatch(((1000,frame),),1000,'recorder_epoch_changed',1001)
        return TrackingFrameBatch(tuple((t,frame) for t in (1001.5,1002) if t>after_epoch),1002)
    session.catchup_frame_provider=frames
    run_job(session,job,'boundary-worker')
    scene=store.scene_incident(event_id=event['id'])
    assert any(o['captured_at'].endswith('16:42+00:00') for s in scene['scene_objects'] for o in s['observations'])
    assert scene['coverage']['state']=='incomplete'
    assert scene['coverage']['gaps'][0]['reason']=='recorder_epoch_changed'
    assert EventStore(tmp_path).scene_incident(event_id=event['id'])['coverage']['gaps']==scene['coverage']['gaps']


@pytest.mark.parametrize(("end", "tail", "last", "gaps"), [
    (1000.799574089, "intact", 1000.45, 0),
    (1000.799574089, "cold", 1000.45, 0),
    (1000.799574089, "resume", 1000.45, 0),
    (1000.8001, "intact", 1000.80, 0),
    (1000.799574089, "missing", 1000.45, 1),
    (1000.799574089, "truncated", 1000.45, 1),
    (1000.799574089, "late", 1000.45, 1),
])
def test_checked_final_sample_just_outside_recorded_window(tmp_path, monkeypatch, end, tail, last, gaps):
    from survng.app.tracking_frames import CameraFrameTimeline

    store = EventStore(tmp_path)
    event = create_event(store, 1000)
    store.enqueue_scene_tracking(event["id"], 1000, end, deferred=True)
    incident = store.scene_incident(event_id=event["id"])["id"]
    store.request_incident_analysis(incident)
    job = store.claim_scene_tracking("gate", "worker", end_limit=end)
    session = make_session(store, observations=[])
    session.config = session.config.model_copy(update={"sample_fps": 3.0})
    path = tmp_path / "clip.mp4"
    path.touch()
    recorder = Mock(segment_seconds=10)
    recorder.recording_rows_between.return_value = [
        {"path": str(path), "start_epoch": 1000.0, "end_epoch": 1010.0},
    ]
    timeline = CameraFrameTimeline(
        camera=session.camera, capture=Mock(), recorder=recorder,
        stop_event=threading.Event(), sample_fps=lambda: 3.0,
    )
    frame = np.zeros((100, 100, 3), dtype=np.uint8)
    epochs = [1000.45000027] if tail == "resume" else [1000.15, 1000.45]
    if tail != "truncated":
        epochs.append(1001.1 if tail == "late" else 1000.80)

    def decode(path, *, start_epoch, **kwargs):
        return ((pts, frame) for pts in epochs if pts >= start_epoch)

    def read(start, end, fps, width, *, after_epoch=None):
        if after_epoch == 1000.45:
            if tail == "missing":
                recorder.recording_rows_between.return_value = []
            if tail == "cold":
                timeline._read_ahead = None
        return timeline.read_recorded_frames(start, end, fps, width, after_epoch=after_epoch)

    monkeypatch.setattr("survng.app.tracking_frames.sampled_video_frames", decode)
    if tail == "resume":
        first = make_session(store, observations=[], interrupt_after_first=True)
        first.config = session.config
        first.catchup_frame_provider = read
        run_job(first, job, "worker")
        job = store.claim_scene_tracking("gate", "worker", end_limit=end)
        # The analyzed timestamp is ISO-formatted, the cursor retains its full precision.
        assert (job["cursor_epoch"], job["analyzed_epoch"]) == (epochs[0], last)
        timeline._read_ahead = None
    session.catchup_frame_provider = read
    run_job(session, job, "worker")
    coverage = store.scene_incident(incident)["episodes"][0]["coverage"]
    assert len(coverage["gaps"]) == gaps
    assert coverage["state"] == ("incomplete" if gaps else "sampled")
    with store._connect() as conn:
        saved = conn.execute("select * from scene_analysis_jobs").fetchone()
        assert (saved["analyzed_epoch"], saved["state"], saved["lease_owner"]) == (last, "complete", "")
        if not gaps and end < 1000.8:
            # If this job extends, the first frame beyond the old end is still due.
            cursor = epochs[0] if tail == "resume" else last
            assert saved["cursor_epoch"] == cursor
            following = read(cursor + 1 / 3, 1001.0, 3.0, 1280, after_epoch=cursor)
            assert [pts for pts, _ in following] == [1000.80]


def test_unavailable_old_window_is_a_gap_not_analyzed_empty_video(tmp_path):
    store=EventStore(tmp_path);event=create_event(store,1000)
    store.enqueue_scene_tracking(event['id'],990,999)
    job=store.claim_scene_tracking('gate','gap-worker')
    session=make_session(store)
    from survng.app.tracking_frames import CameraFrameTimeline
    recorder = Mock(segment_seconds=300.0)
    recorder.recording_rows_between.return_value = []
    timeline = CameraFrameTimeline(
        camera=session.camera, capture=Mock(), recorder=recorder,
        stop_event=threading.Event(), sample_fps=lambda: 2.0,
    )
    session.catchup_frame_provider = timeline.read_recorded_frames
    session.update_event = Mock(wraps=session.update_event)
    run_job(session,job,'gap-worker')
    scene=store.scene_incident(event_id=event['id'])
    assert scene['coverage']['state']=='incomplete'
    assert scene['coverage']['gaps']
    updates = [call.args[1] for call in session.update_event.call_args_list]
    # Commit each new gap once, even with immediate persistence enabled.
    checkpoints = [u["scene_cursor_epoch"] for u in updates
                   if u["state"] == "active" and u["coverage_gaps"]]
    # The last half-second advances the cursor without opening another gap.
    assert checkpoints == [994.0, 998.5, 999.0]
    assert updates[-1]["state"] == "complete"
    with store._connect() as conn:
        job=conn.execute('select * from scene_analysis_jobs').fetchone()
        assert job['cursor_epoch']==999
        assert job['state']=='complete'
    assert scene['coverage']['analyzed_through'] is None


def test_restart_after_gap_does_not_call_skipped_frames_analyzed(tmp_path):
    store=EventStore(tmp_path);event=create_event(store,1000)
    store.enqueue_scene_tracking(event['id'],990,999)
    job=store.claim_scene_tracking('gate','first-worker')
    session=make_session(store);session.catchup_frame_provider=lambda *_args,**_kwargs: []
    run_job(session,job,'first-worker')
    restarted=EventStore(tmp_path)
    restarted.enqueue_scene_tracking(event['id'],990,1002)
    next_job=restarted.claim_scene_tracking('gate','second-worker')
    assert next_job['cursor_epoch']==999
    assert next_job['analyzed_epoch'] is None
    session=make_session(restarted);session.catchup_frame_provider=lambda *_args,**_kwargs: []
    run_job(session,next_job,'second-worker')
    scene=restarted.scene_incident(event_id=event['id'])
    assert scene['coverage']['analyzed_through'] is None
    assert scene['coverage']['gaps'][0]['start_at']
    assert min(g['start_epoch'] for g in scene['coverage']['gaps'])==990
    assert max(g['end_epoch'] for g in scene['coverage']['gaps'])==1002


def test_expired_decode_budget_does_not_skip_unread_recording(tmp_path):
    store=EventStore(tmp_path);event=create_event(store,1000)
    store.enqueue_scene_tracking(event['id'],1000,1002)
    job=store.claim_scene_tracking('gate','budget-worker')
    session=make_session(store)
    def exhausted(*_args,**_kwargs):
        session._deadline=time.monotonic()-1
        return []
    session.catchup_frame_provider=exhausted
    run_job(session,job,'budget-worker')
    with store._connect() as conn:
        retained=conn.execute('select * from scene_analysis_jobs').fetchone()
        assert retained['cursor_epoch'] is None
        assert json.loads(retained['coverage_gaps_json'])==[]
        assert retained['state']=='queued'


def test_rewound_preroll_progress_is_not_replaced_by_old_analysis_time(tmp_path):
    store=EventStore(tmp_path);event=create_event(store,1000)
    store.enqueue_scene_tracking(event['id'],990,1002)
    job=store.claim_scene_tracking('gate','rewound-worker')
    store.update_object_tracking(event['id'],{
        'scene_analysis_job':{'episode_id':job['episode_id'],'lease_owner':'rewound-worker'},
        'state':'interrupted','completion_reason':'processing_budget_exhausted',
        'analyzed_through':datetime.fromtimestamp(1000,timezone.utc).isoformat(),
        'scene_cursor_epoch':989.75,
    })
    with store._connect() as conn:
        retained=conn.execute('select * from scene_analysis_jobs').fetchone()
        assert retained['cursor_epoch'] is None
        assert retained['analyzed_epoch']==1000


def test_tracking_stamps_reid_relinks_only_when_incidents_may_follow_them(tmp_path):
    def relinking(session):
        create = session.tracker_registry.create

        def wrapped(*args):
            tracker = create(*args)
            update = tracker.update

            def relinked(*inner, **kwargs):
                # As if every tracklet had been recognised as track 2, itself
                # relinked to track 1: the link names the track it came from.
                return [{**item, "entity_relink": {"source_track_id": 2, "entity_id": 1, "gap_seconds": 7.0,
                                                   "similarity": .9}} for item in update(*inner, **kwargs)]
            tracker.update = relinked
            return tracker
        session.tracker_registry.create = wrapped
        return session

    stamped = {}
    for enabled in (False, True):
        store = EventStore(tmp_path / str(enabled))
        event = create_event(store, 1000)
        store.enqueue_scene_tracking(event["id"], 1000, 1002)
        job = store.claim_scene_tracking("gate", "relink-worker")
        session = relinking(make_session(store))
        session.config.entity_relink_joins_objects = enabled
        run_job(session, job, "relink-worker")
        with store._connect() as conn:
            stamped[enabled] = [json.loads(row[0]) for row in conn.execute("select payload_json from scene_observations")
                                if json.loads(row[0]).get("frame_source") in {"tracking", "recorded_main"}]
    assert stamped[False] and not any("reid_relink" in item for item in stamped[False])
    links = [item["reid_relink"] for item in stamped[True]]
    assert links and all(link["track_key"].rsplit(":", 1)[1] == "2" and link["track_key"].startswith("tracking:")
                         and (link["gap_seconds"], link["similarity"]) == (7.0, .9) for link in links)
    assert {link["track_key"].rsplit(":", 1)[0] for link in links} == {
        item["scene_track_key"].rsplit(":", 1)[0] for item in stamped[True]}


def test_cold_main_waits_for_long_recording_before_buffered_frames(tmp_path, monkeypatch):
    from survng.app.tracking_frames import CameraFrameTimeline

    store = EventStore(tmp_path)
    start = time.time() - 30.0
    event = create_event(store, start + 3.5)
    store.enqueue_scene_tracking(event["id"], start, start + 5)
    job = store.claim_scene_tracking("gate", "cold-worker")
    session = make_session(store)
    recorder = Mock(segment_seconds=60.0)
    file = tmp_path / "segment.mp4"
    file.touch()
    requests = []

    def rows(_camera, begin, end, **kwargs):
        requests.append(begin)
        if len(requests) <= 2:
            return []
        return [{"path": str(file), "start_epoch": start, "end_epoch": start + 6}]

    recorder.recording_rows_between.side_effect = rows
    timeline = CameraFrameTimeline(
        camera=session.camera, capture=Mock(), recorder=recorder,
        stop_event=threading.Event(), sample_fps=lambda: 2.0,
    )
    frame = np.zeros((100, 100, 3), dtype=np.uint8)
    # Main capture warmed only at the trigger. The next read has no
    # buffered frame either, but the recorder still owns the whole prefix.
    timeline.remember(frame, start + 3.5)

    def read(*args, **kwargs):
        batch = timeline.read_recorded_frames(*args, **kwargs)
        timeline.frames.clear()
        return batch

    def samples(_path, **kwargs):
        return [(start + i / 2, frame) for i in range(12) if start + i / 2 >= kwargs["start_epoch"]]

    monkeypatch.setattr("survng.app.tracking_frames.sampled_video_frames", samples)
    monkeypatch.setattr("survng.app.object_track.session.TRACKING_CATCHUP_RETRY_SECONDS", 0.01)
    session.catchup_frame_provider = read
    run_job(session, job, "cold-worker")
    assert requests[:3] == [start, start, start]
    assert store.scene_incident(event_id=event["id"])["coverage"]["gaps"] == []
    assert _saved_tracking(store, event["id"])["frames_processed"] == 10


@pytest.mark.parametrize("live_restart", [False, True])
def test_still_open_main_timeout_keeps_cursor_for_next_claim(tmp_path, monkeypatch, live_restart):
    from survng.app.tracking_frames import CameraFrameTimeline

    store = EventStore(tmp_path)
    start = int(time.time()) - 30
    event = create_event(store, start)
    store.enqueue_scene_tracking(event["id"], start, start + 5)
    job = store.claim_scene_tracking("gate", "waiting-worker")
    session = make_session(store)
    recorder = Mock(segment_seconds=60.0)
    recorder.recording_rows_between.return_value = []
    timeline = CameraFrameTimeline(
        camera=session.camera, capture=Mock(), recorder=recorder,
        stop_event=threading.Event(), sample_fps=lambda: 2.0,
    )
    if live_restart:
        timeline.clear("live", captured_at=start + 3)
    session.catchup_frame_provider = timeline.read_recorded_frames
    monkeypatch.setattr("survng.app.object_track.session.TRACKING_CATCHUP_RETRY_SECONDS", 0.01)
    monkeypatch.setattr("survng.app.object_track.session.TRACKING_CATCHUP_SETTLE_SECONDS", 0.03)
    run_job(session, job, "waiting-worker")
    with store._connect() as conn:
        persisted = conn.execute("select * from scene_analysis_jobs").fetchone()
        assert persisted["state"] == "queued"
        assert persisted["cursor_epoch"] is None
        assert persisted["analyzed_epoch"] is None
        assert json.loads(persisted["coverage_gaps_json"]) == []
        conn.execute("update scene_analysis_jobs set retry_at=0")

    # Once indexed, read the prefix, cross any boundary and finish the job.
    path = tmp_path / "segment.mp4"
    path.touch()
    recorder.recording_rows_between.return_value = [
        {"path": str(path), "start_epoch": start, "end_epoch": start + 6},
    ]
    frame = np.zeros((100, 100, 3), dtype=np.uint8)

    def samples(_path, **kwargs):
        return [(start + i / 2, frame) for i in range(12) if start + i / 2 >= kwargs["start_epoch"]]

    monkeypatch.setattr("survng.app.tracking_frames.sampled_video_frames", samples)
    resumed = make_session(store)
    resumed.catchup_frame_provider = timeline.read_recorded_frames
    job = store.claim_scene_tracking("gate", "indexed-worker")
    run_job(resumed, job, "indexed-worker")
    with store._connect() as conn:
        persisted = conn.execute("select * from scene_analysis_jobs").fetchone()
        assert persisted["state"] == "complete"
        assert persisted["analyzed_epoch"] == start + 4.5
        assert json.loads(persisted["coverage_gaps_json"]) == []
    saved = _saved_tracking(store, event["id"])
    assert datetime.fromisoformat(saved["analyzed_from"]).timestamp() == start


def test_new_job_filters_pre_window_samples_before_one_frame_cap(tmp_path):
    from survng.app.object_track.types import TrackingFrameBatch

    store = EventStore(tmp_path)
    event = create_event(store, 1000)
    store.enqueue_scene_tracking(event["id"], 1000, 1001)
    job = store.claim_scene_tracking("gate", "overlap-worker")
    session = make_session(store)
    session.config.max_catchup_frames_per_tick = 1
    frame = np.zeros((100, 100, 3), dtype=np.uint8)

    def read(start, end, fps, width, *, after_epoch):
        frames = tuple((t, frame) for t in (999.95, 1000.45, 1000.95) if after_epoch < t <= end)
        return TrackingFrameBatch(frames, frames[-1][0] if frames else start)

    session.catchup_frame_provider = read
    run_job(session, job, "overlap-worker")
    saved = _saved_tracking(store, event["id"])
    assert datetime.fromisoformat(saved["analyzed_from"]).timestamp() == 1000.45
    assert saved["frames_processed"] == 2


def _tracking_frames(count, **extra):
    samples, observations = [], []
    for number in range(count):
        at = 1000.125 + number / 4
        observations.append({**person(), "frame_source": "recorded_main", "captured_at_epoch": at,
                             "scene_track_key": "tracking:1:run:1", "alert_eligible": True,
                             "snapshot_visible": False, **extra})
        samples.append({"id": f"frame-{number}", "captured_epoch": at, "status": "complete",
                        "metadata": {"source": "recorded_main"}})
    return {"state": "active", "scene_samples": samples, "scene_observations": observations}


@pytest.mark.parametrize("demand", [False, True])
@pytest.mark.parametrize("eligible", [False, True])
@pytest.mark.parametrize("count", [1, 6])
def test_fresh_tracking_context_matches_full_projection(tmp_path, monkeypatch, demand, eligible, count):
    import random
    import uuid

    # Compare both admission modes with a forced second projection. Freeze
    # generated keys and clocks so notification revisions also compare exactly.
    def run(path, replay):
        rng = random.Random(77)
        monkeypatch.setattr(uuid, "uuid4", lambda: uuid.UUID(int=rng.getrandbits(128)))
        monkeypatch.setattr(time, "time", lambda: 1100.)
        store = EventStore(path)
        event = create_event(store, 1000)
        store.enqueue_scene_tracking(event["id"], 1000, 1080)
        job = store.claim_scene_tracking("gate", "worker", end_limit=1080)
        lease = {"episode_id": job["episode_id"], "lease_owner": "worker"}
        with store._connect() as conn:
            if demand:
                conn.execute("update scene_analysis_jobs set admission='demand',request_end_epoch=1080")
            conn.execute("delete from scene_notification_outbox")
            conn.execute("delete from event_evidence_outbox")
        if replay:
            monkeypatch.setattr(store, "_context_already_projected", lambda *_: False)
        project = Mock(wraps=store._scene_project)
        monkeypatch.setattr(store, "_scene_project", project)
        frames = _tracking_frames(count, zones=["gate"], alert_eligible=eligible)
        store.update_object_tracking(event["id"], {**frames, "scene_analysis_job": lease})
        assert sum(bool(c.kwargs.get("context_only")) for c in project.call_args_list) == int(replay)
        assert bool(store.scene_pending_notifications()) == (not demand)
        with store._connect() as conn:
            return {table: [tuple(row) for row in conn.execute("select * from " + table)] for table in (
                "scene_incidents", "scene_episodes", "scene_observations", "scene_observation_zones",
                "scene_objects", "scene_track_aliases", "scene_alert_state", "scene_live_outcomes",
                "scene_observation_decisions", "scene_retrospective_decisions", "scene_notification_outbox",
                "event_evidence_outbox", "acquired_sample_events", "acquired_sample_episodes",
            )}

    assert run(tmp_path / "reuse", False) == run(tmp_path / "replay", True)


@pytest.mark.parametrize("change", ["missing_alias", "late_frame"])
def test_fresh_tracking_context_replays_changed_or_mixed_evidence(tmp_path, monkeypatch, change):
    store = EventStore(tmp_path)
    event = create_event(store, 1000)
    store.enqueue_scene_tracking(event["id"], 1000, 1080)
    job = store.claim_scene_tracking("gate", "worker", end_limit=1080)
    lease = {"episode_id": job["episode_id"], "lease_owner": "worker"}
    track = f"{event['id']}:tracking:1:run:1"
    if change == "missing_alias":
        context = store._project_acquired_context

        def invalidate(conn, *args, **kwargs):
            assert conn.execute("delete from scene_track_aliases where track_key=?", (track,)).rowcount == 1
            return context(conn, *args, **kwargs)

        monkeypatch.setattr(store, "_project_acquired_context", invalidate)
    else:
        store.acquire_scene_sample(sample_id="late", camera_id="gate", captured_epoch=1000.5,
                                   source="recorded_main", status="complete", observations=[person()])
    project = Mock(wraps=store._scene_project)
    monkeypatch.setattr(store, "_scene_project", project)
    store.update_object_tracking(event["id"], {**_tracking_frames(6), "scene_analysis_job": lease})
    assert any(c.kwargs.get("context_only") for c in project.call_args_list)
    with store._connect() as conn:
        assert conn.execute("select 1 from scene_track_aliases where track_key=?", (track,)).fetchone()
        if change == "late_frame":
            assert conn.execute("select 1 from acquired_sample_events where sample_id='late' and event_id=?",
                                (event["id"],)).fetchone()
            assert conn.execute("select 1 from scene_observations where captured_epoch=1000.5").fetchone()


def test_context_claim_rechecks_a_page_changed_during_ingest(tmp_path, monkeypatch):
    store = EventStore(tmp_path)
    event = create_event(store, 1000)
    store.enqueue_scene_tracking(event["id"], 1000, 1080)
    job = store.claim_scene_tracking("gate", "worker")
    lease = {"episode_id": job["episode_id"], "lease_owner": "worker"}
    project = store._project_acquired_context
    claimed = []

    def overlap(conn, episode, anchor, samples, **kwargs):
        claimed.append(samples[0]["id"])
        conn.execute("insert into acquired_sample_episodes values(?,?)", (claimed[-1], episode["id"]))
        return project(conn, episode, anchor, samples, **kwargs)

    monkeypatch.setattr(store, "_project_acquired_context", overlap)
    store.update_object_tracking(event["id"], {**_tracking_frames(6), "scene_analysis_job": lease})
    assert claimed
    with store._connect() as conn:
        assert conn.execute("select count(*) from acquired_sample_episodes where episode_id=? and sample_id like 'frame-%'",
                            (job["episode_id"],)).fetchone()[0] == 6


def test_checkpoint_reuses_only_confirmed_context_links_and_forgets_them_on_finish(tmp_path):
    store = EventStore(tmp_path)
    event = create_event(store, 1000)
    store.enqueue_scene_tracking(event["id"], 1000, 1100)
    job = store.claim_scene_tracking("gate", "worker", end_limit=1100)
    episode = job["episode_id"]
    lease = {"episode_id": episode, "lease_owner": "worker"}

    def save(**fields):
        store.update_object_tracking(event["id"], {"state": "active", "scene_analysis_job": lease, **fields})

    save(**_tracking_frames(40))

    def known():
        with store._connect() as conn:
            row = conn.execute("select sample_ids from scene_tracking_context where episode_id=?", (episode,)).fetchone()
            return set(json.loads(row[0])) if row else set()

    assert {f"frame-{i}" for i in range(40)} <= known()
    # An older or equal timestamp is still new context. A second camera
    # sharing that instant must stay out of the episode.
    for key, camera in (("late", "gate"), ("same-time", "gate"), ("wrong-camera", "back")):
        store.acquire_scene_sample(sample_id=key, camera_id=camera, captured_epoch=1000.125,
                                   source="recorded_main", status="complete", observations=[])
    save()
    assert {"late", "same-time"} <= known()
    assert "wrong-camera" not in known()
    with store._connect() as conn:
        conn.execute("delete from acquired_sample_episodes where sample_id='late'")
        conn.rollback()
    assert "late" in known()
    with store._connect() as conn:
        conn.execute("delete from acquired_sample_episodes where sample_id='late'")
    assert not known()
    save()
    with store._connect() as conn:
        assert conn.execute("select 1 from acquired_sample_episodes where episode_id=? and sample_id='late'",
                            (episode,)).fetchone()
    assert "late" in known()
    save(state="complete", window_end_epoch=1100, scene_cursor_epoch=1100)
    assert not known()


def test_checkpoint_never_treats_an_unfinished_context_page_as_claimed(tmp_path):
    store = EventStore(tmp_path)
    event = create_event(store, 1000)
    store.enqueue_scene_tracking(event["id"], 1000, 1100)
    job = store.claim_scene_tracking("gate", "worker", end_limit=1100)
    episode = job["episode_id"]
    payload = {"state": "active", "scene_analysis_job": {"episode_id": episode, "lease_owner": "worker"}}
    with store._connect() as conn:
        conn.executemany("insert into acquired_samples values(?,'gate',1001,'recorded_main','complete','{}','','',0)",
                         [(f"extra-{i}",) for i in range(205)])
    store.update_object_tracking(event["id"], payload)
    with store._connect() as conn:
        assert not conn.execute("select 1 from scene_tracking_context where episode_id=?", (episode,)).fetchone()
    store.update_object_tracking(event["id"], payload)
    with store._connect() as conn:
        assert conn.execute("select count(*) from acquired_sample_episodes where episode_id=? and sample_id like 'extra-%'",
                            (episode,)).fetchone()[0] == 205


def test_fresh_tracking_reuses_inserted_frames_and_loads_unrelated_context(tmp_path, monkeypatch):
    store = EventStore(tmp_path)
    event = create_event(store, 1000)
    store.acquire_scene_sample(sample_id="other", camera_id="gate", captured_epoch=1000.2,
                               source="recorded_main", status="complete", observations=[])
    from survng.app import main_database
    from survng.app.perf_samples import SlowSiteTable

    table = SlowSiteTable("database transaction", 0)
    monkeypatch.setattr(main_database, "SLOW_TRANSACTION_MS", 0)
    monkeypatch.setattr(main_database, "SLOW_TRANSACTIONS", table)
    reads = []
    load = store._sample_payloads

    def record(conn, ids):
        reads.extend(ids)
        return load(conn, ids)

    # Establishment can assign roles on decoded observations. The context
    # pass must receive the original evidence, as a database reread would.
    from survng.app.event_store import scene_admission

    evaluate = scene_admission.evaluate_scene_establishment
    project = store._project_acquired_context
    roles = []

    def assign_roles(samples, **kwargs):
        result = evaluate(samples, **kwargs)
        for sample in samples:
            for observation in sample["observations"]:
                observation["activity_role"] = "scene_context"
        return result

    def capture(conn, episode, anchor, samples, **kwargs):
        roles.extend(o.get("activity_role") for s in samples for o in s["observations"])
        return project(conn, episode, anchor, samples, **kwargs)

    monkeypatch.setattr(scene_admission, "evaluate_scene_establishment", assign_roles)
    monkeypatch.setattr(store, "_project_acquired_context", capture)
    monkeypatch.setattr(store, "_sample_payloads", record)
    payload = _tracking_frames(40)
    store.update_object_tracking(event["id"], payload)
    metrics = next(row for row in table.snapshot()["sites"] if "update_object_tracking" in row["site"])
    assert metrics["last_new_samples_count"] == metrics["last_context_reused_count"] == 40
    assert metrics["last_writer_cpu_ms"] > 0
    assert metrics["last_context_reads_count"] == 1
    assert metrics["last_projected_new_count"] == 40
    assert roles == [None] * 40
    assert reads.count("other") == 1
    assert not set(reads).intersection(s["id"] for s in payload["scene_samples"])
    with store._connect() as conn:
        assert conn.execute("select count(*) from acquired_sample_episodes where sample_id='other'").fetchone()[0] == 1
        assert conn.execute("select count(distinct object_id) from scene_observations "
                            "where track_key like '%:tracking:%'").fetchone()[0] == 1


def test_single_tracking_frame_reuses_only_the_fresh_acquisition(tmp_path, monkeypatch):
    store = EventStore(tmp_path)
    event = create_event(store, 1000)
    store.enqueue_scene_tracking(event["id"], 1000, 1045)
    job = store.claim_scene_tracking("gate", "worker")
    payload = _tracking_frames(1)
    payload["scene_analysis_job"] = {"episode_id": job["episode_id"], "lease_owner": "worker"}
    frame = payload["scene_samples"][0]
    frame["metadata"]["activity_witnesses"] = [{"key": 1}, {"key": 1}]
    read = store._sample_payload
    page = store._sample_payloads
    loaded = []

    def one(conn, key):
        sample = read(conn, key)
        if sample:
            loaded.append(sample["id"])
        return sample

    def many(conn, keys):
        samples = page(conn, keys)
        loaded.extend(sample["id"] for sample in samples)
        return samples

    monkeypatch.setattr(store, "_sample_payload", one)
    monkeypatch.setattr(store, "_sample_payloads", many)
    store.update_object_tracking(event["id"], payload)
    assert frame["id"] not in loaded
    frame["metadata"]["activity_witnesses"].append({"key": 2})
    store.update_object_tracking(event["id"], payload)
    assert frame["id"] in loaded
    saved = store.scene_sample(frame["id"])
    assert len(saved["observations"]) == 1
    assert sorted(w["key"] for w in saved["metadata"]["activity_witnesses"]) == [1, 2]
    frame["captured_epoch"] += 1
    with pytest.raises(ValueError, match="acquisition identity collision"):
        store.update_object_tracking(event["id"], payload)
    assert store.scene_sample(frame["id"]) == saved


def test_recorded_projection_batches_established_tracks(tmp_path):
    store = EventStore(tmp_path)
    event = create_event(store, 1000)
    connect = store._connect
    calls = []

    def measured():
        conn = connect()
        execute = conn.execute

        def record(sql, *args):
            calls.append(sql)
            return execute(sql, *args)

        conn.execute = record
        return conn

    store._connect = measured
    for at in (1000.125, 1000.625):
        payload = _tracking_frames(1)
        payload["scene_samples"][0].update(id=f"frame-{at}", captured_epoch=at)
        item = payload["scene_observations"][0]
        payload["scene_observations"] = [
            dict(item, captured_at_epoch=at, scene_track_key=f"tracking:1:run:{i}",
                 box=dict(x1=i * 20, x2=i * 20 + 15, y1=10, y2=70))
            for i in range(5)
        ]
        calls.clear()
        store.update_object_tracking(event["id"], payload)
    with connect() as conn:
        rows = conn.execute("select count(*),count(distinct object_id) from scene_observations "
                            "where track_key like '%:tracking:%' group by track_key").fetchall()
        assert [tuple(r) for r in rows] == [(2, 1)] * 5
    assert sum("into scene_observations(" in sql for sql in calls) == 1


@pytest.mark.parametrize("established", [False, True])
def test_pending_context_batches_tracks_and_retries_atomically(tmp_path, monkeypatch, established):
    import sys

    store = EventStore(tmp_path)
    event = create_event(store, 1000)
    def frame(at):
        return [
            dict(person(), captured_at_epoch=at, scene_track_key=f"tracking:1:run:{i}",
                 frame_source="recorded_main", frame_timestamp_exact=True, recording_path="clip.mp4",
                 box=dict(x1=x, x2=x+15, y1=10, y2=70))
            for i, x in enumerate((35, 70))
        ]

    if established:
        payload = _tracking_frames(1)
        payload["scene_observations"] = frame(1000.125)
        store.update_object_tracking(event["id"], payload)
    for number in range(16):
        at = 1000.375 + number / 4
        store.acquire_scene_sample(
            sample_id=f"late-{number}", camera_id="gate", captured_epoch=at,
            source="recorded_main", status="complete", observations=frame(at),
        )
    with store._connect() as conn:
        conn.execute(
            "insert into scene_context_projection_jobs(episode_id,anchor_event_id,context_start,context_end,created_at) "
            "select episode_id,event_id,1000.25,1005,0 from scene_event_membership where event_id=?",
            (event["id"],),
        )

    project = store._project_acquired_context
    interval = sys.getswitchinterval()

    def fail_after_insert(*args, **kwargs):
        project(*args, **kwargs)
        raise RuntimeError("interrupted projection")

    with monkeypatch.context() as patch:
        patch.setattr(store, "_project_acquired_context", fail_after_insert)
        with pytest.raises(RuntimeError, match="interrupted projection"):
            store.project_pending_scene_context()
    assert sys.getswitchinterval() == interval
    with store._connect() as conn:
        assert not conn.execute("select 1 from acquired_sample_episodes where sample_id like 'late-%'").fetchone()
        assert not conn.execute("select 1 from scene_observations where captured_epoch>=1000.25").fetchone()

    statements = []
    writer = store._connect()
    writer.set_trace_callback(statements.append)
    with monkeypatch.context() as patch:
        patch.setattr(store, "_connect", lambda: writer)
        assert store.project_pending_scene_context() == 16
    assert sys.getswitchinterval() == interval
    assert store.project_pending_scene_context() == 0
    with store._connect() as conn:
        rows = conn.execute("select track_key,object_id,count(*) from scene_observations "
                            "where track_key like '%:tracking:%' group by track_key,object_id").fetchall()
        assert [r[2] for r in rows] == [17 if established else 16] * 2
        assert len({r[0] for r in rows}) == len({r[1] for r in rows}) == 2
        assert not conn.execute("pragma foreign_key_check").fetchall()
    inserts = sum("into scene_observations(" in sql for sql in statements)
    assert 0 < inserts <= (1 if established else 6)


@pytest.mark.parametrize("count", [40, 408])
def test_tracking_batches_projection_writes_without_marking_live_decisions(tmp_path, count):
    store = EventStore(tmp_path)
    event = create_event(store, 1000)
    original = _tracking_frames(1, zones=["gate"])
    store.update_object_tracking(event["id"], original)
    store.enqueue_scene_tracking(event["id"], 1000, 1060, deferred=True)
    incident = store.scene_incident(event_id=event["id"])["id"]
    store.request_incident_analysis(incident)
    job = store.claim_scene_tracking("gate", "worker")
    assert job["admission"] == "demand"
    payload = _tracking_frames(count, zones=["gate"])
    payload["scene_analysis_job"] = {"episode_id": job["episode_id"], "lease_owner": "worker"}
    # Replay a live decision and add a different policy on the same sighting.
    payload["scene_observations"].append({**payload["scene_observations"][0], "alert_eligible": False})
    calls = []
    connect = store._connect

    def measured():
        conn = connect()
        execute, many = conn.execute, conn.executemany

        def record(sql, *args):
            calls.append(sql)
            return execute(sql, *args)

        def record_many(sql, rows):
            rows = list(rows)
            calls.extend([sql] * len(rows))
            return many(sql, rows)

        conn.execute, conn.executemany = record, record_many
        return conn

    store._connect = measured
    store.update_object_tracking(event["id"], payload)
    with connect() as conn:
        decisions = conn.execute(
            "select o.captured_epoch,d.payload_json,r.decision_id from scene_observations o "
            "join scene_observation_decisions d on d.observation_id=o.id "
            "left join scene_retrospective_decisions r on r.decision_id=d.id "
            "where o.track_key like '%:tracking:%' order by o.captured_epoch,d.rowid").fetchall()
        assert len(decisions) == count + 1
        assert [json.loads(r[1])["eligible"] for r in decisions[:2]] == [True, False]
        assert [r[0] for r in decisions if r[2] is None] == [1000.125]
        assert conn.execute("select count(*) from scene_observation_zones where zone='gate'").fetchone()[0] == count
        assert not conn.execute("pragma foreign_key_check").fetchall()
    assert 0 < sum("where object_id=(select object_id from scene_track_aliases" in sql
                   for sql in calls) <= 2
    assert 0 < sum("into scene_observations(" in sql for sql in calls) <= count // 80 + 2
    for table in ("scene_observation_decisions", "scene_retrospective_decisions", "scene_observation_zones"):
        assert 0 < sum(f"into {table}" in sql for sql in calls) <= count // 200 + 2, table


def test_tracking_acquisition_batches_sql_and_avoids_writer_callbacks(tmp_path, monkeypatch):
    from survng.app.main_database import MainDatabaseConnection

    callbacks = []
    authorize = MainDatabaseConnection._authorize

    def counted(conn, action, *args):
        if conn.in_transaction:
            callbacks.append(action)
        return authorize(conn, action, *args)

    monkeypatch.setattr(MainDatabaseConnection, "_authorize", counted)
    counts = []
    for count in (4, 40):
        store = EventStore(tmp_path / str(count))
        event = create_event(store, 1000)
        statements = []
        connect = store._connect

        def measured():
            conn = connect()
            execute = conn.execute

            def record(sql, *args):
                if any(table in sql.lower() for table in ("acquired_sample", "acquired_observation", "scene_activity_measurements")):
                    statements.append(sql)
                return execute(sql, *args)

            conn.execute = record
            return conn

        callbacks.clear()
        store._connect = measured
        store.update_object_tracking(event["id"], _tracking_frames(count))
        counts.append(len(statements))
        assert not callbacks
        with connect() as conn:
            for table in ("acquired_sample_events", "acquired_sample_episodes", "acquired_sample_observations"):
                assert conn.execute(f"select count(*) from {table} where sample_id like 'frame-%'").fetchone()[0] == count
    assert 0 < counts[0] == counts[1], counts


def test_new_tracking_samples_match_individual_acquisition(tmp_path):
    # Exercise multiple pages, measured and empty frames, a replay and a
    # previously acquired sample with an extra analysis of that capture.
    payload = _tracking_frames(105, recording_path="recordings/gate.mp4")
    payload["scene_observations"].pop(3)
    payload["scene_samples"][4]["metadata"]["activity_witnesses"] = [{"n": 2}, {"n": 1}, {"n": 2}]
    payload["scene_samples"][5]["status"] = "failed"
    # Multiple boxes on one sample must come back in ledger order, including
    # normalized JSON values and path fields independent of the input objects.
    original = payload["scene_observations"][6]
    for x in (80, 55, 35):
        payload["scene_observations"].append({
            **original, "box": {**original["box"], "x1": x, "x2": x + 10},
            "zones": ("gate", "drive"), "scene_track_key": f"tracking:1:run:{x}",
        })
    snapshots = []
    for batched in (False, True):
        root = tmp_path / str(batched)
        store = EventStore(root)
        event = create_event(store, 1000)
        (root / "recordings").mkdir()
        (root / "recordings/gate.mp4").write_bytes(b"recorded")
        store.acquire_scene_sample(sample_id="frame-0", camera_id="gate", captured_epoch=1000.125,
                                   source="recorded_main", status="complete", observations=[])
        acquire = store._acquire_new_frames
        batches = []

        def measure(*args):
            result = acquire(*args) if batched else {}
            batches.append(len(result))
            return result

        store._acquire_new_frames = measure
        with store._recording_write("", payload) as conn:
            conn.execute("begin immediate")
            row = conn.execute("select * from events where id=?", (event["id"],)).fetchone()
            objects = [{"status": "object_tracking", "object_tracking": payload}]
            for _ in range(2):
                samples = store._acquire_event_samples(conn, row, objects)
                for sample in samples:
                    sample.pop("created_at")
                snapshots.append((samples, list(map(tuple, conn.execute(
                    "select * from acquired_sample_events order by sample_id,event_id")))))
            assert not conn.execute("pragma foreign_key_check").fetchall()
        assert batches == ([103, 0] if batched else [0, 0])
    assert snapshots[:2] == snapshots[2:]
    assert sum(s["created"] for s in snapshots[2][0]) == 106
    assert not any(s["created"] for s in snapshots[3][0])


def test_tracking_collision_rolls_back_new_frames_and_metadata(tmp_path):
    store = EventStore(tmp_path)
    event = create_event(store, 1000)
    payload = _tracking_frames(6)
    payload["scene_samples"][-1]["id"] = "frame-0"
    with pytest.raises(ValueError, match="acquisition identity collision"):
        store.update_object_tracking(event["id"], payload)
    with store._connect() as conn:
        assert conn.execute("select count(*) from acquired_samples where id like 'frame-%'").fetchone()[0] == 0
        assert conn.execute("select objects_json from events where id=?", (event["id"],)).fetchone()[0] == event["objects_json"]


def test_tracking_batch_preserves_refused_recording_and_its_retry(tmp_path):
    store = EventStore(tmp_path)
    event = create_event(store, 1000)
    clip = tmp_path / "recordings" / ("20260105-000000.000000+0000-" + "a"*32 + "-000000001.mp4")
    clip.parent.mkdir()
    clip.write_bytes(b"recorded")
    payload = _tracking_frames(4, recording_path=str(clip))
    with store._recordings.locks.exclusive([str(clip)]):
        store.update_object_tracking(event["id"], payload)
    assert all(not store.scene_sample(f"frame-{i}")["observations"][0]["recording_path"] for i in range(4))
    store.update_object_tracking(event["id"], payload)
    assert all(store.scene_sample(f"frame-{i}")["observations"][0]["recording_path"] ==
               clip.relative_to(tmp_path).as_posix() for i in range(4))
    with store._connect() as conn:
        assert conn.execute("select count(*) from scene_observations where recording_path=?",
                            (clip.relative_to(tmp_path).as_posix(),)).fetchone()[0] == 4


def test_fresh_tracking_frames_still_require_camera_id(tmp_path):
    store = EventStore(tmp_path)
    with pytest.raises(ValueError, match="camera"):
        store.add_event(camera_id="", kind="motion", objects_json=json.dumps([
            {"status": "object_tracking", "object_tracking": _tracking_frames(3)}]))


def test_tracking_source_in_two_episodes_survives_duplicates_and_replay(tmp_path):
    store = EventStore(tmp_path)
    first, second = create_event(store, 1000), create_event(store, 3000)
    payload = _tracking_frames(3)
    payload["scene_observations"].append(dict(payload["scene_observations"][0]))
    for event in (first, second, first, second):
        store.update_object_tracking(event["id"], payload)
    with store._connect() as conn:
        # Both episodes keep their own association to each acquired frame.
        rows = conn.execute(
            "select o.source_observation_id,count(distinct o.episode_id),count(*) "
            "from scene_observations o join acquired_sample_observations a on a.observation_id=o.source_observation_id "
            "where a.sample_id like 'frame-%' group by o.source_observation_id").fetchall()
        assert len(rows) == 3 and all(tuple(row[1:]) == (2, 2) for row in rows)


def test_replayed_tracking_projection_batches_existing_samples_and_sightings(tmp_path):
    # Count Python database calls. A single executemany can still write many zones.
    calls = []
    for count in (4, 40):
        store = EventStore(tmp_path / str(count))
        event = create_event(store, 1000)
        payload = _tracking_frames(count, zones=["gate", "gate"])
        store.update_object_tracking(event["id"], payload)
        connect = store._connect
        sql = []

        def measured():
            conn = connect()
            for method in ("execute", "executemany"):
                original = getattr(conn, method)

                def record(statement, *args, _original=original):
                    if any(table in statement.lower() for table in (
                            "scene_observation", "scene_track_aliases", "scene_facet_zones",
                            "acquired_sample", "acquired_observation", "scene_activity_measurements")):
                        sql.append(statement)
                    return _original(statement, *args)

                setattr(conn, method, record)
            return conn

        store._connect = measured
        store.update_object_tracking(event["id"], payload)
        calls.append(len(sql))
        with connect() as conn:
            assert conn.execute("select count(*) from scene_observation_zones where zone='gate'").fetchone()[0] == count
    assert 0 < calls[0] == calls[1], calls


def test_tracking_replay_keeps_new_policy_and_zone_evidence(tmp_path):
    store = EventStore(tmp_path)
    event = create_event(store, 1000)
    payload = _tracking_frames(5, zones=["gate"])
    store.update_object_tracking(event["id"], payload)
    payload["scene_observations"][1].update(alert_eligible=False, zones=["side"])
    for _ in range(2):
        store.update_object_tracking(event["id"], payload)
    with store._connect() as conn:
        obs, = conn.execute("select observation_id from acquired_sample_observations where sample_id='frame-1'").fetchone()
        assert {r[0] for r in conn.execute(
            "select zone from scene_observation_zones where observation_id=?", (obs,))} == {"gate", "side"}
        assert sorted(json.loads(r[0])["eligible"] for r in conn.execute(
            "select payload_json from scene_observation_decisions where observation_id=?", (obs,))) == [False, True]
        assert not conn.execute("pragma foreign_key_check").fetchall()


@pytest.mark.parametrize("empty_checkpoint", [False, True])
def test_replay_sees_recording_repaired_by_previous_sample(tmp_path, empty_checkpoint):
    store = EventStore(tmp_path)
    event = create_event(store, 1000)
    clip = tmp_path / "recordings" / ("20260105-000000.000000+0000-" + "b"*32 + "-000000001.mp4")
    clip.parent.mkdir()
    clip.write_bytes(b"recorded")
    payload = _tracking_frames(2, recording_path=str(clip))
    # Two captures reference the same timestamped observation. The first
    # replay heals its recording link while the second is already prefetched.
    payload["scene_observations"].pop()
    with store._recordings.locks.exclusive([str(clip)]):
        for frame in payload["scene_samples"]:
            store.acquire_scene_sample(sample_id=frame["id"], camera_id="gate", source="recorded_main",
                                       captured_epoch=frame["captured_epoch"], status="complete",
                                       observations=payload["scene_observations"])
    before = [store.scene_sample(frame["id"]) for frame in payload["scene_samples"]]
    assert before[0]["observation_ids"] == before[1]["observation_ids"]
    assert not before[0]["observations"][0]["recording_path"]
    objects = [{"status": "object_tracking", "object_tracking": payload}]
    if empty_checkpoint:
        # Opening and terminal saves can replay the event's earlier samples
        # without carrying a single new tracker frame.
        objects = [
            {"status": "scene_observations", "samples": payload["scene_samples"],
             "observations": payload["scene_observations"]},
            {"status": "object_tracking", "object_tracking": {"scene_samples": [], "scene_observations": []}},
        ]
    with store._recording_write("", objects) as conn:
        conn.execute("begin immediate")
        samples = store._acquire_event_samples(conn, event, objects)
    assert len(samples) == 2
    assert [s["observations"][0]["recording_path"] for s in samples] == [clip.relative_to(tmp_path).as_posix()] * 2
