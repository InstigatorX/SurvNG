"""Per-camera memory of subjects repeatedly seen at the same place.

Live admission and recorded analysis share one working set. A bounded
history of departures prevents late analysis from reintroducing a departed
subject. The durable backend commits changes to both sets together.
"""

from __future__ import annotations

import math
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable, Iterator, Mapping, Protocol, Sequence

from .object_motion import SAME_SUBJECT_MIN_IOU
from .stationary_policy import SCENE_MEMORY_MIN_KNOWN_SECONDS_HIGH


# Detectors routinely flip one vehicle between these classes from one incident
# to the next. They match one another so that a parked vehicle is learned once;
# every other label must match exactly. The stored label keeps the first class
# seen.
INTERCHANGEABLE_SUBJECT_LABELS = frozenset({"car", "truck", "bus"})
# Each new sighting moves a subject's reference box a fifth of the way toward
# its own box. A single detection's box error of 10-15% then shifts the
# reference by only 2-3%, so sightings that err in opposite directions still
# match it, while a subject that has genuinely settled into a slightly
# different box is followed within a handful of sightings.
REFERENCE_BOX_WEIGHT = 0.2

Box = tuple[float, float, float, float]
MAX_CONTEXT_ENTRIES = 128
CONTEXT_TTL_SECONDS = 2 * 60 * 60
# Another detection in the same frame: its label and normalized box.
Occluder = tuple[str, Box]

# A remembered subject partly hidden, such as a parked car with people
# walking in front of it, is detected with a smaller box that falls below the
# memory match. Such a sighting is recognised as that subject only when the
# subject's hiding is explained, never by overlap alone:
#
# Only rigid subjects. The test below assumes that the visible part of a
# remembered box is itself a box sharing its unhidden edges. A vehicle keeps
# its shape; a person's box changes with posture, so a smaller person box
# inside a remembered one is as likely another person or a change of pose.
OCCLUSION_SUBJECT_LABELS = INTERCHANGEABLE_SUBJECT_LABELS
# At least half of the remembered box must still be in view. For a box held
# inside the reference, IoU is exactly the visible fraction of its area, and
# 0.5 is the usual test that two boxes are one object.
OCCLUSION_MIN_VISIBLE_IOU = SAME_SUBJECT_MIN_IOU
# The observed box must lie within the reference and share three of its
# edges within the footprint bound of round 3 for the reference box (see
# occlusion_edge_tolerance); exactly one side is drawn in by more than that.
# One hidden side is how a vehicle is cut by someone or something in front of
# it; a box drawn in on two opposite sides is a smaller object in the middle,
# and on two adjacent sides it could be either.
#
# The hiding must also be shown by another detection in the same frame that
# explains it. It must reach the cut, the edge where the visible part starts,
# and cover at least half of the reference's extent across that edge: a
# detector keeps a side that is mostly in view. And the detections that do so
# must together cover at least half of the hidden strip between that edge and
# the reference's own; the rest is a visible fragment the detector dropped
# beside the occluder. A narrower vehicle standing in a wide bay leaves a
# wide empty strip, which a person beside it rarely covers.
OCCLUDER_MIN_CROSS_FRACTION = 0.5
OCCLUDER_MIN_STRIP_FRACTION = 0.5
# The remembered vehicle must itself have been seen whole and still at most
# this long before the event. An occluded sighting never creates a subject,
# so a vehicle that replaced the remembered one unseen and was only ever
# seen beside someone would otherwise inherit its sightings and known time,
# and each claim would keep it from expiring. Within this window a vehicle
# would have had to leave unseen, be replaced and settle; it is the shortest
# minimum known time, so the window is never longer than the time any
# tolerance gives a new vehicle before ignoring it. A claim refresh is not
# a whole sighting, so claims cannot extend it.
OCCLUSION_MAX_WHOLE_SIGHTING_AGE_SECONDS = SCENE_MEMORY_MIN_KNOWN_SECONDS_HIGH


def same_subject_label(stored: str, observed: str) -> bool:
    """Whether two detector labels may describe one remembered subject."""
    return stored == observed or (
        stored in INTERCHANGEABLE_SUBJECT_LABELS
        and observed in INTERCHANGEABLE_SUBJECT_LABELS
    )


def blend_reference_box(
    reference: tuple[float, float, float, float],
    box: tuple[float, float, float, float],
) -> tuple[float, float, float, float]:
    x1, y1, x2, y2 = (
        old * (1.0 - REFERENCE_BOX_WEIGHT) + new * REFERENCE_BOX_WEIGHT
        for old, new in zip(reference, box)
    )
    return x1, y1, x2, y2


def normalized_box(
    observation: Mapping[str, Any],
) -> tuple[float, float, float, float] | None:
    """Normalize a detection box by the frame size stored on the observation."""
    box = observation.get("box")
    try:
        width = float(observation.get("detection_frame_width") or 0.0)
        height = float(observation.get("detection_frame_height") or 0.0)
        if not isinstance(box, Mapping) or width <= 0 or height <= 0:
            return None
        normalized = (
            float(box["x1"]) / width,
            float(box["y1"]) / height,
            float(box["x2"]) / width,
            float(box["y2"]) / height,
        )
    except (KeyError, TypeError, ValueError):
        return None
    if normalized[2] <= normalized[0] or normalized[3] <= normalized[1]:
        return None
    if not all(math.isfinite(value) for value in normalized):
        return None
    return normalized


def sighting_epoch(subject: SceneContextSubject, event_key: str) -> float:
    """When a sighting was recorded, for counting it toward an event.

    A sighting whose time is unknown (see recover_sighting_epochs) dates from
    the subject's last sighting, which every in-order event follows; it never
    counts toward an event before that.
    """
    return subject.sighting_epochs.get(event_key, subject.last_seen_epoch)


def event_key_epoch(event_key: str) -> float | None:
    """The time an event key names, or None when the key is not a timestamp.

    Every production caller keys a sighting by the ISO-8601 time of its event.
    A naive time is UTC, as the live decision handler normalizes it.
    """
    try:
        when = datetime.fromisoformat(
            event_key[:-1] + "+00:00" if event_key.endswith("Z") else event_key
        )
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        epoch = when.timestamp()
    except (TypeError, ValueError, OverflowError, OSError):
        return None
    return epoch if math.isfinite(epoch) else None


