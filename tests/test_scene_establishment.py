"""Acquisition, activity, membership and notification are separate contracts."""
import json
from datetime import datetime, timezone

import numpy as np
import pytest

from survng.app.events import EventStore
from survng.app.motion_pipeline.decision_handler import MotionDecisionHandler
from survng.app.motion_pipeline.object_detection import RecordedDetectionResult, _RecordedDetectionSample, _scene_sample_records
from survng.app.motion_pipeline.scene_evidence import scene_observation
from tests.scene_activity_helpers import add_recorded_looks


def detection(x=20, **extra):
    return {"label":"person", "confidence":.279, "incident_eligible":False,
            "temporal_candidate_threshold":.25, "detection_frame_width":160, "detection_frame_height":100,
            "box":{"x1":x,"y1":20,"x2":x+20,"y2":70}, **extra}


@pytest.mark.parametrize("upgrade", [False, True])
def test_incident_activity_lookup_does_not_scan_all_admissions(tmp_path, upgrade):
    store = EventStore(tmp_path)
    if upgrade:
        with store._connect() as conn:
            conn.execute("drop index scene_activity_admission_episode")
        store = EventStore(tmp_path)
    with store._connect() as conn:
        plan = [row[3] for row in conn.execute(
            "explain query plan select d.evidence_json from scene_activity_decisions d "
            "join scene_activity_admissions a on a.decision_id=d.id "
            "join scene_episodes p on p.id=a.episode_id where p.incident_id=?",
            ("an-incident",),
        )]
    assert not any(step.startswith("SCAN a") for step in plan)
    assert any("SEARCH a USING COVERING INDEX" in step for step in plan)


def picture(x=20):
    image=np.zeros((100,160,3),dtype=np.uint8)
    image[20:70,x:x+20]=220
    return image


def processor(store, result, root):
    def snapshot(frame, at):
        target=root / 'snapshots' / (str(at.timestamp())+'.webp')
        target.parent.mkdir(exist_ok=True)
        target.write_bytes(b'captured evidence')
        return str(target)
    return MotionDecisionHandler(camera_id='gate',events=store,detection_provider=lambda _, _qualification=None:result,
        snapshot_writer=snapshot,object_serializer=json.dumps)


def acquire(store, root):
    raw=detection()
    observation=scene_observation(raw,captured_at_epoch=1000,frame_source='live_discovery')
    result=RecordedDetectionResult(frame=picture(),objects=[raw,{'status':'scene_observations','observations':[observation]}],
        recording_path='',timings_ms={},frame_captured_at_epoch=1000,frame_source='live_discovery')
    return processor(store,result,root).refine('scene/discovery','',datetime.fromtimestamp(1000,timezone.utc),
        {'scene_discovery':True},existing_event_id=None)


def test_candidate_survives_without_an_event_incident_or_alert_and_restart(tmp_path):
    store=EventStore(tmp_path)
    outcome=acquire(store,tmp_path)
    assert outcome.event_id is None
    assert outcome.rejection_reason=='scene_activity_pending'
    with store._connect() as conn:
        assert conn.execute('select count(*) from events').fetchone()[0]==0
        assert conn.execute('select count(*) from scene_incidents').fetchone()[0]==0
        assert conn.execute('select count(*) from acquired_observations').fetchone()[0]==1
        assert conn.execute('select count(*) from scene_candidate_jobs').fetchone()[0]==1
    assert store.scene_pending_notifications()==[]
    restarted=EventStore(tmp_path)
    review=restarted.scene_observation_reviews(start_epoch=900,end_epoch=1100)
    assert review['total']==1 and review['items'][0]['status']=='pending'
    assert review['items'][0]['observations'][0]['snapshot_available']


def confirmation_result(label="person"):
    positions = [(0, 20), (1, 40), (2, 60)]
    frames = [
        _RecordedDetectionSample(t, picture(x), [detection(x, label=label)], "main.mp4",
                                 requested_offset=t, exact_timestamp=True)
        for t, x in positions
    ]
    observations = [
        scene_observation(detection(x, label=label), captured_at_epoch=1000 + t,
                          frame_source="recorded_main", scene_track_key=f"physical-{label}")
        for t, x in positions
    ]
    samples = _scene_sample_records(frames, observations, 1000, "gate", (0, 1, 2))
    batch = {"status": "scene_observations", "observations": observations, "samples": samples}
    return RecordedDetectionResult(
        frame=picture(60), objects=[detection(60, label=label), batch], recording_path="main.mp4",
        timings_ms={}, frame_captured_at_epoch=1002, frame_source="recorded_main",
    )


@pytest.mark.parametrize(("label", "boundary", "retry_at", "verdict"), [
    ("cat", .5, 1030, "supported"),
    ("car", .8, 1030, "unsupported"),
    ("cat", .5, 1300, "incomplete"),
])
def test_unaligned_discovery_waits_for_recorded_zone_evidence(tmp_path, monkeypatch, label, boundary, retry_at, verdict):
    from tests.test_motion_incidents import _service
    from tests.test_scene_zone_admission import policy, zone

    store = EventStore(tmp_path)
    now = 1000
    monkeypatch.setattr("time.time", lambda: now)
    zones = policy(zone("Ignored", "ignore", 0, boundary), zone("Yard", "incident", boundary, 1))
    # The substream foot appears in the ignore zone, but cannot prove exclusion.
    seed = detection(label=label, confidence=.9, frame_geometry_trusted=False,
                     box={"x1": 20, "y1": 20, "x2": 40, "y2": 40})
    live = RecordedDetectionResult(
        picture(), [seed], "", {}, frame_captured_at_epoch=now, frame_source="live_discovery",
    )
    outcome = processor(store, live, tmp_path).refine(
        "scene/discovery", "", datetime.fromtimestamp(now, timezone.utc),
        {"scene_discovery": True, "establishment_zone_policy": zones}, existing_event_id=None,
    )
    assert outcome.event_id is None
    service, *_ = _service(outcome, refinement_store=store)
    failed = _scene_sample_records([], [], now, "gate", (0, 1, 2))
    missing = RecordedDetectionResult(None, [{"status": "scene_observations", "samples": failed}], "", {})
    service.decision_processor = processor(store, missing, tmp_path)
    service.decision_processor.establishment_zone_policy = lambda: zones
    now = 1014
    assert not service._run_scene_candidate()
    now = 1015
    assert service._run_scene_candidate()
    with store._connect() as conn:
        job = conn.execute("select * from scene_candidate_jobs").fetchone()
    assert job["state"] == "pending" and job["reason"] == "source_evidence_unavailable"
    assert job["available_at_epoch"] == 1030 and job["deadline_epoch"] == 1300
    assert store.list_scene_incidents() == []

    # The main stream places the subject's foot at 70%. A complete recording
    # can settle the case on retry, but may not revive an expired candidate.
    service.decision_processor = processor(store, confirmation_result(label), tmp_path)
    service.decision_processor.establishment_zone_policy = lambda: zones
    now = 1029
    assert not service._run_scene_candidate()
    now = retry_at
    assert service._run_scene_candidate() is (verdict != "incomplete")
    with store._connect() as conn:
        job = conn.execute("select * from scene_candidate_jobs").fetchone()
    decision = store.scene_activity_decision(job["decision_id"])
    assert decision["verdict"] == verdict
    if verdict == "incomplete":
        assert decision["reason"] == "verification_deadline"
    elif verdict == "unsupported":
        assert decision["reason"] == "ignored_zone"
    assert len(store.list_scene_incidents()) == int(verdict == "supported")
    assert not service._run_scene_candidate()


