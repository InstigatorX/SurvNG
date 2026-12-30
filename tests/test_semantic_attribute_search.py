"""Person attribute filters across the semantic index, service and route."""

import json
import os
import sqlite3
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from survng.app.config import SemanticSearchConfig
from survng.app.semantic_attributes import (
    ATTRIBUTE_RULE,
    DEFAULT_PERSON_ATTRIBUTES,
    attribute_fingerprints,
    build_attribute_bank,
)
from survng.app.semantic_routes import (
    SemanticRouteDependencies,
    SemanticSearchRequest,
    create_semantic_router,
)
from survng.app.semantic_search import (
    SemanticAttributeError,
    SemanticAttributeQuery,
    SemanticEvidence,
    SemanticIndex,
    SemanticModelIdentity,
    SemanticSearchService,
    semantic_query_plan,
)

CLASS_KEYS = [item.key for group in DEFAULT_PERSON_ATTRIBUTES for item in group.classes]
GENERIC = len(CLASS_KEYS)  # axis every query and crop shares, so ranking is defined
DIMENSIONS = len(CLASS_KEYS) + 2
PHRASE_AXES = {
    phrase: CLASS_KEYS.index(item.key)
    for group in DEFAULT_PERSON_ATTRIBUTES
    for item in group.classes
    for phrase in item.phrases
}


def encode_text(texts):
    rows = []
    for text in texts:
        vector = np.zeros(DIMENSIONS, dtype=np.float32)
        axis = next((axis for phrase, axis in PHRASE_AXES.items() if phrase in text), GENERIC)
        vector[axis] = 1.0
        rows.append(vector / np.linalg.norm(vector))
    return np.stack(rows)


def crop(*classes):
    vector = np.full(DIMENSIONS, 0.01, dtype=np.float32)
    vector[GENERIC] = 0.5
    for key in classes:
        vector[CLASS_KEYS.index(key)] += 0.4
    return vector / np.linalg.norm(vector)


IDENTITY = SemanticModelIdentity("test", "model-a", "prep-a", DIMENSIONS)
THRESHOLDS = {"hat": 0.6, "helmet": 0.6, "shorts": 0.6, "trousers": 0.6, "female": 0.6, "male": 0.6}


@pytest.fixture
def index(tmp_path):
    path = tmp_path / "events.db"
    with sqlite3.connect(path) as connection:
        connection.execute("create table events (id integer primary key)")
        connection.executemany("insert into events(id) values (?)", [(event,) for event in range(1, 7)])
    index = SemanticIndex(path)
    evidence = [
        SemanticEvidence(1, "gate", "2026-01-01T00:00:01+00:00", "object_crop", "person:0", "1.jpg", "person", (0, 0, 10, 40)),
        SemanticEvidence(2, "gate", "2026-01-01T00:00:02+00:00", "object_crop", "person:0", "2.jpg", "person", (0, 0, 10, 40)),
        SemanticEvidence(3, "gate", "2026-01-01T00:00:03+00:00", "object_crop", "car:0", "3.jpg", "car", (0, 0, 40, 40)),
        SemanticEvidence(4, "gate", "2026-01-01T00:00:04+00:00", "full_frame", "frame", "4.jpg"),
        SemanticEvidence(5, "yard", "2026-01-01T00:00:05+00:00", "object_crop", "person:0", "5.jpg", "person", (0, 0, 10, 40)),
    ]
    vectors = [
        crop("hat", "shorts", "female"),
        crop("bare_head", "shorts", "male"),
        crop("hat"),  # a car that "looks like" a hat must never match
        crop("hat"),  # whole frames never carry person attributes
        crop("hat", "trousers", "male"),
    ]
    index.upsert(evidence, np.stack(vectors), IDENTITY)
    return index


@pytest.fixture
def bank():
    return build_attribute_bank(encode_text, IDENTITY.generation, thresholds=THRESHOLDS)


def run(index, bank, required, *, cached=True, plan_text="person", min_crop_height=0):
    if not cached:
        index._vector_cache_disabled_until = time.monotonic() + 3600
    plan = semantic_query_plan(plan_text)
    return index.search(
        encode_text(list(plan.prompts.values())), IDENTITY,
        query_plan=plan,
        attributes=SemanticAttributeQuery(bank, tuple(required), min_crop_height),
    )