def recover_sighting_epochs(
    event_keys: Iterable[str],
    sighting_epochs: Mapping[str, float],
    *,
    first_seen_epoch: float,
    last_seen_epoch: float,
) -> dict[str, float]:
    """Recorded sighting times, with a missing one recovered from its event key.

    A ledger row written before sightings carried times has none. Its event
    key still names the time of its event, held within the subject's own
    lifetime: never after its last sighting, and never before its first,
    since an event cannot count a subject not yet known to it in any case. A
    key that is not a timestamp stays without a time. Recovered times are
    held in the working set and written with the subject's next change.

    Two approximations remain. A key names its event's start, which may
    precede the sighting itself by some seconds. And a
    row whose last sighting time an older merge moved backwards dates a later
    key at that time, so an event between the two counts it, as it did when
    it dated every untimed sighting there.
    """
    epochs = dict(sighting_epochs)
    for key in event_keys:
        if key in epochs:
            continue
        when = event_key_epoch(key)
        if when is not None:
            epochs[key] = min(max(when, first_seen_epoch), last_seen_epoch)
    return epochs


def prior_sightings(
    subject: SceneContextSubject,
    event_key: str,
    observed_at_epoch: float,
) -> int:
    """Sightings from other events at or before this one. The current event is not a prior."""
    return sum(
        1
        for key in subject.stable_event_keys
        if key != event_key and sighting_epoch(subject, key) <= observed_at_epoch
    )


def subject_visible(
    subject: SceneContextSubject,
    event_key: str,
    observed_at_epoch: float,
) -> bool:
    """A subject applies to an event it was already known before.

    Recorded analysis of an event often finishes after a later live event
    has refreshed the subject, so what counts is when the subject was first
    seen, not when it was last seen. A subject first seen after the event,
    such as a car that arrived in it and then parked, does not apply to it.
    Later frames of an event the subject already records still apply.

    An out-of-order event counts only the subject's sightings at or before
    it (see prior_sightings). A later sighting is not evidence that the
    subject was already there: a car that left unseen and another that parked in the same
    bay are one subject to the memory. The count can still exceed what
    in-order analysis would have given when a later event merged two
    overlapping subjects, but every sighting it counts came before the event.
    The event's own TTL cutoff is older
    than the newest event's, so it never prunes a subject that the newest
    sighting keeps alive.
    """
    if subject.first_seen_epoch <= observed_at_epoch:
        return True
    return bool(event_key) and event_key in subject.stable_event_keys


def known_since(subject: SceneContextSubject, observed_at_epoch: float) -> float | None:
    """When the subject became known to an event at this time, or None.

    That is its earliest sighting at or before the event, which is its first
    sighting: every sighting is dated at or after ``first_seen_epoch`` (a
    recovered legacy time is held within the subject's lifetime). The first
    sighting is kept even when the sixteen-sighting cap has trimmed it, since
    a trimmed sighting is always the oldest; dating the subject from its
    oldest kept sighting instead would make a car parked through a burst of
    events look newly arrived again. A merge keeps the earliest first
    sighting across the merged subjects, and a revoked sighting moves it to
    the first one that remains (see revoke_sighting).

    An event before the first sighting does not know the subject yet, even
    when it records one of its sightings (a later frame analysed first); a
    later sighting never dates the subject for an earlier event.
    """
    if subject.first_seen_epoch <= observed_at_epoch:
        return subject.first_seen_epoch
    return None


def known_seconds(subject: SceneContextSubject, observed_at_epoch: float) -> float | None:
    """How long the subject had been known at the event's own time, or None."""
    since = known_since(subject, observed_at_epoch)
    return None if since is None else observed_at_epoch - since


def known_long_enough(seconds: float | None, minimum: float) -> bool:
    """Whether a subject known for ``seconds`` meets the minimum known time."""
    return seconds is not None and seconds >= minimum


def revoke_sighting(subject: SceneContextSubject, event_key: str) -> bool:
    """Remove one event's sighting; True when the subject recorded it.

    The subject is then dated from its first remaining sighting, so an event
    between the revoked sighting and that one is no longer judged against it.
    """
    if event_key not in subject.stable_event_keys:
        return False
    subject.stable_event_keys.remove(event_key)
    subject.sighting_epochs.pop(event_key, None)
    if subject.stable_event_keys:
        subject.first_seen_epoch = max(
            subject.first_seen_epoch,
            min(sighting_epoch(subject, key) for key in subject.stable_event_keys),
        )
    return True


def merge_subjects(
    subjects: list[SceneContextSubject],
    *,
    event_key: str,
    box: tuple[float, float, float, float],
    observed_at_epoch: float,
    max_sightings: int,
) -> tuple[SceneContextSubject, list[SceneContextSubject], bool]:
    """Collapse overlapping rows for one car into the earliest subject.

    Returns the survivor, the merged-away subjects, and whether this event
    was added as a new sighting.

    The survivor keeps a stable reference box. Only a new sighting, an event
    not already recorded, blends its box in; later frames of a recorded event
    leave it unchanged, so the reference changes only with the sighting set.
    The last sighting time follows the same rule and never moves backwards:
    an older event remembered late keeps the newest time, which drives the
    TTL and eviction, and a durable subject reloads exactly as it is held.
    A full set takes a new sighting only from an event strictly newer than
    its oldest kept sighting, so an event of the same time cannot swap with
    it on every frame. An event whose sighting was trimmed is not taken
    back: a later frame of it would otherwise be dated as the newest sighting
    and trim another in turn.
    """
    survivor = min(subjects, key=lambda subject: (subject.first_seen_epoch, subject.row_id or 0))
    keys: list[str] = []
    epochs: dict[str, float] = {}
    for subject in sorted(subjects, key=lambda subject: subject.first_seen_epoch):
        for key in subject.stable_event_keys:
            if key not in keys:
                keys.append(key)
            if key in subject.sighting_epochs:
                when = subject.sighting_epochs[key]
                epochs[key] = min(epochs.get(key, when), when)
    last_seen = max(subject.last_seen_epoch for subject in subjects)
    evicted = list(dict.fromkeys(
        key for subject in subjects for key in subject.evicted_event_keys
        if key not in keys
    ))

    def dated(key: str) -> float:
        # A sighting whose time is unknown is the oldest, so trimmed first.
        return epochs.get(key, -math.inf)

    def latest(candidates: list[str]) -> list[str]:
        # Keep the latest sightings by time; a late, older event goes first.
        if len(candidates) <= max_sightings:
            return candidates
        kept = set(sorted(candidates, key=dated)[-max_sightings:])
        evicted.extend(key for key in candidates if key not in kept)
        return [key for key in candidates if key in kept]

    keys = latest(keys)
    added = False
    if (
        event_key
        and event_key not in keys
        and event_key not in evicted
        and (
            len(keys) < max_sightings
            or observed_at_epoch > min(dated(key) for key in keys)
        )
    ):
        added = True
        keys.append(event_key)
        epochs[event_key] = observed_at_epoch
        survivor.box = blend_reference_box(survivor.box, box)
        last_seen = max(last_seen, observed_at_epoch)
        keys = latest(keys)
    survivor.evicted_event_keys = evicted[-max_sightings:]
    survivor.stable_event_keys = keys
    survivor.sighting_epochs = {key: epochs[key] for key in keys if key in epochs}
    survivor.first_seen_epoch = min(subject.first_seen_epoch for subject in subjects)
    if added:
        survivor.first_seen_epoch = min(survivor.first_seen_epoch, observed_at_epoch)
    survivor.last_seen_epoch = last_seen
    moved = [subject.last_moved_epoch for subject in subjects if subject.last_moved_epoch is not None]
    if moved:
        survivor.last_moved_epoch = max(moved)
    return survivor, [subject for subject in subjects if subject is not survivor], added


