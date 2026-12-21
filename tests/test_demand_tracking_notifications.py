"""Viewer-requested analysis adds evidence, not new live security activity."""
import json
import threading
import time
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import numpy as np

from survng.app.event_store import EventStore
from survng.app.evidence_projection import EvidenceProjection
from survng.app.state_events import StateEventBroker
from survng.app.config import CameraConfig, ObjectTrackingConfig
from survng.app.object_tracking import ObjectTrackingSession
from survng.app.video_frames import VideoFrameReference


def person(epoch=1000):
    return {"label": "person", "confidence": .8, "incident_eligible": True,
            "alert_eligible": True, "captured_at_epoch": epoch,
            "frame_source": "recorded_main",
            "track_id": 7,
            "box": {"x1": 10, "y1": 10, "x2": 30, "y2": 70}}


def prepared(tmp_path, *, demand=True):
    store = EventStore(tmp_path)
    event = store.add_event("gate", "motion",
                            created_at=datetime.fromtimestamp(1000, timezone.utc).isoformat(),
                            objects_json=json.dumps([person()]))
    store.enqueue_scene_tracking(event["id"], 1000, 1045)
    job = store.claim_scene_tracking("gate", "worker")
    store.settle_scene_incidents()
    with store._connect() as conn:
        if demand:
            conn.execute("update scene_analysis_jobs set admission='demand',request_end_epoch=1045 "
                         "where episode_id=?", (job["episode_id"],))
        conn.execute("delete from scene_notification_outbox")
        conn.execute("delete from event_evidence_outbox")
    identity = {"episode_id": job["episode_id"], "lease_owner": "worker"}
    return store, event, identity


def snapshot(store):
    with store._connect() as conn:
        episode = conn.execute("select last_activity_epoch from scene_episodes").fetchone()[0]
        incident = dict(conn.execute("select state,revision from scene_incidents").fetchone())
        establishment = conn.execute("select decision_id from scene_event_establishment").fetchone()[0]
    return episode, incident, establishment


@pytest.mark.parametrize("state", ["active", "complete"])
def test_demand_tracking_retains_evidence_without_live_activity_or_notifications(tmp_path, state):
    store, event, identity = prepared(tmp_path)
    before = snapshot(store)
    store.update_object_tracking(event["id"], {
        "scene_analysis_job": identity, "state": state,
        "window_end_epoch": 1045, "scene_cursor_epoch": 1045,
        "scene_observations": [person(1020)],
    })
    after = snapshot(store)
    assert after[0] == before[0]
    assert after[1]["state"] == before[1]["state"] == "complete"
    assert after[1]["revision"] > before[1]["revision"]
    assert after[2] == before[2]
    assert store.scene_pending_notifications() == []
    with store._connect() as conn:
        assert conn.execute("select 1 from scene_observations where captured_epoch=1020").fetchone()


@pytest.mark.parametrize("demand", [True, False])
def test_only_demand_reuses_the_existing_establishment(tmp_path, monkeypatch, demand):
    from survng.app.event_store import scene_admission

    store, event, identity = prepared(tmp_path, demand=demand)
    before = snapshot(store)
    assess = Mock(wraps=scene_admission.evaluate_scene_establishment)
    monkeypatch.setattr(scene_admission, "evaluate_scene_establishment", assess)
    store.update_object_tracking(event["id"], {
        "scene_analysis_job": {**identity, "admission": "automatic" if demand else "demand"},
        "state": "active", "scene_cursor_epoch": 1020, "scene_observations": [person(1020)],
    })
    assert assess.called == (not demand)
    assert bool(store.scene_pending_notifications()) == (not demand)
    with store._connect() as conn:
        assert conn.execute("select 1 from scene_observations where captured_epoch=1020").fetchone()
    if demand:
        after = snapshot(store)
        assert after[0] == before[0] and after[2] == before[2]
        assert after[1]["revision"] > before[1]["revision"]


def test_payload_cannot_make_automatic_job_non_notifying(tmp_path):
    store, event, identity = prepared(tmp_path, demand=False)
    store.update_object_tracking(event["id"], {
        "scene_analysis_job": {**identity, "admission": "demand"}, "state": "active",
        "scene_observations": [person(1020)],
    })
    assert store.scene_pending_notifications()


