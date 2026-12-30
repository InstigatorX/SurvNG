from __future__ import annotations

from copy import deepcopy

import pytest

from survng.app.object_activity import (
    ObjectActivityAttributor,
    KNOWN_SUBJECT_FOOTPRINT_MAX_SIDE_RATIO,
    KNOWN_SUBJECT_FOOTPRINT_MAX_THIN_SIDE_RATIO,
    ObjectActivityRole,
    known_subject_jitter_allowance,
)


# At least every tolerance's minimum known time (stationary_policy): a deciding
# event this long after a subject's first sighting meets it.
KNOWN_LONG_ENOUGH = 600.0


def observation(**values: object) -> dict[str, object]:
    result: dict[str, object] = {
        "label": "car",
        "confidence": 0.91,
        "incident_eligible": True,
        "box": {"x1": 100, "y1": 100, "x2": 300, "y2": 300},
        "detection_frame_width": 1000,
        "detection_frame_height": 1000,
        "temporal_consensus": True,
        "temporal_track_observations": 4,
        "temporal_pretrigger_observations": 2,
        "temporal_posttrigger_observations": 2,
        "temporal_center_displacement_ratio": 0.001,
        "temporal_center_path_ratio": 0.003,
        "temporal_robust_new_appearance": False,
        "temporal_zone_entry": False,
    }
    result.update(values)
    return result


def test_stable_object_without_cross_incident_evidence_fails_open() -> None:
    source = observation()
    original = deepcopy(source)
    admission = ObjectActivityAttributor("enforce").admit([source], {})[0]

    assert admission.attribution.role is ObjectActivityRole.INDETERMINATE
    assert admission.counterfactual_suppressed is False
    assert admission.admitted is True
    assert source == original
    stored = admission.stored_observation()
    assert stored["label"] == "car"
    assert stored["activity_role"] == "indeterminate"
    assert stored["incident_eligible"] is True
    assert stored["detector_incident_eligible"] is True


@pytest.mark.parametrize("label", ["person", "car", "dog", "robot_lawnmower"])
def test_activity_policy_is_class_agnostic(label: str) -> None:
    attributor = ObjectActivityAttributor("enforce")
    for index in range(2):
        attributor.admit(
            [observation(label=label)],
            {},
            event_key=f"prior-{index}",
            observed_at_epoch=1000.0 + index,
        )
    admission = attributor.admit(
        [observation(label=label)], {}, event_key="current",
        observed_at_epoch=1000.0 + KNOWN_LONG_ENOUGH,
    )[0]

    assert admission.attribution.role is ObjectActivityRole.SCENE_CONTEXT
    assert admission.admitted is False


def test_credible_movement_is_active_and_admitted() -> None:
    admission = ObjectActivityAttributor("enforce").admit(
        [
            observation(
                temporal_center_displacement_ratio=0.025,
                temporal_center_path_ratio=0.04,
            )
        ],
        {},
    )[0]

    assert admission.attribution.role is ObjectActivityRole.ACTIVE
    assert admission.admitted is True


def test_robust_appearance_needs_causal_evidence_while_zone_entry_is_active() -> None:
    attributor = ObjectActivityAttributor("enforce")

    appearance, zone = attributor.admit(
        [
            observation(
                temporal_pretrigger_observations=0,
                temporal_robust_new_appearance=True,
            ),
            observation(temporal_zone_entry=True),
        ],
        {},
    )

    assert appearance.attribution.role is ObjectActivityRole.INDETERMINATE
    assert appearance.attribution.evidence.reasons == (
        "robust_new_appearance_without_causal_motion",
    )
    assert zone.attribution.role is ObjectActivityRole.ACTIVE


def test_repeated_stable_robust_appearance_builds_scene_context_memory() -> None:
    attributor = ObjectActivityAttributor("enforce")
    appeared = observation(
        temporal_pretrigger_observations=0,
        temporal_posttrigger_observations=4,
        temporal_robust_new_appearance=True,
    )

    first = attributor.admit(
        [appeared], {}, event_key="event-1", observed_at_epoch=1000.0
    )[0]
    second = attributor.admit(
        [appeared], {}, event_key="event-2", observed_at_epoch=1060.0
    )[0]
    third = attributor.admit(
        [appeared], {}, event_key="event-3", observed_at_epoch=1000.0 + KNOWN_LONG_ENOUGH
    )[0]

    assert first.attribution.role is ObjectActivityRole.INDETERMINATE
    assert second.attribution.role is ObjectActivityRole.INDETERMINATE
    assert third.attribution.role is ObjectActivityRole.SCENE_CONTEXT
    assert attributor.status()["scene_context_memory_entries"] == 1


def test_semantic_rescue_telemetry_is_grouped_by_trigger_source() -> None:
    attributor = ObjectActivityAttributor("enforce")

    attributor.record_semantic_rescue(
        source="visual_backup",
        candidates=3,
        admitted=1,
        rejected=2,
    )

    status = attributor.status()
    assert status["semantic_rescue_candidates"] == 3
    assert status["semantic_rescue_admissions"] == 1
    assert status["semantic_rescue_rejections"] == 2
    assert status["semantic_rescue_by_source"]["visual_backup"] == {
        "candidates": 3,
        "admitted": 1,
        "rejected": 2,
    }


def test_incomplete_evidence_fails_open() -> None:
    admission = ObjectActivityAttributor("enforce").admit(
        [
            observation(
                temporal_consensus=False,
                temporal_track_observations=1,
                temporal_pretrigger_observations=0,
                temporal_posttrigger_observations=1,
            )
        ],
        {},
    )[0]

    assert admission.attribution.role is ObjectActivityRole.INDETERMINATE
    assert admission.admitted is True


def test_shadow_mode_reports_counterfactual_without_changing_eligibility() -> None:
    attributor = ObjectActivityAttributor("shadow")
    attributor.admit([observation()], {}, event_key="one", observed_at_epoch=1000.0)
    attributor.admit([observation()], {}, event_key="two", observed_at_epoch=1001.0)
    admission = attributor.admit(
        [observation()], {}, event_key="three", observed_at_epoch=1000.0 + KNOWN_LONG_ENOUGH
    )[0]

    assert admission.counterfactual_suppressed is True
    assert admission.admitted is True
    assert admission.stored_observation()["incident_eligible"] is True
    assert attributor.status()["counterfactual_suppressions"] == 1
    assert attributor.status()["enforced_suppressions"] == 0


def test_ema_overlap_is_diagnostic_and_cannot_override_temporal_evidence() -> None:
    admission = ObjectActivityAttributor("enforce").admit(
        [observation()],
        {"features": {"motion_regions": [[0.0, 0.0, 0.5, 0.5]]}},
    )[0]

    assert admission.attribution.evidence.ema_region_overlap is True
    assert admission.attribution.evidence.ema_alignment_reliable is False
    assert admission.attribution.role is ObjectActivityRole.INDETERMINATE


def test_legacy_offsets_support_conservative_historical_replay() -> None:
    legacy = observation()
    legacy.pop("temporal_pretrigger_observations")
    legacy.pop("temporal_posttrigger_observations")
    legacy["temporal_first_observation_offset_seconds"] = -1.0
    legacy["temporal_last_observation_offset_seconds"] = 1.0

    admission = ObjectActivityAttributor("enforce").admit([legacy], {})[0]

    assert admission.attribution.role is ObjectActivityRole.INDETERMINATE
    assert admission.admitted is True


def test_repeated_stable_object_becomes_context_across_distinct_incidents() -> None:
    attributor = ObjectActivityAttributor("enforce")
    short_clip = observation(
        temporal_pretrigger_observations=0,
        temporal_posttrigger_observations=2,
    )

    first = attributor.admit(
        [short_clip], {}, event_key="event-1", observed_at_epoch=1000.0
    )[0]
    second = attributor.admit(
        [short_clip], {}, event_key="event-2", observed_at_epoch=1060.0
    )[0]
    third = attributor.admit(
        [short_clip], {}, event_key="event-3", observed_at_epoch=1000.0 + KNOWN_LONG_ENOUGH
    )[0]

    assert first.attribution.role is ObjectActivityRole.INDETERMINATE
    assert first.admitted is True
    assert second.attribution.role is ObjectActivityRole.INDETERMINATE
    assert second.admitted is True
    assert third.attribution.role is ObjectActivityRole.SCENE_CONTEXT
    assert third.attribution.evidence.scene_context_memory_match is True
    assert third.admitted is False


def test_delayed_refinement_cannot_learn_from_its_own_incident() -> None:
    attributor = ObjectActivityAttributor("enforce")
    short_clip = observation(
        temporal_pretrigger_observations=0,
        temporal_posttrigger_observations=2,
    )

    attributor.admit(
        [short_clip], {}, event_key="event-1", observed_at_epoch=1000.0
    )
    refinement = attributor.admit(
        [short_clip], {}, event_key="event-1", observed_at_epoch=1012.0
    )[0]

    assert refinement.attribution.role is ObjectActivityRole.INDETERMINATE
    assert refinement.admitted is True


def test_active_refinement_revokes_its_provisional_stable_memory() -> None:
    attributor = ObjectActivityAttributor("enforce")
    stable = observation(
        temporal_pretrigger_observations=0,
        temporal_posttrigger_observations=2,
    )
    active = observation(
        temporal_center_displacement_ratio=0.03,
        temporal_center_path_ratio=0.04,
    )
    attributor.admit(
        [stable], {}, event_key="event-1", observed_at_epoch=1000.0
    )

    attributor.admit(
        [active], {}, event_key="event-1", observed_at_epoch=1000.0
    )

    assert attributor.status()["scene_context_memory_entries"] == 0