class SceneContextSnapshot:
    """Read-only subjects already loaded by the caller's open transaction.

    Establishment runs while that transaction holds the event-store lock, so
    this match does not touch the store or prune rows.
    """

    def __init__(self, subjects: list[SceneContextSubject]) -> None:
        self._subjects = list(subjects)

    def match(
        self,
        *,
        camera_id: str,
        label: str,
        box: tuple[float, float, float, float],
        event_key: str,
        observed_at_epoch: float,
        min_iou: float,
        ttl_seconds: float,
    ) -> tuple[bool, int, float | None]:
        return match_result(self.lookup(
            camera_id=camera_id, label=label, box=box, event_key=event_key,
            observed_at_epoch=observed_at_epoch, min_iou=min_iou, ttl_seconds=ttl_seconds,
        ))

    def lookup(
        self,
        *,
        camera_id: str,
        label: str,
        box: tuple[float, float, float, float],
        event_key: str,
        observed_at_epoch: float,
        min_iou: float,
        ttl_seconds: float,
        occluders: Sequence[Occluder] = (),
    ) -> KnownSubject | None:
        del camera_id
        cutoff = observed_at_epoch - ttl_seconds
        return best_known_subject(
            (subject for subject in self._subjects if subject.last_seen_epoch >= cutoff),
            label=label, box=box, event_key=event_key,
            observed_at_epoch=observed_at_epoch, min_iou=min_iou, occluders=occluders,
        )

    def known_subjects(
        self,
        *,
        camera_id: str,
        label: str,
        box: tuple[float, float, float, float],
        event_key: str,
        observed_at_epoch: float,
        min_iou: float,
        ttl_seconds: float,
    ) -> list[KnownSubject]:
        del camera_id
        cutoff = observed_at_epoch - ttl_seconds
        return known_subjects(
            (subject for subject in self._subjects if subject.last_seen_epoch >= cutoff),
            label=label, box=box, event_key=event_key,
            observed_at_epoch=observed_at_epoch, min_iou=min_iou,
        )