def test_demand_checkpoint_second_projection_keeps_suppression_after_lease_release(tmp_path):
    store, event, identity = prepared(tmp_path)
    checkpoint = store._checkpoint_scene_tracking

    def checkpoint_and_extend(*args):
        checkpoint(*args)
        return True

    store._checkpoint_scene_tracking = checkpoint_and_extend
    store._scene_ingest = Mock(wraps=store._scene_ingest)
    store.update_object_tracking(event["id"], {
        "scene_analysis_job": identity, "state": "complete",
        "window_end_epoch": 1045, "scene_cursor_epoch": 1045,
        "scene_observations": [person(1020)],
    })
    assert store._scene_ingest.call_count == 2
    assert all(call.kwargs["notify"] is False and call.kwargs["activity"] is False
               for call in store._scene_ingest.call_args_list)
    assert store.scene_pending_notifications() == []


@pytest.mark.parametrize("edit", ["none", "replace", "late", "reassigned"])
def test_opening_checkpoint_revalidates_prefetched_context(tmp_path, monkeypatch, edit):
    store, event, identity = prepared(tmp_path)
    for number in range(5):
        at = 1001 + number * 0.25
        store.acquire_scene_sample(sample_id=f"s{number}", camera_id="gate", captured_epoch=at,
                                   source="recorded_main", status="complete", observations=[person(at)])
    prefetch = store._prefetch_tracking_pages

    def prepare(conn, event_id, tracking):
        prefetch(conn, event_id, tracking)
        assert not conn.in_transaction and not conn._writer_lock_held
        assert [sample["id"] for sample in conn.tracking_context[1]] == [f"s{i}" for i in range(5)]
        if edit == "late":
            store.acquire_scene_sample(sample_id="late", camera_id="gate", captured_epoch=1001.5,
                                       source="recorded_main", status="complete",
                                       observations=[dict(person(1001.5), label="car")])
        with store._lock, store._connect() as writer:
            if edit == "replace":
                writer.execute("update acquired_samples set metadata_json=? where id='s1'",
                               (json.dumps({"image": {"width": 724}}),))
            if edit == "reassigned":
                writer.execute("update scene_analysis_jobs set lease_owner='replacement'")

    monkeypatch.setattr(store, "_prefetch_tracking_pages", prepare)
    store.update_object_tracking(event["id"], {
        "scene_analysis_job": identity, "state": "active", "scene_cursor_epoch": 1000,
        "scene_samples": [], "scene_observations": [],
    })
    with store._connect() as conn:
        grouped = conn.execute(
            "select o.captured_epoch,o.object_id,json_extract(o.payload_json,'$.label'),"
            "json_extract(o.payload_json,'$.image.width') from scene_observations o "
            "where o.episode_id=? and o.captured_epoch>1000 order by o.captured_epoch", (identity["episode_id"],)
        ).fetchall()
        assert not conn.execute("pragma foreign_key_check").fetchall()
    if edit == "reassigned":
        assert not grouped
    else:
        people = [row for row in grouped if row[2] == "person"]
        assert len(people) == 5 and len({row[1] for row in people}) == 1
        assert people[1][3] == (724 if edit == "replace" else None)
        assert sum(row[2] == "car" for row in grouped) == int(edit == "late")
    assert store.scene_pending_notifications() == []


def test_demand_context_continuation_preserves_non_notifying_provenance(tmp_path):
    store, event, identity = prepared(tmp_path)
    for index in range(205):
        epoch = 1001 + index / 10
        store.acquire_scene_sample(sample_id=f"context-{index:03d}", camera_id="gate",
                                   captured_epoch=epoch, source="recorded_main", status="complete",
                                   observations=[person(epoch)])
    before = snapshot(store)
    store.update_object_tracking(event["id"], {
        "scene_analysis_job": identity, "state": "complete",
        "window_end_epoch": 1045, "scene_cursor_epoch": 1045,
    })
    with store._connect() as conn:
        job = conn.execute("select * from scene_context_projection_jobs").fetchone()
        assert job is not None and job["notify"] == 0
    assert store.scene_pending_notifications() == []
    # The obligation must remain safe after a service restart, too.
    resumed = EventStore(tmp_path)
    assert resumed.project_pending_scene_context() > 0
    assert resumed.scene_pending_notifications() == []
    after = snapshot(resumed)
    assert after[0] == before[0]
    assert after[1]["state"] == "complete"
    with resumed._connect() as conn:
        assert conn.execute("select count(*) from scene_context_projection_jobs").fetchone()[0] == 0
        assert conn.execute("select count(*) from scene_observations where captured_epoch>1000").fetchone()[0] == 205


