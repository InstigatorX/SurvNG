"""Track namespaces share subjects only when evidence and corrections permit it."""
import json
from datetime import datetime, timezone

import numpy as np
import pytest

from survng.app.appearance_index import AppearanceIndex
from survng.app.events import EventStore

BASE = 1800000000


def observation(second, key="recorded:R", x=10, source="recorded_main", **extra):
    return {"label": "person", "confidence": .9, "captured_at_epoch": BASE + second,
            "scene_track_key": key, "frame_source": source, "frame_timestamp_exact": True,
            "recording_path": "recordings/gate.mp4", "detection_frame_width": 100,
            "detection_frame_height": 100, "box": {"x1": x, "y1": 10, "x2": x + 20, "y2": 60}, **extra}


def add(store, observations, camera="gate"):
    return store.add_event(camera, "motion", created_at=datetime.fromtimestamp(BASE, timezone.utc).isoformat(),
                           objects_json=json.dumps([{"status": "scene_observations", "observations": observations}]))


def aliases(store):
    with store._connect() as conn:
        return {row["track_key"]: row["object_id"] for row in conn.execute("select * from scene_track_aliases")}


@pytest.mark.parametrize("tracking_source", ["recorded_main", "tracking"])
def test_recorded_and_preroll_tracking_fuse_stably(tmp_path, tracking_source):
    store = EventStore(tmp_path)
    event = add(store, [observation(t) for t in (0, 1, 2)])
    original = store.scene_incident(event_id=event["id"])["scene_objects"][0]["id"]
    batch = [observation(t, "tracking:T", source=tracking_source) for t in (-5, -4, 0, 3)]
    store.record_scene_observations(event["id"], batch)
    current = store.scene_incident(event_id=event["id"])
    assert len(current["scene_objects"]) == 1
    subject = current["scene_objects"][0]
    assert subject["id"] == original
    assert subject["first_seen_at"] == datetime.fromtimestamp(BASE - 5, timezone.utc).isoformat()
    assert subject["last_seen_at"] == datetime.fromtimestamp(BASE + 3, timezone.utc).isoformat()
    assert set(aliases(store).values()) == {original}
    store.record_scene_observations(event["id"], batch)
    assert store.scene_incident(event_id=event["id"])["revision"] == current["revision"]
    restarted = EventStore(tmp_path)
    assert restarted.scene_incident(event_id=event["id"]) == current
    assert set(aliases(restarted).values()) == {original}


def test_simultaneous_second_person_stays_distinct(tmp_path):
    store = EventStore(tmp_path)
    raw = [observation(t, key, x) for t in (0, 1, 2) for key, x in (("recorded:R", 10), ("recorded:S", 70))]
    event = add(store, raw)
    store.record_scene_observations(event["id"], [observation(t, "tracking:T") for t in (-5, -4, 0, 3)])
    assert len(store.scene_incident(event_id=event["id"])["scene_objects"]) == 2


def test_contradictory_simultaneous_history_blocks_tracker_switch_fusion(tmp_path):
    store = EventStore(tmp_path)
    event = add(store, [observation(t) for t in (0, 1, 2)])
    store.record_scene_observations(event["id"], [observation(-5, "tracking:T", 70), observation(0, "tracking:T", 70)])
    before = aliases(store)
    store.record_scene_observations(event["id"], [observation(1, "tracking:T"), observation(3, "tracking:T")])
    assert len(store.scene_incident(event_id=event["id"])["scene_objects"]) == 2
    assert aliases(store) == before


def test_imprecise_different_provenance_does_not_establish_shared_frame(tmp_path):
    store = EventStore(tmp_path)
    event = add(store, [observation(t) for t in (0, 1, 2)])
    # The track begins elsewhere, so only the frame at 0 could join the two.
    store.record_scene_observations(event["id"], [
        observation(t, "tracking:T", x, source="tracking", frame_timestamp_exact=False)
        for t, x in ((-5, 70), (0, 10))
    ])
    assert len(store.scene_incident(event_id=event["id"])["scene_objects"]) == 2


def test_label_correction_is_not_erased_by_shared_frame(tmp_path):
    store = EventStore(tmp_path)
    event = add(store, [observation(t) for t in (0, 1, 2)])
    current = store.scene_incident(event_id=event["id"])
    object_id = current["scene_objects"][0]["id"]
    store.correct_scene_incident(current["id"], current["revision"], {"operation": "label", "object_id": object_id, "label": "dog"})
    store.record_scene_observations(event["id"], [observation(t, "tracking:T") for t in (-5, -4, 0, 3)])
    current = store.scene_incident(event_id=event["id"])
    assert len(current["scene_objects"]) == 2
    assert next(item for item in current["scene_objects"] if item["id"] == object_id)["label"] == "dog"


def test_separated_observations_and_ambiguous_alias_survive_replay(tmp_path):
    store = EventStore(tmp_path)
    raw = [observation(t) for t in (0, 1, 2)]
    event = add(store, raw)
    current = store.scene_incident(event_id=event["id"])
    selected = current["scene_objects"][0]["observations"][1]["id"]
    separated = store.correct_scene_incident(current["id"], current["revision"], {"operation": "separate", "observation_ids": [selected]})
    assert not aliases(store)
    store.record_scene_observations(event["id"], raw)
    assert store.scene_incident(event_id=event["id"]) == separated
    assert not aliases(store)


def test_manual_association_remaps_aliases_and_future_frames(tmp_path):
    store = EventStore(tmp_path)
    event = add(store, [observation(0), observation(0, "recorded:S", 70)])
    current = store.scene_incident(event_id=event["id"])
    ids = [item["id"] for item in current["scene_objects"]]
    associated = store.correct_scene_incident(current["id"], current["revision"], {"operation": "associate", "object_ids": ids})
    assert set(aliases(store).values()) == {ids[0]}
    store.record_scene_observations(event["id"], [observation(3, "recorded:S", 70)])
    assert [item["id"] for item in store.scene_incident(event_id=event["id"])["scene_objects"]] == [associated["scene_objects"][0]["id"]]


def test_split_incident_remaps_cross_episode_subject_aliases(tmp_path):
    store = EventStore(tmp_path)
    left = add(store, [observation(0)])
    right = add(store, [observation(0, "recorded:S")], camera="drive")
    a, b = [store.scene_incident(event_id=e["id"]) for e in (left, right)]
    merged = store.correct_scene_incident(a["id"], a["revision"], {"operation": "merge", "incident_ids": [b["id"]], "expected_revisions": {b["id"]: b["revision"]}})
    ids = [item["id"] for item in merged["scene_objects"]]
    associated = store.correct_scene_incident(merged["id"], merged["revision"], {"operation": "associate", "object_ids": ids})
    selected = next(episode["id"] for episode in associated["episodes"] if episode["camera_id"] == "drive")
    store.correct_scene_incident(associated["id"], associated["revision"], {"operation": "split", "episode_ids": [selected]})
    right_scene = store.scene_incident(event_id=right["id"])
    right_object = right_scene["scene_objects"][0]["id"]
    assert aliases(store)[f"{right['id']}:recorded:S"] == right_object
    store.record_scene_observations(right["id"], [observation(3, "recorded:S")])
    assert len(store.scene_incident(event_id=right["id"])["scene_objects"]) == 1
    assert store.scene_incident(event_id=left["id"])["scene_objects"][0]["id"] != right_object


def test_fusion_remaps_appearance_subject_reference(tmp_path):
    store = EventStore(tmp_path)
    event = add(store, [observation(t) for t in (0, 1, 2)])
    original = store.scene_incident(event_id=event["id"])["scene_objects"][0]["id"]
    store.record_scene_observations(event["id"], [observation(-5, "tracking:T", 70)])
    current = store.scene_incident(event_id=event["id"])
    duplicate = next(item for item in current["scene_objects"] if item["id"] != original)
    index = AppearanceIndex(store.db_path)
    index.append_event(event["id"], "gate", [{"track_id": 100001, "label": "person", "model_kind": "person",
        "model_fingerprint": "test", "embedding": np.array([1., 0.]), "scene_object_id": duplicate["id"],
        "observation_id": duplicate["observations"][0]["id"]}])
    store.record_scene_observations(event["id"], [observation(0, "tracking:T")])
    current = store.scene_incident(event_id=event["id"])
    assert len(current["scene_objects"]) == 1
    assert index.scene_coverage(event["id"])[0] == {current["scene_objects"][0]["id"]}


def test_simultaneous_overlapping_people_are_not_temporal_matches(tmp_path):
    store = EventStore(tmp_path)
    event = add(store, [observation(0), observation(0, "recorded:S", x=12)])
    assert len(store.scene_incident(event_id=event["id"])["scene_objects"]) == 2


