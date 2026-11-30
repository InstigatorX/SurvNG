import numpy as np
import pytest

from survng.app.semantic_attributes import (
    DEFAULT_PERSON_ATTRIBUTES,
    attribute_mask,
    attribute_tags,
    build_attribute_bank,
    calibrate_threshold,
    score_attributes,
)

# Each class gets its own axis so the fake text tower is unambiguous: a crop
# vector pointing along an axis "looks like" that class.
CLASS_KEYS = [item.key for group in DEFAULT_PERSON_ATTRIBUTES for item in group.classes]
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
    return build_attribute_bank(fake_encode_text, "test-generation")


def test_bank_has_one_prototype_per_class(bank):
    assert bank.prototypes.shape == (len(CLASS_KEYS), DIMENSIONS)
    assert np.allclose(np.linalg.norm(bank.prototypes, axis=1), 1.0)
    assert "backpack" in bank.reported and "no_bag" not in bank.reported


def test_group_softmax_prefers_matching_class(bank):
    vectors = np.stack([crop("female", "backpack", "hat"), crop("male", "no_bag", "bare_head")])
    probabilities = score_attributes(bank, vectors)
    assert probabilities["female"][0] > 0.8 > probabilities["female"][1]
    assert probabilities["backpack"][0] > 0.8 > probabilities["backpack"][1]
    assert probabilities["hat"][0] > 0.8 > probabilities["hat"][1]


def test_ambiguous_crop_abstains(bank):
    # Equal evidence for backpack and handbag: neither clears its threshold.
    probabilities = score_attributes(bank, np.stack([crop("backpack", "handbag")]))
    assert not attribute_mask(bank, probabilities, {"backpack": None})[0]
    assert not attribute_mask(bank, probabilities, {"handbag": None})[0]


def test_mask_ors_within_group_and_ands_across_groups(bank):
    vectors = np.stack([
        crop("hat", "backpack"),
        crop("helmet", "backpack"),
        crop("helmet", "no_bag"),
    ])
    probabilities = score_attributes(bank, vectors)
    mask = attribute_mask(bank, probabilities, {"hat": None, "helmet": None, "backpack": None})
    assert mask.tolist() == [True, True, False]


def test_tags_hide_sensitive_attributes_by_default(bank):
    probabilities = score_attributes(bank, np.stack([crop("female", "glasses")]))
    assert "female" not in attribute_tags(bank, probabilities, 0)
    assert "glasses" in attribute_tags(bank, probabilities, 0)
    assert "female" in attribute_tags(bank, probabilities, 0, include_sensitive=True)


def test_dimension_mismatch_is_rejected(bank):
    with pytest.raises(ValueError):
        score_attributes(bank, np.ones((1, DIMENSIONS + 1), dtype=np.float32))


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