def test_context_memory_expires_and_never_overrides_movement() -> None:
    attributor = ObjectActivityAttributor("enforce")
    short_clip = observation(
        temporal_pretrigger_observations=0,
        temporal_posttrigger_observations=2,
    )
    attributor.admit(
        [short_clip], {}, event_key="event-1", observed_at_epoch=1000.0
    )

    moved = attributor.admit(
        [
            observation(
                temporal_pretrigger_observations=0,
                temporal_posttrigger_observations=2,
                temporal_center_displacement_ratio=0.03,
                temporal_center_path_ratio=0.04,
            )
        ],
        {},
        event_key="event-2",
        observed_at_epoch=1060.0,
    )[0]
    expired = attributor.admit(
        [short_clip],
        {},
        event_key="event-3",
        observed_at_epoch=1000.0 + attributor.CONTEXT_MEMORY_TTL_SECONDS + 1,
    )[0]

    assert moved.attribution.role is ObjectActivityRole.ACTIVE
    assert moved.admitted is True
    assert expired.attribution.role is ObjectActivityRole.INDETERMINATE
    assert expired.admitted is True


def test_disabling_attribution_clears_scene_context_memory() -> None:
    attributor = ObjectActivityAttributor("shadow")
    attributor.admit(
        [observation()], {}, event_key="event-1", observed_at_epoch=1000.0
    )

    attributor.reconfigure("off")

    assert attributor.status()["mode"] == "off"
    assert attributor.status()["scene_context_memory_entries"] == 0


def test_out_of_order_event_cannot_learn_from_future_context() -> None:
    attributor = ObjectActivityAttributor("enforce")
    attributor.admit(
        [observation()], {}, event_key="future", observed_at_epoch=2000.0
    )

    older = attributor.admit(
        [observation()], {}, event_key="older", observed_at_epoch=1000.0
    )[0]

    assert older.attribution.evidence.scene_context_memory_match is False
    assert older.attribution.role is ObjectActivityRole.INDETERMINATE


def test_repeated_scene_context_history_is_bounded() -> None:
    attributor = ObjectActivityAttributor("shadow")

    for index in range(100):
        attributor.admit(
            [observation()],
            {},
            event_key=f"event-{index}",
            observed_at_epoch=1000.0 + index,
        )

    subjects = [subject for _, subject in attributor.memory._subjects]
    assert len(subjects) == 1
    assert len(subjects[0].stable_event_keys) == 16


# A parked car at night on a "high" tolerance camera: its box is 17.9% x 5.1%
# of the frame, so its movement threshold is 0.00745, and each event has only
# three track samples. These are the displacements and excursions measured
# for six of its events, all on the remembered spot.
PRODUCTION_NIGHT_JITTER = (0.00696, 0.00775, 0.00802, 0.00805, 0.00827, 0.00994)


def night_car(
    displacement: float,
    *,
    samples: int = 3,
    excursion: float | None = None,
    shift: float = 0.0,
    **values: object,
) -> dict[str, object]:
    excursion = displacement if excursion is None else excursion
    return observation(
        box={"x1": 400 + shift, "y1": 600, "x2": 579 + shift, "y2": 651},
        temporal_track_observations=samples,
        temporal_center_displacement_ratio=displacement,
        temporal_center_path_ratio=excursion,
        temporal_motion={
            "version": 2,
            "displacement_ratio": displacement,
            "excursion_ratio": excursion,
            "raw_displacement_ratio": displacement,
            "samples": samples,
            "isolated_points_rejected": 0,
        },
        **values,
    )


def parked_overnight(tolerance: str = "high", sightings: int = 8) -> ObjectActivityAttributor:
    attributor = ObjectActivityAttributor("enforce", tolerance)
    for index in range(sightings):
        attributor.admit(
            [night_car(0.001)], {}, event_key=f"parked-{index}",
            observed_at_epoch=1000.0 + index * 60.0,
        )
    return attributor


def remembered(attributor: ObjectActivityAttributor) -> list[list[str]]:
    return [list(subject.stable_event_keys) for _, subject in attributor.memory._subjects]


@pytest.mark.parametrize("measured", PRODUCTION_NIGHT_JITTER)
def test_sparse_jitter_on_an_established_subject_is_scene_context(measured: float) -> None:
    attributor = parked_overnight()
    before = remembered(attributor)

    admission = attributor.admit(
        [night_car(measured)], {}, event_key="night", observed_at_epoch=2000.0
    )[0]

    evidence = admission.attribution.evidence
    assert evidence.movement_threshold == pytest.approx(0.00745, abs=1e-5)
    assert admission.attribution.role is ObjectActivityRole.SCENE_CONTEXT
    assert admission.admitted is False
    assert evidence.reasons == ("sparse_jitter_on_known_scene_context",)
    audit = evidence.as_dict()
    assert audit["scene_context_jitter_absorbed"] is True
    assert audit["scene_context_footprint_match"] is True
    assert audit["scene_context_footprint_sightings"] == 8
    assert audit["scene_context_jitter_allowance_ratio"] >= max(PRODUCTION_NIGHT_JITTER)
    # Neither erased nor extended: only still sightings build the memory.
    assert remembered(attributor) == before


@pytest.mark.parametrize("tolerance", ["low", "balanced", "high"])
def test_the_jitter_allowance_holds_at_every_tolerance(tolerance: str) -> None:
    attributor = parked_overnight(tolerance)
    admission = attributor.admit(
        [night_car(max(PRODUCTION_NIGHT_JITTER))], {}, event_key="night",
        observed_at_epoch=2000.0,
    )[0]
    assert admission.attribution.role is ObjectActivityRole.SCENE_CONTEXT


def test_a_car_pulling_away_from_its_remembered_spot_is_active_and_forgets_it() -> None:
    attributor = parked_overnight()

    admission = attributor.admit(
        [night_car(0.03, shift=15)], {}, event_key="leaving", observed_at_epoch=2000.0
    )[0]

    assert admission.attribution.role is ObjectActivityRole.ACTIVE
    assert admission.admitted is True
    assert attributor.memory.count() == 0


def test_creeping_off_the_remembered_footprint_is_active() -> None:
    attributor = parked_overnight()

    # Within the jitter allowance, but the box has slid a seventh of its
    # width: it still matches the memory, not the remembered footprint.
    admission = attributor.admit(
        [night_car(0.009, shift=25)], {}, event_key="creeping", observed_at_epoch=2000.0
    )[0]

    assert admission.attribution.role is ObjectActivityRole.ACTIVE
    assert admission.attribution.evidence.scene_context_memory_match is True
    assert admission.admitted is True


def test_zone_entry_at_the_remembered_spot_is_active_and_forgets_it() -> None:
    attributor = parked_overnight()

    admission = attributor.admit(
        [night_car(0.008, temporal_zone_entry=True)], {}, event_key="entry",
        observed_at_epoch=2000.0,
    )[0]

    assert admission.attribution.role is ObjectActivityRole.ACTIVE
    assert admission.admitted is True
    assert attributor.memory.count() == 0


@pytest.mark.parametrize(
    "sighting",
    [
        night_car(0.009, samples=12),
        night_car(0.0115),
        night_car(0.009, excursion=0.015),
        night_car(0.009, temporal_robust_new_appearance=True),
    ],
    ids=["many_samples", "beyond_allowance", "wide_excursion", "robust_appearance"],
)
def test_movement_the_jitter_allowance_does_not_cover_stays_active(sighting) -> None:
    attributor = parked_overnight()
    before = remembered(attributor)

    admission = attributor.admit([sighting], {}, event_key="moving", observed_at_epoch=2000.0)[0]

    assert admission.attribution.role is ObjectActivityRole.ACTIVE
    assert admission.admitted is True
    assert admission.attribution.evidence.as_dict()["scene_context_jitter_absorbed"] is False
    assert remembered(attributor) == before


def test_jitter_needs_more_prior_sightings_than_plain_scene_context() -> None:
    attributor = parked_overnight(sightings=5)

    jitter = attributor.admit(
        [night_car(0.008)], {}, event_key="night", observed_at_epoch=2000.0
    )[0]
    still = attributor.admit(
        [night_car(0.00696)], {}, event_key="night-2", observed_at_epoch=2060.0
    )[0]

    assert jitter.attribution.role is ObjectActivityRole.ACTIVE
    assert still.attribution.role is ObjectActivityRole.INDETERMINATE
    assert still.admitted is True


def test_jitter_without_a_remembered_subject_fails_open() -> None:
    attributor = ObjectActivityAttributor("enforce", "high")

    moving = attributor.admit([night_car(0.008)], {}, event_key="one", observed_at_epoch=1000.0)[0]
    unclear = attributor.admit([night_car(0.00696)], {}, event_key="two", observed_at_epoch=1060.0)[0]

    assert moving.attribution.role is ObjectActivityRole.ACTIVE
    assert unclear.attribution.role is ObjectActivityRole.INDETERMINATE
    assert unclear.admitted is True
    assert moving.attribution.evidence.as_dict()["scene_context_footprint_match"] is False


@pytest.mark.parametrize(
    ("label", "size", "trajectory"),
    [
        # Parked, then 0.06 down the frame by the third sample.
        ("car", (179, 51), [(-1.0, 0.5, 0.5), (0.0, 0.506, 0.5), (1.5, 0.5, 0.56)]),
        # Three samples parked, then 0.08 away by the fourth.
        ("car", (179, 51), [(-1.0, 0.5, 0.5), (0.0, 0.509, 0.5), (0.5, 0.506, 0.5), (1.5, 0.5, 0.58)]),
        # Standing, then walking 0.05 sideways.
        ("person", (50, 200), [(-1.0, 0.5, 0.5), (0.0, 0.5, 0.506), (1.0, 0.55, 0.5)]),
        # Beyond the jitter rule's four samples: five samples in the band
        # between still and moving, then 0.06 away. The established-subject
        # rule must not absorb it either.
        ("car", (179, 51), [(-1.0, 0.5, 0.5), (0.0, 0.509, 0.5), (0.5, 0.5, 0.508),
                            (1.0, 0.5085, 0.506), (1.5, 0.501, 0.5), (2.5, 0.5, 0.56)]),
    ],
    ids=["car_three_samples", "car_four_samples", "person_walks_off", "car_six_samples"],
)
def test_a_departure_hidden_by_a_rejected_endpoint_is_not_jitter(label, size, trajectory) -> None:
    from survng.app.object_motion import (
        estimate_object_motion,
        temporal_object_motion_evidence,
    )

    def sighting(motion):
        width, height = size
        return observation(
            label=label,
            box={"x1": 400, "y1": 600, "x2": 400 + width, "y2": 600 + height},
            temporal_track_observations=motion.samples,
            temporal_center_displacement_ratio=motion.raw_displacement_ratio,
            temporal_center_path_ratio=motion.raw_path_ratio,
            temporal_motion=motion.as_dict(),
        )

    attributor = ObjectActivityAttributor("enforce", "high")
    still = estimate_object_motion([(-1.0, 0.5, 0.5), (0.0, 0.5005, 0.5), (1.0, 0.5, 0.5003)])
    for index in range(8):
        attributor.admit(
            [sighting(still)], {}, event_key=f"parked-{index}",
            observed_at_epoch=1000.0 + index * 60.0,
        )
    departure = estimate_object_motion(trajectory)
    # The filter drops the one sample that shows the departure.
    assert departure.isolated_points_rejected == 1
    threshold = temporal_object_motion_evidence(sighting(departure)).movement_threshold
    assert departure.displacement_ratio <= known_subject_jitter_allowance(threshold)

    admission = attributor.admit(
        [sighting(departure)], {}, event_key="departure", observed_at_epoch=2000.0
    )[0]

    assert admission.attribution.role is not ObjectActivityRole.SCENE_CONTEXT
    assert admission.admitted is True
    audit = admission.attribution.evidence.as_dict()
    assert audit["scene_context_jitter_absorbed"] is False
    assert audit["scene_context_jitter_isolated_points_rejected"] == 1


