"""Typed object activity attribution between detection and incident policy."""

from __future__ import annotations

import math
import threading
import time
from dataclasses import dataclass, replace
from enum import StrEnum
from typing import Any, Iterable, Literal, Mapping

from .object_motion import (
    MINIMUM_TRACKING_MATCH_IOU,
    MOVEMENT_BOX_SCALE,
    ObjectMotionEstimate,
    TemporalObjectMotionEvidence,
    edge_anchored_motion,
    estimate_object_motion,
    temporal_object_motion_evidence,
)
from .scene_context_memory import (
    InMemorySceneContextMemory,
    KnownSubject,
    Occluder,
    SceneContextMemory,
    known_long_enough,
    normalized_box,
)
from .stationary_policy import (
    ESTABLISHED_SCENE_CONTEXT_REASON,
    SPARSE_JITTER_SCENE_CONTEXT_REASON,
    PERSON_SUPPRESSION_VALUES,
    RECORDED_PERSON_SUPPRESSION,
    StationaryObjectPolicy,
    stationary_object_policy,
    stationary_suppression_exempt,
)


AttributionMode = Literal["off", "shadow", "enforce"]

# Sparse box jitter on a well-established remembered subject.
#
# A parked car seen at night may have only a few track samples per event.
# Its displacement is then the distance between one or two detections at each
# end of the track, and a box error of a few percent of the box moves it past
# the credible-movement threshold of 4% of the box diagonal. These constants
# let such a sighting stay scene context when strong prior evidence says the
# subject is parked exactly here, and nowhere else.
#
# Up to four samples. The production car had three. With five or more, an
# offset repeated across samples is supported movement, and the plain
# thresholds apply.
KNOWN_SUBJECT_JITTER_MAX_TRACK_OBSERVATIONS = 4
# Three times the plain scene_memory_min_prior_sightings of 2: the subject was
# seen still at this place in six earlier events, none of which moved it away.
# The production car carried 8 to 16.
KNOWN_SUBJECT_JITTER_MIN_PRIOR_SIGHTINGS = 6
# Jitter is absorbed only on the remembered footprint. The footprint is
# judged by where the box sits and how large it is, not by IoU, because IoU
# depends on the box's shape: for a wide, flat parked car (17.9% x 5.1% of
# the frame) a vertical error of 0.0083 already gives IoU 0.72, the same
# error sideways gives 0.95, and the jitter allowance itself permits 0.011.
#
# The box centre must lie within the jitter allowance of the remembered
# reference centre, the same bound the sighting's own movement must meet,
# so the footprint can never be wider than the jitter it absorbs; and within
# 6% of the reference diagonal, so it stays in proportion to a small box
# whose allowance is set by the movement floor (see _footprint_offset_bound). The
# reference box moves only with still sightings, so a car that creeps
# across events cannot drag its footprint along.
#
# Each side must be within a factor of 1.2 of the reference side. The memory
# match tolerates about a 15% scale error (IoU 0.72 on a shared centre is a
# factor of 1.18); a car turning out of its bay, or another vehicle in front
# of it, changes its box by more than that before its centre has moved the
# allowance. The production car's boxes were within 5% of the reference.
#
# A side may instead differ by as much as the centre may sit from the
# reference (_footprint_offset_bound), whichever is larger. One edge erring by
# that bound, the other held, changes the side by exactly that much and moves
# the centre half as far, so the size test accepts no edge error that the
# position test would refuse; a larger multiple would accept both edges
# erring apart by the full bound, a differently sized vehicle. It matters only
# for a side shorter than five times the bound, where 1.2 is tighter: the flat
# production car's 5.4% height (bound 0.0117) was sampled 0.0094 and 0.0099
# shorter, a factor of 1.21 and 1.23, with its centre on the reference.
#
# The bound is close to 6% of the box's long side, so for a very flat box it
# is a large part of the short one (40% of the height at 8:1 in frame units).
# No side may therefore differ by more than a factor of 1.25, whatever the
# bound: past that it is another vehicle, not box error.
KNOWN_SUBJECT_FOOTPRINT_MAX_SIDE_RATIO = 1.2
KNOWN_SUBJECT_FOOTPRINT_MAX_THIN_SIDE_RATIO = 1.25
# IoU only confirms that the box is the remembered subject, with the
# tracker's own same-object test. It is below the plain memory match of 0.72
# on purpose: within the two bounds above, a flat box reaches IoU 0.63 at the
# allowance and 0.54 with a 20% size error, and the production car's
# per-sample boxes overlapped the reference at 0.718 to 0.834. The risk is a
# car that has rolled up to the allowance (about a fifth of a flat box's
# height) toward or away from the camera, with sparse jitter, being absorbed
# once; it is never followed, so a further step leaves the footprint.
KNOWN_SUBJECT_FOOTPRINT_MIN_IOU = MINIMUM_TRACKING_MATCH_IOU
# Up to 1.5 movement thresholds, 6% of the box diagonal, for both displacement
# and excursion. This covers the production car's largest jitter, 1.33
# thresholds. The excursion allowance stays below the credible path threshold
# of 2.5 movement thresholds (or its 0.01 floor), so only displacement-led
# movement is ever absorbed. The allowance models detector box error, not a
# stillness preference, so it is the same at every tolerance.
KNOWN_SUBJECT_JITTER_MOVEMENT_FACTOR = 1.5
# It never exceeds 60% of the displacement that forgets the location, so
# movement that leaves the place is always well clear of it.
KNOWN_SUBJECT_JITTER_INVALIDATION_FRACTION = 0.6
# Jitter is judged on every sample. With three or four samples, the motion
# estimate drops a lone endpoint that its neighbours disagree with, and that
# endpoint is how a subject that starts to leave shows up. A track with a
# rejected sample, or without a versioned estimate saying none was rejected,
# keeps the plain thresholds.
# A sighting that matches a remembered subject seen still at this place in at
# least KNOWN_SUBJECT_JITTER_MIN_PRIOR_SIGHTINGS earlier events, and shows no
# credible movement, no zone entry and no robust new appearance, is scene
# context whatever its sample count, once it has been known for the minimum
# known time that every scene-context rule requires. It closes the band between "still" and
# "credibly moving", which otherwise stays indeterminate and admitted, for
# well-established subjects only: the bar is the same strong evidence the
# jitter rule asks for, three times the plain two prior sightings. Neither
# rule's sightings are still ones, so they do not blend the reference box or
# add a sighting; they only keep the subject from expiring (see
# refresh_subject). A subject seen in fewer than two samples that appeared
# during the event (absent from its first sample), such as a truck passing in
# front of a parked car, has nothing but that appearance to place it, so it is
# never this rule's subject. With two or more samples the appearance alone is
# not used: recorded refinement marks any track that missed its first sample
# as newly appeared, as a sparse night track of a parked car often does, and
# passing traffic shows credible movement instead.
# Movement at or beyond these bounds leaves the remembered location: the
# memory is forgotten there, not only this event's sighting.
LOCATION_INVALIDATION_DISPLACEMENT_RATIO = 0.02
LOCATION_INVALIDATION_DISPLACEMENT_FACTOR = 2.0
LOCATION_INVALIDATION_EXTENT_RATIO = 0.04
LOCATION_INVALIDATION_EXTENT_FACTOR = 4.0


