"""Decision rule of user-trained object classifiers (pure NumPy, synthetic vectors)."""
import unittest

import numpy as np

from survng.app.object_classes.model import (
    MIN_VISITS,
    OTHER,
    PROBE_ONLY,
    TEXT_MARGIN_ALONE,
    VISIT_GAP_SECONDS,
    ClassifierSpec,
    ClassSpec,
    Probe,
    Sample,
    builtin_measured_fingerprints,
    build_text_bank,
    decide,
    hint,
    measured_fingerprint,
    probe_classes,
    resolve_object_class,
    train_probe,
    visit_count,
)

GEN = ("model-a", "prep-a")
D = 8
E = np.eye(D, dtype=np.float32)
TEXT = {"fedex van": E[0], "ups truck": E[1], "dhl van": E[2], "a car": E[7], "a pickup": E[6]}


def encode(texts):
    return np.stack([TEXT[text] for text in texts])


def unit(vector):
    vector = np.asarray(vector, dtype=np.float32)
    return vector / np.linalg.norm(vector)


def spec(*classes, background="auto", measured=("fedex", "ups")):
    other = ("a car", "a pickup")
    items = tuple(
        ClassSpec(key, key.upper(), prompts,
                  measured_fingerprint(GEN, key, prompts, other) if key in measured else "")
        for key, prompts in classes)
    return ClassifierSpec(1, "delivery", "Delivery", ("car",), "vehicle", background, other, items)


DELIVERY = spec(("fedex", ("fedex van",)), ("ups", ("ups truck",)))


def toward(index, margin):
    """A crop whose cosine to E[index] beats every competitor (E[7]) by ``margin``."""
    a = 1.0
    b = a - margin * np.sqrt(a * a + 1.0)  # first-order; checked against the bank
    return unit(a * E[index] + b * E[7])


def samples(class_key, visits, per_visit=2, start=0.0, seed=0, center=None):
    rng = np.random.default_rng(seed)
    base = E[{"fedex": 0, "ups": 1, "dhl": 2, "tom": 3, OTHER: 7}[class_key]] if center is None else center
    return [Sample(class_key, unit(base + 0.05 * rng.standard_normal(D)), start + visit * (VISIT_GAP_SECONDS + 60) + i)
            for visit in range(visits) for i in range(per_visit)]


class TextBankTest(unittest.TestCase):
    def test_margin_is_best_class_minus_best_competitor_including_each_other_prompt(self):
        bank = build_text_bank(DELIVERY, encode)
        vector = unit([0.9, 0.3, 0, 0, 0, 0, 0.5, 0.2])
        best, margin = bank.margins(vector[None])
        self.assertEqual(bank.class_keys[int(best[0])], "fedex")
        expected = vector @ E[0] - max(vector @ E[1], vector @ E[6], vector @ E[7])
        self.assertAlmostEqual(float(margin[0]), float(expected), places=6)

    def test_class_vector_is_the_mean_of_raw_prompts(self):
        both = spec(("fedex", ("fedex van", "ups truck")))
        bank = build_text_bank(both, encode)
        np.testing.assert_allclose(bank.class_vectors[0], unit(E[0] + E[1]), atol=1e-6)


class MeasuredTest(unittest.TestCase):
    def test_fingerprint_breaks_on_prompt_or_generation_change(self):
        item = DELIVERY.classes[0]
        self.assertTrue(DELIVERY.is_measured(item, GEN))
        self.assertFalse(DELIVERY.is_measured(item, ("model-b", "prep-a")))
        edited = ClassSpec(item.key, item.label, ("fedex van", "purple van"), item.measured_fingerprint)
        self.assertFalse(DELIVERY.is_measured(edited, GEN))

    def test_builtin_fingerprints_cover_the_four_delivery_classes(self):
        self.assertEqual(set(builtin_measured_fingerprints()), {"fedex", "ups", "usps", "amazon"})


