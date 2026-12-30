from __future__ import annotations

import json
import queue
import threading
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

import numpy as np
import pytest

from survng.app.config import CameraTransitionRoute, MotionQualificationConfig
from survng.app.detection_watch import RouteDetectionWatch
from survng.app.ema_v2 import MotionSource
from survng.app.events import EventStore
from survng.app.main_database import forget_startup_recovery
from survng.app.motion import MotionQualificationResult
from survng.app.motion_decisions import MotionDecisionOrchestrator
from survng.app.motion_events import MotionEventCoordinator, MotionTrigger, RetryDisposition
from survng.app.motion_incidents import MotionIncidentService
from survng.app.motion_pipeline.decision_handler import (
    MotionDecisionHandler,
    MotionDecisionOutcome,
    _categorically_excluded,
)
from survng.app.motion_pipeline.object_detection import RecordedDetectionResult
from survng.app.motion_pipeline.recorded_evidence import SamplingFailure


def _full_frame_policy():
    return {"version": 1, "zones": [], "require_incident_zone": False}


@pytest.mark.parametrize("fail_first", [False, True])
def test_route_occurrences_have_independent_delivery_and_incident_outcomes(
    tmp_path: Path, fail_first: bool,
) -> None:
    store = EventStore(tmp_path)
    events = MotionEventCoordinator(
        queue_size=4, retry_limit=0, camera_id="gate", durable_store=store,
    )
    watches = RouteDetectionWatch([
        CameraTransitionRoute(from_camera="source", to_camera="gate"),
    ])
    now = datetime.now(timezone.utc)
    expected_ids = [f"route:gate:source:{index}" for index in (101, 102)]
    provider_calls = []
    objects = [{
        "label": "person", "confidence": 0.9,
        "box": {"x1": 1, "y1": 1, "x2": 10, "y2": 10},
        "detection_frame_width": 20, "detection_frame_height": 20,
        "incident_eligible": True,
    }]

    def provider(at, qualification):
        intent_id = qualification["detection_intent_id"]
        provider_calls.append(intent_id)
        # The other occurrence must not even be leased during the first decision.
        if intent_id == expected_ids[0]:
            assert store.motion_trigger_status("gate") == {"queued": 1, "running": 1}
            if fail_first:
                raise RuntimeError("first occurrence inference failed")
        return RecordedDetectionResult(
            np.zeros((20, 20, 3), dtype=np.uint8), objects, "", {},
            frame_captured_at_epoch=at.timestamp(), frame_source="recorded_main",
        )

    publish = Mock()
    admission = Mock(side_effect=watches.consume_origin)
    handler = MotionDecisionHandler(
        "gate", store, provider, lambda *_args: "", json.dumps,
        event_callback=publish, route_admission_callback=admission,
        establishment_zone_policy=_full_frame_policy,
    )
    incidents = MotionIncidentService(
        camera_id="gate", decision_processor=handler, refinement_store=store,
    )
    qualification = Mock()
    qualification.settings.return_value = ("camera_rescue", "balanced", 320)
    qualification.rescue_settings.return_value = (False, 0.0)
    qualification.suppression_verification_rate.return_value = 0.0
    qualification.with_pipeline_telemetry.side_effect = lambda result: result
    orchestrator = MotionDecisionOrchestrator(
        camera_id="gate", events=events, audit_recorder=handler,
        config=MotionQualificationConfig(burst_quiet_seconds=0.1),
        qualification=qualification, incidents=incidents,
        media=Mock(), analysis=Mock(), state=Mock(),
    )
    for index, intent_id in zip((101, 102), expected_ids):
        at = now + timedelta(seconds=index - 101)
        watch = watches.observe_incident(
            camera_id="source", event_id=index, event_at=at.timestamp(), objects=objects,
        )[0]
        trigger = MotionTrigger(
            topic="adaptive/visual_backup", message="route watch", event_at=at,
            received_at=at.timestamp(), episode_id=intent_id,
            detection_intent_id=intent_id,
            prequalified=MotionQualificationResult(
                True, 0.9, 0.4, "ema_v2_qualified", 4,
                {"ema_v2": True, "motion_regions": [[0, 0, 1, 1]],
                 "route_detection_watch": watch.as_dict()},
            ),
        )
        assert events.enqueue(trigger)
        # Repeated notices of this durable identity need no additional decision.
        duplicate = MotionTrigger.from_durable_payload(trigger.durable_payload(), "")
        assert events.enqueue(duplicate)
    stop = threading.Event()
    for position, intent_id in enumerate(expected_ids):
        first = events.next_trigger(0.1)
        assert first is not None
        batch = events.coalesce(first, quiet_seconds=0.1, stop_event=stop)
        assert batch is not None
        assert [trigger.detection_intent_id for trigger in batch] == [intent_id]
        events.set_active(batch)
        if fail_first and position == 0:
            with pytest.raises(RuntimeError, match="first occurrence"):
                orchestrator._process_batch(batch, stop)
            terminal = Mock(wraps=orchestrator._fail_episode_intents)
            orchestrator._fail_episode_intents = terminal
            failed = events.take_failed_active()
            assert failed is not None
            assert orchestrator.retry_batch(failed, stop) == RetryDisposition.DROPPED
            assert [
                trigger.detection_intent_id for trigger in terminal.call_args.args[0]
            ] == [intent_id]
            assert store.motion_trigger_status("gate") == {"failed": 1, "queued": 1}
        else:
            orchestrator._process_batch(batch, stop)
        if position == 0:
            assert watches.status(now.timestamp())["active"] == (2 if fail_first else 1)

    assert provider_calls == expected_ids
    with store._connect() as connection:
        rows = list(connection.execute(
            "select id, detection_intent_id, objects_json from events order by id"
        ))
        admissions = list(connection.execute(
            "select origin_event_id, event_id from route_incident_admissions order by event_id"
        ))
    successful_ids = expected_ids[1:] if fail_first else expected_ids
    assert [row["detection_intent_id"] for row in rows] == successful_ids
    assert [call.args for call in admission.call_args_list] == [
        ("gate", "source", int(identity.rsplit(":", 1)[1])) for identity in successful_ids
    ]
    assert [row["origin_event_id"] for row in admissions] == [
        int(identity.rsplit(":", 1)[1]) for identity in successful_ids
    ]
    event_ids = [row["id"] for row in rows]
    for kind in ("incident", "object"):
        assert [
            call.args[1]["event_id"]
            for call in publish.call_args_list if call.args[0] == kind
        ] == event_ids
    for row in rows:
        persisted = next(
            item["motion_qualification"] for item in json.loads(row["objects_json"])
            if "motion_qualification" in item
        )
        assert persisted["detection_intent_id"] == row["detection_intent_id"]
        watch = persisted["features"]["route_detection_watch"]
        assert watch["source_event_id"] == int(row["detection_intent_id"].rsplit(":", 1)[1])
    assert store.motion_trigger_status("gate") == ({"failed": 1} if fail_first else {})


ROUTE_ID = "route:downstairs:foyer:222271"


def _covers(at, _qualification):
    """What a check with the default route plan answers."""
    return at.timestamp() - 1.0, at.timestamp() + 6.5


class _WatchedCamera:
    """A target camera with the real watch, trigger queue, worker and job store."""

    def __init__(self, tmp_path: Path, decision, *, age=0) -> None:
        self.store = EventStore(tmp_path)
        self.events = MotionEventCoordinator(
            queue_size=4, retry_limit=2, camera_id="downstairs", durable_store=self.store, recorded_window=_covers,
        )
        self.watches = RouteDetectionWatch([
            CameraTransitionRoute(from_camera="foyer", to_camera="downstairs"),
        ])
        self.opened_at = datetime.now(timezone.utc) - timedelta(seconds=age)
        self.watches.observe_incident(
            camera_id="foyer", event_id=222271, event_at=self.opened_at.timestamp(),
            objects=[{"label": "person"}],
        )
        self.decision = decision
        self.incidents = MotionIncidentService(
            camera_id="downstairs", decision_processor=decision,
            refinement_store=self.store,
            # This fixture has an immutable recording and fake model.
            sampled_look_current=lambda at, qualification, look: look == {"fixture": "verified"},
        )
        qualification = Mock()
        qualification.settings.return_value = ("camera_rescue", "balanced", 320)
        qualification.rescue_settings.return_value = (False, 0.0)
        qualification.suppression_verification_rate.return_value = 0.0
        qualification.with_pipeline_telemetry.side_effect = lambda result: result
        self.orchestrator = MotionDecisionOrchestrator(
            camera_id="downstairs", events=self.events,
            audit_recorder=Mock(record_audit=lambda *, event_at, **audit: self.store.add_motion_audit(
                camera_id="downstairs", created_at=event_at.isoformat(), **audit,
            )),
            config=MotionQualificationConfig(burst_quiet_seconds=0.1),
            qualification=qualification, incidents=self.incidents,
            media=Mock(), analysis=Mock(), state=Mock(),
        )

    def at(self, seconds: float) -> datetime:
        return self.opened_at + timedelta(seconds=seconds)

    def notice(self, seconds: float, topic: str) -> None:
        at = self.at(seconds)
        assert self.events.enqueue(MotionTrigger(
            topic=topic, message="", event_at=at, received_at=at.timestamp(),
        ))

    def motion(self, seconds: float, topic: str, intent_id: str, watch=None, **features) -> None:
        at = self.at(seconds)
        features = {"ema_v2": True, "motion_regions": [[0, 0, 1, 1]], **features}
        if watch is not None:
            features["route_detection_watch"] = watch.as_dict()
        assert self.events.enqueue(MotionTrigger(
            topic=topic, message="motion", event_at=at, received_at=at.timestamp(),
            episode_id=intent_id, detection_intent_id=intent_id,
            prequalified=MotionQualificationResult(
                True, 0.9, 0.4, "ema_v2_qualified", 4, features,
            ),
        ))

    def route_motion(self, seconds: float, **features) -> None:
        watch = self.watches.match("downstairs", self.at(seconds).timestamp())
        assert watch is not None
        self.motion(seconds, "adaptive/visual_backup", ROUTE_ID, watch, **features)

    def decide(self, *expected_topics: str) -> None:
        first = self.events.next_trigger(0.1)
        assert first is not None
        stop = threading.Event()
        batch = self.events.coalesce(first, quiet_seconds=0.1, stop_event=stop)
        assert batch is not None
        assert [item.topic for item in batch] == list(expected_topics)
        self.events.set_active(batch)
        self.orchestrator._process_batch(batch, stop)

    def jobs(self) -> dict[str, dict]:
        with self.store._connect_jobs() as connection:
            rows = connection.execute(
                "select dedupe_key, payload_json from detection_jobs order by created_at, id"
            ).fetchall()
        return {row["dedupe_key"]: json.loads(row["payload_json"]) for row in rows}


def _run_worker(camera: _WatchedCamera) -> None:
    """Let the real recorded worker finish everything that is queued."""
    stop = threading.Event()
    camera.incidents.start(stop)
    try:
        deadline = time.monotonic() + 10.0
        while camera.store.pending_detection_job_ids("downstairs") and time.monotonic() < deadline:
            time.sleep(0.02)
    finally:
        stop.set()
        camera.incidents.request_stop()
        assert camera.incidents.wait_stopped(5.0)


def _nothing_seen_live():
    decision = Mock()
    decision.handle.return_value = MotionDecisionOutcome(
        event_id=None, snapshot_path="", object_detected=False, refinement_pending=True,
    )
    return decision


def _complete_negative_checks(camera: _WatchedCamera) -> list[datetime]:
    camera.decision.refine.side_effect = lambda _topic, _message, at, q, **_: MotionDecisionOutcome(
        None, "", False, rejection_reason="no_eligible_object", sampled_window=_covers(at, q),
        sampled_look={"fixture": "verified"},
    )
    _run_worker(camera)
    return [call.args[2] for call in camera.decision.refine.call_args_list]


def test_second_qualification_of_a_route_watch_joins_its_first_job(tmp_path: Path) -> None:
    # Downstairs 2026-12-24 13:35:51. An active follow-up opened the batch that
    # also held the route trigger, so the job was stored under the follow-up's
    # topic. Nothing had been admitted yet, so the watch was still open and the
    # next motion sample qualified it again, this time alone in its batch.
    camera = _WatchedCamera(tmp_path, _nothing_seen_live())
    camera.motion(1.0, "adaptive/active_followup", "episode:request:2")
    camera.route_motion(1.2)
    camera.decide("adaptive/active_followup", "adaptive/visual_backup")
    camera.route_motion(1.663)
    camera.decide("adaptive/visual_backup")

    # Each occurrence gets its own live look and durable request. Successful
    # sampling of the first request avoids a second recording read.
    assert _complete_negative_checks(camera) == [camera.at(1)]
    assert camera.decision.handle.call_count == 2
    assert camera.incidents.status()["refinements_coalesced"] == 1
    assert camera.store.motion_trigger_status("downstairs") == {}
    jobs = camera.jobs()
    payload, later = jobs.values()
    assert later["refined_outcome"]["rejection_reason"] == "route_interval_already_sampled"
    assert payload["qualification"]["detection_intent_id"] == ROUTE_ID
    assert payload["topic"] == "adaptive/active_followup"
    assert payload["event_at"] == camera.at(1.0).isoformat()


@pytest.mark.parametrize("notice_first", [True, False])
@pytest.mark.parametrize("notice", ["queued", "merged into the follow-up"])
def test_a_camera_notice_beside_a_route_trigger_keeps_its_own_recorded_check(
    tmp_path: Path, notice: str, notice_first: bool,
) -> None:
    # A camera notice is checked without the limits put on SurvNG's own motion.
    # Joining it to the stricter route check, or the reverse, would lose one.
    camera = _WatchedCamera(tmp_path, _nothing_seen_live())
    topic = "tns1:RuleEngine/CellMotionDetector/Motion"

    def shared(seconds: float) -> None:
        if notice == "queued":
            camera.notice(seconds, topic)
            camera.route_motion(seconds + 0.1)
            camera.decide(topic, "adaptive/visual_backup")
            return
        camera.events.episode_controller.intent = lambda intent_id: (
            Mock(sources=(MotionSource.EMA, MotionSource.CAMERA), camera_notice=None)
            if intent_id == "episode:request:2" else None
        )
        camera.motion(seconds, "adaptive/active_followup", "episode:request:2")
        camera.route_motion(seconds + 0.1)
        camera.decide("adaptive/active_followup", "adaptive/visual_backup")

    def alone(seconds: float) -> None:
        camera.route_motion(seconds)
        camera.decide("adaptive/visual_backup")

    for step, seconds in zip((shared, alone) if notice_first else (alone, shared), (1.0, 2.0)):
        step(seconds)

    assert len(_complete_negative_checks(camera)) == 2
    jobs = camera.jobs()
    assert sorted(job["require_eligible_object"] for job in jobs.values()) == [False, True]
    assert {job["qualification"]["detection_intent_id"] for job in jobs.values()} == {ROUTE_ID}
    assert camera.store.motion_trigger_status("downstairs") == {}


def test_motion_after_the_first_recorded_check_gets_its_own(tmp_path: Path) -> None:
    # Front side 2026-12-22 18:15: the first check covered the start of the
    # watch and found nothing; the same watch saw motion again 15 s later.
    camera = _WatchedCamera(tmp_path, _nothing_seen_live())
    for seconds in (1.0, 7.0, 15.0, 16.5, 27.0):
        camera.route_motion(seconds)
        camera.decide("adaptive/visual_backup")

    assert _complete_negative_checks(camera) == [camera.at(sec) for sec in (1.0, 15.0, 27.0)]
    assert camera.incidents.status()["refinements_coalesced"] == 2


def test_a_check_that_started_before_the_route_trigger_covers_less_of_the_watch(
    tmp_path: Path,
) -> None:
    # The batch starts at its follow-up, 2 s before the watch opened, so its
    # recorded check answers for less of the watch.
    camera = _WatchedCamera(tmp_path, _nothing_seen_live())
    camera.motion(-2.0, "adaptive/active_followup", "episode:request:2")
    camera.route_motion(0.1)
    camera.decide("adaptive/active_followup", "adaptive/visual_backup")
    for seconds in (4.0, 6.0):
        camera.route_motion(seconds)
        camera.decide("adaptive/visual_backup")

    assert _complete_negative_checks(camera) == [camera.at(sec) for sec in (-2.0, 6.0)]


