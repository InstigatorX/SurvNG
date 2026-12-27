"""Several decisions can resolve to one incident without losing audit identity."""
import json

import pytest
from survng.app.events import EventStore


@pytest.mark.parametrize('existing_decision', [False, True])
@pytest.mark.parametrize('owner_decision', ['', 'other-decision'])
def test_refined_decision_links_to_already_audited_event(tmp_path, existing_decision, owner_decision):
    store = EventStore(tmp_path)
    base = dict(camera_id='gate', snapshot_path='', created_at='2026-09-12T12:00:00+00:00',
                mode='camera_rescue', sensitivity='balanced', score=.8, threshold=.5,
                reason='visual_backup_trigger', object_detected=True, trigger_count=1,
                features={}, category='visual_backup')
    original = None
    if existing_decision:
        original = store.add_motion_audit(**{**base, 'object_detected': None}, decision_id='qualified')
    event = store.add_event(camera_id='gate', kind='motion', objects_json='[]')
    owner = store.add_motion_audit(**base, event_id=event['id'], decision_id=owner_decision)
    completed = store.add_motion_audit(**base, event_id=event['id'], decision_id='qualified')
    retry = store.add_motion_audit(**base, event_id=event['id'], decision_id='qualified')
    assert completed['id'] == retry['id']
    if original:
        assert completed['id'] == original['id']
    assert completed['id'] != owner['id']
    assert completed['decision_id'] == 'qualified'
    assert completed['event_id'] is None
    assert completed['related_event_id'] == event['id']
    assert completed['object_detected'] == 1
    assert store.get_motion_audit(owner['id'])['event_id'] == event['id']
    assert [a['id'] for a in store.motion_audits_for_related_events([event['id']])] == [completed['id']]
    rows, total = store.motion_audits(camera_id='gate')
    assert total == 2


def test_decision_lookups_use_the_decision_index(tmp_path):
    store = EventStore(tmp_path)
    statements = []
    connect = store._connect

    def traced():
        conn = connect()
        conn.set_trace_callback(statements.append)
        return conn

    store._connect = traced
    base = dict(camera_id='gate', snapshot_path='', created_at='2026-09-12T12:00:00+00:00',
                mode='camera_rescue', sensitivity='balanced', score=.8, threshold=.5,
                reason='visual_backup_trigger', object_detected=True, trigger_count=1,
                features={}, category='visual_backup')
    event = store.add_event(camera_id='gate', kind='motion', objects_json='[]')
    store.add_motion_audit(**base, decision_id='qualified')
    store.add_motion_audit(**base, event_id=event['id'], decision_id='qualified')
    lookups = [sql for sql in statements
               if sql.lstrip().lower().startswith('select') and 'from motion_audits where decision_id' in sql]
    assert lookups
    with connect() as conn:
        for sql in lookups:
            plan = " ".join(row[-1] for row in conn.execute("explain query plan " + sql))
            assert "idx_motion_audits_decision" in plan, (sql, plan)


@pytest.mark.parametrize("reason,detected", [("no_eligible_object", False), ("recording_decode_timeout", None)])
def test_live_audit_arriving_after_recorded_result_never_downgrades_it(tmp_path, reason, detected):
    store = EventStore(tmp_path)
    base = dict(camera_id="gate", snapshot_path="", created_at="2026-09-12T12:00:00+00:00",
                mode="camera_rescue", sensitivity="balanced", score=.8, threshold=.5,
                trigger_count=1, category="visual_backup", decision_id="occurrence")
    recorded = store.add_motion_audit(
        **base, features={"late_object_refinement": True}, reason=reason, object_detected=detected,
    )
    late_live = store.add_motion_audit(
        **base, features={}, reason="visual_backup_trigger", object_detected=False,
    )
    assert recorded == late_live


def test_only_a_newer_recorded_attempt_can_resolve_a_terminal_unknown(tmp_path):
    store = EventStore(tmp_path)
    base = dict(camera_id="gate", snapshot_path="", created_at="2026-09-12T12:00:00+00:00",
                mode="camera_rescue", sensitivity="balanced", score=.8, threshold=.5,
                trigger_count=1, category="visual_backup", decision_id="occurrence")

    def write(attempt, outcome):
        return store.add_motion_audit(
            **base, features={"late_object_refinement": True, "refinement_attempt": attempt},
            reason="refinement_failed" if outcome is None else "recorded", object_detected=outcome,
        )

    unknown = write(4, None)
    assert write(3, False) == unknown
    completed = write(5, True)
    assert completed["id"] == unknown["id"] and completed["object_detected"] == 1
    # A delayed acknowledgement or bookkeeping retry cannot displace evidence.
    assert write(4, None) == write(5, False) == write(6, None) == completed


@pytest.mark.parametrize("previous_unknown", [False, True])
def test_legacy_refinement_without_live_context_keeps_the_original_positive(tmp_path, previous_unknown):
    store = EventStore(tmp_path)
    base = dict(camera_id="gate", created_at="2026-09-12T12:00:00+00:00",
                mode="camera_rescue", sensitivity="balanced", score=.8, threshold=.5,
                trigger_count=1, category="visual_backup", decision_id="occurrence")
    live = store.add_motion_audit(
        **base, features={}, snapshot_path="live.webp", reason="visual_backup_trigger", object_detected=True,
    )
    if previous_unknown:
        pending = store.add_motion_audit(
            **base, features={"late_object_refinement": True, "refinement_attempt": 5,
                              "recorded_object_detected": None},
            snapshot_path="", reason="refinement_failed", object_detected=None,
        )
        assert pending["snapshot_path"] == "live.webp" and pending["object_detected"] == 1
    completed = store.add_motion_audit(
        **base, features={"late_object_refinement": True, "refinement_attempt": 6},
        snapshot_path="negative.webp", reason="no_eligible_object", object_detected=False,
    )
    assert completed["id"] == live["id"] and completed["object_detected"] == 1
    assert completed["snapshot_path"] == "live.webp"
    features = json.loads(completed["features_json"])
    assert features["live_object_detected"] is True and features["recorded_object_detected"] is False


def test_an_unresolved_recording_can_gain_incident_linkage_even_with_a_live_positive(tmp_path):
    store = EventStore(tmp_path)
    base = dict(camera_id="gate", created_at="2026-09-12T12:00:00+00:00", object_detected=True,
                mode="camera_rescue", sensitivity="balanced", score=.8, threshold=.5,
                trigger_count=1, category="visual_backup", decision_id="occurrence")
    features = {"late_object_refinement": True, "live_object_detected": True}
    pending = store.add_motion_audit(
        **base, features={**features, "refinement_attempt": 5, "recorded_object_detected": None},
        snapshot_path="live.webp", reason="refinement_failed",
    )
    winner = store.add_event("gate", "motion")
    confirmed = store.add_motion_audit(
        **base, features={**features, "refinement_attempt": 6, "recorded_object_detected": True},
        snapshot_path="confirmed.webp", reason="visual_backup_trigger", event_id=winner["id"],
    )
    assert confirmed["id"] == pending["id"] and confirmed["event_id"] == winner["id"]
    assert confirmed["snapshot_path"] == "confirmed.webp"