def box_iou(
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


def occlusion_edge_tolerance(reference: Box) -> float:
    """How far an unhidden edge may sit from the reference edge.

    The footprint centre bound of round 3 for the reference box: the jitter
    allowance and at most 6% of its diagonal (_footprint_offset_bound). One
    edge erring by that bound alone is the error the footprint's size test
    already accepts. It is measured on the reference, since the observed
    box is smaller when part of it is hidden.
    """
    from .object_activity import _footprint_offset_bound, known_subject_jitter_allowance
    from .object_motion import _movement_threshold

    return _footprint_offset_bound(
        reference, known_subject_jitter_allowance(_movement_threshold(reference)),
    )


def hidden_side(reference: Box, box: Box) -> int | None:
    """The one side of ``reference`` that ``box`` could be hiding, or None.

    Sides are numbered as box coordinates: 0 left, 1 top, 2 right, 3 bottom.
    """
    tolerance = occlusion_edge_tolerance(reference)
    if (
        box[0] < reference[0] - tolerance
        or box[1] < reference[1] - tolerance
        or box[2] > reference[2] + tolerance
        or box[3] > reference[3] + tolerance
    ):
        return None
    inward = (
        box[0] - reference[0],
        box[1] - reference[1],
        reference[2] - box[2],
        reference[3] - box[3],
    )
    hidden = [side for side, depth in enumerate(inward) if depth > tolerance]
    if len(hidden) != 1 or box_iou(reference, box) < OCCLUSION_MIN_VISIBLE_IOU:
        return None
    return hidden[0]


def _within(reference: Box, box: Box, tolerance: float) -> bool:
    return (
        box[0] >= reference[0] - tolerance
        and box[1] >= reference[1] - tolerance
        and box[2] <= reference[2] + tolerance
        and box[3] <= reference[3] + tolerance
    )


def occlusion_explained(
    reference: Box,
    label: str,
    box: Box,
    occluders: Sequence[Occluder],
) -> bool:
    """Whether ``box`` is ``reference`` with one side hidden by ``occluders``.

    An occluder of the subject's own kind lying within the reference is
    another view of that place, not something in front of it, so it never
    explains the hiding.
    """
    side = hidden_side(reference, box)
    if side is None:
        return False
    tolerance = occlusion_edge_tolerance(reference)
    axis = side % 2
    cut = box[side]
    strip = (reference[side], cut) if side < 2 else (cut, reference[side])
    across = (reference[1 - axis], reference[3 - axis])
    covered: list[tuple[float, float]] = []
    reaches_cut = False
    for occluder_label, occluder in occluders:
        if same_subject_label(label, occluder_label) and _within(reference, occluder, tolerance):
            continue
        crossing = (
            min(occluder[3 - axis], across[1]) - max(occluder[1 - axis], across[0])
        ) / (across[1] - across[0])
        if crossing < OCCLUDER_MIN_CROSS_FRACTION:
            continue
        low, high = occluder[axis], occluder[axis + 2]
        if high <= strip[0] or low >= strip[1]:
            continue
        covered.append((max(low, strip[0]), min(high, strip[1])))
        reaches_cut = reaches_cut or (low <= cut + tolerance and high >= cut - tolerance)
    if not reaches_cut:
        return False
    length = 0.0
    end = -math.inf
    for low, high in sorted(covered):
        if high > end:
            length += high - max(low, end)
            end = high
    return length >= OCCLUDER_MIN_STRIP_FRACTION * (strip[1] - strip[0])


def _same_stay(
    subject: SceneContextSubject, label: str, box: Box, min_iou: float, epoch: float, ttl_seconds: float,
) -> bool:
    """Match a still sighting after pruning old subjects and checking departures.

    Scoring can only see earlier evidence. Learning must also join a later
    sighting received first, provided it is within the same TTL window.
    Otherwise two valid sightings leave two subjects with one prior each.
    """
    return (
        same_subject_label(subject.label, label)
        and subject.first_seen_epoch <= epoch + ttl_seconds
        and box_iou(subject.box, box) >= min_iou
    )


def _leaves_location(
    subject_label: str, reference: Box, label: str, box: Box, min_iou: float,
) -> bool:
    """Whether movement leaves a remembered location, in either arrival order.

    Forgetting is symmetric with claiming: a vehicle box that could be
    claimed as the subject partly hidden, when still, forgets it when it
    moves out of or into that place, as a box matching the memory does. A
    vehicle arriving into part of a remembered footprint after the
    remembered one left unseen thus removes it instead of inheriting it.
    This only ever forgets, so it fails open.
    """
    return same_subject_label(subject_label, label) and (
        box_iou(reference, box) >= min_iou
        or (label in OCCLUSION_SUBJECT_LABELS and hidden_side(reference, box) is not None)
    )


@dataclass
class _Departures:
    """Latest movement by camera-local footprint. Replace the map on change
    so the durable writer can compare one look with its initial state.
    """

    epochs: dict[tuple[str, Box], float] = field(default_factory=dict)

    def record(self, label: str, box: Box, epoch: float) -> None:
        key = (label, box)
        if key in self.epochs and self.epochs[key] >= epoch:
            return
        cutoff = max(epoch, max(self.epochs.values(), default=epoch)) - CONTEXT_TTL_SECONDS
        if epoch < cutoff:
            return
        self.expire(cutoff)
        self.epochs = {**self.epochs, key: epoch}
        if len(self.epochs) > MAX_CONTEXT_ENTRIES:
            # Replay or a restart can present equal-time detections in a different order.
            oldest = min(self.epochs, key=lambda item: (self.epochs[item], item))
            del self.epochs[oldest]

    def precedes_departure(self, label: str, box: Box, epoch: float, min_iou: float) -> bool:
        # When full, we may have evicted a departure at the oldest retained
        # time or earlier. A still that old cannot safely teach suppression.
        if len(self.epochs) >= MAX_CONTEXT_ENTRIES and epoch <= min(self.epochs.values()):
            return True
        return any(
            moved >= epoch and _leaves_location(label, box, moved_label, moved_box, min_iou)
            for (moved_label, moved_box), moved in self.epochs.items()
        )

    def expire(self, cutoff: float) -> None:
        if any(moved < cutoff for moved in self.epochs.values()):
            self.epochs = {key: moved for key, moved in self.epochs.items() if moved >= cutoff}


def _forget_sightings(
    subject: SceneContextSubject, label: str, box: Box, min_iou: float, event_key: str,
    invalidate_location: bool, observed_at_epoch: float | None,
) -> bool:
    """Apply a correction or a departure. Preserve evidence from after a late departure."""
    if not invalidate_location:
        return bool(
            same_subject_label(subject.label, label) and box_iou(subject.box, box) >= min_iou
            and revoke_sighting(subject, event_key)
        )
    if observed_at_epoch is not None and observed_at_epoch < subject.first_seen_epoch:
        return False
    if not _leaves_location(subject.label, subject.box, label, box, min_iou):
        return False
    # A legacy sighting with no recoverable time cannot prove continued
    # presence after the movement. A refresh alone is not a stable sighting.
    later = {
        key: when for key, when in subject.sighting_epochs.items()
        if observed_at_epoch is not None and when > observed_at_epoch
    }
    subject.stable_event_keys = [key for key in subject.stable_event_keys if key in later]
    subject.sighting_epochs = later
    if subject.stable_event_keys:
        subject.first_seen_epoch = min(later.values())
        subject.last_moved_epoch = observed_at_epoch
    return True


def _seen_until(subject: SceneContextSubject, observed_at_epoch: float) -> float:
    """The subject's latest still sighting at or before the event.

    Only sightings with a recorded time count: an untimed legacy sighting is
    dated from the last sighting time, which a claim refresh moves.
    """
    return max(
        [subject.first_seen_epoch]
        + [
            when
            for key in subject.stable_event_keys
            if (when := subject.sighting_epochs.get(key)) is not None
            and when <= observed_at_epoch
        ]
    )


def occluded_subjects(
    subjects: Iterable[SceneContextSubject],
    *,
    label: str,
    box: Box,
    occluders: Sequence[Occluder],
    event_key: str,
    observed_at_epoch: float,
    min_iou: float,
) -> list[SceneContextSubject]:
    """Visible subjects that ``box`` is, partly hidden by ``occluders``.

    A subject seen whole in the same frame (another detection of its kind
    matches it) is not hidden, so the box is something else. A subject not
    seen whole and still within OCCLUSION_MAX_WHOLE_SIGHTING_AGE_SECONDS
    before the event may have left. And a subject is not claimed when the
    box also matches another subject, learned in an earlier event, first
    seen after the claimed one's latest still sighting: the remembered
    vehicle may have left unseen and a smaller one parked in its place, which
    is that other subject. A duplicate made from partial boxes while the
    whole vehicle went on being seen, or only in this event (a frame where
    the occluder was not detected), does not prevent the claim.
    """
    if label not in OCCLUSION_SUBJECT_LABELS or not occluders:
        return []
    visible = [
        subject
        for subject in subjects
        if same_subject_label(subject.label, label)
        and subject_visible(subject, event_key, observed_at_epoch)
    ]
    plain = [subject for subject in visible if box_iou(subject.box, box) >= min_iou]
    claimed = []
    for subject in visible:
        if any(
            same_subject_label(subject.label, other_label)
            and box_iou(subject.box, other) >= min_iou
            for other_label, other in occluders
        ):
            continue
        if not occlusion_explained(subject.box, label, box, occluders):
            continue
        seen_until = _seen_until(subject, observed_at_epoch)
        if observed_at_epoch - seen_until > OCCLUSION_MAX_WHOLE_SIGHTING_AGE_SECONDS:
            continue
        if any(
            other is not subject
            and other.first_seen_epoch > seen_until
            and any(key != event_key for key in other.stable_event_keys)
            for other in plain
        ):
            continue
        claimed.append(subject)
    return claimed


def _best_occluded(
    subjects: Iterable[SceneContextSubject],
    *,
    label: str,
    box: Box,
    occluders: Sequence[Occluder],
    event_key: str,
    observed_at_epoch: float,
    min_iou: float,
) -> SceneContextSubject | None:
    claimed = occluded_subjects(
        subjects, label=label, box=box, occluders=occluders, event_key=event_key,
        observed_at_epoch=observed_at_epoch, min_iou=min_iou,
    )
    if not claimed:
        return None
    return max(
        claimed,
        key=lambda subject: (
            prior_sightings(subject, event_key, observed_at_epoch),
            box_iou(subject.box, box),
        ),
    )


def occluded_duplicates(
    subjects: Iterable[SceneContextSubject],
    claimed: SceneContextSubject,
    *,
    label: str,
    box: Box,
    event_key: str,
    observed_at_epoch: float,
    min_iou: float,
) -> list[SceneContextSubject]:
    """Subjects learned from partial boxes of the claimed one, to collapse.

    Each matches the occluded box itself and its reference box is the claimed
    reference with one side hidden. Collapsing deletes them; their partial
    sightings are not added to the claimed subject.
    """
    return [
        subject
        for subject in subjects
        if subject is not claimed
        and same_subject_label(subject.label, label)
        and subject_visible(subject, event_key, observed_at_epoch)
        and box_iou(subject.box, box) >= min_iou
        and hidden_side(claimed.box, subject.box) is not None
    ]


@dataclass(frozen=True, slots=True)
class KnownSubject:
    """A remembered subject as one event sees it: its reference box and priors.

    ``known_seconds`` is how long it had been known at the event's own time
    (see known_since); None when the event precedes its first sighting.
    """

    box: tuple[float, float, float, float]
    prior_sightings: int
    age_seconds: float
    known_seconds: float | None = None
    # Matched as the subject partly hidden (see occluded_subjects).
    occluded: bool = False


def known_subjects(
    subjects: Iterable[SceneContextSubject],
    *,
    label: str,
    box: tuple[float, float, float, float],
    event_key: str,
    observed_at_epoch: float,
    min_iou: float,
) -> list[KnownSubject]:
    """Every visible subject overlapping ``box`` at ``min_iou``, with its priors."""
    return [
        KnownSubject(
            box=subject.box,
            prior_sightings=prior_sightings(subject, event_key, observed_at_epoch),
            age_seconds=max(0.0, observed_at_epoch - subject.last_seen_epoch),
            known_seconds=known_seconds(subject, observed_at_epoch),
        )
        for subject in subjects
        if same_subject_label(subject.label, label)
        and subject_visible(subject, event_key, observed_at_epoch)
        and box_iou(subject.box, box) >= min_iou
    ]


def best_known_subject(
    subjects: Iterable[SceneContextSubject],
    *,
    label: str,
    box: tuple[float, float, float, float],
    event_key: str,
    observed_at_epoch: float,
    min_iou: float,
    occluders: Sequence[Occluder] = (),
) -> KnownSubject | None:
    """The subject the memory match chooses: the most prior sightings, then the best overlap.

    A subject the box is, partly hidden by detections in the same frame,
    takes precedence: the sighting is attributed to it, and to nothing it
    overlaps by chance.
    """
    subjects = list(subjects)
    occluded = _best_occluded(
        subjects, label=label, box=box, occluders=occluders, event_key=event_key,
        observed_at_epoch=observed_at_epoch, min_iou=min_iou,
    )
    if occluded is not None:
        return KnownSubject(
            box=occluded.box,
            prior_sightings=prior_sightings(occluded, event_key, observed_at_epoch),
            age_seconds=max(0.0, observed_at_epoch - occluded.last_seen_epoch),
            known_seconds=known_seconds(occluded, observed_at_epoch),
            occluded=True,
        )
    candidates = known_subjects(
        subjects, label=label, box=box, event_key=event_key,
        observed_at_epoch=observed_at_epoch, min_iou=min_iou,
    )
    if not candidates:
        return None
    return max(
        candidates,
        key=lambda subject: (subject.prior_sightings, box_iou(subject.box, box)),
    )


def match_result(found: KnownSubject | None) -> tuple[bool, int, float | None]:
    """The match, its prior sightings, and its age since last seen."""
    if found is None:
        return False, 0, None
    return True, found.prior_sightings, found.age_seconds


@dataclass(slots=True)
class SceneContextSubject:
    label: str
    box: tuple[float, float, float, float]
    last_seen_epoch: float
    first_seen_epoch: float
    stable_event_keys: list[str] = field(default_factory=list)
    row_id: int | None = None
    last_moved_epoch: float | None = None
    sighting_epochs: dict[str, float] = field(default_factory=dict)
    # Events whose sighting a full set trimmed, newest last and bounded by the
    # sighting cap. Held in the working set only: after a restart an evicted
    # event can be taken back once, then it is recorded again.
    evicted_event_keys: list[str] = field(default_factory=list)
    # Events that have already refreshed this subject, newest last. Held in
    # the working set only, so a refresh is written at most once per event
    # (once more after a restart).
    refreshed_event_keys: list[str] = field(default_factory=list)


# Bounds the events remembered as having refreshed a subject. Recorded
# analysis can interleave a few events; sixteen, the sighting cap, is ample.
REFRESHED_EVENT_KEYS_MAX = 16


def refresh_subject(subject: SceneContextSubject, event_key: str, observed_at_epoch: float) -> bool:
    """Keep a known subject alive from a sighting that is not a still one.

    Only the last sighting time moves, never backwards, and only on the first
    frame of an event that is not already one of the subject's sightings. The
    reference box, the sightings and their times are unchanged, so such a
    sighting can keep a subject from expiring but never moves or extends it.
    True when the subject changed.
    """
    if (
        not event_key
        or event_key in subject.refreshed_event_keys
        or event_key in subject.stable_event_keys
    ):
        return False
    subject.refreshed_event_keys = [
        *subject.refreshed_event_keys, event_key,
    ][-REFRESHED_EVENT_KEYS_MAX:]
    if observed_at_epoch <= subject.last_seen_epoch:
        return False
    subject.last_seen_epoch = observed_at_epoch
    return True


def attach_occluded_sighting(
    subjects: list[SceneContextSubject],
    *,
    label: str,
    box: Box,
    occluders: Sequence[Occluder],
    event_key: str,
    observed_at_epoch: float,
    min_iou: float,
    refreshed: Any = None,
) -> tuple[SceneContextSubject | None, list[SceneContextSubject]]:
    """Attach a partly hidden sighting to the subject it is.

    The sighting never reshapes the memory: it adds no sighting, blends no
    box and creates no subject. It only keeps the claimed subject alive, at
    most once per event (refresh_subject), and returns the subjects learned
    earlier from partial boxes of it, for the caller to delete, so that
    duplicates of one vehicle collapse instead of multiplying. ``refreshed``
    is called with the claimed subject when its refresh changed it.
    """
    claimed = _best_occluded(
        subjects, label=label, box=box, occluders=occluders, event_key=event_key,
        observed_at_epoch=observed_at_epoch, min_iou=min_iou,
    )
    if claimed is None:
        return None, []
    duplicates = occluded_duplicates(
        subjects, claimed, label=label, box=box, event_key=event_key,
        observed_at_epoch=observed_at_epoch, min_iou=min_iou,
    )
    if refresh_subject(claimed, event_key, observed_at_epoch) and refreshed is not None:
        refreshed(claimed)
    return claimed, duplicates


class SceneContextMemory(Protocol):
    writes: int

    def hold(self) -> Iterator[None]: ...

    def match(
        self,
        *,
        camera_id: str,
        label: str,
        box: tuple[float, float, float, float],
        event_key: str,
        observed_at_epoch: float,
        min_iou: float,
        ttl_seconds: float,
    ) -> tuple[bool, int, float | None]: ...

    def lookup(
        self,
        *,
        camera_id: str,
        label: str,
        box: tuple[float, float, float, float],
        event_key: str,
        observed_at_epoch: float,
        min_iou: float,
        ttl_seconds: float,
        occluders: Sequence[Occluder] = (),
        prune: bool = False,
    ) -> KnownSubject | None: ...

    def known_subjects(
        self,
        *,
        camera_id: str,
        label: str,
        box: tuple[float, float, float, float],
        event_key: str,
        observed_at_epoch: float,
        min_iou: float,
        ttl_seconds: float,
    ) -> list[KnownSubject]: ...

    def remember(
        self,
        *,
        camera_id: str,
        label: str,
        box: tuple[float, float, float, float],
        event_key: str,
        observed_at_epoch: float,
        min_iou: float,
        ttl_seconds: float,
        max_entries: int,
        max_sightings: int,
    ) -> None: ...

    def refresh(
        self,
        *,
        camera_id: str,
        label: str,
        reference_box: tuple[float, float, float, float],
        event_key: str,
        observed_at_epoch: float,
        ttl_seconds: float,
    ) -> None: ...

    def attach_occluded(
        self,
        *,
        camera_id: str,
        label: str,
        box: tuple[float, float, float, float],
        occluders: Sequence[Occluder],
        event_key: str,
        observed_at_epoch: float,
        min_iou: float,
        ttl_seconds: float,
    ) -> None: ...

    def forget(
        self,
        *,
        camera_id: str,
        label: str,
        box: tuple[float, float, float, float],
        event_key: str,
        invalidate_location: bool,
        min_iou: float,
        observed_at_epoch: float | None = None,
    ) -> None: ...

    def clear(self, camera_id: str = "") -> None: ...

    def count(self, camera_id: str = "") -> int: ...


class InMemorySceneContextMemory:
    """Process-local subjects. ``camera_id`` keeps cameras from sharing a box."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._subjects: list[tuple[str, SceneContextSubject]] = []
        self._departures: dict[str, _Departures] = {}
        self.writes = 0

    @contextmanager
    def hold(self) -> Iterator[None]:
        with self._lock:
            yield

    def match(
        self,
        *,
        camera_id: str,
        label: str,
        box: tuple[float, float, float, float],
        event_key: str,
        observed_at_epoch: float,
        min_iou: float,
        ttl_seconds: float,
    ) -> tuple[bool, int, float | None]:
        return match_result(self.lookup(
            camera_id=camera_id, label=label, box=box, event_key=event_key,
            observed_at_epoch=observed_at_epoch, min_iou=min_iou, ttl_seconds=ttl_seconds,
        ))

    def lookup(
        self,
        *,
        camera_id: str,
        label: str,
        box: tuple[float, float, float, float],
        event_key: str,
        observed_at_epoch: float,
        min_iou: float,
        ttl_seconds: float,
        occluders: Sequence[Occluder] = (),
        prune: bool = False,
    ) -> KnownSubject | None:
        with self._lock:
            # Speculative lookups filter expired subjects but never evict them.
            if prune:
                self._prune(camera_id, observed_at_epoch, ttl_seconds)
            cutoff = observed_at_epoch - ttl_seconds
            return best_known_subject(
                (s for stored, s in self._subjects if stored == camera_id and s.last_seen_epoch >= cutoff),
                label=label, box=box, event_key=event_key,
                observed_at_epoch=observed_at_epoch, min_iou=min_iou, occluders=occluders,
            )

    def known_subjects(
        self,
        *,
        camera_id: str,
        label: str,
        box: tuple[float, float, float, float],
        event_key: str,
        observed_at_epoch: float,
        min_iou: float,
        ttl_seconds: float,
    ) -> list[KnownSubject]:
        with self._lock:
            cutoff = observed_at_epoch - ttl_seconds
            return known_subjects(
                (s for stored, s in self._subjects if stored == camera_id and s.last_seen_epoch >= cutoff),
                label=label, box=box, event_key=event_key,
                observed_at_epoch=observed_at_epoch, min_iou=min_iou,
            )

    def remember(
        self,
        *,
        camera_id: str,
        label: str,
        box: tuple[float, float, float, float],
        event_key: str,
        observed_at_epoch: float,
        min_iou: float,
        ttl_seconds: float,
        max_entries: int,
        max_sightings: int,
    ) -> None:
        with self._lock:
            self._prune(camera_id, observed_at_epoch, ttl_seconds)
            history = self._departures.get(camera_id)
            if history and history.precedes_departure(label, box, observed_at_epoch, min_iou):
                return
            overlapping = [
                subject
                for stored_camera, subject in self._subjects
                if stored_camera == camera_id
                and _same_stay(subject, label, box, min_iou, observed_at_epoch, ttl_seconds)
            ]
            if overlapping:
                _survivor, extras, _added = merge_subjects(
                    overlapping,
                    event_key=event_key,
                    box=box,
                    observed_at_epoch=observed_at_epoch,
                    max_sightings=max_sightings,
                )
                drop = {id(subject) for subject in extras}
                self._subjects = [
                    item for item in self._subjects if id(item[1]) not in drop
                ]
            else:
                self._subjects.append((
                    camera_id,
                    SceneContextSubject(
                        label, box, observed_at_epoch, observed_at_epoch, [event_key],
                        sighting_epochs={event_key: observed_at_epoch},
                    ),
                ))
            camera_subjects = [
                (index, subject)
                for index, (stored_camera, subject) in enumerate(self._subjects)
                if stored_camera == camera_id
            ]
            if len(camera_subjects) > max_entries:
                camera_subjects.sort(key=lambda item: item[1].last_seen_epoch)
                drop = {index for index, _ in camera_subjects[:-max_entries]}
                self._subjects = [
                    item for index, item in enumerate(self._subjects) if index not in drop
                ]

    def refresh(
        self,
        *,
        camera_id: str,
        label: str,
        reference_box: tuple[float, float, float, float],
        event_key: str,
        observed_at_epoch: float,
        ttl_seconds: float,
    ) -> None:
        with self._lock:
            self._prune(camera_id, observed_at_epoch, ttl_seconds)
            for stored_camera, subject in self._subjects:
                if (
                    stored_camera == camera_id
                    and subject.box == reference_box
                    and same_subject_label(subject.label, label)
                    and subject_visible(subject, event_key, observed_at_epoch)
                ):
                    refresh_subject(subject, event_key, observed_at_epoch)

    def attach_occluded(
        self,
        *,
        camera_id: str,
        label: str,
        box: tuple[float, float, float, float],
        occluders: Sequence[Occluder],
        event_key: str,
        observed_at_epoch: float,
        min_iou: float,
        ttl_seconds: float,
    ) -> None:
        """Attach a partly hidden sighting to its subject (see attach_occluded_sighting)."""
        with self._lock:
            self._prune(camera_id, observed_at_epoch, ttl_seconds)
            subjects = [subject for stored, subject in self._subjects if stored == camera_id]
            claimed, duplicates = attach_occluded_sighting(
                subjects, label=label, box=box, occluders=occluders, event_key=event_key,
                observed_at_epoch=observed_at_epoch, min_iou=min_iou,
            )
            if claimed is None:
                return
            drop = {id(subject) for subject in duplicates}
            self._subjects = [item for item in self._subjects if id(item[1]) not in drop]

    def forget(
        self,
        *,
        camera_id: str,
        label: str,
        box: tuple[float, float, float, float],
        event_key: str,
        invalidate_location: bool,
        min_iou: float,
        observed_at_epoch: float | None = None,
    ) -> None:
        with self._lock:
            if invalidate_location and observed_at_epoch is not None:
                self._departures.setdefault(camera_id, _Departures()).record(label, box, observed_at_epoch)
            retained: list[tuple[str, SceneContextSubject]] = []
            for stored_camera, subject in self._subjects:
                if stored_camera == camera_id:
                    _forget_sightings(subject, label, box, min_iou, event_key, invalidate_location, observed_at_epoch)
                if subject.stable_event_keys:
                    retained.append((stored_camera, subject))
            self._subjects[:] = retained

    def clear(self, camera_id: str = "") -> None:
        with self._lock:
            if camera_id:
                self._departures.pop(camera_id, None)
                self._subjects = [
                    item for item in self._subjects if item[0] != camera_id
                ]
            else:
                self._departures.clear()
                self._subjects.clear()

    def count(self, camera_id: str = "") -> int:
        with self._lock:
            if not camera_id:
                return len(self._subjects)
            return sum(1 for stored, _ in self._subjects if stored == camera_id)

    def _prune(self, camera_id: str, observed_at_epoch: float, ttl_seconds: float) -> None:
        cutoff = observed_at_epoch - ttl_seconds
        if camera_id in self._departures:
            self._departures[camera_id].expire(cutoff)
        self._subjects = [
            item
            for item in self._subjects
            if item[0] != camera_id or item[1].last_seen_epoch >= cutoff
        ]

class DurableSceneContextMemory:
    """Working set for one camera, persisted in the event store."""

    def __init__(self, store: Any, camera_id: str) -> None:
        self._store = store
        self.camera_id = camera_id
        self._lock = threading.RLock()
        self._subjects: list[SceneContextSubject] = []
        self._departures = _Departures()
        self._pending: dict[int, SceneContextSubject] = {}
        self._deleted: set[int] = set()
        self._holding = False
        self.writes = 0
        self._load()

    def _load(self) -> None:
        self._subjects = []
        for row in self._store.load_scene_context(self.camera_id):
            first_seen = float(row["first_seen_epoch"])
            last_seen = float(row["last_seen_epoch"])
            self._subjects.append(SceneContextSubject(
                label=str(row["label"]),
                box=(float(row["box_x1"]), float(row["box_y1"]), float(row["box_x2"]), float(row["box_y2"])),
                last_seen_epoch=last_seen,
                first_seen_epoch=first_seen,
                stable_event_keys=list(row["sightings"]),
                row_id=int(row["id"]) if row.get("id") is not None else None,
                last_moved_epoch=row.get("last_moved_epoch"),
                sighting_epochs=recover_sighting_epochs(
                    row["sightings"], row.get("sighting_epochs") or {},
                    first_seen_epoch=first_seen, last_seen_epoch=last_seen,
                ),
            ))

        self._departures = _Departures(self._store.load_scene_departures(self.camera_id))
        self._reload = False

    @contextmanager
    def hold(self) -> Iterator[None]:
        """Coalesce all changes in a look. Acquire the SQLite writer only to flush."""
        with self._lock:
            if self._holding:
                yield
                return
            if self._reload:
                self._load()
            self._holding = True
            before = self._departures.epochs
            try:
                yield
                self._flush(before)
            except BaseException:
                # RAM was edited in place. Reload on the next access, without
                # masking the original error if the disk is still unavailable.
                self._reload = True
                self._subjects.clear()
                self._departures = _Departures()
                raise
            finally:
                self._pending.clear()
                self._deleted.clear()
                self._holding = False

    def match(
        self,
        *,
        camera_id: str,
        label: str,
        box: tuple[float, float, float, float],
        event_key: str,
        observed_at_epoch: float,
        min_iou: float,
        ttl_seconds: float,
    ) -> tuple[bool, int, float | None]:
        return match_result(self.lookup(
            camera_id=camera_id, label=label, box=box, event_key=event_key,
            observed_at_epoch=observed_at_epoch, min_iou=min_iou, ttl_seconds=ttl_seconds,
        ))

    def lookup(
        self,
        *,
        camera_id: str,
        label: str,
        box: tuple[float, float, float, float],
        event_key: str,
        observed_at_epoch: float,
        min_iou: float,
        ttl_seconds: float,
        occluders: Sequence[Occluder] = (),
        prune: bool = False,
    ) -> KnownSubject | None:
        if camera_id != self.camera_id:
            return None
        with self.hold():
            if prune:
                self._prune(observed_at_epoch, ttl_seconds)
            cutoff = observed_at_epoch - ttl_seconds
            return best_known_subject(
                (s for s in self._subjects if s.last_seen_epoch >= cutoff),
                label=label, box=box, event_key=event_key,
                observed_at_epoch=observed_at_epoch, min_iou=min_iou, occluders=occluders,
            )

    def known_subjects(
        self,
        *,
        camera_id: str,
        label: str,
        box: tuple[float, float, float, float],
        event_key: str,
        observed_at_epoch: float,
        min_iou: float,
        ttl_seconds: float,
    ) -> list[KnownSubject]:
        if camera_id != self.camera_id:
            return []
        with self.hold():
            cutoff = observed_at_epoch - ttl_seconds
            return known_subjects(
                (s for s in self._subjects if s.last_seen_epoch >= cutoff),
                label=label, box=box, event_key=event_key,
                observed_at_epoch=observed_at_epoch, min_iou=min_iou,
            )

    def remember(
        self,
        *,
        camera_id: str,
        label: str,
        box: tuple[float, float, float, float],
        event_key: str,
        observed_at_epoch: float,
        min_iou: float,
        ttl_seconds: float,
        max_entries: int,
        max_sightings: int,
    ) -> None:
        if camera_id != self.camera_id:
            return
        with self.hold():
            self._prune(observed_at_epoch, ttl_seconds)
            if self._departures.precedes_departure(label, box, observed_at_epoch, min_iou):
                return
            overlapping = [
                subject
                for subject in self._subjects
                if _same_stay(subject, label, box, min_iou, observed_at_epoch, ttl_seconds)
            ]
            if overlapping:
                survivor, extras, added = merge_subjects(
                    overlapping,
                    event_key=event_key,
                    box=box,
                    observed_at_epoch=observed_at_epoch,
                    max_sightings=max_sightings,
                )
                for extra in extras:
                    self._delete(extra)
                drop = {id(subject) for subject in extras}
                self._subjects = [subject for subject in self._subjects if id(subject) not in drop]
                if added or extras:
                    self._persist(survivor)
            else:
                subject = SceneContextSubject(
                    label, box, observed_at_epoch, observed_at_epoch, [event_key],
                    sighting_epochs={event_key: observed_at_epoch},
                )
                self._subjects.append(subject)
                self._persist(subject)
            if len(self._subjects) > max_entries:
                self._subjects.sort(key=lambda subject: subject.last_seen_epoch)
                dropped = self._subjects[:-max_entries]
                self._subjects = self._subjects[-max_entries:]
                for subject in dropped:
                    self._delete(subject)

    def refresh(
        self,
        *,
        camera_id: str,
        label: str,
        reference_box: tuple[float, float, float, float],
        event_key: str,
        observed_at_epoch: float,
        ttl_seconds: float,
    ) -> None:
        if camera_id != self.camera_id:
            return
        with self.hold():
            self._prune(observed_at_epoch, ttl_seconds)
            for subject in self._subjects:
                if (
                    subject.box == reference_box
                    and same_subject_label(subject.label, label)
                    and subject_visible(subject, event_key, observed_at_epoch)
                    and refresh_subject(subject, event_key, observed_at_epoch)
                ):
                    self._persist(subject)

    def attach_occluded(
        self,
        *,
        camera_id: str,
        label: str,
        box: tuple[float, float, float, float],
        occluders: Sequence[Occluder],
        event_key: str,
        observed_at_epoch: float,
        min_iou: float,
        ttl_seconds: float,
    ) -> None:
        """Attach a partly hidden sighting to its subject (see attach_occluded_sighting)."""
        if camera_id != self.camera_id:
            return
        with self.hold():
            self._prune(observed_at_epoch, ttl_seconds)
            before = self._subjects[:]
            claimed, duplicates = attach_occluded_sighting(
                before, label=label, box=box, occluders=occluders, event_key=event_key,
                observed_at_epoch=observed_at_epoch, min_iou=min_iou,
                refreshed=lambda subject: self._persist(subject),
            )
            if claimed is None:
                return
            for duplicate in duplicates:
                self._delete(duplicate)
            drop = {id(subject) for subject in duplicates}
            self._subjects = [subject for subject in self._subjects if id(subject) not in drop]

    def forget(
        self,
        *,
        camera_id: str,
        label: str,
        box: tuple[float, float, float, float],
        event_key: str,
        invalidate_location: bool,
        min_iou: float,
        observed_at_epoch: float | None = None,
    ) -> None:
        if camera_id != self.camera_id:
            return
        with self.hold():
            if invalidate_location and observed_at_epoch is not None:
                self._departures.record(label, box, observed_at_epoch)
            retained: list[SceneContextSubject] = []
            for subject in self._subjects:
                if _forget_sightings(subject, label, box, min_iou, event_key, invalidate_location, observed_at_epoch):
                    if not subject.stable_event_keys:
                        self._delete(subject)
                        continue
                    self._persist(subject)
                retained.append(subject)
            self._subjects = retained

    def clear(self, camera_id: str = "") -> None:
        if camera_id and camera_id != self.camera_id:
            return
        with self._lock:
            self._store.clear_scene_context(self.camera_id)
            self._subjects.clear()
            self._departures = _Departures()
            self._reload = False
            self.writes += 1

    def count(self, camera_id: str = "") -> int:
        if camera_id and camera_id != self.camera_id:
            return 0
        with self.hold():
            return len(self._subjects)

    def _prune(self, observed_at_epoch: float, ttl_seconds: float) -> None:
        cutoff = observed_at_epoch - ttl_seconds
        self._departures.expire(cutoff)
        retained: list[SceneContextSubject] = []
        for subject in self._subjects:
            if subject.last_seen_epoch >= cutoff:
                retained.append(subject)
            else:
                self._delete(subject)
        self._subjects = retained

    def _persist(self, subject: SceneContextSubject) -> None:
        self._pending[id(subject)] = subject

    def _delete(self, subject: SceneContextSubject) -> None:
        self._pending.pop(id(subject), None)
        if subject.row_id is not None:
            self._deleted.add(subject.row_id)

    def _flush(self, before: dict[tuple[str, Box], float]) -> None:
        after = self._departures.epochs
        if not self._pending and not self._deleted and (before is after or before == after):
            return
        departures = {}
        expired = set()
        if before is not after:
            departures = {key: when for key, when in after.items() if before.get(key) != when}
            expired = before.keys() - after.keys()
        subjects = [
            {
                "id": subject.row_id,
                "label": subject.label,
                "box": subject.box,
                "first_seen_epoch": subject.first_seen_epoch,
                "last_seen_epoch": subject.last_seen_epoch,
                "sightings": list(subject.stable_event_keys),
                "sighting_epochs": dict(subject.sighting_epochs),
                "last_moved_epoch": subject.last_moved_epoch,
            }
            for subject in self._pending.values()
        ]
        ids = self._store.apply_scene_context_changes(
            self.camera_id, subjects=subjects, deleted=self._deleted, departures=departures, expired=expired,
        )
        for subject, row_id in zip(self._pending.values(), ids, strict=True):
            subject.row_id = row_id
        self.writes += len(subjects) + len(self._deleted) + len(departures) + len(expired)