def location_invalidation_bounds(movement_threshold: float) -> tuple[float, float]:
    """Displacement and extent at which a subject has left its remembered place."""
    return (
        max(LOCATION_INVALIDATION_DISPLACEMENT_RATIO,
            movement_threshold * LOCATION_INVALIDATION_DISPLACEMENT_FACTOR),
        max(LOCATION_INVALIDATION_EXTENT_RATIO,
            movement_threshold * LOCATION_INVALIDATION_EXTENT_FACTOR),
    )


def known_subject_jitter_allowance(movement_threshold: float) -> float:
    """Largest displacement and excursion absorbed as jitter for this box."""
    displacement_bound, _extent_bound = location_invalidation_bounds(movement_threshold)
    return min(
        movement_threshold * KNOWN_SUBJECT_JITTER_MOVEMENT_FACTOR,
        displacement_bound * KNOWN_SUBJECT_JITTER_INVALIDATION_FRACTION,
    )


def _center_offset(
    reference: tuple[float, float, float, float],
    box: tuple[float, float, float, float],
) -> float:
    """Distance between two box centres, in the frame units of displacement."""
    return math.dist(
        ((reference[0] + reference[2]) / 2.0, (reference[1] + reference[3]) / 2.0),
        ((box[0] + box[2]) / 2.0, (box[1] + box[3]) / 2.0),
    )


def _footprint_offset_bound(
    reference: tuple[float, float, float, float],
    jitter_allowance: float,
) -> float:
    """How far the box centre may sit from the remembered reference centre.

    The jitter allowance, and never more than the same 1.5 movement
    thresholds measured on the reference box itself without the 0.003 floor:
    6% of its diagonal. For most boxes the two agree; for a small, distant
    box the floor makes the allowance a large part of the box, and the
    diagonal keeps the footprint in proportion. The diagonal does not depend
    on which way the box errs.
    """
    diagonal = math.hypot(reference[2] - reference[0], reference[3] - reference[1])
    return min(
        jitter_allowance,
        diagonal * MOVEMENT_BOX_SCALE * KNOWN_SUBJECT_JITTER_MOVEMENT_FACTOR,
    )


def _sides_within(
    reference: tuple[float, float, float, float],
    box: tuple[float, float, float, float],
    ratio: float,
    absolute: float,
) -> bool:
    """Whether each side of ``box`` is within ``ratio`` of the reference side,
    or within ``absolute`` of it where that is wider."""
    for low, high in ((0, 2), (1, 3)):
        expected = reference[high] - reference[low]
        observed = box[high] - box[low]
        if expected <= 0.0 or observed <= 0.0:
            return False
        shorter, longer = sorted((expected, observed))
        allowed = max(
            ratio * shorter,
            min(shorter + absolute, KNOWN_SUBJECT_FOOTPRINT_MAX_THIN_SIDE_RATIO * shorter),
        )
        if longer > allowed:
            return False
    return True


def _frame_time(item: Mapping[str, Any]) -> float | None:
    """The capture time of the frame a detection came from, when it is known."""
    for key in ("frame_captured_at_epoch", "captured_at_epoch"):
        value = item.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
            return round(float(value), 6)
    return None


def frame_siblings(items: list[dict[str, Any]]) -> list[tuple[Occluder, ...]]:
    """For each detection, the other labelled detections from the same frame.

    Only these can show that part of a remembered subject is hidden. Two
    detections are from one frame when both record the same capture time; a
    detection without one has none.
    """
    entries = [
        (_frame_time(item), str(item.get("label") or "").strip().lower(), normalized_box(item))
        for item in items
    ]
    siblings: list[tuple[Occluder, ...]] = []
    for index, (frame, _label, _box) in enumerate(entries):
        if frame is None:
            siblings.append(())
            continue
        siblings.append(tuple(
            (label, box)
            for other, (other_frame, label, box) in enumerate(entries)
            if other != index and other_frame == frame and label and box is not None
        ))
    return siblings


class ObjectActivityRole(StrEnum):
    ACTIVE = "active"
    SCENE_CONTEXT = "scene_context"
    INDETERMINATE = "indeterminate"


@dataclass(frozen=True, slots=True)
class ObjectActivityEvidence:
    displacement_ratio: float
    path_ratio: float
    excursion_ratio: float | None
    movement_threshold: float
    track_observations: int
    pretrigger_observations: int
    posttrigger_observations: int
    robust_new_appearance: bool
    zone_entry: bool
    ema_region_overlap: bool
    ema_alignment_reliable: bool
    credible_movement: bool
    stable_across_trigger: bool
    scene_context_memory_match: bool
    scene_context_memory_sightings: int
    scene_context_memory_age_seconds: float | None
    reasons: tuple[str, ...]
    scene_context_jitter_allowance_ratio: float = 0.0
    scene_context_footprint_match: bool = False
    scene_context_footprint_sightings: int = 0
    scene_context_jitter_absorbed: bool = False
    scene_context_jitter_raw_displacement_ratio: float | None = None
    scene_context_jitter_isolated_points_rejected: int | None = None
    scene_context_footprint_center_offset_ratio: float | None = None
    # How long the matched subject had been known at the event's own time,
    # and the minimum known time every scene-context rule requires.
    scene_context_memory_known_seconds: float | None = None
    scene_context_min_known_seconds: float = 0.0
    scene_context_footprint_known_seconds: float | None = None
    # The memory matched the subject partly hidden by another detection in
    # the same frame (see scene_context_memory.occluded_subjects).
    scene_context_occlusion_match: bool = False
    # A well-established remembered subject judged on its edges: the centre
    # displacement and excursion it would otherwise have been judged on.
    edge_anchored_motion: bool = False
    centre_displacement_ratio: float | None = None
    centre_excursion_ratio: float | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "displacement_ratio": round(self.displacement_ratio, 5),
            "path_ratio": round(self.path_ratio, 5),
            "excursion_ratio": self.excursion_ratio,
            "motion_evidence_method": "legacy_path" if self.excursion_ratio is None else "bounded_excursion",
            "movement_threshold": round(self.movement_threshold, 5),
            "track_observations": self.track_observations,
            "pretrigger_observations": self.pretrigger_observations,
            "posttrigger_observations": self.posttrigger_observations,
            "robust_new_appearance": self.robust_new_appearance,
            "zone_entry": self.zone_entry,
            "ema_region_overlap": self.ema_region_overlap,
            "ema_alignment_reliable": self.ema_alignment_reliable,
            "credible_movement": self.credible_movement,
            "stable_across_trigger": self.stable_across_trigger,
            "scene_context_memory_match": self.scene_context_memory_match,
            "scene_context_memory_sightings": self.scene_context_memory_sightings,
            "scene_context_memory_age_seconds": (
                round(self.scene_context_memory_age_seconds, 3)
                if self.scene_context_memory_age_seconds is not None
                else None
            ),
            "reasons": list(self.reasons),
            "scene_context_jitter_allowance_ratio": round(
                self.scene_context_jitter_allowance_ratio, 5
            ),
            "scene_context_footprint_match": self.scene_context_footprint_match,
            "scene_context_footprint_sightings": self.scene_context_footprint_sightings,
            "scene_context_jitter_absorbed": self.scene_context_jitter_absorbed,
            "scene_context_jitter_raw_displacement_ratio": (
                round(self.scene_context_jitter_raw_displacement_ratio, 5)
                if self.scene_context_jitter_raw_displacement_ratio is not None
                else None
            ),
            "scene_context_jitter_isolated_points_rejected": (
                self.scene_context_jitter_isolated_points_rejected
            ),
            "scene_context_footprint_center_offset_ratio": (
                round(self.scene_context_footprint_center_offset_ratio, 5)
                if self.scene_context_footprint_center_offset_ratio is not None
                else None
            ),
            "scene_context_memory_known_seconds": _rounded_seconds(
                self.scene_context_memory_known_seconds
            ),
            "scene_context_min_known_seconds": round(self.scene_context_min_known_seconds, 3),
            "scene_context_footprint_known_seconds": _rounded_seconds(
                self.scene_context_footprint_known_seconds
            ),
            "scene_context_occlusion_match": self.scene_context_occlusion_match,
            "edge_anchored_motion": self.edge_anchored_motion,
            "centre_displacement_ratio": (
                round(self.centre_displacement_ratio, 5)
                if self.centre_displacement_ratio is not None else None
            ),
            "centre_excursion_ratio": (
                round(self.centre_excursion_ratio, 5)
                if self.centre_excursion_ratio is not None else None
            ),
        }


