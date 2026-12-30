import json

import numpy as np
import pytest

from survng.app.semantic_attributes import (
    ATTRIBUTE_RULE,
    DEFAULT_PERSON_ATTRIBUTES,
    AttributeCalibrationError,
    attribute_catalog,
    attribute_fingerprints,
    attribute_mask,
    attribute_tags,
    build_attribute_bank,
    calibrate_threshold,
    class_probabilities,
    gated_probabilities,
    load_attribute_calibration,
    parse_attribute_calibration,
    score_attributes,
)

# Each class gets its own axis so the fake text tower is unambiguous: a crop
# vector pointing along an axis "looks like" that class.
CLASS_KEYS = [item.key for group in DEFAULT_PERSON_ATTRIBUTES for item in group.classes]
REPORTED = [name for group in DEFAULT_PERSON_ATTRIBUTES for name in group.reported]
DIMENSIONS = len(CLASS_KEYS) + 4


def fake_encode_text(texts):
    phrase_to_axis = {
        phrase: CLASS_KEYS.index(item.key)
        for group in DEFAULT_PERSON_ATTRIBUTES
        for item in group.classes
        for phrase in item.phrases
    }
    rows = []
    for position, text in enumerate(texts):
        axis = next(axis for phrase, axis in phrase_to_axis.items() if phrase in text)
        vector = np.zeros(DIMENSIONS, dtype=np.float32)
        vector[axis] = 1.0
        vector[-1 - position % 4] = 0.1  # template noise shared across classes
        rows.append(vector)
    return np.stack(rows)


def crop(*classes, weight=0.3):
    vector = np.full(DIMENSIONS, 0.01, dtype=np.float32)
    for key in classes:
        vector[CLASS_KEYS.index(key)] += weight
    return vector / np.linalg.norm(vector)


@pytest.fixture
def bank():
    return build_attribute_bank(
        fake_encode_text, "test-generation", thresholds={name: 0.7 for name in REPORTED},
    )


def test_bank_has_one_prototype_per_class(bank):
    assert bank.prototypes.shape == (len(CLASS_KEYS), DIMENSIONS)
    assert np.allclose(np.linalg.norm(bank.prototypes, axis=1), 1.0)
    assert "backpack" in bank.reported and "no_bag" not in bank.reported


def test_gender_group_is_named_gender():
    assert DEFAULT_PERSON_ATTRIBUTES[0].key == "gender"
    assert DEFAULT_PERSON_ATTRIBUTES[0].label == "Gender"


def test_group_softmax_prefers_matching_class(bank):
    vectors = np.stack([crop("female", "backpack", "hat"), crop("male", "no_bag", "bare_head")])
    scores = score_attributes(bank, vectors)
    assert scores["female"][0] > 0.8 and scores["female"][1] == 0.0
    assert scores["backpack"][0] > 0.8 and scores["backpack"][1] == 0.0
    assert scores["hat"][0] > 0.8 and scores["hat"][1] == 0.0
    assert scores["male"][1] > 0.8


def test_only_the_group_winner_keeps_its_probability(bank):
    # Three-class lower clothing: 0.45 / 0.40 / 0.15 must tag at most one.
    columns = bank.group_slices["lower_clothing"]
    probabilities = np.full((1, len(bank.columns)), 0.5, dtype=np.float32)
    probabilities[0, columns] = [0.40, 0.45, 0.15]
    gated = gated_probabilities(bank, probabilities)
    assert gated["shorts"][0] == pytest.approx(0.45)
    assert gated["trousers"][0] == 0.0 and gated["skirt_dress"][0] == 0.0


def test_ties_resolve_to_the_first_class(bank):
    columns = bank.group_slices["gender"]
    probabilities = np.full((1, len(bank.columns)), 0.5, dtype=np.float32)
    probabilities[0, columns] = [0.5, 0.5]
    gated = gated_probabilities(bank, probabilities)
    assert gated["male"][0] == pytest.approx(0.5) and gated["female"][0] == 0.0


def test_class_probabilities_sum_to_one_per_group(bank):
    vectors = np.stack([crop("female", "backpack"), crop("male", "hat")])
    probabilities = class_probabilities(bank, vectors @ bank.prototypes.T)
    for group in bank.groups:
        assert np.allclose(probabilities[:, bank.group_slices[group.key]].sum(axis=1), 1.0, atol=1e-5)


def test_ambiguous_crop_abstains(bank):
    # Equal evidence for backpack and handbag: the winner's probability stays
    # below threshold, and the loser is gated to zero.
    scores = score_attributes(bank, np.stack([crop("backpack", "handbag")]))
    assert not attribute_mask(bank, scores, ["backpack"])[0]
    assert not attribute_mask(bank, scores, ["handbag"])[0]


def test_mask_ors_within_group_and_ands_across_groups(bank):
    vectors = np.stack([
        crop("hat", "backpack"),
        crop("helmet", "backpack"),
        crop("helmet", "no_bag"),
    ])
    scores = score_attributes(bank, vectors)
    mask = attribute_mask(bank, scores, ["hat", "helmet", "backpack"])
    assert mask.tolist() == [True, True, False]


def test_mask_rejects_uncalibrated_attributes():
    partial = build_attribute_bank(fake_encode_text, "g", thresholds={"hat": 0.6})
    scores = score_attributes(partial, np.stack([crop("hat")]))
    with pytest.raises(KeyError):
        attribute_mask(partial, scores, ["backpack"])