def test_supported_activity_attaches_original_context_and_does_not_use_alert_rules(tmp_path):
    store=EventStore(tmp_path); acquire(store,tmp_path)
    with store._connect() as conn:
        conn.execute('update scene_candidate_jobs set available_at_epoch=0')
    job=store.claim_scene_candidate('gate',lease_owner='test')
    result=confirmation_result()
    q={'scene_confirmation':True,'scene_seed_sample_ids':job['seed_sample_ids'],
       'scene_candidate_id':job['id'],'scene_candidate_lease_owner':'test','scene_candidate_lease_token':job['lease_token'],
       'detection_intent_id':'verification:'+job['id']}
    outcome=processor(store,result,tmp_path).refine('scene/confirmation','',datetime.fromtimestamp(1000,timezone.utc),q,existing_event_id=None)
    assert outcome.event_id is not None
    incident=store.scene_incident(event_id=outcome.event_id)
    assert incident['establishment']['status']=='established'
    assert any(item['kind']=='changed_position' for item in incident['activity'])
    assert any(o['frame_source']=='live_discovery' for s in incident['scene_objects'] for o in s['observations'])
    assert not any(a['eligible'] for a in incident['alert_decisions'])
    before=incident['episodes'][0]['last_activity_at']
    store.record_scene_observations(outcome.event_id,[detection(110,confidence=.99,captured_at_epoch=1030)])
    assert store.scene_incident(event_id=outcome.event_id)['episodes'][0]['last_activity_at']==before
    assert store.finish_scene_candidate(job['id'],lease_owner='test',lease_token=job['lease_token'],decision_id=outcome.scene_activity_decision_id)
    assert store.scene_observation_review(job['id'])['status']=='established'
    assert store.scene_observation_review(job['id'])['review_images'][0]['source']=='recorded_main'


def test_restart_after_admission_recovers_without_inference_or_duplicate_event(tmp_path):
    from tests.test_motion_incidents import _service
    from survng.app.motion_pipeline.decision_handler import MotionDecisionOutcome
    store=EventStore(tmp_path); acquire(store,tmp_path)
    with store._connect() as conn:
        conn.execute('update scene_candidate_jobs set available_at_epoch=0')
    job=store.claim_scene_candidate('gate',lease_owner='lost-worker')
    q={'scene_confirmation':True,'scene_seed_sample_ids':job['seed_sample_ids'],
       'scene_candidate_id':job['id'],'scene_candidate_lease_owner':'lost-worker','scene_candidate_lease_token':job['lease_token'],
       'detection_intent_id':'verification:'+job['id']+':1'}
    outcome=processor(store,confirmation_result(),tmp_path).refine('scene/confirmation','',datetime.fromtimestamp(1000,timezone.utc),q,existing_event_id=None)
    with store._connect() as conn:
        conn.execute('update scene_candidate_jobs set lease_expires_at_epoch=0')
    restarted=EventStore(tmp_path)
    service,decision= _service(MotionDecisionOutcome(None,'',False),refinement_store=restarted)
    service.scene_analysis_enabled=lambda:True
    assert service._run_scene_candidate()
    decision.refine.assert_not_called()
    assert restarted.scene_candidate_admission(job['id'],1)['id']==outcome.event_id
    assert restarted.scene_observation_review(job['id'])['status']=='established'
    with restarted._connect() as conn:
        assert conn.execute('select count(*) from events').fetchone()[0]==1
        assert conn.execute('select state from scene_candidate_jobs').fetchone()[0]=='complete'


def test_coalesced_generation_admits_later_evidence_without_identity_collision(tmp_path):
    from tests.test_motion_incidents import _service
    from survng.app.motion_pipeline.decision_handler import MotionDecisionOutcome
    store=EventStore(tmp_path); acquire(store,tmp_path)
    with store._connect() as conn:
        conn.execute('update scene_candidate_jobs set available_at_epoch=0')
    job=store.claim_scene_candidate('gate',lease_owner='first')
    import time
    store.acquire_scene_sample(sample_id='later-context',camera_id='gate',captured_epoch=1003,source='live_discovery',status='complete',observations=[detection(80)],
        request_confirmation={'start_epoch':998,'end_epoch':1008,'deadline_epoch':time.time()+300})
    q={'scene_confirmation':True,'scene_seed_sample_ids':job['seed_sample_ids'],
       'scene_candidate_id':job['id'],'scene_candidate_lease_owner':'first','scene_candidate_lease_token':job['lease_token'],
       'detection_intent_id':'scene-confirmation:'+job['id']+':1'}
    outcome=processor(store,confirmation_result(),tmp_path).refine('scene/confirmation','',datetime.fromtimestamp(1000,timezone.utc),q,existing_event_id=None)
    assert store.finish_scene_candidate(job['id'],lease_owner='first',lease_token=job['lease_token'],decision_id=outcome.scene_activity_decision_id)
    service,_= _service(MotionDecisionOutcome(None,'',False),refinement_store=store)
    service.scene_analysis_enabled=lambda:True
    service.decision_processor=processor(store,confirmation_result(),tmp_path)
    assert service._run_scene_candidate()
    second=store.scene_candidate_admission(job['id'],2)
    assert second is not None and second['id']!=outcome.event_id
    assert store.scene_incident(event_id=second['id'])['incident_id']==store.scene_incident(event_id=outcome.event_id)['incident_id']




@pytest.mark.parametrize('legacy_sample_ids', [False, True])
def test_reanalysis_of_same_frame_retains_new_detector_geometry(tmp_path, legacy_sample_ids):
    store=EventStore(tmp_path)
    first=confirmation_result()
    event=store.add_event('gate','motion',created_at=datetime.fromtimestamp(1000,timezone.utc).isoformat(),objects_json=json.dumps(first.objects))
    observations=[scene_observation(detection(x+1),captured_at_epoch=1000+t,frame_source='recorded_main',scene_track_key='physical-person')
                  for t,x in [(0,20),(1,40),(2,60)]]
    frames=[_RecordedDetectionSample(t,picture(x),[detection(x+1)],'main.mp4',requested_offset=t,exact_timestamp=True)
            for t,x in [(0,20),(1,40),(2,60)]]
    samples=_scene_sample_records(frames,observations,1000,'gate',(0,1,2))
    if legacy_sample_ids:
        originals=next(item['samples'] for item in first.objects if item.get('status')=='scene_observations')
        for sample, original in zip(samples, originals):
            sample['id']=original['id']
    add_recorded_looks(store,event['id'],observations,samples)
    with store._connect() as conn:
        boxes=[json.loads(r[0])['box']['x1'] for r in conn.execute("select payload_json from acquired_observations where camera_id='gate'")]
        counts=tuple(conn.execute(f'select count(*) from {table}').fetchone()[0]
                     for table in ('acquired_samples','acquired_observations','scene_observations'))
        assert conn.execute("select count(distinct object_id) from scene_observations where track_key=?",
                            (f"{event['id']}:physical-person",)).fetchone()[0]==1
    assert {20,21,40,41,60,61} <= set(boxes)
    add_recorded_looks(store,event['id'],observations,samples)
    with store._connect() as conn:
        assert counts==tuple(conn.execute(f'select count(*) from {table}').fetchone()[0]
                             for table in ('acquired_samples','acquired_observations','scene_observations'))
        assert conn.execute('pragma foreign_key_check').fetchall()==[]


