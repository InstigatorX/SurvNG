import hashlib
import importlib.util
import json
import sqlite3
import sys
from pathlib import Path

import cv2
import numpy as np
import pytest

from survng.app.semantic_attributes import AttributeClass, AttributeGroup, build_attribute_bank
from survng.app.semantic_search import SemanticEvidence, SemanticIndex, SemanticModelIdentity

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "calibrate-semantic-attributes.py"
spec = importlib.util.spec_from_file_location("calibrate_semantic_attributes", SCRIPT)
calibration = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = calibration  # dataclasses resolve their module
spec.loader.exec_module(calibration)

DIMENSIONS = 16
GROUPS = (
    AttributeGroup(
        key="bag",
        classes=(AttributeClass("backpack", ("a backpack",)), AttributeClass("no_bag", ("no bag",))),
        reported=("backpack",),
    ),
    AttributeGroup(
        key="headwear",
        classes=(
            AttributeClass("hat", ("a hat",)),
            AttributeClass("helmet", ("a helmet",)),
            AttributeClass("bare_head", ("bare head",)),
        ),
        reported=("hat", "helmet"),
    ),
)


def hashed_encode_text(texts):
    rows = []
    for text in texts:
        seed = int.from_bytes(hashlib.sha256(text.encode()).digest()[:8], "little")
        rows.append(np.random.default_rng(seed).normal(size=DIMENSIONS))
    return np.asarray(rows, dtype=np.float32)


def unit(rng):
    vector = rng.normal(size=DIMENSIONS).astype(np.float32)
    return vector / np.linalg.norm(vector)


@pytest.fixture
def bank():
    return build_attribute_bank(hashed_encode_text, "model-a:prep-a", groups=GROUPS, temperature=20.0)


@pytest.fixture
def database(tmp_path):
    path = tmp_path / "events.db"
    with sqlite3.connect(path) as connection:
        connection.execute("create table events (id integer primary key)")
        connection.executemany("insert into events(id) values (?)", [(event,) for event in range(1, 7)])
    return path


def test_load_person_crops_keeps_only_person_object_crops(database):
    index = SemanticIndex(database)
    identity = SemanticModelIdentity("test", "model-a", "prep-a", DIMENSIONS)
    rng = np.random.default_rng(1)
    evidence = [
        SemanticEvidence(1, "gate", "2026-01-01T00:00:00+00:00", "object_crop", "person:0", "a.jpg", "person", (0, 0, 40, 120)),
        SemanticEvidence(2, "gate", "2026-01-01T00:00:01+00:00", "object_crop", "person:0", "b.jpg", "person", (0, 0, 10, 20)),
        SemanticEvidence(3, "gate", "2026-01-01T00:00:02+00:00", "object_crop", "car:0", "c.jpg", "car", (0, 0, 80, 80)),
        SemanticEvidence(4, "gate", "2026-01-01T00:00:03+00:00", "full_frame", "frame", "d.jpg"),
        SemanticEvidence(5, "yard", "2026-01-01T00:00:04+00:00", "object_crop", "person:0", "e.jpg", "person", (5, 5, 45, 130)),
    ]
    index.upsert(evidence, np.stack([unit(rng) for _ in evidence]), identity)
    other = SemanticModelIdentity("test", "model-b", "prep-a", DIMENSIONS)
    index.upsert(evidence[:1], np.stack([unit(rng)]), other)

    connection = sqlite3.connect(database)
    try:
        crops = calibration.load_person_crops(connection, identity, minimum_height=48)
        gate_only = calibration.load_person_crops(connection, identity, camera_ids=["gate"])
    finally:
        connection.close()

    assert [(crop.event_id, crop.bbox) for crop in crops] == [(1, (0, 0, 40, 120)), (5, (5, 5, 45, 130))]
    assert [crop.event_id for crop in gate_only] == [1, 2]
    assert crops[0].vector.shape == (DIMENSIONS,)


def test_uniform_only_inclusion_probability_is_sampling_fraction():
    probabilities = {"backpack": np.linspace(0, 1, 50)}
    positions, inclusion = calibration.stratified_sample(
        probabilities, per_share=0, uniform=10, rng=np.random.default_rng(0),
    )
    assert len(positions) == 10 == len(set(positions.tolist()))
    assert np.allclose(inclusion, 10 / 50)