def test_tags_include_gender_and_only_calibrated_attributes():
    partial = build_attribute_bank(fake_encode_text, "g", thresholds={"female": 0.6, "glasses": 0.6})
    scores = score_attributes(partial, np.stack([crop("female", "glasses", "hat")]))
    tags = attribute_tags(partial, scores, 0)
    assert set(tags) == {"female", "glasses"}


def test_catalog_lists_calibrated_attributes_by_group():
    thresholds = {"female": 0.5, "male": 0.2, "hat": 0.5}
    assert attribute_catalog(DEFAULT_PERSON_ATTRIBUTES, thresholds) == [
        {"key": "gender", "label": "Gender", "attributes": [
            {"key": "male", "label": "Male"}, {"key": "female", "label": "Female"},
        ]},
        {"key": "headwear", "label": "Headwear", "attributes": [{"key": "hat", "label": "Hat"}]},
    ]


def test_dimension_mismatch_is_rejected(bank):
    with pytest.raises(ValueError):
        score_attributes(bank, np.ones((1, DIMENSIONS + 1), dtype=np.float32))


def calibration_payload(**overrides):
    fingerprints = attribute_fingerprints(DEFAULT_PERSON_ATTRIBUTES, 50.0)
    payload = {
        "rule": ATTRIBUTE_RULE,
        "generation": "model:prep",
        "temperature": 50.0,
        "thresholds": {"hat": 0.537, "female": 0.5},
        "attribute_fingerprints": {"hat": fingerprints["hat"], "female": fingerprints["female"]},
    }
    payload.update(overrides)
    return payload


def test_calibration_round_trip_and_fingerprints(tmp_path):
    path = tmp_path / "attributes.json"
    path.write_text(json.dumps(calibration_payload()))
    calibration = load_attribute_calibration(path)
    current, stale = calibration.current_thresholds(DEFAULT_PERSON_ATTRIBUTES)
    assert current == {"hat": 0.537, "female": 0.5}
    assert stale == []


def test_changed_prompts_retire_only_that_groups_thresholds():
    payload = calibration_payload()
    payload["attribute_fingerprints"]["hat"] = "different-prompts"
    current, stale = parse_attribute_calibration(payload).current_thresholds(DEFAULT_PERSON_ATTRIBUTES)
    assert current == {"female": 0.5}
    assert stale == ["hat"]


def test_temperature_is_part_of_the_fingerprint():
    payload = calibration_payload(temperature=30.0)
    current, stale = parse_attribute_calibration(payload).current_thresholds(DEFAULT_PERSON_ATTRIBUTES)
    assert current == {} and stale == ["female", "hat"]


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"rule": None}, "re-run"),
        ({"generation": ""}, "generation"),
        ({"attribute_fingerprints": None}, "fingerprints"),
        ({"temperature": 0}, "temperature"),
        ({"temperature": "warm"}, "temperature"),
        ({"thresholds": {"hat": 1.5}}, "hat"),
        ({"thresholds": {"hat": 0.0}}, "hat"),
        ({"thresholds": None}, "thresholds"),
    ],
)
def test_invalid_calibration_is_rejected(change, message):
    with pytest.raises(AttributeCalibrationError, match=message):
        parse_attribute_calibration(calibration_payload(**change))


def test_missing_or_corrupt_calibration_file(tmp_path):
    with pytest.raises(AttributeCalibrationError, match="not found"):
        load_attribute_calibration(tmp_path / "absent.json")
    corrupt = tmp_path / "corrupt.json"
    corrupt.write_text("{")
    with pytest.raises(AttributeCalibrationError, match="valid JSON"):
        load_attribute_calibration(corrupt)


def test_calibration_finds_precision_threshold():
    scores = np.linspace(1.0, 0.0, 100)
    labels = np.zeros(100, dtype=bool)
    labels[:40] = True
    labels[45:50] = True  # a few positives below a run of negatives
    threshold = calibrate_threshold(scores, labels, target_precision=0.9)
    assert threshold is not None
    selected = labels[scores >= threshold]
    assert selected.mean() >= 0.9


def test_calibration_refuses_thin_or_unreachable_targets():
    assert calibrate_threshold(np.ones(10), np.ones(10, dtype=bool)) is None
    assert calibrate_threshold(np.linspace(1, 0, 50), np.arange(50) % 2 == 1, target_precision=0.99) is None


def test_restricted_bank_scores_like_the_full_bank(bank):
    vectors = np.stack([crop("hat", "shorts"), crop("helmet", "trousers"), crop("bare_head", "shorts")])
    small = bank.restricted(["hat", "shorts"])
    assert [group.key for group in small.groups] == ["headwear", "lower_clothing"]
    assert small.prototypes.shape[0] == 7
    assert set(small.thresholds) == {"hat", "helmet", "hood", "trousers", "shorts", "skirt_dress"}
    full_mask = attribute_mask(bank, score_attributes(bank, vectors), ["hat", "shorts"])
    small_mask = attribute_mask(small, score_attributes(small, vectors), ["hat", "shorts"])
    assert full_mask.tolist() == small_mask.tolist() == [True, False, False]


@pytest.mark.parametrize("height", [-1, "48", 4.5, True])
def test_invalid_minimum_crop_height_is_rejected(height):
    with pytest.raises(AttributeCalibrationError, match="crop height"):
        parse_attribute_calibration(calibration_payload(min_crop_height=height))


def test_minimum_crop_height_defaults_to_zero():
    assert parse_attribute_calibration(calibration_payload()).min_crop_height == 0
    assert parse_attribute_calibration(calibration_payload(min_crop_height=48)).min_crop_height == 48