def test_context_projection_preserves_acquired_observation_timestamp(tmp_path):
    store=EventStore(tmp_path)
    capture=1790613107.0975204
    observed_at=round(capture,6)
    observation=scene_observation(detection(),captured_at_epoch=observed_at,frame_source='live_discovery')
    sample=store.acquire_scene_sample(sample_id='original-capture',camera_id='gate',captured_epoch=capture,
        source='live_discovery',status='complete',observations=[observation])
    event=store.add_event('gate','motion',created_at=datetime.fromtimestamp(capture-1,timezone.utc).isoformat())
    store.associate_scene_samples([sample['id']])
    with store._connect() as conn:
        retained=conn.execute('select source_observation_id,captured_epoch from scene_observations where event_id=?',
                              (event['id'],)).fetchall()
        assert [(r[0],r[1]) for r in retained]==[(sample['observation_ids'][0],observed_at)]
        assert conn.execute('pragma foreign_key_check').fetchall()==[]


def test_context_projection_is_paged_by_a_durable_obligation(tmp_path, monkeypatch):
    store = EventStore(tmp_path)
    for index in range(205):
        store.acquire_scene_sample(
            sample_id=f"context-{index:03d}", camera_id="gate",
            captured_epoch=1000, source="live_discovery", status="complete",
            observations=[],
        )
    event = store.add_event(
        "gate", "motion",
        created_at=datetime.fromtimestamp(1000, timezone.utc).isoformat(),
        objects_json=json.dumps([detection(confidence=.8, incident_eligible=True)]),
    )
    incident = store.scene_incident(event_id=event["id"])
    episode_id = incident["episodes"][0]["id"]
    with store._connect() as connection:
        self_count = connection.execute(
            "select count(*) from acquired_sample_episodes where episode_id=?", (episode_id,),
        ).fetchone()[0]
        jobs = connection.execute("select count(*) from scene_context_projection_jobs").fetchone()[0]
    assert self_count == 200
    assert jobs == 1

    statements = []
    conn = store._connect()
    conn.set_trace_callback(statements.append)
    with monkeypatch.context() as trace:
        trace.setattr(store, "_connect", lambda: conn)
        assert store.project_pending_scene_context() > 0
    assert sum("into acquired_sample_episodes" in sql for sql in statements) == 1
    assert sum("into acquired_sample_events" in sql for sql in statements) == 1
    with store._connect() as connection:
        assert connection.execute(
            "select count(*) from acquired_sample_episodes where episode_id=?", (episode_id,),
        ).fetchone()[0] == 206
        assert connection.execute("select count(*) from scene_context_projection_jobs").fetchone()[0] == 0
        assert connection.execute("select count(*) from acquired_sample_events where event_id=?",
                                  (event["id"],)).fetchone()[0] == 206


def test_context_batch_projects_only_new_links_once_in_input_order(tmp_path, monkeypatch):
    store = EventStore(tmp_path)
    event = store.add_event("gate", "motion", created_at=datetime.fromtimestamp(1000, timezone.utc).isoformat())
    samples = [
        store.acquire_scene_sample(sample_id=key, camera_id="gate", captured_epoch=at,
                                   source="live_discovery", status="complete", observations=[detection(x=x)])
        for key, at, x in [("old", 1001, 10), ("z", 1002, 50), ("a", 1003, 90)]
    ]
    store.associate_scene_samples(["old"])
    projected = []

    def capture(conn, row, **kwargs):
        projected.extend(item["box"]["x1"] for item in kwargs["objects"][0]["observations"])

    monkeypatch.setattr(store, "_scene_project", capture)
    with store._connect() as conn:
        episode = conn.execute("select * from scene_episodes").fetchone()
        page = [samples[1], samples[0], samples[1], samples[2]]
        assert store._project_acquired_context(conn, episode, event, page)
        assert not store._project_acquired_context(conn, episode, event, page)
        assert projected == [50, 90]
        assert not conn.execute("pragma foreign_key_check").fetchall()


def test_failed_reanalysis_preserves_original_successful_observations(tmp_path):
    store=EventStore(tmp_path)
    first=confirmation_result()
    event=store.add_event('gate','motion',created_at=datetime.fromtimestamp(1000,timezone.utc).isoformat(),
                          objects_json=json.dumps(first.objects))
    failed=_scene_sample_records([_RecordedDetectionSample(0,None,[],'main.mp4',requested_offset=0)],
                                 [],1000,'gate',(0,))
    add_recorded_looks(store,event['id'],[],failed)
    with store._connect() as conn:
        assert conn.execute('select count(*) from acquired_observations where camera_id=?',('gate',)).fetchone()[0]==3
        assert conn.execute('select status from acquired_samples where id=?',(failed[0]['id'],)).fetchone()[0]=='failed'
        assert conn.execute('pragma foreign_key_check').fetchall()==[]


@pytest.mark.parametrize("local,background", [(0.082738, 0.072881), (0.085119, 0.079609)])
def test_confirmation_with_background_level_change_keeps_evidence_without_incident(tmp_path, local, background):
    from tests.test_scene_zone_admission import policy, zone

    store = EventStore(tmp_path)
    result = confirmation_result()
    batch = next(item for item in result.objects if item.get("status") == "scene_observations")
    for sample in batch["samples"]:
        for witness in sample["metadata"]["activity_witnesses"]:
            witness.update(kind="localized_motion", witness_version=1,
                           local_change_fraction=local, background_change_fraction=background,
                           normalized_displacement=0.0007)
        for observation in sample["observations"]:
            observation.update(activity_role="indeterminate", confidence=0.93)
    published = []
    decision = processor(store, result, tmp_path)
    decision.event_callback = lambda kind, payload: published.append(kind)
    outcome = decision.refine(
        "scene/confirmation", "", datetime.fromtimestamp(1000, timezone.utc),
        {"scene_confirmation": True,
         "establishment_zone_policy": policy(zone("Entry", "incident", 0, 1), confidence_threshold=0.7)},
        existing_event_id=None,
    )
    assert outcome.event_id is None
    assert outcome.rejection_reason == "scene_activity_unsupported"
    assert "zone_occupancy_source" not in published
    with store._connect() as conn:
        assert conn.execute("select count(*) from acquired_observations").fetchone()[0] == 3
        assert conn.execute("select count(*) from scene_incidents").fetchone()[0] == 0
        assert conn.execute("select count(*) from scene_notification_outbox").fetchone()[0] == 0
    restarted = EventStore(tmp_path)
    with restarted._connect() as conn:
        assert conn.execute("select count(*) from scene_incidents").fetchone()[0] == 0