@pytest.mark.parametrize("difference", ["none", "timestamp", "geometry", "event"])
def test_missing_provenance_does_not_bridge_to_acquired_frames(tmp_path, difference):
    store = EventStore(tmp_path)
    legacy = observation(0)
    for key in ("scene_track_key", "frame_source", "frame_timestamp_exact", "recording_path", "captured_at_epoch"):
        legacy.pop(key)
    event = store.add_event("gate", "motion", created_at=datetime.fromtimestamp(BASE, timezone.utc).isoformat(),
                            objects_json=json.dumps([legacy]))
    tracked = observation(.005 if difference == "timestamp" else 0, "tracking:T",
                          x=10.1 if difference == "geometry" else 10, source="tracking")
    if difference == "event":
        add(store, [tracked])
    else:
        store.record_scene_observations(event["id"], [tracked])
    assert len(store.scene_incident(event_id=event["id"])["scene_objects"]) == 2


def test_find_similar_keeps_the_snapshot_box_when_a_later_sighting_is_surer(tmp_path):
    store = EventStore(tmp_path)
    created = datetime.fromtimestamp(BASE, timezone.utc).isoformat()
    event = store.add_event("gate", "motion", created_at=created,
                            objects_json=json.dumps([observation(0, confidence=.8)]))
    store.record_scene_observations(event["id"], [
        observation(.5, f"tracking:{event['id']}:run:1", source="tracking", confidence=.95),
        observation(1, f"tracking:{event['id']}:run:7", 70, source="tracking", confidence=.9)])
    subjects = {s["object_index"]: s for s in store.scene_incident(event_id=event["id"])["scene_objects"]}
    assert set(subjects) == {0, None}
    # The person in the snapshot shows the surer confidence but still points
    # at their snapshot box, which is what Find similar searches with.
    assert subjects[0]["confidence"] == .95
    assert subjects[0]["source_event_id"] == event["id"]
    # Someone only tracking saw has no snapshot box to search with.
    assert subjects[None]["confidence"] == .9
    assert subjects[None]["source_event_id"] == event["id"]


def subjects(store, event):
    return store.scene_incident(event_id=event["id"])["scene_objects"]


def tracked(event, second, x=10, track=1, **extra):
    return observation(second, f"tracking:{event['id']}:run:{track}", x, source="tracking", **extra)


def test_track_aliases_without_sightings_leave_episode_end_intact(tmp_path):
    store = EventStore(tmp_path)
    event = add(store, [observation(0)])
    with store._connect() as conn:
        episode = conn.execute("select episode_id from scene_event_membership where event_id=?",
                               (event["id"],)).fetchone()[0]
        for track in (1, 2):
            subject = f"empty-{track}"
            conn.execute("insert into scene_objects(id,episode_id,facet_label) values(?,?,'person')",
                         (subject, episode))
            key = f"{event['id']}:tracking:{event['id']}:run:{track}"
            conn.execute("insert into scene_track_aliases values(?,?,?)", (episode, key, subject))
    store.update_object_tracking(event["id"], {
        "state": "active", "scene_observations": [tracked(event, 1, 10, 1), tracked(event, 1, 70, 2)],
    })
    with store._connect() as conn:
        assert conn.execute("select end_epoch from scene_episodes where id=?", (episode,)).fetchone()[0] == BASE + 1
        assert not conn.execute("pragma foreign_key_check").fetchall()


def test_prefetched_tracks_dont_validate_unrelated_frame_geometry(tmp_path):
    store = EventStore(tmp_path)
    first = {"id": 1}
    event = add(store, [tracked(first, 0, 10, 1), tracked(first, 0, 70, 2)])
    original = aliases(store)
    # These peers are inside the padded index probe but outside the actual
    # shared-frame window. The latter has an invalid legacy dimension.
    store.update_object_tracking(event["id"], {
        "state": "active", "scene_observations": [
            tracked(event, 1, 10, 1), tracked(event, 1.016, 70, 2, detection_frame_width="0"),
        ],
    })
    assert aliases(store) == original
    with store._connect() as conn:
        counts = conn.execute("select count(*) from scene_observations group by object_id").fetchall()
        assert [row[0] for row in counts] == [2, 2]


def glimpse(second, x):
    item = observation(second, None, x, source="tracking")
    del item["scene_track_key"]
    return item


def test_subject_at_rest_continues_across_later_events_of_the_incident(tmp_path):
    store = EventStore(tmp_path)
    first = None
    for number in range(6):
        start = number * 25
        event = store.add_event(
            "gate", "motion", created_at=datetime.fromtimestamp(BASE + start, timezone.utc).isoformat(),
            objects_json=json.dumps([{"status": "scene_observations",
                                      "observations": [observation(start, f"recorded:{number}")]}]))
        first = first or event
        store.record_scene_observations(event["id"], [tracked(event, start + offset) for offset in (.25, 1.25, 2.25)])
    assert len(subjects(store, first)) == 1


def test_someone_leaving_where_another_stood_is_another_subject(tmp_path):
    store = EventStore(tmp_path)
    # One person stands by a door and goes in; later another comes out there and walks off.
    event = add(store, [tracked({"id": 1}, second) for second in (0, 1, 2, 3)])
    store.record_scene_observations(event["id"], [tracked(event, second, x, track=2)
                                                  for second, x in ((30, 10), (31, 40), (32, 70))])
    assert len(subjects(store, event)) == 2


def test_new_track_that_stays_where_a_subject_rested_resumes_it(tmp_path):
    store = EventStore(tmp_path)
    event = add(store, [tracked({"id": 1}, second) for second in (0, 1, 2, 3)])
    store.record_scene_observations(event["id"], [tracked(event, 30, track=2)])
    # One sighting proves nothing yet; staying put for a moment does.
    assert len(subjects(store, event)) == 2
    store.record_scene_observations(event["id"], [tracked(event, 31, track=2)])
    assert len(subjects(store, event)) == 1
    assert aliases(store)["1:tracking:1:run:2"] == aliases(store)["1:tracking:1:run:1"]


def test_two_who_stay_where_a_subject_rested_long_ago_do_not_take_it(tmp_path):
    store = EventStore(tmp_path)
    event = add(store, [tracked({"id": 1}, second) for second in (0, 1, 2, 3)])
    for second in (30, 31, 32):
        store.record_scene_observations(event["id"], [tracked(event, second, 10, track=2),
                                                      tracked(event, second, 12, track=3)])
    assert len(subjects(store, event)) == 3


@pytest.mark.parametrize("batches", [[[20, 22, 24, 26]], [[20], [22, 24, 26]], [[20, 20.5], [25.6]]])
def test_new_track_staying_where_a_subject_rested_resumes_it_however_it_is_stored(tmp_path, batches):
    store = EventStore(tmp_path)
    event = add(store, [tracked({"id": 1}, second) for second in (0, 1, 2, 3)])
    for batch in batches:
        store.record_scene_observations(event["id"], [tracked(event, second, track=2) for second in batch])
    assert len(subjects(store, event)) == 1


def test_jittering_box_of_one_staying_where_a_subject_rested_still_resumes_it(tmp_path):
    store = EventStore(tmp_path)
    event = add(store, [tracked({"id": 1}, second) for second in (0, 1, 2, 3)])
    # A small, distant car: its box shifts a few pixels between frames.
    store.record_scene_observations(event["id"], [tracked(event, 20 + step, 10 + (4 if step % 3 == 2 else 0), track=2)
                                                  for step in range(12)])
    assert len(subjects(store, event)) == 1


def test_subject_seen_elsewhere_meanwhile_is_not_resumed_by_one_staying_where_it_rested(tmp_path):
    store = EventStore(tmp_path)
    event = add(store, [tracked({"id": 1}, second) for second in (0, 1, 2, 3)])
    store.record_scene_observations(event["id"], [tracked(event, second, 10, track=2) for second in (23, 24, 25)]
                                    + [tracked(event, 25.5, 70)])
    assert len(subjects(store, event)) == 2


def test_untracked_detection_where_a_subject_rested_long_ago_does_not_lead_a_walker_into_it(tmp_path):
    store = EventStore(tmp_path)
    event = add(store, [tracked({"id": 1}, second) for second in (0, 1, 2, 3)])
    # First seen untracked where the other stood, then tracked walking off.
    store.record_scene_observations(event["id"], [glimpse(20, 10)])
    store.record_scene_observations(event["id"], [tracked(event, second, x, track=2)
                                                  for second, x in ((20.5, 12), (21.5, 40), (22.5, 70))])
    assert len(subjects(store, event)) == 2