def test_a_route_trigger_long_after_a_follow_up_is_decided_on_its_own(tmp_path: Path) -> None:
    # The decision worker was busy, so both wait together. One check around the
    # follow-up would never look at what the watch saw.
    camera = _WatchedCamera(tmp_path, _nothing_seen_live())
    camera.motion(-14.0, "adaptive/active_followup", "episode:request:2")
    camera.route_motion(0.5)
    camera.decide("adaptive/active_followup")
    camera.decide("adaptive/visual_backup")

    assert [job["event_at"] for job in camera.jobs().values()] == [
        camera.at(sec).isoformat() for sec in (-14.0, 0.5)
    ]


def test_a_batch_joins_a_check_only_if_all_its_motion_was_sampled(tmp_path: Path) -> None:
    # A follow-up from before the first check waited for a retry and now shares
    # a decision with the watch's next trigger, which that check does cover.
    camera = _WatchedCamera(tmp_path, _nothing_seen_live())
    camera.route_motion(10.0)
    camera.decide("adaptive/visual_backup")
    camera.motion(8.0, "adaptive/active_followup", "episode:request:2")
    camera.route_motion(12.5)
    camera.decide("adaptive/active_followup", "adaptive/visual_backup")

    assert _complete_negative_checks(camera) == [camera.at(sec) for sec in (10.0, 8.0)]


def test_a_check_that_never_ran_covers_nothing(tmp_path: Path) -> None:
    camera = _WatchedCamera(tmp_path, _nothing_seen_live())
    camera.route_motion(1.0)
    camera.decide("adaptive/visual_backup")
    with camera.store._connect_jobs() as connection:
        connection.execute("update detection_jobs set state='failed', last_error='stale_refinement'")
    camera.route_motion(3.0)
    camera.decide("adaptive/visual_backup")

    assert len(camera.jobs()) == 2


def test_one_incident_from_the_first_check_and_no_work_for_the_rest(tmp_path: Path) -> None:
    # The worker was busy while one watch asked for three checks. The incident
    # starts when the person first appears, and the other checks cost nothing.
    camera = _WatchedCamera(tmp_path, _nothing_seen_live())
    for seconds in (1.0, 12.0, 24.0):
        camera.route_motion(seconds)
        camera.decide("adaptive/visual_backup")
    assert len(camera.jobs()) == 3
    person = {
        "label": "person", "confidence": 0.9,
        "box": {"x1": 1, "y1": 1, "x2": 10, "y2": 10},
        "detection_frame_width": 20, "detection_frame_height": 20,
        "incident_eligible": True,
    }
    looked_at = []

    def recorded(at, _qualification):
        looked_at.append(at)
        return RecordedDetectionResult(
            np.zeros((20, 20, 3), dtype=np.uint8), [dict(person)], "", {},
            frame_captured_at_epoch=at.timestamp(), frame_source="recorded_main",
        )

    camera.incidents.decision_processor = MotionDecisionHandler(
        "downstairs", camera.store, recorded, lambda *_args: "", json.dumps,
        route_admission_callback=camera.watches.consume_origin,
        establishment_zone_policy=_full_frame_policy,
    )
    _run_worker(camera)

    assert looked_at == [camera.at(1.0)]
    with camera.store._connect() as connection:
        events = connection.execute("select id, created_at from events").fetchall()
        audits = connection.execute(
            "select event_id, reason, object_detected from motion_audits order by created_at"
        ).fetchall()
    assert [row["created_at"] for row in events] == [camera.at(1.0).isoformat()]
    # Each decision was first logged as nothing found, from its live look. The
    # skipped checks correct that entry instead of leaving it behind.
    assert [(row["event_id"], row["reason"], row["object_detected"]) for row in audits] == [
        (events[0]["id"], "visual_backup_trigger", 1),
        (None, "route_target_already_admitted", None),
        (None, "route_target_already_admitted", None),
    ]
    with camera.store._connect_jobs() as connection:
        assert {row["state"] for row in connection.execute("select state from detection_jobs")} == {"completed"}


def test_a_check_for_a_target_with_an_incident_reads_nothing_and_closes_its_watch(
    tmp_path: Path,
) -> None:
    # Another route already brought this person here, so the watch opened late.
    camera = _WatchedCamera(tmp_path, _nothing_seen_live())
    camera.store.add_event(
        camera_id="downstairs", kind="motion", topic="motion", message="live",
        snapshot_path="", recording_path="", objects_json="[]",
        created_at=camera.at(0.0).isoformat(), detection_intent_id="another-route",
        route_origin_camera_id="foyer", route_origin_event_id=222271,
    )
    camera.route_motion(1.0)
    camera.decide("adaptive/visual_backup")
    (payload,) = camera.jobs().values()
    recording = Mock()
    handler = MotionDecisionHandler(
        "downstairs", camera.store, recording, lambda *_args: "", json.dumps,
        route_admission_callback=camera.watches.consume_origin,
    )

    outcome = handler.refine(
        payload["topic"], "", camera.at(1.0), payload["qualification"], existing_event_id=None,
        require_eligible_object=True, require_motion_correlation=True,
    )

    recording.assert_not_called()
    assert outcome.rejection_reason == "route_target_already_admitted"
    assert camera.watches.match("downstairs", camera.at(2.0).timestamp()) is None


def _route_person(at, *, in_zone: bool):
    box = dict(x1=1, x2=10, y1=1, y2=14 if in_zone else 4)
    obj = dict(label="person", confidence=.94, incident_eligible=in_zone, box=box,
               detection_frame_width=20, detection_frame_height=20,
               temporal_consensus=True, confidence_eligible=True)
    if not in_zone:
        obj.update(incident_ineligible_reasons=["outside_incident_zone"], temporal_observations=4,
                   zone_admission_reason="outside_incident_zone", spatial_zone_eligible=False)
    observations = [
        dict(obj, frame_source="recorded_main", frame_timestamp_exact=True, scene_track_key="moving",
             captured_at_epoch=at.timestamp() + i / 2, box=dict(box, x1=1 + i * 3, x2=10 + i * 3))
        for i in range(4)
    ]
    return RecordedDetectionResult(
        np.zeros((20, 20, 3), np.uint8),
        [obj, {"status": "scene_observations", "observations": observations}], "", {},
        frame_captured_at_epoch=at.timestamp(), frame_source="recorded_main",
        frame_timestamp_exact=True, sampled_window=_covers(at, {}),
    )


@pytest.mark.parametrize("later", [2, 15])
def test_unsupported_route_observation_leaves_watch_for_supported_occurrence(tmp_path, later):
    from tests.test_scene_zone_admission import policy, zone

    camera = _WatchedCamera(tmp_path, _nothing_seen_live())
    for seconds in (1, later):
        camera.route_motion(seconds)
        camera.decide("adaptive/visual_backup")
    looks = []
    published = Mock()
    admitted = Mock(side_effect=camera.watches.consume_origin)

    def recorded(at, qualification):
        looks.append(at)
        return _route_person(at, in_zone=at != camera.at(1))

    camera.incidents.decision_processor = MotionDecisionHandler(
        "downstairs", camera.store, recorded, lambda *_: "", json.dumps,
        event_callback=published, route_admission_callback=admitted,
        establishment_zone_policy=lambda: policy(zone("Yard", "incident", .4, .9)),
    )
    _run_worker(camera)
    assert looks == [camera.at(1), camera.at(later)]
    admitted.assert_called_once_with("downstairs", "foyer", 222271)
    with camera.store._connect() as conn:
        rejected, winner = conn.execute(
            "select e.id,e.detection_intent_id,d.verdict,a.event_id from events e "
            "join scene_event_establishment x on x.event_id=e.id "
            "join scene_activity_decisions d on x.decision_id=d.id "
            "left join route_incident_admissions a on e.id=a.event_id order by e.id"
        )
        assert rejected["verdict"] == "unsupported"
        assert rejected["event_id"] is None and rejected["detection_intent_id"] != ROUTE_ID
        assert tuple(winner) == (winner["id"], ROUTE_ID, "supported", winner["id"])
        assert conn.execute("select count(*) from acquired_sample_events where event_id=?",
                            (rejected["id"],)).fetchone()[0] == 4
        assert conn.execute("select publication_done from event_evidence_outbox where event_id=? "
                            "and kind='evidence_updated'", (rejected["id"],)).fetchone()[0] == 1
        assert conn.execute("select count(*) from scene_incidents where state='active'").fetchone()[0] == 1
        assert [r[0] for r in conn.execute("select event_id from motion_audits order by created_at")] == [
            None, winner["id"],
        ]
    assert [(c.args[0], c.args[1]["event_id"]) for c in published.call_args_list] == [
        ("incident", winner["id"]), ("object", winner["id"]),
    ]
    forget_startup_recovery()
    reopened = EventStore(tmp_path)
    assert reopened.route_target_admitted("foyer", 222271, "downstairs")
    assert reopened.motion_audits()[1] == 2
    assert reopened.motion_audits(outcome="clear")[1] == 0


def _insert_sampled_route_sibling(conn):
    conn.execute(
        "insert into detection_jobs(id,camera_id,dedupe_key,payload_json,state,available_at,created_at,"
        "updated_at,route_watch_id,route_policy,sampled_from,sampled_to) "
        "select 'sibling',camera_id,'check:sibling',json_set(payload_json,'$.refined_outcome',json(?)),"
        "'completed',available_at,created_at,updated_at,route_watch_id,route_policy,requested_from,"
        "requested_to from detection_jobs",
        (json.dumps({"sampled_look": {"fixture": "verified"}, "object_detected": False,
                     "rejection_reason": "no_eligible_object"}),),
    )


@pytest.mark.parametrize("supported", [True, False])
@pytest.mark.parametrize("recovery", ["lease", "terminal", "sibling"])
def test_reclaimed_route_result_after_event_commit_precedes_the_shared_watch(tmp_path, supported, recovery):
    from tests.test_scene_zone_admission import policy, zone

    camera = _WatchedCamera(tmp_path, _nothing_seen_live())
    camera.route_motion(1)
    camera.decide("adaptive/visual_backup")
    job = camera.store.claim_detection_job("downstairs", lease_owner="lost")
    payload = job["payload"]
    published = Mock()
    recorded = Mock(side_effect=lambda at, _: _route_person(at, in_zone=supported))

    def handler():
        return MotionDecisionHandler(
            "downstairs", camera.store, recorded, lambda *_: "snapshots/frame.webp", json.dumps,
            event_callback=published, establishment_zone_policy=lambda: policy(zone("Yard", "incident", .4, .9)),
        )

    first = handler().refine(
        payload["topic"], payload["message"], camera.at(1), dict(payload["qualification"]),
        existing_event_id=None, require_eligible_object=True, require_motion_correlation=True,
    )
    assert bool(first.event_id) is supported
    # Simulate process loss before any jobs-ledger checkpoint or completion.
    with camera.store._connect_jobs() as conn:
        conn.execute("update detection_jobs set lease_expires_at=?", (time.time() - 1,))
        if recovery == "terminal":
            conn.execute("update detection_jobs set state='failed',last_error='stale_refinement'")
        elif recovery == "sibling":
            # A sibling's empty result cannot supersede an occurrence
            # which already acquired its own evidence.
            _insert_sampled_route_sibling(conn)
    forget_startup_recovery()
    camera.store = camera.incidents.refinement_store = EventStore(tmp_path)
    camera.incidents.decision_processor = handler()
    claim = camera.store.claim_detection_job
    claimed = []

    def observe_claim(*args, **kwargs):
        result = claim(*args, **kwargs)
        if result:
            claimed.append(result.get("sampled_by"))
        return result

    with patch.object(camera.store, "claim_detection_job", observe_claim):
        _run_worker(camera)
    if recovery == "sibling":
        assert claimed == ["sibling"]
    with camera.store._connect() as conn:
        event, = conn.execute("select id from events")
        assert conn.execute("select count(*) from acquired_sample_events").fetchone()[0] == 4
        audit, = conn.execute("select * from motion_audits")
    assert audit["decision_id"] == payload["qualification"]["route_occurrence_id"]
    assert audit["event_id"] == (event["id"] if supported else None)
    assert audit["reason"] == ("visual_backup_trigger" if supported else "scene_activity_unsupported")
    assert audit["object_detected"] == 1 and audit["snapshot_path"] == "snapshots/frame.webp"
    assert [c.args[0] for c in published.call_args_list] == (["incident", "object"] if supported else [])
    assert recorded.call_count == 1


def _refine_recorded_route(handler, job):
    return handler.refine(
        job["topic"], job["message"], datetime.fromisoformat(job["event_at"]),
        dict(job["qualification"]), existing_event_id=None,
        require_eligible_object=True, require_motion_correlation=True,
    )


@pytest.mark.parametrize("when", ["after_miss", "during_sampling", "during_sibling_validation"])
@pytest.mark.parametrize("kind", ["admission", "unsupported", "extension"])
def test_reclaimed_route_owner_replays_an_overlapping_commit(tmp_path, monkeypatch, kind, when):
    from tests.test_scene_zone_admission import policy, zone

    camera = _WatchedCamera(tmp_path, _nothing_seen_live())
    camera.route_motion(1)
    camera.decide("adaptive/visual_backup")
    first = EventStore(tmp_path)
    job = first.claim_detection_job("downstairs", lease_owner="original")
    payload = job["payload"]
    with first._connect_jobs() as conn:
        conn.execute("update detection_jobs set lease_expires_at=0 where id=?", (job["id"],))
        if when == "during_sibling_validation":
            _insert_sampled_route_sibling(conn)

    def first_look(at, _qualification):
        offset = 1 if kind == "extension" and at == camera.at(1) else 0
        result = _route_person(at + timedelta(seconds=offset), in_zone=kind != "unsupported")
        result.objects[0]["temporal_first_confirmed_offset_seconds"] = offset
        return result

    sampled = Mock(side_effect=first_look)
    gallery = Mock()

    def empty_sample(at, _qualification):
        if when == "during_sampling":
            commit_original()
        return replace(_route_person(at, in_zone=True), objects=[], gallery=gallery)

    negative = Mock(side_effect=empty_sample)
    published = Mock()
    zones = policy(zone("Yard", "incident", .4, .9)) if kind == "unsupported" else _full_frame_policy()

    def handler(store):
        return MotionDecisionHandler(
            "downstairs", store, sampled if store is first else negative,
            lambda *_: "snapshots/original.webp", json.dumps,
            event_callback=published, establishment_zone_policy=lambda: zones,
        )

    if kind == "extension":
        # Even after extension the incident starts later than this trigger.
        later = {**payload, "event_at": camera.at(12).isoformat(),
                 "qualification": {**payload["qualification"], "route_occurrence_id": "later"}}
        assert _refine_recorded_route(handler(first), later).event_id is not None
    committed = []
    lookup = camera.store.route_occurrence_result

    def commit_original():
        # The old owner finishes the event transaction after losing the
        # job lease. It cannot checkpoint the result on the new lease.
        qualification = {**payload["qualification"], "route_refinement_attempt": job["attempts"]}
        outcome = _refine_recorded_route(handler(first), {**payload, "qualification": qualification})
        committed.append(outcome.event_id)
        assert not first.checkpoint_detection_job(job["id"], payload, lease_owner="original")

    def commit_after_miss(*args, **kwargs):
        result = lookup(*args, **kwargs)
        if result is None and not committed and when == "after_miss":
            commit_original()
        return result

    if when == "during_sibling_validation":
        validate = camera.incidents.sampled_look_current

        def validate_sibling(*args):
            accepted = validate(*args)
            commit_original()
            return accepted

        monkeypatch.setattr(camera.incidents, "sampled_look_current", validate_sibling)
    monkeypatch.setattr(camera.store, "route_occurrence_result", commit_after_miss)
    camera.incidents.decision_processor = handler(camera.store)
    _run_worker(camera)
    with camera.store._connect() as conn:
        event, = conn.execute("select id,created_at from events")
        audit, = conn.execute("select * from motion_audits")
    with camera.store._connect_jobs() as conn:
        saved, = conn.execute(
            "select state, event_id, payload_json from detection_jobs where id=?", (job["id"],),
        )
    expected_id = event["id"] if kind != "unsupported" else None
    assert committed == [expected_id]
    if kind == "extension":
        assert event["created_at"] == camera.at(2).isoformat()
    assert saved["state"] == "completed"
    assert saved["event_id"] == audit["event_id"] == expected_id
    assert json.loads(saved["payload_json"])["refined_outcome"]["object_detected"] is True
    assert json.loads(audit["features_json"])["refinement_attempt"] == job["attempts"]
    assert audit["snapshot_path"] == ("" if kind == "extension" else "snapshots/original.webp")
    assert audit["reason"] == ("scene_activity_unsupported" if kind == "unsupported" else "visual_backup_trigger")
    assert [c.args[0] for c in published.call_args_list] == ([] if kind == "unsupported" else ["incident", "object"])
    assert sampled.call_count == (2 if kind == "extension" else 1)
    assert negative.call_count == (when == "during_sampling")
    assert gallery.close.call_count == negative.call_count


