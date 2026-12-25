from __future__ import annotations

import json
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock

import numpy as np
import pytest

from survng.app.config import CameraTransitionRoute, MotionQualificationConfig
from survng.app.detection_watch import RouteDetectionWatch
from survng.app.ema_v2 import MotionSource
from survng.app.events import EventStore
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

    def __init__(self, tmp_path: Path, decision) -> None:
        self.store = EventStore(tmp_path)
        self.events = MotionEventCoordinator(
            queue_size=4, retry_limit=2, camera_id="downstairs", durable_store=self.store,
        )
        self.watches = RouteDetectionWatch([
            CameraTransitionRoute(from_camera="foyer", to_camera="downstairs"),
        ])
        self.opened_at = datetime.now(timezone.utc)
        self.watches.observe_incident(
            camera_id="foyer", event_id=222271, event_at=self.opened_at.timestamp(),
            objects=[{"label": "person"}],
        )
        self.decision = decision
        self.incidents = MotionIncidentService(
            camera_id="downstairs", decision_processor=decision,
            refinement_store=self.store, recorded_look_covers=_covers,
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

    def motion(self, seconds: float, topic: str, intent_id: str, watch=None) -> None:
        at = self.at(seconds)
        features = {"ema_v2": True, "motion_regions": [[0, 0, 1, 1]]}
        if watch is not None:
            features["route_detection_watch"] = watch.as_dict()
        assert self.events.enqueue(MotionTrigger(
            topic=topic, message="motion", event_at=at, received_at=at.timestamp(),
            episode_id=intent_id, detection_intent_id=intent_id,
            prequalified=MotionQualificationResult(
                True, 0.9, 0.4, "ema_v2_qualified", 4, features,
            ),
        ))

    def route_motion(self, seconds: float) -> None:
        watch = self.watches.match("downstairs", self.at(seconds).timestamp())
        assert watch is not None
        self.motion(seconds, "adaptive/visual_backup", ROUTE_ID, watch)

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

    # The second qualification still gets its own live look, joins the recorded
    # check already queued for this watch, and leaves no failed delivery behind.
    assert camera.decision.handle.call_count == 2
    assert camera.incidents.status()["refinements_coalesced"] == 1
    assert camera.store.motion_trigger_status("downstairs") == {}
    jobs = camera.jobs()
    assert list(jobs) == [f"intent:{ROUTE_ID}"]
    payload = jobs[f"intent:{ROUTE_ID}"]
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

    jobs = camera.jobs()
    suffix = f":rules:00:topic:{topic}" if notice == "queued" else ":rules:00"
    assert set(jobs) == {f"intent:{ROUTE_ID}", f"intent:{ROUTE_ID}{suffix}"}
    assert jobs[f"intent:{ROUTE_ID}"]["require_eligible_object"] is True
    assert jobs[f"intent:{ROUTE_ID}{suffix}"]["require_eligible_object"] is False
    assert camera.store.motion_trigger_status("downstairs") == {}


def test_motion_after_the_first_recorded_check_gets_its_own(tmp_path: Path) -> None:
    # Front side 2026-12-22 18:15: the first check covered the start of the
    # watch and found nothing; the same watch saw motion again 15 s later.
    camera = _WatchedCamera(tmp_path, _nothing_seen_live())
    for seconds in (1.0, 7.0, 15.0, 16.5, 27.0):
        camera.route_motion(seconds)
        camera.decide("adaptive/visual_backup")

    jobs = camera.jobs()
    assert {key: job["event_at"] for key, job in jobs.items()} == {
        f"intent:{ROUTE_ID}": camera.at(1.0).isoformat(),
        f"intent:{ROUTE_ID}:look:1": camera.at(15.0).isoformat(),
        f"intent:{ROUTE_ID}:look:2": camera.at(27.0).isoformat(),
    }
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

    jobs = camera.jobs()
    assert {key: job["event_at"] for key, job in jobs.items()} == {
        f"intent:{ROUTE_ID}": camera.at(-2.0).isoformat(),
        f"intent:{ROUTE_ID}:look:1": camera.at(6.0).isoformat(),
    }


def test_a_route_trigger_long_after_a_follow_up_is_decided_on_its_own(tmp_path: Path) -> None:
    # The decision worker was busy, so both wait together. One check around the
    # follow-up would never look at what the watch saw.
    camera = _WatchedCamera(tmp_path, _nothing_seen_live())
    camera.motion(-14.0, "adaptive/active_followup", "episode:request:2")
    camera.route_motion(0.5)
    camera.decide("adaptive/active_followup")
    camera.decide("adaptive/visual_backup")

    assert {key: job["event_at"] for key, job in camera.jobs().items()} == {
        "intent:episode:request:2": camera.at(-14.0).isoformat(),
        f"intent:{ROUTE_ID}": camera.at(0.5).isoformat(),
    }


def test_a_batch_joins_a_check_only_if_all_its_motion_was_sampled(tmp_path: Path) -> None:
    # A follow-up from before the first check waited for a retry and now shares
    # a decision with the watch's next trigger, which that check does cover.
    camera = _WatchedCamera(tmp_path, _nothing_seen_live())
    camera.route_motion(10.0)
    camera.decide("adaptive/visual_backup")
    camera.motion(8.0, "adaptive/active_followup", "episode:request:2")
    camera.route_motion(12.5)
    camera.decide("adaptive/active_followup", "adaptive/visual_backup")

    assert {key: job["event_at"] for key, job in camera.jobs().items()} == {
        f"intent:{ROUTE_ID}": camera.at(10.0).isoformat(),
        f"intent:{ROUTE_ID}:look:1": camera.at(8.0).isoformat(),
    }


def test_a_check_that_never_ran_covers_nothing(tmp_path: Path) -> None:
    camera = _WatchedCamera(tmp_path, _nothing_seen_live())
    camera.route_motion(1.0)
    camera.decide("adaptive/visual_backup")
    with camera.store._connect_jobs() as connection:
        connection.execute("update detection_jobs set state='failed', last_error='stale_refinement'")
    camera.route_motion(3.0)
    camera.decide("adaptive/visual_backup")

    assert list(camera.jobs()) == [f"intent:{ROUTE_ID}", f"intent:{ROUTE_ID}:look:1"]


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
    assert len(camera.jobs()) == 1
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
            connection.execute("update detection_jobs set created_at = ?", (camera.at(-60.0).isoformat(),))
        seen = [dict(parked), dict(person)] if sampling and second_look == "person" else [dict(parked)]
        if sampling and second_look == "missing":
            return RecordedDetectionResult(None, [{"status": "no_recorded_frame"}], "", {})
        return RecordedDetectionResult(
            np.zeros((20, 20, 3), dtype=np.uint8), seen, "", {},
            frame_captured_at_epoch=at.timestamp(), frame_source="recorded_main",
            stopped_before=(12.5, time.time() - 45.0),
        )

    snapshots = Mock(return_value="")
    camera.incidents.decision_processor = MotionDecisionHandler(
        "downstairs", camera.store, recorded, snapshots, json.dumps,
    )
    _run_worker(camera)

    assert looks == [None, {"minimum_last_offset_seconds": 12.5, "second_look": True}]
    assert snapshots.call_count == int(second_look != "missing")
    with camera.store._connect_jobs() as connection:
        assert [row[0] for row in connection.execute("select state from detection_jobs")] == ["completed"]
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