def test_lost_track_of_a_subject_at_rest_resumes_the_same_subject(tmp_path):
    store = EventStore(tmp_path)
    event = add(store, [tracked({"id": 1}, second) for second in (0, 1, 2)])
    store.record_scene_observations(event["id"], [tracked(event, second, track=2) for second in (8, 9)])
    assert len(subjects(store, event)) == 1


def test_moving_subject_is_not_continued_where_it_was_last_seen(tmp_path):
    store = EventStore(tmp_path)
    # It walked to x=50 and left; someone appearing there later is not it.
    event = add(store, [tracked({"id": 1}, second, x) for second, x in ((0, 10), (1, 30), (2, 50))])
    store.record_scene_observations(event["id"], [tracked(event, 8, 50, track=2)])
    assert len(subjects(store, event)) == 2


def test_single_sighting_is_not_evidence_of_rest(tmp_path):
    store = EventStore(tmp_path)
    event = add(store, [tracked({"id": 1}, 0)])
    store.record_scene_observations(event["id"], [tracked(event, 8, track=2)])
    assert len(subjects(store, event)) == 2


def test_rest_does_not_continue_beyond_the_quiet_window(tmp_path):
    store = EventStore(tmp_path)
    event = add(store, [tracked({"id": 1}, second) for second in (0, 1, 2)])
    store.record_scene_observations(event["id"], [tracked(event, 50, track=2)])
    assert len(subjects(store, event)) == 2


def test_two_subjects_at_rest_in_one_place_stay_ambiguous(tmp_path):
    store = EventStore(tmp_path)
    event = add(store, [tracked({"id": 1}, second, x, track)
                        for second in (0, 1, 2) for track, x in ((1, 10), (2, 12))])
    store.record_scene_observations(event["id"], [tracked(event, 8, 11, track=3)])
    assert len(subjects(store, event)) == 3


def test_evidence_between_a_moving_subjects_sightings_joins_it(tmp_path):
    store = EventStore(tmp_path)
    event = add(store, [tracked({"id": 1}, second, 10 + 40 * second) for second in (0, .5, 1, 1.5, 2)])
    original = subjects(store, event)[0]["id"]
    # Another pass sampled the same walk at different frames.
    store.record_scene_observations(event["id"], [
        observation(second, "recorded:late", 10 + 40 * second) for second in (.75, 1.25)])
    current = subjects(store, event)
    assert [item["id"] for item in current] == [original]


def test_track_passing_through_earlier_evidence_joins_it(tmp_path):
    store = EventStore(tmp_path)
    # The trigger's own evidence arrives first; recorded tracking reaches it later.
    event = add(store, [observation(second, "recorded:R", 10 + 40 * second) for second in (4, 5)])
    original = subjects(store, event)[0]["id"]
    store.record_scene_observations(event["id"], [
        tracked(event, second, 10 + 40 * second) for second in (0, .5, 1, 1.5, 2, 2.5, 3, 3.5, 4.25, 4.75)])
    current = subjects(store, event)
    assert [item["id"] for item in current] == [original]
    assert set(aliases(store).values()) == {original}


def test_track_crossing_another_subjects_place_does_not_join_its_history(tmp_path):
    store = EventStore(tmp_path)
    # Both were in frame together and apart; one then passes where the other stood.
    event = add(store, [tracked({"id": 1}, second, x, track)
                        for second in (0, 1) for track, x in ((1, 10), (2, 70))])
    store.record_scene_observations(event["id"], [tracked(event, 2, 10, track=2)])
    assert len(subjects(store, event)) == 2


def test_coverage_boundary_still_separates_a_subject_at_rest(tmp_path):
    store = EventStore(tmp_path)
    event = add(store, [tracked({"id": 1}, second) for second in (0, 1, 2)])
    store.record_scene_observations(event["id"], [tracked(event, 8, track=2, association_after_epoch=BASE + 7)])
    assert len(subjects(store, event)) == 2


def test_hidden_moving_subject_continues_along_its_path(tmp_path):
    store = EventStore(tmp_path)
    event = add(store, [tracked({"id": 1}, second, 10 + 8 * second) for second in (0, 1, 2)])
    store.record_scene_observations(event["id"], [tracked(event, 5, 50, track=2)])
    assert len(subjects(store, event)) == 1


def test_new_track_off_a_moving_subjects_path_is_another_subject(tmp_path):
    store = EventStore(tmp_path)
    event = add(store, [tracked({"id": 1}, second, 10 + 8 * second) for second in (0, 1, 2)])
    store.record_scene_observations(event["id"], [tracked(event, 5, 0, track=2)])
    assert len(subjects(store, event)) == 2


def test_subject_whose_path_left_the_frame_is_not_continued(tmp_path):
    store = EventStore(tmp_path)
    event = add(store, [tracked({"id": 1}, second, 70.4 + 4.8 * second) for second in (0, 1, 2)])
    # Near where the path leads, but the path is out of the frame by then.
    store.record_scene_observations(event["id"], [
        tracked(event, 4.5, track=2, box={"x1": 85, "y1": 10, "x2": 100, "y2": 60})])
    assert len(subjects(store, event)) == 2


def test_small_box_on_a_subjects_path_is_another_subject(tmp_path):
    store = EventStore(tmp_path)
    event = add(store, [tracked({"id": 1}, second, 10 + 8 * second) for second in (0, 1, 2)])
    store.record_scene_observations(event["id"], [
        tracked(event, 5, track=2, box={"x1": 57, "y1": 30, "x2": 63, "y2": 40})])
    assert len(subjects(store, event)) == 2


def test_neighbour_of_a_subject_at_rest_is_not_on_its_path(tmp_path):
    store = EventStore(tmp_path)
    event = add(store, [tracked({"id": 1}, second) for second in (0, 1, 2)])
    store.record_scene_observations(event["id"], [tracked(event, 4.5, 40, track=2)])
    assert len(subjects(store, event)) == 2


def test_track_arriving_where_another_subject_stood_stays_separate(tmp_path):
    store = EventStore(tmp_path)
    event = add(store, [observation(second) for second in (0, 1, 2)])
    store.record_scene_observations(event["id"], [tracked(event, second, x)
                                                  for second, x in ((2.5, 70), (3, 40), (3.5, 10))])
    assert len(subjects(store, event)) == 2


def test_evidence_is_not_joined_where_a_subject_only_passed(tmp_path):
    store = EventStore(tmp_path)
    event = add(store, [tracked({"id": 1}, second, 10 + 30 * second) for second in (0, 1, 2)])
    # The subject was there at 0 s; by 0.9 s its own sightings put it elsewhere.
    store.record_scene_observations(event["id"], [observation(.9, "recorded:S")])
    assert len(subjects(store, event)) == 2


def test_rest_is_not_inferred_for_a_subject_just_seen_elsewhere(tmp_path):
    store = EventStore(tmp_path)
    event = add(store, [tracked({"id": 1}, second, x) for second, x in ((0, 10), (1, 10), (2, 10), (11, 40))])
    store.record_scene_observations(event["id"], [observation(10, "recorded:S")])
    assert len(subjects(store, event)) == 2


def test_slow_drift_is_not_rest(tmp_path):
    store = EventStore(tmp_path)
    event = add(store, [tracked({"id": 1}, second, 10 + 3 * second) for second in range(11)])
    store.record_scene_observations(event["id"], [tracked(event, 28, 40, track=2)])
    assert len(subjects(store, event)) == 2


def test_another_label_in_a_subjects_place_is_another_subject(tmp_path):
    store = EventStore(tmp_path)
    event = add(store, [tracked({"id": 1}, second) for second in (0, 1, 2)])
    store.record_scene_observations(event["id"], [tracked(event, 8, track=2, label="dog")])
    assert len(subjects(store, event)) == 2


def test_sighting_next_to_evidence_outranks_a_subject_at_rest(tmp_path):
    store = EventStore(tmp_path)
    event = add(store, [tracked({"id": 1}, second) for second in (0, 1, 2)])
    store.record_scene_observations(event["id"], [tracked(event, 6, 40, track=2)])
    store.record_scene_observations(event["id"], [tracked(event, 7, 12, track=2)])
    store.record_scene_observations(event["id"], [observation(8, "recorded:S", 11)])
    assert len(subjects(store, event)) == 2
    assert aliases(store)["1:recorded:S"] == aliases(store)["1:tracking:1:run:2"]


def test_second_pass_over_the_same_frames_joins_the_subject(tmp_path):
    store = EventStore(tmp_path)
    event = add(store, [observation(second) for second in (0, 1, 2)])
    # Its boxes differ too much to be one detection reported twice.
    store.record_scene_observations(event["id"], [observation(second, "tracking:T", 11, source="tracking")
                                                  for second in (0, 1, 2)])
    assert len(subjects(store, event)) == 1