def test_weighted_estimate_recovers_population_precision():
    """Horvitz-Thompson weights undo the deliberate over-sampling of high bins."""
    rng = np.random.default_rng(3)
    population = 4000
    scores = rng.beta(0.6, 1.6, size=population)
    truth = rng.random(population) < scores**2  # precision rises with score
    threshold = 0.6
    true_precision = truth[scores >= threshold].mean()
    naive, weighted = [], []
    for seed in range(60):
        positions, inclusion = calibration.stratified_sample(
            {"attr": scores}, per_share=8, uniform=20, rng=np.random.default_rng(seed),
        )
        chosen = scores[positions] >= threshold
        weights = 1.0 / inclusion
        naive.append(truth[positions][chosen].mean())
        weighted.append((weights * truth[positions])[chosen].sum() / weights[chosen].sum())
    assert abs(np.mean(weighted) - true_precision) < 0.02
    # Sanity check that the test is meaningful: the design does bias a naive estimate.
    assert abs(np.mean(naive) - true_precision) > abs(np.mean(weighted) - true_precision)


def test_build_sample_writes_crops_and_label_page(tmp_path, bank):
    rng = np.random.default_rng(5)
    image = np.full((200, 200, 3), 128, dtype=np.uint8)
    cv2.imwrite(str(tmp_path / "frame.jpg"), image)
    crops = [
        calibration.PersonCrop(row, row, "gate", "2026-01-01T00:00:00+00:00",
                               "frame.jpg" if row % 5 else "missing.jpg", (20, 20, 80, 180), unit(rng))
        for row in range(1, 41)
    ]

    def resolve(raw):
        path = tmp_path / raw
        if not path.exists():
            raise FileNotFoundError(raw)
        return path

    output = tmp_path / "out"
    sample = calibration.build_sample(crops, bank, output, resolve, per_share=1, uniform=10, seed=1, minimum_height=48)

    assert sample["population"] == 40
    assert sample["min_crop_height"] == 48
    assert sample["missing_media"] > 0
    assert sample["samples"], "expected labelled candidates"
    for item in sample["samples"]:
        assert (output / item["crop_file"]).is_file()
        assert 0 < item["inclusion_probability"] <= 1
        assert set(item["probabilities"]) == {"backpack", "hat", "helmet"}
        assert item["source_height"] == 160
    page = calibration.render_label_page({**sample, "camera": "</script><b>"})
    assert "</script><b>" not in page
    embedded = page.split('type="application/json">', 1)[1].split("</script>", 1)[0]
    assert json.loads(embedded)["generation"] == "model-a:prep-a"


def _sample_with(scores_by_id, groups=GROUPS):
    return {
        "generation": "g", "temperature": 20.0,
        "groups": calibration.group_definitions(build_attribute_bank(hashed_encode_text, "g", groups=groups)),
        "samples": [
            {"sample_id": sid, "inclusion_probability": 0.5, "probabilities": probabilities}
            for sid, probabilities in scores_by_id.items()
        ],
    }


def test_report_calibrates_and_excludes_unknown_and_rejected():
    scores = {}
    labels = {}
    for number in range(40):
        sid = str(number)
        backpack = 0.95 - number * 0.02
        scores[sid] = {"backpack": backpack, "hat": 0.5, "helmet": 0.1}
        labels[sid] = {"bag": "backpack" if number < 20 else "no_bag", "headwear": "unknown"}
    labels["0"] = {"reject": True}
    labels["1"]["bag"] = "unknown"
    labels["stale"] = {"bag": "backpack"}

    report = calibration.attribute_report(
        _sample_with(scores), labels, target_precision=0.9, minimum_support=15,
    )

    backpack = report["attributes"]["backpack"]
    assert backpack["labelled"] == 38
    assert backpack["positives"] == 18
    assert backpack["recommendation"] == "enable"
    assert backpack["at_calibrated"]["precision"] >= 0.9
    assert report["thresholds"]["backpack"] == backpack["calibrated_threshold"]
    assert report["attributes"]["hat"]["recommendation"] == "hide"
    assert "hat" not in report["thresholds"]
    assert report["rejected_crops"] == 1
    assert "backpack" in calibration.format_report(report)