class DecideTest(unittest.TestCase):
    def setUp(self):
        self.bank = build_text_bank(DELIVERY, encode)

    def margin(self, vector):
        return float(self.bank.margins(vector[None])[1][0])

    def test_measured_class_assigned_by_text_alone_at_the_margin(self):
        strong, weak = toward(0, 0.05), toward(0, 0.0)
        self.assertGreaterEqual(self.margin(strong), TEXT_MARGIN_ALONE)
        self.assertLess(self.margin(weak), TEXT_MARGIN_ALONE)
        result = decide(DELIVERY, np.stack([strong, weak]), self.bank, None, generation=GEN)
        self.assertEqual([r.class_key for r in result], ["fedex", OTHER])

    def test_text_alone_never_assigns_an_unmeasured_class(self):
        with_dhl = spec(("fedex", ("fedex van",)), ("ups", ("ups truck",)), ("dhl", ("dhl van",)))
        bank = build_text_bank(with_dhl, encode)
        crop = toward(2, 0.2)
        self.assertEqual(decide(with_dhl, crop[None], bank, None, generation=GEN)[0].class_key, OTHER)
        # The built-in classes stop being measured under another generation.
        fedex = toward(0, 0.2)
        self.assertEqual(decide(DELIVERY, fedex[None], self.bank, None, generation=("model-b", "prep-a"))[0].class_key, OTHER)

    def test_prompted_class_in_the_probe_needs_text_and_probe_to_agree(self):
        with_dhl = spec(("fedex", ("fedex van",)), ("ups", ("ups truck",)), ("dhl", ("dhl van",)))
        bank = build_text_bank(with_dhl, encode)
        tagged = samples("dhl", 2) + samples(OTHER, 2, seed=1)
        probe = train_probe(probe_classes(with_dhl, tagged), tagged)
        self.assertEqual(probe.classes, ("dhl", OTHER))
        dhl = toward(2, 0.2)
        self.assertEqual(decide(with_dhl, dhl[None], bank, probe, generation=GEN)[0].class_key, "dhl")
        # Text says DHL but the probe does not agree: nothing.
        unsure = Probe(("dhl", OTHER), np.zeros((D, 2), np.float32), np.array([0.0, 5.0], np.float32))
        self.assertEqual(decide(with_dhl, dhl[None], bank, unsure, generation=GEN)[0].class_key, OTHER)

    def test_probe_never_vetoes_a_measured_class_it_was_not_trained_on(self):
        # A UPS-only probe puts every big van nearest UPS; that says nothing against FedEx.
        ups_only = Probe(("ups", OTHER), np.zeros((D, 2), np.float32), np.array([5.0, 0.0], np.float32))
        fedex = toward(0, 0.2)
        result = decide(DELIVERY, fedex[None], self.bank, ups_only, generation=GEN)[0]
        self.assertEqual((result.class_key, result.probe_class), ("fedex", "ups"))

    def test_measured_class_in_the_probe_keeps_text_alone_unless_the_probe_is_confident(self):
        def probe(fedex_bias, other_bias):
            return Probe(("fedex", OTHER), np.zeros((D, 2), np.float32), np.array([fedex_bias, other_bias], np.float32))
        strong, weak = toward(0, 0.05), toward(0, 0.005)
        unsure, confident_other, agrees = probe(0.0, 0.2), probe(0.0, 3.0), probe(1.0, 0.0)
        self.assertEqual(decide(DELIVERY, strong[None], self.bank, unsure, generation=GEN)[0].class_key, "fedex")
        self.assertEqual(decide(DELIVERY, strong[None], self.bank, confident_other, generation=GEN)[0].class_key, OTHER)
        # Below the text-alone bar the probe must agree.
        self.assertEqual(decide(DELIVERY, weak[None], self.bank, unsure, generation=GEN)[0].class_key, OTHER)
        self.assertEqual(decide(DELIVERY, weak[None], self.bank, agrees, generation=GEN)[0].class_key, "fedex")

    def test_confident_unprompted_class_against_measured_text_names_nothing(self):
        with_tom = spec(("fedex", ("fedex van",)), ("ups", ("ups truck",)), ("tom", ()))
        bank = build_text_bank(with_tom, encode)
        tom = Probe(("tom", OTHER), np.zeros((D, 2), np.float32), np.array([5.0, 0.0], np.float32))
        result = decide(with_tom, toward(0, 0.2)[None], bank, tom, generation=GEN)[0]
        self.assertEqual((result.class_key, result.candidates), (OTHER, ["fedex", "tom"]))

    def test_unprompted_class_needs_a_confident_probe(self):
        cats = spec(("tom", ()), background="tagged", measured=())
        confident = Probe(("tom", OTHER), np.zeros((D, 2), np.float32), np.array([3.0, 0.0], np.float32))
        unsure = Probe(("tom", OTHER), np.zeros((D, 2), np.float32), np.array([1.0, 0.0], np.float32))
        self.assertGreaterEqual(confident.probabilities(E[3][None])[0, 0], PROBE_ONLY)
        self.assertLess(unsure.probabilities(E[3][None])[0, 0], PROBE_ONLY)
        self.assertEqual(decide(cats, E[3][None], None, confident, generation=GEN)[0].class_key, "tom")
        self.assertEqual(decide(cats, E[3][None], None, unsure, generation=GEN)[0].class_key, OTHER)

    def test_archived_class_is_never_assigned(self):
        archived = spec(("ups", ("ups truck",)))  # fedex archived: not in the spec
        bank = build_text_bank(archived, encode)
        self.assertEqual(decide(archived, toward(0, 0.2)[None], bank, None, generation=GEN)[0].class_key, OTHER)


