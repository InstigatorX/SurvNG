"""The store holds an incident a parked vehicle's shaky look established, then settles it.

Establishment itself is covered in test_parked_double_check. Here the
assessment is scripted so the store's part is exercised alone: a provisional
decision creates the incident but nothing is published; a later pass that
sees the vehicle still in its place withdraws it (the incident is
unconfirmed and its alerts never go out); a later look at it leaving, or the
deadline, confirms it and it is published; real activity replaces it at once.
"""
from datetime import datetime, timezone

import pytest

import survng.app.event_store.scene_admission as admission
from survng.app.events import EventStore
from survng.app.scene_zone_admission import PARKED_DOUBLE_CHECK_WITHDRAWN, withdrawn_provisional_result
from tests.test_scene_establishment import GENERIC_NOTICE, _notice_detection, processor

TOPIC = "tns1:RuleEngine/CellMotionDetector/Motion"
AT = datetime.fromtimestamp(1000, timezone.utc)
HELD = {"hold_seconds": 5, "support_epoch": 1000.5, "deadline_epoch": 1008.5,
        "places": [{"label": "car", "box": [0.1, 0.2, 0.3, 0.7]}], "observation_ids": []}


@pytest.fixture
def scripted(monkeypatch):
    """Make the next assessments provisional, and script the later-pass outcome."""
    real = admission.evaluate_scene_establishment
    state = {"provisional": True, "withdraw_in_assessment": False, "outcome": None, "activity_epoch": None,
             "resolution": None}

    def evaluate(samples, **kwargs):
        result = real(samples, **kwargs)
        if result.get("status") == "supported" and state["activity_epoch"] is not None:
            result = {**result, "activity_epoch": state["activity_epoch"]}
        if result.get("status") != "supported" or not state["provisional"]:
            return result
        held = {**HELD, "observation_ids": list(result.get("supporting_observation_ids") or [])}
        if state["resolution"]:
            held["resolution"] = state["resolution"]
        if state["withdraw_in_assessment"]:
            return withdrawn_provisional_result(result, held)
        return {**result, "provisional": held}

    monkeypatch.setattr(admission, "evaluate_scene_establishment", evaluate)
    monkeypatch.setattr(admission, "resolve_provisional_support", lambda held, samples: state["outcome"])
    return state


def first_look(store, root, at=AT):
    qualification = {"trigger_source": "camera", "features": {}, "camera_notice_admission": dict(GENERIC_NOTICE)}
    first = processor(store, _notice_detection(True), root).handle(
        TOPIC, '<tt:SimpleItem Name="IsMotion" Value="true"/>', at, dict(qualification))
    return first.event_id, qualification


def later_pass(store, root, event_id, qualification, x=40):
    return processor(store, _notice_detection(True, x=x), root).refine(
        TOPIC, "", AT, dict(qualification), existing_event_id=event_id)


def incident_state(store, incident_id):
    with store._connect() as conn:
        return conn.execute("select state from scene_incidents where id=?", (incident_id,)).fetchone()[0]


def held_rows(store):
    with store._connect() as conn:
        return conn.execute("select decision_id, event_id, deadline_epoch from scene_provisional_establishments").fetchall()


def test_a_provisional_decision_creates_the_incident_but_publishes_nothing(tmp_path, scripted):
    store = EventStore(tmp_path)
    event_id, _ = first_look(store, tmp_path)
    incident = store.scene_incident(event_id=event_id)
    assert incident is not None and incident["establishment"]["status"] == "established"
    assert [(row[1], row[2]) for row in held_rows(store)] == [(event_id, 1008.5)]
    assert store.scene_pending_notifications() == []
    # A restart keeps holding it.
    assert EventStore(tmp_path).scene_pending_notifications() == []