# --- Camera notice policy: a notice is a reason to look, not an incident. ---

from survng.app.scene_zone_admission import evaluate_scene_establishment

GENERIC_NOTICE = {"version": 1, "trigger_class": "generic_camera", "motion_validated": True}
PERSON_NOTICE = {"version": 1, "trigger_class": "semantic_camera",
                 "categories": ["person"], "compatible_labels": ["person"]}
ANIMAL_NOTICE = {"version": 1, "trigger_class": "semantic_camera",
                 "categories": ["animal"], "compatible_labels": ["dog", "cat"]}
VEHICLE_NOTICE = {"version": 1, "trigger_class": "semantic_camera",
                  "categories": ["vehicle"], "compatible_labels": ["car", "truck"]}


def one_look(label="person", *, consensus=False, eligible=None, reasons=None, confidence=.92, x=20, y2=70, **extra):
    """One frame, one box: no multi-frame physical witness."""
    payload = {"id": "look-0", "label": label, "confidence": confidence,
               "box": {"x1": x, "y1": y2 - 50, "x2": x + 20, "y2": y2},
               "detection_frame_width": 160, "detection_frame_height": 100, "captured_at_epoch": 1000.5,
               "temporal_consensus": consensus,
               "incident_eligible": consensus if eligible is None else eligible, **extra}
    if reasons is not None:
        payload["incident_ineligible_reasons"] = reasons
    return [{"id": "sample-0", "camera_id": "gate", "captured_epoch": 1000.5, "status": "complete",
             "observations": [payload], "metadata": {"frame_width": 160, "frame_height": 100}}]


def camera_notice(admission):
    return {"source": "camera", "epoch": 1000.0, "features": {}, "camera_admission": admission}


def test_generic_notice_alone_or_with_one_unconfirmed_person_does_not_establish():
    empty = [{"id": "s", "camera_id": "gate", "captured_epoch": 1000, "status": "complete", "observations": [], "metadata": {}}]
    alone = evaluate_scene_establishment(empty, policy=None, notice=camera_notice(GENERIC_NOTICE))
    assert alone["status"] == "unsupported"
    assert alone["reason"] == "camera_notice_unconfirmed"
    single = evaluate_scene_establishment(
        one_look(consensus=False, eligible=False, reasons=["temporal_unconfirmed"]),
        policy=None, notice=camera_notice(GENERIC_NOTICE))
    assert single["status"] == "unsupported"
    assert single["reason"] == "camera_notice_unconfirmed"
    assert single["camera_notice_admission"]["observations"] == [
        {"observation_id": "look-0", "admitted": False, "reason": "temporal_unconfirmed"}]
    # Legacy notices without a recorded policy keep their behavior.
    legacy = evaluate_scene_establishment(empty, policy=None, notice={"source": "camera", "epoch": 1000.0})
    assert legacy["reason"] == "admitted_camera_notice"


def test_generic_notice_is_established_by_a_temporally_confirmed_object():
    decision = evaluate_scene_establishment(one_look(consensus=True), policy=None, notice=camera_notice(GENERIC_NOTICE))
    assert decision["status"] == "supported"
    assert decision["reason"] == "verified_camera_notice"
    assert decision["evidence_kind"] == "temporally_confirmed_object"
    assert decision["supporting_observation_ids"] == ["look-0"]


@pytest.mark.parametrize("zoned", [False, True])
def test_generic_notice_keeps_late_support_without_advancing_activity(zoned):
    from tests.test_scene_zone_admission import restricting

    policy = restricting() if zoned else None
    notice = camera_notice(GENERIC_NOTICE)

    def sighting(key, at):
        sample = one_look("car", consensus=True, id=key, captured_at_epoch=at)[0]
        return {**sample, "id": f"sample-{key}", "captured_epoch": at}

    late = sighting("late", 1010.001)
    both = evaluate_scene_establishment([sighting("early", 1010), late], policy=policy, notice=notice)
    assert both["reason"] == "verified_camera_notice"
    assert both["activity_epoch"] == 1010
    assert both["supporting_observation_ids"] == ["early", "late"]
    only_late = evaluate_scene_establishment([late], policy=policy, notice=notice)
    assert only_late["reason"] == "verified_camera_notice"
    assert only_late["supporting_observation_ids"] == ["late"]
    assert only_late["start_epoch"] == only_late["activity_epoch"] == 1000
    late["observations"][0].pop("captured_at_epoch")
    undated = evaluate_scene_establishment([late], policy=policy, notice=notice)
    assert undated["start_epoch"] == undated["activity_epoch"] == 1000


def test_generic_notice_without_a_usable_clock_still_uses_the_observation_time():
    notice = {**camera_notice(GENERIC_NOTICE), "epoch": 10**400}
    decision = evaluate_scene_establishment(one_look(consensus=True), notice=notice)
    assert decision["activity_epoch"] == 1000.5


@pytest.mark.parametrize(("admission", "label"), [
    (PERSON_NOTICE, "person"), (VEHICLE_NOTICE, "truck"), (ANIMAL_NOTICE, "dog"),
])
def test_semantic_notice_confirms_one_compatible_eligible_detection(admission, label):
    decision = evaluate_scene_establishment(
        one_look(label, consensus=False, eligible=False, reasons=["temporal_unconfirmed"]),
        policy=None, notice=camera_notice(admission))
    assert decision["status"] == "supported"
    assert decision["reason"] == "semantic_camera_notice_confirmed"
    assert decision["evidence_kind"] == "camera_semantic_confirmed_object"
    assert decision["supporting_observation_ids"] == ["look-0"]


@pytest.mark.parametrize(("admission", "samples", "reason"), [
    (ANIMAL_NOTICE, one_look("person", eligible=True), "semantic_category_mismatch"),
    (PERSON_NOTICE, one_look("car", eligible=True), "semantic_category_mismatch"),
    (PERSON_NOTICE, one_look("person", eligible=False, reasons=["outside_incident_zone"]), "semantic_notice_unconfirmed"),
    (PERSON_NOTICE, one_look("person", eligible=False), "semantic_notice_unconfirmed"),
    (PERSON_NOTICE, one_look("person", eligible=True, auxiliary_detection=True), "semantic_notice_unconfirmed"),
    (PERSON_NOTICE, one_look("person", eligible=True, captured_at_epoch=1030.0), "semantic_notice_unconfirmed"),
    (PERSON_NOTICE, [{"id": "s", "camera_id": "gate", "captured_epoch": 1000, "status": "complete",
                      "observations": [], "metadata": {}}], "semantic_notice_unconfirmed"),
])
def test_semantic_notice_without_compatible_eligible_evidence_is_retained_only(admission, samples, reason):
    decision = evaluate_scene_establishment(samples, policy=None, notice=camera_notice(admission))
    assert decision["status"] == "unsupported"
    assert decision["reason"] == reason