def test_subject_another_pass_saw_elsewhere_in_the_frame_is_not_joined(tmp_path):
    store = EventStore(tmp_path)
    event = add(store, [tracked({"id": 1}, second, x) for second, x in ((0, 10), (1, 40))])
    # Where the subject was a second ago, in a frame that shows it elsewhere.
    store.record_scene_observations(event["id"], [observation(1, "recorded:S")])
    assert len(subjects(store, event)) == 2


def test_two_untracked_detections_of_one_frame_are_not_one_subject(tmp_path):
    store = EventStore(tmp_path)
    event = add(store, [tracked({"id": 1}, second) for second in (0, 1, 2)])
    # Within the hidden seconds, where one untracked detection continues the subject.
    store.record_scene_observations(event["id"], [glimpse(5, 10), glimpse(5, 11)])
    assert len(subjects(store, event)) == 2


def test_new_track_listed_before_a_known_track_of_its_frame_is_not_that_subject(tmp_path):
    store = EventStore(tmp_path)
    event = add(store, [tracked({"id": 1}, second) for second in (0, 1, 2)])
    store.record_scene_observations(event["id"], [tracked(event, 3, 11, track=2), tracked(event, 3, 10, track=1)])
    assert len(subjects(store, event)) == 2


def test_sightings_under_a_second_apart_show_neither_rest_nor_speed(tmp_path):
    store = EventStore(tmp_path)
    event = add(store, [tracked({"id": 1}, second) for second in (0, .5)])
    store.record_scene_observations(event["id"], [tracked(event, 8, track=2)])
    assert len(subjects(store, event)) == 2


def test_two_new_tracks_in_one_frame_do_not_share_a_subject_at_rest(tmp_path):
    store = EventStore(tmp_path)
    event = add(store, [tracked({"id": 1}, second) for second in (0, 1, 2)])
    store.record_scene_observations(event["id"], [tracked(event, 5, 10, track=2), tracked(event, 5, 12, track=3)])
    assert len(subjects(store, event)) == 3


def test_new_track_outranks_an_untracked_detection_of_its_frame(tmp_path):
    store = EventStore(tmp_path)
    event = add(store, [tracked({"id": 1}, second) for second in (0, 1, 2)])
    store.record_scene_observations(event["id"], [glimpse(5, 11), tracked(event, 5, 10, track=2)])
    assert len(subjects(store, event)) == 2
    assert aliases(store)["1:tracking:1:run:2"] == aliases(store)["1:tracking:1:run:1"]


@pytest.mark.parametrize("previous_pass", [False, True])
@pytest.mark.parametrize(("offset", "count"), [(.009, 1), (.011, 2)])
def test_append_to_known_track_still_checks_shared_frames(tmp_path, previous_pass, offset, count):
    store = EventStore(tmp_path)
    other = observation(8 + offset, "recorded:R", 65)
    event = add(store, [tracked({"id": 1}, 0, 10)] + ([other] if previous_pass else []))
    rows = [tracked(event, k, 10) for k in range(1, 7)]
    if not previous_pass:
        rows.append(other)
    rows.extend([tracked(event, 7, 10), tracked(event, 8, 65)])
    store.update_object_tracking(event["id"], {"state": "active", "scene_observations": rows})
    assert len(subjects(store, event)) == count
    assert len(set(aliases(store).values())) == count
    with store._connect() as conn:
        assert conn.execute("select count(*) from scene_observations").fetchone()[0] == 10
        assert not conn.execute("pragma foreign_key_check").fetchall()


def test_unrelated_singletons_do_not_recheck_a_whole_track(tmp_path, monkeypatch):
    store = EventStore(tmp_path)
    event = add(store, [dict(glimpse(1, 70), label="car"), tracked({"id": 1}, 0), glimpse(.6, 90)])
    judged = []
    claim = store._scene_claim_glimpses

    def record(conn, episode_id, observation_id, since, judge):
        judged.append(since)
        return claim(conn, episode_id, observation_id, since, judge)

    monkeypatch.setattr(store, "_scene_claim_glimpses", record)
    store.update_object_tracking(event["id"], {
        "state": "active", "scene_observations": [tracked(event, k / 4) for k in range(1, 38)],
    })
    # Only [.5, .75] contains a person. The subject began before either glimpse.
    assert judged == [BASE + .5]
    assert len(subjects(store, event)) == 3


def test_earlier_glimpse_between_a_tracks_sightings_joins_it(tmp_path):
    store = EventStore(tmp_path)
    event = add(store, [glimpse(1, 18)])
    store.record_scene_observations(event["id"], [tracked(event, .25, 12)])
    assert len(subjects(store, event)) == 2
    for second, x in ((.75, 16), (1.25, 20)):
        store.record_scene_observations(event["id"], [tracked(event, second, x)])
    assert len(subjects(store, event)) == 1


def test_track_passing_a_subject_another_pass_saw_does_not_take_its_history(tmp_path):
    store = EventStore(tmp_path)
    # One stands at the gate; the tracker follows only a walker who passes.
    event = add(store, [observation(second) for second in (.25, 1.25, 2.25)])
    store.record_scene_observations(event["id"], [tracked(event, second, -30 + 32 * second)
                                                  for second in (0, .5, 1, 1.5, 2, 2.5)])
    assert len(subjects(store, event)) == 2


def test_track_passing_a_detection_at_a_parked_subject_does_not_take_the_subject(tmp_path):
    store = EventStore(tmp_path)
    event = add(store, [observation(second) for second in (-3.2, -2.2, -1.2)] + [glimpse(1.25, 10)])
    assert len(subjects(store, event)) == 1
    store.record_scene_observations(event["id"], [tracked(event, second, x) for second, x in ((1, 2), (1.5, 18))])
    assert len(subjects(store, event)) == 2


def test_track_found_again_elsewhere_does_not_take_the_subject_seen_there(tmp_path):
    store = EventStore(tmp_path)
    event = add(store, [tracked({"id": 1}, second, 70) for second in (0, .5, 1)])
    store.record_scene_observations(event["id"], [observation(second, "recorded:B")
                                                  for second in (15.5, 16.5, 17.5, 18.5)])
    store.record_scene_observations(event["id"], [tracked(event, 20)])
    assert len(subjects(store, event)) == 2


def test_inside_out_box_on_a_subjects_path_is_another_subject(tmp_path):
    store = EventStore(tmp_path)
    event = add(store, [tracked({"id": 1}, second, 10 + 8 * second) for second in (0, 1, 2)])
    store.record_scene_observations(event["id"], [
        tracked(event, 5, track=2, box={"x1": 70, "y1": 60, "x2": 50, "y2": 10})])
    assert len(subjects(store, event)) == 2


def test_tracked_evidence_a_track_passes_is_not_taken_with_what_it_does_next(tmp_path):
    store = EventStore(tmp_path)
    # First seen where a walker turns back past it, it then stays while the walker goes on.
    event = add(store, [tracked({"id": 1}, second, 8 + 32 * second) for second in (0, .5, 1)])
    for batch in ([observation(1.25, "recorded:B", 30)], [tracked(event, 1.5, 20)],
                  [observation(2.25, "recorded:B", 30)], [tracked(event, 2, 0)]):
        store.record_scene_observations(event["id"], batch)
    assert len(subjects(store, event)) == 2


def test_untracked_detections_with_a_path_of_their_own_are_not_claimed(tmp_path):
    store = EventStore(tmp_path)
    # Someone stands where a walker's track crosses; never tracked, seen three times.
    event = add(store, [glimpse(second, 40) for second in (.35, 1.25, 2.15)])
    store.record_scene_observations(event["id"], [tracked(event, second, 32 * second)
                                                  for second in (0, .5, 1, 1.5, 2, 2.5)])
    assert len(subjects(store, event)) == 2


def test_untracked_detection_does_not_take_a_subject_two_new_tracks_dispute(tmp_path):
    store = EventStore(tmp_path)
    event = add(store, [tracked({"id": 1}, second) for second in (0, 1, 2)])
    store.record_scene_observations(event["id"], [tracked(event, 8, 10, track=2), tracked(event, 8, 12, track=3),
                                                  glimpse(8, 11)])
    assert len(subjects(store, event)) == 4


def test_evidence_before_a_recording_gap_does_not_join_what_followed_it(tmp_path):
    store = EventStore(tmp_path)
    event = add(store, [tracked({"id": 1}, second, association_after_epoch=BASE + 7) for second in (8, 9, 10)])
    store.record_scene_observations(event["id"], [observation(second, "recorded:S") for second in (0, 1, 2)])
    assert len(subjects(store, event)) == 2