@pytest.mark.parametrize("cached", [True, False])
def test_required_attributes_keep_only_matching_person_crops(index, bank, cached):
    assert {hit.event_id for hit in run(index, bank, ["hat"], cached=cached)} == {1, 5}
    assert {hit.event_id for hit in run(index, bank, ["hat", "shorts"], cached=cached)} == {1}
    # Same group ORs, different groups AND.
    assert {hit.event_id for hit in run(index, bank, ["shorts", "trousers"], cached=cached)} == {1, 2, 5}
    assert {hit.event_id for hit in run(index, bank, ["helmet"], cached=cached)} == set()


@pytest.mark.parametrize("cached", [True, False])
def test_hits_are_tagged_only_for_person_crops(index, bank, cached):
    hits = {hit.event_id: hit for hit in run(index, bank, [], cached=cached)}
    assert set(hits) == {1, 2, 3, 4, 5}
    assert set(hits[1].attributes) == {"hat", "shorts", "female"}
    assert set(hits[5].attributes) == {"hat", "trousers", "male"}
    assert hits[3].attributes is None and hits[4].attributes is None
    # Attribute columns never leak into prompt component scores.
    assert all(not name.startswith("attribute:") for name in hits[1].component_scores)


@pytest.mark.parametrize("cached", [True, False])
def test_composed_query_path_applies_attribute_filter(index, bank, cached):
    hits = run(index, bank, ["trousers"], plan_text="white delivery truck", cached=cached)
    assert {hit.event_id for hit in hits} == {5}


@pytest.mark.parametrize("cached", [True, False])
def test_crops_below_the_calibrated_height_are_neither_matched_nor_tagged(index, bank, cached):
    # Person boxes in the fixture are 40 px tall.
    assert run(index, bank, ["hat"], cached=cached, min_crop_height=41) == []
    assert {hit.event_id for hit in run(index, bank, ["hat"], cached=cached, min_crop_height=40)} == {1, 5}
    hits = {hit.event_id: hit for hit in run(index, bank, [], cached=cached, min_crop_height=41)}
    assert hits[1].attributes is None and hits[5].attributes is None


def add_scene_tables(index, overrides):
    """Minimal scene tables so the effective-label rewrite actually runs."""
    with sqlite3.connect(index.database_path) as connection:
        connection.execute("create table scene_objects (id integer primary key, label_override text)")
        connection.execute("create table scene_observations (id text primary key, object_id integer, snapshot_path text)")
        for number, (observation_id, label) in enumerate(overrides.items(), start=1):
            connection.execute("insert into scene_objects values (?, ?)", (number, label))
            connection.execute("insert into scene_observations values (?, ?, '')", (observation_id, number))


@pytest.mark.parametrize("cached", [True, False])
def test_filter_uses_operator_corrected_labels_case_insensitively(index, bank, cached):
    index.upsert([
        SemanticEvidence(6, "gate", "2026-01-01T00:00:06+00:00", "object_crop", "scene:a", "6.jpg", "dog",
                         (0, 0, 10, 40), observation_id="obs-a"),
    ], np.stack([crop("hat", "shorts")]), IDENTITY)
    index.upsert([
        SemanticEvidence(2, "gate", "2026-01-01T00:00:02+00:00", "object_crop", "scene:b", "2b.jpg", "person",
                         (0, 0, 10, 40), observation_id="obs-b"),
    ], np.stack([crop("hat", "trousers")]), IDENTITY)
    # A dog corrected to "Person" becomes searchable; a person corrected to "Dog" does not.
    # cached=False covers the scan's own person clause, which must let corrected rows through.
    add_scene_tables(index, {"obs-a": " Person", "obs-b": "Dog", "obs-c": "person\t"})
    index.upsert([
        SemanticEvidence(3, "gate", "2026-01-01T00:00:03+00:00", "object_crop", "scene:c", "3c.jpg", "person",
                         (0, 0, 10, 40), observation_id="obs-c"),
    ], np.stack([crop("hat")]), IDENTITY)
    hits = run(index, bank, ["hat"], cached=cached)
    assert {hit.event_id for hit in hits} == {1, 5, 6}
    tagged = {hit.event_id: hit for hit in run(index, bank, [], cached=cached)}
    assert set(tagged[6].attributes) >= {"hat", "shorts"}
    # Filter and tags agree on odd operator input: "person\t" is neither.
    odd = [hit for hit in run(index, bank, [], cached=cached) if hit.observation_id == "obs-c"]
    assert len(odd) == 1 and odd[0].attributes is None