def test_report_command_rejects_labels_from_another_generation(tmp_path):
    sample_path = tmp_path / "sample.json"
    labels_path = tmp_path / "labels.json"
    sample_path.write_text(json.dumps(_sample_with({})))
    labels_path.write_text(json.dumps({"generation": "other", "labels": {}}))
    with pytest.raises(SystemExit, match="different model generation"):
        calibration.main(["report", str(sample_path), str(labels_path)])


def test_report_hides_threshold_that_selects_nearly_everyone():
    # Scores carry no signal: a low target is "met" only by selecting all rows.
    rng = np.random.default_rng(9)
    scores, labels = {}, {}
    for number in range(80):
        sid = str(number)
        scores[sid] = {"backpack": float(rng.random()), "hat": 0.5, "helmet": 0.1}
        labels[sid] = {"bag": "backpack" if number % 2 else "no_bag", "headwear": "unknown"}

    report = calibration.attribute_report(
        _sample_with(scores), labels, target_precision=0.4, minimum_support=15,
    )

    backpack = report["attributes"]["backpack"]
    assert backpack["recommendation"] == "hide"
    assert backpack["reason"]
    assert "backpack" not in report["thresholds"]


def test_report_enables_common_attribute_that_separates_well():
    # 78% prevalence (like "male" on many cameras): precision 90% is barely
    # above the base rate, but the threshold still rejects most negatives.
    scores, labels = {}, {}
    for number in range(100):
        sid = str(number)
        positive = number < 78
        score = 0.6 + number * 0.004 if positive else 0.1 + number * 0.004
        if number in (80, 81):  # a couple of confident mistakes
            score = 0.9
        scores[sid] = {"backpack": score, "hat": 0.5, "helmet": 0.1}
        labels[sid] = {"bag": "backpack" if positive else "no_bag", "headwear": "unknown"}

    report = calibration.attribute_report(
        _sample_with(scores), labels, target_precision=0.9, minimum_support=15,
    )

    backpack = report["attributes"]["backpack"]
    assert backpack["recommendation"] == "enable", backpack
    point = backpack["at_calibrated"]
    assert point["precision"] >= 0.9 and point["recall"] >= 0.9 and point["specificity"] >= 0.5


def test_report_hides_precise_but_nearly_empty_threshold():
    # Only the single most confident crop is right ("vest"-like): precision is
    # perfect there but recall is far below the floor.
    scores, labels = {}, {}
    for number in range(60):
        sid = str(number)
        positive = number < 20
        score = 0.99 if number == 0 else 0.5 + (number % 7) * 0.01
        scores[sid] = {"backpack": score, "hat": 0.5, "helmet": 0.1}
        labels[sid] = {"bag": "backpack" if positive else "no_bag", "headwear": "unknown"}

    report = calibration.attribute_report(
        _sample_with(scores), labels, target_precision=0.9, minimum_support=15,
    )

    backpack = report["attributes"]["backpack"]
    assert backpack["recommendation"] == "hide"
    assert backpack["reason"].startswith("recall")


def test_choose_threshold_reports_thin_support():
    threshold, reason = calibration.choose_threshold(
        np.linspace(0, 1, 10), np.arange(10) > 7, np.ones(10),
        target_precision=0.9, minimum_support=15, minimum_recall=0.1, minimum_specificity=0.5,
    )
    assert threshold is None and reason == "2 positives < 15"


def test_media_resolver_reads_every_location_and_refuses_outside(tmp_path):
    primary = tmp_path / "storage"
    second = tmp_path / "disk2"
    outside = tmp_path / "elsewhere"
    for directory in (primary / "snapshots", second / "snapshots", outside):
        directory.mkdir(parents=True)
    for path in (primary / "snapshots" / "a.jpg", second / "snapshots" / "b.jpg", outside / "c.jpg"):
        path.write_bytes(b"jpg")
    resolver = calibration.MediaResolver(primary, [second])

    assert resolver("snapshots/a.jpg") == (primary / "snapshots" / "a.jpg").resolve()
    assert resolver(str(second / "snapshots" / "b.jpg")) == (second / "snapshots" / "b.jpg").resolve()
    with pytest.raises(PermissionError):
        resolver(str(outside / "c.jpg"))
    with pytest.raises(PermissionError):
        resolver(str(second / ".." / "elsewhere" / "c.jpg"))
    with pytest.raises(FileNotFoundError):
        resolver(str(second / "snapshots" / "gone.jpg"))