def test_known_recording_gap_separates_evidence_that_does_not_name_it(tmp_path):
    store = EventStore(tmp_path)
    event = add(store, [tracked({"id": 1}, second) for second in (0, 1, 2)])
    with store._connect() as conn:
        coverage = json.loads(conn.execute("select coverage_json from scene_episodes").fetchone()[0])
        coverage["gaps"] = [{"start_epoch": BASE + 4, "end_epoch": BASE + 7, "reason": "recording_unavailable"}]
        conn.execute("update scene_episodes set coverage_json=?", (json.dumps(coverage),))
    store.record_scene_observations(event["id"], [observation(8.5, "recorded:S")])
    assert len(subjects(store, event)) == 2


def test_path_is_not_followed_beyond_a_few_seconds(tmp_path):
    store = EventStore(tmp_path)
    event = add(store, [tracked({"id": 1}, second, 10 + 4 * second) for second in (0, 1, 2)])
    store.record_scene_observations(event["id"], [tracked(event, 10, 50, track=2)])
    assert len(subjects(store, event)) == 2


def test_untracked_sighting_of_a_moving_subject_joins_it(tmp_path):
    store = EventStore(tmp_path)
    event = add(store, [tracked({"id": 1}, second, 10 + 16 * second) for second in (0, 1, 2)])
    untracked = observation(2.5, None, 50, source="tracking")
    del untracked["scene_track_key"]
    store.record_scene_observations(event["id"], [untracked])
    assert len(subjects(store, event)) == 1


def test_two_subjects_on_one_path_stay_ambiguous(tmp_path):
    store = EventStore(tmp_path)
    event = add(store, [tracked({"id": 1}, second, x + 8 * second, track)
                        for second in (0, 1, 2) for track, x in ((1, 10), (2, 13))])
    store.record_scene_observations(event["id"], [tracked(event, 5, 51, track=3)])
    assert len(subjects(store, event)) == 3


def test_subject_at_rest_and_subject_on_its_path_stay_ambiguous(tmp_path):
    store = EventStore(tmp_path)
    event = add(store, [tracked({"id": 1}, second, x, track)
                        for second in (0, 1, 2) for track, x in ((1, 50), (2, 10 + 8 * second))])
    store.record_scene_observations(event["id"], [tracked(event, 5, 50, track=3)])
    assert len(subjects(store, event)) == 3


def test_glimpse_before_a_subject_had_a_path_joins_it(tmp_path):
    store = EventStore(tmp_path)
    event = add(store, [glimpse(-1, 2), tracked({"id": 1}, 0, 10)])
    assert len(subjects(store, event)) == 2
    for second in (1, 2):
        store.record_scene_observations(event["id"], [tracked(event, second, 10 + 8 * second)])
    assert len(subjects(store, event)) == 1


def test_glimpse_off_a_subjects_earlier_path_stays_separate(tmp_path):
    store = EventStore(tmp_path)
    event = add(store, [glimpse(-1, 40), tracked({"id": 1}, 0, 10)])
    for second in (1, 2):
        store.record_scene_observations(event["id"], [tracked(event, second, 10 + 8 * second)])
    assert len(subjects(store, event)) == 2


def test_glimpse_on_two_subjects_earlier_paths_stays_ambiguous(tmp_path):
    store = EventStore(tmp_path)
    event = add(store, [glimpse(-1, 3)] + [tracked({"id": 1}, 0, x, track) for track, x in ((1, 10), (2, 13))])
    for second in (1, 2):
        store.record_scene_observations(event["id"], [tracked(event, second, x + 8 * second, track)
                                                      for track, x in ((1, 10), (2, 13))])
    assert len(subjects(store, event)) == 3


def test_subject_with_its_own_path_is_not_claimed_as_a_glimpse(tmp_path):
    store = EventStore(tmp_path)
    # One walks left and is lost; another then runs right from near there.
    event = add(store, [tracked({"id": 1}, second, 10 - 10 * second, track=1) for second in (-3, -2, -1)]
                + [tracked({"id": 1}, 0, 50, track=2)])
    for second in (1, 2):
        store.record_scene_observations(event["id"], [tracked(event, second, 80, track=2)])
    assert len(subjects(store, event)) == 2


def test_distant_car_passing_behind_cover_is_one_subject(tmp_path):
    # Detections of one car crossing a 1280x562 night view behind trees and a
    # brush pile: tracked for two seconds, hidden for three, glimpsed once
    # below the tracker's confidence, then tracked again under a new id.
    def car(second, confidence, x1, y1, x2, y2, track=None):
        item = {"label": "car", "confidence": confidence, "captured_at_epoch": BASE + second,
                "frame_source": "recorded_main", "frame_timestamp_exact": True,
                "recording_path": "recordings/garage.mp4", "detection_frame_width": 1280,
                "detection_frame_height": 562, "box": {"x1": x1, "y1": y1, "x2": x2, "y2": y2}}
        if track is not None:
            item["scene_track_key"] = f"tracking:1:run:{track}"
        return item

    store = EventStore(tmp_path)
    event = add(store, [car(13.0, .65, 430, 272, 480, 308, 3), car(13.5, .66, 403, 276, 465, 310, 3)])
    for batch in ([car(14.01, .61, 382, 280, 449, 316, 3)], [car(14.51, .65, 358, 284, 414, 319, 3)],
                  [car(15.02, .51, 334, 287, 397, 321, 3)], [car(18.54, .43, 136, 310, 208, 346)],
                  [car(20.0, .48, 22, 310, 126, 351, 4)], [car(20.51, .38, 26, 307, 95, 345, 4)],
                  [car(21.52, .33, 0, 315, 30, 372, 4)]):
        store.record_scene_observations(event["id"], batch)
    assert len(subjects(store, event)) == 1



def car(second, key, x, *, source="recorded_main", **extra):
    item = observation(second, key, x, source=source, **extra)
    item["label"] = "car"
    return item


def finish_tracking(store, event, observations, state="complete"):
    store.update_object_tracking(event["id"], {"state": state, "scene_observations": observations})


def car_track(event, seconds, x_at, track=1, y=10):
    return [car(second, f"tracking:{event['id']}:run:{track}", x_at(second), source="tracking", **({} if y == 10 else {}))
            for second in seconds]


def test_subjects_a_finished_track_explains_join_it(tmp_path):
    store = EventStore(tmp_path)
    # Refinement saw one car in two short bursts too far apart to connect.
    event = add(store, [car(12.2, "recorded:A", 24.4), car(12.7, "recorded:A", 25.4),
                        car(15.3, "recorded:B", 30.6), car(15.8, "recorded:B", 31.6)])
    assert len(subjects(store, event)) == 2
    # The track's first sightings continue the first burst; the second lies on its path.
    finish_tracking(store, event, car_track(event, [12.0 + 0.5 * step for step in range(10)], lambda t: 2 * t))
    assert len(subjects(store, event)) == 1


@pytest.mark.parametrize("state", ["complete", "interrupted"])
def test_explained_subjects_join_only_once_tracking_has_finished(tmp_path, state):
    store = EventStore(tmp_path)
    event = add(store, [car(12.2, "recorded:A", 24.4), car(12.7, "recorded:A", 25.4),
                        car(15.3, "recorded:B", 30.6), car(15.8, "recorded:B", 31.6)])
    store.update_object_tracking(event["id"], {"state": "active", "scene_observations": car_track(
        event, [12.0 + 0.5 * step for step in range(10)], lambda t: 2 * t)})
    assert len(subjects(store, event)) == 2
    finish_tracking(store, event, [], state)
    assert len(subjects(store, event)) == 1


def test_two_objects_the_tracking_pass_saw_apart_are_not_joined(tmp_path):
    store = EventStore(tmp_path)
    # Refinement's sightings fit the tracked person, but in the tracking frames
    # around them the pass also detected someone else close beside them.
    event = add(store, [observation(11.2, "recorded:A", 10), observation(11.7, "recorded:A", 10),
                        observation(15.3, "recorded:B", 12), observation(15.8, "recorded:B", 12)])
    seconds = [11.0 + 0.5 * step for step in range(12)]
    tracked_items = [observation(second, f"tracking:{event['id']}:run:1", 10, source="tracking") for second in seconds]
    beside = [glimpse(second, 17) for second in seconds if 15.0 <= second <= 16.0]
    finish_tracking(store, event, tracked_items + beside)
    assert any(all(o.get("frame_source") == "recorded_main" for o in subject["observations"])
               for subject in subjects(store, event))