def test_a_later_pass_that_sees_the_car_still_in_its_place_withdraws_the_incident(tmp_path, scripted):
    store = EventStore(tmp_path)
    event_id, qualification = first_look(store, tmp_path)
    incident_id = store.scene_incident(event_id=event_id)["incident_id"]
    with store._connect() as conn:
        episode = conn.execute("select id from scene_episodes where incident_id=?", (incident_id,)).fetchone()[0]
        conn.execute("insert into scene_zone_alerts (episode_id,zone,label,alert_id,observed_epoch,confirmed_epoch,"
                     "notifications_enabled) values(?,?,?,?,?,?,1)", (episode, "Entry", "car", "zone-alert-x", 1000.5, 1001.0))
    scripted["outcome"] = "withdraw"
    later_pass(store, tmp_path, event_id, qualification)
    with store._connect() as conn:
        state = conn.execute("select state from scene_incidents where id=?", (incident_id,)).fetchone()[0]
        verdict = conn.execute(
            "select d.verdict, d.reason from scene_event_establishment x join scene_activity_decisions d "
            "on d.id=x.decision_id where x.event_id=?", (event_id,)).fetchone()
        alerts = conn.execute("select count(*) from scene_zone_alerts").fetchone()[0]
    assert state == "unconfirmed"
    assert tuple(verdict) == ("unsupported", PARKED_DOUBLE_CHECK_WITHDRAWN)
    assert alerts == 0
    assert held_rows(store) == []
    assert store.scene_pending_notifications() == []
    # The deadline passing later confirms nothing.
    store.settle_scene_incidents(2000.0)
    assert store.scene_pending_notifications() == []


def test_the_same_shaky_look_again_does_not_bring_a_withdrawn_incident_back(tmp_path, scripted):
    store = EventStore(tmp_path)
    event_id, qualification = first_look(store, tmp_path)
    scripted["outcome"] = "withdraw"
    later_pass(store, tmp_path, event_id, qualification)
    incident_id = store.scene_incident(event_id=event_id)["incident_id"]
    scripted["outcome"] = None
    later_pass(store, tmp_path, event_id, qualification, x=60)
    with store._connect() as conn:
        assert conn.execute("select state from scene_incidents where id=?", (incident_id,)).fetchone()[0] == "unconfirmed"
    assert store.scene_pending_notifications() == []


def test_withdrawal_releases_route_admission_as_well_as_incident(tmp_path, scripted):
    released = []
    store = EventStore(tmp_path, route_released=lambda *origin: released.append(origin))
    qualification = {
        "trigger_source": "camera", "camera_notice_admission": dict(GENERIC_NOTICE),
        "detection_intent_id": "route:gate:foyer:77",
        "features": {"route_detection_watch": {"source_camera_id": "foyer", "source_event_id": 77}},
    }
    event = processor(store, _notice_detection(True), tmp_path).handle(TOPIC, "", AT, dict(qualification))
    assert store.route_target_admitted("foyer", 77, "gate")
    store.mark_route_watch_consumed("gate", 77)
    scripted["outcome"] = "withdraw"
    result = later_pass(store, tmp_path, event.event_id, qualification)
    assert result.event_id is None
    assert not store.route_target_admitted("foyer", 77, "gate")
    assert store.get(event.event_id)["detection_intent_id"] is None
    assert not store.route_watch_consumed("gate", 77)
    assert released == [("gate", "foyer", 77, event.event_id)]
    assert EventStore(tmp_path).finish_released_route_watches() == 0


def test_an_assessment_that_already_withdraws_never_creates_an_incident(tmp_path, scripted):
    store = EventStore(tmp_path)
    scripted["withdraw_in_assessment"] = True
    event_id, _ = first_look(store, tmp_path)
    assert store.scene_incident(event_id=event_id) is None
    assert held_rows(store) == []
    assert store.scene_pending_notifications() == []


def test_a_later_look_at_the_car_leaving_confirms_and_publishes(tmp_path, scripted):
    store = EventStore(tmp_path)
    event_id, qualification = first_look(store, tmp_path)
    scripted["outcome"] = "confirm"
    later_pass(store, tmp_path, event_id, qualification)
    assert held_rows(store) == []
    pending = store.scene_pending_notifications()
    assert [entry["incident_id"] for entry in pending] == [store.scene_incident(event_id=event_id)["incident_id"]]
    with store._connect() as conn:
        evidence = conn.execute(
            "select json_extract(d.evidence_json,'$.provisional') from scene_event_establishment x "
            "join scene_activity_decisions d on d.id=x.decision_id where x.event_id=?", (event_id,)).fetchone()[0]
    assert '"resolution":"confirmed"' in evidence.replace(" ", "")