def test_semantic_notice_still_honors_confidence_zones_and_ignore_zones():
    from tests.test_scene_zone_admission import policy, restricting, zone
    weak = evaluate_scene_establishment(one_look(confidence=.3, eligible=True),
                                        policy={"confidence_threshold": .5}, notice=camera_notice(PERSON_NOTICE))
    assert weak["status"] == "unsupported"
    # Ignore zone covers the top half; the box's foot sits at y=40 (ignored).
    ignored = evaluate_scene_establishment(one_look(y2=40, eligible=True), policy=restricting(),
                                           notice=camera_notice(PERSON_NOTICE))
    assert ignored["status"] == "unsupported"
    assert ignored["reason"] == "ignored_zone"
    outside = evaluate_scene_establishment(one_look(y2=40, eligible=True),
                                           policy=policy(zone("Yard", "incident", .5, 1)),
                                           notice=camera_notice(PERSON_NOTICE))
    assert outside["status"] == "unsupported"
    assert outside["reason"] == "outside_incident_zone"
    in_zone = evaluate_scene_establishment(one_look(y2=90, eligible=True), policy=restricting(),
                                           notice=camera_notice(PERSON_NOTICE))
    assert in_zone["status"] == "supported"
    assert in_zone["reason"] == "semantic_camera_notice_confirmed"
    assert in_zone["zone_interpretation"]["reason"] == "incident_zone"
    # A zone-eligible generic notice still needs temporal consensus.
    generic = evaluate_scene_establishment(one_look(y2=90, eligible=True), policy=restricting(),
                                           notice=camera_notice(GENERIC_NOTICE))
    assert generic["status"] == "unsupported"
    assert generic["reason"] == "camera_notice_unconfirmed"


@pytest.mark.parametrize(("label", "admission"), [("cat", ANIMAL_NOTICE), ("car", VEHICLE_NOTICE)])
def test_unaligned_semantic_notice_requires_full_frame_policy(label, admission):
    from tests.test_scene_zone_admission import policy, zone

    # Replay a single historically eligible observation with an apparent zone match.
    samples = one_look(label, eligible=True, frame_source="live_fallback", frame_geometry_trusted=False)
    yard = zone("Yard", "incident", .5, 1)
    notice = camera_notice(admission)
    required = evaluate_scene_establishment(samples, policy=policy(yard), notice=notice)
    assert required["status"] == "unsupported"
    assert required["reason"] == "insufficient_spatial_evidence"
    optional = evaluate_scene_establishment(samples, policy=policy(yard, require=False), notice=notice)
    assert optional["status"] == "supported"
    assert optional["zone_interpretation"]["reason"] == "full_frame"
    assert optional["zone_interpretation"]["observations"][0]["zones"] == []


def test_generic_motion_regions_need_validated_motion_to_place_a_notice():
    from tests.test_scene_zone_admission import restricting
    empty = [{"id": "s", "camera_id": "gate", "captured_epoch": 1000, "status": "complete", "observations": [], "metadata": {}}]
    regions = {"motion_regions": [[0.3, 0.6, 0.5, 0.9]]}
    validated = evaluate_scene_establishment(
        empty, policy=restricting(), notice={**camera_notice(GENERIC_NOTICE), "features": regions})
    assert validated["reason"] == "eligible_zone_motion"
    rejected = evaluate_scene_establishment(
        empty, policy=restricting(),
        notice={**camera_notice({**GENERIC_NOTICE, "motion_validated": False}), "features": regions})
    assert rejected["status"] == "unsupported"


def _notice_detection(consensus, *, x=20):
    detected = {"label": "person", "confidence": .95, "temporal_candidate_threshold": .25,
                "detection_frame_width": 160, "detection_frame_height": 100,
                "box": {"x1": x, "y1": 20, "x2": x + 20, "y2": 70},
                "temporal_consensus": consensus, "incident_eligible": consensus,
                "incident_ineligible_reasons": [] if consensus else ["temporal_unconfirmed"]}
    observation = scene_observation(detected, captured_at_epoch=1000.5, frame_source="recorded_main")
    return RecordedDetectionResult(frame=picture(x), objects=[detected, {"status": "scene_observations", "observations": [observation]}],
                                   recording_path="", timings_ms={}, frame_captured_at_epoch=1000.5, frame_source="recorded_main")


@pytest.mark.parametrize("measured", [False, True])
def test_later_looks_extend_for_measured_activity_but_not_repeated_presence(tmp_path, measured):
    store = EventStore(tmp_path)
    at = datetime.fromtimestamp(1000, timezone.utc)
    qualification = {"trigger_source": "camera", "features": {}, "camera_notice_admission": dict(GENERIC_NOTICE)}
    event = processor(store, _notice_detection(True), tmp_path).handle(
        "tns1:RuleEngine/CellMotionDetector/Motion", '<tt:SimpleItem Name="IsMotion" Value="true"/>', at, qualification)
    positions = [(1043, 20), (1044, 60)] if measured else [(1044, 20)]
    observations = [{**_notice_detection(True, x=x).objects[0], "captured_at_epoch": seen_at,
                     "frame_source": "recorded_main"} for seen_at, x in positions]
    frames = [_RecordedDetectionSample(item["captured_at_epoch"], picture(item["box"]["x1"]), [item], "main.mp4",
                                       exact_timestamp=True) for item in observations]
    add_recorded_looks(store, event.event_id, observations, _scene_sample_records(frames, observations, 0, "gate"))
    with store._connect() as conn:
        activity = conn.execute("select max(last_activity_epoch) from scene_episodes").fetchone()[0]
        assert activity == (1044 if measured else 1000.5)
        assert conn.execute("select 1 from acquired_observations where captured_epoch=1044").fetchone()


def test_generic_notice_event_is_retained_then_promoted_by_temporal_confirmation(tmp_path):
    store = EventStore(tmp_path)
    at = datetime.fromtimestamp(1000, timezone.utc)
    qualification = {"trigger_source": "camera", "features": {}, "camera_notice_admission": dict(GENERIC_NOTICE)}
    first = processor(store, _notice_detection(False), tmp_path).handle(
        "tns1:RuleEngine/CellMotionDetector/Motion", '<tt:SimpleItem Name="IsMotion" Value="true"/>', at, dict(qualification))
    # The raw notice and its observation are retained for review.
    assert first.event_id is not None
    event = store.get(first.event_id)
    assert event["topic"] == "tns1:RuleEngine/CellMotionDetector/Motion"
    stored_qualification = next(item["motion_qualification"] for item in json.loads(event["objects_json"])
                                if item.get("status") == "motion_qualification")
    assert stored_qualification["camera_notice_admission"] == GENERIC_NOTICE
    with store._connect() as conn:
        assert conn.execute("select count(*) from scene_incidents").fetchone()[0] == 0
        assert conn.execute("select count(*) from acquired_observations").fetchone()[0] >= 1
    # A restart re-reads the persisted policy and still does not establish.
    assert EventStore(tmp_path).scene_incident(event_id=first.event_id) is None

    refined = processor(store, _notice_detection(True, x=40), tmp_path).refine(
        "tns1:RuleEngine/CellMotionDetector/Motion", "", at, dict(qualification), existing_event_id=first.event_id)
    assert refined.event_id == first.event_id
    incident = store.scene_incident(event_id=first.event_id)
    assert incident is not None
    assert incident["establishment"]["status"] == "established"