def test_the_same_sightings_join_when_the_tracking_pass_saw_one_object(tmp_path):
    store = EventStore(tmp_path)
    event = add(store, [observation(11.2, "recorded:A", 10), observation(11.7, "recorded:A", 10),
                        observation(15.3, "recorded:B", 12), observation(15.8, "recorded:B", 12)])
    seconds = [11.0 + 0.5 * step for step in range(12)]
    finish_tracking(store, event, [observation(second, f"tracking:{event['id']}:run:1", 10, source="tracking")
                                   for second in seconds])
    assert len(subjects(store, event)) == 1


def test_a_subject_seen_beyond_the_track_is_not_joined(tmp_path):
    store = EventStore(tmp_path)
    event = add(store, [car(12.2, "recorded:A", 24.4), car(12.7, "recorded:A", 25.4),
                        car(15.3, "recorded:B", 30.6), car(15.8, "recorded:B", 31.6), car(17.6, "recorded:B", 35.2)])
    finish_tracking(store, event, car_track(event, [12.0 + 0.5 * step for step in range(10)], lambda t: 2 * t))
    # Its last sighting is past the end of the track.
    assert len(subjects(store, event)) == 2


def test_a_subject_off_the_track_is_not_joined(tmp_path):
    store = EventStore(tmp_path)
    event = add(store, [car(11.2, "recorded:A", 22.4), car(11.7, "recorded:A", 23.4),
                        car(15.3, "recorded:B", 60), car(15.8, "recorded:B", 61)])
    finish_tracking(store, event, car_track(event, [11.0 + 0.5 * step for step in range(12)], lambda t: 2 * t))
    assert len(subjects(store, event)) == 2


def test_a_live_only_subject_the_main_recording_covers_is_left_out_of_the_list(tmp_path):
    store = EventStore(tmp_path)
    event = add(store, [car(11.2, "recorded:A", 22.4), car(11.7, "recorded:A", 23.4)])
    # The live check's clock is off: its box is not where the track was at its time.
    store.record_scene_observations(event["id"], [car(14.45, "live:L", 40, source="live_fast_path")])
    finish_tracking(store, event, car_track(event, [11.0 + 0.5 * step for step in range(12)], lambda t: 2 * t))
    incident = store.scene_incident(event_id=event["id"])
    assert len(incident["scene_objects"]) == 1
    (covered,) = incident["covered_live_subjects"]
    assert covered["covered_by"] == incident["scene_objects"][0]["id"]
    assert [o["frame_source"] for o in covered["observations"]] == ["live_fast_path"]


def test_deleted_footage_is_unavailable_in_every_part_of_an_incident(tmp_path):
    store = EventStore(tmp_path)
    clip = tmp_path / "recordings/gate/clip.mp4"
    clip.parent.mkdir(parents=True)
    clip.write_bytes(b"synthetic")
    recorded = {"recording_path": str(clip)}
    event = add(store, [{**car(11.2, "recorded:A", 22.4), **recorded}, {**car(11.7, "recorded:A", 23.4), **recorded}])
    store.record_scene_observations(event["id"], [{**car(14.45, "live:L", 40, source="live_fast_path"), **recorded}])
    finish_tracking(store, event, [{**item, **recorded} for item in car_track(
        event, [11.0 + 0.5 * step for step in range(12)], lambda t: 2 * t)])

    def flags(value):
        if isinstance(value, dict):
            yield from ([value["recording_available"]] if "recording_available" in value else ())
            value = value.values()
        if not isinstance(value, (str, bytes)) and hasattr(value, "__iter__"):
            for item in value:
                yield from flags(item)

    before = store.scene_incident(event_id=event["id"])
    assert before["covered_live_subjects"] and set(flags(before)) == {True}
    store.deleted_recordings = lambda paths: paths
    assert set(flags(store.scene_incident(event_id=event["id"]))) == {False}


def test_a_live_only_subject_the_main_recording_does_not_cover_stays_listed(tmp_path):
    store = EventStore(tmp_path)
    # The alert saw a person the main recording's passes never found.
    event = add(store, [car(11.2, "recorded:A", 22.4), car(11.7, "recorded:A", 23.4)])
    store.record_scene_observations(event["id"], [observation(20.0, "live:P", 50, source="live_fast_path"),
                                                  car(30.0, "live:C", 50, source="live_fast_path")])
    finish_tracking(store, event, car_track(event, [11.0 + 0.5 * step for step in range(6)], lambda t: 2 * t))
    incident = store.scene_incident(event_id=event["id"])
    assert sorted(subject["label"] for subject in incident["scene_objects"]) == ["car", "car", "person"]
    assert incident["covered_live_subjects"] == []


def test_live_sightings_go_along_with_a_subject_the_track_explains(tmp_path):
    store = EventStore(tmp_path)
    event = add(store, [car(12.2, "recorded:A", 24.4), car(12.7, "recorded:A", 25.4),
                        car(15.3, "recorded:B", 30.6), car(15.8, "recorded:B", 31.6)])
    # A live sighting joined the second burst's subject when stored, off the track's path.
    store.record_scene_observations(event["id"], [car(16.2, "recorded:B", 40, source="live_fast_path")])
    finish_tracking(store, event, car_track(event, [12.0 + 0.5 * step for step in range(10)], lambda t: 2 * t))
    (subject,) = subjects(store, event)
    assert "live_fast_path" in {o["frame_source"] for o in subject["observations"]}


def test_an_operator_correction_is_never_undone_by_a_finished_track(tmp_path):
    store = EventStore(tmp_path)
    event = add(store, [car(13.2, "recorded:A", 26.4), car(13.7, "recorded:A", 27.4)])
    with store._connect() as conn:
        conn.execute("update scene_objects set association_locked=1")
    finish_tracking(store, event, car_track(event, [12.5 + 0.5 * step for step in range(6)], lambda t: 2 * t))
    assert len(subjects(store, event)) == 2


@pytest.mark.parametrize("offset", [2, 3, 4])
def test_two_people_refinement_saw_side_by_side_are_never_joined_by_a_track(tmp_path, offset):
    store = EventStore(tmp_path)
    # Refinement saw both people in its frames; the tracking pass saw only one.
    batch = []
    for second in (11.2, 11.7, 12.2):
        batch += [observation(second, "recorded:A", 10), observation(second, "recorded:B", 10 + offset)]
    event = add(store, batch)
    finish_tracking(store, event, [tracked(event, 11.0 + 0.5 * step, 10) for step in range(6)])
    assert len(subjects(store, event)) == 3


def test_a_truck_beside_a_car_track_is_another_object(tmp_path):
    store = EventStore(tmp_path)
    event = add(store, [car(11.2, "recorded:A", 22.4), car(11.7, "recorded:A", 23.4),
                        car(15.3, "recorded:B", 36.6), car(15.8, "recorded:B", 37.6)])
    seconds = [11.0 + 0.5 * step for step in range(12)]
    track = car_track(event, seconds, lambda t: 2 * t)
    trucks = [dict(car(second, None, 2 * second + 6, source="tracking"), label="truck") for second in seconds
              if 15.0 <= second <= 16.0]
    for item in trucks:
        del item["scene_track_key"]
    finish_tracking(store, event, track + trucks)
    assert any(subject["label"] == "car" and all(o.get("frame_source") == "recorded_main" for o in subject["observations"])
               for subject in subjects(store, event))


def test_one_car_two_passes_reported_in_the_same_frames_still_joins_the_track(tmp_path):
    store = EventStore(tmp_path)
    event = add(store, [car(12.2, "recorded:A", 24.4), car(12.7, "recorded:A", 25.4),
                        car(15.3, "recorded:B", 30.6), car(15.8, "recorded:B", 31.6),
                        car(15.3, "demand:D", 30.7), car(15.8, "demand:D", 31.7)])
    finish_tracking(store, event, car_track(event, [12.0 + 0.5 * step for step in range(10)], lambda t: 2 * t))
    assert len(subjects(store, event)) == 1


@pytest.mark.parametrize("source", ["recorded_main", "tracking"])
def test_a_second_person_the_tracking_pass_saw_but_had_not_tracked_stays_separate(tmp_path, source):
    store = EventStore(tmp_path)
    event = add(store, [observation(5.0, "recorded:Z", 70)])
    track = [observation(11.0 + 0.5 * step, f"tracking:{event['id']}:run:1", 10, source=source) for step in range(6)]
    beside = []
    for second in (12.0, 12.5):
        item = observation(second, None, 14, source=source)
        del item["scene_track_key"]
        beside.append(item)
    finish_tracking(store, event, track + beside)
    assert sorted(len(subject["observations"]) for subject in subjects(store, event)) == [1, 2, 6]