def test_mismatched_prototypes_are_rejected(index):
    small = SimpleNamespace(prototypes=np.ones((3, DIMENSIONS - 1), dtype=np.float32))
    with pytest.raises(ValueError, match="prototypes"):
        run(index, small, [])


# --- service -----------------------------------------------------------------


class Encoder:
    identity = IDENTITY

    def __init__(self):
        self.batches = []

    def encode_text(self, texts):
        self.batches.append(list(texts))
        return encode_text(texts)


def write_calibration(path, *, generation=IDENTITY.generation, thresholds=THRESHOLDS, rule=ATTRIBUTE_RULE):
    fingerprints = attribute_fingerprints(DEFAULT_PERSON_ATTRIBUTES, 50.0)
    path.write_text(json.dumps({
        "rule": rule,
        "generation": generation,
        "temperature": 50.0,
        "thresholds": thresholds,
        "attribute_fingerprints": {name: fingerprints[name] for name in thresholds},
    }))


def make_service(index, tmp_path, **config):
    service = SemanticSearchService(
        SemanticSearchConfig(enabled=True, attribute_calibration_path=str(tmp_path / "attrs.json"), **config),
        index, tmp_path, {},
    )
    service.encoder = Encoder()
    return service


def test_service_without_calibration_still_searches_untagged(index, tmp_path):
    service = make_service(index, tmp_path)
    hits = service.search_text("person")
    assert hits and all(hit.attributes is None for hit in hits)
    assert service._attribute_status(IDENTITY)["state"] == "missing"
    with pytest.raises(SemanticAttributeError, match="no calibration"):
        service.search_text("", attributes=["hat"])


def test_service_filters_tags_and_builds_bank_once(index, tmp_path):
    service = make_service(index, tmp_path)
    write_calibration(tmp_path / "attrs.json")

    status = service._attribute_status(IDENTITY)
    assert status["state"] == "ready"
    assert [group["key"] for group in status["groups"]] == ["gender", "headwear", "lower_clothing"]

    assert {hit.event_id for hit in service.search_text("", attributes=["hat"])} == {1, 5}
    assert {hit.event_id for hit in service.search_text("person", attributes=["hat", "shorts"])} == {1}
    prompt_batches = [batch for batch in service.encoder.batches if len(batch) > 10]
    assert len(prompt_batches) == 1, "the attribute bank is encoded once per calibration"


def test_service_rejects_unknown_or_uncalibrated_attributes(index, tmp_path):
    service = make_service(index, tmp_path)
    write_calibration(tmp_path / "attrs.json", thresholds={"hat": 0.6})
    with pytest.raises(SemanticAttributeError, match="backpack"):
        service.search_text("person", attributes=["backpack"])
    with pytest.raises(SemanticAttributeError, match="sparkles"):
        service.search_text("person", attributes=["sparkles"])


def test_service_reports_model_mismatch_and_old_calibrations(index, tmp_path):
    service = make_service(index, tmp_path)
    path = tmp_path / "attrs.json"
    write_calibration(path, generation="other:model")
    assert service._attribute_status(IDENTITY)["state"] == "model_mismatch"
    with pytest.raises(SemanticAttributeError, match="different Smart Search model"):
        service.search_text("", attributes=["hat"])

    write_calibration(path, rule=None)
    stat = path.stat()
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))
    status = service._attribute_status(IDENTITY)
    assert status["state"] == "invalid" and "re-run" in status["detail"]


