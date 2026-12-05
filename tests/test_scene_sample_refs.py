"""Stored scene samples keep observation ids instead of copies, losslessly."""
import copy
import json
from datetime import datetime, timezone

import pytest

from survng.app.detector import objects_to_json
from survng.app.events import EventStore
from survng.app.scene_sample_refs import compact_scene_samples, expand_scene_samples
from tests.test_scene_establishment import acquire, confirmation_result, processor


def observation(key, x):
    return {"id": key, "label": "person", "box": {"x1": x, "y1": 1, "x2": x + 5, "y2": 9}}


def batch(observations, samples, **extra):
    return {"status": "scene_observations", "observations": observations, "samples": samples, **extra}


def test_copies_become_ids_and_expand_back_exactly():
    a, b = observation("a", 1), observation("b", 2)
    objects = [
        {"label": "person", "confidence": 0.9},
        batch([a, b], [
            {"id": "s1", "captured_epoch": 1.0, "observations": [copy.deepcopy(b), copy.deepcopy(a)]},
            {"id": "s2", "captured_epoch": 2.0, "observations": []},
        ], coverage={"state": "sampled"}),
        {"status": "motion_qualification", "motion_qualification": {"accepted": True}},
    ]
    original = copy.deepcopy(objects)

    compacted = compact_scene_samples(objects)

    assert objects == original  # input untouched
    samples = compacted[1]["samples"]
    assert samples[0] == {"id": "s1", "captured_epoch": 1.0, "observation_refs": ["b", "a"]}
    assert samples[1] == {"id": "s2", "captured_epoch": 2.0, "observation_refs": []}
    assert compacted[0] == objects[0] and compacted[2] == objects[2]
    assert expand_scene_samples(compacted) == original


@pytest.mark.parametrize("case", ["differs", "missing", "duplicate_id", "no_id", "number_type", "unhashable_id"])
def test_a_sample_that_cannot_be_referenced_exactly_is_kept_whole(case):
    a = observation("a", 1)
    copy_of_a = copy.deepcopy(a)
    batch_observations = [a]
    if case == "differs":
        copy_of_a["box"]["x1"] = 99
    elif case == "missing":
        batch_observations = []
    elif case == "duplicate_id":
        batch_observations = [a, observation("a", 7)]
    elif case == "number_type":
        a["box"]["x1"] = 1.0  # the copy keeps the int 1: equal in Python, not as stored JSON
    elif case == "unhashable_id":
        a["id"] = copy_of_a["id"] = ["a"]
    else:
        del a["id"]
        del copy_of_a["id"]
    objects = [batch(batch_observations, [{"id": "s1", "observations": [copy_of_a]}])]

    compacted = compact_scene_samples(objects)

    assert compacted == objects
    assert expand_scene_samples(compacted) == objects


def test_expanded_observations_are_independent_copies():
    a = observation("a", 1)
    compacted = compact_scene_samples([batch([a], [{"id": "s1", "observations": [copy.deepcopy(a)]},
                                                   {"id": "s2", "observations": [copy.deepcopy(a)]}])])
    expanded = expand_scene_samples(compacted)
    expanded[0]["samples"][0]["observations"][0]["box"]["x1"] = 50
    assert expanded[0]["samples"][1]["observations"][0]["box"]["x1"] == 1
    assert expanded[0]["observations"][0]["box"]["x1"] == 1


def test_incident_api_shows_sample_observations_as_before():
    from survng.app.incident_presenter import _event_row
    a = observation("a", 1)
    stored = objects_to_json([batch([a], [{"id": "s1", "observations": [copy.deepcopy(a)]}])])
    assert "observation_refs" in stored
    event = _event_row({"id": 1, "camera_id": "gate", "objects_json": stored, "created_at": "2026-01-01T00:00:00+00:00"})
    sample = next(item for item in event["objects"] if item.get("status") == "scene_observations")["samples"][0]
    assert sample == {"id": "s1", "observations": [a]}