# The remembered production reference box, and the IoU of each per-sample
# observation that established one of the six night incidents.
PRODUCTION_REFERENCE_BOX = (0.4754, 0.5098, 0.6623, 0.5635)
PRODUCTION_SAMPLE_FOOTPRINT_IOU = (0.718, 0.772, 0.807, 0.810, 0.822, 0.834)


def night_car_at(box: dict[str, float], displacement: float, **values: object) -> dict[str, object]:
    sighting = night_car(displacement, **values)
    sighting["box"] = box
    return sighting


def parked_at_production_reference(sightings: int = 8) -> ObjectActivityAttributor:
    x1, y1, x2, y2 = (value * 1000 for value in PRODUCTION_REFERENCE_BOX)
    attributor = ObjectActivityAttributor("enforce", "high")
    for index in range(sightings):
        attributor.admit(
            [night_car_at({"x1": x1, "y1": y1, "x2": x2, "y2": y2}, 0.001)], {},
            event_key=f"parked-{index}", observed_at_epoch=1000.0 + index * 60.0,
        )
    return attributor


def sample_box(*, dx: float = 0.0, dy: float = 0.0, width: float = 0.179, height: float = 0.051):
    x1, y1, x2, y2 = PRODUCTION_REFERENCE_BOX
    cx, cy = (x1 + x2) / 2 + dx, (y1 + y2) / 2 + dy
    return {
        "x1": (cx - width / 2) * 1000, "y1": (cy - height / 2) * 1000,
        "x2": (cx + width / 2) * 1000, "y2": (cy + height / 2) * 1000,
    }


def vertical_offset_for(iou: float) -> float:
    """The vertical shift of a 17.9% x 5.1% box that overlaps the reference at ``iou``."""
    from survng.app.scene_context_memory import box_iou, normalized_box

    def overlap(dy: float) -> float:
        box = normalized_box({"box": sample_box(dy=dy), "detection_frame_width": 1000,
                              "detection_frame_height": 1000})
        return box_iou(PRODUCTION_REFERENCE_BOX, box)

    low, high = 0.0, 0.05
    for _ in range(60):
        middle = (low + high) / 2
        low, high = (middle, high) if overlap(middle) > iou else (low, middle)
    return low


@pytest.mark.parametrize("measured", PRODUCTION_NIGHT_JITTER)
@pytest.mark.parametrize("iou", PRODUCTION_SAMPLE_FOOTPRINT_IOU)
def test_every_production_sample_on_the_remembered_spot_is_absorbed(iou, measured) -> None:
    attributor = parked_at_production_reference()
    before = remembered(attributor)
    box = sample_box(dy=vertical_offset_for(iou))

    admission = attributor.admit(
        [night_car_at(box, measured)], {}, event_key="night", observed_at_epoch=2000.0
    )[0]

    evidence = admission.attribution.evidence
    assert admission.attribution.role is ObjectActivityRole.SCENE_CONTEXT
    assert admission.admitted is False
    assert evidence.reasons == ("sparse_jitter_on_known_scene_context",)
    audit = evidence.as_dict()
    assert audit["scene_context_footprint_match"] is True
    assert audit["scene_context_footprint_sightings"] == 8
    assert audit["scene_context_footprint_center_offset_ratio"] <= (
        audit["scene_context_jitter_allowance_ratio"]
    )
    assert remembered(attributor) == before


def test_the_lowest_production_sample_is_below_the_plain_memory_match() -> None:
    attributor = parked_at_production_reference()
    admission = attributor.admit(
        [night_car_at(sample_box(dy=vertical_offset_for(0.718)), 0.00994)], {},
        event_key="night", observed_at_epoch=2000.0,
    )[0]

    evidence = admission.attribution.evidence
    assert evidence.scene_context_memory_match is False
    assert evidence.scene_context_footprint_match is True
    assert admission.attribution.role is ObjectActivityRole.SCENE_CONTEXT


@pytest.mark.parametrize(
    "box",
    [
        # Rolled forward or back a little more than the allowance.
        sample_box(dy=0.0125),
        sample_box(dy=-0.0125),
        # Moved sideways into the next bay, or a third of the way there.
        sample_box(dx=0.19),
        sample_box(dx=0.06),
        # On the same centre, but a box of another shape: turning out, or a
        # larger vehicle in front.
        sample_box(width=0.13),
        sample_box(height=0.066),
    ],
    ids=["forward", "back", "next_bay", "part_way", "turning", "taller"],
)
def test_a_car_that_has_moved_off_its_footprint_stays_active(box) -> None:
    attributor = parked_at_production_reference()
    before = remembered(attributor)

    admission = attributor.admit(
        [night_car_at(box, 0.009)], {}, event_key="moved", observed_at_epoch=2000.0
    )[0]

    assert admission.attribution.role is ObjectActivityRole.ACTIVE
    assert admission.admitted is True
    audit = admission.attribution.evidence.as_dict()
    assert audit["scene_context_footprint_match"] is False
    assert audit["scene_context_jitter_absorbed"] is False
    assert remembered(attributor) == before


def test_the_footprint_does_not_depend_on_which_way_the_box_errs() -> None:
    allowance = known_subject_jitter_allowance(0.00744)
    for dx, dy in ((allowance * 0.9, 0.0), (0.0, allowance * 0.9),
                   (allowance * 0.63, allowance * 0.63)):
        attributor = parked_at_production_reference()
        admission = attributor.admit(
            [night_car_at(sample_box(dx=dx, dy=dy), 0.009)], {},
            event_key="night", observed_at_epoch=2000.0,
        )[0]
        assert admission.attribution.role is ObjectActivityRole.SCENE_CONTEXT, (dx, dy)


ESTABLISHED_REASON = "established_scene_context_without_credible_movement"


def banded_car(samples: int = 6, *, shift: float = 0.0, **values: object) -> dict[str, object]:
    """Production evidence (B): neither still nor credibly moving.

    Excursion 0.0142 is above the stillness limit of about 0.0112 for this
    box at "high" and below its credible path threshold of about 0.0186.
    """
    return night_car(0.004, samples=samples, excursion=0.0142, shift=shift, **values)


def remembered_boxes(attributor: ObjectActivityAttributor) -> list[tuple[float, ...]]:
    return [subject.box for _, subject in attributor.memory._subjects]


@pytest.mark.parametrize("samples", [6, 7])
def test_a_known_subject_in_the_indeterminate_band_is_scene_context(samples) -> None:
    attributor = parked_overnight(sightings=16)
    before = (remembered(attributor), remembered_boxes(attributor))

    admission = attributor.admit(
        [banded_car(samples)], {}, event_key="night", observed_at_epoch=2000.0
    )[0]

    evidence = admission.attribution.evidence
    assert evidence.credible_movement is False
    assert admission.attribution.role is ObjectActivityRole.SCENE_CONTEXT
    assert evidence.reasons == (ESTABLISHED_REASON,)
    assert admission.admitted is False
    assert admission.reason == "stationary_scene_context"
    # Neither blended into the reference nor added as a sighting.
    assert (remembered(attributor), remembered_boxes(attributor)) == before


@pytest.mark.parametrize("samples", [0, 1, 2, 3])
def test_the_rule_holds_whatever_the_sample_count(samples) -> None:
    attributor = parked_overnight(sightings=8)
    sighting = banded_car(samples)
    if samples < 2:
        sighting["temporal_consensus"] = False
    admission = attributor.admit([sighting], {}, event_key="night", observed_at_epoch=2000.0)[0]
    assert admission.attribution.role is ObjectActivityRole.SCENE_CONTEXT


@pytest.mark.parametrize(
    ("sightings", "expected"),
    [(0, ObjectActivityRole.INDETERMINATE), (5, ObjectActivityRole.INDETERMINATE),
     (6, ObjectActivityRole.SCENE_CONTEXT)],
)
def test_the_band_stays_indeterminate_without_a_well_established_subject(sightings, expected) -> None:
    attributor = (
        parked_overnight(sightings=sightings) if sightings
        else ObjectActivityAttributor("enforce", "high")
    )
    admission = attributor.admit([banded_car()], {}, event_key="night", observed_at_epoch=2000.0)[0]
    assert admission.attribution.role is expected
    assert admission.admitted is (expected is not ObjectActivityRole.SCENE_CONTEXT)


def test_a_robust_new_appearance_on_a_known_spot_is_never_scene_context() -> None:
    attributor = parked_overnight(sightings=16)
    admission = attributor.admit(
        [banded_car(temporal_robust_new_appearance=True)], {}, event_key="arrival",
        observed_at_epoch=2000.0,
    )[0]
    assert admission.attribution.role is ObjectActivityRole.INDETERMINATE
    assert admission.attribution.evidence.reasons == ("robust_new_appearance_without_causal_motion",)
    assert admission.admitted is True