def test_with_no_clearer_look_the_deadline_confirms_and_publishes(tmp_path, scripted):
    store = EventStore(tmp_path)
    event_id, _ = first_look(store, tmp_path)
    store.settle_scene_incidents(1008.0)
    assert len(held_rows(store)) == 1 and store.scene_pending_notifications() == []
    store.settle_scene_incidents(1008.5)
    assert held_rows(store) == []
    pending = store.scene_pending_notifications()
    assert [entry["incident_id"] for entry in pending] == [store.scene_incident(event_id=event_id)["incident_id"]]


def test_real_activity_in_a_later_pass_replaces_the_hold_at_once(tmp_path, scripted):
    store = EventStore(tmp_path)
    event_id, qualification = first_look(store, tmp_path)
    scripted["provisional"] = False
    later_pass(store, tmp_path, event_id, qualification)
    assert held_rows(store) == []
    assert len(store.scene_pending_notifications()) == 1


def test_an_incident_already_established_by_other_activity_is_not_held(tmp_path, scripted):
    store = EventStore(tmp_path)
    scripted["provisional"] = False
    event_id, qualification = first_look(store, tmp_path)
    incident_id = store.scene_incident(event_id=event_id)["incident_id"]
    with store._connect() as conn:
        assert store._scene_establishment_held(conn, incident_id) is False
    assert len(store.scene_pending_notifications()) == 1


def test_a_shaky_look_never_replaces_a_decision_already_established_without_one(tmp_path, scripted):
    store = EventStore(tmp_path)
    scripted["provisional"] = False
    event_id, qualification = first_look(store, tmp_path)
    incident_id = store.scene_incident(event_id=event_id)["incident_id"]
    # A later pass whose only support is the shaky look, at a later time.
    scripted.update(provisional=True, activity_epoch=1010.0, outcome="withdraw")
    later_pass(store, tmp_path, event_id, qualification, x=60)
    later_pass(store, tmp_path, event_id, qualification, x=80)
    assert held_rows(store) == []
    assert incident_state(store, incident_id) != "unconfirmed"
    with store._connect() as conn:
        verdict, evidence = conn.execute(
            "select d.verdict, json_extract(d.evidence_json,'$.provisional') from scene_event_establishment x "
            "join scene_activity_decisions d on d.id=x.decision_id where x.event_id=?", (event_id,)).fetchone()
    assert (verdict, evidence) == ("supported", None)


def test_real_activity_after_a_withdrawal_reopens_the_incident_as_ongoing(tmp_path, scripted):
    import time

    store = EventStore(tmp_path)
    event_id, qualification = first_look(store, tmp_path)
    incident_id = store.scene_incident(event_id=event_id)["incident_id"]
    scripted["outcome"] = "withdraw"
    later_pass(store, tmp_path, event_id, qualification)
    assert incident_state(store, incident_id) == "unconfirmed"
    scripted.update(provisional=False, outcome=None, activity_epoch=time.time())
    later_pass(store, tmp_path, event_id, qualification, x=60)
    assert incident_state(store, incident_id) == "active"
    assert [entry["incident_id"] for entry in store.scene_pending_notifications()] == [incident_id]


def test_a_look_at_the_car_leaving_after_a_withdrawal_establishes_it(tmp_path, scripted):
    store = EventStore(tmp_path)
    event_id, qualification = first_look(store, tmp_path)
    incident_id = store.scene_incident(event_id=event_id)["incident_id"]
    scripted["outcome"] = "withdraw"
    later_pass(store, tmp_path, event_id, qualification)
    assert incident_state(store, incident_id) == "unconfirmed"
    # Same first look, but this pass's own frames show the car leaving.
    scripted.update(outcome=None, resolution="confirmed")
    later_pass(store, tmp_path, event_id, qualification, x=60)
    assert incident_state(store, incident_id) != "unconfirmed"
    assert held_rows(store) == []
    assert [entry["incident_id"] for entry in store.scene_pending_notifications()] == [incident_id]


