"""Shared stationary-object policy across motion and semantic attribution."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any, Protocol


# How long a remembered subject must have been known, at the event's own
# time, before any rule may class a sighting of it as scene context. A
# sighting is one event key, and several events can occur within seconds of
# each other: on a live host two cars became scene context about a minute
# after they stopped, each after two prior sightings 30-60 s apart, and a
# returning car within 50 s of arriving. Counting sightings alone therefore
# ignored a drop-off before it left.
#
# The minimum is a few minutes: long enough that a drop-off, a pickup or a
# parcel delivery (typically one to four minutes at the kerb) leaves before
# it is ignored, short enough that a car parked for the evening stops raising
# incidents soon. Until then the subject is treated exactly as an unknown one
# (indeterminate, admitted), so a newly parked vehicle raises on every
# trigger for this long. "low" tolerates the least stillness, so it waits
# longest and also covers a longer service visit; "high" is quickest to
# ignore and still covers a drop-off.
SCENE_MEMORY_MIN_KNOWN_SECONDS_LOW = 10 * 60.0
SCENE_MEMORY_MIN_KNOWN_SECONDS_BALANCED = 5 * 60.0
SCENE_MEMORY_MIN_KNOWN_SECONDS_HIGH = 3 * 60.0
# Establishment assigns a role to an unstamped box from the memory without
# knowing the camera's tolerance (its policy snapshot does not record it). It
# uses the longest minimum, so it is never quicker than live attribution.
ESTABLISHMENT_SCENE_MEMORY_MIN_KNOWN_SECONDS = max(
    SCENE_MEMORY_MIN_KNOWN_SECONDS_LOW,
    SCENE_MEMORY_MIN_KNOWN_SECONDS_BALANCED,
    SCENE_MEMORY_MIN_KNOWN_SECONDS_HIGH,
)


class _MovementThresholds(Protocol):
    @property
    def movement_threshold(self) -> float: ...

    @property
    def path_threshold(self) -> float: ...


@dataclass(frozen=True, slots=True)
class StationaryObjectPolicy:
    name: str
    background_learning_seconds: float
    background_learning_rate: float
    displacement_ratio: float
    path_ratio: float
    containment_ratio: float
    progress_ratio: float
    maximum_displacement_ratio: float
    # Stillness for scene context follows the credible-movement thresholds of
    # the observed box, which grow with its size (see scene_stable_limits).
    # These two ratios are the fixed limits that applied to every box before.
    # They remain the floor, so mid-sized boxes keep their behaviour. For the
    # smallest boxes, near the movement floor, the margin below lowers them
    # where they used to reach or overlap credible movement.
    scene_stable_displacement_ratio: float
    scene_stable_path_ratio: float
    # A larger box may hold this fraction of its credible-movement thresholds
    # and still be stable. For a 100 px box in a 1000 px frame, balanced 0.45
    # is about the former fixed limits.
    scene_stable_movement_fraction: float
    # Stable never exceeds this fraction of the credible-movement thresholds,
    # so no sighting is both stable and credible movement, and the band
    # between them stays indeterminate and admitted.
    scene_stable_margin: float
    scene_memory_ttl_seconds: float = 2 * 60 * 60
    scene_memory_min_iou: float = 0.72
    scene_memory_min_prior_sightings: int = 2
    scene_memory_min_known_seconds: float = SCENE_MEMORY_MIN_KNOWN_SECONDS_BALANCED

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)

    def scene_stable_limits(self, motion: _MovementThresholds) -> tuple[float, float]:
        """Largest displacement and extent that count as stillness for this box."""
        return (
            min(
                motion.movement_threshold * self.scene_stable_margin,
                max(
                    self.scene_stable_displacement_ratio,
                    motion.movement_threshold * self.scene_stable_movement_fraction,
                ),
            ),
            min(
                motion.path_threshold * self.scene_stable_margin,
                max(
                    self.scene_stable_path_ratio,
                    motion.path_threshold * self.scene_stable_movement_fraction,
                ),
            ),
        )


_POLICIES = {
    "low": StationaryObjectPolicy(
        "low", 12.0, 0.03, 0.006, 0.015, 0.012, 0.18, 0.035, 0.0015, 0.004,
        0.25, 0.5,
        scene_memory_min_known_seconds=SCENE_MEMORY_MIN_KNOWN_SECONDS_LOW,
    ),
    "balanced": StationaryObjectPolicy(
        "balanced", 8.0, 0.05, 0.01, 0.025, 0.025, 0.32, 0.065, 0.0025, 0.006,
        0.45, 0.7,
        scene_memory_min_known_seconds=SCENE_MEMORY_MIN_KNOWN_SECONDS_BALANCED,
    ),
    "high": StationaryObjectPolicy(
        "high", 5.0, 0.08, 0.02, 0.05, 0.045, 0.45, 0.12, 0.004, 0.01,
        0.6, 0.8,
        scene_memory_min_known_seconds=SCENE_MEMORY_MIN_KNOWN_SECONDS_HIGH,
    ),
}


def stationary_object_policy(value: str | None) -> StationaryObjectPolicy:
    return _POLICIES.get(str(value or "balanced").strip().lower(), _POLICIES["balanced"])


# Scene context inferred without a still sighting in the event: a
# well-established subject that was not credibly moving, or jitter absorbed on
# its footprint. Stronger movement evidence, such as a confirmed whole-session
# track that travelled, overrides these; it does not override a sighting
# proven still.
ESTABLISHED_SCENE_CONTEXT_REASON = "established_scene_context_without_credible_movement"
SPARSE_JITTER_SCENE_CONTEXT_REASON = "sparse_jitter_on_known_scene_context"
UNPROVEN_STILLNESS_REASONS = frozenset({
    ESTABLISHED_SCENE_CONTEXT_REASON,
    SPARSE_JITTER_SCENE_CONTEXT_REASON,
})


# A still person is often the point of a camera: someone waiting at a door,
# or sitting in a room. ``stationary_person_suppression`` decides whether a
# person proven to be stationary scene context is still suppressed. The role
# is recorded either way; only its effect changes, and only for this label.
STATIONARY_EXEMPTABLE_LABELS = frozenset({"person"})
PERSON_SUPPRESSION_VALUES = frozenset({"suppress", "exempt"})
# Configuration default: a still person counts.
DEFAULT_PERSON_SUPPRESSION = "exempt"
# What a decision recorded before the setting existed did: it suppressed.
RECORDED_PERSON_SUPPRESSION = "suppress"


def stationary_suppression_exempt(label: object, person_suppression: object) -> bool:
    """Whether a stationary subject with this label is exempt from suppression."""
    return bool(
        person_suppression == "exempt"
        and str(label or "").strip().lower() in STATIONARY_EXEMPTABLE_LABELS
    )


def policy_person_suppression(policy: object) -> str:
    """The person setting a policy snapshot recorded.

    A snapshot taken before the setting existed keeps its recorded behaviour,
    which suppressed a still person like any other stationary subject.
    """
    value = policy.get("stationary_person_suppression") if isinstance(policy, dict) else None
    return value if value in PERSON_SUPPRESSION_VALUES else RECORDED_PERSON_SUPPRESSION