def project_evidence(store):
    notification = Mock()
    broker = StateEventBroker()
    subscriber = broker.subscribe()
    projection = EvidenceProjection(store, lambda: SimpleNamespace(config=SimpleNamespace(enabled=False)),
                                    broker, notification)
    projection.run_once()
    return notification, subscriber


def test_demand_cover_and_projection_do_not_reopen_notifications(tmp_path):
    store, event, identity = prepared(tmp_path)
    cover = tmp_path / "new.webp"
    cover.write_bytes(b"new cover")
    before = snapshot(store)
    promoted = store.promote_tracking_cover(event["id"], snapshot_path=str(cover),
        captured_at=1020, frame_width=100, frame_height=100, tracked_objects=[person(1020)],
        cover_metrics={}, scene_analysis_job=identity)
    assert promoted is not None and promoted["snapshot_path"] == "new.webp"
    notification, subscriber = project_evidence(store)
    notification.assert_not_called()
    assert subscriber.get_nowait().type == "incident"
    assert store.scene_pending_notifications() == []
    after = snapshot(store)
    assert after[0] == before[0] and after[2] == before[2]


@pytest.mark.parametrize("pending_eager", [False, True])
def test_evidence_coalescing_preserves_only_pending_eager_notification(tmp_path, pending_eager):
    store, event, identity = prepared(tmp_path)
    with store._connect() as conn:
        row = conn.execute("select * from events where id=?", (event["id"],)).fetchone()
        store._evidence_outbox(conn, row, "evidence_updated", notify=True)
        if not pending_eager:
            conn.execute("update event_evidence_outbox set publication_done=1")
    store.update_object_tracking(event["id"], {
        "scene_analysis_job": identity, "state": "active",
        "scene_observations": [{**person(1020), "snapshot_path": "new.webp"}],
    })
    notification, subscriber = project_evidence(store)
    assert bool(notification.call_count) is pending_eager
    assert subscriber.get_nowait().type == "incident"


def test_stale_demand_lease_cannot_promote_cover(tmp_path):
    store, event, identity = prepared(tmp_path)
    cover = tmp_path / "snapshots" / "new.webp"
    cover.parent.mkdir()
    cover.write_bytes(b"new cover")
    promoted = store.promote_tracking_cover(event["id"], snapshot_path=str(cover),
        captured_at=1020, frame_width=100, frame_height=100, tracked_objects=[person(1020)],
        cover_metrics={}, scene_analysis_job={**identity, "lease_owner": "obsolete"})
    assert promoted is None
    assert not cover.exists()
    assert store.get(event["id"])["snapshot_path"] != "new.webp"
    assert store.scene_pending_notifications() == []


def test_eager_obligation_can_follow_demand_at_same_evidence_revision(tmp_path):
    store, event, _identity = prepared(tmp_path)
    with store._connect() as conn:
        row = conn.execute("select * from events where id=?", (event["id"],)).fetchone()
        store._evidence_outbox(conn, row, "evidence_updated", notify=False)
    notification, _subscriber = project_evidence(store)
    notification.assert_not_called()
    # Also exercise a coalesced obligation whose demand publication was not
    # acknowledged yet (for example, its semantic encoder is still working).
    with store._connect() as conn:
        row = conn.execute("select * from events where id=?", (event["id"],)).fetchone()
        store._evidence_outbox(conn, row, "evidence_updated", notify=False)
        store._evidence_outbox(conn, row, "evidence_updated", notify=True)
    notification, _subscriber = project_evidence(store)
    notification.assert_called_once_with("gate", event["id"])


