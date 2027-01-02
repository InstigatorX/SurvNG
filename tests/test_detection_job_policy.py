"""First-alert scheduling must agree across durable, recovered and in-memory jobs."""
import json
from unittest.mock import Mock

import pytest

from survng.app.events import EventStore
from tests.detection_job_store_fake import MemoryDetectionJobStore


@pytest.mark.parametrize("store_kind", ["sqlite", "memory", "legacy"])
@pytest.mark.parametrize("eligible", [True, False])
def test_enqueue_classifies_live_validation_before_route_contention(
    tmp_path, monkeypatch, store_kind, eligible,
):
    store = MemoryDetectionJobStore() if store_kind == "memory" else EventStore(tmp_path)
    clock = Mock()
    monkeypatch.setattr("survng.app.event_store.jobs.time", clock)
    monkeypatch.setattr("tests.detection_job_store_fake.time", clock)

    def at(seconds):
        clock.time.return_value = clock.monotonic.return_value = 1_800_000_000 + seconds

    def claim():
        return store.claim_detection_job("gate", lease_owner="worker", event_maximum_age_seconds=60)

    for second, key in enumerate(("first", "repeat")):
        at(second)
        store.enqueue_detection_job(
            job_id=key, camera_id="gate", dedupe_key=key,
            payload={"qualification": {"detection_intent_id": "route:gate:west"}},
        )
    at(2)
    payload = {
        "existing_event_id": 3,
        "completion_context": {"live_event_id": 3 if eligible else 4},
        "qualification": {"alert_eligible": False, "object_requirement_evidence_present": True},
        # Re-enqueuing a stale job cannot import its old scheduling priority.
        "first_alert_validation": not eligible,
    }
    store.enqueue_detection_job(job_id="hit", camera_id="gate", dedupe_key="hit", payload=payload)
    assert payload["first_alert_validation"] is not eligible
    if store_kind == "memory":
        assert store._jobs["hit"]["payload"]["first_alert_validation"] is eligible
    else:
        with store._connect_jobs() as conn:
            if store_kind == "legacy":
                conn.execute(
                    "update detection_jobs set payload_json=json_remove(payload_json, "
                    "'$.first_alert_validation') where id='hit'"
                )
            else:
                row = conn.execute("select payload_json from detection_jobs where id='hit'").fetchone()
                assert json.loads(row[0])["first_alert_validation"] is eligible
        store = EventStore(tmp_path)

    assert claim()["id"] == "first"
    at(5)
    assert store.complete_detection_job("first", None, lease_owner="worker")
    at(6)
    chosen = claim()
    assert chosen["id"] == ("hit" if eligible else "repeat")
    if eligible:
        assert chosen["payload"]["completion_context"]["route_yielded_at_epoch"] == clock.time()


@pytest.mark.parametrize("store_kind", ["sqlite", "memory", "legacy"])
@pytest.mark.parametrize("newest_is_live", [True, False])
def test_live_validation_precedes_newer_routine_work_but_preserves_live_order(
    tmp_path, monkeypatch, store_kind, newest_is_live,
):
    store = MemoryDetectionJobStore() if store_kind == "memory" else EventStore(tmp_path)
    clock = Mock()
    monkeypatch.setattr("survng.app.event_store.jobs.time", clock)
    monkeypatch.setattr("tests.detection_job_store_fake.time", clock)

    names = ("live", "routine", "second") if newest_is_live else ("live", "second", "routine")
    for second, name in enumerate(names):
        clock.time.return_value = clock.monotonic.return_value = 1_800_000_000 + second
        event = second + 1
        store.enqueue_detection_job(
            job_id=name, camera_id="gate", dedupe_key=name,
            payload={
                "existing_event_id": event, "completion_context": {"live_event_id": event},
                "qualification": {"alert_eligible": name == "routine", "object_requirement_evidence_present": True},
            },
        )
    if store_kind == "legacy":
        with store._connect_jobs() as conn:
            conn.execute("update detection_jobs set payload_json=json_remove(payload_json, '$.first_alert_validation')")
        store = EventStore(tmp_path)

    first_two = ("second", "live") if newest_is_live else ("live", "second")
    for expected in (*first_two, "routine", "latest", "later"):
        if expected == "routine":
            # Work arriving during the validation cannot displace the
            # waiting refinement again. Newest-first resumes after one turn.
            for second, name in enumerate(("later", "latest"), start=3):
                clock.time.return_value = clock.monotonic.return_value = 1_800_000_000 + second
                store.enqueue_detection_job(
                    job_id=name, camera_id="gate", dedupe_key=name,
                    payload={"existing_event_id": second + 1, "completion_context": {}},
                )

        claimed = store.claim_detection_job("gate", lease_owner="worker", event_maximum_age_seconds=60)
        assert claimed["id"] == expected
        assert "route_yielded_at_epoch" not in claimed["payload"]["completion_context"]
        assert store.complete_detection_job(expected, claimed["payload"]["existing_event_id"], lease_owner="worker")


@pytest.mark.parametrize("store_kind", ["sqlite", "memory", "legacy"])
@pytest.mark.parametrize("turn", [2, 40, 50])
def test_only_actual_displacement_gives_waiting_batch_one_turn(tmp_path, monkeypatch, store_kind, turn):
    store = MemoryDetectionJobStore() if store_kind == "memory" else EventStore(tmp_path)
    clock = Mock()
    monkeypatch.setattr("survng.app.event_store.jobs.time", clock)
    monkeypatch.setattr("tests.detection_job_store_fake.time", clock)

    def at(seconds):
        clock.time.return_value = clock.monotonic.return_value = 1_800_000_000 + seconds

    def enqueue(name, event_id, *, live):
        store.enqueue_detection_job(
            job_id=name, camera_id="gate", dedupe_key=name,
            payload={
                "existing_event_id": event_id, "completion_context": {"live_event_id": event_id},
                "qualification": {"alert_eligible": not live, "object_requirement_evidence_present": True},
            },
        )

    at(0)
    enqueue("old_live", 1, live=True)
    at(turn - 1)
    enqueue("alpha", 2, live=False)
    enqueue("zulu", 3, live=False)
    if store_kind == "legacy":
        with store._connect_jobs() as conn:
            conn.execute("update detection_jobs set payload_json=json_remove(payload_json, '$.first_alert_validation')")
        store = EventStore(tmp_path)

    # At age 40 the final 20-second window has begun. The deadline wins
    # outright, so the routine jobs get no credit against a fresh hit.
    next_two = ("zulu", "fresh_live") if turn < 40 else ("fresh_live", "zulu")
    at(turn)
    for expected in ("old_live", *next_two, "alpha"):
        claimed = store.claim_detection_job("gate", lease_owner="worker", event_maximum_age_seconds=60)
        assert claimed["id"] == expected
        assert store.complete_detection_job(expected, claimed["payload"]["existing_event_id"], lease_owner="worker")
        if expected == "old_live":
            at(turn + 1)
            enqueue("fresh_live", 4, live=True)