@pytest.mark.parametrize("analyzed", [False, True])
@pytest.mark.parametrize("association", [False, True])
def test_context_lookup_preserves_matches_and_bounds_work_across_history(tmp_path, monkeypatch, analyzed, association):
    store = EventStore(tmp_path)
    # Exercise the upgrade path with populated history on both sides of the
    # samples, including a long episode reaching back across the search window.
    with store._connect() as conn:
        conn.execute("drop index scene_long_episode_camera")
        conn.executemany(
            "insert into scene_incidents(id,start_epoch,end_epoch,state) values(?,0,0,?)",
            [("visible", "active"), ("hidden", "unconfirmed")],
        )
        records = [
            (str(n), "visible", "gate", n * 100, n * 100, n * 100, "{}", 0)
            for n in range(5000)
        ]
        records.extend([
            ("long", "visible", "gate", 50, 400000, 400000, "{}", 0),
            ("hidden", "hidden", "gate", 100, 400000, 400000, "{}", 0),
            ("locked", "visible", "gate", 100, 400000, 400000, "{}", 1),
            ("other", "visible", "yard", 100, 400000, 400000, "{}", 0),
            ("tie", "visible", "gate", 400000, 400000, 400000, "{}", 0),
        ])
        conn.executemany("insert into scene_episodes values(?,?,?,?,?,?,?,?)", records)

    store = EventStore(tmp_path)
    captures = (499900, 400045, 400045.001, 100, 400000, 49.999)
    for captured in captures:
        store.acquire_scene_sample(sample_id=str(captured), camera_id="gate", captured_epoch=captured,
                                   source="live_discovery", status="complete", observations=[])
    observed = []
    with store._connect() as conn:
        if analyzed:
            conn.execute("analyze")
        original = type(conn).profiled_fetchall

        def measure(connection, label, sql, parameters):
            instructions = 0

            def tick():
                nonlocal instructions
                instructions += 100
                return 0

            connection.set_progress_handler(tick, 100)
            try:
                matches = original(connection, label, sql, parameters)
            finally:
                connection.set_progress_handler(None, 0)
            observed.append((label, [row["id"] for row in matches], instructions))
            return matches

        monkeypatch.setattr(type(conn), "profiled_fetchall", measure)
        for captured in captures:
            observed.clear()
            expected = [row[0] for row in conn.execute(
                "select p.id from scene_episodes p join scene_incidents i on i.id=p.incident_id "
                "where p.camera_id='gate' and p.start_epoch<=? and p.last_activity_epoch+45>=? "
                "and (? or p.boundary_locked=0) and i.state!='unconfirmed' "
                "order by p.start_epoch,p.end_epoch,p.rowid", (captured, captured, association),
            )]
            if association:
                store.associate_scene_samples([str(captured)])
            else:
                store._attach_open_episode_context(conn, {"camera_id": "gate"}, [{"captured_epoch": captured}])
            [(label, actual, instructions)] = observed
            assert label == ("association_lookup" if association else "episode_lookup")
            assert actual == expected
            assert instructions < 3000  # A historical prefix or future suffix scan exceeds this.


def test_association_reads_samples_in_bounded_pages(tmp_path, monkeypatch):
    store = EventStore(tmp_path)
    for key in ("first", "last"):
        store.acquire_scene_sample(sample_id=key, camera_id="gate", captured_epoch=1000,
                                   source="live_discovery", status="complete", observations=[])
    statements = []
    conn = store._connect()
    conn.set_trace_callback(statements.append)
    monkeypatch.setattr(store, "_connect", lambda: conn)
    ids = ["first", "first", *(f"missing-{i}" for i in range(198)), "last"]
    assert store.associate_scene_samples(iter(ids)) == []
    reads = [sql for sql in statements if "from acquired_samples where id" in sql.lower()]
    assert len(reads) == 2
    assert "'first'" in reads[0] and "'last'" in reads[1]


def test_association_preserves_overlap_owner_and_rechecks_bounds_for_each_sample(tmp_path):
    store = EventStore(tmp_path)
    anchors = [store.add_event("gate", "motion", created_at=datetime.fromtimestamp(at, timezone.utc).isoformat())
               for at in (1000, 3000)]
    incidents = [store.scene_incident(event_id=event["id"]) for event in anchors]
    older, newer = [incident["episodes"][0]["id"] for incident in incidents]
    with store._connect() as conn:
        conn.execute("update scene_episodes set last_activity_epoch=3000,end_epoch=3000,boundary_locked=1 "
                     "where id=?", (older,))

    # Projecting the observation at 2990 moves the newer episode's start.
    # The next input at 2995 can then attach to both episodes.
    observation = scene_observation(detection(), captured_at_epoch=2990, frame_source="live_discovery")
    first = store.acquire_scene_sample(sample_id="first", camera_id="gate", captured_epoch=3001,
                                       source="live_discovery", status="complete", observations=[observation])
    store.acquire_scene_sample(sample_id="second", camera_id="gate", captured_epoch=2995,
                               source="live_discovery", status="complete", observations=[])
    # An earlier attempt to attach "second" only reaches the older episode.
    # Keep the duplicate in input order, but fetch its payload just once.
    updates = store.associate_scene_samples(iter(["second", "missing", "first", "second"]))
    assert [(u["incident_id"], u["event_id"], u["camera_id"]) for u in updates] == [
        (incident["incident_id"], event["id"], "gate") for incident, event in zip(incidents, anchors)
    ]
    with store._connect() as conn:
        source_id = first["observation_ids"][0]
        owners = dict(conn.execute("select episode_id,id from scene_observations where source_observation_id=?",
                                   (source_id,)))
        assert set(owners) == {older, newer}
        assert owners[older] == source_id and owners[newer] != source_id
        links = set(map(tuple, conn.execute("select sample_id,episode_id from acquired_sample_episodes "
                                           "where sample_id in ('first','second')")))
        assert links == {(sample, episode) for sample in ("first", "second") for episode in (older, newer)}
    assert store.associate_scene_samples(["first", "second"]) == []
    for update in updates:
        assert store.scene_incident(event_id=update["event_id"])["revision"] == update["revision"]


def test_early_scene_verification_respects_custom_class_and_security_priority(tmp_path, monkeypatch):
    from tests.test_motion_incidents import _service
    from tests.test_scene_zone_admission import policy, zone

    store = EventStore(tmp_path)
    now = 1000
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("time.monotonic", lambda: now)
    label = "delivery_cart"
    zones = policy(zone("Yard", "incident", 0, 1, classes=[label]))
    seed = detection(label=label, confidence=.9, frame_geometry_trusted=False)
    live = RecordedDetectionResult(picture(), [seed], "", {}, frame_captured_at_epoch=now, frame_source="live_discovery")
    outcome = processor(store, live, tmp_path).refine(
        "scene/discovery", "", datetime.fromtimestamp(now, timezone.utc),
        {"scene_discovery": True, "establishment_zone_policy": zones}, existing_event_id=None,
    )
    service, _ = _service(outcome, refinement_store=store)
    service.decision_processor = processor(store, confirmation_result(label), tmp_path)
    service.decision_processor.establishment_zone_policy = lambda: zones

    def competing_work(*args):
        service._security_work_pending.set()
        return True

    now = 1007
    service.scene_evidence_ready = competing_work
    assert not service._run_scene_candidate()
    assert service._security_work_pending.is_set()
    service._security_work_pending.clear()
    service.scene_evidence_ready = lambda *args: args == (1000, 990, 1005)
    now = 1010
    assert service._run_scene_candidate()
    assert len(store.list_scene_incidents()) == 1
    now = 1015
    assert not service._run_scene_candidate()