@pytest.mark.parametrize("offset", [3, 4])
def test_a_person_refinement_left_unnamed_beside_another_is_never_joined(tmp_path, offset):
    store = EventStore(tmp_path)
    batch = []
    for second in (11.2, 11.7, 12.2):
        unnamed = observation(second, None, 10 + offset)
        del unnamed["scene_track_key"]
        batch += [observation(second, "recorded:A", 10), unnamed]
    event = add(store, batch)
    finish_tracking(store, event, [tracked(event, 11.0 + 0.5 * step, 10) for step in range(6)])
    assert len(subjects(store, event)) == 3


def test_a_live_only_person_elsewhere_in_the_frame_stays_listed(tmp_path):
    store = EventStore(tmp_path)
    # The main passes saw one person; the live check also caught another, far away.
    event = add(store, [observation(11.2, "recorded:A", 5), observation(11.7, "recorded:A", 5)])
    store.record_scene_observations(event["id"], [observation(11.5, "live:P", 75, source="live_fast_path")])
    finish_tracking(store, event, [tracked(event, 11.0 + 0.5 * step, 5) for step in range(6)])
    incident = store.scene_incident(event_id=event["id"])
    assert len(incident["scene_objects"]) == 2
    assert incident["covered_live_subjects"] == []


def test_a_live_sighting_of_another_object_keeps_its_subject_out_of_the_track(tmp_path):
    store = EventStore(tmp_path)
    event = add(store, [car(12.2, "recorded:A", 24.4), car(12.7, "recorded:A", 25.4),
                        car(15.3, "recorded:B", 30.6), car(15.8, "recorded:B", 31.6)])
    # A live sighting of a car far across the frame was grouped with the second burst.
    store.record_scene_observations(event["id"], [car(16.2, "recorded:B", 80, source="live_fast_path")])
    finish_tracking(store, event, car_track(event, [12.0 + 0.5 * step for step in range(10)], lambda t: 2 * t))
    assert len(subjects(store, event)) == 2


def test_notifications_carry_no_covered_live_subjects(tmp_path):
    store = EventStore(tmp_path)
    event = add(store, [car(11.2, "recorded:A", 22.4), car(11.7, "recorded:A", 23.4)])
    store.record_scene_observations(event["id"], [car(14.45, "live:L", 40, source="live_fast_path")])
    finish_tracking(store, event, car_track(event, [11.0 + 0.5 * step for step in range(12)], lambda t: 2 * t))
    incident = store.scene_incident(event_id=event["id"])
    with store._connect() as conn:
        payload = store._build_scene_notification_payload(conn, incident["incident_id"])
    assert "covered_live_subjects" not in payload



def relinked(event, second, x, track=7, source="run:1", **extra):
    return tracked(event, second, x, track=track, reid_relink={
        "track_key": f"tracking:{event['id']}:{source}", "gap_seconds": 12.0, "similarity": .82}, **extra)


def walked_out_and_back(store, back, before=()):
    # A person tracked at the gate is out of view for twelve seconds, then
    # comes back somewhere position alone cannot connect.
    event = add(store, [observation(0)])
    store.record_scene_observations(event["id"], [tracked(event, second) for second in (.5, 1, 2, 3)])
    if before:
        store.record_scene_observations(event["id"], list(before(event)))
    store.record_scene_observations(event["id"], back(event))
    return event, subjects(store, event)


def test_relinked_tracklet_stays_separate_unless_tracking_stamped_it(tmp_path):
    _, found = walked_out_and_back(EventStore(tmp_path), lambda event: [
        tracked(event, second, x, track=7) for second, x in ((15, 70), (16, 72), (17, 74))])
    assert len(found) == 2
    assert not any(subject.get("appearance_joins") for subject in found)


def test_relinked_tracklet_continues_its_subject_and_says_so(tmp_path):
    _, found = walked_out_and_back(EventStore(tmp_path), lambda event: [
        relinked(event, second, x) for second, x in ((15, 70), (16, 72), (17, 74))])
    assert len(found) == 1
    assert found[0]["observation_count"] == 8
    assert [(join["gap_seconds"], join["similarity"]) for join in found[0]["appearance_joins"]] == [(12.0, .82)]


@pytest.mark.parametrize("case", ["seen_elsewhere", "seen_in_gap", "other_pass", "other_label", "explained_by_position"])
def test_relinked_tracklet_does_not_hide_a_second_object(tmp_path, case):
    before = None
    extra = {}
    source = "run:1"
    if case == "seen_elsewhere":
        # Another pass still sees the first person at the gate as the tracklet begins.
        before = lambda event: [observation(15.2)]
    elif case == "seen_in_gap":
        # Refinement saw the first person still at the gate while tracking had lost them.
        before = lambda event: [observation(10)]
    elif case == "other_pass":
        # Track 1 of another pass is someone else, elsewhere.
        before = lambda event: [observation(second, f"tracking:{event['id']}:other:1", 40, source="tracking")
                                for second in (3.5, 4, 4.5)]
        source = "other:1"
    elif case == "other_label":
        extra = {"label": "dog"}
    else:
        # Someone was standing where the tracklet begins: position decides.
        before = lambda event: [tracked(event, second, 70, track=3) for second in (13, 14)]
    _, found = walked_out_and_back(EventStore(tmp_path), lambda event: [
        relinked(event, second, x, source=source, **extra) for second, x in ((15, 70), (16, 72), (17, 74))], before)
    first = next(subject for subject in found if subject["first_seen_at"].endswith(":00:00+00:00"))
    # The returning tracklet stays its own object.
    assert all(sighting["box"]["x1"] < 70 for sighting in first["observations"])
    assert not any(subject.get("appearance_joins") for subject in found)


@pytest.mark.parametrize("order", ["before", "after"])
def test_relink_is_refused_or_undone_when_the_subject_stayed_put(tmp_path, order):
    # Refinement still sees the first person at the gate while the tracklet
    # walks elsewhere: whichever is stored first, they are two people.
    store = EventStore(tmp_path)
    event = add(store, [observation(0)])
    store.record_scene_observations(event["id"], [tracked(event, second) for second in (.5, 1, 2, 3)])
    stayed = [observation(13.5), observation(16.5)]
    back = [relinked(event, second, x) for second, x in ((15, 70), (16, 72), (17, 74))]
    for batch in ((stayed, back) if order == "before" else (back, stayed)):
        store.record_scene_observations(event["id"], batch)
    found = subjects(store, event)
    assert len(found) == 2
    assert not any(subject.get("appearance_joins") for subject in found)
    returning = next(subject for subject in found if subject["first_seen_at"].endswith(":00:15+00:00"))
    assert all(sighting["box"]["x1"] >= 70 for sighting in returning["observations"])
    if order == "after":
        # The separated tracklet keeps its own track: replay leaves it apart.
        store.record_scene_observations(event["id"], back)
        assert len(subjects(store, event)) == 2


def test_relink_joins_only_where_the_tracklet_explains_other_passes(tmp_path):
    # Refinement sees the returning person beside the tracklet: one person.
    _, found = walked_out_and_back(EventStore(tmp_path), lambda event: [
        relinked(event, second, x) for second, x in ((15, 70), (16, 72), (17, 74))] + [observation(16.5, "recorded:B", 73)])
    assert len(found) == 1
    assert len(found[0]["appearance_joins"]) == 1


def test_relink_never_joins_an_operator_corrected_subject(tmp_path):
    def lock(event):
        with store._connect() as conn:
            conn.execute("update scene_objects set association_locked=1")
        return []
    store = EventStore(tmp_path)
    _, found = walked_out_and_back(store, lambda event: [
        relinked(event, second, x) for second, x in ((15, 70), (16, 72), (17, 74))], lock)
    assert len(found) == 2
    assert not any(subject.get("appearance_joins") for subject in found)


def test_relink_never_hides_someone_who_stayed_while_the_tracklet_walked_on(tmp_path):
    # The returning tracklet is followed further by refinement; the first
    # person is then seen still at the gate. The link no longer holds.
    store = EventStore(tmp_path)
    event, found = walked_out_and_back(store, lambda event: [
        relinked(event, second, x) for second, x in ((15, 70), (16, 72), (17, 74))]
        + [observation(second, "recorded:B", 74) for second in (17.5, 19, 22)])
    assert len(found) == 1
    store.record_scene_observations(event["id"], [observation(16)])
    found = subjects(store, event)
    assert len(found) == 2
    assert not any(subject.get("appearance_joins") for subject in found)
    stayed = next(subject for subject in found if any(sighting["box"]["x1"] == 10 for sighting in subject["observations"]))
    assert all(sighting["box"]["x1"] == 10 for sighting in stayed["observations"])