@pytest.mark.parametrize(
    ("sighting", "forgotten"),
    [
        (night_car(0.004, samples=6, excursion=0.0142, temporal_zone_entry=True), True),
        (night_car(0.009, samples=6, excursion=0.0142), False),
        (night_car(0.004, samples=6, excursion=0.02), False),
        (night_car(0.03, samples=6, excursion=0.05), True),
    ],
    ids=["zone_entry", "credible_displacement", "credible_path", "leaving"],
)
def test_movement_on_a_known_spot_is_active_and_revokes_as_before(sighting, forgotten) -> None:
    attributor = parked_overnight(sightings=16)
    admission = attributor.admit([sighting], {}, event_key="moving", observed_at_epoch=2000.0)[0]
    assert admission.attribution.role is ObjectActivityRole.ACTIVE
    assert admission.admitted is True
    assert (attributor.memory.count() == 0) is forgotten


def test_a_late_event_counts_only_sightings_from_before_it() -> None:
    attributor = ObjectActivityAttributor("enforce", "high")
    for index in range(2):
        attributor.admit([night_car(0.001)], {}, event_key=f"early-{index}",
                         observed_at_epoch=1000.0 + index * 60.0)
    for index in range(6):
        attributor.admit([night_car(0.001)], {}, event_key=f"later-{index}",
                         observed_at_epoch=3000.0 + index * 60.0)

    # Analysed last, the event at 2000 s had two sightings before it.
    late = attributor.admit([banded_car()], {}, event_key="late", observed_at_epoch=2000.0)[0]

    assert late.attribution.evidence.scene_context_memory_sightings == 2
    assert late.attribution.role is ObjectActivityRole.INDETERMINATE
    assert late.admitted is True


def test_a_car_creeping_off_its_spot_is_admitted_once_it_leaves_the_match() -> None:
    attributor = parked_overnight(sightings=16)
    reference = remembered_boxes(attributor)
    keys = remembered(attributor)
    roles = []
    # Each event, the car is 6 px further along, never credibly moving
    # within the event.
    for step in range(1, 12):
        admission = attributor.admit(
            [banded_car(shift=6.0 * step)], {}, event_key=f"creep-{step}",
            observed_at_epoch=2000.0 + step * 600.0,
        )[0]
        roles.append((admission.attribution.evidence.scene_context_memory_match,
                      admission.attribution.role, admission.admitted))
        # The reference never follows it, and nothing is added.
        assert remembered_boxes(attributor) == reference
        assert remembered(attributor) == keys

    assert any(role is ObjectActivityRole.SCENE_CONTEXT for _, role, _ in roles)
    for matched, role, admitted in roles:
        assert (role is ObjectActivityRole.SCENE_CONTEXT) is matched
        assert admitted is not matched
    first_admitted = next(index for index, (_, _, admitted) in enumerate(roles) if admitted)
    assert all(admitted for _, _, admitted in roles[first_admitted:])


@pytest.mark.parametrize("tolerance", ["low", "balanced", "high"])
def test_a_still_looking_track_whose_dropped_endpoint_departs_is_not_learned(tolerance) -> None:
    from survng.app.object_motion import estimate_object_motion

    def sighting(motion):
        return observation(
            box={"x1": 400, "y1": 600, "x2": 579, "y2": 651},
            temporal_track_observations=motion.samples,
            temporal_center_displacement_ratio=motion.raw_displacement_ratio,
            temporal_center_path_ratio=motion.raw_path_ratio,
            temporal_motion=motion.as_dict(),
        )

    attributor = ObjectActivityAttributor("enforce", tolerance)
    still = estimate_object_motion([(-1.0, 0.5, 0.5), (0.0, 0.5005, 0.5), (1.0, 0.5, 0.5003)])
    for index in range(3):
        attributor.admit([sighting(still)], {}, event_key=f"parked-{index}",
                         observed_at_epoch=1000.0 + index * 60.0)
    before = (remembered(attributor), remembered_boxes(attributor))
    # Five parked samples, then 0.06 away. The estimate drops the last one,
    # and what remains is still.
    departure = estimate_object_motion([
        (-1.0, 0.5, 0.5), (0.0, 0.503, 0.5), (0.5, 0.5, 0.502),
        (1.0, 0.503, 0.502), (1.5, 0.5, 0.5), (2.5, 0.5, 0.56),
    ])
    assert departure.isolated_points_rejected == 1
    assert departure.displacement_ratio == 0.0

    admission = attributor.admit([sighting(departure)], {}, event_key="departure",
                                 observed_at_epoch=2000.0)[0]

    assert admission.attribution.role is not ObjectActivityRole.SCENE_CONTEXT
    assert admission.admitted is True
    assert (remembered(attributor), remembered_boxes(attributor)) == before


def test_a_rejected_glitch_below_the_movement_threshold_is_still_still() -> None:
    from survng.app.object_motion import estimate_object_motion

    attributor = ObjectActivityAttributor("enforce", "high")
    glitch = estimate_object_motion([
        (-1.0, 0.5, 0.5), (0.0, 0.5005, 0.5), (0.5, 0.5, 0.5003),
        (1.0, 0.5004, 0.5), (1.5, 0.5, 0.5), (2.5, 0.5, 0.5055),
    ])
    assert glitch.isolated_points_rejected == 1
    sighting = observation(
        box={"x1": 400, "y1": 600, "x2": 579, "y2": 651},
        temporal_track_observations=glitch.samples,
        temporal_center_displacement_ratio=glitch.raw_displacement_ratio,
        temporal_center_path_ratio=glitch.raw_path_ratio,
        temporal_motion=glitch.as_dict(),
    )
    roles = [
        attributor.admit([dict(sighting)], {}, event_key=f"event-{index}",
                         observed_at_epoch=1000.0 + index * KNOWN_LONG_ENOUGH / 2)[0].attribution.role
        for index in range(3)
    ]
    assert roles[-1] is ObjectActivityRole.SCENE_CONTEXT


# Review of the round-3 commits.

@pytest.mark.parametrize("tolerance", ["low", "balanced", "high"])
def test_a_small_car_off_its_footprint_by_a_seventh_of_its_width_stays_active(tolerance) -> None:
    # A distant car, 3% x 2% of the frame: its movement threshold sits on the
    # 0.003 floor, so the frame-unit allowance is large for the box.
    def small(displacement, dx=0.0):
        sighting = night_car(displacement)
        sighting["box"] = {"x1": 500 + dx, "y1": 500, "x2": 530 + dx, "y2": 520}
        return sighting

    attributor = ObjectActivityAttributor("enforce", tolerance)
    for index in range(8):
        attributor.admit([small(0.0005)], {}, event_key=f"parked-{index}",
                         observed_at_epoch=1000.0 + index * 60.0)
    admission = attributor.admit([small(0.0044, dx=4.4)], {}, event_key="moved",
                                 observed_at_epoch=2000.0)[0]

    assert admission.attribution.role is ObjectActivityRole.ACTIVE
    assert admission.admitted is True
    assert admission.attribution.evidence.scene_context_footprint_match is False


@pytest.mark.parametrize("samples", [0, 1])
def test_a_vehicle_that_appeared_without_motion_evidence_is_not_the_remembered_one(samples) -> None:
    # A truck passing in front of a parked car, seen once: nothing but its
    # appearance says whether it is the parked car.
    attributor = parked_overnight(sightings=8)
    subject = attributor.memory._subjects[0][1]
    last_seen = subject.last_seen_epoch
    sighting = banded_car(samples, label="truck", temporal_newly_appeared=True,
                          temporal_consensus=False)

    admission = attributor.admit([sighting], {}, event_key="passing", observed_at_epoch=2000.0)[0]

    assert admission.attribution.role is ObjectActivityRole.INDETERMINATE
    assert admission.admitted is True
    # Nor does it keep the parked subject alive.
    assert subject.last_seen_epoch == last_seen


@pytest.mark.parametrize("samples", [3, 4, 6])
def test_a_parked_car_missed_in_its_first_sample_is_still_the_remembered_one(samples) -> None:
    # Recorded refinement marks a track missing from its first sample as
    # newly appeared; a sparse night track often is. With motion evidence,
    # passing traffic shows credible movement instead.
    attributor = parked_overnight(sightings=8)
    sighting = banded_car(samples, temporal_newly_appeared=True)

    admission = attributor.admit([sighting], {}, event_key="night", observed_at_epoch=2000.0)[0]

    assert admission.attribution.role is ObjectActivityRole.SCENE_CONTEXT


@pytest.mark.parametrize("measured", [min(PRODUCTION_NIGHT_JITTER), max(PRODUCTION_NIGHT_JITTER)])
def test_jitter_on_a_refinement_track_missed_in_its_first_sample_is_absorbed(measured) -> None:
    attributor = parked_overnight()

    admission = attributor.admit([night_car(measured, temporal_newly_appeared=True)], {},
                                 event_key="night", observed_at_epoch=2000.0)[0]

    assert admission.attribution.evidence.scene_context_jitter_absorbed is True
    assert admission.admitted is False


# Round 4: the footprint's size test for a thin box. Two production samples
# of the parked car at the reference box were shorter than it, bottom edge
# held and top lowered, by a factor of 1.213 and 1.227.
PRODUCTION_SHORT_SAMPLE_RATIOS = (1.213, 1.227)


def reference_box_with(
    reference: tuple[float, float, float, float],
    *,
    height_ratio: float = 1.0,
    width_ratio: float = 1.0,
) -> dict[str, float]:
    """The reference box resized about its bottom centre, in 1000-px frame units."""
    x1, y1, x2, y2 = reference
    cx, width, height = (x1 + x2) / 2, (x2 - x1) * width_ratio, (y2 - y1) * height_ratio
    return {"x1": (cx - width / 2) * 1000, "y1": (y2 - height) * 1000,
            "x2": (cx + width / 2) * 1000, "y2": y2 * 1000}


def credible_jitter(box: dict[str, float], thresholds: float) -> float:
    """A displacement of ``thresholds`` movement thresholds of this box.

    Above 1 it is credible movement, so only the jitter rule can make the
    sighting scene context; up to 1.5 it is within the jitter allowance.
    """
    from survng.app.object_motion import temporal_object_motion_evidence

    return thresholds * temporal_object_motion_evidence(night_car_at(box, 0.0)).movement_threshold