def test_early_scene_failure_keeps_original_due_time_then_normal_retry(tmp_path, monkeypatch):
    from tests.test_motion_incidents import _service

    store = EventStore(tmp_path)
    now = 1000
    monkeypatch.setattr("time.time", lambda: now)
    service, decision = _service(acquire(store, tmp_path), refinement_store=store)
    service.scene_evidence_ready = lambda *_: True
    decision.refine.side_effect = OSError("recording no longer readable")
    now = 1008
    assert service._run_scene_candidate()
    now = 1014
    assert not service._run_scene_candidate()
    now = 1015
    assert service._run_scene_candidate()
    now = 1029
    assert not service._run_scene_candidate()
    now = 1030
    assert service._run_scene_candidate()


def test_partial_early_window_cannot_finalize_even_with_supported_motion(tmp_path, monkeypatch):
    from tests.test_motion_incidents import _service

    now = 1000
    monkeypatch.setattr("time.time", lambda: now)
    store = EventStore(tmp_path)
    service, _ = _service(acquire(store, tmp_path), refinement_store=store)
    service.scene_evidence_ready = lambda *_: True
    partial = confirmation_result()
    partial.objects[-1]["samples"].extend(_scene_sample_records([], [], 1000, "gate", (5,)))
    service.decision_processor = processor(store, partial, tmp_path)
    now = 1008
    assert service._run_scene_candidate()
    assert not store.list_scene_incidents()
    with store._connect() as conn:
        assert conn.execute("select count(*) from scene_candidate_admissions").fetchone()[0] == 0
    now = 1015
    service.decision_processor = processor(store, confirmation_result(), tmp_path)
    assert service._run_scene_candidate()
    assert len(store.list_scene_incidents()) == 1


def test_durable_retry_preempts_running_early_verification(tmp_path, monkeypatch):
    from survng.app.evidence_work import check_evidence_cancellation
    from tests.test_motion_incidents import _service

    now = 1000
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("time.monotonic", lambda: now)
    store = EventStore(tmp_path)
    service, decision = _service(acquire(store, tmp_path), refinement_store=store)
    service.scene_evidence_ready = lambda *_: True
    store.enqueue_detection_job(job_id="retry", camera_id="gate", dedupe_key="retry", payload={}, available_at=1009)

    def refine(*args, **kwargs):
        nonlocal now
        check_evidence_cancellation()
        now = 1009
        check_evidence_cancellation()
        pytest.fail("verification continued past a due detection")

    decision.refine.side_effect = refine
    now = 1008
    assert service._run_scene_candidate()
    assert service._security_work_pending.is_set()
    with store._connect() as conn:
        row = conn.execute("select state, reason, available_at_epoch from scene_candidate_jobs").fetchone()
        assert tuple(row) == ("pending", "verification_preempted", 1015)


@pytest.mark.parametrize("extra_wake", [False, True])
def test_wait_for_next_scene_probe_preserves_other_deadlines(tmp_path, monkeypatch, extra_wake):
    from tests.test_motion_incidents import _service

    now = 1000
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("time.monotonic", lambda: now)
    store = EventStore(tmp_path)
    service, _ = _service(acquire(store, tmp_path), refinement_store=store)
    service.decision_processor = processor(store, confirmation_result(), tmp_path)
    probes = []

    def ready(*_):
        probes.append(now)
        return now >= 1006

    service.scene_evidence_ready = ready
    assert service._recovery_wait_seconds(None) == 5
    if extra_wake:
        now = 1004  # Another wake before the last required frame.
        assert not service._run_scene_candidate()
        assert not probes
        assert service._recovery_wait_seconds(None) == 2
    else:
        now += service._recovery_wait_seconds(None)
        assert not service._run_scene_candidate()
        assert service._recovery_wait_seconds(None) == 1
        assert service._recovery_wait_seconds(now + 20) == 5
        assert store.next_camera_work_delay_seconds("gate") == 10
        now = 1005.5  # A wake during the cooldown must not restart it.
        assert not service._run_scene_candidate()
        assert service._recovery_wait_seconds(None) == .5
    now += service._recovery_wait_seconds(None)
    assert service._run_scene_candidate()
    assert probes == ([1006] if extra_wake else [1005, 1006])
    assert len(store.list_scene_incidents()) == 1
    assert service._recovery_wait_seconds(None) == 5


def test_scene_polling_only_shortens_wait_for_fresh_candidates(tmp_path, monkeypatch):
    from tests.test_motion_incidents import _service

    now = 1000
    monkeypatch.setattr("time.time", lambda: now)
    store = EventStore(tmp_path)
    service, _ = _service(acquire(store, tmp_path), refinement_store=store)
    now = 1007
    assert service._recovery_wait_seconds(None) == 5
    service.scene_evidence_ready = lambda *_: False
    assert service._recovery_wait_seconds(None) == 1
    with store._connect() as conn:
        conn.execute("update scene_candidate_jobs set attempts=1")
        conn.commit()
        assert service._recovery_wait_seconds(None) == 5
        conn.execute("update scene_candidate_jobs set attempts=0, generation=2")
        conn.commit()
        assert service._recovery_wait_seconds(None) == 5
        conn.execute("update scene_candidate_jobs set generation=1, seed_sample_ids_json='[]'")
    assert not service._run_scene_candidate()
    assert service._recovery_wait_seconds(None) == 1
    store.enqueue_detection_job(job_id="retry", camera_id="gate", dedupe_key="retry", payload={}, available_at=now+.25)
    assert service._recovery_wait_seconds(None) == .25