def test_session_cover_promotion_and_satisfied_requirement_remain_non_alerting(tmp_path):
    store, event, identity = prepared(tmp_path)
    now = time.time()
    with store._connect() as conn:
        conn.execute("insert into event_cover_requirements "
                     "(event_id,state,deadline_epoch,available_at_epoch,payload_json,created_at,updated_at) "
                     "values(?,'pending',?,?,'{}',?,?)", (event["id"], now + 300, now, now, now))
    cover = tmp_path / "new.webp"

    def snapshot_writer(_frame, _at):
        cover.write_bytes(b"new cover")
        return str(cover)

    verified = {**person(1004), "box": {"x1": 60, "y1": 35, "x2": 210, "y2": 145}}
    session = ObjectTrackingSession(
        camera=CameraConfig(id="gate", name="Gate", stream_url="rtsp://example.invalid/main"),
        config=ObjectTrackingConfig(analysis_mode="on_demand"),
        detector=SimpleNamespace(config=SimpleNamespace(confidence_threshold=.7),
                                 detect=lambda *_args, **_kwargs: [verified]),
        frame_provider=lambda: None, update_event=store.update_object_tracking,
        publisher=None, limiter=threading.BoundedSemaphore(1),
        cover_frame_provider=lambda *_args: np.full((200, 300, 3), 127, dtype=np.uint8),
        snapshot_writer=snapshot_writer, cover_promoter=store.promote_tracking_cover,
    )
    session._scene_analysis_job = {**identity, "admission": "demand"}
    session._frame_width = session._frame_height = 100
    image = np.full((100, 100, 3), 127, dtype=np.uint8)
    initial = {**person(), "snapshot_primary_subject": True,
               "box": {"x1": 45, "y1": 45, "x2": 55, "y2": 55}}
    closer = {**person(1004), "box": {"x1": 25, "y1": 20, "x2": 75, "y2": 70}}
    session._consider_cover_candidate(image, 1000, [initial], {7})
    session._consider_cover_candidate(image, 1004, [closer], {7}, VideoFrameReference(
        source_path=tmp_path / "segment.mp4", seek_offset_seconds=4, pts=123,
        pts_seconds=0, time_base_num=1, time_base_den=90000, captured_at=1004))
    session._promote_cover_candidate(event["id"])
    assert session._cover_promotion["cover_promoted"] is True
    assert store.get(event["id"])["snapshot_path"] == "new.webp"
    assert store.cover_requirement(event["id"])["state"] == "satisfied"
    notification, subscriber = project_evidence(store)
    notification.assert_not_called()
    assert subscriber.get_nowait().type == "incident"
    assert store.scene_pending_notifications() == []


# --- Analysis requested after the fact never notifies -----------------------
# An incident recorded live (not historical) that did not meet its alert
# criteria is analysed on demand hours later. The analysis may flip its alert
# decision (the incident page then shows "Met alert criteria"), but no later
# revision of that incident may carry it to a notification channel.

def alert_person(epoch, *, alert, zones=()):
    return {**person(epoch), "alert_eligible": alert, "zones": list(zones)}


def old_live_incident(tmp_path, *, live_alert=False, zone_alert_rules=None, live_object=None):
    """A delivered live incident whose deferred analysis the viewer requests."""
    from survng.app.incident_lifecycle import IncidentLifecycle

    store = EventStore(tmp_path, zone_alert_rules=zone_alert_rules)
    event = store.add_event("gate", "motion",
                            created_at=datetime.fromtimestamp(1000, timezone.utc).isoformat(),
                            objects_json=json.dumps([live_object or alert_person(1000, alert=live_alert)]))
    store.enqueue_scene_tracking(event["id"], 1000, 1045, deferred=True)
    store.settle_scene_incidents()
    IncidentLifecycle(store, lambda _payload: None).run_once()
    assert store.scene_pending_notifications() == []
    with store._connect() as conn:
        conn.execute("update scene_analysis_jobs set admission='demand',state='queued',"
                     "requested_until=?,request_end_epoch=1045", (time.time() + 3600,))
    job = store.claim_scene_tracking("gate", "worker", demand_only=True)
    assert job["admission"] == "demand"
    incident_id = store.list_scene_incidents()[0]["incident_id"]
    assert not store.scene_incident(incident_id=incident_id)["historical"]
    return store, event, {"episode_id": job["episode_id"], "lease_owner": "worker"}, incident_id