def test_service_reloads_calibration_when_the_file_changes(index, tmp_path):
    service = make_service(index, tmp_path)
    path = tmp_path / "attrs.json"
    write_calibration(path, thresholds={"hat": 0.6})
    assert [g["key"] for g in service._attribute_status(IDENTITY)["groups"]] == ["headwear"]
    write_calibration(path, thresholds={"hat": 0.6, "shorts": 0.6})
    stat = path.stat()
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))
    assert [g["key"] for g in service._attribute_status(IDENTITY)["groups"]] == ["headwear", "lower_clothing"]
    assert {hit.event_id for hit in service.search_text("", attributes=["shorts"])} == {1, 2}


def test_service_honours_the_off_switch(index, tmp_path):
    service = make_service(index, tmp_path, person_attributes=False)
    write_calibration(tmp_path / "attrs.json")
    assert service._attribute_status(IDENTITY)["state"] == "off"
    assert all(hit.attributes is None for hit in service.search_text("person"))
    with pytest.raises(SemanticAttributeError, match="turned off"):
        service.search_text("person", attributes=["hat"])


def test_default_calibration_path_sits_beside_the_database(index, tmp_path):
    service = SemanticSearchService(SemanticSearchConfig(enabled=True), index, tmp_path, {})
    assert service._attribute_calibration_path() == index.database_path.parent / "semantic-attributes.json"


def test_bank_failure_keeps_plain_search_working_and_backs_off(index, tmp_path):
    service = make_service(index, tmp_path)
    write_calibration(tmp_path / "attrs.json")
    attempts = []

    def failing_encode(texts):
        if len(texts) > 10:
            attempts.append(len(texts))
            raise RuntimeError("encoder worker crashed")
        return encode_text(texts)

    service.encoder.encode_text = failing_encode
    hits = service.search_text("person")
    assert hits and all(hit.attributes is None for hit in hits)
    service.search_text("person")
    assert len(attempts) == 1, "a failed prompt encode is not retried on every search"
    assert service._attribute_status(IDENTITY)["state"] == "error"
    with pytest.raises(RuntimeError, match="temporarily unavailable"):
        service.search_text("", attributes=["hat"])


def test_service_applies_the_calibrated_minimum_crop_height(index, tmp_path):
    service = make_service(index, tmp_path)
    path = tmp_path / "attrs.json"
    write_calibration(path)
    payload = json.loads(path.read_text())
    payload["min_crop_height"] = 48
    path.write_text(json.dumps(payload))
    assert service.search_text("", attributes=["hat"]) == []
    assert all(hit.attributes is None for hit in service.search_text("person"))


def test_status_includes_attribute_state(index, tmp_path):
    service = make_service(index, tmp_path)
    write_calibration(tmp_path / "attrs.json")
    assert service.status()["attributes"]["state"] == "ready"


# --- route -------------------------------------------------------------------


def make_text_handler(search_text):
    manager = SimpleNamespace(
        semantic_search=SimpleNamespace(search_text=search_text),
        events=SimpleNamespace(
            get_many=Mock(return_value=[{"id": 9, "camera_id": "yard", "kind": "object", "created_at": "2026-01-01T00:00:00+00:00"}]),
            scene_incident_metadata=Mock(return_value={}),
        ),
        config=SimpleNamespace(base_path="", semantic_search=SimpleNamespace(max_results=50)),
    )
    dependencies = SemanticRouteDependencies(
        get_manager=lambda: manager, manager_lock=threading.RLock(), recording_preview_path=Mock(),
    )
    return create_semantic_router(dependencies).handlers["semantic_search"]


def hit(**overrides):
    values = dict(
        event_id=9, score=0.5, rank_score=0.5, match_strength="visual_similarity",
        component_scores={"full": 0.5}, source_kind="object_crop", source_key="person:0",
        object_label="person", bbox=[1, 2, 3, 4], observation_id="", attributes={"hat": 0.81},
    )
    values.update(overrides)
    return SimpleNamespace(**values)


def test_route_passes_attributes_and_returns_tags():
    search_text = Mock(return_value=[hit()])
    handler = make_text_handler(search_text)
    payload = handler(SemanticSearchRequest(query="", attributes=["hat", " hat ", "shorts"]))
    assert search_text.call_args.kwargs["attributes"] == ["hat", "shorts"]
    assert payload["attributes"] == ["hat", "shorts"]
    assert payload["results"][0]["attributes"] == {"hat": 0.81}