@pytest.mark.parametrize("now", [1008, 1016])
def test_first_confirmation_runs_alongside_ordinary_jobs(tmp_path, monkeypatch, now):
    import threading
    from survng.app.evidence_work import admission_budget, check_evidence_cancellation, optional_evidence_work_active
    from survng.app.motion_pipeline.decision_handler import MotionDecisionOutcome
    from tests.test_motion_incidents import _service

    store = EventStore(tmp_path)
    monkeypatch.setattr("time.time", lambda: 1000)
    service, decision = _service(acquire(store, tmp_path), refinement_store=store)
    monkeypatch.setattr("time.time", lambda: now)
    service.scene_evidence_ready = lambda *_: True
    service._refinement_stop = threading.Event()
    verify = processor(store, confirmation_result(), tmp_path)
    started, processed, finished = (threading.Event() for _ in range(3))
    turns = []

    def refine(topic, *args, **kwargs):
        if topic == "scene/confirmation":
            started.set()
            assert processed.wait(3)
            assert not optional_evidence_work_active() and admission_budget() is not None
            check_evidence_cancellation()
            return verify.refine(topic, *args, **kwargs)
        turns.append(topic)
        assert started.wait(3)
        assert admission_budget() is None
        service._security_work_pending.set()
        if len(turns) == 2:
            processed.set()
            assert finished.wait(3)
        return MotionDecisionOutcome(None, "", False)

    def record(stage, *args):
        if stage == "verification":
            finished.set()
        if stage == "complete" and len(turns) == 2:
            service._refinement_stop.set()

    service._record_worker_stage = record
    decision.refine.side_effect = refine
    for key in ("one", "two"):
        store.enqueue_detection_job(job_id=key, camera_id="gate", dedupe_key=key, payload={
            "topic": "motion", "event_at": datetime.fromtimestamp(now, timezone.utc).isoformat(),
        })
    service._run_refinements_until_error()
    assert turns == ["motion", "motion"]
    assert decision.refine.call_count == 3
    assert finished.is_set() and service._confirmation is None
    assert len(store.list_scene_incidents()) == 1


def test_contention_retry_is_bounded_and_reverts_to_optional_work(tmp_path, monkeypatch):
    from survng.app.evidence_work import EvidenceWorkPreempted, optional_evidence_work_active
    from tests.test_motion_incidents import _service

    store = EventStore(tmp_path)
    now = 1000
    monkeypatch.setattr("time.time", lambda: now)
    service, decision = _service(acquire(store, tmp_path), refinement_store=store)
    priorities = []

    def busy(*args, **kwargs):
        priorities.append(optional_evidence_work_active())
        raise EvidenceWorkPreempted()

    decision.refine.side_effect = busy
    now = 1015
    assert service._run_scene_candidate()
    assert not service._run_scene_candidate()
    now = 1030
    assert service._run_scene_candidate()
    assert priorities == [False, False]
    now = 1031
    assert not service._run_scene_candidate()
    now = 1045
    assert not service._run_scene_candidate(priority_only=True)
    assert service._run_scene_candidate()
    assert priorities == [False, False, True]


def test_reserved_confirmation_still_cancels_on_stop(tmp_path, monkeypatch):
    import threading
    from survng.app.evidence_work import check_evidence_cancellation
    from tests.test_motion_incidents import _service

    store = EventStore(tmp_path)
    now = 1000
    monkeypatch.setattr("time.time", lambda: now)
    service, decision = _service(acquire(store, tmp_path), refinement_store=store)
    service._refinement_stop = threading.Event()

    def shutdown(*args, **kwargs):
        service._refinement_stop.set()
        check_evidence_cancellation()
        pytest.fail("verification continued past shutdown")

    decision.refine.side_effect = shutdown
    now = 1015
    assert service._run_scene_candidate(priority_only=True)
    decision.refine.assert_called_once()
    with store._connect() as conn:
        row = conn.execute("select state, reason, lease_owner from scene_candidate_jobs").fetchone()
        assert tuple(row) == ("pending", "verification_preempted", "")


@pytest.mark.parametrize("failure,now", [("claim", 1016), ("launch", 1016), ("launch", 1008)])
def test_confirmation_failure_cannot_strand_claimed_ordinary_job(tmp_path, monkeypatch, failure, now):
    import threading
    from survng.app.motion_pipeline.decision_handler import MotionDecisionOutcome
    from tests.test_motion_incidents import _service

    store = EventStore(tmp_path)
    monkeypatch.setattr("time.time", lambda: 1000)
    service, decision = _service(acquire(store, tmp_path), refinement_store=store)
    monkeypatch.setattr("time.time", lambda: now)
    service._refinement_stop = threading.Event()
    service.scene_evidence_ready = lambda *_: True
    store.enqueue_detection_job(job_id="ordinary", camera_id="gate", dedupe_key="ordinary", payload={
        "topic": "motion", "event_at": datetime.fromtimestamp(now, timezone.utc).isoformat(),
    })

    def fail(*args, **kwargs):
        raise RuntimeError(failure)

    def record(stage, *args):
        if stage == "complete":
            service._refinement_stop.set()

    service._record_worker_stage = record
    decision.refine.return_value = MotionDecisionOutcome(None, "", False)
    with monkeypatch.context() as patch:
        if failure == "claim":
            patch.setattr(store, "claim_scene_candidate", fail)
        else:
            patch.setattr(threading.Thread, "start", fail)
        service._run_refinements_until_error()
    assert service._refinement_failures == 1
    assert service._refinements_completed == 1
    assert not store.pending_detection_job_ids("gate")
    with store._connect() as conn:
        # Thread startup and unready probes spend no attempt and hold no lease.
        row = conn.execute("select state,lease_owner,available_at_epoch,attempts from scene_candidate_jobs").fetchone()
        assert tuple(row) == ("pending", "", 1015, 0)


def test_recording_gap_rechecks_index_without_replacing_evidence(tmp_path, monkeypatch, caplog):
    from tests.test_motion_incidents import _service
    from tests.test_recorded_object_detection import RecordedBatchPolicyTest

    now = 1000
    monkeypatch.setattr("time.time", lambda: now)
    store = EventStore(tmp_path)
    service, _ = _service(acquire(store, tmp_path), refinement_store=store)
    rows = [{"path": "19700101-001640.000000+0000-" + "a"*32 + "-000000000.mp4",
             "start_epoch": 1000, "end_epoch": 1010}]
    backend = RecordedBatchPolicyTest().backend(rows=rows)
    backend._detect_objects.side_effect = lambda *a, **kw: []
    service.decision_processor = processor(store, None, tmp_path)
    service.decision_processor.detection_provider = backend.detect
    caplog.set_level("INFO", logger="survng.app.motion_incidents")
    now = 1015
    assert service._run_scene_candidate()
    reads = backend._read_recorded_frames.call_count
    assert reads > 0
    now = 1030
    assert service._run_scene_candidate()
    assert backend._read_recorded_frames.call_count == reads
    assert "index_only=True reason=before_recording_start" in caplog.text
    with store._connect() as conn:
        job = conn.execute("select * from scene_candidate_jobs").fetchone()
        assert job["state"] == "pending" and job["deadline_epoch"] == 1300
        assert conn.execute("select count(*) from scene_activity_decisions where verdict='incomplete'").fetchone()[0] == 1
    assert not store.list_scene_incidents()
    # A late index entry reopens the whole check and can admit new activity.
    rows.append({"path": "prior.mp4", "start_epoch": 990, "end_epoch": 1000})
    read = backend.detect

    def recovered(at, qualification):
        result = read(at, qualification)
        assert result.sampling_failure is None and result.resume_at is None
        return confirmation_result()

    service.decision_processor.detection_provider = recovered
    now = 1045
    assert service._run_scene_candidate()
    assert backend._read_recorded_frames.call_count > reads
    assert len(store.list_scene_incidents()) == 1
    assert not service._run_scene_candidate()