def test_ledger_shaped_samples_keep_their_own_observation_ids():
    a = observation("a", 1)
    objects = [batch([a], [{"id": "s1", "observation_ids": ["a"], "observations": [copy.deepcopy(a)]}])]
    compacted = compact_scene_samples(objects)
    assert compacted[0]["samples"][0] == {"id": "s1", "observation_ids": ["a"], "observation_refs": ["a"]}
    assert expand_scene_samples(compacted) == objects
    # A sample that still has its observations is never rewritten on the way out.
    assert expand_scene_samples(objects) == objects


def test_expanding_never_drops_an_unresolved_id():
    compacted = [batch([observation("a", 1)], [{"id": "s1", "observation_refs": ["a", "gone"]}])]
    assert expand_scene_samples(compacted) == compacted


def test_other_shapes_pass_through_unchanged():
    malformed = [{"status": "scene_observations", "observations": 5, "samples": [{"id": "s1", "observations": []}]}]
    assert expand_scene_samples(compact_scene_samples(malformed)) == malformed  # no error, nothing lost
    for objects in ([], [{"label": "car"}], [{"status": "scene_observations", "observations": []}], {"not": "a list"}):
        assert compact_scene_samples(objects) == objects
        assert expand_scene_samples(objects) == objects


def test_stored_incident_keeps_ids_and_admits_exactly_as_with_copies(tmp_path):
    """The serializer change must not alter what scene admission records."""

    def admit(root, serializer):
        root.mkdir()
        store = EventStore(root)
        acquire(store, root)
        with store._connect() as conn:
            conn.execute("update scene_candidate_jobs set available_at_epoch=0")
        job = store.claim_scene_candidate("gate", lease_owner="test")
        qualification = {
            "scene_confirmation": True, "scene_seed_sample_ids": job["seed_sample_ids"],
            "scene_candidate_id": job["id"], "scene_candidate_lease_owner": "test",
            "scene_candidate_lease_token": job["lease_token"],
            "detection_intent_id": "verification:" + job["id"],
        }
        handler = processor(store, confirmation_result(), root)
        handler.object_serializer = serializer
        outcome = handler.refine("scene/confirmation", "", datetime.fromtimestamp(1000, timezone.utc),
                                 qualification, existing_event_id=None)
        incident = store.scene_incident(event_id=outcome.event_id)
        with store._connect() as conn:
            stored = json.loads(conn.execute("select objects_json from events where id=?",
                                             (outcome.event_id,)).fetchone()[0])
            ledger = {
                table: sorted(tuple(row) for row in conn.execute(query))
                for table, query in {
                    "acquired_samples": "select id, camera_id, captured_epoch, status from acquired_samples",
                    "acquired_observations": "select id, captured_epoch, payload_json from acquired_observations",
                    "scene_observations": "select id, event_id, payload_json from scene_observations",
                }.items()
            }
            # Object ids are random; compare which observations share an object.
            grouping = sorted(
                tuple(sorted(row[0].split(","))) for row in conn.execute(
                    "select group_concat(id) from scene_observations group by object_id")
            )
            ledger["objects"] = grouping
        summary = {
            "establishment": incident["establishment"]["status"],
            "activity": sorted(item["kind"] for item in incident["activity"]),
            "observations": sorted(o["id"] for s in incident["scene_objects"] for o in s["observations"]),
        }
        return stored, ledger, summary

    plain = admit(tmp_path / "plain", json.dumps)
    compact = admit(tmp_path / "compact", objects_to_json)

    batch_of = lambda stored: next(item for item in stored if item.get("status") == "scene_observations")
    assert all("observations" in sample for sample in batch_of(plain[0])["samples"])
    compact_samples = batch_of(compact[0])["samples"]
    assert compact_samples and all("observation_refs" in s and "observations" not in s for s in compact_samples)
    # The motion decision record carries run timestamps; everything else matches.
    without_timing = lambda stored: [item for item in stored if item.get("status") != "motion_qualification"]
    assert expand_scene_samples(without_timing(compact[0])) == without_timing(plain[0])
    assert compact[1] == plain[1]
    assert compact[2] == plain[2]
    assert compact[2]["establishment"] == "established"