def parked_at(reference: tuple[float, float, float, float], sightings: int = 8) -> ObjectActivityAttributor:
    x1, y1, x2, y2 = (value * 1000 for value in reference)
    attributor = ObjectActivityAttributor("enforce", "high")
    for index in range(sightings):
        attributor.admit(
            [night_car_at({"x1": x1, "y1": y1, "x2": x2, "y2": y2}, 0.001)], {},
            event_key=f"parked-{index}", observed_at_epoch=1000.0 + index * 60.0,
        )
    return attributor


@pytest.mark.parametrize("thresholds", [1.05, 1.45])
@pytest.mark.parametrize("ratio", PRODUCTION_SHORT_SAMPLE_RATIOS)
def test_a_thin_car_sampled_shorter_on_its_footprint_is_absorbed(ratio, thresholds) -> None:
    attributor = parked_at_production_reference()
    before = remembered(attributor)
    box = reference_box_with(PRODUCTION_REFERENCE_BOX, height_ratio=1 / ratio)

    admission = attributor.admit(
        [night_car_at(box, credible_jitter(box, thresholds))], {}, event_key="night",
        observed_at_epoch=2000.0,
    )[0]

    evidence = admission.attribution.evidence
    assert evidence.reasons == ("sparse_jitter_on_known_scene_context",)
    assert admission.attribution.role is ObjectActivityRole.SCENE_CONTEXT
    assert admission.admitted is False
    assert evidence.scene_context_footprint_match is True
    assert remembered(attributor) == before


def test_the_shorter_sample_overlapping_the_reference_at_0_714_is_absorbed() -> None:
    from survng.app.scene_context_memory import box_iou, normalized_box

    attributor = parked_at_production_reference()
    # Its recorded IoU of 0.714 needs a slightly narrower box as well, still
    # well within the side ratio: 1 / (1.227 * 1.141) = 0.714.
    box = reference_box_with(PRODUCTION_REFERENCE_BOX, height_ratio=1 / 1.227, width_ratio=1 / 1.141)
    normalized = normalized_box({"box": box, "detection_frame_width": 1000, "detection_frame_height": 1000})
    assert box_iou(PRODUCTION_REFERENCE_BOX, normalized) == pytest.approx(0.714, abs=0.001)

    admission = attributor.admit([night_car_at(box, credible_jitter(box, 1.45))], {},
                                 event_key="night", observed_at_epoch=2000.0)[0]

    assert admission.attribution.evidence.scene_context_footprint_match is True
    assert admission.attribution.evidence.reasons == ("sparse_jitter_on_known_scene_context",)
    assert admission.attribution.role is ObjectActivityRole.SCENE_CONTEXT


# A roughly square remembered box, 12% x 12% of the frame.
SQUARE_REFERENCE_BOX = (0.40, 0.40, 0.52, 0.52)


@pytest.mark.parametrize(
    ("reference", "height_ratio", "width_ratio"),
    [
        # Another vehicle in the thin car's spot: a van, or a narrower or a
        # wider vehicle, on the same centre.
        (PRODUCTION_REFERENCE_BOX, 1.4, 1.0),
        (PRODUCTION_REFERENCE_BOX, 1.0, 1 / 1.3),
        (PRODUCTION_REFERENCE_BOX, 1.0, 1.3),
        # The thin car's long side keeps the plain ratio.
        (PRODUCTION_REFERENCE_BOX, 1.0, 1.21),
        (PRODUCTION_REFERENCE_BOX, 1.0, 1 / 1.21),
        # The same for a square box, whose sides all keep the ratio.
        (SQUARE_REFERENCE_BOX, 1.4, 1.0),
        (SQUARE_REFERENCE_BOX, 1.0, 1 / 1.3),
        (SQUARE_REFERENCE_BOX, 1.0, 1.3),
        (SQUARE_REFERENCE_BOX, 1.21, 1.0),
        (SQUARE_REFERENCE_BOX, 1 / 1.21, 1.0),
    ],
    ids=["thin_van", "thin_narrower", "thin_wider", "thin_long_side_over_ratio",
         "thin_long_side_under_ratio", "square_van", "square_narrower", "square_wider",
         "square_over_ratio", "square_under_ratio"],
)
def test_another_vehicle_in_the_spot_is_not_absorbed(reference, height_ratio, width_ratio) -> None:
    attributor = parked_at(reference)
    before = remembered(attributor)
    # Held on the reference centre, so only the size differs.
    box = reference_box_with(reference, height_ratio=height_ratio, width_ratio=width_ratio)
    shift = ((reference[3] - reference[1]) * (height_ratio - 1.0) / 2) * 1000
    box = {**box, "y1": box["y1"] + shift, "y2": box["y2"] + shift}

    # Credible movement within the allowance: only the footprint could absorb it.
    admission = attributor.admit(
        [night_car_at(box, credible_jitter(box, 1.3))], {}, event_key="other",
        observed_at_epoch=2000.0,
    )[0]

    audit = admission.attribution.evidence.as_dict()
    assert audit["scene_context_footprint_match"] is False
    assert audit["scene_context_jitter_absorbed"] is False
    assert admission.attribution.role is ObjectActivityRole.ACTIVE
    assert admission.admitted is True
    assert remembered(attributor) == before


def test_a_side_is_bounded_by_the_ratio_or_the_centre_offset_bound() -> None:
    from survng.app.object_activity import _footprint_offset_bound, _sides_within

    reference = PRODUCTION_REFERENCE_BOX
    absolute = _footprint_offset_bound(reference, known_subject_jitter_allowance(0.00778))
    assert absolute == pytest.approx(0.01167, abs=1e-5)
    x1, y1, x2, y2 = reference
    ratio = KNOWN_SUBJECT_FOOTPRINT_MAX_SIDE_RATIO

    def sides(dy1: float, dx2: float = 0.0) -> bool:
        return _sides_within(reference, (x1, y1 + dy1, x2 + dx2, y2), ratio, absolute)

    # The thin side (5.37%) may grow by the absolute bound, which is more
    # than the ratio allows it, and shrink by it up to the 1.25 cap.
    height = y2 - y1
    assert height * (ratio - 1.0) < absolute
    # (A positive dy1 lowers the top edge: the box shrinks.)
    assert sides(-(absolute - 1e-5))
    assert not sides(-(absolute + 1e-5))
    cap = height - height / KNOWN_SUBJECT_FOOTPRINT_MAX_THIN_SIDE_RATIO
    assert height - height / ratio < cap < absolute
    assert sides(cap - 1e-5)
    assert not sides(cap + 1e-5)
    # The long side (18.7%) keeps the ratio, which is wider than the bound.
    width = x2 - x1
    assert sides(0.0, width * (ratio - 1.0) - 1e-5)
    assert not sides(0.0, width * (ratio - 1.0) + 1e-5)
    assert not sides(0.0, -(width - width / ratio) - 1e-5)


# A very flat footprint, 24% x 3% of the frame (8:1): its centre bound is
# about 40% of its height, so the bound alone would admit another vehicle.
FLAT_REFERENCE_BOX = (0.38, 0.50, 0.62, 0.53)


@pytest.mark.parametrize(
    ("height_ratio", "width_ratio"),
    [(1.4, 1.0), (1 / 1.4, 1.0), (1.3, 1.0), (1 / 1.3, 1.0)],
    ids=["taller", "shorter", "a_little_taller", "a_little_shorter"],
)
def test_another_vehicle_on_a_very_flat_footprint_is_not_absorbed(height_ratio, width_ratio) -> None:
    attributor = parked_at(FLAT_REFERENCE_BOX)
    before = remembered(attributor)
    box = reference_box_with(FLAT_REFERENCE_BOX, height_ratio=height_ratio, width_ratio=width_ratio)
    shift = ((FLAT_REFERENCE_BOX[3] - FLAT_REFERENCE_BOX[1]) * (height_ratio - 1.0) / 2) * 1000
    box = {**box, "y1": box["y1"] + shift, "y2": box["y2"] + shift}

    admission = attributor.admit(
        [night_car_at(box, credible_jitter(box, 1.05))], {}, event_key="other",
        observed_at_epoch=2000.0,
    )[0]

    assert admission.attribution.evidence.scene_context_footprint_match is False
    assert admission.attribution.role is ObjectActivityRole.ACTIVE
    assert remembered(attributor) == before


# A subject must have been known for a minimum time before any rule may class
# a sighting of it as scene context. Production: two cars became scene context
# about a minute after they stopped, each after two prior sightings 30-60 s
# apart, so a drop-off was background before it left.
def minimum_known(tolerance: str) -> float:
    from survng.app.stationary_policy import stationary_object_policy

    return stationary_object_policy(tolerance).scene_memory_min_known_seconds


def still_sightings(
    attributor: ObjectActivityAttributor,
    epochs: list[float],
    *,
    prefix: str = "still",
    **values: object,
) -> list:
    return [
        attributor.admit(
            [observation(**values)], {}, event_key=f"{prefix}-{index}", observed_at_epoch=epoch,
        )[0]
        for index, epoch in enumerate(epochs)
    ]


# Every key the audit recorded before the minimum known time existed.
EVIDENCE_KEYS_BEFORE_MINIMUM_KNOWN_TIME = {
    "displacement_ratio", "path_ratio", "excursion_ratio", "motion_evidence_method",
    "movement_threshold", "track_observations", "pretrigger_observations",
    "posttrigger_observations", "robust_new_appearance", "zone_entry",
    "ema_region_overlap", "ema_alignment_reliable", "credible_movement",
    "stable_across_trigger", "scene_context_memory_match",
    "scene_context_memory_sightings", "scene_context_memory_age_seconds", "reasons",
    "scene_context_jitter_allowance_ratio", "scene_context_footprint_match",
    "scene_context_footprint_sightings", "scene_context_jitter_absorbed",
    "scene_context_jitter_raw_displacement_ratio",
    "scene_context_jitter_isolated_points_rejected",
    "scene_context_footprint_center_offset_ratio",
}