class ProbeTest(unittest.TestCase):
    def test_class_enters_the_probe_at_two_visits(self):
        one = samples("dhl", 1, per_visit=5)
        self.assertEqual(visit_count([s.captured_epoch for s in one]), 1)
        self.assertEqual(probe_classes(DELIVERY, one), ())
        with_dhl = spec(("fedex", ("fedex van",)), ("dhl", ()))
        two = samples("dhl", MIN_VISITS)
        self.assertEqual(probe_classes(with_dhl, two), ("dhl", OTHER))

    def test_tagged_mode_needs_not_any_of_these_from_two_visits(self):
        cats = spec(("tom", ()), background="tagged", measured=())
        toms = samples("tom", 3)
        self.assertEqual(probe_classes(cats, toms), ())
        self.assertEqual(probe_classes(cats, toms + samples(OTHER, 1, per_visit=4)), ())
        self.assertEqual(probe_classes(cats, toms + samples(OTHER, 2)), ("tom", OTHER))

    def test_training_is_deterministic_and_round_trips(self):
        cats = spec(("tom", ()), background="tagged", measured=())
        tagged = samples("tom", 2) + samples(OTHER, 2, seed=3)
        first = train_probe(("tom", OTHER), tagged)
        second = train_probe(("tom", OTHER), tagged)
        np.testing.assert_array_equal(first.weights, second.weights)
        restored = Probe.from_blob(*first.to_blob())
        np.testing.assert_array_equal(restored.weights, first.weights)
        self.assertEqual(decide(cats, E[3][None], None, restored, generation=GEN)[0].class_key, "tom")

    def test_auto_background_trains_other_without_tags(self):
        with_dhl = spec(("fedex", ("fedex van",)), ("dhl", ("dhl van",)))
        tagged = samples("dhl", 2)
        self.assertIsNone(train_probe(("dhl", OTHER), tagged))
        probe = train_probe(("dhl", OTHER), tagged, np.stack([unit(E[7] + 0.1 * E[5]), unit(E[6])]))
        self.assertEqual(probe.classes, ("dhl", OTHER))


class HintTest(unittest.TestCase):
    def test_unnamed_crop_hints_the_class_the_text_leans_to(self):
        bank = build_text_bank(DELIVERY, encode)
        near, named, far = decide(DELIVERY, np.stack([toward(1, 0.01), toward(0, 0.05), toward(0, -0.05)]), bank, None,
                                  generation=GEN)
        key, score = hint(DELIVERY, near)
        self.assertEqual(key, "ups")
        self.assertAlmostEqual(score, near.text_margin / TEXT_MARGIN_ALONE, places=6)
        self.assertEqual(hint(DELIVERY, named), (OTHER, 0.0))
        self.assertEqual(hint(DELIVERY, far), (OTHER, 0.0))

    def test_unprompted_class_hints_from_the_probe(self):
        cats = spec(("tom", ()), background="tagged", measured=())
        unsure = Probe(("tom", OTHER), np.zeros((D, 2), np.float32), np.array([0.6, 0.0], np.float32))
        scored = decide(cats, E[3][None], None, unsure, generation=GEN)[0]
        self.assertEqual(scored.class_key, OTHER)
        key, score = hint(cats, scored)
        self.assertEqual(key, "tom")
        self.assertAlmostEqual(score, scored.probe_score / PROBE_ONLY, places=6)


class ResolveTest(unittest.TestCase):
    def test_newest_tag_wins_and_other_means_none(self):
        self.assertEqual(resolve_object_class([("2026-01-01", "ups"), ("2026-01-02", "fedex")], ["ups"]),
                         ("fedex", "confirmed"))
        self.assertIsNone(resolve_object_class([("2026-01-02", OTHER), ("2026-01-01", "fedex")], ["fedex"]))

    def test_one_distinct_crop_class_is_automatic_and_conflict_is_none(self):
        self.assertEqual(resolve_object_class([], ["fedex", OTHER, "fedex"]), ("fedex", "automatic"))
        self.assertIsNone(resolve_object_class([], ["fedex", "ups"]))
        self.assertIsNone(resolve_object_class([], [OTHER]))


if __name__ == "__main__":
    unittest.main()