def test_media_resolver_maps_container_paths_to_host(tmp_path):
    host_disk = tmp_path / "mnt" / "disk2"
    (host_disk / "snapshots").mkdir(parents=True)
    (host_disk / "snapshots" / "b.jpg").write_bytes(b"jpg")
    resolver = calibration.MediaResolver(
        tmp_path / "storage", ["/media/disk2"], [("/media/disk2", str(host_disk))],
    )
    assert resolver("/media/disk2/snapshots/b.jpg") == (host_disk / "snapshots" / "b.jpg").resolve()
    with pytest.raises(PermissionError):
        resolver("/media/disk20/snapshots/b.jpg")  # prefix match is per path component


def test_media_settings_from_config_reads_locations_without_secrets(tmp_path):
    config = tmp_path / "config.json"
    config.write_text(json.dumps({
        "storage_dir": str(tmp_path / "storage"),
        "media_storage": {"locations": [
            {"id": "primary", "path": str(tmp_path / "storage")},
            {"id": "disk2", "path": str(tmp_path / "disk2")},
            {"id": "off", "path": str(tmp_path / "off"), "enabled": False},
        ]},
    }))
    storage_dir, roots = calibration.media_settings_from_config(config)
    assert storage_dir == tmp_path / "storage"
    assert roots == [tmp_path / "storage", tmp_path / "disk2"]


def test_parse_path_map_requires_absolute_source():
    assert calibration.parse_path_map("/media/disk2=/mnt/disk2") == ("/media/disk2", "/mnt/disk2")
    with pytest.raises(calibration.argparse.ArgumentTypeError):
        calibration.parse_path_map("media=/mnt")


def test_group_winner_scores_use_stored_class_probabilities():
    group = {"key": "lower", "classes": ["trousers", "shorts", "skirt"], "reported": ["trousers", "shorts", "skirt"]}
    item = {"probabilities": {}, "class_probabilities": {"trousers": 0.40, "shorts": 0.45, "skirt": 0.15}}
    assert calibration.group_winner_scores(group, item) == {"trousers": 0.0, "shorts": 0.45, "skirt": 0.0}


def test_group_winner_scores_rebuild_one_unreported_class_for_old_samples():
    group = {"key": "bag", "classes": ["backpack", "handbag", "no_bag"], "reported": ["backpack", "handbag"]}
    # no_bag holds the remaining 0.5, so neither reported class wins.
    assert calibration.group_winner_scores(group, {"probabilities": {"backpack": 0.3, "handbag": 0.2}}) == {
        "backpack": 0.0, "handbag": 0.0,
    }
    assert calibration.group_winner_scores(group, {"probabilities": {"backpack": 0.6, "handbag": 0.1}}) == {
        "backpack": 0.6, "handbag": 0.0,
    }


def test_group_winner_scores_refuse_ambiguous_old_samples():
    group = {"key": "g", "classes": ["a", "b", "c"], "reported": ["a"]}
    with pytest.raises(SystemExit, match="new sample"):
        calibration.group_winner_scores(group, {"probabilities": {"a": 0.5}})


def test_report_emits_rule_fingerprints_and_crop_height():
    scores = {}
    labels = {}
    for number in range(40):
        sid = str(number)
        scores[sid] = {"backpack": 0.95 - number * 0.02, "hat": 0.5, "helmet": 0.1}
        labels[sid] = {"bag": "backpack" if number < 20 else "no_bag", "headwear": "unknown"}
    sample = _sample_with(scores)
    sample["attribute_fingerprints"] = {"backpack": "fp-bag", "hat": "fp-head", "helmet": "fp-head"}

    report = calibration.attribute_report(sample, labels, target_precision=0.9, minimum_support=15)

    from survng.app.semantic_attributes import ATTRIBUTE_RULE, parse_attribute_calibration

    assert report["rule"] == ATTRIBUTE_RULE
    # Every evaluated attribute keeps its fingerprint, enabled or not.
    assert report["attribute_fingerprints"] == {"backpack": "fp-bag", "hat": "fp-head", "helmet": "fp-head"}
    assert report["thresholds"].keys() == {"backpack"}
    assert report["min_crop_height"] == 0
    parsed = parse_attribute_calibration(report)
    assert parsed.thresholds == report["thresholds"]