def test_the_minimum_known_time_is_a_few_minutes_and_high_is_quickest() -> None:
    from survng.app.stationary_policy import ESTABLISHMENT_SCENE_MEMORY_MIN_KNOWN_SECONDS

    low, balanced, high = (minimum_known(name) for name in ("low", "balanced", "high"))

    assert low >= balanced >= high
    assert 120.0 <= high and low <= 15 * 60.0
    # Establishment does not know the camera's tolerance: it is never quicker.
    assert ESTABLISHMENT_SCENE_MEMORY_MIN_KNOWN_SECONDS == low


def test_a_car_seen_twice_within_a_minute_of_stopping_is_not_yet_scene_context() -> None:
    attributor = ObjectActivityAttributor("enforce")

    third = still_sightings(attributor, [1000.0, 1030.0, 1075.0])[2]

    evidence = third.attribution.evidence
    assert evidence.scene_context_memory_match is True
    assert evidence.scene_context_memory_sightings == 2
    # Exactly as an unknown subject: indeterminate and admitted.
    assert third.attribution.role is ObjectActivityRole.INDETERMINATE
    assert evidence.reasons == ("insufficient_causal_evidence",)
    assert third.admitted is True
    assert third.counterfactual_suppressed is False
    audit = evidence.as_dict()
    assert EVIDENCE_KEYS_BEFORE_MINIMUM_KNOWN_TIME <= set(audit)
    assert audit["scene_context_memory_known_seconds"] == 75.0
    assert audit["scene_context_min_known_seconds"] == minimum_known("balanced")


@pytest.mark.parametrize("tolerance", ["low", "balanced", "high"])
def test_a_subject_is_scene_context_once_known_for_the_minimum(tolerance: str) -> None:
    minimum = minimum_known(tolerance)
    attributor = ObjectActivityAttributor("enforce", tolerance)
    still_sightings(attributor, [1000.0, 1020.0, 1040.0])

    before = attributor.admit(
        [observation()], {}, event_key="before", observed_at_epoch=1000.0 + minimum - 1.0,
    )[0]
    at = attributor.admit(
        [observation()], {}, event_key="at", observed_at_epoch=1000.0 + minimum,
    )[0]

    assert before.attribution.role is ObjectActivityRole.INDETERMINATE
    assert before.admitted is True
    assert at.attribution.role is ObjectActivityRole.SCENE_CONTEXT
    assert at.admitted is False
    assert at.attribution.evidence.as_dict()["scene_context_memory_known_seconds"] == minimum


def test_sightings_before_the_minimum_are_still_learned() -> None:
    attributor = ObjectActivityAttributor("enforce")

    results = still_sightings(attributor, [1000.0 + 20.0 * index for index in range(6)])

    assert [item.attribution.evidence.scene_context_memory_sightings for item in results] == [
        0, 1, 2, 3, 4, 5,
    ]
    assert all(item.admitted for item in results)
    assert remembered(attributor) == [[f"still-{index}" for index in range(6)]]


def test_a_delivery_that_leaves_within_the_minimum_is_never_ignored() -> None:
    attributor = ObjectActivityAttributor("enforce")
    # A van parked with its door open, seen still every 45 s for almost four minutes.
    parked = still_sightings(attributor, [1000.0 + 45.0 * index for index in range(6)])

    departure = attributor.admit(
        [observation(temporal_center_displacement_ratio=0.05, temporal_center_path_ratio=0.08)],
        {}, event_key="departure", observed_at_epoch=1240.0,
    )[0]

    assert [item.attribution.role for item in parked] == [ObjectActivityRole.INDETERMINATE] * 6
    assert all(item.admitted for item in parked)
    assert departure.attribution.role is ObjectActivityRole.ACTIVE
    assert attributor.memory.count() == 0


def parked_quickly(tolerance: str = "high", sightings: int = 8) -> ObjectActivityAttributor:
    """Well established by count, all within the first 70 s."""
    attributor = ObjectActivityAttributor("enforce", tolerance)
    for index in range(sightings):
        attributor.admit(
            [night_car(0.001)], {}, event_key=f"parked-{index}",
            observed_at_epoch=1000.0 + index * 10.0,
        )
    return attributor


def test_the_established_rule_also_waits_for_the_minimum() -> None:
    minimum = minimum_known("high")
    attributor = parked_quickly()

    early = attributor.admit(
        [banded_car()], {}, event_key="early", observed_at_epoch=1000.0 + minimum - 1.0,
    )[0]
    late = attributor.admit(
        [banded_car()], {}, event_key="late", observed_at_epoch=1000.0 + minimum,
    )[0]

    assert early.attribution.evidence.scene_context_memory_sightings == 8
    assert early.attribution.role is ObjectActivityRole.INDETERMINATE
    assert early.admitted is True
    assert late.attribution.role is ObjectActivityRole.SCENE_CONTEXT
    assert late.attribution.evidence.reasons == (ESTABLISHED_REASON,)


def test_sparse_jitter_also_waits_for_the_minimum() -> None:
    minimum = minimum_known("high")
    attributor = parked_quickly()
    jitter = max(PRODUCTION_NIGHT_JITTER)

    early = attributor.admit(
        [night_car(jitter)], {}, event_key="early", observed_at_epoch=1000.0 + minimum - 1.0,
    )[0]
    late = attributor.admit(
        [night_car(jitter)], {}, event_key="late", observed_at_epoch=1000.0 + minimum,
    )[0]

    assert early.attribution.role is not ObjectActivityRole.SCENE_CONTEXT
    assert early.attribution.evidence.scene_context_jitter_absorbed is False
    assert early.admitted is True
    assert late.attribution.role is ObjectActivityRole.SCENE_CONTEXT
    assert late.attribution.evidence.reasons == ("sparse_jitter_on_known_scene_context",)
    assert late.attribution.evidence.as_dict()["scene_context_footprint_known_seconds"] == minimum


def test_a_late_event_is_judged_by_how_long_the_subject_was_known_at_its_own_time() -> None:
    minimum = minimum_known("balanced")
    attributor = ObjectActivityAttributor("enforce")
    still_sightings(attributor, [1000.0, 1010.0])
    attributor.admit([observation()], {}, event_key="later", observed_at_epoch=1000.0 + 2 * minimum)

    # Analysed after the later event, these two count only what came before them.
    short = attributor.admit(
        [observation()], {}, event_key="late-a", observed_at_epoch=1000.0 + minimum - 1.0,
    )[0]
    long = attributor.admit(
        [observation()], {}, event_key="late-b", observed_at_epoch=1000.0 + minimum,
    )[0]

    assert short.attribution.evidence.scene_context_memory_sightings == 2
    assert short.attribution.role is ObjectActivityRole.INDETERMINATE
    assert long.attribution.role is ObjectActivityRole.SCENE_CONTEXT


def test_trimmed_sightings_still_date_the_subject_from_its_first() -> None:
    minimum = minimum_known("balanced")
    attributor = ObjectActivityAttributor("enforce")
    still_sightings(attributor, [1000.0 + 5.0 * index for index in range(20)])
    subject = attributor.memory._subjects[0][1]
    # Only the latest sixteen are kept; the first sighting still dates it.
    assert len(subject.stable_event_keys) == 16
    assert min(subject.sighting_epochs.values()) == 1020.0
    assert subject.first_seen_epoch == 1000.0

    admission = attributor.admit(
        [observation()], {}, event_key="after", observed_at_epoch=1000.0 + minimum,
    )[0]

    assert admission.attribution.role is ObjectActivityRole.SCENE_CONTEXT


def test_merged_subjects_are_known_since_the_earliest_sighting_across_them() -> None:
    minimum = minimum_known("balanced")
    attributor = ObjectActivityAttributor("enforce")
    left = {"x1": 100, "y1": 100, "x2": 300, "y2": 300}
    right = {"x1": 160, "y1": 100, "x2": 360, "y2": 300}
    middle = {"x1": 130, "y1": 100, "x2": 330, "y2": 300}
    attributor.admit([observation(box=left)], {}, event_key="a1", observed_at_epoch=1000.0)
    for key, epoch in (("b1", 1200.0), ("b2", 1210.0)):
        attributor.admit([observation(box=right)], {}, event_key=key, observed_at_epoch=epoch)
    assert attributor.memory.count() == 2

    # Judged against the right-hand subject, known for 110 s; then merged.
    first = attributor.admit(
        [observation(box=middle)], {}, event_key="m", observed_at_epoch=1000.0 + minimum + 10.0,
    )[0]
    second = attributor.admit(
        [observation(box=middle)], {}, event_key="n", observed_at_epoch=1000.0 + minimum + 20.0,
    )[0]

    assert first.attribution.role is ObjectActivityRole.INDETERMINATE
    assert attributor.memory.count() == 1
    assert second.attribution.evidence.scene_context_memory_sightings == 4
    assert second.attribution.role is ObjectActivityRole.SCENE_CONTEXT


def test_a_car_that_drives_off_and_comes_back_is_not_instantly_background() -> None:
    minimum = minimum_known("balanced")
    attributor = ObjectActivityAttributor("enforce")
    parked = still_sightings(attributor, [1000.0 + 60.0 * index for index in range(11)])
    assert parked[-1].attribution.role is ObjectActivityRole.SCENE_CONTEXT

    # It drives off from its spot: the departure forgets the location.
    departure = attributor.admit(
        [observation(temporal_center_displacement_ratio=0.05, temporal_center_path_ratio=0.08)],
        {}, event_key="departure", observed_at_epoch=1700.0,
    )[0]
    assert departure.attribution.role is ObjectActivityRole.ACTIVE
    assert attributor.memory.count() == 0
    # Twenty minutes later, well within the memory's TTL, it parks there again.
    arrival = attributor.admit(
        [observation(temporal_center_displacement_ratio=0.05, temporal_center_path_ratio=0.08)],
        {}, event_key="arrival", observed_at_epoch=2900.0,
    )[0]
    back = still_sightings(
        attributor, [2960.0 + 60.0 * index for index in range(5)], prefix="back",
    )
    settled = attributor.admit(
        [observation()], {}, event_key="settled", observed_at_epoch=2960.0 + minimum,
    )[0]

    assert arrival.admitted is True
    assert [item.attribution.role for item in back] == [ObjectActivityRole.INDETERMINATE] * 5
    assert all(item.admitted for item in back)
    assert settled.attribution.role is ObjectActivityRole.SCENE_CONTEXT