def _rounded_seconds(value: float | None) -> float | None:
    return round(value, 3) if value is not None else None


@dataclass(frozen=True, slots=True)
class ObjectActivityAttribution:
    observation: dict[str, Any]
    role: ObjectActivityRole
    confidence: float
    evidence: ObjectActivityEvidence

    def as_dict(self) -> dict[str, Any]:
        return {
            "role": self.role.value,
            "confidence": round(self.confidence, 4),
            "evidence": self.evidence.as_dict(),
        }


@dataclass(frozen=True, slots=True)
class ObjectIncidentAdmission:
    attribution: ObjectActivityAttribution
    detector_eligible: bool
    admitted: bool
    counterfactual_suppressed: bool
    reason: str

    def stored_observation(self) -> dict[str, Any]:
        if not self.attribution.observation.get("label"):
            return dict(self.attribution.observation)
        stored = dict(self.observation)
        stored["detector_incident_eligible"] = self.detector_eligible
        stored["activity_role"] = self.attribution.role.value
        stored["activity_confidence"] = round(self.attribution.confidence, 4)
        stored["activity_evidence"] = self.attribution.evidence.as_dict()
        stored["activity_counterfactual_suppressed"] = self.counterfactual_suppressed
        stored["activity_admission_reason"] = self.reason
        stored["activity_eligible"] = self.admitted
        if not self.admitted:
            stored["incident_eligible"] = False
            if self.counterfactual_suppressed:
                stored["incident_ineligible_reason"] = "stationary_scene_context"
                existing = stored.get("incident_ineligible_reasons")
                reasons = (
                    [str(value) for value in existing]
                    if isinstance(existing, list)
                    else [str(existing)] if existing else []
                )
                stored["incident_ineligible_reasons"] = list(dict.fromkeys([
                    *reasons,
                    "stationary_scene_context",
                ]))
        return stored

    @property
    def observation(self) -> dict[str, Any]:
        return self.attribution.observation


def apply_stationary_alert(
    observation: dict[str, Any],
    *,
    presence: str,
    mode: str,
    person_suppression: str = RECORDED_PERSON_SUPPRESSION,
) -> None:
    """Clear alert eligibility for an enforced stationary subject.

    An unconfirmed track keeps its temporal reason. Shadow mode records the
    counterfactual and leaves eligibility unchanged. An exempt person is
    neither suppressed nor a counterfactual.
    """
    effect = stationary_subject_effect(
        str(observation.get("activity_role") or ""),
        presence,
        mode,
        label=observation.get("label"),
        person_suppression=person_suppression,
    )
    if effect == "shadow":
        observation["alert_shadow_reasons"] = ["stationary_scene_context"]
    if effect != "enforce":
        return
    if observation.get("alert_reasons") == ["temporal_unconfirmed"]:
        return
    if str(observation.get("label") or "").lower() == "face":
        return
    observation["alert_eligible"] = False
    observation["alert_reasons"] = ["stationary_scene_context"]


def stationary_subject_effect(
    role: str,
    presence: str,
    mode: str,
    *,
    label: object = "",
    person_suppression: str = RECORDED_PERSON_SUPPRESSION,
) -> str:
    """How a proven stationary subject affects establishment and alerts.

    ``enforce`` suppresses presence. ``shadow`` records the counterfactual.
    Anything else, including a missing role or an exempt person, fails open.
    """
    if str(role or "") != "scene_context" or presence != "ignore":
        return ""
    if stationary_suppression_exempt(label, person_suppression):
        return ""
    if mode == "enforce":
        return "enforce"
    if mode == "shadow":
        return "shadow"
    return ""


def annotate_box_history_motion(
    observation: dict[str, Any],
    box_history: Any,
    *,
    width: float,
    height: float,
) -> None:
    """Attach bounded-excursion motion from a track's pixel box history."""
    if width <= 0 or height <= 0 or not isinstance(box_history, list):
        return
    centers: list[tuple[float, float, float]] = []
    boxes: list[tuple[float, float, float, float, float]] = []
    for sample in box_history:
        if not isinstance(sample, (list, tuple)) or len(sample) < 5:
            continue
        try:
            timestamp, x1, y1, x2, y2 = (float(value) for value in sample[:5])
        except (TypeError, ValueError):
            continue
        if not all(math.isfinite(value) for value in (timestamp, x1, y1, x2, y2)):
            continue
        centers.append((timestamp, (x1 + x2) / (2.0 * width), (y1 + y2) / (2.0 * height)))
        boxes.append((timestamp, x1 / width, y1 / height, x2 / width, y2 / height))
    estimate = estimate_object_motion(centers)
    edge_motion = edge_anchored_motion(boxes)
    if edge_motion is not None:
        observation["temporal_edge_motion"] = edge_motion.as_dict()
    else:
        observation.pop("temporal_edge_motion", None)
    observation["temporal_track_observations"] = estimate.samples
    observation["temporal_consensus"] = estimate.samples >= 2
    observation["temporal_pretrigger_observations"] = 1 if estimate.samples >= 2 else 0
    observation["temporal_posttrigger_observations"] = 1 if estimate.samples >= 2 else 0
    observation["temporal_center_displacement_ratio"] = estimate.raw_displacement_ratio
    observation["temporal_center_path_ratio"] = estimate.filtered_path_ratio
    observation["temporal_motion"] = estimate.as_dict()
    observation["temporal_robust_new_appearance"] = False
    observation.setdefault("temporal_zone_entry", False)