def test_old_samples_get_fingerprints_from_matching_prompt_groups():
    from survng.app.semantic_attributes import DEFAULT_PERSON_ATTRIBUTES, attribute_fingerprints

    legacy = {
        "temperature": 50.0,
        "groups": [
            {"key": "perceived_gender", "classes": ["male", "female"], "reported": ["male", "female"]},
            {"key": "custom", "classes": ["x", "y"], "reported": ["x"]},
        ],
    }
    expected = attribute_fingerprints(DEFAULT_PERSON_ATTRIBUTES, 50.0)
    assert calibration.sample_fingerprints(legacy) == {"male": expected["male"], "female": expected["female"]}


def _report(generation="g", temperature=50.0, **attributes):
    from survng.app.semantic_attributes import ATTRIBUTE_RULE

    return {
        "rule": ATTRIBUTE_RULE, "generation": generation, "temperature": temperature,
        "attributes": {name: {"positives": positives} for name, (positives, _threshold) in attributes.items()},
        "thresholds": {name: threshold for name, (_positives, threshold) in attributes.items() if threshold is not None},
        "attribute_fingerprints": {name: f"fp-{name}" for name, (_p, threshold) in attributes.items() if threshold is not None},
    }


def test_merge_takes_each_attribute_from_the_run_with_most_positives():
    first = _report(hat=(42, 0.537), shorts=(64, 0.478), handbag=(10, None))
    second = _report(shorts=(116, 0.476), handbag=(22, 0.63), jacket=(20, None))
    merged = calibration.merge_reports([("run1", first), ("run2", second)])
    assert merged["thresholds"] == {"hat": 0.537, "shorts": 0.476, "handbag": 0.63}
    assert merged["attributes"]["shorts"]["source"] == "run2"
    assert merged["attributes"]["hat"]["source"] == "run1"
    assert "jacket" not in merged["thresholds"]

    from survng.app.semantic_attributes import parse_attribute_calibration

    assert parse_attribute_calibration(merged).thresholds == merged["thresholds"]


def test_merge_does_not_pick_the_run_that_happens_to_enable_an_attribute():
    # The bigger run hid backpack; the smaller run's threshold must not win.
    small = _report(backpack=(15, 0.7))
    large = _report(backpack=(29, None))
    merged = calibration.merge_reports([("small", small), ("large", large)])
    assert "backpack" not in merged["thresholds"]
    assert merged["attributes"]["backpack"]["source"] == "large"


@pytest.mark.parametrize(
    ("other", "message"),
    [
        ({"generation": "other"}, "different Smart Search model"),
        ({"temperature": 30.0}, "different temperature"),
        ({"rule": None}, "re-run"),
    ],
)
def test_merge_refuses_incompatible_reports(other, message):
    report = _report(hat=(42, 0.5))
    with pytest.raises(SystemExit, match=message):
        calibration.merge_reports([("a", report), ("b", {**report, **other})])


def test_merge_prefers_runs_whose_prompts_are_current():
    from survng.app.semantic_attributes import DEFAULT_PERSON_ATTRIBUTES, attribute_fingerprints

    current = attribute_fingerprints(DEFAULT_PERSON_ATTRIBUTES, 50.0)["hat"]
    stale_run = _report(hat=(40, 0.5))  # more positives, but old prompts
    current_run = _report(hat=(25, 0.6))
    current_run["attribute_fingerprints"]["hat"] = current
    merged = calibration.merge_reports([("stale", stale_run), ("current", current_run)])
    assert merged["attributes"]["hat"]["source"] == "current"
    assert merged["thresholds"] == {"hat": 0.6}


def test_merge_requires_one_minimum_crop_height():
    first = {**_report(hat=(40, 0.5)), "min_crop_height": 48}
    second = {**_report(hat=(25, 0.6)), "min_crop_height": 32}
    with pytest.raises(SystemExit, match="minimum crop height"):
        calibration.merge_reports([("a", first), ("b", second)])
    assert calibration.merge_reports([("a", first), ("b", {**second, "min_crop_height": 48})])["min_crop_height"] == 48