def test_held_incidents_never_crowd_others_out_of_a_notification_page(tmp_path, scripted):
    store = EventStore(tmp_path)
    held_event, _ = first_look(store, tmp_path)
    scripted["provisional"] = False
    later = datetime.fromtimestamp(9000, timezone.utc)
    other_event, _ = first_look(store, tmp_path, at=later)
    held_incident = store.scene_incident(event_id=held_event)["incident_id"]
    other_incident = store.scene_incident(event_id=other_event)["incident_id"]
    assert held_incident != other_incident
    assert [entry["incident_id"] for entry in store.scene_pending_notifications(limit=1)] == [other_incident]


def test_a_qualification_decision_held_on_first_ingest_is_settled_by_ingest(tmp_path, scripted, monkeypatch):
    import survng.app.motion_pipeline.scene_acquisition as acquisition
    from tests.test_scene_establishment import acquire, confirmation_result

    real = acquisition.evaluate_scene_establishment

    def held_qualification(samples, **kwargs):
        result = real(samples, **kwargs)
        if result.get("status") != "supported":
            return result
        return {**result, "provisional": {**HELD, "observation_ids": list(result.get("supporting_observation_ids") or [])}}

    monkeypatch.setattr(acquisition, "evaluate_scene_establishment", held_qualification)
    scripted["outcome"] = "withdraw"
    store = EventStore(tmp_path)
    acquire(store, tmp_path)
    with store._connect() as conn:
        conn.execute("update scene_candidate_jobs set available_at_epoch=0")
    job = store.claim_scene_candidate("gate", lease_owner="test")
    q = {"scene_confirmation": True, "scene_seed_sample_ids": job["seed_sample_ids"],
         "scene_candidate_id": job["id"], "scene_candidate_lease_owner": "test",
         "scene_candidate_lease_token": job["lease_token"], "detection_intent_id": "verification:" + job["id"]}
    processor(store, confirmation_result(), tmp_path).refine("scene/confirmation", "", AT, q, existing_event_id=None)
    # Ingest's own frames withdrew it: nothing is held for the deadline to publish.
    assert held_rows(store) == []
    store.settle_scene_incidents(2000.0)
    assert store.scene_pending_notifications() == []


def test_a_pass_that_sees_the_car_leaving_confirms_a_held_decision(tmp_path, scripted):
    store = EventStore(tmp_path)
    event_id, qualification = first_look(store, tmp_path)
    # The held place and window alone would read as still; this pass's own
    # assessment saw the car leave.
    scripted.update(outcome="withdraw", resolution="confirmed")
    later_pass(store, tmp_path, event_id, qualification, x=60)
    assert held_rows(store) == []
    assert [entry["incident_id"] for entry in store.scene_pending_notifications()] == [
        store.scene_incident(event_id=event_id)["incident_id"]]


def test_held_parked_car_has_no_priority_target_until_movement_is_confirmed(tmp_path, scripted):
    from tests.test_scene_zone_admission import box, commit, policy, zone

    store = EventStore(tmp_path)
    places = policy(zone("Driveway", "incident", 0, 1))
    rule = {"label": "car", "priority": "high", "targets": [{"camera_id": "gate", "zone": "Driveway"}]}
    store.save_incident_priority_rule(rule)
    frames = [[("car", box(10, 80))], [("car", box(55, 80))]]
    event, _ = commit(store, "gate", 1000, frames, places)
    held = store.scene_incident(event_id=event["id"])
    assert held["priority"] == "normal" and not held["priority_candidates"]
    assert not store.preview_incident_priority(rule)["matches"]
    store.settle_scene_incidents(1009)
    expired = store.scene_incident(event_id=event["id"])
    assert expired["priority"] == "normal" and not expired["priority_candidates"]
    scripted["resolution"] = "confirmed"
    confirmed_event, _ = commit(store, "gate", 1100, frames, places)
    confirmed = store.scene_incident(event_id=confirmed_event["id"])
    assert confirmed["priority"] == "high" and confirmed["priority_candidates"]