def analyse(store, event, identity, *, zones=()):
    store.update_object_tracking(event["id"], {
        "scene_analysis_job": identity, "state": "complete",
        "window_end_epoch": 1045, "scene_cursor_epoch": 1045,
        "scene_observations": [alert_person(1020, alert=True, zones=zones)],
    })


def notifying_manager():
    from tests.test_manager_lifecycle import manager_with_mocks

    manager = manager_with_mocks()
    manager.config.mqtt.enabled = True
    manager.config.mqtt.incident_events_enabled = True
    manager.mqtt.publish.return_value = True
    return manager


def delivered(manager, store):
    """Run the lifecycle outbox into the manager's real publication path."""
    from survng.app.incident_lifecycle import IncidentLifecycle

    IncidentLifecycle(store, manager._publish_incident_notification).run_once()
    return [call.args[1] for call in manager.state_events.publish.call_args_list
            if call.args[0] == "incident_lifecycle"]


def meets_alert_criteria(incident):
    return any(decision.get("eligible") for decision in incident["alert_decisions"])


def later_revision(kind, store, event, incident_id):
    if kind == "correction":
        current = store.scene_incident(incident_id=incident_id)
        store.correct_scene_incident(incident_id, current["revision"], {
            "operation": "label", "object_id": current["scene_objects"][0]["id"], "label": "person"})
    elif kind == "identity":
        store.update_scene_identities(event["id"], [{"status": "confirmed", "identity_id": 5,
                                                     "person_id": 5, "name": "A"}])
    elif kind == "snapshot_expiry":
        with store._lock, store._connect() as conn:
            conn.execute("begin immediate")
            store._clear_snapshot_references(conn, ["snapshots/old.jpg"])


@pytest.mark.parametrize("kind", ["correction", "identity", "snapshot_expiry"])
def test_demand_analysis_of_an_old_incident_never_notifies_later(tmp_path, kind):
    store, event, identity, incident_id = old_live_incident(tmp_path)
    with store._connect() as conn:
        conn.execute("update events set snapshot_path='snapshots/old.jpg' where id=?", (event["id"],))
    analyse(store, event, identity)
    # The stored incident and the page show the revised decision.
    assert meets_alert_criteria(store.scene_incident(incident_id=incident_id))
    assert store.scene_pending_notifications() == []

    later_revision(kind, store, event, incident_id)
    manager = notifying_manager()
    published = delivered(manager, store)
    assert published, "the later revision is still published to the browser stream"
    assert all(payload["notifications_enabled"] is False for payload in published)
    assert meets_alert_criteria(published[-1])
    manager.mqtt.publish.assert_not_called()


def test_demand_analysis_is_not_offered_by_the_reconnect_recovery_snapshot(tmp_path):
    from survng.app.incident_lifecycle import IncidentLifecycle

    store, event, identity, _incident_id = old_live_incident(tmp_path)
    analyse(store, event, identity)
    manager = notifying_manager()
    recovered = IncidentLifecycle(store, lambda _payload: None).snapshot()
    assert recovered and meets_alert_criteria(recovered[0])
    assert not any(manager.incident_notification_allowed(manager.incident_notification_payload(item))
                   for item in recovered)


def test_demand_analysis_records_no_zone_alert(tmp_path):
    store, event, identity, incident_id = old_live_incident(
        tmp_path, zone_alert_rules=lambda _camera_id: {"Grass": True})
    analyse(store, event, identity, zones=["Grass"])
    with store._connect() as conn:
        assert conn.execute("select count(*) from scene_zone_alerts").fetchone()[0] == 0
    later_revision("correction", store, event, incident_id)
    [entry] = store.scene_pending_notifications()
    assert not entry["payload"].get("zone_alerts")