@pytest.mark.parametrize("mode", ["legacy_job", "legacy_store", "cancel_admission", "cancel_receipt"])
def test_route_skip_before_sampling_respects_legacy_stores_and_cancellation(tmp_path, monkeypatch, mode):
    from survng.app.evidence_work import EvidenceWorkPreempted, cancellable_evidence_work

    camera = _WatchedCamera(tmp_path, _nothing_seen_live())
    camera.route_motion(1)
    camera.decide("adaptive/visual_backup")
    job, = camera.jobs().values()
    winner = camera.store.add_event(
        "downstairs", "motion", created_at=camera.at(0).isoformat(), detection_intent_id=ROUTE_ID,
        route_origin_camera_id="foyer", route_origin_event_id=222271,
    )
    assert winner["route_admitted"]
    sampled, writer, closed = Mock(), Mock(), Mock()
    handler = MotionDecisionHandler(
        "downstairs", camera.store, sampled, writer, json.dumps,
        route_admission_callback=closed, establishment_zone_policy=_full_frame_policy,
    )
    if mode.startswith("cancel_"):
        stop = threading.Event()
        target = "route_occurrence_result" if mode == "cancel_receipt" else "route_target_admitted"
        resolve = getattr(camera.store, target)
        calls = 0

        def cancel(*args, **kwargs):
            nonlocal calls
            result = resolve(*args, **kwargs)
            calls += 1
            if calls == (2 if mode == "cancel_receipt" else 1):
                stop.set()
            return result

        monkeypatch.setattr(camera.store, target, cancel)
        with pytest.raises(EvidenceWorkPreempted), cancellable_evidence_work(stop.is_set):
            _refine_recorded_route(handler, job)
        closed.assert_not_called()
    else:
        if mode == "legacy_job":
            job["qualification"].pop("route_occurrence_id")
        else:
            monkeypatch.setattr(camera.store, "route_occurrence_result", None)
        skipped = _refine_recorded_route(handler, job)
        assert skipped.event_id is None and skipped.rejection_reason == "route_target_already_admitted"
        closed.assert_called_once_with("downstairs", "foyer", 222271)
    sampled.assert_not_called()
    writer.assert_not_called()


@pytest.mark.parametrize("confirmation", [None, 11., 12.])
def test_recorded_sibling_still_samples_but_skips_a_discarded_cover(tmp_path, confirmation):
    camera = _WatchedCamera(tmp_path, _nothing_seen_live())
    for seconds in (1, 12):
        camera.route_motion(seconds)
        camera.decide("adaptive/visual_backup")
    early, winner = camera.jobs().values()
    sampled = []
    saved = []
    notified = Mock()
    gallery = Mock()

    def recorded(at, _qualification):
        sampled.append(at)
        result = _route_person(at, in_zone=True)
        if at == camera.at(1):
            result.objects[0]["temporal_first_confirmed_offset_seconds"] = confirmation
            return replace(result, gallery=gallery)
        return result

    def write_snapshot(_frame, at):
        saved.append(at)
        return f"snapshots/{len(saved)}.webp"

    handler = MotionDecisionHandler(
        "downstairs", camera.store, recorded, write_snapshot, json.dumps,
        event_callback=notified, establishment_zone_policy=_full_frame_policy,
    )

    original = _refine_recorded_route(handler, winner)
    assert original.event_id is not None
    duplicate = _refine_recorded_route(handler, early)
    assert duplicate.rejection_reason == "route_target_already_admitted"
    assert duplicate.event_id is None and not duplicate.snapshot_path
    assert sampled == [camera.at(12), camera.at(1)]
    assert [c.args[0] for c in notified.call_args_list].count("incident") == 1
    with camera.store._connect() as conn:
        event, = conn.execute("select id,created_at,snapshot_path from events")
        assert tuple(event) == (original.event_id, camera.at(12).isoformat(), "snapshots/1.webp")
        assert conn.execute("select count(*) from route_occurrence_results").fetchone()[0] == 1
    assert saved == [camera.at(12)]
    gallery.close.assert_called_once_with()


@pytest.mark.parametrize("stage", ["sampling", "writer"])
def test_recorded_route_redelivery_honors_another_owners_receipt(tmp_path, stage):
    camera = _WatchedCamera(tmp_path, _nothing_seen_live())
    camera.route_motion(1)
    camera.decide("adaptive/visual_backup")
    job, = camera.jobs().values()
    notified = Mock()
    other = MotionDecisionHandler(
        "downstairs", EventStore(tmp_path), lambda at, _: _route_person(at, in_zone=True),
        lambda *_: "snapshots/accepted.webp", json.dumps, event_callback=notified,
        establishment_zone_policy=_full_frame_policy,
    )

    def recorded(at, _qualification):
        if stage == "sampling":
            _refine_recorded_route(other, job)
        return _route_person(at, in_zone=True)

    def save(_frame, _at):
        # A concurrent commit must also succeed while the image is being written.
        _refine_recorded_route(other, job)
        return "snapshots/late.webp"

    writer = Mock(side_effect=save)
    handler = MotionDecisionHandler(
        "downstairs", camera.store, recorded, writer, json.dumps, event_callback=notified,
        establishment_zone_policy=_full_frame_policy,
    )
    outcome = _refine_recorded_route(handler, job)
    assert outcome.event_id is not None and outcome.snapshot_path == "snapshots/accepted.webp"
    assert outcome.object_detected and not outcome.rejection_reason
    assert writer.call_count == (stage == "writer")
    assert [c.args[0] for c in notified.call_args_list].count("incident") == 1
    with camera.store._connect() as conn:
        assert conn.execute("select count(*) from events").fetchone()[0] == 1
        assert conn.execute("select event_id from route_occurrence_results").fetchone()[0] == outcome.event_id


@pytest.mark.parametrize("failure", ["cancel", "read_error", "write_error"])
def test_recorded_route_keeps_a_possible_earlier_cover_and_checks_cancellation(tmp_path, monkeypatch, failure):
    import sqlite3

    from survng.app.evidence_work import EvidenceWorkPreempted, cancellable_evidence_work

    camera = _WatchedCamera(tmp_path, _nothing_seen_live())
    camera.route_motion(1)
    camera.decide("adaptive/visual_backup")
    job, = camera.jobs().values()
    winner = camera.store.add_event(
        "downstairs", "motion", created_at=camera.at(12).isoformat(), detection_intent_id=ROUTE_ID,
        route_origin_camera_id="foyer", route_origin_event_id=222271,
    )
    assert winner["route_admitted"]
    gallery = Mock()

    def recorded(at, _qualification):
        result = _route_person(at, in_zone=True)
        result.objects[0]["temporal_first_confirmed_offset_seconds"] = 10.999999
        return replace(result, gallery=gallery if failure != "write_error" else None)

    writer = Mock(side_effect=OSError("encode failed"))
    handler = MotionDecisionHandler(
        "downstairs", camera.store, recorded, writer, json.dumps, establishment_zone_policy=_full_frame_policy,
    )
    cancelled = threading.Event()
    lookup = camera.store.resolved_recorded_route

    def cancel_during_read(*args, **kwargs):
        result = lookup(*args, **kwargs)
        cancelled.set()
        return result

    if failure == "write_error":
        with pytest.raises(OSError, match="encode failed"):
            _refine_recorded_route(handler, job)
        writer.assert_called_once()
    else:
        if failure == "cancel":
            monkeypatch.setattr(camera.store, "resolved_recorded_route", cancel_during_read)
            with pytest.raises(EvidenceWorkPreempted), cancellable_evidence_work(cancelled.is_set):
                _refine_recorded_route(handler, job)
        else:
            failing = Mock(side_effect=sqlite3.OperationalError("busy"))
            monkeypatch.setattr(camera.store, "resolved_recorded_route", failing)
            with pytest.raises(sqlite3.OperationalError, match="busy"):
                _refine_recorded_route(handler, job)
        writer.assert_not_called()
        gallery.close.assert_called_once_with()
    assert camera.store.route_event_admitted(winner["id"])