def test_route_omits_attributes_for_plain_searches():
    search_text = Mock(return_value=[hit(attributes=None)])
    payload = make_text_handler(search_text)(SemanticSearchRequest(query="red jacket"))
    assert "attributes" not in search_text.call_args.kwargs
    assert payload["results"][0]["attributes"] == {}


def test_route_maps_attribute_errors_to_bad_request():
    handler = make_text_handler(Mock(side_effect=SemanticAttributeError("Unknown attribute: x")))
    with pytest.raises(HTTPException) as raised:
        handler(SemanticSearchRequest(query="", attributes=["x"]))
    assert raised.value.status_code == 400


def test_request_needs_a_query_or_attributes():
    with pytest.raises(ValidationError):
        SemanticSearchRequest(query="   ")
    with pytest.raises(ValidationError):
        SemanticSearchRequest(query="", attributes=["  "])
    assert SemanticSearchRequest(attributes=["hat"]).query == ""


@pytest.mark.parametrize("cached", [True, False])
def test_crops_without_a_usable_box_are_neither_matched_nor_tagged(index, bank, cached):
    # Calibration can only label crops it can cut out, so search uses the same population.
    index.upsert([
        SemanticEvidence(6, "gate", "2026-01-01T00:00:06+00:00", "object_crop", "person:1", "6.jpg", "person"),
        SemanticEvidence(6, "gate", "2026-01-01T00:00:06+00:00", "object_crop", "person:2", "6.jpg", "person",
                         (5, 0, 5, 40)),
    ], np.stack([crop("hat", "shorts"), crop("hat", "shorts")]), IDENTITY)
    hits = run(index, bank, ["hat"], cached=cached)
    assert {hit.event_id for hit in hits} == {1, 5}
    tagged = [hit for hit in run(index, bank, [], cached=cached) if hit.event_id == 6]
    assert len(tagged) == 2 and all(hit.attributes is None for hit in tagged)


def test_retry_backoff_belongs_to_the_bank_that_failed(index, tmp_path):
    service = make_service(index, tmp_path)
    path = tmp_path / "attrs.json"
    write_calibration(path, thresholds={"hat": 0.6})
    assert {hit.event_id for hit in service.search_text("", attributes=["hat"])} == {1, 5}

    original = service.encoder.encode_text

    def failing_encode(texts):
        if len(texts) > 10:
            raise RuntimeError("encoder worker crashed")
        return original(texts)

    def touch(thresholds):
        write_calibration(path, thresholds=thresholds)
        stat = path.stat()
        os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))

    service.encoder.encode_text = failing_encode
    touch({"hat": 0.6, "shorts": 0.6})  # a new bank that fails to build
    with pytest.raises(RuntimeError):
        service.search_text("", attributes=["shorts"])
    assert service._attribute_status(IDENTITY)["state"] == "error"

    touch({"hat": 0.6})  # back to the cached, working bank
    assert service._attribute_status(IDENTITY)["state"] == "ready"
    assert {hit.event_id for hit in service.search_text("", attributes=["hat"])} == {1, 5}

    service.encoder.encode_text = original
    touch({"hat": 0.6, "trousers": 0.6})  # a different new bank is tried at once
    assert {hit.event_id for hit in service.search_text("", attributes=["trousers"])} == {5}


def test_calibration_reload_notices_a_same_size_atomic_replacement(index, tmp_path):
    service = make_service(index, tmp_path)
    path = tmp_path / "attrs.json"
    write_calibration(path, thresholds={"hat": 0.6})
    assert [g["key"] for g in service._attribute_status(IDENTITY)["groups"]] == ["headwear"]
    stat = path.stat()
    replacement = tmp_path / "attrs.json.new"
    write_calibration(replacement, thresholds={"hat": 0.7})  # same size, new inode
    os.utime(replacement, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    os.replace(replacement, path)
    calibration, _error = service._current_attribute_calibration()
    assert calibration.thresholds == {"hat": 0.7}