def test_demand_tracking_reaches_neither_homekit_nor_zone_occupancy():
    from tests.test_manager_lifecycle import manager_with_mocks

    manager = manager_with_mocks()
    manager.homekit = Mock()
    manager.events = Mock()
    manager.publish_event("object_tracking", {
        "camera_id": "gate", "event_id": 41, "state": "complete",
        "scene_analysis_job": {"admission": "demand"},
        "objects": [alert_person(1020, alert=True)]})
    manager.homekit.observe_objects.assert_not_called()
    manager.mqtt.publish.assert_not_called()
    # A demand job always reviews a recorded window; occupancy is live-only.
    session = object.__new__(ObjectTrackingSession)
    session.publisher = Mock()
    session._recorded_window = (1000, 1045)
    session._publish_zone_occupancy(Mock(), 1020.0, True)
    session.publisher.assert_not_called()


def test_live_refinement_that_completes_late_still_notifies(tmp_path):
    # Same incident, but the analysis is the live automatic job, not demand.
    store, event, identity = prepared(tmp_path, demand=False)
    with store._connect() as conn:
        conn.execute("update events set objects_json=?", (json.dumps([alert_person(1000, alert=False)]),))
    store.update_object_tracking(event["id"], {
        "scene_analysis_job": identity, "state": "complete",
        "window_end_epoch": 1045, "scene_cursor_epoch": 1045,
        "scene_observations": [alert_person(1020, alert=True)],
    })
    assert store.scene_pending_notifications()
    manager = notifying_manager()
    published = delivered(manager, store)
    assert published[-1]["notifications_enabled"] is True
    manager.mqtt.publish.assert_called()


def test_demand_analysis_keeps_a_live_alert_decision_notifying(tmp_path):
    store, event, identity, incident_id = old_live_incident(tmp_path, live_alert=True)
    analyse(store, event, identity)
    later_revision("correction", store, event, incident_id)
    published = delivered(notifying_manager(), store)
    assert published[-1]["notifications_enabled"] is True


def test_new_live_evidence_after_demand_analysis_still_notifies(tmp_path):
    store, event, identity, incident_id = old_live_incident(tmp_path)
    analyse(store, event, identity)
    # A new live detection joins the incident: that is a live alert.
    store.add_event("gate", "motion",
                    created_at=datetime.fromtimestamp(1030, timezone.utc).isoformat(),
                    objects_json=json.dumps([{**alert_person(1030, alert=True), "track_id": 3,
                                              "box": {"x1": 300, "y1": 10, "x2": 340, "y2": 90}}]))
    published = delivered(notifying_manager(), store)
    assert published and published[-1]["incident_id"] == incident_id
    assert published[-1]["notifications_enabled"] is True
    retrospective = [subject for decision in published[-1]["alert_decisions"]
                     for subject in decision["objects"] if subject.get("retrospective")]
    assert retrospective, "the demand-only outcome stays marked"


def legacy_person(epoch, *, eligible):
    """A detection recorded before objects carried alert_eligible."""
    item = {**person(epoch), "incident_eligible": eligible}
    item.pop("alert_eligible")
    return item


@pytest.mark.parametrize("exclude_motion", [False, True])
@pytest.mark.parametrize("live_eligible,demand_alert", [(False, True), (True, True), (True, False)])
def test_demand_analysis_leaves_a_legacy_live_decision_in_charge(tmp_path, exclude_motion,
                                                                 live_eligible, demand_alert):
    store, event, identity, incident_id = old_live_incident(
        tmp_path, live_object=legacy_person(1000, eligible=live_eligible))
    manager = notifying_manager()
    manager.config.integration_notifications.exclude_motion = exclude_motion

    def notifies():
        incident = store.scene_incident(incident_id=incident_id)
        return manager.incident_notification_allowed(manager.incident_notification_payload(incident))

    before = notifies()
    assert before is live_eligible
    store.update_object_tracking(event["id"], {
        "scene_analysis_job": identity, "state": "complete",
        "window_end_epoch": 1045, "scene_cursor_epoch": 1045,
        "scene_observations": [alert_person(1020, alert=demand_alert)],
    })
    assert notifies() is before