def test_load_person_crops_matches_search_label_rules(database):
    index = SemanticIndex(database)
    identity = SemanticModelIdentity("test", "model-a", "prep-a", DIMENSIONS)
    rng = np.random.default_rng(2)
    evidence = [
        SemanticEvidence(1, "gate", "2026-01-01T00:00:00+00:00", "object_crop", "scene:a", "a.jpg", "dog",
                         (0, 0, 40, 120), observation_id="obs-a"),
    ]
    index.upsert(evidence, np.stack([unit(rng)]), identity)
    with sqlite3.connect(database) as connection:
        connection.execute("create table scene_objects (id integer primary key, label_override text)")
        connection.execute("create table scene_observations (id text primary key, object_id integer, snapshot_path text)")
        connection.execute("insert into scene_objects values (1, ' Person ')")
        connection.execute("insert into scene_observations values ('obs-a', 1, '')")
    connection = sqlite3.connect(database)
    try:
        crops = calibration.load_person_crops(connection, identity)
    finally:
        connection.close()
    assert [crop.event_id for crop in crops] == [1]


def test_report_thresholds_are_not_rounded_across_the_boundary():
    scores, labels = {}, {}
    for number in range(40):
        sid = str(number)
        scores[sid] = {"backpack": 0.951234567 - number * 0.02, "hat": 0.5, "helmet": 0.1}
        labels[sid] = {"bag": "backpack" if number < 20 else "no_bag", "headwear": "unknown"}
    report = calibration.attribute_report(_sample_with(scores), labels, target_precision=0.9, minimum_support=15)
    # The threshold is exactly a labelled crop's score, not a rounded value.
    assert report["thresholds"]["backpack"] in {item["backpack"] for item in scores.values()}


def test_load_person_crops_uses_search_evidence_scope(database):
    """A cover crop superseded by a retained observation is not sampled twice."""
    index = SemanticIndex(database)
    identity = SemanticModelIdentity("test", "model-a", "prep-a", DIMENSIONS)
    rng = np.random.default_rng(3)
    cover = SemanticEvidence(1, "gate", "2026-01-01T00:00:00+00:00", "object_crop", "person:0", "a.jpg", "person",
                             (0, 0, 40, 120))
    retained = SemanticEvidence(1, "gate", "2026-01-01T00:00:00+00:00", "object_crop", "scene:x", "a.jpg", "person",
                                (0, 0, 40, 120), observation_id="obs-x")
    index.upsert([cover, retained], np.stack([unit(rng), unit(rng)]), identity)
    with sqlite3.connect(database) as connection:
        connection.execute("create table scene_objects (id integer primary key, label_override text)")
        connection.execute("create table scene_observations (id text primary key, object_id integer, snapshot_path text)")
        connection.execute("insert into scene_objects values (1, null)")
        connection.execute("insert into scene_observations values ('obs-x', 1, 'a.jpg')")
    connection = sqlite3.connect(database)
    try:
        crops = calibration.load_person_crops(connection, identity)
    finally:
        connection.close()
    assert len(crops) == 1


def test_load_person_crops_skips_replaced_evidence_revisions(tmp_path):
    path = tmp_path / "revisions.db"
    with sqlite3.connect(path) as connection:
        connection.execute(
            "create table events (id integer primary key, evidence_revision integer not null default 0, "
            "snapshot_path text not null default '')"
        )
        connection.execute("insert into events values (1, 2, 'current.jpg')")
    index = SemanticIndex(path)
    identity = SemanticModelIdentity("test", "model-a", "prep-a", DIMENSIONS)
    rng = np.random.default_rng(4)
    index.upsert([
        SemanticEvidence(1, "gate", "2026-01-01T00:00:00+00:00", "object_crop", "person:0", "old.jpg", "person",
                         (0, 0, 40, 120), evidence_revision=1),
    ], np.stack([unit(rng)]), identity)
    index.upsert([
        SemanticEvidence(1, "gate", "2026-01-01T00:00:00+00:00", "object_crop", "person:1", "current.jpg", "person",
                         (0, 0, 40, 120), evidence_revision=2),
    ], np.stack([unit(rng)]), identity)
    connection = sqlite3.connect(path)
    try:
        crops = calibration.load_person_crops(connection, identity)
    finally:
        connection.close()
    assert [crop.image_path for crop in crops] == ["current.jpg"]