# A remembered subject partly hidden. Production: with a car filling much of
# the frame and people walking in front of it, the detected box's left edge
# moved, fell below the memory match, and created a second subject while the
# car was admitted again. These boxes are pixels in a 1000 x 1000 frame.
BIG_CAR = {"x1": 200, "y1": 300, "x2": 900, "y2": 800}


def car_cut_at(x1: float, **values: object) -> dict[str, object]:
    """The remembered car with its left part hidden up to ``x1``."""
    return observation(box={**BIG_CAR, "x1": x1}, **values)


def person_between(x1: float, x2: float, *, y1: float = 250, y2: float = 850) -> dict[str, object]:
    return observation(
        label="person", box={"x1": x1, "y1": y1, "x2": x2, "y2": y2},
        temporal_center_displacement_ratio=0.03, temporal_center_path_ratio=0.05,
    )


def in_frame(at: float, *items: dict[str, object]) -> list[dict[str, object]]:
    """Detections from one frame: they may explain one another's hidden parts."""
    for item in items:
        item["frame_captured_at_epoch"] = at
    return list(items)


def parked_big_car(
    tolerance: str = "balanced", sightings: int = 8, *, memory=None, last: float = 1940.0,
) -> ObjectActivityAttributor:
    """Seen whole and still once a minute, the last time at ``last``."""
    attributor = ObjectActivityAttributor("enforce", tolerance, memory=memory)
    for index in range(sightings):
        attributor.admit(
            [observation(box=dict(BIG_CAR))], {}, event_key=f"parked-{index}",
            observed_at_epoch=last - (sightings - 1 - index) * 60.0,
        )
    return attributor


def memory_state(attributor: ObjectActivityAttributor) -> list[tuple]:
    return [
        (subject.label, subject.box, list(subject.stable_event_keys), subject.first_seen_epoch)
        for _, subject in attributor.memory._subjects
    ]


def test_a_remembered_car_partly_hidden_by_a_person_is_still_the_remembered_one() -> None:
    attributor = parked_big_car()
    before = memory_state(attributor)
    car = car_cut_at(450)

    car_admission, person_admission = attributor.admit(
        in_frame(2000.0, car, person_between(300, 460)), {}, event_key="people",
        observed_at_epoch=2000.0,
    )

    evidence = car_admission.attribution.evidence
    assert evidence.scene_context_memory_match is True
    assert evidence.scene_context_memory_sightings == 8
    assert car_admission.attribution.role is ObjectActivityRole.SCENE_CONTEXT
    assert car_admission.admitted is False
    assert evidence.as_dict()["scene_context_occlusion_match"] is True
    # The person walking in front is admitted as before.
    assert person_admission.admitted is True
    # No new subject, no new sighting, and the reference keeps its shape.
    assert memory_state(attributor) == before


def test_without_the_occluder_a_partial_box_is_judged_as_today() -> None:
    attributor = parked_big_car()

    admission = attributor.admit(
        [car_cut_at(450, frame_captured_at_epoch=2000.0)], {}, event_key="alone",
        observed_at_epoch=2000.0,
    )[0]

    assert admission.attribution.evidence.scene_context_memory_match is False
    assert admission.attribution.evidence.as_dict()["scene_context_occlusion_match"] is False
    assert admission.attribution.role is ObjectActivityRole.INDETERMINATE
    assert admission.admitted is True
    assert attributor.memory.count() == 2


def test_an_occluder_from_another_frame_is_not_evidence() -> None:
    attributor = parked_big_car()
    car = car_cut_at(450, frame_captured_at_epoch=2000.0)
    person = person_between(300, 460)
    person["frame_captured_at_epoch"] = 2001.5

    admission = attributor.admit([car, person], {}, event_key="apart", observed_at_epoch=2000.0)[0]

    assert admission.attribution.evidence.scene_context_memory_match is False
    assert attributor.memory.count() == 2


def test_recorded_frames_with_people_in_front_keep_one_subject() -> None:
    attributor = parked_big_car()
    before = memory_state(attributor)
    roles = []
    # People walk across: the visible left edge moves on every frame.
    for frame, (cut, left, right) in enumerate(
        [(330, 200, 340), (450, 300, 460), (520, 340, 530), (450, 300, 460)]
    ):
        car = car_cut_at(cut, captured_at_epoch=2000.0 + frame)
        person = person_between(left, right)
        person["captured_at_epoch"] = 2000.0 + frame
        attributor.stamp_recorded([car, person], event_key="walkers", observed_at_epoch=2000.0 + frame)
        roles.append(car["activity_role"])

    assert roles == ["scene_context"] * 4
    assert memory_state(attributor) == before


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ({"temporal_center_displacement_ratio": 0.05, "temporal_center_path_ratio": 0.08},
         ObjectActivityRole.ACTIVE),
        ({"temporal_zone_entry": True}, ObjectActivityRole.ACTIVE),
        ({"temporal_robust_new_appearance": True, "temporal_pretrigger_observations": 0},
         ObjectActivityRole.INDETERMINATE),
    ],
    ids=["credible_movement", "zone_entry", "robust_new_appearance"],
)
def test_an_occluded_sighting_keeps_every_movement_guard(change, expected) -> None:
    attributor = parked_big_car()

    admission = attributor.admit(
        in_frame(2000.0, car_cut_at(450, **change), person_between(300, 460)), {},
        event_key="guarded", observed_at_epoch=2000.0,
    )[0]

    assert admission.attribution.role is expected
    assert admission.admitted is True


def test_an_occluded_sighting_keeps_the_raw_displacement_guard() -> None:
    attributor = parked_big_car(sightings=16)
    # The motion estimate dropped the last sample, which shows a departure;
    # within the event the car is otherwise in the band.
    sighting = car_cut_at(
        450,
        temporal_track_observations=6,
        temporal_center_displacement_ratio=0.004,
        temporal_center_path_ratio=0.03,
        temporal_motion={
            "version": 2, "displacement_ratio": 0.004, "excursion_ratio": 0.03,
            "raw_displacement_ratio": 0.05, "samples": 6, "isolated_points_rejected": 1,
        },
    )

    admission = attributor.admit(
        in_frame(2000.0, sighting, person_between(300, 460)), {}, event_key="raw",
        observed_at_epoch=2000.0,
    )[0]

    assert admission.attribution.role is not ObjectActivityRole.SCENE_CONTEXT
    assert admission.admitted is True


@pytest.mark.parametrize(
    ("sightings", "at"),
    [(1, 1100.0), (2, 1090.0)],
    ids=["one_prior_sighting", "not_known_long_enough"],
)
def test_an_occluded_sighting_needs_the_same_priors_and_known_time(sightings, at) -> None:
    attributor = ObjectActivityAttributor("enforce")
    for index in range(sightings):
        attributor.admit([observation(box=dict(BIG_CAR))], {}, event_key=f"seen-{index}",
                         observed_at_epoch=1000.0 + index * 30.0)

    admission = attributor.admit(
        in_frame(at, car_cut_at(450), person_between(300, 460)), {}, event_key="hidden",
        observed_at_epoch=at,
    )[0]

    assert admission.attribution.evidence.as_dict()["scene_context_occlusion_match"] is True
    assert admission.attribution.role is ObjectActivityRole.INDETERMINATE
    assert admission.admitted is True
    # Still never a new subject or sighting.
    assert attributor.memory.count() == 1
    assert len(attributor.memory._subjects[0][1].stable_event_keys) == sightings


# Adversarial: a different object must never be absorbed as the remembered
# one partly hidden. Each ends as it does today, or stricter.

def test_a_smaller_car_parked_inside_the_footprint_is_not_absorbed() -> None:
    attributor = parked_big_car()
    # Same height and bay, aligned with the right edge, 64% of the width.
    smaller = car_cut_at(450)

    alone = attributor.admit(in_frame(2000.0, smaller), {}, event_key="small",
                             observed_at_epoch=2000.0)[0]
    # A person beside it, covering too little of the empty part of the bay.
    beside = attributor.admit(
        in_frame(2060.0, car_cut_at(450), person_between(370, 455)), {}, event_key="small-2",
        observed_at_epoch=2060.0,
    )[0]

    for admission in (alone, beside):
        assert admission.attribution.evidence.as_dict()["scene_context_occlusion_match"] is False
        assert admission.attribution.role is ObjectActivityRole.INDETERMINATE
        assert admission.admitted is True


def test_a_smaller_car_learned_after_the_remembered_one_left_keeps_its_own_subject() -> None:
    attributor = parked_big_car()
    # The big car leaves unseen; a smaller one parks in the bay and is learned.
    for index in range(3):
        attributor.admit([car_cut_at(450)], {}, event_key=f"small-{index}",
                         observed_at_epoch=2000.0 + index * 60.0)
    # Now someone stands in the empty part of the bay, covering it.
    admission = attributor.admit(
        in_frame(2200.0, car_cut_at(450), person_between(250, 460)), {}, event_key="person",
        observed_at_epoch=2200.0,
    )[0]

    evidence = admission.attribution.evidence
    assert evidence.as_dict()["scene_context_occlusion_match"] is False
    assert evidence.scene_context_memory_sightings == 3
    # Judged against its own subject, known for 200 s: not yet ignored.
    assert admission.attribution.role is ObjectActivityRole.INDETERMINATE
    assert admission.admitted is True


def test_a_car_pulling_out_with_less_in_view_each_sample_is_active() -> None:
    attributor = parked_big_car()
    pulling_out = car_cut_at(
        600, temporal_center_displacement_ratio=0.2, temporal_center_path_ratio=0.2,
    )

    admission = attributor.admit(
        in_frame(2000.0, pulling_out, person_between(450, 610)), {}, event_key="out",
        observed_at_epoch=2000.0,
    )[0]

    assert admission.attribution.role is ObjectActivityRole.ACTIVE
    assert admission.admitted is True