def test_relink_chain_lists_one_object_and_alerts_name_it(tmp_path):
    store = EventStore(tmp_path)
    event, found = walked_out_and_back(store, lambda event: [
        relinked(event, second, x, alert_eligible=True, alert_reasons=[]) for second, x in ((15, 70), (16, 72))]
        + [relinked(event, second, x, track=9, source="run:7") for second, x in ((40, 40), (41, 42))])
    assert len(found) == 1
    assert [join["at"][-11:-6] for join in found[0]["appearance_joins"]] == ["00:15", "00:40"]
    incident = store.scene_incident(event_id=event["id"])
    named = {item["object_id"] for decision in incident["alert_decisions"] for item in decision.get("objects", [])}
    assert named == {found[0]["id"]}


def test_relink_counts_hidden_sightings_of_the_earlier_object(tmp_path):
    # Low-confidence sightings are not listed, but still place the first
    # person at the gate while the tracklet walks elsewhere.
    _, found = walked_out_and_back(EventStore(tmp_path), lambda event: [
        relinked(event, second, x) for second, x in ((15, 70), (16, 72), (17, 74))],
        lambda event: [tracked(event, second, confidence=.3, confidence_threshold=.5, confidence_eligible=False)
                       for second in (8, 12, 16)])
    assert len(found) == 2
    assert not any(subject.get("appearance_joins") for subject in found)


def test_relink_claimed_twice_is_followed_by_neither(tmp_path):
    # Two tracklets recognised as the same earlier person cannot both be them.
    _, found = walked_out_and_back(EventStore(tmp_path), lambda event: [
        relinked(event, second, x) for second, x in ((15, 70), (16, 72))]
        + [relinked(event, second, x, track=8) for second, x in ((15.5, 40), (16.5, 42))])
    assert len(found) == 3
    assert not any(subject.get("appearance_joins") for subject in found)


def test_relinked_object_is_not_drawn_across_the_gap(tmp_path):
    _, found = walked_out_and_back(EventStore(tmp_path), lambda event: [
        relinked(event, second, x) for second, x in ((15, 70), (16, 72))])
    intervals = found[0]["visible_intervals"]
    assert len(intervals) == 2
    assert intervals[0]["end_at"].endswith(":00:03+00:00") and intervals[1]["start_at"].endswith(":00:15+00:00")


def test_correcting_a_relinked_object_shows_both_parts_again(tmp_path):
    store = EventStore(tmp_path)
    event, found = walked_out_and_back(store, lambda event: [
        relinked(event, second, x) for second, x in ((15, 70), (16, 72))])
    assert len(found) == 1
    with store._connect() as conn:
        conn.execute("update scene_objects set association_locked=1 where id=?", (found[0]["id"],))
    assert len(subjects(store, event)) == 2


def test_relinked_object_reappears_in_the_activity_story(tmp_path):
    store = EventStore(tmp_path)
    event, found = walked_out_and_back(store, lambda event: [
        relinked(event, second, x) for second, x in ((15, 70), (16, 72))])
    activity = [(item["kind"], item["captured_at"][-11:-6]) for item in store.scene_incident(event_id=event["id"])["activity"]
                if item["object_id"] == found[0]["id"]]
    assert ("appeared", "00:15") in activity
    assert not any(at == "00:15" and kind != "appeared" for kind, at in activity)


def test_relink_claimed_by_an_unlisted_tracklet_too_is_not_followed(tmp_path):
    # Another tracklet also recognised as track 1 was placed by position on
    # someone else; the one left must not claim track 1 alone.
    _, found = walked_out_and_back(EventStore(tmp_path), lambda event: [
        relinked(event, second, x) for second, x in ((15, 70), (16, 72))]
        + [relinked(event, second, 40, track=8) for second in (15.5, 16.5)],
        lambda event: [tracked(event, second, 40, track=3) for second in (14, 14.5, 15)])
    assert not any(subject.get("appearance_joins") for subject in found)


def test_finished_track_uses_only_its_camera_after_identity_connection(tmp_path):
    from tests.scene_activity_helpers import record_person_motion
    from tests.test_scene_history_extent import event as camera_event

    store = EventStore(tmp_path)
    gate = camera_event(store, at=BASE, camera="gate", observations=[tracked({"id": 1}, 0, 10)])
    drive = camera_event(store, at=BASE + 20, camera="drive", observations=[tracked({"id": 2}, 20, 70)])
    for event in (gate, drive):
        record_person_motion(store, event["id"])
        store.update_scene_identities(event["id"], [{"identity_id": 3, "status": "confirmed"}])
    assert len(set(aliases(store).values())) == 1

    # The new person on Gate happens to be at the same coordinates as
    # the known person on Drive. Only Drive has a track there.
    finish_tracking(store, gate, [], state="active")
    store.record_scene_observations(gate["id"], [observation(20.2, "recorded:B", 72)])
    before = aliases(store)
    assert len(set(before.values())) == 2
    finish_tracking(store, gate, [])
    assert aliases(store) == before
    assert len(subjects(store, gate)) == 2


@pytest.mark.parametrize("barrier", ["sighting", "episode", "incoming"])
def test_finished_track_respects_recording_barriers(tmp_path, barrier):
    store = EventStore(tmp_path)
    event = add(store, [observation(5.8)])
    gap = {"start_epoch": BASE + 5.85, "end_epoch": BASE + 5.95, "reason": "recording_unavailable"}
    if barrier == "episode":
        with store._connect() as conn:
            conn.execute("update scene_episodes set coverage_json=json_set(coverage_json,'$.gaps',json(?))",
                         (json.dumps([gap]),))
    extra = {"association_after_epoch": gap["end_epoch"]} if barrier == "sighting" else {}
    store.update_object_tracking(event["id"], {
        "state": "complete",
        "scene_observations": [tracked(event, t, **extra) for t in (6, 6.5, 7)],
        "coverage_gaps": [gap] if barrier == "incoming" else [],
    })
    assert len(subjects(store, event)) == 2
    assert len(set(aliases(store).values())) == 2


def test_find_similar_uses_visible_crop_order_after_cover_promotion(tmp_path):
    from survng.app.semantic_search import semantic_event_objects

    store = EventStore(tmp_path)
    first = observation(0, "recorded:A", 10, confidence=.8, track_id=1)
    second = observation(0, "recorded:B", 70, track_id=2)
    event = store.add_event("gate", "motion", created_at=datetime.fromtimestamp(BASE, timezone.utc).isoformat(),
                            objects_json=json.dumps([first, {"status": "metadata"}, second]))
    store.record_scene_observations(event["id"], [tracked(event, .5, 10, confidence=.95)])
    store.promote_tracking_cover(event["id"], snapshot_path="snapshots/test.jpg", captured_at=BASE + 1,
                                 frame_width=100, frame_height=100, tracked_objects=[second], cover_metrics={})
    crops = semantic_event_objects(store.get(event["id"]))
    assert [crop["track_id"] for crop in crops] == [2]
    by_x = {s["observations"][0]["box"]["x1"]: s for s in subjects(store, event)}
    assert by_x[10]["object_index"] is None
    assert by_x[70]["object_index"] == 0


def test_confirmed_label_protects_against_appearance_join(tmp_path):
    store = EventStore(tmp_path)
    event = add(store, [tracked({"id": 1}, 0)])
    incident = store.scene_incident(event_id=event["id"])
    store.correct_scene_incident(incident["id"], incident["revision"], {
        "operation": "label", "object_id": incident["scene_objects"][0]["id"], "label": "person"})
    store.record_scene_observations(event["id"], [relinked(event, 12, 70), relinked(event, 13, 70)])
    assert len(subjects(store, event)) == 2


def test_relabelled_live_subject_stays_visible_beside_main_track(tmp_path):
    store = EventStore(tmp_path)
    event = add(store, [observation(0, "live:L", 10, source="live_fast_path", label="truck"),
                        car(.5, "recorded:A", 22)])
    incident = store.scene_incident(event_id=event["id"])
    live = next(s for s in incident["scene_objects"] if s["label"] == "truck")
    corrected = store.correct_scene_incident(incident["id"], incident["revision"], {
        "operation": "label", "object_id": live["id"], "label": "car"})
    assert len(corrected["scene_objects"]) == 2
    assert corrected["covered_live_subjects"] == []


def test_replaced_detection_slot_cannot_search_for_another_subject(tmp_path):
    store = EventStore(tmp_path)
    event = store.add_event("gate", "motion", created_at=datetime.fromtimestamp(BASE, timezone.utc).isoformat(),
                            objects_json=json.dumps([observation(0, "recorded:A", 10)]))
    store.replace_detected_objects(event["id"], json.dumps([observation(0, "recorded:B", 70)]),
                                   expected_snapshot_path="")
    by_x = {s["observations"][0]["box"]["x1"]: s for s in subjects(store, event)}
    assert by_x[10]["object_index"] is None
    assert by_x[70]["object_index"] == 0