class ObjectActivityAttributor:
    """Class-agnostic attribution using bounded temporal evidence only.

    The initial enforcement boundary is intentionally conservative. It can
    prove an object is stable scene context, but incomplete evidence always
    remains indeterminate and therefore fail-open.
    """

    CONTEXT_MEMORY_TTL_SECONDS = 2 * 60 * 60
    CONTEXT_MEMORY_MAX_ENTRIES = 128
    CONTEXT_MEMORY_MAX_SIGHTINGS = 16

    def __init__(
        self,
        mode: AttributionMode = "enforce",
        stationary_tolerance: str = "balanced",
        *,
        memory: SceneContextMemory | None = None,
        camera_id: str = "",
        person_suppression: str = RECORDED_PERSON_SUPPRESSION,
    ) -> None:
        self.mode: AttributionMode = mode
        self.camera_id = camera_id
        # The camera passes its effective setting; standalone use keeps the
        # behaviour from before the setting, which suppressed a still person.
        self.person_suppression = (
            person_suppression
            if person_suppression in PERSON_SUPPRESSION_VALUES
            else RECORDED_PERSON_SUPPRESSION
        )
        self.memory: SceneContextMemory = memory or InMemorySceneContextMemory()
        self.stationary_policy: StationaryObjectPolicy = stationary_object_policy(
            stationary_tolerance
        )
        self._lock = threading.Lock()
        self._counts = {
            "evaluated": 0,
            "active": 0,
            "scene_context": 0,
            "indeterminate": 0,
            "counterfactual_suppressions": 0,
            "enforced_suppressions": 0,
            "zone_rejections": 0,
            "confidence_rejections": 0,
            "temporal_rejections": 0,
            "detector_admissions": 0,
            "semantic_rescue_candidates": 0,
            "semantic_rescue_admissions": 0,
            "semantic_rescue_rejections": 0,
        }
        self._reasons: dict[str, int] = {}
        self._semantic_rescue_by_source: dict[str, dict[str, int]] = {}
    def attribute(
        self,
        objects: Iterable[dict[str, Any]],
        qualification: Mapping[str, Any],
        *,
        event_key: str = "",
        observed_at_epoch: float | None = None,
    ) -> tuple[ObjectActivityAttribution, ...]:
        now = float(observed_at_epoch if observed_at_epoch is not None else time.time())
        key = event_key or f"runtime:{now:.6f}"
        items = [item for item in objects if isinstance(item, dict)]
        siblings = frame_siblings(items)
        attributed = tuple(
            self._attribute_one(
                item, qualification, event_key=key, observed_at_epoch=now, siblings=siblings[index],
            )
            for index, item in enumerate(items)
        )
        self._record(attributed)
        return attributed

    def admit(
        self,
        objects: Iterable[dict[str, Any]],
        qualification: Mapping[str, Any],
        *,
        event_key: str = "",
        observed_at_epoch: float | None = None,
    ) -> tuple[ObjectIncidentAdmission, ...]:
        results = self.attribute(
            objects,
            qualification,
            event_key=event_key,
            observed_at_epoch=observed_at_epoch,
        )
        return tuple(self._admit_one(result) for result in results)

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "mode": self.mode,
                **self._counts,
                "reasons": dict(self._reasons),
                "semantic_rescue_by_source": {
                    source: dict(counts)
                    for source, counts in self._semantic_rescue_by_source.items()
                },
                "stationary_person_suppression": self.person_suppression,
                "scene_context_memory_entries": self.memory.count(self.camera_id),
                "scene_context_memory_ttl_seconds": self.stationary_policy.scene_memory_ttl_seconds,
                "stationary_policy": self.stationary_policy.as_dict(),
            }

    def record_semantic_rescue(
        self,
        *,
        source: str,
        candidates: int,
        admitted: int,
        rejected: int,
    ) -> None:
        """Record final rescue outcomes after the admission policy runs."""
        if candidates <= 0:
            return
        normalized_source = str(source or "unknown").strip().lower() or "unknown"
        with self._lock:
            self._counts["semantic_rescue_candidates"] += max(0, int(candidates))
            self._counts["semantic_rescue_admissions"] += max(0, int(admitted))
            self._counts["semantic_rescue_rejections"] += max(0, int(rejected))
            counts = self._semantic_rescue_by_source.setdefault(
                normalized_source,
                {"candidates": 0, "admitted": 0, "rejected": 0},
            )
            counts["candidates"] += max(0, int(candidates))
            counts["admitted"] += max(0, int(admitted))
            counts["rejected"] += max(0, int(rejected))

    def reconfigure(self, mode: AttributionMode) -> None:
        with self._lock:
            self.mode = mode
            if mode == "off":
                self.memory.clear(self.camera_id)

    def reconfigure_stationary_tolerance(self, tolerance: str) -> None:
        with self._lock:
            self.stationary_policy = stationary_object_policy(tolerance)

    def reconfigure_stationary_person_suppression(self, value: str) -> None:
        with self._lock:
            if value in PERSON_SUPPRESSION_VALUES:
                self.person_suppression = value

    def suppresses_stationary(self, observation: Mapping[str, Any]) -> bool:
        """Whether this observation's label is suppressed when it is scene context."""
        return not stationary_suppression_exempt(observation.get("label"), self.person_suppression)

    def stamp_recorded(
        self,
        observations: Iterable[dict[str, Any]],
        *,
        event_key: str,
        observed_at_epoch: float,
    ) -> None:
        """Record the same activity role on recorded observations.

        Enforcement stays with establishment and alerts. This only writes the
        role, and it does not remember subjects while attribution is off.
        """
        if self.mode == "off":
            return
        items = [item for item in observations if isinstance(item, dict) and item.get("label")]
        siblings = frame_siblings(items)
        for index, item in enumerate(items):
            result = self._attribute_one(
                item,
                {},
                event_key=event_key,
                observed_at_epoch=observed_at_epoch,
                siblings=siblings[index],
            )
            item["activity_role"] = result.role.value
            item["activity_confidence"] = round(result.confidence, 4)
            item["activity_evidence"] = result.evidence.as_dict()

    def _attribute_one(
        self,
        observation: dict[str, Any],
        qualification: Mapping[str, Any],
        *,
        event_key: str,
        observed_at_epoch: float,
        siblings: tuple[Occluder, ...] = (),
    ) -> ObjectActivityAttribution:
        if not observation.get("label"):
            return self._result(
                observation,
                ObjectActivityRole.INDETERMINATE,
                0.0,
                qualification,
                reasons=("not_object_detection",),
            )
        with self.memory.hold():
            return self._attribute_measured(
                observation,
                qualification,
                event_key=event_key,
                observed_at_epoch=observed_at_epoch,
                siblings=siblings,
            )

    def _attribute_measured(
        self,
        observation: dict[str, Any],
        qualification: Mapping[str, Any],
        *,
        event_key: str,
        observed_at_epoch: float,
        siblings: tuple[Occluder, ...] = (),
    ) -> ObjectActivityAttribution:
        motion = temporal_object_motion_evidence(observation)
        support = self._estimate_support(observation)
        legacy = self._legacy_displacement(observation)
        centre_motion = None
        edge = self._known_subject_edge_motion(
            observation, motion, event_key=event_key, observed_at_epoch=observed_at_epoch,
        )
        if edge is not None:
            # A well-established remembered subject: judge it on the edges
            # that agree with its last box, never as moving more than its
            # centre showed. Every other guard is unchanged.
            centre_motion = motion
            motion = replace(
                motion,
                displacement_ratio=min(motion.displacement_ratio, edge.displacement_ratio),
                excursion_ratio=(
                    edge.excursion_ratio if motion.excursion_ratio is None
                    else min(motion.excursion_ratio, edge.excursion_ratio)
                ),
                path_ratio=min(motion.path_ratio, edge.raw_path_ratio),
            )
            raw = support[0]
            support = (
                edge.raw_displacement_ratio if raw is None else min(raw, edge.raw_displacement_ratio),
                edge.isolated_points_rejected,
            )
            legacy = min(legacy, edge.raw_displacement_ratio)
        stable_displacement, stable_extent = self.stationary_policy.scene_stable_limits(motion)
        # Without a box the limits would fall back to the largest movement
        # threshold; such a sighting cannot be placed, so it is never still.
        # Nor is one whose raw displacement is credible movement: the motion
        # estimate drops a lone endpoint that its neighbours disagree with,
        # and a track that is still until its last sample shows a departure.
        can_be_still = bool(
            motion.normalized_box is not None
            and not self._raw_movement(observation, motion, support[0], legacy=legacy)
        )
        consistent_track = self._consistent_track(observation)
        stable = bool(
            can_be_still
            and consistent_track
            and motion.stable(
                maximum_displacement_ratio=stable_displacement,
                maximum_path_ratio=stable_extent,
                require_trigger_span=True,
            )
        )
        stable_observation = bool(
            can_be_still
            and consistent_track
            and motion.temporal_evidence_available
            and motion.displacement_ratio <= stable_displacement
            and motion.movement_extent_ratio <= stable_extent
            and not motion.zone_entry
        )
        return self._attribute_stable(
            observation,
            qualification,
            motion=motion,
            stable=stable,
            stable_observation=stable_observation,
            consistent_track=consistent_track,
            event_key=event_key,
            observed_at_epoch=observed_at_epoch,
            siblings=siblings,
            support=support,
            legacy=legacy,
            centre_motion=centre_motion,
        )

    @staticmethod
    def _consistent_track(observation: Mapping[str, Any]) -> bool:
        """Whether a track's samples may show it still across its event.

        Recorded consensus also requires an admissible track, with an
        observation in an incident zone and its confirmations at the
        confidence floor, so a detector-ineligible track fails it however
        consistent its samples are. Such a record is judged on its samples,
        as the per-sample observations of the same track already are, and
        still needs two of them. Its role is audit only: a detector-ineligible
        object is never admitted or suppressed (_admit_one).
        """
        return bool(
            observation.get("temporal_consensus") is True
            or (
                observation.get("incident_eligible") is False
                and observation.get("auxiliary_detection") is not True
            )
        )

    def _attribute_stable(
        self,
        observation: dict[str, Any],
        qualification: Mapping[str, Any],
        *,
        motion: TemporalObjectMotionEvidence,
        stable: bool,
        stable_observation: bool,
        consistent_track: bool,
        event_key: str,
        observed_at_epoch: float,
        siblings: tuple[Occluder, ...] = (),
        support: tuple[float | None, int | None] | None = None,
        legacy: float | None = None,
        centre_motion: TemporalObjectMotionEvidence | None = None,
    ) -> ObjectActivityAttribution:
        raw_displacement, rejected_points = (
            self._estimate_support(observation) if support is None else support
        )
        if legacy is None:
            legacy = self._legacy_displacement(observation)
        # Another detection in the same frame may show that this box is a
        # remembered subject partly hidden. That never makes suppression
        # easier than a whole sighting: a sighting with credible movement
        # (including on its raw samples), a zone entry or a new appearance
        # is judged exactly as before, without its siblings.
        occluders = siblings if (
            siblings
            and not motion.credible_movement
            and not motion.zone_entry
            and not motion.robust_new_appearance
            and not (motion.newly_appeared and not motion.temporal_evidence_available)
            and not self._raw_movement(observation, motion, raw_displacement, legacy=legacy)
        ) else ()
        found = self._context_memory_evidence(
            observation,
            event_key=event_key,
            observed_at_epoch=observed_at_epoch,
            occluders=occluders,
        )
        occluded = found is not None and found.occluded
        memory_match = found is not None
        memory_sightings = found.prior_sightings if found is not None else 0
        memory_age = found.age_seconds if found is not None else None
        memory_known = found.known_seconds if found is not None else None
        # Every rule below that classes a sighting as scene context requires
        # the subject to have been known this long at the event's own time.
        # Before then the subject is treated as unknown: fail-open.
        min_known = self.stationary_policy.scene_memory_min_known_seconds
        known_enough = known_long_enough(memory_known, min_known)
        ema_overlap = self._ema_overlap(observation, qualification)
        jitter_allowance = known_subject_jitter_allowance(motion.movement_threshold)
        footprint_match, footprint_sightings, footprint_offset, footprint_box, footprint_known = self._known_footprint_evidence(
            observation,
            motion,
            jitter_allowance=jitter_allowance,
            raw_displacement=raw_displacement,
            rejected_points=rejected_points,
            stable_observation=stable_observation,
            consistent_track=consistent_track,
            event_key=event_key,
            observed_at_epoch=observed_at_epoch,
        )
        jitter_absorbed = bool(
            footprint_match
            and footprint_sightings >= KNOWN_SUBJECT_JITTER_MIN_PRIOR_SIGHTINGS
        )
        # The subject a sighting that is not still keeps alive, if any.
        refresh_box: tuple[float, float, float, float] | None = None
        if jitter_absorbed:
            # Not a still sighting, so it neither builds the memory nor,
            # since it is not movement, erases it.
            role = ObjectActivityRole.SCENE_CONTEXT
            confidence = 0.8
            reasons = (SPARSE_JITTER_SCENE_CONTEXT_REASON,)
            refresh_box = footprint_box
        elif motion.credible_movement:
            role = ObjectActivityRole.ACTIVE
            confidence = self._bounded(
                0.72
                + min(
                    0.25,
                    motion.displacement_ratio * 4.0 + motion.movement_extent_ratio * 2.0,
                )
            )
            reasons = ("credible_temporal_movement",)
        elif motion.zone_entry:
            role = ObjectActivityRole.ACTIVE
            confidence = 0.86
            reasons = ("zone_entry",)
        elif (
            stable_observation
            and memory_match
            and memory_sightings >= self.stationary_policy.scene_memory_min_prior_sightings
            and known_enough
        ):
            role = ObjectActivityRole.SCENE_CONTEXT
            confidence = self._bounded(0.86 + min(0.1, memory_sightings * 0.02))
            reasons = ("repeated_stable_scene_context",)
        elif (
            memory_match
            and memory_sightings >= KNOWN_SUBJECT_JITTER_MIN_PRIOR_SIGHTINGS
            and known_enough
            and not motion.robust_new_appearance
            and not (motion.newly_appeared and not motion.temporal_evidence_available)
            and not self._raw_movement(observation, motion, raw_displacement, legacy=legacy)
        ):
            role = ObjectActivityRole.SCENE_CONTEXT
            confidence = 0.8
            reasons = (ESTABLISHED_SCENE_CONTEXT_REASON,)
            refresh_box = found.box if found is not None else None
        else:
            role = ObjectActivityRole.INDETERMINATE
            confidence = 0.35 if motion.track_observations >= 2 else 0.15
            reasons = (
                ("robust_new_appearance_without_causal_motion",)
                if motion.robust_new_appearance
                else ("insufficient_causal_evidence",)
            )
        result = self._result(
            observation,
            role,
            confidence,
            qualification,
            motion=motion,
            ema_overlap=ema_overlap,
            stable=stable,
            memory_match=memory_match,
            memory_sightings=memory_sightings,
            memory_age=memory_age,
            reasons=reasons,
            jitter_allowance=jitter_allowance,
            footprint_match=footprint_match,
            footprint_sightings=footprint_sightings,
            jitter_absorbed=jitter_absorbed,
            jitter_raw_displacement=raw_displacement,
            jitter_rejected_points=rejected_points,
            footprint_offset=footprint_offset,
            memory_known=memory_known,
            footprint_known=footprint_known,
            occluded=occluded,
            centre_motion=centre_motion,
        )
        observed_box = self._normalized_box(observation)
        edge_judged = centre_motion is not None
        if edge_judged and role is not ObjectActivityRole.ACTIVE and refresh_box is None and found is not None:
            # Judged on its edges, a sighting only keeps its remembered subject
            # alive: it never adds a still sighting or moves the reference box,
            # so a vehicle that creeps between events cannot drag its place.
            refresh_box = found.box
        if occluded and observed_box is not None and role is not ObjectActivityRole.ACTIVE and (
            stable_observation or refresh_box is not None
        ):
            # A partial box never builds or reshapes the memory: it is
            # attached to its subject, keeping it alive, and duplicates
            # learned from earlier partial boxes collapse.
            self.memory.attach_occluded(
                camera_id=self.camera_id,
                label=str(observation.get("label") or "").strip().lower(),
                box=observed_box,
                occluders=occluders,
                event_key=event_key,
                observed_at_epoch=observed_at_epoch,
                min_iou=self.stationary_policy.scene_memory_min_iou,
                ttl_seconds=self.stationary_policy.scene_memory_ttl_seconds,
            )
        elif stable_observation and role is not ObjectActivityRole.ACTIVE and not edge_judged:
            self._remember_scene_context(
                observation,
                event_key=event_key,
                observed_at_epoch=observed_at_epoch,
            )
        elif role is ObjectActivityRole.ACTIVE:
            displacement_bound, extent_bound = location_invalidation_bounds(
                motion.movement_threshold
            )
            # Forgetting the place reads the centre: the edges only ever
            # limit suppression, never what a vehicle that left leaves behind.
            moved = centre_motion if centre_motion is not None else motion
            self._forget_scene_context_observation(
                observation,
                event_key=event_key,
                invalidate_location=bool(
                    motion.zone_entry
                    or moved.displacement_ratio >= displacement_bound
                    or moved.movement_extent_ratio >= extent_bound
                ),
            )
        elif refresh_box is not None:
            self.memory.refresh(
                camera_id=self.camera_id,
                label=str(observation.get("label") or "").strip().lower(),
                reference_box=refresh_box,
                event_key=event_key,
                observed_at_epoch=observed_at_epoch,
                ttl_seconds=self.stationary_policy.scene_memory_ttl_seconds,
            )
        return result

    @staticmethod
    def _raw_movement(
        observation: Mapping[str, Any],
        motion: TemporalObjectMotionEvidence,
        raw_displacement: float | None,
        *,
        legacy: float | None = None,
    ) -> bool:
        """Credible displacement on every sample, before any is rejected.

        The motion estimate drops a lone endpoint that its neighbours disagree
        with, and that endpoint is how a subject that starts to leave shows
        up. The established rule therefore also checks the raw displacement,
        and the legacy centre displacement, against the movement threshold.
        """
        if legacy is None:
            legacy = ObjectActivityAttributor._legacy_displacement(observation)
        return max(raw_displacement or 0.0, legacy) >= motion.movement_threshold

    @staticmethod
    def _legacy_displacement(observation: Mapping[str, Any]) -> float:
        try:
            legacy = float(observation.get("temporal_center_displacement_ratio") or 0.0)
        except (TypeError, ValueError):
            return 0.0
        return legacy if math.isfinite(legacy) else 0.0

    def _known_subject_edge_motion(
        self,
        observation: Mapping[str, Any],
        motion: TemporalObjectMotionEvidence,
        *,
        event_key: str,
        observed_at_epoch: float,
    ) -> ObjectMotionEstimate | None:
        """The edge-anchored estimate, for a well-established remembered subject only.

        Snow or rain at the lens, or a light change, cuts one side of a parked
        vehicle's box in some frames; its centre then moves although the
        vehicle does not, enough to read as credible movement. The edges that
        agree with the track's last box do not move. The estimate is recorded
        on every track (object_motion.edge_anchored_motion, None when the track
        ends on a cut box, as one leaving behind something does); it is used
        only where the memory places a subject seen still at this place in at
        least KNOWN_SUBJECT_JITTER_MIN_PRIOR_SIGHTINGS earlier events and known
        for the minimum known time, and never for a zone entry or a robust new
        appearance. Anything else is judged on its centre, as before.
        """
        payload = observation.get("temporal_edge_motion")
        if not isinstance(payload, Mapping) or payload.get("version") != 2:
            return None
        if motion.zone_entry or motion.robust_new_appearance or motion.normalized_box is None:
            return None
        try:
            values = {
                key: float(payload[key])
                for key in ("displacement_ratio", "excursion_ratio", "raw_displacement_ratio",
                            "raw_path_ratio", "filtered_path_ratio")
            }
            rejected = int(payload["isolated_points_rejected"])
            samples = int(payload["samples"])
        except (KeyError, TypeError, ValueError):
            return None
        if not all(math.isfinite(value) and value >= 0.0 for value in values.values()) or rejected < 0:
            return None
        label = str(observation.get("label") or "").strip().lower()
        if not label:
            return None
        known = any(
            subject.prior_sightings >= KNOWN_SUBJECT_JITTER_MIN_PRIOR_SIGHTINGS
            and known_long_enough(subject.known_seconds, self.stationary_policy.scene_memory_min_known_seconds)
            for subject in self.memory.known_subjects(
                camera_id=self.camera_id,
                label=label,
                box=motion.normalized_box,
                event_key=event_key,
                observed_at_epoch=observed_at_epoch,
                min_iou=KNOWN_SUBJECT_FOOTPRINT_MIN_IOU,
                ttl_seconds=self.stationary_policy.scene_memory_ttl_seconds,
            )
        )
        if not known:
            return None
        return ObjectMotionEstimate(
            displacement_ratio=values["displacement_ratio"],
            excursion_ratio=values["excursion_ratio"],
            raw_displacement_ratio=values["raw_displacement_ratio"],
            raw_path_ratio=values["raw_path_ratio"],
            filtered_path_ratio=values["filtered_path_ratio"],
            samples=samples,
            isolated_points_rejected=rejected,
        )

    def _known_footprint_evidence(
        self,
        observation: Mapping[str, Any],
        motion: TemporalObjectMotionEvidence,
        *,
        jitter_allowance: float,
        raw_displacement: float | None,
        rejected_points: int | None,
        stable_observation: bool,
        consistent_track: bool,
        event_key: str,
        observed_at_epoch: float,
    ) -> tuple[
        bool, int, float | None, tuple[float, float, float, float] | None, float | None
    ]:
        """Whether a jittering sighting sits on a well-established footprint.

        Only a sighting that fails stillness by its displacement or excursion
        alone, from a sparse track, within the jitter allowance, is checked.
        A still sighting keeps the plain rule, and zone entry, a robust new
        appearance, a rejected sample, or incomplete evidence is never jitter.

        Returns the match, the matched subject's prior sightings, the
        distance of the box centre from the matched reference centre (or the
        nearest well-established one when none matched), the matched
        reference box, and how long the matched subject had been known.
        A subject not yet known for the minimum known time is not
        well-established, whatever its sightings.
        """
        if not (
            not stable_observation
            and motion.normalized_box is not None
            and consistent_track
            and motion.temporal_evidence_available
            and motion.track_observations <= KNOWN_SUBJECT_JITTER_MAX_TRACK_OBSERVATIONS
            and not motion.zone_entry
            and not motion.robust_new_appearance
            and motion.displacement_ratio <= jitter_allowance
            and motion.movement_extent_ratio <= jitter_allowance
            and rejected_points == 0
            and raw_displacement is not None
            and raw_displacement <= jitter_allowance
        ):
            return False, 0, None, None, None
        label = str(observation.get("label") or "").strip().lower()
        box = self._normalized_box(observation)
        if not label or box is None:
            return False, 0, None, None, None
        candidates = [
            subject
            for subject in self.memory.known_subjects(
                camera_id=self.camera_id,
                label=label,
                box=box,
                event_key=event_key,
                observed_at_epoch=observed_at_epoch,
                min_iou=KNOWN_SUBJECT_FOOTPRINT_MIN_IOU,
                ttl_seconds=self.stationary_policy.scene_memory_ttl_seconds,
            )
            if subject.prior_sightings >= KNOWN_SUBJECT_JITTER_MIN_PRIOR_SIGHTINGS
            and known_long_enough(
                subject.known_seconds, self.stationary_policy.scene_memory_min_known_seconds,
            )
        ]
        if not candidates:
            return False, 0, None, None, None
        matched = [
            subject
            for subject in candidates
            if _center_offset(subject.box, box) <= _footprint_offset_bound(subject.box, jitter_allowance)
            and _sides_within(
                subject.box, box, KNOWN_SUBJECT_FOOTPRINT_MAX_SIDE_RATIO,
                _footprint_offset_bound(subject.box, jitter_allowance),
            )
        ]
        if not matched:
            return False, 0, min(_center_offset(subject.box, box) for subject in candidates), None, None
        best = max(
            matched,
            key=lambda subject: (subject.prior_sightings, -_center_offset(subject.box, box)),
        )
        return True, best.prior_sightings, _center_offset(best.box, box), best.box, best.known_seconds

    @staticmethod
    def _estimate_support(observation: Mapping[str, Any]) -> tuple[float | None, int | None]:
        """Raw displacement and rejected samples from a versioned motion estimate."""
        estimate = observation.get("temporal_motion")
        if not isinstance(estimate, Mapping) or estimate.get("version") != 2:
            return None, None
        try:
            raw = float(estimate["raw_displacement_ratio"])
            rejected = int(estimate["isolated_points_rejected"])
        except (KeyError, TypeError, ValueError):
            return None, None
        if not math.isfinite(raw) or raw < 0.0 or rejected < 0:
            return None, None
        return raw, rejected

    def _result(
        self,
        observation: dict[str, Any],
        role: ObjectActivityRole,
        confidence: float,
        qualification: Mapping[str, Any],
        *,
        motion: TemporalObjectMotionEvidence | None = None,
        ema_overlap: bool | None = None,
        stable: bool = False,
        memory_match: bool = False,
        memory_sightings: int = 0,
        memory_age: float | None = None,
        reasons: tuple[str, ...] = (),
        jitter_allowance: float | None = None,
        footprint_match: bool = False,
        footprint_sightings: int = 0,
        jitter_absorbed: bool = False,
        jitter_raw_displacement: float | None = None,
        jitter_rejected_points: int | None = None,
        footprint_offset: float | None = None,
        memory_known: float | None = None,
        footprint_known: float | None = None,
        occluded: bool = False,
        centre_motion: TemporalObjectMotionEvidence | None = None,
    ) -> ObjectActivityAttribution:
        motion = motion or temporal_object_motion_evidence(observation)
        overlap = self._ema_overlap(observation, qualification) if ema_overlap is None else ema_overlap
        return ObjectActivityAttribution(
            observation=dict(observation),
            role=role,
            confidence=self._bounded(confidence),
            evidence=ObjectActivityEvidence(
                displacement_ratio=motion.displacement_ratio,
                path_ratio=motion.path_ratio,
                excursion_ratio=motion.excursion_ratio,
                movement_threshold=motion.movement_threshold,
                track_observations=motion.track_observations,
                pretrigger_observations=motion.pretrigger_observations,
                posttrigger_observations=motion.posttrigger_observations,
                robust_new_appearance=motion.robust_new_appearance,
                zone_entry=motion.zone_entry,
                ema_region_overlap=overlap,
                # Main/substream registration is not currently calibrated.
                # Keep overlap diagnostic until an explicit mapping exists.
                ema_alignment_reliable=False,
                credible_movement=motion.credible_movement,
                stable_across_trigger=stable,
                scene_context_memory_match=memory_match,
                scene_context_memory_sightings=memory_sightings,
                scene_context_memory_age_seconds=memory_age,
                reasons=reasons,
                scene_context_jitter_allowance_ratio=(
                    known_subject_jitter_allowance(motion.movement_threshold)
                    if jitter_allowance is None
                    else jitter_allowance
                ),
                scene_context_footprint_match=footprint_match,
                scene_context_footprint_sightings=footprint_sightings,
                scene_context_jitter_absorbed=jitter_absorbed,
                scene_context_jitter_raw_displacement_ratio=jitter_raw_displacement,
                scene_context_jitter_isolated_points_rejected=jitter_rejected_points,
                scene_context_footprint_center_offset_ratio=footprint_offset,
                scene_context_memory_known_seconds=memory_known,
                scene_context_min_known_seconds=(
                    self.stationary_policy.scene_memory_min_known_seconds
                ),
                scene_context_footprint_known_seconds=footprint_known,
                scene_context_occlusion_match=occluded,
                edge_anchored_motion=centre_motion is not None,
                centre_displacement_ratio=(
                    centre_motion.displacement_ratio if centre_motion is not None else None
                ),
                centre_excursion_ratio=(
                    centre_motion.excursion_ratio if centre_motion is not None else None
                ),
            ),
        )

    def _context_memory_evidence(
        self,
        observation: Mapping[str, Any],
        *,
        event_key: str,
        observed_at_epoch: float,
        occluders: tuple[Occluder, ...] = (),
    ) -> KnownSubject | None:
        label = str(observation.get("label") or "").strip().lower()
        box = self._normalized_box(observation)
        if not label or box is None:
            return None
        return self.memory.lookup(
            camera_id=self.camera_id,
            label=label,
            box=box,
            event_key=event_key,
            observed_at_epoch=observed_at_epoch,
            min_iou=self.stationary_policy.scene_memory_min_iou,
            ttl_seconds=self.stationary_policy.scene_memory_ttl_seconds,
            occluders=occluders,
        )

    def _remember_scene_context(
        self,
        observation: Mapping[str, Any],
        *,
        event_key: str,
        observed_at_epoch: float,
    ) -> None:
        label = str(observation.get("label") or "").strip().lower()
        box = self._normalized_box(observation)
        if not label or box is None:
            return
        self.memory.remember(
            camera_id=self.camera_id,
            label=label,
            box=box,
            event_key=event_key,
            observed_at_epoch=observed_at_epoch,
            min_iou=self.stationary_policy.scene_memory_min_iou,
            ttl_seconds=self.stationary_policy.scene_memory_ttl_seconds,
            max_entries=self.CONTEXT_MEMORY_MAX_ENTRIES,
            max_sightings=self.CONTEXT_MEMORY_MAX_SIGHTINGS,
        )

    def _forget_scene_context_observation(
        self,
        observation: Mapping[str, Any],
        *,
        event_key: str,
        invalidate_location: bool,
    ) -> None:
        label = str(observation.get("label") or "").strip().lower()
        box = self._normalized_box(observation)
        if not label or box is None:
            return
        self.memory.forget(
            camera_id=self.camera_id,
            label=label,
            box=box,
            event_key=event_key,
            invalidate_location=invalidate_location,
            min_iou=self.stationary_policy.scene_memory_min_iou,
        )

    def _admit_one(
        self,
        attribution: ObjectActivityAttribution,
    ) -> ObjectIncidentAdmission:
        observation = attribution.observation
        detector_eligible = observation.get("incident_eligible") is not False
        scene_context = attribution.role is ObjectActivityRole.SCENE_CONTEXT
        exempt = scene_context and not self.suppresses_stationary(observation)
        # The role stays scene context for audit; an exempt person is neither
        # suppressed nor a counterfactual suppression.
        counterfactual = bool(detector_eligible and scene_context and not exempt)
        enforced = self.mode == "enforce" and counterfactual
        return ObjectIncidentAdmission(
            attribution=attribution,
            detector_eligible=detector_eligible,
            admitted=bool(detector_eligible and not enforced),
            counterfactual_suppressed=counterfactual,
            reason=(
                "stationary_scene_context"
                if enforced
                else "shadow_scene_context"
                if counterfactual
                else "detector_ineligible"
                if not detector_eligible
                else "stationary_person_exempt"
                if exempt
                else "activity_eligible"
            ),
        )

    def _record(self, results: tuple[ObjectActivityAttribution, ...]) -> None:
        with self._lock:
            for result in results:
                if not result.observation.get("label"):
                    continue
                self._counts["evaluated"] += 1
                self._counts[result.role.value] += 1
                if result.observation.get("incident_eligible") is not False:
                    self._counts["detector_admissions"] += 1
                elif result.observation.get("confidence_eligible") is False:
                    self._counts["confidence_rejections"] += 1
                elif result.observation.get("zone_eligible") is False:
                    self._counts["zone_rejections"] += 1
                elif result.observation.get("temporal_eligible") is False:
                    self._counts["temporal_rejections"] += 1
                counterfactual = bool(
                    result.observation.get("incident_eligible") is not False
                    and result.role is ObjectActivityRole.SCENE_CONTEXT
                    and self.suppresses_stationary(result.observation)
                )
                if counterfactual:
                    self._counts["counterfactual_suppressions"] += 1
                    if self.mode == "enforce":
                        self._counts["enforced_suppressions"] += 1
                for reason in result.evidence.reasons:
                    self._reasons[reason] = self._reasons.get(reason, 0) + 1

    @staticmethod
    def _normalized_box(
        observation: Mapping[str, Any],
    ) -> tuple[float, float, float, float] | None:
        return normalized_box(observation)

    @staticmethod
    def _box_iou(
        left: tuple[float, float, float, float],
        right: tuple[float, float, float, float],
    ) -> float:
        intersection_width = max(0.0, min(left[2], right[2]) - max(left[0], right[0]))
        intersection_height = max(0.0, min(left[3], right[3]) - max(left[1], right[1]))
        intersection = intersection_width * intersection_height
        left_area = max(0.0, left[2] - left[0]) * max(0.0, left[3] - left[1])
        right_area = max(0.0, right[2] - right[0]) * max(0.0, right[3] - right[1])
        union = left_area + right_area - intersection
        return intersection / union if union > 0.0 else 0.0

    @staticmethod
    def _ema_overlap(
        observation: Mapping[str, Any],
        qualification: Mapping[str, Any],
    ) -> bool:
        features = qualification.get("features")
        regions = features.get("motion_regions") if isinstance(features, Mapping) else None
        box = observation.get("box")
        try:
            width = float(observation.get("detection_frame_width") or 0.0)
            height = float(observation.get("detection_frame_height") or 0.0)
            if not isinstance(box, Mapping) or width <= 0 or height <= 0:
                return False
            normalized = (
                float(box["x1"]) / width,
                float(box["y1"]) / height,
                float(box["x2"]) / width,
                float(box["y2"]) / height,
            )
        except (KeyError, TypeError, ValueError):
            return False
        if not all(math.isfinite(value) for value in normalized):
            return False
        if not isinstance(regions, list):
            return False
        x1, y1, x2, y2 = normalized
        for region in regions:
            if not isinstance(region, (list, tuple)) or len(region) != 4:
                continue
            try:
                rx1, ry1, rx2, ry2 = (float(value) for value in region)
            except (TypeError, ValueError):
                continue
            if min(x2, rx2) > max(x1, rx1) and min(y2, ry2) > max(y1, ry1):
                return True
        return False

    @staticmethod
    def _bounded(value: float) -> float:
        return max(0.0, min(1.0, float(value)))