def test_a_car_leaving_at_the_frame_edge_is_not_absorbed() -> None:
    attributor = ObjectActivityAttributor("enforce")
    edge = {"x1": 0, "y1": 300, "x2": 400, "y2": 700}
    for index in range(4):
        attributor.admit([observation(box=dict(edge))], {}, event_key=f"edge-{index}",
                         observed_at_epoch=1000.0 + index * 200.0)
    # Still within its event, only 60% of it is left in view at the edge.
    leaving = attributor.admit(
        in_frame(2000.0, observation(box={**edge, "x2": 240})), {}, event_key="leaving",
        observed_at_epoch=2000.0,
    )[0]

    assert leaving.attribution.evidence.as_dict()["scene_context_occlusion_match"] is False
    assert leaving.attribution.role is ObjectActivityRole.INDETERMINATE
    assert leaving.admitted is True


def test_a_car_passing_in_front_hides_the_remembered_one_but_is_not_absorbed() -> None:
    attributor = parked_big_car()
    before = memory_state(attributor)
    passing = observation(
        box={"x1": 0, "y1": 450, "x2": 480, "y2": 950},
        temporal_center_displacement_ratio=0.06, temporal_center_path_ratio=0.08,
    )

    remembered_car, other = attributor.admit(
        in_frame(2000.0, car_cut_at(470), passing), {}, event_key="traffic",
        observed_at_epoch=2000.0,
    )

    assert remembered_car.attribution.role is ObjectActivityRole.SCENE_CONTEXT
    assert other.attribution.role is ObjectActivityRole.ACTIVE
    assert other.admitted is True
    assert memory_state(attributor) == before


def test_a_car_stopped_in_front_of_the_remembered_one_is_not_absorbed() -> None:
    attributor = parked_big_car()
    double_parked = observation(box={"x1": 0, "y1": 450, "x2": 480, "y2": 950})

    _, other = attributor.admit(
        in_frame(2000.0, car_cut_at(470), double_parked), {}, event_key="double",
        observed_at_epoch=2000.0,
    )

    assert other.attribution.evidence.as_dict()["scene_context_occlusion_match"] is False
    assert other.attribution.role is ObjectActivityRole.INDETERMINATE
    assert other.admitted is True


def test_a_car_behind_the_remembered_one_is_not_absorbed() -> None:
    attributor = parked_big_car()
    behind = observation(box={"x1": 500, "y1": 150, "x2": 1000, "y2": 420})

    remembered_car, other = attributor.admit(
        in_frame(2000.0, observation(box=dict(BIG_CAR)), behind), {}, event_key="behind",
        observed_at_epoch=2000.0,
    )

    assert remembered_car.attribution.role is ObjectActivityRole.SCENE_CONTEXT
    assert other.attribution.evidence.scene_context_memory_match is False
    assert other.attribution.role is ObjectActivityRole.INDETERMINATE


def test_another_view_of_the_same_place_is_not_an_occluder() -> None:
    attributor = parked_big_car()
    # Two vehicle boxes inside the remembered footprint: neither explains
    # the other as the remembered car partly hidden.
    left = observation(box={**BIG_CAR, "x2": 480})
    right = car_cut_at(470)

    first, second = attributor.admit(in_frame(2000.0, left, right), {}, event_key="two",
                                     observed_at_epoch=2000.0)

    for admission in (first, second):
        assert admission.attribution.evidence.as_dict()["scene_context_occlusion_match"] is False
        assert admission.admitted is True


def test_the_whole_remembered_car_in_view_means_a_partial_box_is_something_else() -> None:
    attributor = parked_big_car()

    whole, part = attributor.admit(
        in_frame(2000.0, observation(box=dict(BIG_CAR)), car_cut_at(450), person_between(300, 460)),
        {}, event_key="both", observed_at_epoch=2000.0,
    )[:2]

    assert whole.attribution.role is ObjectActivityRole.SCENE_CONTEXT
    assert part.attribution.evidence.as_dict()["scene_context_occlusion_match"] is False
    assert part.admitted is True


def test_a_person_standing_inside_a_remembered_person_is_not_absorbed() -> None:
    attributor = ObjectActivityAttributor("enforce", person_suppression="suppress")
    seated = {"x1": 400, "y1": 300, "x2": 600, "y2": 800}
    for index in range(4):
        attributor.admit([observation(label="person", box=dict(seated))], {},
                         event_key=f"seated-{index}", observed_at_epoch=1000.0 + index * 200.0)
    standing = observation(label="person", box={**seated, "x1": 500})
    bag = observation(label="suitcase", box={"x1": 390, "y1": 280, "x2": 510, "y2": 820})

    admission = attributor.admit(in_frame(2000.0, standing, bag), {}, event_key="standing",
                                 observed_at_epoch=2000.0)[0]

    assert admission.attribution.evidence.as_dict()["scene_context_occlusion_match"] is False
    assert admission.attribution.role is ObjectActivityRole.INDETERMINATE
    assert admission.admitted is True


# Review of the occlusion commit: the remembered vehicle must itself have been
# seen whole and still shortly before, or a vehicle that replaced it unseen,
# never learned because it was only ever seen beside a person, would inherit
# its sightings and known time.

def test_a_car_arriving_after_the_remembered_one_left_unseen_is_not_claimed() -> None:
    attributor = parked_big_car()
    # The van left unseen. A smaller car drives into the bay, stops, and its
    # driver stands in the empty part of the bay.
    arrival = attributor.admit(
        [car_cut_at(450, temporal_center_displacement_ratio=0.05, temporal_center_path_ratio=0.08)],
        {}, event_key="arrival", observed_at_epoch=3000.0,
    )[0]
    stopped = [
        attributor.admit(
            in_frame(at, car_cut_at(450), person_between(250, 460)), {},
            event_key=f"dropoff-{index}", observed_at_epoch=at,
        )[0]
        for index, at in enumerate((3030.0, 3060.0, 3090.0))
    ]

    assert arrival.admitted is True
    for admission in stopped:
        assert admission.attribution.evidence.as_dict()["scene_context_occlusion_match"] is False
        assert admission.attribution.role is ObjectActivityRole.INDETERMINATE
        assert admission.admitted is True


def test_a_parked_motorcycle_in_the_empty_bay_does_not_keep_a_departed_van() -> None:
    attributor = parked_big_car()
    motorcycle = observation(label="motorcycle", box={"x1": 220, "y1": 420, "x2": 460, "y2": 820})

    results = [
        attributor.admit(
            in_frame(at, car_cut_at(450), dict(motorcycle)), {}, event_key=f"small-{index}",
            observed_at_epoch=at,
        )[0]
        for index, at in enumerate((3000.0, 9200.0))
    ]

    for admission in results:
        assert admission.attribution.evidence.as_dict()["scene_context_occlusion_match"] is False
        assert admission.admitted is True
    # Nothing kept the van alive past two hours after it was last seen whole.
    assert all(subject.box != (0.2, 0.3, 0.9, 0.8) for _, subject in attributor.memory._subjects)


@pytest.mark.parametrize(("age", "claimed"), [(180.0, True), (181.0, False)])
def test_a_claim_needs_a_whole_sighting_within_three_minutes(age, claimed) -> None:
    from survng.app.scene_context_memory import OCCLUSION_MAX_WHOLE_SIGHTING_AGE_SECONDS

    assert OCCLUSION_MAX_WHOLE_SIGHTING_AGE_SECONDS == 180.0
    attributor = parked_big_car(last=2000.0 - age)

    admission = attributor.admit(
        in_frame(2000.0, car_cut_at(450), person_between(300, 460)), {}, event_key="people",
        observed_at_epoch=2000.0,
    )[0]

    assert admission.attribution.evidence.as_dict()["scene_context_occlusion_match"] is claimed
    assert (admission.attribution.role is ObjectActivityRole.SCENE_CONTEXT) is claimed


def test_one_frame_without_the_occluder_does_not_switch_occlusion_off() -> None:
    attributor = parked_big_car()
    before = memory_state(attributor)
    seen = []
    for frame, with_person in enumerate([True, False, True, True]):
        at = 2000.0 + frame
        car = car_cut_at(450, captured_at_epoch=at)
        items = [car]
        if with_person:
            person = person_between(300, 460)
            person["captured_at_epoch"] = at
            items.append(person)
        attributor.stamp_recorded(items, event_key="walkers", observed_at_epoch=at)
        seen.append((car["activity_evidence"]["scene_context_occlusion_match"], attributor.memory.count()))

    # The unexplained frame learns a partial subject, as before; the next
    # explained frame claims the car again and that duplicate collapses.
    assert seen == [(True, 1), (False, 2), (True, 1), (True, 1)]
    assert memory_state(attributor) == before


def test_a_vehicle_arriving_into_part_of_a_remembered_footprint_forgets_it() -> None:
    attributor = parked_big_car()
    # The van leaves; its departure is seen only once it is out of the bay.
    attributor.admit(
        [observation(box={"x1": 0, "y1": 600, "x2": 200, "y2": 900},
                     temporal_center_displacement_ratio=0.05, temporal_center_path_ratio=0.08)],
        {}, event_key="departure", observed_at_epoch=1970.0,
    )
    assert attributor.memory.count() == 1
    # A shorter car drives into the bay, well within three minutes.
    arrival = attributor.admit(
        [car_cut_at(450, temporal_center_displacement_ratio=0.05, temporal_center_path_ratio=0.08)],
        {}, event_key="arrival", observed_at_epoch=2010.0,
    )[0]
    stopped = attributor.admit(
        in_frame(2040.0, car_cut_at(450), person_between(250, 460)), {}, event_key="dropoff",
        observed_at_epoch=2040.0,
    )[0]

    assert arrival.attribution.role is ObjectActivityRole.ACTIVE
    assert stopped.attribution.evidence.as_dict()["scene_context_occlusion_match"] is False
    assert stopped.attribution.role is ObjectActivityRole.INDETERMINATE
    assert stopped.admitted is True


def test_movement_short_of_leaving_does_not_forget_a_partly_hidden_vehicle() -> None:
    attributor = parked_big_car()
    before = memory_state(attributor)

    # Credible but below the bound that forgets a location.
    attributor.admit(
        [car_cut_at(450, temporal_center_displacement_ratio=0.015, temporal_center_path_ratio=0.02)],
        {}, event_key="shuffle", observed_at_epoch=2000.0,
    )

    assert memory_state(attributor) == before