def test_recorded_route_waits_for_an_inflight_extension_receipt(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import contextmanager

    from survng.app.main_database import MainDatabaseConnection

    camera = _WatchedCamera(tmp_path, _nothing_seen_live())
    for seconds in (1, 12):
        camera.route_motion(seconds)
        camera.decide("adaptive/visual_backup")
    early, later = camera.jobs().values()
    published = Mock()

    def handler(store, offset, writer):
        def sample(at, _qualification):
            result = _route_person(at, in_zone=True)
            result.objects[0]["temporal_first_confirmed_offset_seconds"] = offset
            return result

        return MotionDecisionHandler(
            "downstairs", store, sample, writer, json.dumps, event_callback=published,
            establishment_zone_policy=_full_frame_policy,
        )

    other = EventStore(tmp_path)
    original = handler(other, 0., lambda *_: "")
    winner = _refine_recorded_route(original, later)
    assert winner.event_id is not None
    inserted = threading.Event()
    resume = threading.Event()
    write = other._recording_write

    @contextmanager
    def pause_before_commit(*args):
        with write(*args) as conn:
            yield conn
            assert conn.execute("select count(*) from route_occurrence_results").fetchone()[0] == 2
            inserted.set()
            assert resume.wait(5)

    # Release the original writer as soon as the reclaimed owner requests
    # serialization. An ordinary WAL reader instead sees the old winner.
    acquire = MainDatabaseConnection._acquire_writer

    def let_writer_commit(conn):
        resume.set()
        return acquire(conn)

    monkeypatch.setattr(other, "_recording_write", pause_before_commit)
    writer = Mock(return_value="")
    reclaimed = handler(camera.store, None, writer)
    with ThreadPoolExecutor(max_workers=1) as pool:
        extension = pool.submit(_refine_recorded_route, original, early)
        try:
            assert inserted.wait(5)
            monkeypatch.setattr(MainDatabaseConnection, "_acquire_writer", let_writer_commit)
            result = _refine_recorded_route(reclaimed, early)
        finally:
            resume.set()
        assert extension.result(timeout=5).event_id == winner.event_id
    assert result.event_id == winner.event_id and result.object_detected
    assert not result.rejection_reason and not result.snapshot_path
    writer.assert_not_called()
    assert [c.args[0] for c in published.call_args_list].count("incident") == 1


def test_later_occurrence_on_same_watch_cannot_refine_another_live_winner(tmp_path):
    camera = _WatchedCamera(tmp_path, _nothing_seen_live())
    for seconds in (1, 2):
        camera.route_motion(seconds)
        camera.decide("adaptive/visual_backup")
    first, sibling = camera.jobs().values()
    handler = MotionDecisionHandler(
        "downstairs", camera.store, lambda at, _: replace(_route_person(at, in_zone=True), refinement_pending=True),
        lambda *_: "", json.dumps, establishment_zone_policy=_full_frame_policy,
    )

    def handle(job):
        return handler.handle(job["topic"], "", datetime.fromisoformat(job["event_at"]), job["qualification"],
                              require_eligible_object=True, require_motion_correlation=True)

    winner = handle(first)
    assert winner.event_id is not None and winner.refinement_pending
    replay = handle(first)
    assert replay.event_id == winner.event_id and replay.refinement_pending
    later = handle(sibling)
    assert later.rejection_reason == "route_target_already_admitted"
    assert later.event_id is None and later.refinement_event_id is None and not later.refinement_pending


def test_live_crash_replays_its_acquisition_then_checks_the_recording_independently(tmp_path, monkeypatch):
    from tests.test_scene_zone_admission import policy, zone

    camera = _WatchedCamera(tmp_path, _nothing_seen_live())
    live = Mock(side_effect=lambda at, _: replace(_route_person(at, in_zone=False), refinement_pending=True))
    recorded = Mock(side_effect=lambda at, _: _route_person(at, in_zone=True))
    published = Mock()

    def handler(store):
        return MotionDecisionHandler(
            "downstairs", store, recorded, lambda *_: "", json.dumps, event_callback=published,
            initial_evidence_detection_provider=live,
            establishment_zone_policy=lambda: policy(zone("Yard", "incident", .4, .9)),
        )

    camera.incidents.decision_processor = handler(camera.store)
    camera.route_motion(1)
    with monkeypatch.context() as crashed:
        crashed.setattr(camera.incidents, "_queue_refinement", Mock(side_effect=RuntimeError("interrupted")))
        with pytest.raises(RuntimeError, match="interrupted"):
            camera.decide("adaptive/visual_backup")
    with camera.store._connect_jobs() as conn:
        conn.execute("update motion_trigger_jobs set lease_expires_at=0")
    forget_startup_recovery()
    recovered = _WatchedCamera(tmp_path, _nothing_seen_live())
    recovered.incidents.decision_processor = handler(recovered.store)
    recovered.decide("adaptive/visual_backup")
    _run_worker(recovered)
    assert live.call_count == recorded.call_count == 1
    with recovered.store._connect() as conn:
        raw, winner = conn.execute("select id,detection_intent_id from events order by id")
        assert raw["detection_intent_id"] is None and winner["detection_intent_id"] == ROUTE_ID
        audit, = conn.execute("select event_id,object_detected from motion_audits")
        assert tuple(audit) == (winner["id"], 1)
    assert [c.args[0] for c in published.call_args_list] == ["incident", "object"]


@pytest.mark.parametrize("restriction", ["threshold", "zone", "mixed", "damaged", "failed_slot", "uncertain", "reanalysis"])
def test_delayed_route_extension_needs_its_own_policy_and_supporting_time(tmp_path, restriction):
    from tests.test_scene_zone_admission import policy, zone

    camera = _WatchedCamera(tmp_path, _nothing_seen_live())
    for seconds in (1, 12):
        camera.route_motion(seconds)
        camera.decide("adaptive/visual_backup")
    earlier, later = camera.jobs().values()
    earlier["qualification"]["establishment_zone_policy"] = (
        policy(zone("Yard", "incident", .8, 1.0)) if restriction == "zone"
        else policy(require=False, confidence_threshold=.99 if restriction == "threshold" else .85)
    )

    def provider(at, _qualification):
        result = _route_person(at, in_zone=True)
        if at == camera.at(1) and restriction == "reanalysis":
            # A previous pass sharing this frame and geometry cannot lend
            # its higher score to the current check.
            for index, item in enumerate(result.objects[1]["observations"]):
                camera.store.acquire_scene_sample(
                    sample_id=f"prior-{index}", camera_id="downstairs", captured_epoch=item["captured_at_epoch"],
                    source="recorded_main", status="complete", observations=[item],
                )
                item["confidence"] = .5
            result.objects[0]["confidence"] = .5
        if at == camera.at(1) and restriction == "mixed":
            # Only observations from the second half pass the saved threshold.
            for item in result.objects[1]["observations"][:2]:
                item["confidence"] = .5
            result.objects[0]["confidence"] = .5
        if at == camera.at(1) and restriction in {"damaged", "failed_slot", "uncertain"}:
            batch = result.objects[1]
            if restriction == "failed_slot":
                batch["samples"] = [
                    {"captured_epoch": item["captured_at_epoch"], "source": "recorded_main", "status": "failed",
                     "metadata": {"decoder_damage": True}}
                    for item in batch["observations"]
                ]
            else:
                for item in batch["observations"]:
                    if restriction == "damaged":
                        item["decoder_damage"] = True
                    else:
                        item["frame_timestamp_exact"] = False
        return result

    published = Mock()
    handler = MotionDecisionHandler(
        "downstairs", camera.store, provider, lambda *_: "", json.dumps, event_callback=published,
        establishment_zone_policy=_full_frame_policy,
    )
    for job in (later, earlier):
        handler.refine(job["topic"], "", datetime.fromisoformat(job["event_at"]), job["qualification"],
                       existing_event_id=None, require_eligible_object=True, require_motion_correlation=True)
    with camera.store._connect() as conn:
        expected = camera.at(2 if restriction == "mixed" else 12)
        event, = conn.execute("select created_at from events")
        assert event["created_at"] == expected.isoformat()
        assert [r[0] for r in conn.execute("select start_epoch from scene_incidents")] == [expected.timestamp()]
    assert [c.args[0] for c in published.call_args_list] == ["incident", "object"]


@pytest.mark.parametrize("condition", ["arrival", "unchanged", "failed", "damaged", "inexact", "threshold", "no_policy"])
def test_delayed_route_arrival_uses_the_verified_empty_frame(tmp_path, condition):
    from survng.app.motion_pipeline.recorded_evidence import _RecordedDetectionSample, _temporal_consensus
    from tests.test_recorded_object_detection import RecordedBatchPolicyTest, detected
    from tests.test_scene_zone_admission import policy

    camera = _WatchedCamera(tmp_path, _nothing_seen_live())
    for seconds in (1, 16):
        camera.route_motion(seconds)
        camera.decide("adaptive/visual_backup")
    earlier, later = camera.jobs().values()
    later["qualification"]["establishment_zone_policy"] = _full_frame_policy()
    if condition != "no_policy":
        earlier["qualification"]["establishment_zone_policy"] = policy(
            require=False, confidence_threshold=.99 if condition == "threshold" else .85,
        )

    def recorded(at, _qualification):
        if at == camera.at(16):
            return _route_person(at, in_zone=True)
        # Beyond the ten-second notice window the only activity is the
        # change from the empty frame at +8.5 to a still person at +12.
        samples = []
        for offset in (-1, -.5, 8.5, 12, 12.5):
            frame = np.zeros((100, 100, 3), np.uint8)
            if offset >= 12 or condition == "unchanged":
                frame[20:80, 30:60] = 200
            person = dict(detected("person", .94, (30, 20, 60, 80)),
                          detection_frame_height=100, detection_frame_width=100)
            samples.append(_RecordedDetectionSample(
                offset, frame, [person] if offset >= 12 else [], "main.mp4", exact_timestamp=True,
            ))
        selected, objects = _temporal_consensus(samples, minimum_confirmations=2)
        assert objects[0]["temporal_robust_new_appearance"]
        assert objects[0]["temporal_first_confirmed_offset_seconds"] == 12
        detector = RecordedBatchPolicyTest().backend()
        detector.camera.id = "downstairs"
        result = detector._recorded_result(
            selected, objects, samples, {}, time.monotonic(), refinement_pending=False, event_epoch=at.timestamp(),
        )
        records = result.objects[-1]["samples"]
        witnesses = [w for s in records for w in s["metadata"]["activity_witnesses"]]
        if condition == "unchanged":
            assert not witnesses
        else:
            witness, = witnesses
            assert witness["kind"] == "localized_arrival"
            assert witness["from_sample_id"] == records[2]["id"]
        if condition == "failed":
            records[2]["status"] = "failed"
        elif condition == "damaged":
            records[2]["metadata"]["decoder_damage"] = True
        elif condition == "inexact":
            # A previous exact analysis of this same sample ID cannot lend
            # its timing quality to this pass.
            baseline = records[2]
            camera.store.acquire_scene_sample(
                sample_id=baseline["id"], camera_id="downstairs", captured_epoch=baseline["captured_epoch"],
                source="recorded_main", status="complete", observations=[], metadata=baseline["metadata"],
            )
            baseline["metadata"]["frame_timestamp_exact"] = False
        return result

    published = Mock()
    handler = MotionDecisionHandler(
        "downstairs", camera.store, recorded, lambda *_: "", json.dumps, event_callback=published,
    )
    for job in (later, earlier):
        handler.refine(job["topic"], "", datetime.fromisoformat(job["event_at"]), job["qualification"],
                       existing_event_id=None, require_eligible_object=True, require_motion_correlation=True)
    with camera.store._connect() as conn:
        expected = camera.at(13 if condition == "arrival" else 16)
        event, = conn.execute("select created_at from events")
        assert event["created_at"] == expected.isoformat()
        assert [r[0] for r in conn.execute("select start_epoch from scene_incidents")] == [expected.timestamp()]
    assert [c.args[0] for c in published.call_args_list] == ["incident", "object"]


@pytest.mark.parametrize("second_look", ["person", "nobody", "missing"])
def test_a_check_stopped_by_something_that_opens_no_incident_samples_the_rest(
    tmp_path: Path, second_look: str,
) -> None:
    # Upper garage: a parked car in an ignore zone is confirmed within a second
    # and ends the check. A person who walks in at 5 s joined that check.
    camera = _WatchedCamera(tmp_path, _nothing_seen_live())
    for seconds in (0.0, 5.0):
        camera.route_motion(seconds)
        camera.decide("adaptive/visual_backup")
    assert len(camera.jobs()) == 2
    person = {
        "label": "person", "confidence": 0.9,
        "box": {"x1": 1, "y1": 1, "x2": 10, "y2": 10},
        "detection_frame_width": 20, "detection_frame_height": 20, "incident_eligible": True,
    }
    parked = {**person, "label": "car", "incident_eligible": False, "zone_admission_reason": "ignored_zone"}
    assert _categorically_excluded(parked)
    looks = []

    def recorded(at, qualification):
        sampling = qualification.get("evidence_sampling")
        looks.append(sampling)
        # The first look had to wait a minute for its recording.
        with camera.store._connect_jobs() as connection:
            connection.execute("update detection_jobs set created_at = ? where state='running'",
                               (camera.at(-60.0).isoformat(),))
        seen = [dict(parked), dict(person)] if sampling and second_look == "person" else [dict(parked)]
        if sampling and second_look == "missing":
            return RecordedDetectionResult(None, [{"status": "no_recorded_frame"}], "", {},
                                           sampling_failure=SamplingFailure.FILE_MISSING)
        return RecordedDetectionResult(
            np.zeros((20, 20, 3), dtype=np.uint8), seen, "", {},
            frame_captured_at_epoch=at.timestamp(), frame_source="recorded_main",
            next_look=(lambda: (12.5, time.time() - 45.0)) if not sampling else None,
            sampled_window=_covers(at, qualification) if sampling else None,
        )

    snapshots = Mock(return_value="")
    camera.incidents.decision_processor = MotionDecisionHandler(
        "downstairs", camera.store, recorded, snapshots, json.dumps,
        establishment_zone_policy=_full_frame_policy,
    )
    _run_worker(camera)

    # Neither missing footage nor a zone-rejected detection proves the
    # recording was empty. Only the incident settles the other request.
    assert looks == [None, {"minimum_last_offset_seconds": 12.5, "second_look": True}] * (
        1 if second_look == "person" else 2
    )
    assert snapshots.call_count == {"person": 1, "nobody": 2, "missing": 0}[second_look]
    with camera.store._connect_jobs() as connection:
        assert [row[0] for row in connection.execute("select state from detection_jobs")] == ["completed"] * 2
    with camera.store._connect() as connection:
        assert connection.execute("select count(*) from events").fetchone()[0] == int(second_look == "person")


@pytest.mark.parametrize("status", [
    {"status": "no_recorded_frame", "reason": "decode_budget_timeout"},
    {"status": "inference_error"},
])
def test_a_second_look_that_failed_for_now_is_tried_again(tmp_path: Path, status: dict) -> None:
    camera = _WatchedCamera(tmp_path, _nothing_seen_live())
    camera.route_motion(1.0)
    camera.decide("adaptive/visual_backup")
    (payload,) = camera.jobs().values()
    frame = np.zeros((20, 20, 3), dtype=np.uint8) if "reason" not in status else None
    handler = MotionDecisionHandler(
        "downstairs", camera.store, lambda *_args: RecordedDetectionResult(frame, [dict(status)], "", {}),
        lambda *_args: "", json.dumps,
    )

    outcome = handler.refine(
        payload["topic"], "", camera.at(1.0),
        {**payload["qualification"], "evidence_sampling": {"second_look": True}},
        existing_event_id=None, require_eligible_object=True, require_motion_correlation=True,
    )

    # The recorded worker retries a check that comes back undecided.
    assert outcome.object_detected is None


def test_backlogged_motion_keeps_each_occurrence_through_restart(tmp_path: Path) -> None:
    camera = _WatchedCamera(tmp_path, _nothing_seen_live())
    camera.route_motion(1)
    first = camera.events.next_trigger(0.1)
    assert first is not None
    camera.route_motion(1)  # in-flight duplicate
    camera.route_motion(16)
    camera.route_motion(16)  # queued duplicate
    camera.route_motion(25)
    assert camera.store.motion_trigger_status("downstairs") == {"running": 1, "queued": 2}
    camera.events.release_deliveries([first])
    camera.events.clear()  # recover solely from SQLite
    for _ in range(3):
        camera.decide("adaptive/visual_backup")
    jobs = list(camera.jobs().values())
    assert [job["event_at"] for job in jobs] == [camera.at(sec).isoformat() for sec in (1, 16, 25)]
    assert {job["qualification"]["detection_intent_id"] for job in jobs} == {ROUTE_ID}
    assert len({job["qualification"]["route_occurrence_id"] for job in jobs}) == 3
    assert camera.decision.handle.call_count == 3


@pytest.mark.parametrize("parked,confirmed,offset", [
    (True, True, 0), (False, True, 0), (False, False, 0), (False, True, 4), (False, True, 12),
])
def test_earlier_delayed_confirmation_extends_one_later_alert(
    tmp_path: Path, parked: bool, confirmed: bool, offset: int,
) -> None:
    camera = _WatchedCamera(tmp_path, _nothing_seen_live())
    for seconds in (1, 12):
        camera.route_motion(seconds)
        camera.decide("adaptive/visual_backup")
    person = {
        "label": "person", "confidence": 0.9, "incident_eligible": True,
        "box": {"x1": 1, "y1": 1, "x2": 10, "y2": 10},
        "detection_frame_width": 20, "detection_frame_height": 20,
    }
    looked = []
    published = Mock()

    def recorded(at, _qualification):
        looked.append(at)
        if len(looked) == 1 and not parked:
            return RecordedDetectionResult(None, [{"status": "no_recorded_frame"}], "", {})
        ignored = len(looked) == 1
        obj = {**person, "label": "car", "incident_eligible": False,
               "zone_admission_reason": "ignored_zone"} if ignored else dict(person)
        if len(looked) == 3 and offset:
            at = camera.at(1 + offset)
            obj.update(temporal_consensus=True, temporal_first_observation_offset_seconds=float(offset),
                       temporal_last_observation_offset_seconds=offset + 1.5)
        unconfirmed = len(looked) == 3 and not confirmed
        if unconfirmed:
            obj.update(incident_eligible=False, temporal_consensus=False,
                       incident_ineligible_reasons=["temporal_unconfirmed"], confidence_eligible=False)
        observations = [
            {**obj, "frame_source": "recorded_main", "frame_timestamp_exact": True,
             "scene_track_key": "moving", "captured_at_epoch": at.timestamp() + i / 2,
             "box": {"x1": 1 + i * 3, "x2": 10 + i * 3, "y1": 1, "y2": 10}}
            for i in range(1 if unconfirmed else 4)
        ]
        return RecordedDetectionResult(
            np.zeros((20, 20, 3), dtype=np.uint8),
            [obj, {"status": "scene_observations", "observations": observations}], "", {},
            frame_captured_at_epoch=at.timestamp(), frame_source="recorded_main", frame_timestamp_exact=True,
            next_look=(lambda: (12.5, time.time() + 0.3)) if ignored else None,
        )

    camera.incidents.decision_processor = MotionDecisionHandler(
        "downstairs", camera.store, recorded, lambda *_: "", json.dumps,
        event_callback=published, route_admission_callback=camera.watches.consume_origin,
        establishment_zone_policy=lambda: {"zones": [], "require_incident_zone": False},
    )
    _run_worker(camera)
    assert looked == [camera.at(sec) for sec in (1, 12, 1)]
    assert [args.args[0] for args in published.call_args_list].count("incident") == 1
    compact, = camera.store.recent_compact()
    if confirmed and 1 + offset < 12:
        assert compact["evidence_at"] == camera.at(12).isoformat()
    else:
        assert "evidence_at" not in compact
    with camera.store._connect() as conn:
        event, = conn.execute("select id, created_at from events")
        start = camera.at(min(1 + offset, 12) if confirmed else 12)
        assert event["created_at"] == start.isoformat()
        audits = conn.execute(
            "select coalesce(event_id,related_event_id), object_detected from motion_audits order by created_at"
        ).fetchall()
        assert tuple(audits[1]) == (event["id"], 1)
        if confirmed and 1 + offset < 12:
            assert tuple(audits[0]) == (event["id"], 1)
        else:
            assert audits[0][1] != 1
        assert [r[0] for r in conn.execute("select start_epoch from scene_incidents")] == [start.timestamp()]


def test_queued_short_plan_does_not_absorb_later_motion(tmp_path: Path) -> None:
    from tests.test_recorded_object_detection import RecordedBatchPolicyTest
    camera = _WatchedCamera(tmp_path, _nothing_seen_live())
    detector = RecordedBatchPolicyTest().backend(event_refinement_retry_seconds=0)
    camera.events.recorded_window = detector.recorded_look_covers
    camera.motion(1, "adaptive/active_followup", "episode:request:2")
    camera.route_motion(5)
    camera.decide("adaptive/active_followup")
    camera.decide("adaptive/visual_backup")
    assert len(camera.jobs()) == 2


def _route_burst(camera):
    from tests.test_motion_decision_handler import _LENS_MOTION

    for i in range(20):
        camera.route_motion(i / 2, motion_region_track_id=1, track_count=1, motion_regions=_LENS_MOTION)


def _burst_detector(camera, *, outage_root=None):
    from tests.test_recorded_object_detection import RecordedBatchPolicyTest

    epoch = camera.opened_at.timestamp()
    detector = RecordedBatchPolicyTest().backend(
        stages=[[-.5, 0, .5], [1, 1.5], [2, 2.5, 3, 3.5, 4, 4.5], [i / 2 for i in range(10, 18)]],
        rows=[dict(path="main.mp4", start_epoch=epoch - 1, end_epoch=epoch + 25)],
        event_refinement_retry_seconds=2,
        event_refinement_retry_interval_seconds=.005,
    )
    if outage_root:
        from survng.app.recorder import Recorder

        detector.recorder = Recorder("ffmpeg", outage_root, segment_seconds=10)
    detector._detect = Mock(wraps=detector._detect)
    return detector


def _fast_retries(camera, monkeypatch):
    retry = camera.store.retry_detection_job
    monkeypatch.setattr(camera.store, "retry_detection_job", lambda *args, **kw: retry(
        *args, **{**kw, "retry_delay_seconds": .01},
    ))


@pytest.mark.parametrize("person", [False, True])
def test_confirmed_parked_car_does_not_retry_or_hide_a_later_person(tmp_path, monkeypatch, person):
    from tests.test_recorded_object_detection import detected
    from tests.test_scene_zone_admission import policy, zone

    camera = _WatchedCamera(tmp_path, _nothing_seen_live(), age=45)
    _route_burst(camera)
    for _ in range(20):
        camera.decide("adaptive/visual_backup")
    detector = _burst_detector(camera)

    def infer(frame, **kwargs):
        objects = [detected("car", .94, (20, 50, 75, 85))]
        # The synthetic decoder encodes the file offset in tenths of a
        # second. The file starts one second before the first motion.
        tick = int(frame[0, 0, 0])
        if person and 60 <= tick <= 75:
            left = 5 + 2 * (tick - 60)
            objects.append(detected("person", .96, (left, 5, left + 38, 70)))
        return objects

    detector._detect_objects.side_effect = infer
    _fast_retries(camera, monkeypatch)
    calls = []

    def recorded(at, qualification):
        calls.append(at)
        result = detector.detect(at, qualification)
        if not person:
            assert result.confirmed_early
        return result

    camera.incidents.decision_processor = MotionDecisionHandler(
        "downstairs", camera.store, recorded, lambda *_: "", json.dumps,
        establishment_zone_policy=lambda: policy(zone("Driveway", "incident", .4, .99)),
    )
    _run_worker(camera)
    assert calls == [camera.at(i / 2) for i in range(len(calls))]
    if person:
        assert 1 < len(calls) <= 11
    else:
        assert len(calls) == 20
    assert camera.store.route_target_admitted("foyer", 222271, "downstairs") == person
    assert camera.store.motion_audits(outcome="clear")[1] == 0
    with camera.store._connect() as conn:
        assert conn.execute("select count(*) from events").fetchone()[0] == len(calls)
        if person:
            winner, = conn.execute("select objects_json from events join route_incident_admissions "
                                   "on events.id=route_incident_admissions.event_id")
            assert {"car", "person"} <= {item.get("label") for item in json.loads(winner[0])}
        assert conn.execute("select count(*) from route_occurrence_results").fetchone()[0] == len(calls)
    assert all("sampled_window" not in job["refined_outcome"] for job in camera.jobs().values())


def test_recording_outage_shares_waits_without_claiming_coverage(tmp_path, monkeypatch):
    camera = _WatchedCamera(tmp_path, _nothing_seen_live(), age=45)
    _route_burst(camera)
    for _ in range(20):
        camera.decide("adaptive/visual_backup")
    detector = _burst_detector(camera, outage_root=tmp_path / "recordings")
    _fast_retries(camera, monkeypatch)
    camera.incidents.decision_processor = MotionDecisionHandler(
        "downstairs", camera.store, detector.detect, lambda *_: "", json.dumps,
    )
    _run_worker(camera)
    assert detector._detect.call_count == 2
    detector._detect_objects.assert_not_called()
    assert camera.store.motion_audits(outcome="not_run")[1] == 20
    assert not camera.store.pending_detection_job_ids("downstairs")
    assert all(job["refined_outcome"]["object_detected"] is None and
               "sampled_window" not in job["refined_outcome"] for job in camera.jobs().values())


@pytest.mark.parametrize("prefix", [None, "empty", "ignored"])
def test_late_route_recording_survives_a_second_miss(tmp_path, monkeypatch, prefix):
    from tests.test_recorded_object_detection import detected

    camera = _WatchedCamera(tmp_path, _nothing_seen_live(), age=45)
    camera.route_motion(0)
    camera.decide("adaptive/visual_backup")
    detector = _burst_detector(camera)
    epoch = camera.opened_at.timestamp()
    _fast_retries(camera, monkeypatch)

    # Publication follows the second empty lookup. The durable queue must
    # release the worker while it waits, without using up another attempt.
    published = False
    early = [dict(path="early.mp4", start_epoch=epoch - 1, end_epoch=epoch + 1.6)] if prefix else []
    late = dict(path="late.mp4", start_epoch=epoch + 1.6 if prefix else epoch - 1, end_epoch=epoch + 20)
    detector.recorder.recording_rows_between = lambda *a, **kw: early + ([late] if published else [])
    detector.recorder.recording_plan_missing = lambda _, slots: not published and min(slots) >= late["start_epoch"]

    def infer(frame, **kw):
        tick = int(frame[0, 0, 0])
        # Offsets on the early segment are multiples of five ticks.
        if not published or (prefix and tick % 5 == 0):
            if prefix == "ignored":
                return [dict(detected("car", .94, (20, 50, 75, 85)),
                             incident_eligible=False, zone_admission_reason="ignored_zone")]
            return []
        return [detected("person", .96, (5 + tick, 5, 55 + tick, 70))]

    detector._detect_objects.side_effect = infer
    original = camera.store.reschedule_detection_job

    def release(*args, **kwargs):
        nonlocal published
        if kwargs["available_at"] > time.time():
            published = True
        return original(*args, **kwargs)

    monkeypatch.setattr(camera.store, "reschedule_detection_job", release)
    camera.incidents.decision_processor = MotionDecisionHandler(
        "downstairs", camera.store, detector.detect, lambda *_: "", json.dumps,
        establishment_zone_policy=_full_frame_policy,
    )
    _run_worker(camera)
    assert camera.store.route_target_admitted("foyer", 222271, "downstairs")
    assert published and detector._detect.call_count == 2
    assert not camera.store.pending_detection_job_ids("downstairs")


def test_route_recording_wait_keeps_its_start_across_shutdown(tmp_path):
    camera = _WatchedCamera(tmp_path, _nothing_seen_live())
    camera.route_motion(0)
    camera.decide("adaptive/visual_backup")
    store = camera.store
    first = store.claim_detection_job("downstairs", lease_owner="original")
    assert store.retry_detection_job(
        first["id"], SamplingFailure.NOT_READY, retry_delay_seconds=0, lease_owner="original",
    )
    retry = store.claim_detection_job("downstairs", lease_owner="original")
    assert store.defer_detection_job(retry["id"], lease_owner="original")
    restarted = EventStore(tmp_path).claim_detection_job("downstairs", lease_owner="replacement")
    since = retry["payload"]["qualification"]["route_gap_since"]
    assert since == pytest.approx(retry["released_at"], abs=1e-5, rel=0)
    assert restarted["payload"]["qualification"]["route_gap_since"] == since


def test_alternating_route_watches_share_discovery_within_each_watch(tmp_path):
    camera = _WatchedCamera(tmp_path, _nothing_seen_live(), age=45)
    detector = _burst_detector(camera, outage_root=tmp_path / "recordings")
    at = camera.opened_at
    for watch in ("route:a", "route:b") * 3:
        result = detector.detect(at, {
            "route_requested_window": [at.timestamp()] * 2, "detection_intent_id": watch,
            "route_refinement_attempt": 1,
        })
        assert result.recording_gap and result.frame is None
    assert detector._detect.call_count == 2


def test_fresh_outage_releases_worker_until_each_tail_is_due(tmp_path, monkeypatch):
    camera = _WatchedCamera(tmp_path, _nothing_seen_live())
    detector = _burst_detector(camera, outage_root=tmp_path / "recordings")
    epoch = camera.opened_at.timestamp()
    now = epoch + 2
    monkeypatch.setattr("survng.app.motion_pipeline.object_detection.time.time", lambda: now)
    qualification = {
        "route_requested_window": [epoch, epoch], "detection_intent_id": ROUTE_ID,
        "route_refinement_attempt": 1, "refinement_split_allowed": True,
    }
    for i in range(20):
        at = camera.at(i / 2)
        now = at.timestamp() + 2
        result = detector.detect(at, {**qualification, "route_requested_window": [now - 2, now - 2]})
        assert result.resume_stage == 0 and result.resume_at >= at.timestamp() + 8.5
        assert result.sampling_failure is None and not result.sampled_offsets
    assert detector._detect.call_count == 1
    now = epoch + 30
    assert detector.detect(camera.opened_at, qualification).recording_gap
    assert detector._detect.call_count == 1


def test_route_gap_after_verified_empty_prefix():
    from tests.test_recorded_object_detection import RecordedBatchPolicyTest

    at = RecordedBatchPolicyTest.event
    detector = RecordedBatchPolicyTest().backend(
        stages=[[-.5, 0, .5], [1, 1.5]],
        rows=[dict(path="first.mp4", start_epoch=999., end_epoch=1000.6)],
        event_refinement_retry_seconds=.1, event_refinement_retry_interval_seconds=.001,
    )
    detector._detect_objects.side_effect = lambda *a, **kw: []
    detector.recorder.recording_plan_missing = lambda _, epochs: min(epochs) > 1000.6
    qualification = {
        "features": {"route_detection_watch": {"source_camera_id": "foyer", "source_event_id": 222271}},
        "route_requested_window": [1000., 1000.], "detection_intent_id": ROUTE_ID,
        "route_refinement_attempt": 1, "refinement_split_allowed": True,
    }
    with patch.object(detector, "_predicted_index_epoch", return_value=time.time() + 20):
        first = detector.detect(at, qualification)
    assert first.resume_stage == 1 and first.sampled_look
    qualification.update(refinement_resume_stage=1, sampled_look=first.sampled_look, route_refinement_attempt=2)
    outcome = MotionDecisionHandler("gate", Mock(), detector.detect, Mock(), json.dumps).refine(
        "adaptive/visual_backup", "", at, qualification, existing_event_id=None, require_eligible_object=True,
    )
    assert outcome.rejection_reason == SamplingFailure.NOT_READY and not outcome.retry_recording
    assert outcome.object_detected is None and outcome.sampled_window is None


def test_route_backlog_yields_to_other_motion_and_keeps_every_handoff(tmp_path):
    camera = _WatchedCamera(tmp_path, _nothing_seen_live(), age=45)
    _route_burst(camera)
    camera.notice(10, "manual/test")
    live = Mock(side_effect=lambda *_: RecordedDetectionResult(
        np.zeros((20, 20, 3), np.uint8), [], "", {}, refinement_pending=True,
    ))
    camera.incidents.decision_processor = MotionDecisionHandler(
        "downstairs", camera.store, Mock(), lambda *_: "", json.dumps,
        initial_detection_provider=live, establishment_zone_policy=_full_frame_policy,
    )
    camera.decide("adaptive/visual_backup")
    camera.decide("manual/test")
    for _ in range(19):
        camera.decide("adaptive/visual_backup")
    assert [c.args[0] for c in live.call_args_list] == [
        camera.at(i) for i in (0, 10, *range(1, 10), 9.5)
    ]
    jobs = [j for j in camera.jobs().values() if j["qualification"].get("route_occurrence_id")]
    assert len({j["qualification"]["route_occurrence_id"] for j in jobs}) == 20
    assert [j["event_at"] for j in jobs] == [camera.at(i / 2).isoformat() for i in range(20)]
    assert camera.store.motion_trigger_status("downstairs") == {}
    assert camera.store.motion_audits(outcome="not_run")[1] == 20


def test_steady_track_tolerates_jitter_but_does_not_follow_a_moving_box(tmp_path):
    camera = _WatchedCamera(tmp_path, _nothing_seen_live())
    live = Mock(return_value=RecordedDetectionResult(np.zeros((20, 20, 3), np.uint8), [], "", {},
                                                      refinement_pending=True))
    camera.incidents.decision_processor = MotionDecisionHandler(
        "downstairs", camera.store, Mock(), lambda *_: "", json.dumps, initial_detection_provider=live,
    )
    history = []
    for i in range(5):
        shift = .002 * i
        history.append([.1 + shift, .1, .3 + shift, .3])
        camera.route_motion(i / 5, motion_regions=list(history), motion_region_track_id=1, track_count=1)
    for _ in range(5):
        camera.decide("adaptive/visual_backup")
    # A drift of .006 from the last real check must trigger a new one.
    assert [c.args[0] for c in live.call_args_list] == [camera.at(i) for i in (0, .6, .8)]
    assert len(camera.jobs()) == 5


@pytest.mark.parametrize("change", ["missing", "invalid", "moved", "more_tracks", "new_track"])
def test_backlog_never_defers_unmatched_live_motion(tmp_path, change):
    camera = _WatchedCamera(tmp_path, _nothing_seen_live())
    live = Mock(return_value=RecordedDetectionResult(np.zeros((20, 20, 3), np.uint8), [], "", {},
                                                      refinement_pending=True))
    camera.incidents.decision_processor = MotionDecisionHandler(
        "downstairs", camera.store, Mock(), lambda *_: "", json.dumps, initial_detection_provider=live,
    )
    features = {"motion_region_track_id": 1, "track_count": 1}
    if change == "missing":
        features["motion_regions"] = []
    elif change == "invalid":
        features["motion_regions"] = [[0, 0, 0, 0]]
    camera.route_motion(1, **features)
    if change == "moved":
        features["motion_regions"] = [[.1, .1, .2, .2]]
    elif change == "more_tracks":
        features["track_count"] = 2
    elif change == "new_track":
        features["motion_region_track_id"] = 2
    camera.route_motion(1.5, **features)
    camera.route_motion(2, **features)
    for _ in range(3):
        camera.decide("adaptive/visual_backup")
    assert [c.args[0] for c in live.call_args_list] == [camera.at(i) for i in (1, 1.5, 2)]


def test_failure_and_reclaimed_route_claims_yield_to_a_notice(tmp_path):
    camera = _WatchedCamera(tmp_path, _nothing_seen_live())
    for sec in (1, 1.5, 2):
        camera.route_motion(sec)
    camera.notice(2.5, "manual/test")
    with camera.store._connect_jobs() as conn:
        conn.execute("update motion_trigger_jobs set attempts=1 where json_extract(payload_json, "
                     "'$.detection_intent_id')=?", (ROUTE_ID,))
    camera.decision.handle.side_effect = RuntimeError("inference failed")
    with pytest.raises(RuntimeError, match="inference failed"):
        camera.decide("adaptive/visual_backup")
    failed = camera.events.take_failed_active()
    assert camera.orchestrator.retry_batch(failed, threading.Event()) == RetryDisposition.SCHEDULED
    camera.decision.handle.side_effect = None
    camera.decide("manual/test")
    assert camera.store.motion_trigger_status("downstairs") == {"queued": 3}


@pytest.mark.parametrize("source", ["indexed", "open", "bridge", "uncertain"])
def test_gap_hint_cannot_hide_new_footage(tmp_path, source):
    from tests.test_recorder import RecorderTest

    camera = _WatchedCamera(tmp_path, _nothing_seen_live())
    detector = _burst_detector(camera, outage_root=tmp_path / "recordings")
    recorder = detector.recorder
    at = camera.at(-60)
    epoch = at.timestamp()
    qualification = {
        "route_requested_window": [epoch, epoch], "detection_intent_id": ROUTE_ID,
        "route_refinement_attempt": 1,
    }
    # The preceding segment is inside the prefetch margin but covers no
    # requested sample. It must not turn a real outage into a full wait.
    before = tmp_path / "before.mp4"
    before.write_bytes(b"before")
    recorder._store_recording_rows("gate", "main", [RecorderTest._row(before, epoch - 11)])
    first = detector.detect(at, qualification)
    assert first.recording_gap and first.frame is None
    after = tmp_path / "after.mp4"
    after.write_bytes(b"after")
    row = RecorderTest._row(after, epoch - 1)
    if source == "indexed":
        recorder._store_recording_rows("gate", "main", [row])
    elif source == "open":
        recorder.reads_open_segments = Mock(return_value=True)
        recorder.open_recording = Mock(return_value={**row, "open": True})
    elif source == "bridge":
        recorder._store_recording_rows("gate", "main", [RecorderTest._row(after, epoch + 10)])
        recorder.recording_for_index_hole = Mock(return_value=row)
    else:
        recorder.recording_plan_missing = Mock(side_effect=OSError("index not available"))
        recorder.recording_at = Mock(return_value=row)
    if source != "indexed":
        # Synthetic open/bridged frames have no real publisher.
        recorder.recording_clocks_current = Mock(return_value=True)
    later = detector.detect(at, qualification)
    assert later.frame is not None and any(item.get("label") == "person" for item in later.objects)
    assert detector._detect.call_count == 2


@pytest.mark.parametrize("vanished", [False, True])
def test_partial_gap_checks_later_recording_once_and_stays_unknown(tmp_path, monkeypatch, vanished):
    camera = _WatchedCamera(tmp_path, _nothing_seen_live(), age=45)
    camera.route_motion(1)
    camera.decide("adaptive/visual_backup")
    detector = _burst_detector(camera)
    epoch = camera.at(1).timestamp()
    detector.recorder.recording_rows_between = lambda *a, **kw: [
        dict(path="first.mp4", start_epoch=epoch - 1, end_epoch=epoch + 1.6),
        dict(path="last.mp4", start_epoch=epoch + 7, end_epoch=epoch + 10),
    ]
    detector._detect_objects.side_effect = lambda *a, **kw: []
    _fast_retries(camera, monkeypatch)

    def recorded(at, qualification):
        if vanished and qualification.get("evidence_sampling"):
            from survng.app.recorder import Recorder
            detector.recorder = Recorder("ffmpeg", tmp_path / "empty", segment_seconds=10)
        return detector.detect(at, qualification)

    camera.incidents.decision_processor = MotionDecisionHandler(
        "downstairs", camera.store, recorded, lambda *_: "", json.dumps,
    )
    _run_worker(camera)
    assert detector._detect.call_count == 2
    assert {call.args[0].name for call in detector._read_recorded_frames.call_args_list} == {"first.mp4", "last.mp4"}
    assert camera.store.motion_audits(outcome="not_run")[1] == 1
    job, = camera.jobs().values()
    assert job["refined_outcome"]["rejection_reason"] == (
        SamplingFailure.NOT_READY if vanished else SamplingFailure.INCOMPLETE
    )
    assert "sampled_window" not in job["refined_outcome"]


def test_route_job_completion_never_rewrites_sibling_payloads(tmp_path: Path) -> None:
    camera = _WatchedCamera(tmp_path, _nothing_seen_live())
    for sec in (1, 8, 15, 22, 29):
        camera.route_motion(sec)
        camera.decide("adaptive/visual_backup")
    with camera.store._connect_jobs() as conn:
        conn.execute("create trigger unchanged after update of payload_json on detection_jobs "
                     "begin select raise(abort,'rewrote evidence payload'); end")
    for _ in range(5):
        job = camera.store.claim_detection_job("downstairs", lease_owner="test")
        assert camera.store.complete_detection_job(job["id"], None, lease_owner="test")


def test_exhausted_decode_stays_unknown_and_does_not_cover_a_later_request(tmp_path, monkeypatch) -> None:
    camera = _WatchedCamera(tmp_path, _nothing_seen_live())
    camera.route_motion(1)
    camera.decide("adaptive/visual_backup")
    recording = Mock(return_value=RecordedDetectionResult(
        None, [{"status": "no_recorded_frame"}], "", {}, sampling_failure=SamplingFailure.TIMEOUT,
    ))
    camera.incidents.decision_processor = MotionDecisionHandler(
        "downstairs", camera.store, recording, Mock(), json.dumps,
    )
    monkeypatch.setattr("survng.app.motion_incidents.REFINEMENT_MAXIMUM_ATTEMPTS", 2)
    _run_worker(camera)
    assert recording.call_count == 2
    with camera.store._connect() as conn:
        row, = conn.execute("select reason,object_detected from motion_audits")
        assert tuple(row) == ("recording_decode_timeout", None)
    with camera.store._connect_jobs() as conn:
        row, = conn.execute("select requested_to,sampled_to from detection_jobs")
        assert tuple(row) == (camera.at(1).timestamp(), None)
    camera.incidents.decision_processor = camera.decision
    camera.route_motion(2)
    camera.decide("adaptive/visual_backup")
    assert len(camera.jobs()) == 2


@pytest.mark.parametrize("route", [True, False])
@pytest.mark.parametrize("terminal", ["claim", "expiry", "cancel", "exception"])
def test_recorded_probe_pending_and_terminal_failures_never_count_as_clear(tmp_path, route, terminal):
    camera = _WatchedCamera(tmp_path, _nothing_seen_live())
    frame = np.zeros((20, 20, 3), np.uint8)
    recording = Mock(side_effect=TimeoutError("private provider details"))
    camera.incidents.decision_processor = MotionDecisionHandler(
        "downstairs", camera.store, recording, lambda *_: "", json.dumps,
        initial_detection_provider=lambda *_: RecordedDetectionResult(frame, [], "", {}, refinement_pending=True),
    )
    if route:
        camera.route_motion(1)
    else:
        camera.motion(1, "adaptive/visual_backup", "episode:probe")
    camera.decide("adaptive/visual_backup")
    rows, count = camera.store.motion_audits(outcome="not_run")
    assert count == 1
    assert json.loads(rows[0]["features_json"])["refinement_pending"] is True
    if terminal == "exception":
        with camera.store._connect_jobs() as conn:
            conn.execute("update detection_jobs set attempts=4")
        _run_worker(camera)
        expected = "refinement_failed"
    elif terminal == "cancel":
        assert camera.incidents.discard_queued_work() == 1
        expected = "camera_disabled"
    else:
        with camera.store._connect_jobs() as conn:
            conn.execute("update detection_jobs set created_at=?", (camera.at(-45).isoformat(),))
        if terminal == "claim":
            assert camera.store.claim_detection_job("downstairs") is None
        else:
            assert camera.store.expire_stale_detection_jobs("downstairs", maximum_age_seconds=20) == 1
        expected = "stale_refinement"
    assert recording.call_count == int(terminal == "exception")
    assert camera.store.detection_job_status("downstairs")["failed"] == 1
    assert camera.store.motion_audits(outcome="clear")[1] == 0
    reopened = EventStore(tmp_path)
    (audit,), count = reopened.motion_audits(outcome="not_run")
    assert count == 1 and audit["id"] == rows[0]["id"]
    assert audit["reason"] == expected
    features = json.loads(audit["features_json"])
    assert features["late_object_refinement"] is True and not features["refinement_pending"]
    assert features["live_object_detected"] is False
    assert features["refinement_attempt"] == (5 if terminal == "exception" else 0)


@pytest.mark.parametrize("after_commit", [True, False])
def test_failed_audit_survives_crash_and_pruning_without_a_worker(tmp_path, monkeypatch, after_commit):
    from survng.app.evidence_projection import EvidenceProjection

    camera = _WatchedCamera(tmp_path, _nothing_seen_live())
    camera.route_motion(1)
    camera.decide("adaptive/visual_backup")
    store = camera.store
    with store._connect() as conn:
        # The recorded job may have been handed off before the initial audit.
        conn.execute("delete from motion_audits")
    add_audit = store.add_motion_audit

    def interrupted(**fields):
        if after_commit:
            add_audit(**fields)
        raise RuntimeError("interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(store, "add_motion_audit", interrupted)
        assert store.cancel_queued_detection_jobs("downstairs") == 1
    with store._connect_jobs() as conn:
        assert conn.execute("select audit_ack_attempt from detection_jobs").fetchone()[0] is None
        conn.execute("update detection_jobs set updated_at=?", (camera.at(-300).isoformat(),))
    assert store.prune_detection_jobs(retention_seconds=60, force=True) == 0
    if after_commit:
        store = EventStore(tmp_path)
    else:
        EvidenceProjection(store, lambda: None, Mock(), Mock()).run_once()
    (audit,), count = store.motion_audits(outcome="not_run")
    assert count == 1 and audit["reason"] == "detection_disabled"
    assert store.reconcile_motion_audits() == 0
    assert store.prune_detection_jobs(retention_seconds=60, force=True) == 1


def test_malformed_contexts_cannot_starve_later_terminal_audits(tmp_path):
    camera = _WatchedCamera(tmp_path, _nothing_seen_live())
    camera.route_motion(1)
    camera.decide("adaptive/visual_backup")
    store = camera.store
    with store._connect_jobs() as conn:
        conn.execute("update detection_jobs set state='failed', attempts=1")
        conn.executemany(
            "insert into detection_jobs(id,camera_id,dedupe_key,payload_json,state,attempts,created_at,updated_at,available_at) "
            "select ?,camera_id,?,json_set(payload_json,?,?),state,attempts,created_at,'2000-01-01',0 "
            "from detection_jobs where id not like 'invalid%'",
            [("invalid-a", "invalid-a", "$.completion_context.result.score", "invalid"),
             ("invalid-b", "invalid-b", "$.completion_context.decision_id", "x" * 129)],
        )
    assert store.reconcile_motion_audits(limit=2) == 0
    assert store.reconcile_motion_audits(limit=2) == 1
    (audit,), _ = store.motion_audits(outcome="not_run")
    assert audit["reason"] == "refinement_failed"
    with store._connect_jobs() as conn:
        assert conn.execute("select count(*) from detection_jobs where audit_ack_attempt is null").fetchone()[0] == 2


@pytest.mark.parametrize("stationary", [False, True])
def test_partial_car_refinement_keeps_live_person_and_retains_observations(tmp_path, stationary):
    store = EventStore(tmp_path)
    at = datetime.now(timezone.utc)
    person = _route_person(at, in_zone=True).objects[0]
    event = store.add_event(
        "downstairs", "motion", snapshot_path="snapshots/live.webp",
        objects_json=json.dumps([person, {"status": "face_evidence_pending"}]), created_at=at.isoformat(),
    )
    recorded = _route_person(at + timedelta(seconds=1), in_zone=True)
    for car in [recorded.objects[0], *recorded.objects[1]["observations"]]:
        car.update(label="car", incident_eligible=False)
        if stationary:
            car.update(activity_role="scene_context", activity_admission_reason="stationary_scene_context")
        else:
            car.update(zone_admission_reason="ignored_zone", incident_ineligible_reasons=["ignored_zone"])
    handler = MotionDecisionHandler(
        "downstairs", store, lambda *_: replace(
            recorded, sampling_failure=SamplingFailure.INCOMPLETE, confirmed_early=True, sampled_window=None,
        ),
        lambda *_: "snapshots/car.webp", json.dumps,
    )
    result = handler.refine("motion", "", at, {}, existing_event_id=event["id"], require_eligible_object=True)
    saved = store.get(event["id"])
    assert saved["snapshot_path"] == "snapshots/live.webp"
    assert [o["label"] for o in json.loads(saved["objects_json"])
            if o.get("label") and o.get("snapshot_visible") is not False] == ["person"]
    assert result.sampled_window is None and not result.detected_objects
    if stationary:
        assert result.object_detected is True and not result.snapshot_path
    else:
        assert result.object_detected is None and result.rejection_reason == SamplingFailure.INCOMPLETE
    with store._connect() as conn:
        assert conn.execute(
            "select count(*) from acquired_observations where json_extract(payload_json,'$.label')='car'"
        ).fetchone()[0] == 4


def test_delayed_terminal_audit_does_not_restore_a_retired_live_snapshot(tmp_path):
    camera = _WatchedCamera(tmp_path, _nothing_seen_live())
    camera.decision.handle.return_value = MotionDecisionOutcome(
        None, "snapshots/live.webp", True, refinement_pending=True,
    )
    camera.route_motion(1)
    camera.decide("adaptive/visual_backup")
    with camera.store._connect() as conn:
        camera.store._clear_snapshot_references(conn, ["snapshots/live.webp"])
    assert camera.store.cancel_queued_detection_jobs("downstairs") == 1
    (audit,), _ = camera.store.motion_audits(outcome="object")
    assert audit["snapshot_path"] == ""
    assert audit["reason"] == "detection_disabled"


@pytest.mark.parametrize("detected", [True, False])
def test_expired_completion_recovers_checkpoint_instead_of_failure(tmp_path, detected):
    camera = _WatchedCamera(tmp_path, _nothing_seen_live())
    camera.route_motion(1)
    camera.decide("adaptive/visual_backup")
    store = camera.store
    job = store.claim_detection_job("downstairs", lease_owner="worker")
    assert store.cancel_queued_detection_jobs("downstairs") == 0
    assert store.retry_detection_job(job["id"], "failure", lease_owner="other") is None
    payload = job["payload"]
    payload["completion_context"]["refinement_attempt"] = 1
    payload["refined_outcome"] = {"object_detected": detected, "rejection_reason": "tested"}
    assert store.checkpoint_detection_job(job["id"], payload, lease_owner="worker")
    assert store.defer_detection_job(job["id"], lease_owner="worker")
    assert store.cancel_queued_detection_jobs("downstairs") == 0
    with store._connect_jobs() as conn:
        conn.execute("update detection_jobs set attempts=7,created_at=?", (camera.at(-90000).isoformat(),))
    assert store.expire_stale_detection_jobs("downstairs", maximum_age_seconds=20) == 1
    (audit,), count = store.motion_audits(outcome="object" if detected else "clear")
    assert count == 1 and audit["reason"] == "tested"
    assert json.loads(audit["features_json"])["refinement_attempt"] == 1


@pytest.mark.parametrize("expiry", [True, False])
@pytest.mark.parametrize("reason", ["no_eligible_object", "route_interval_already_sampled"])
def test_unverifiable_checkpoint_cannot_publish_a_clear_audit(tmp_path, expiry, reason):
    camera = _WatchedCamera(tmp_path, _nothing_seen_live())
    camera.route_motion(1)
    camera.decide("adaptive/visual_backup")
    store = camera.store
    job = store.claim_detection_job("downstairs", lease_owner="worker")
    payload = job["payload"]
    payload["refined_outcome"] = {
        "object_detected": False, "rejection_reason": reason, "sampled_look": {"fixture": "verified"},
        "snapshot_path": "untrusted.webp",
    }
    assert store.checkpoint_detection_job(job["id"], payload, lease_owner="worker")
    assert store.defer_detection_job(job["id"], lease_owner="worker")
    camera.incidents.sampled_look_current = lambda *args: False
    if expiry:
        with store._connect_jobs() as conn:
            conn.execute("update detection_jobs set attempts=7,created_at=?", (camera.at(-90000).isoformat(),))
        assert store.expire_stale_detection_jobs("downstairs", maximum_age_seconds=20) == 1
    else:
        _run_worker(camera)
        camera.decision.refine.assert_not_called()
        with store._connect_jobs() as conn:
            saved = json.loads(conn.execute("select payload_json from detection_jobs").fetchone()[0])
        assert saved["refined_outcome"]["object_detected"] is None
    (audit,), count = store.motion_audits(outcome="not_run")
    assert count == 1 and audit["reason"] == SamplingFailure.INCOMPLETE
    assert not audit["snapshot_path"]


@pytest.mark.parametrize("incomplete", [True, False])
def test_delayed_negative_does_not_erase_live_positive(tmp_path, incomplete):
    camera = _WatchedCamera(tmp_path, _nothing_seen_live())
    event = camera.store.add_event("downstairs", "motion")
    camera.decision.handle.return_value = MotionDecisionOutcome(
        event["id"], "live.webp", True, refinement_pending=True,
    )
    camera.motion(1, "adaptive/visual_backup", "episode:probe")
    camera.decide("adaptive/visual_backup")
    camera.incidents.decision_processor = MotionDecisionHandler(
        "downstairs", camera.store,
        lambda *_: RecordedDetectionResult(np.zeros((20, 20, 3), np.uint8), [], "", {},
                                          sampling_failure=SamplingFailure.DECODE if incomplete else None),
        lambda *_: "recorded.webp", json.dumps,
    )
    with camera.store._connect_jobs() as conn:
        conn.execute("update detection_jobs set attempts=4")
    _run_worker(camera)
    (audit,), count = camera.store.motion_audits(outcome="object")
    assert count == 1 and audit["event_id"] == event["id"]
    assert audit["snapshot_path"] == "live.webp"
    features = json.loads(audit["features_json"])
    assert features["live_object_detected"] is True
    assert features["recorded_object_detected"] is (None if incomplete else False)


@pytest.mark.parametrize("failure", [SamplingFailure.DECODE, SamplingFailure.INCOMPLETE,
                                     SamplingFailure.FILE_MISSING, SamplingFailure.BUDGET])
def test_displayable_frame_cannot_clear_an_incomplete_ordinary_probe(tmp_path, failure):
    camera = _WatchedCamera(tmp_path, _nothing_seen_live())
    camera.motion(1, "adaptive/visual_backup", "episode:probe")
    camera.decide("adaptive/visual_backup")
    camera.incidents.decision_processor = MotionDecisionHandler(
        "downstairs", camera.store,
        lambda *_: RecordedDetectionResult(np.zeros((20, 20, 3), np.uint8), [], "", {},
                                          sampling_failure=failure, frame_source="recorded_main"),
        lambda *_: "", json.dumps,
    )
    with camera.store._connect_jobs() as conn:
        conn.execute("update detection_jobs set attempts=4")
    _run_worker(camera)
    (audit,), count = camera.store.motion_audits(outcome="not_run")
    assert count == 1 and audit["reason"] == failure
    (job,) = camera.jobs().values()
    assert job["refined_outcome"]["object_detected"] is None
    assert job["refined_outcome"]["rejection_reason"] == failure


@pytest.mark.parametrize("supported", [True, False])
def test_incomplete_route_pass_keeps_supported_subject_and_never_proves_absence(tmp_path, supported):
    from tests.test_scene_zone_admission import policy, zone

    camera = _WatchedCamera(tmp_path, _nothing_seen_live())
    camera.route_motion(1)
    camera.decide("adaptive/visual_backup")
    recorded = replace(_route_person(camera.at(1), in_zone=supported),
                       sampling_failure=SamplingFailure.INCOMPLETE)
    camera.incidents.decision_processor = MotionDecisionHandler(
        "downstairs", camera.store, lambda *_: recorded, lambda *_: "", json.dumps,
        establishment_zone_policy=lambda: policy(zone("Yard", "incident", .4, .9)),
    )
    with camera.store._connect_jobs() as conn:
        conn.execute("update detection_jobs set attempts=4")
    _run_worker(camera)
    assert camera.store.route_target_admitted("foyer", 222271, "downstairs") == supported
    assert camera.store.motion_audits(outcome="object" if supported else "not_run")[1] == 1
    check, = camera.jobs().values()
    assert "sampled_window" not in check["refined_outcome"]


@pytest.mark.parametrize("missing", ["suppressed", "unverified_time", "no_timestamp", "partial", "failed_sample"])
def test_a_displayed_empty_sample_alone_cannot_cover_a_sibling(tmp_path, missing):
    camera = _WatchedCamera(tmp_path, _nothing_seen_live())
    for sec in (1, 2):
        camera.route_motion(sec)
        camera.decide("adaptive/visual_backup")

    class EmptyDisplay:
        frame_source = "recorded_main"
        frame_timestamp_exact = missing != "unverified_time"
        frame_captured_at_epoch = camera.at(1).timestamp() if missing != "no_timestamp" else None
        sampled_window = _covers(camera.at(1), {})
        had_raw_observations = missing == "suppressed"

        def __iter__(self):
            yield np.zeros((20, 20, 3), np.uint8)
            yield [{"status": "scene_observations", "observations": [],
                    "samples": [{"status": "failed"}] if missing == "failed_sample" else [],
                    "coverage": {"state": "incomplete" if missing == "partial" else "sampled"}}]
            yield ""

    recorded = Mock(return_value=EmptyDisplay())
    camera.incidents.decision_processor = MotionDecisionHandler(
        "downstairs", camera.store, recorded, lambda *_: "", json.dumps,
    )
    with camera.store._connect_jobs() as conn:
        conn.execute("update detection_jobs set attempts=4")
    _run_worker(camera)
    assert recorded.call_count == 2
    if missing in {"partial", "failed_sample"}:
        assert camera.store.motion_audits(outcome="not_run")[1] == 2
    with camera.store._connect_jobs() as conn:
        assert not conn.execute("select 1 from detection_jobs where sampled_from is not null").fetchall()


@pytest.mark.parametrize("replay", ["stale", "success", "failure", "expired_watch", "deferred"])
def test_exact_redelivery_after_exhaustion_requeues_only_one_fresh_recorded_check(tmp_path, replay):
    camera = _WatchedCamera(tmp_path, _nothing_seen_live())
    camera.route_motion(1)
    camera.decide("adaptive/visual_backup")
    camera.decision.refine.side_effect = TimeoutError("unavailable")
    with camera.store._connect_jobs() as conn:
        conn.execute("update detection_jobs set attempts=4")
    _run_worker(camera)
    assert camera.store.detection_job_status("downstairs")["failed"] == 1
    fresh = replay in {"success", "failure", "deferred"}
    if replay == "stale":
        with camera.store._connect_jobs() as conn:
            conn.execute("update detection_jobs set created_at=?,released_at=?",
                         (camera.at(-40).isoformat(), camera.at(-30).timestamp()))
    elif replay == "expired_watch":
        with camera.store._connect_jobs() as conn:
            conn.execute("update detection_jobs set payload_json=json_set(payload_json,"
                         "'$.qualification.features.route_detection_watch.expires_at',0)")
    for _ in range(2):
        camera.route_motion(1)
    with pytest.raises(queue.Empty):
        camera.events.next_trigger(.01)
    assert len(camera.store.pending_detection_job_ids("downstairs")) == int(fresh)
    if replay == "deferred":
        # Releasing a lease keeps normal siblings fresh. It must not
        # extend a failed occurrence's remaining redelivery window.
        start = time.time()
        job = camera.store.claim_detection_job("downstairs", lease_owner="restart")
        with patch("survng.app.event_store.jobs.time.time", return_value=start + 10):
            assert camera.store.defer_detection_job(job["id"], lease_owner="restart")
        with patch("survng.app.event_store.jobs.time.time", return_value=start + 22):
            assert camera.store.claim_detection_job("downstairs", lease_owner="later") is None
        assert camera.store.detection_job_status("downstairs")["failed"] == 1
        return
    if fresh:
        if replay == "success":
            camera.decision.refine.side_effect = None
            camera.decision.refine.return_value = MotionDecisionOutcome(
                None, "", False, rejection_reason="no_eligible_object",
            )
        _run_worker(camera)
        (audit,), _ = camera.store.motion_audits(outcome="clear" if replay == "success" else "not_run")
        assert json.loads(audit["features_json"])["refinement_attempt"] == 6
        camera.route_motion(1)
        assert not camera.store.pending_detection_job_ids("downstairs")
    assert len(camera.jobs()) == camera.decision.handle.call_count == 1
    assert camera.decision.refine.call_count == (2 if fresh else 1)


def test_completed_checks_share_only_the_interval_observed(tmp_path: Path) -> None:
    camera = _WatchedCamera(tmp_path, _nothing_seen_live())
    camera.route_motion(1)
    camera.decide("adaptive/visual_backup")
    camera.decision.refine.return_value = MotionDecisionOutcome(
        None, "", False, rejection_reason="no_eligible_object",
        sampled_window=(camera.at(0).timestamp(), camera.at(3).timestamp()),
        sampled_look={"fixture": "verified"},
    )
    for sec in (2, 5):
        camera.route_motion(sec)
        camera.decide("adaptive/visual_backup")
    _run_worker(camera)
    assert [call.args[2] for call in camera.decision.refine.call_args_list] == [camera.at(sec) for sec in (1, 5)]


@pytest.mark.parametrize("change", ["track_count", "motion_regions", "alignment"])
def test_route_rechecks_parked_vehicle_when_correlation_changes(tmp_path, change):
    from tests.test_motion_decision_handler import EligibleObjectRequirementTest, _LENS_MOTION
    from tests.test_scene_zone_admission import policy

    camera = _WatchedCamera(tmp_path, _nothing_seen_live())
    for seconds in (1, 2):
        camera.route_motion(
            seconds, motion_region_track_id=1,
            motion_regions=[[0.1, 0.6, 0.3, 0.8]] if change == "motion_regions" and seconds == 2 else _LENS_MOTION,
            track_count=seconds if change == "track_count" else 1,
        )
        camera.decide("adaptive/visual_backup")
    seen = []

    def recorded(at, qualification):
        seen.append(at)
        if change == "alignment" and at == camera.at(2):
            handler.spatial_alignment = {"reliable": True, "offset_y": 0.5}
        car = EligibleObjectRequirementTest()._stationary_vehicle()
        observation = dict(car, incident_eligible=True, frame_source="recorded_main",
                           frame_timestamp_exact=True, captured_at_epoch=at.timestamp())
        del observation["activity_admission_reason"]
        return RecordedDetectionResult(
            np.zeros((100, 100, 3), np.uint8),
            [car, {"status": "scene_observations", "observations": [observation]}], "", {},
            frame_captured_at_epoch=at.timestamp(), frame_source="recorded_main",
            frame_timestamp_exact=True, sampled_window=_covers(at, qualification),
        )

    handler = camera.incidents.decision_processor = MotionDecisionHandler(
        "downstairs", camera.store, recorded, lambda *_: "", json.dumps,
        establishment_zone_policy=lambda: policy(require=False),
    )
    _run_worker(camera)
    assert seen == [camera.at(1), camera.at(2)]
    first, second = camera.jobs().values()
    assert "sampled_window" not in first["refined_outcome"]
    assert second["refined_outcome"]["event_id"]
    assert camera.store.route_target_admitted("foyer", 222271, "downstairs")


@pytest.mark.parametrize("change", ["legacy", "withdrawn", "validator_absent", "same"])
def test_only_verified_empty_checks_cover_other_occurrences_across_restart(tmp_path, change):
    camera = _WatchedCamera(tmp_path, _nothing_seen_live())
    camera.route_motion(1)
    camera.decide("adaptive/visual_backup")
    looks = []

    def recorded(at, qualification):
        looks.append(at)
        return RecordedDetectionResult(
            np.zeros((20, 20, 3), np.uint8), [], "", {},
            frame_captured_at_epoch=at.timestamp(), frame_timestamp_exact=True,
            frame_source="recorded_main", sampled_window=_covers(at, qualification),
            sampled_look={"fixture": "verified"},
        )

    handler = camera.incidents.decision_processor = MotionDecisionHandler(
        "downstairs", camera.store, recorded, lambda *_: "", json.dumps,
    )
    _run_worker(camera)
    camera.incidents.decision_processor = camera.decision
    camera.route_motion(2)
    camera.decide("adaptive/visual_backup")
    with camera.store._connect_jobs() as conn:
        if change == "legacy":
            # A release predating the empty-only rule stored the same policy
            # on both rows. A queued job must not trust that old cache key.
            conn.execute("update detection_jobs set route_policy='[null, true, true]'")
    camera.store = camera.incidents.refinement_store = handler.events = EventStore(tmp_path)
    camera.incidents.decision_processor = handler
    if change == "withdrawn":
        camera.incidents.sampled_look_current = lambda *a: False
    elif change == "validator_absent":
        camera.incidents.sampled_look_current = None
    _run_worker(camera)
    assert looks == ([camera.at(1)] if change == "same" else [camera.at(1), camera.at(2)])
    assert len(camera.store.motion_audits(outcome="clear")[0]) == 2


@pytest.mark.parametrize("supported", [True, False])
@pytest.mark.parametrize("stage", ["live", "live_pending", "recorded", "terminal"])
def test_upgrade_recovers_the_exact_route_acquisition_before_checkpoint(tmp_path, monkeypatch, supported, stage):
    from survng.app.schema_migrations import MIGRATIONS
    from tests.test_scene_zone_admission import policy, zone

    with monkeypatch.context() as initial:
        initial.setitem(MIGRATIONS, "main", MIGRATIONS["main"][:8])
        initial.setitem(MIGRATIONS, "jobs", MIGRATIONS["jobs"][:2])
        camera = _WatchedCamera(tmp_path, _nothing_seen_live())
        camera.route_motion(1)
        if stage.startswith("live"):
            trigger = camera.events.next_trigger(.1)
            qualification = {
                "features": trigger.prequalified.features, "trigger_source": "visual_backup",
                "route_occurrence_id": trigger.delivery_identity(), "detection_intent_id": ROUTE_ID,
            }
            with camera.store._connect_jobs() as conn:
                conn.execute("update motion_trigger_jobs set lease_expires_at=0")
        else:
            camera.decide("adaptive/visual_backup")
            (job,) = camera.jobs().values()
            qualification = {**job["qualification"], "refinement_split_allowed": True}
            assert qualification["refinement_payload_compacted"] is True
            with camera.store._connect_jobs() as conn:
                conn.execute(
                    "update detection_jobs set state=?,attempts=1,lease_owner='lost',lease_expires_at=?,"
                    "payload_json=json_remove(payload_json,'$.completion_context.live_object_detected',"
                    "'$.completion_context.live_event_id','$.completion_context.live_snapshot_path')",
                    ("failed" if stage == "terminal" else "running", time.time() - 1),
                )
        # v8 saved the trigger's own stage and occurrence in the event,
        # with a target admission even when establishment rejected it.
        qualification.update(scene_evidence_present=True, establishment_zone_policy=policy(zone("Yard", "incident", .4, .9)))
        objects = _route_person(camera.at(1), in_zone=supported).objects
        objects.append({"status": "motion_qualification", "motion_qualification": qualification})
        if stage == "live_pending":
            objects.append({"status": "face_evidence_pending"})
        event = camera.store.add_event(
            "downstairs", "motion", objects_json=json.dumps(objects), created_at=camera.at(1).isoformat(),
            detection_intent_id=ROUTE_ID, snapshot_path="snapshots/legacy.webp",
        )
        with camera.store._connect() as conn:
            conn.execute("insert into route_incident_admissions values('foyer',222271,'downstairs',?,?)",
                         (event["id"], camera.at(1).isoformat()))
            assert conn.execute("select verdict from scene_activity_decisions").fetchone()[0] == (
                "supported" if supported else "unsupported"
            )

    forget_startup_recovery()
    EventStore(tmp_path)  # Complete the upgrade before reclaiming the lease.
    recovered = _WatchedCamera(tmp_path, _nothing_seen_live())
    lookup = recovered.store.route_occurrence_result
    occurrence = qualification["route_occurrence_id"]
    recorded = not stage.startswith("live")
    assert lookup("elsewhere", occurrence, recorded, watch_id=ROUTE_ID) is None
    assert lookup("downstairs", "another", recorded, watch_id=ROUTE_ID) is None
    assert lookup("downstairs", occurrence, not recorded, watch_id=ROUTE_ID) is None
    detector = Mock(side_effect=lambda at, _: _route_person(at, in_zone=True))
    publish = Mock()
    recovered.incidents.decision_processor = MotionDecisionHandler(
        "downstairs", recovered.store, detector, lambda *_: "", json.dumps, event_callback=publish,
        establishment_zone_policy=_full_frame_policy,
    )
    if not recorded:
        recovered.decide("adaptive/visual_backup")
        if stage == "live_pending":
            pending, = recovered.jobs().values()
            assert pending["existing_event_id"] == (event["id"] if supported else None)
    else:
        _run_worker(recovered)
    assert lookup("downstairs", occurrence, recorded)["acquisition_event_id"] == event["id"]
    detector.assert_not_called()
    publish.assert_not_called()
    assert recovered.store.route_target_admitted("foyer", 222271, "downstairs") is supported
    with recovered.store._connect() as conn:
        assert conn.execute("select count(*) from events").fetchone()[0] == 1
        audit, = conn.execute("select * from motion_audits")
    assert audit["decision_id"] == qualification["route_occurrence_id"]
    assert audit["event_id"] == (event["id"] if supported else None)
    assert audit["object_detected"] == 1 and audit["snapshot_path"] == "snapshots/legacy.webp"
    assert audit["reason"] == ("visual_backup_trigger" if supported else "scene_activity_unsupported")


@pytest.mark.parametrize("old_winner", [True, False])
def test_upgrade_recovers_only_fresh_checks_suppressed_by_an_unestablished_route(
    tmp_path, monkeypatch, old_winner,
):
    from survng.app.schema_migrations import MIGRATIONS
    from tests.test_scene_zone_admission import policy, zone

    with monkeypatch.context() as initial:
        initial.setitem(MIGRATIONS, "main", MIGRATIONS["main"][:8])
        initial.setitem(MIGRATIONS, "jobs", MIGRATIONS["jobs"][:2])
        camera = _WatchedCamera(tmp_path, _nothing_seen_live())
        for seconds in (2, 15, 20):
            camera.route_motion(seconds)
            camera.decide("adaptive/visual_backup")
        jobs = list(camera.jobs().values())
        first = camera.at(1)
        objects = _route_person(first, in_zone=old_winner).objects
        objects.append({"status": "motion_qualification", "motion_qualification": {
            **jobs[0]["qualification"], "establishment_zone_policy": policy(zone("Yard", "incident", .4, .9)),
        }})
        # Before the upgrade the intent and admission were both durable
        # independent of the verdict. The jobs store consumed the watch too.
        original = camera.store.add_event(
            "downstairs", "motion", objects_json=json.dumps(objects), created_at=first.isoformat(),
            detection_intent_id=ROUTE_ID,
        )
        with camera.store._connect() as conn:
            conn.execute("insert into route_incident_admissions values('foyer',222271,'downstairs',?,?)",
                         (original["id"], first.isoformat()))
            assert conn.execute("select verdict from scene_activity_decisions").fetchone()[0] == (
                "supported" if old_winner else "unsupported"
            )
        camera.store.mark_route_watch_consumed("downstairs", 222271)
        with camera.store._connect_jobs() as conn:
            conn.execute(
                "update detection_jobs set attempts=1,state='completed',payload_json=json_set("
                "payload_json,'$.refined_outcome',json(?))",
                (json.dumps({"rejection_reason": "route_target_already_admitted", "object_detected": False}),),
            )
            # One skipped query is stale. Another already has an actual result.
            conn.execute("update detection_jobs set created_at=? where json_extract(payload_json,'$.event_at')=?",
                         (camera.at(-40).isoformat(), camera.at(2).isoformat()))
            conn.execute(
                "update detection_jobs set payload_json=json_set(payload_json,"
                "'$.refined_outcome.rejection_reason','no_eligible_object') "
                "where json_extract(payload_json,'$.event_at')=?", (camera.at(20).isoformat(),),
            )
    # A process restart also runs the legacy audit backfill before the
    # main migration retires an unsupported route admission.
    forget_startup_recovery()
    store = camera.store = camera.incidents.refinement_store = EventStore(tmp_path)
    assert store.motion_audits(outcome="clear")[1] == 0
    assert store.route_watch_consumed("downstairs", 222271) == old_winner
    assert store.route_target_admitted("foyer", 222271, "downstairs") == old_winner
    with store._connect() as conn:
        done = conn.execute("select publication_done from event_evidence_outbox where event_id=? "
                            "and kind='evidence_updated'", (original["id"],)).fetchone()[0]
        assert done == int(not old_winner)
    assert len(store.pending_detection_job_ids("downstairs")) == int(not old_winner)
    published = Mock()
    recorded = Mock(side_effect=lambda at, _: _route_person(at, in_zone=True))
    camera.incidents.decision_processor = MotionDecisionHandler(
        "downstairs", store, recorded, lambda *_: "", json.dumps, event_callback=published,
        establishment_zone_policy=_full_frame_policy,
    )
    _run_worker(camera)
    assert [call.args[0] for call in recorded.call_args_list] == ([] if old_winner else [camera.at(15)])
    assert [call.args[0] for call in published.call_args_list] == ([] if old_winner else ["incident", "object"])
    reopened = EventStore(tmp_path)
    assert not reopened.pending_detection_job_ids("downstairs")
    assert reopened.route_target_admitted("foyer", 222271, "downstairs")
    with reopened._connect() as conn:
        winner, = conn.execute("select id from events where detection_intent_id=?", (ROUTE_ID,))
        assert (winner["id"] == original["id"]) == old_winner
        assert conn.execute("select count(*) from events").fetchone()[0] == (1 if old_winner else 2)
        assert conn.execute("select count(*) from route_admission_releases").fetchone()[0] == 0
    with reopened._connect_jobs() as conn:
        assert conn.execute("select count(*) from motion_trigger_jobs where state='completed'").fetchone()[0] == 3
        assert conn.execute("select count(*) from detection_jobs where state='completed'").fetchone()[0] == 3


@pytest.mark.parametrize("state", ["queued", "running", "failed"])
def test_upgrade_never_leaves_the_previous_provisional_audit_clear(tmp_path, monkeypatch, state):
    from survng.app.schema_migrations import MIGRATIONS

    with monkeypatch.context() as initial:
        initial.setitem(MIGRATIONS, "jobs", MIGRATIONS["jobs"][:2])
        camera = _WatchedCamera(tmp_path, _nothing_seen_live())
        camera.route_motion(1)
        camera.decide("adaptive/visual_backup")
        with camera.store._connect() as conn:
            conn.execute("update motion_audits set object_detected=0,features_json='{}'")
        with camera.store._connect_jobs() as conn:
            conn.execute(
                "update detection_jobs set state=?,attempts=?,last_error=?,lease_owner=?,lease_expires_at=?,"
                "payload_json=json_remove(payload_json,'$.completion_context.live_object_detected')",
                (state, 0 if state == "queued" else 1, "stale_refinement" if state == "failed" else "",
                 "other" if state == "running" else "", time.time() + 30 if state == "running" else None),
            )
    store = EventStore(tmp_path)
    (audit,), _ = store.motion_audits(outcome="not_run")
    assert json.loads(audit["features_json"])["refinement_pending"] == (state != "failed")
    with store._connect_jobs() as conn:
        row, = conn.execute("select state,lease_owner from detection_jobs")
        assert tuple(row) == (state, "other" if state == "running" else "")
    if state != "failed":
        job = store.claim_detection_job("downstairs", lease_owner="other")
        assert store.retry_detection_job(job["id"], "timeout", maximum_attempts=1, lease_owner="other") is False
    (audit,), _ = EventStore(tmp_path).motion_audits(outcome="not_run")
    assert audit["reason"] == ("stale_refinement" if state == "failed" else "refinement_failed")


@pytest.mark.parametrize("when", ["read", "hint", "resolution", "checkpoint", "restart"])
def test_release_during_an_inflight_route_skip_preserves_the_occurrence(tmp_path, monkeypatch, when):
    camera = _WatchedCamera(tmp_path, _nothing_seen_live())
    camera.route_motion(1)
    camera.decide("adaptive/visual_backup")
    later = when in {"hint", "resolution"}
    winner = camera.store.add_event(
        "downstairs", "motion", created_at=camera.at(12 if later else 0).isoformat(), detection_intent_id=ROUTE_ID,
        route_origin_camera_id="foyer", route_origin_event_id=222271,
    )
    assert winner["route_admitted"]
    other = EventStore(tmp_path)
    withdrawn = []

    def withdraw():
        # The other writer commits and drains the whole release before
        # the sibling is allowed to acknowledge its old decision.
        with other._connect() as conn:
            other._release_route_admission(conn, winner["id"])
        withdrawn.append(other.finish_released_route_watches())

    if when in {"read", "hint", "resolution"}:
        method = "resolved_recorded_route" if when == "resolution" else "route_target_admitted"
        admitted = getattr(camera.store, method)

        def pause_after_read(*args, **kwargs):
            answer = admitted(*args, **kwargs)
            if answer and not withdrawn:
                withdraw()
            return answer

        monkeypatch.setattr(camera.store, method, pause_after_read)
    elif when == "checkpoint":
        checkpoint = camera.store.checkpoint_detection_job

        def pause_after_checkpoint(*args, **kwargs):
            saved = checkpoint(*args, **kwargs)
            if saved and not withdrawn:
                withdraw()
            return saved

        monkeypatch.setattr(camera.store, "checkpoint_detection_job", pause_after_checkpoint)
    else:
        job = camera.store.claim_detection_job("downstairs", lease_owner="lost")
        assert job is not None
        payload = {**job["payload"], "refined_outcome": {
            "rejection_reason": "route_target_already_admitted", "object_detected": False,
        }}
        assert camera.store.checkpoint_detection_job(job["id"], payload, lease_owner="lost")
        withdraw()
        with other._connect_jobs() as conn:
            conn.execute("update detection_jobs set lease_expires_at=0 where state='running'")
        camera.store = camera.incidents.refinement_store = EventStore(tmp_path)

    def sample(at, _qualification):
        result = _route_person(at, in_zone=True)
        if later and not withdrawn:
            result.objects[0]["temporal_first_confirmed_offset_seconds"] = None
        return result

    recorded = Mock(side_effect=sample)
    writer = Mock(return_value="")
    camera.incidents.decision_processor = MotionDecisionHandler(
        "downstairs", camera.store, recorded, writer, json.dumps,
        establishment_zone_policy=_full_frame_policy,
    )
    _run_worker(camera)
    assert withdrawn == [1]
    assert [call.args[0] for call in recorded.call_args_list] == [camera.at(1)] * (2 if when == "resolution" else 1)
    writer.assert_called_once()
    assert camera.store.route_target_admitted("foyer", 222271, "downstairs")
    (audit,), total = camera.store.motion_audits()
    assert total == 1 and audit["event_id"] != winner["id"] and audit["object_detected"] == 1
    assert not camera.store.pending_detection_job_ids("downstairs")


@pytest.mark.parametrize("skipped", [False, True])
@pytest.mark.parametrize("when", ["decision", "receipt"])
def test_release_during_live_handoff_only_retries_a_skipped_occurrence(tmp_path, monkeypatch, skipped, when):
    camera = _WatchedCamera(tmp_path, _nothing_seen_live())
    camera.route_motion(1)
    camera.decision.handle.return_value = MotionDecisionOutcome(
        None, "", False, rejection_reason="route_target_already_admitted" if skipped else "no_eligible_object",
    )
    other = EventStore(tmp_path)

    def withdraw():
        other.restore_route_checks("downstairs", [("foyer", 222271)], ROUTE_ID)

    if when == "decision":
        def pause_during_decision(*args, **kwargs):
            withdraw()
            return camera.decision.handle.return_value

        camera.decision.handle.side_effect = pause_during_decision
    else:
        complete = camera.store.complete_motion_trigger

        def pause_before_receipt(*args, **kwargs):
            withdraw()
            return complete(*args, **kwargs)

        monkeypatch.setattr(camera.store, "complete_motion_trigger", pause_before_receipt)
    camera.decide("adaptive/visual_backup")
    assert EventStore(tmp_path).motion_trigger_status("downstairs") == ({"queued": 1} if skipped else {})


def test_withdrawal_can_redeliver_a_live_only_skipped_occurrence_without_reopening_success(tmp_path):
    camera = _WatchedCamera(tmp_path, _nothing_seen_live())
    for seconds, reason in ((1, "route_target_already_admitted"), (2, "no_eligible_object")):
        camera.decision.handle.return_value = MotionDecisionOutcome(None, "", False, rejection_reason=reason)
        camera.route_motion(seconds)
        camera.decide("adaptive/visual_backup")
    assert not camera.jobs()
    camera.store.restore_route_checks("downstairs", [("foyer", 222271)], ROUTE_ID)
    for seconds in (1, 1, 2):
        camera.route_motion(seconds)
    assert camera.store.motion_trigger_status("downstairs") == {"queued": 1}
    camera.decide("adaptive/visual_backup")
    assert camera.decision.handle.call_args.args[2] == camera.at(1)
    camera.route_motion(1)
    assert not camera.store.motion_trigger_status("downstairs")


def test_audit_upgrade_preserves_unrelated_unreadable_pending_payloads(tmp_path, monkeypatch):
    from survng.app.schema_migrations import MIGRATIONS

    with monkeypatch.context() as initial:
        initial.setitem(MIGRATIONS, "jobs", MIGRATIONS["jobs"][:2])
        camera = _WatchedCamera(tmp_path, _nothing_seen_live())
        camera.route_motion(1)
        camera.decide("adaptive/visual_backup")
        with camera.store._connect_jobs() as conn:
            conn.execute(
                "insert into detection_jobs(id,camera_id,dedupe_key,payload_json,state,available_at,created_at,updated_at) "
                "values('legacy','other','unknown','{','queued',0,'2026-01-01','2026-01-01')"
            )
    store = EventStore(tmp_path)
    with store._connect_jobs() as conn:
        row, = conn.execute("select state,payload_json,audit_ack_attempt from detection_jobs where id='legacy'")
        assert tuple(row) == ("queued", "{", None)
        # A pending row that would match the partial index also needs
        # protection against an unreadable payload.
        conn.execute("update detection_jobs set audit_ack_attempt=-1 where id='legacy'")
    assert store.claim_detection_job("downstairs", lease_owner="owner") is not None
    assert store.motion_audits(outcome="not_run")[1] == 1


def test_legacy_check_recovery_never_invents_a_sampled_window(tmp_path, monkeypatch) -> None:
    from survng.app.schema_migrations import MIGRATIONS

    with monkeypatch.context() as initial:
        initial.setitem(MIGRATIONS, "jobs", MIGRATIONS["jobs"][:1])
        store = EventStore(tmp_path)
        with store._connect_jobs() as conn:
            for state in ("queued", "failed"):
                conn.execute(
                    "insert into detection_jobs(id,camera_id,dedupe_key,payload_json,state,available_at,created_at,updated_at) "
                    "values(?,?,?,?,?,?,?,?)",
                    (state, "downstairs", "intent:" + ROUTE_ID + ":" + state, json.dumps({
                        "qualification": {"detection_intent_id": ROUTE_ID},
                        "covers": [0, 9999999999],
                    }), state, 0, "2026-01-01", "2026-01-01"),
                )
    camera = _WatchedCamera(tmp_path, _nothing_seen_live())
    with camera.store._connect_jobs() as conn:
        row, = conn.execute("select route_watch_id,requested_from,sampled_from from detection_jobs where state='queued'")
        assert tuple(row) == (ROUTE_ID, None, None)
    camera.route_motion(1)
    camera.decide("adaptive/visual_backup")
    assert len(camera.jobs()) == 3


@pytest.mark.parametrize("interrupted", [False, True])
def test_route_delivery_replay_after_result_preserves_one_decision(tmp_path, monkeypatch, interrupted):
    camera = _WatchedCamera(tmp_path, _nothing_seen_live())
    camera.route_motion(1)
    if interrupted:
        monkeypatch.setattr(camera.events, "complete_deliveries", lambda _: None)
    camera.decide("adaptive/visual_backup")
    assert _complete_negative_checks(camera) == [camera.at(1)]
    if interrupted:
        with camera.store._connect_jobs() as conn:
            conn.execute("update motion_trigger_jobs set lease_expires_at=0")
    camera.events = MotionEventCoordinator(
        queue_size=4, retry_limit=2, camera_id="downstairs", durable_store=EventStore(tmp_path),
    )
    camera.route_motion(1)
    with pytest.raises(queue.Empty):
        camera.events.next_trigger(0.01)
    assert camera.store.motion_trigger_status("downstairs") == {}
    assert camera.decision.handle.call_count == 1
    assert camera.decision.refine.call_count == 1
    with camera.store._connect() as conn:
        audit, = conn.execute("select decision_id,reason,object_detected from motion_audits")
        assert tuple(audit) == (next(iter(camera.jobs().values()))["qualification"]["route_occurrence_id"],
                                "no_eligible_object", 0)
    with camera.store._connect_jobs() as conn:
        receipt, = conn.execute("select state,payload_json from motion_trigger_jobs")
        assert receipt["state"] == "completed"
        assert "prequalified" not in json.loads(receipt["payload_json"])
        conn.execute("update motion_trigger_jobs set updated_at='2020-01-01'")
    camera.store.prune_detection_jobs(force=True)
    with camera.store._connect_jobs() as conn:
        assert not conn.execute("select 1 from motion_trigger_jobs").fetchall()


@pytest.mark.parametrize("graceful", [False, True])
def test_route_lease_can_be_reclaimed_after_shutdown(tmp_path, graceful):
    camera = _WatchedCamera(tmp_path, _nothing_seen_live())
    for seconds in (1, 12):
        camera.route_motion(seconds)
        camera.decide("adaptive/visual_backup")
    job = camera.store.claim_detection_job("downstairs", lease_owner="before")
    assert job
    with camera.store._connect_jobs() as conn:
        conn.execute("update detection_jobs set created_at=?, available_at=?, "
                     "payload_json=json_set(payload_json, '$.evidence_ready_epoch', ?)",
                     (camera.at(-61).isoformat(), time.time() - 61, time.time() - 61))
        conn.execute("update detection_jobs set lease_expires_at=? where state='running'", (time.time() - 1,))
    if graceful:
        assert camera.store.defer_detection_job(job["id"], lease_owner="before")
    reclaimed = EventStore(tmp_path).claim_detection_job("downstairs", lease_owner="after")
    assert reclaimed
    assert not camera.store.complete_detection_job(job["id"], None, lease_owner="before")
    assert camera.store.complete_detection_job(reclaimed["id"], None, lease_owner="after")
    sibling = camera.store.claim_detection_job("downstairs", lease_owner="after")
    assert sibling and sibling["id"] != reclaimed["id"]
    assert job["id"] in {reclaimed["id"], sibling["id"]}


def test_route_receipt_expiry_is_bounded_and_skips_unfinished_triggers(tmp_path):
    camera = _WatchedCamera(tmp_path, _nothing_seen_live())
    for sec in (1, 12):
        camera.route_motion(sec)
        camera.decide("adaptive/visual_backup")
    camera.route_motion(24)
    with camera.store._connect_jobs() as conn:
        conn.execute("update motion_trigger_jobs set updated_at='2020-01-01'")
    camera.store.prune_detection_jobs(force=True, limit=1)
    with camera.store._connect_jobs() as conn:
        assert sorted(r[0] for r in conn.execute("select state from motion_trigger_jobs")) == ["completed", "queued"]
    camera.store.prune_detection_jobs(force=True, limit=1)
    assert camera.store.motion_trigger_status("downstairs") == {"queued": 1}
