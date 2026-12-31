from __future__ import annotations

import math
import threading
from collections import deque
from dataclasses import dataclass, field, replace
from typing import Any, Mapping

import cv2
import numpy as np

from ..motion import MOTION_SCORE_THRESHOLDS
from ..motion_types import MotionBlob, MotionFrameBlobs, MotionTrack
from ..stationary_policy import stationary_object_policy
from .context import MotionContext, MotionScoring
from .registry import (
    MotionStageDependencies,
    MotionStageOption,
    MotionStageRegistration,
    MotionStageRegistry,
)


@dataclass(slots=True)
class _BackgroundRuntime:
    background: np.ndarray | None = None
    persistent_change_seconds: np.ndarray | None = None
    noise_ema: float = 4.0
    brightness_ema: float = 128.0
    last_processed_at: float | None = None
    lock: threading.Lock = field(default_factory=threading.Lock)

    def snapshot(self) -> "_BackgroundRuntime":
        with self.lock:
            return _BackgroundRuntime(
                background=None if self.background is None else self.background.copy(),
                persistent_change_seconds=(
                    None
                    if self.persistent_change_seconds is None
                    else self.persistent_change_seconds.copy()
                ),
                noise_ema=self.noise_ema,
                brightness_ema=self.brightness_ema,
                last_processed_at=self.last_processed_at,
            )


@dataclass(slots=True)
class _ThresholdRuntime:
    threshold_ema: float = 12.0
    noise_ema: float = 4.0
    last_processed_at: float | None = None
    statistics: dict[float, tuple[float, float, float]] = field(default_factory=dict)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def snapshot(self) -> "_ThresholdRuntime":
        with self.lock:
            return _ThresholdRuntime(
                threshold_ema=self.threshold_ema,
                noise_ema=self.noise_ema,
                last_processed_at=self.last_processed_at,
                statistics=dict(self.statistics),
            )


@dataclass(slots=True)
class _ZoneExclusionRuntime:
    signature: tuple[Any, ...] = ()
    exclusion_mask: np.ndarray | None = None
    keep_mask: np.ndarray | None = None
    zone_names: tuple[str, ...] = ()
    excluded_pixel_ratio: float = 0.0
    lock: threading.Lock = field(default_factory=threading.Lock)

    def snapshot(self) -> "_ZoneExclusionRuntime":
        with self.lock:
            return _ZoneExclusionRuntime(
                signature=self.signature,
                exclusion_mask=(
                    None if self.exclusion_mask is None else self.exclusion_mask.copy()
                ),
                keep_mask=None if self.keep_mask is None else self.keep_mask.copy(),
                zone_names=self.zone_names,
                excluded_pixel_ratio=self.excluded_pixel_ratio,
            )


@dataclass(slots=True)
class _TrackedBlob:
    track_id: int
    first_seen: float
    last_seen: float
    consecutive_started_at: float
    consecutive_frames: int
    centroids: list[tuple[float, float]]
    blobs: list[MotionBlob]
    sizes: list[float]
    velocity: tuple[float, float] = (0.0, 0.0)
    accumulated_score: float = 0.0
    missed_frames: int = 0


@dataclass(slots=True)
class _TrackerRuntime:
    next_track_id: int = 1
    tracks: dict[int, _TrackedBlob] = field(default_factory=dict)
    last_processed_at: float | None = None
    lock: threading.Lock = field(default_factory=threading.Lock)

    def snapshot(self) -> "_TrackerRuntime":
        with self.lock:
            return _TrackerRuntime(
                next_track_id=self.next_track_id,
                tracks={key: _TrackedBlob(
                    track_id=value.track_id,
                    first_seen=value.first_seen,
                    last_seen=value.last_seen,
                    consecutive_started_at=value.consecutive_started_at,
                    consecutive_frames=value.consecutive_frames,
                    centroids=list(value.centroids),
                    blobs=list(value.blobs),
                    sizes=list(value.sizes),
                    velocity=value.velocity,
                    accumulated_score=value.accumulated_score,
                    missed_frames=value.missed_frames,
                ) for key, value in self.tracks.items()},
                last_processed_at=self.last_processed_at,
            )


@dataclass(slots=True)
class _ScoringRuntime:
    accumulated_scores: dict[int, float] = field(default_factory=dict)
    last_seen: dict[int, float] = field(default_factory=dict)
    stationary_regions: list["_StationaryRegion"] = field(default_factory=list)
    last_processed_at: float | None = None
    lock: threading.Lock = field(default_factory=threading.Lock)

    def snapshot(self) -> "_ScoringRuntime":
        with self.lock:
            return _ScoringRuntime(
                accumulated_scores=dict(self.accumulated_scores),
                last_seen=dict(self.last_seen),
                stationary_regions=[replace(region) for region in self.stationary_regions],
                last_processed_at=self.last_processed_at,
            )


@dataclass(frozen=True, slots=True)
class _IlluminationFrame:
    """One analysed frame and the motion mask produced when it was newest."""

    timestamp: float
    color: np.ndarray
    gray: np.ndarray | None
    mask: np.ndarray | None


# Upper bound on retained illumination frames. The analysis ring normally
# bounds the window well below this (36 frames with default settings).
_ILLUMINATION_HISTORY_LIMIT = 256


@dataclass(slots=True)
class _IlluminationRuntime:
    anchor_frame: np.ndarray | None = None
    anchor_at: float | None = None
    color_background: np.ndarray | None = None
    clear_streak: int = 0
    last_evaluated_at: float | None = None
    last_processed_at: float | None = None
    history: deque[_IlluminationFrame] = field(
        default_factory=lambda: deque(maxlen=_ILLUMINATION_HISTORY_LIMIT)
    )
    pair_evidence: dict[tuple[float, float], dict[str, float] | None] = field(
        default_factory=dict
    )
    lock: threading.Lock = field(default_factory=threading.Lock)

    def snapshot(self) -> "_IlluminationRuntime":
        with self.lock:
            return _IlluminationRuntime(
                history=deque(self.history, maxlen=_ILLUMINATION_HISTORY_LIMIT),
                pair_evidence=dict(self.pair_evidence),
                anchor_frame=(
                    None if self.anchor_frame is None else self.anchor_frame.copy()
                ),
                anchor_at=self.anchor_at,
                color_background=(
                    None
                    if self.color_background is None
                    else self.color_background.copy()
                ),
                clear_streak=self.clear_streak,
                last_evaluated_at=self.last_evaluated_at,
                last_processed_at=self.last_processed_at,
            )


# A track is rejected as stationary foreground after only a couple of frames,
# so one such evaluation is too weak to suppress later motion at that spot. A
# remembered region suppresses only once direct evidence (stationary_foreground
# or persistent_scene_motion) has recurred in at least three separate
# evaluations spanning at least 15 s: longer than a person or vehicle pausing
# briefly, and well inside the expiry. Rejections caused by the region itself
# never refresh it, so it expires 120 s after the last direct evidence instead
# of sustaining itself.
_STATIONARY_REGION_MIN_HITS = 3
_STATIONARY_REGION_MIN_EVIDENCE_SECONDS = 15.0
_STATIONARY_REGION_EXPIRY_SECONDS = 120.0
_STATIONARY_REGION_EVIDENCE_REASONS = frozenset({
    "stationary_foreground",
    "persistent_scene_motion",
})
# A box matches a region only by real overlap. IoU >= 0.3 still admits the
# same blob re-detected with its box shifted by up to about 30% of its size on
# both axes, but never a box that merely lies nearby, and never one more than
# about 3.3 times larger or smaller than the region.
_STATIONARY_REGION_MIN_IOU = 0.3
_STATIONARY_REGION_LIMIT = 64
# Only a comparably sized box moves the remembered geometry. A matching box
# much larger or smaller still counts as evidence but cannot inflate or
# shrink the region, so repeated large matches cannot make it catch unrelated
# motion nearby.
_STATIONARY_REGION_BLEND_MIN_AREA_RATIO = 0.67


@dataclass(slots=True)
class _StationaryRegion:
    box: tuple[float, float, float, float]
    first_seen: float
    last_seen: float
    hits: int = 1

    @property
    def confirmed(self) -> bool:
        return (
            self.hits >= _STATIONARY_REGION_MIN_HITS
            and self.last_seen - self.first_seen
            >= _STATIONARY_REGION_MIN_EVIDENCE_SECONDS
        )


class AdaptiveEmaBackgroundStage:
    """Selective EMA background model with scene-aware learning rates."""

    def __init__(
        self,
        stage_id: str,
        *,
        learning_rate: float = 0.025,
        fast_learning_rate: float = 0.18,
        motion_learning_scale: float = 0.03,
        stationary_learning_seconds: float = 8.0,
        stationary_learning_rate: float = 0.05,
        global_change_ratio: float = 0.55,
    ) -> None:
        self._stage_id = stage_id
        self.learning_rate = min(1.0, max(0.0001, float(learning_rate)))
        self.fast_learning_rate = min(1.0, max(self.learning_rate, float(fast_learning_rate)))
        self.motion_learning_scale = min(1.0, max(0.0, float(motion_learning_scale)))
        self.stationary_learning_seconds = max(1.0, float(stationary_learning_seconds))
        self.stationary_learning_rate = min(
            1.0,
            max(self.learning_rate, float(stationary_learning_rate)),
        )
        self.global_change_ratio = min(1.0, max(0.05, float(global_change_ratio)))

    @property
    def stage_id(self) -> str:
        return self._stage_id

    def process(self, context: MotionContext) -> MotionContext:
        frames = context.processed_frame_history
        if not frames:
            return context
        state = context.runtime.state_for(self.stage_id, _BackgroundRuntime)
        differences: list[np.ndarray] = []
        learning_rates: list[float] = []
        moving_learning_rates: list[float] = []
        persistent_change_ratios: list[float] = []
        global_changes: list[float] = []
        with state.lock:
            first = frames[0]
            timestamps = context.frame_timestamps
            if (
                state.background is None
                or state.background.shape != first.shape
            ):
                background = first.astype(np.float32, copy=True)
                state.noise_ema = 4.0
                state.brightness_ema = float(np.mean(background))
            else:
                # accumulateWeighted mutates its target. Publish only on success.
                background = state.background.copy()
            if (
                state.persistent_change_seconds is None
                or state.persistent_change_seconds.shape != first.shape
            ):
                persistent_change_seconds = np.zeros(first.shape, dtype=np.float32)
            else:
                # The transition below uses np.where, never an in-place update.
                persistent_change_seconds = state.persistent_change_seconds
            noise_ema = state.noise_ema
            brightness_ema = state.brightness_ema
            sample_fps = max(1.0, float(context.configuration.get("sample_fps", 5.0)))
            stationary_tolerance = str(
                context.configuration.get("stationary_object_tolerance") or ""
            )
            stationary_policy = stationary_object_policy(stationary_tolerance)
            stationary_learning_seconds = (
                stationary_policy.background_learning_seconds
                if stationary_tolerance in {"low", "balanced", "high"}
                else self.stationary_learning_seconds
            )
            stationary_learning_rate = max(
                self.learning_rate,
                stationary_policy.background_learning_rate
                if stationary_tolerance in {"low", "balanced", "high"}
                else self.stationary_learning_rate,
            )
            previous_processed_at = state.last_processed_at
            stale_transition_count = 0
            for frame_index, frame in enumerate(frames[1:], start=1):
                current = frame.astype(np.float32, copy=False)
                delta = cv2.absdiff(current, background)

                current_at = (
                    timestamps[frame_index]
                    if frame_index < len(timestamps)
                    else context.captured_at
                )
                is_new_transition = (
                    state.last_processed_at is None
                    or current_at > state.last_processed_at
                )
                if not is_new_transition:
                    # Overlapping continuous-analysis windows intentionally retain
                    # history for scoring, but stateful scene learning must consume
                    # each captured frame exactly once. That includes the noise
                    # estimate, so skip its exact median/MAD for stale frames.
                    stale_transition_count += 1
                    differences.append(np.clip(delta, 0, 255).astype(np.uint8))
                    learning_rates.append(0.0)
                    moving_learning_rates.append(0.0)
                    persistent_change_ratios.append(
                        float(np.count_nonzero(persistent_change_seconds))
                        / max(1, persistent_change_seconds.size)
                    )
                    # A historical frame compared with the already-advanced
                    # background is not valid global-change evidence.
                    global_changes.append(0.0)
                    continue

                median, mad = _background_statistics(delta)
                robust_noise = max(1.0, median + 1.4826 * mad)
                noise_ema = noise_ema * 0.92 + robust_noise * 0.08
                stable_limit = max(6.0, noise_ema * 3.0)
                changed = delta > stable_limit
                changed_ratio = float(np.count_nonzero(changed)) / max(1, changed.size)
                elapsed = 1.0 / sample_fps
                if frame_index < len(timestamps):
                    previous_at = timestamps[frame_index - 1]
                    if previous_processed_at is not None and current_at > previous_processed_at:
                        elapsed = current_at - previous_processed_at
                    elif current_at > previous_at:
                        elapsed = current_at - previous_at
                    if previous_processed_at is None or current_at > previous_processed_at:
                        previous_processed_at = current_at
                elapsed_frames = min(sample_fps * 10.0, max(0.05, elapsed * sample_fps))
                persistent_elapsed = min(elapsed, 1.0)
                persistent_change_seconds = np.where(
                    changed,
                    persistent_change_seconds + persistent_elapsed,
                    0.0,
                ).astype(np.float32, copy=False)
                persistent_change = np.logical_and(
                    changed,
                    persistent_change_seconds >= stationary_learning_seconds,
                )

                if changed_ratio >= self.global_change_ratio:
                    rate = 1.0 - (1.0 - self.fast_learning_rate) ** elapsed_frames
                    cv2.accumulateWeighted(current, background, rate)
                    moving_rate = rate
                    stationary_rate = rate
                else:
                    noise_boost = min(3.0, max(1.0, noise_ema / 6.0))
                    base_rate = min(self.fast_learning_rate, self.learning_rate * noise_boost)
                    rate = 1.0 - (1.0 - base_rate) ** elapsed_frames
                    stable = np.logical_not(changed).astype(np.uint8)
                    cv2.accumulateWeighted(current, background, rate, mask=stable)
                    if self.motion_learning_scale > 0:
                        moving = np.logical_and(changed, np.logical_not(persistent_change)).astype(np.uint8)
                        moving_rate = 1.0 - (
                            1.0 - base_rate * self.motion_learning_scale
                        ) ** elapsed_frames
                        cv2.accumulateWeighted(
                            current,
                            background,
                            moving_rate,
                            mask=moving,
                        )
                    else:
                        moving_rate = 0.0
                    stationary_rate = 1.0 - (
                        1.0 - stationary_learning_rate
                    ) ** elapsed_frames
                    cv2.accumulateWeighted(
                        current,
                        background,
                        stationary_rate,
                        mask=persistent_change.astype(np.uint8),
                    )

                differences.append(np.clip(delta, 0, 255).astype(np.uint8))
                learning_rates.append(rate)
                persistent_change_count = np.count_nonzero(persistent_change)
                moving_learning_rates.append(
                    stationary_rate if persistent_change_count else moving_rate
                )
                persistent_change_ratios.append(
                    float(persistent_change_count) / max(1, persistent_change.size)
                )
                global_changes.append(changed_ratio)
                brightness = float(np.mean(current))
                brightness_ema = brightness_ema * 0.96 + brightness * 0.04

            if not timestamps or state.last_processed_at is None or timestamps[-1] > state.last_processed_at:
                state.background = background
                state.persistent_change_seconds = persistent_change_seconds
                state.noise_ema = noise_ema
                state.brightness_ema = brightness_ema
                state.last_processed_at = timestamps[-1] if timestamps else context.captured_at
            if context.configuration.get("materialize_background_image", True):
                context.background_image = np.clip(background, 0, 255).astype(np.uint8)
            scene_noise = noise_ema
            brightness = brightness_ema

        context.difference_history = tuple(differences)
        context.difference_image = differences[-1] if differences else None
        context.debug.values.update({
            "background_learning_rates": [round(value, 5) for value in learning_rates],
            "background_moving_learning_rates": [round(value, 5) for value in moving_learning_rates],
            "background_persistent_change_ratios": [round(value, 6) for value in persistent_change_ratios],
            "background_stationary_learning_seconds": stationary_learning_seconds,
            "stationary_policy": stationary_policy.as_dict(),
            "scene_noise": round(scene_noise, 4),
            "scene_brightness": round(brightness, 2),
            "scene_mode": "night" if brightness < 55 else "day",
            "global_change_ratios": [round(value, 4) for value in global_changes],
            "global_change_threshold": self.global_change_ratio,
            "background_stale_transitions_skipped": stale_transition_count,
        })
        return context


def _background_median(values: np.ndarray) -> float:
    """Select the exact float median, restricting partition to its rank bins."""
    # Power-of-two bins have exact boundaries. They only locate the ranks,
    # without rounding the original samples used for the median.
    bins_per_level = 64
    counts = cv2.calcHist([values], [0], None, [256 * bins_per_level], [0, 256])
    cumulative = counts.cumsum()
    ranks = np.array([(values.size - 1) // 2, values.size // 2])
    lower, upper = cumulative.searchsorted(ranks, side="right").tolist()
    # Keep both middle values even when their bins are far apart.
    candidates = values[
        (values >= lower / bins_per_level) & (values < (upper + 1) / bins_per_level)
    ]
    if lower:
        ranks -= int(cumulative[lower - 1])
    candidates.partition(ranks)
    return float(np.mean(candidates[ranks]))


def _background_statistics(delta: np.ndarray) -> tuple[float, float]:
    """Compute median and MAD without changing the input used for learning."""
    # Small frames cost less to partition directly. OpenCV histogram counts
    # are exact up to 2**24 pixels. Check the range once for both medians.
    if (
        delta.dtype == np.float32
        and delta.ndim == 2
        and 65_536 <= delta.size <= 2**24
        and cv2.checkRange(delta, minVal=0, maxVal=256)[0]
    ):
        if 2 * cv2.countNonZero(delta) < delta.size:
            return 0.0, 0.0
        median = _background_median(delta)
        return median, _background_median(cv2.absdiff(delta, median))
    scratch = delta.copy()
    median = float(np.median(scratch, overwrite_input=True))
    np.subtract(delta, median, out=scratch)
    np.abs(scratch, out=scratch)
    return median, float(np.median(scratch, overwrite_input=True))


def _difference_statistics(difference: np.ndarray) -> tuple[float, float, float]:
    """Compute byte statistics from one histogram without partitioning a frame."""
    flat = difference.reshape(-1)
    if difference.dtype != np.uint8 or not flat.size:
        flat = flat.astype(np.float32, copy=False)
        median = float(np.median(flat))
        mad = float(np.median(np.abs(flat - median)))
        return median, mad, float(np.percentile(flat, 80))

    counts = np.bincount(flat, minlength=256)
    cumulative = counts.cumsum()
    middle_ranks = [(flat.size - 1) // 2, flat.size // 2]
    median = float(np.mean(np.searchsorted(cumulative, middle_ranks, side="right")))

    deviations = np.abs(np.arange(256, dtype=np.float32) - median)
    order = np.argsort(deviations)
    deviation_ranks = np.searchsorted(
        counts[order].cumsum(), middle_ranks, side="right",
    )
    mad = float(np.mean(deviations[order[deviation_ranks]]))

    # Match NumPy's default linear percentile, including its float32
    # interpolation and the upper-end expression used for weights >= 0.5.
    # Only the two order statistics are needed; the histogram already has them.
    rank = (flat.size - 1) * 0.8
    lower_rank = int(rank)
    weight = rank - lower_rank
    lower, upper = np.searchsorted(
        cumulative, [lower_rank, min(lower_rank + 1, flat.size - 1)], side="right",
    ).astype(np.float32)
    delta = upper - lower
    percentile = float(lower + delta * weight if weight < 0.5 else upper - delta * (1 - weight))
    return median, mad, percentile


class AdaptiveStatisticalThresholdStage:
    """Derive a smoothed threshold from robust per-scene difference statistics."""

    def __init__(
        self,
        stage_id: str,
        *,
        sigma: float = 4.0,
        minimum: float = 7.0,
        maximum: float = 72.0,
        smoothing: float = 0.25,
    ) -> None:
        self._stage_id = stage_id
        self.sigma = max(0.5, float(sigma))
        self.minimum = max(0.0, float(minimum))
        self.maximum = max(self.minimum, float(maximum))
        self.smoothing = min(1.0, max(0.01, float(smoothing)))

    @property
    def stage_id(self) -> str:
        return self._stage_id

    def process(self, context: MotionContext) -> MotionContext:
        state = context.runtime.state_for(self.stage_id, _ThresholdRuntime)
        masks: list[np.ndarray] = []
        thresholds: list[float] = []
        difference_timestamps = context.frame_timestamps[1:]
        with state.lock:
            for index, difference in enumerate(context.difference_history):
                timestamp = (
                    difference_timestamps[index]
                    if index < len(difference_timestamps)
                    else None
                )
                cached = state.statistics.get(timestamp) if timestamp is not None else None
                if cached is None:
                    median, mad, percentile = _difference_statistics(difference)
                    noise = max(0.5, 1.4826 * mad)
                    candidate = min(
                        self.maximum,
                        max(
                            self.minimum,
                            median + self.sigma * noise,
                            percentile * 0.8,
                        ),
                    )
                    if timestamp is not None:
                        state.statistics[timestamp] = (median, noise, candidate)
                        if len(state.statistics) > 16:
                            oldest = min(state.statistics)
                            state.statistics.pop(oldest, None)
                else:
                    median, noise, candidate = cached
                is_new = (
                    timestamp is None
                    or state.last_processed_at is None
                    or timestamp > state.last_processed_at
                )
                if is_new:
                    state.threshold_ema += self.smoothing * (candidate - state.threshold_ema)
                    state.noise_ema = state.noise_ema * 0.9 + noise * 0.1
                    if timestamp is not None:
                        state.last_processed_at = timestamp
                threshold = min(self.maximum, max(self.minimum, state.threshold_ema))
                masks.append(cv2.threshold(difference, threshold, 255, cv2.THRESH_BINARY)[1])
                thresholds.append(threshold)
            noise_ema = state.noise_ema

        context.threshold_mask_history = tuple(masks)
        context.binary_motion_mask = masks[-1] if masks else None
        context.debug.values["adaptive_thresholds"] = [round(value, 3) for value in thresholds]
        context.debug.values["threshold_noise"] = round(noise_ema, 4)
        return context


def _ema_exclusion_signature(
    configuration: Mapping[str, Any],
    width: int,
    height: int,
) -> tuple[Any, ...]:
    zones: list[tuple[Any, ...]] = []
    raw_zones = configuration.get("motion_zones", [])
    if isinstance(raw_zones, list):
        for raw in raw_zones:
            if (
                not isinstance(raw, Mapping)
                or not raw.get("enabled", True)
                or not raw.get("exclude_from_ema", False)
            ):
                continue
            points = raw.get("points", [])
            if not isinstance(points, list) or len(points) < 3:
                continue
            normalized_points = tuple(
                (round(float(point.get("x", 0.0)), 7), round(float(point.get("y", 0.0)), 7))
                for point in points
                if isinstance(point, Mapping)
            )
            if len(normalized_points) >= 3:
                zones.append((str(raw.get("name") or "zone"), normalized_points))
    return (width, height, *zones)


def _rasterize_ema_exclusions(
    signature: tuple[Any, ...],
) -> tuple[np.ndarray, np.ndarray, tuple[str, ...]]:
    width = int(signature[0])
    height = int(signature[1])
    excluded = np.zeros((height, width), dtype=np.uint8)
    names: list[str] = []
    for name, points in signature[2:]:
        polygon = np.asarray(
            [
                [round(float(x) * (width - 1)), round(float(y) * (height - 1))]
                for x, y in points
            ],
            dtype=np.int32,
        )
        cv2.fillPoly(excluded, [polygon], 255)
        names.append(str(name))
    return excluded, cv2.bitwise_not(excluded), tuple(names)


class EmaZoneExclusionStage:
    """Remove configured nuisance regions after thresholding, without affecting learning."""

    def __init__(self, stage_id: str) -> None:
        self._stage_id = stage_id

    @property
    def stage_id(self) -> str:
        return self._stage_id

    def process(self, context: MotionContext) -> MotionContext:
        if not context.threshold_mask_history:
            context.motion_exclusion_mask = None
            context.motion_inclusion_mask = None
            return context
        height, width = context.threshold_mask_history[0].shape[:2]
        signature = _ema_exclusion_signature(context.configuration, width, height)
        state = context.runtime.state_for(self.stage_id, _ZoneExclusionRuntime)
        with state.lock:
            if (
                state.signature != signature
                or state.exclusion_mask is None
                or state.keep_mask is None
            ):
                excluded, keep, names = _rasterize_ema_exclusions(signature)
                state.signature = signature
                state.exclusion_mask = excluded
                state.keep_mask = keep
                state.zone_names = names
                state.excluded_pixel_ratio = float(cv2.countNonZero(excluded)) / max(
                    1, width * height
                )
            exclusion_mask = state.exclusion_mask
            keep_mask = state.keep_mask
            zone_names = state.zone_names
            excluded_pixel_ratio = state.excluded_pixel_ratio

        context.debug.values["ema_exclusion_zones"] = list(zone_names)
        context.debug.values["ema_excluded_pixel_ratio"] = round(
            excluded_pixel_ratio,
            6,
        )
        if not zone_names:
            context.binary_motion_mask = context.threshold_mask_history[-1]
            context.motion_exclusion_mask = None
            context.motion_inclusion_mask = None
            return context

        original_masks = context.threshold_mask_history
        masks = tuple(
            cv2.bitwise_and(mask, keep_mask)
            for mask in original_masks
        )
        context.threshold_mask_history = masks
        context.binary_motion_mask = masks[-1] if masks else None
        context.motion_exclusion_mask = exclusion_mask
        context.motion_inclusion_mask = keep_mask
        context.debug.images["ema_exclusion_mask"] = exclusion_mask
        return context


class ConnectedComponentBlobStage:
    def __init__(self, stage_id: str, edge_margin_ratio: float = 0.06) -> None:
        self._stage_id = stage_id
        self.edge_margin_ratio = min(0.25, max(0.0, float(edge_margin_ratio)))

    @property
    def stage_id(self) -> str:
        return self._stage_id

    def process(self, context: MotionContext) -> MotionContext:
        if not context.processed_frame_history:
            context.raw_blob_history = ()
            return context
        height, width = context.processed_frame_history[0].shape[:2]
        frame_area = max(1, width * height)
        history: list[MotionFrameBlobs] = []
        for index, mask in enumerate(context.motion_mask_history):
            effective_mask = (
                cv2.bitwise_and(mask, context.motion_inclusion_mask)
                if context.motion_inclusion_mask is not None
                else mask
            )
            changed = int(cv2.countNonZero(effective_mask))
            if (
                effective_mask.dtype == np.uint8
                and effective_mask.ndim == 2
                and effective_mask.size
                and changed == 0
            ):
                # Preserve empty observations for downstream tracking/scoring.
                history.append(MotionFrameBlobs(
                    frame_area=frame_area,
                    changed_pixels=0,
                    changed_ratio=0.0,
                    blobs=(),
                ))
                continue
            count, labels, stats, centroids = cv2.connectedComponentsWithStats(effective_mask, 8)
            intensity = (
                context.difference_history[index]
                if index < len(context.difference_history)
                else effective_mask
            )
            blobs: list[MotionBlob] = []
            for label in range(1, count):
                x, y, box_width, box_height, pixels = stats[label]
                if pixels <= 0 or box_width <= 0 or box_height <= 0:
                    continue
                component = labels[y : y + box_height, x : x + box_width] == label
                component_pixels = int(np.count_nonzero(component))
                if component_pixels <= 0:
                    continue
                cx, cy = centroids[label]
                box_area = max(1, int(box_width) * int(box_height))
                edge_distance = min(cx / width, cy / height, (width - cx) / width, (height - cy) / height)
                blobs.append(MotionBlob(
                    box=(x / width, y / height, (x + box_width) / width, (y + box_height) / height),
                    centroid=(float(cx) / width, float(cy) / height),
                    area_pixels=float(component_pixels),
                    area_ratio=float(component_pixels) / frame_area,
                    touches_edge=edge_distance <= self.edge_margin_ratio,
                    fill_ratio=float(component_pixels) / box_area,
                    aspect_ratio=float(box_width) / max(1.0, float(box_height)),
                    average_motion_intensity=float(np.mean(intensity[y:y + box_height, x:x + box_width][component])),
                    edge_distance=float(edge_distance),
                    # Detection-zone behavior belongs exclusively to object
                    # incident policy. EMA exclusions are applied earlier by
                    # EmaZoneExclusionStage from the explicit
                    # ``exclude_from_ema`` flag, where class-blind pixel
                    # suppression is visible and intentional.
                    zone_overlap=0.0,
                    ignored_zone_overlap=0.0,
                    zone_names=(),
                ))
            history.append(MotionFrameBlobs(
                frame_area=frame_area,
                changed_pixels=changed,
                changed_ratio=changed / frame_area,
                blobs=tuple(blobs),
            ))
        context.raw_blob_history = tuple(history)
        return context


class AdaptiveBlobFilterStage:
    def __init__(
        self,
        stage_id: str,
        *,
        minimum_area_ratio: float = 0.00025,
        minimum_fill_ratio: float = 0.12,
        maximum_aspect_ratio: float = 12.0,
        ignored_zone_overlap: float = 0.6,
    ) -> None:
        self._stage_id = stage_id
        self.minimum_area_ratio = max(0.0, float(minimum_area_ratio))
        self.minimum_fill_ratio = min(1.0, max(0.0, float(minimum_fill_ratio)))
        self.maximum_aspect_ratio = max(1.0, float(maximum_aspect_ratio))
        self.ignored_zone_overlap = min(1.0, max(0.0, float(ignored_zone_overlap)))

    @property
    def stage_id(self) -> str:
        return self._stage_id

    def process(self, context: MotionContext) -> MotionContext:
        noise = float(context.debug.values.get("threshold_noise", 1.0))
        noise_scale = min(3.0, max(1.0, noise / 4.0))
        adaptive_minimum = self.minimum_area_ratio * noise_scale
        filtered: list[MotionFrameBlobs] = []
        rejected = {"area": 0, "fill": 0, "shape": 0, "edge": 0, "zone": 0}
        for frame in context.raw_blob_history:
            kept: list[MotionBlob] = []
            for blob in frame.blobs:
                aspect = max(blob.aspect_ratio, 1.0 / max(blob.aspect_ratio, 1e-6))
                if blob.area_ratio < adaptive_minimum:
                    rejected["area"] += 1
                elif blob.fill_ratio < self.minimum_fill_ratio:
                    rejected["fill"] += 1
                elif aspect > self.maximum_aspect_ratio:
                    rejected["shape"] += 1
                elif blob.touches_edge and blob.area_ratio < adaptive_minimum * 2.0:
                    rejected["edge"] += 1
                elif blob.ignored_zone_overlap >= self.ignored_zone_overlap:
                    rejected["zone"] += 1
                else:
                    kept.append(blob)
            filtered.append(replace(frame, blobs=tuple(kept)))
        context.filtered_blob_history = tuple(filtered)
        context.blobs = [blob for frame in filtered for blob in frame.blobs]
        context.debug.values["adaptive_minimum_blob_ratio"] = round(adaptive_minimum, 7)
        context.debug.values["blob_rejections"] = rejected
        return context


def _box_iou(left: MotionBlob, right: MotionBlob) -> float:
    x1 = max(left.box[0], right.box[0])
    y1 = max(left.box[1], right.box[1])
    x2 = min(left.box[2], right.box[2])
    y2 = min(left.box[3], right.box[3])
    intersection = max(0.0, x2 - x1) * max(0.0, y2 - y1)
    left_area = max(0.0, left.box[2] - left.box[0]) * max(0.0, left.box[3] - left.box[1])
    right_area = max(0.0, right.box[2] - right.box[0]) * max(0.0, right.box[3] - right.box[1])
    return intersection / max(1e-9, left_area + right_area - intersection)


class PersistentCentroidTrackerStage:
    def __init__(
        self,
        stage_id: str,
        *,
        maximum_distance: float = 0.18,
        maximum_missed_frames: int = 3,
        maximum_track_age_seconds: float = 8.0,
    ) -> None:
        self._stage_id = stage_id
        self.maximum_distance = min(1.0, max(0.01, float(maximum_distance)))
        self.maximum_missed_frames = max(0, int(maximum_missed_frames))
        self.maximum_track_age_seconds = max(0.5, float(maximum_track_age_seconds))

    @property
    def stage_id(self) -> str:
        return self._stage_id

    def process(self, context: MotionContext) -> MotionContext:
        runtime = context.runtime.state_for(self.stage_id, _TrackerRuntime)
        sample_fps = max(1.0, float(context.configuration.get("sample_fps", 5.0)))
        frame_count = len(context.filtered_blob_history)
        timestamps = context.frame_timestamps
        visible_ids: set[int] = set()
        stale_frame_count = 0
        with runtime.lock:
            runtime.tracks = {
                key: value
                for key, value in runtime.tracks.items()
                if context.captured_at - value.last_seen <= self.maximum_track_age_seconds
            }
            for frame_index, frame in enumerate(context.filtered_blob_history):
                timestamp = (
                    timestamps[min(frame_index + 1, len(timestamps) - 1)]
                    if timestamps
                    else context.captured_at - max(0, frame_count - frame_index - 1) / sample_fps
                )
                if (
                    runtime.last_processed_at is not None
                    and timestamp <= runtime.last_processed_at
                ):
                    stale_frame_count += 1
                    continue
                unmatched = set(runtime.tracks)
                for blob in sorted(frame.blobs, key=lambda item: item.area_ratio, reverse=True):
                    best_id: int | None = None
                    best_cost = float("inf")
                    for track_id in unmatched:
                        track = runtime.tracks[track_id]
                        previous = track.blobs[-1]
                        distance = math.dist(previous.centroid, blob.centroid)
                        overlap = _box_iou(previous, blob)
                        dynamic_limit = min(
                            self.maximum_distance,
                            max(
                                0.015,
                                math.sqrt(max(previous.area_ratio, blob.area_ratio)) * 2.5,
                            ),
                        )
                        if distance > dynamic_limit and overlap <= 0:
                            continue
                        cost = distance - overlap * 0.2
                        if cost < best_cost:
                            best_cost = cost
                            best_id = track_id
                    if best_id is None:
                        best_id = runtime.next_track_id
                        runtime.next_track_id += 1
                        runtime.tracks[best_id] = _TrackedBlob(
                            track_id=best_id,
                            first_seen=timestamp,
                            last_seen=timestamp,
                            consecutive_started_at=timestamp,
                            consecutive_frames=0,
                            centroids=[],
                            blobs=[],
                            sizes=[],
                        )
                    track = runtime.tracks[best_id]
                    if track.missed_frames:
                        track.consecutive_frames = 0
                        track.consecutive_started_at = timestamp
                    if track.centroids:
                        elapsed = max(1.0 / sample_fps, timestamp - track.last_seen)
                        track.velocity = (
                            (blob.centroid[0] - track.centroids[-1][0]) / elapsed,
                            (blob.centroid[1] - track.centroids[-1][1]) / elapsed,
                        )
                    track.last_seen = max(track.last_seen, timestamp)
                    track.consecutive_frames += 1
                    track.missed_frames = 0
                    track.centroids.append(blob.centroid)
                    track.blobs.append(blob)
                    track.sizes.append(blob.area_ratio)
                    track.centroids = track.centroids[-40:]
                    track.blobs = track.blobs[-40:]
                    track.sizes = track.sizes[-40:]
                    visible_ids.add(best_id)
                    unmatched.discard(best_id)
                for track_id in unmatched:
                    runtime.tracks[track_id].missed_frames += 1
                expired = {
                    track_id
                    for track_id, track in runtime.tracks.items()
                    if track.missed_frames > self.maximum_missed_frames
                }
                for track_id in expired:
                    runtime.tracks.pop(track_id, None)
                    visible_ids.discard(track_id)
            tracks = [
                self._publish(track, frame_count)
                for track_id, track in runtime.tracks.items()
                if track_id in visible_ids
            ]
            newest_at = timestamps[-1] if timestamps else context.captured_at
            if runtime.last_processed_at is None or newest_at > runtime.last_processed_at:
                runtime.last_processed_at = newest_at

        tracks.sort(key=lambda item: (item.consecutive_frames, max(item.size_history, default=0.0)), reverse=True)
        context.tracked_objects = tracks
        context.dominant_track = tracks[0] if tracks else self._empty_track(frame_count)
        context.debug.values["active_track_count"] = len(tracks)
        context.debug.values["tracker_stale_frames_skipped"] = stale_frame_count
        return context

    @staticmethod
    def _publish(track: _TrackedBlob, frame_count: int) -> MotionTrack:
        direction = math.atan2(track.velocity[1], track.velocity[0]) if track.velocity != (0.0, 0.0) else 0.0
        observations = tuple(track.blobs)
        active_count = min(frame_count, len(observations))
        return MotionTrack(
            track_id=track.track_id,
            box=observations[-1].box,
            path=tuple(track.centroids),
            observations=observations,
            observation_frames=tuple(range(len(observations))),
            active_history=tuple([True] * active_count + [False] * max(0, frame_count - active_count)),
            changed_pixels=(),
            changed_ratios=(),
            first_seen=track.first_seen,
            last_seen=track.last_seen,
            consecutive_started_at=track.consecutive_started_at,
            consecutive_frames=track.consecutive_frames,
            velocity=track.velocity,
            direction=direction,
            size_history=tuple(track.sizes),
            accumulated_score=track.accumulated_score,
        )

    @staticmethod
    def _empty_track(frame_count: int) -> MotionTrack:
        return MotionTrack(
            track_id=0,
            box=(0.0, 0.0, 0.0, 0.0),
            path=(),
            observations=(),
            observation_frames=(),
            active_history=tuple(False for _ in range(frame_count)),
            changed_pixels=(),
            changed_ratios=(),
        )


class AdaptiveMotionScoringStage:
    def __init__(
        self,
        stage_id: str,
        minimum_persistence_frames: int = 2,
        *,
        stationary_displacement_ratio: float | None = None,
        stationary_path_ratio: float | None = None,
        micro_area_ratio: float = 0.001,
        micro_displacement_ratio: float = 0.04,
        credible_displacement_ratio: float = 0.03,
        maximum_credible_track_seconds: float = 6.0,
    ) -> None:
        self._stage_id = stage_id
        self.minimum_persistence_frames = max(1, int(minimum_persistence_frames))
        self.stationary_displacement_ratio = (
            None
            if stationary_displacement_ratio is None
            else max(0.0, float(stationary_displacement_ratio))
        )
        self.stationary_path_ratio = (
            None
            if stationary_path_ratio is None
            else max(0.0, float(stationary_path_ratio))
        )
        self.micro_area_ratio = max(0.0, float(micro_area_ratio))
        self.micro_displacement_ratio = max(0.0, float(micro_displacement_ratio))
        self.credible_displacement_ratio = max(
            0.0001,
            float(credible_displacement_ratio),
        )
        self.maximum_credible_track_seconds = max(
            0.5,
            float(maximum_credible_track_seconds),
        )

    @property
    def stage_id(self) -> str:
        return self._stage_id

    def process(self, context: MotionContext) -> MotionContext:
        sensitivity = str(context.configuration.get("sensitivity") or "balanced")
        stationary_tolerance = str(
            context.configuration.get("stationary_object_tolerance") or ""
        )
        stationary_policy = stationary_object_policy(stationary_tolerance)
        (
            stationary_displacement_ratio,
            stationary_path_ratio,
            stationary_containment_ratio,
            stationary_progress_ratio,
            stationary_max_displacement_ratio,
        ) = (
            (
                stationary_policy.displacement_ratio,
                stationary_policy.path_ratio,
                stationary_policy.containment_ratio,
                stationary_policy.progress_ratio,
                stationary_policy.maximum_displacement_ratio,
            )
        )
        if self.stationary_displacement_ratio is not None:
            stationary_displacement_ratio = self.stationary_displacement_ratio
        if self.stationary_path_ratio is not None:
            stationary_path_ratio = self.stationary_path_ratio
        context.debug.values["stationary_object_tolerance"] = (
            stationary_tolerance or "custom"
        )
        context.debug.values["stationary_displacement_ratio"] = (
            stationary_displacement_ratio
        )
        context.debug.values["stationary_path_ratio"] = stationary_path_ratio
        context.debug.values["stationary_containment_ratio"] = stationary_containment_ratio
        context.debug.values["stationary_progress_ratio"] = stationary_progress_ratio
        context.debug.values["stationary_max_displacement_ratio"] = stationary_max_displacement_ratio
        base_threshold = MOTION_SCORE_THRESHOLDS.get(sensitivity, MOTION_SCORE_THRESHOLDS["balanced"])
        scene_noise = float(context.debug.values.get("scene_noise", 4.0))
        night = context.debug.values.get("scene_mode") == "night"
        noise_adjustment = min(0.12, max(0.0, (scene_noise - 6.0) / 80.0))
        threshold = min(0.78, base_threshold + noise_adjustment + (0.025 if night else 0.0))
        scores: list[tuple[float, MotionTrack, dict[str, float]]] = []
        sample_fps = max(1.0, float(context.configuration.get("sample_fps", 5.0)))
        for track in context.tracked_objects:
            features = self._track_features(
                track,
                sample_fps,
                self.credible_displacement_ratio,
            )
            score = (
                features["persistence"] * 0.20
                + features["translation"] * 0.10
                + features["size"] * 0.15
                + features["direction_consistency"] * 0.17
                + features["speed_consistency"] * 0.12
                + features["fill"] * 0.10
                + features["interior"] * 0.08
                + features["zone_weight"] * 0.08
                - features["insect_penalty"] * 0.28
            )
            scores.append((min(1.0, max(0.0, score)), track, features))
        score_state = context.runtime.state_for(self.stage_id, _ScoringRuntime)
        with score_state.lock:
            score_state.stationary_regions = [
                region
                for region in score_state.stationary_regions
                if context.captured_at - region.last_seen
                <= _STATIONARY_REGION_EXPIRY_SECONDS
            ]
            stationary_regions = [
                replace(region)
                for region in score_state.stationary_regions
                if region.confirmed
            ]
            is_new_score = (
                score_state.last_processed_at is None
                or context.captured_at > score_state.last_processed_at
            )
        if scores:
            minimum_persistence_seconds = self.minimum_persistence_frames / sample_fps
            evaluations: list[
                tuple[float, MotionTrack, dict[str, float], bool, str]
            ] = []
            for candidate_score, candidate_track, candidate_features in scores:
                persistence_ok = (
                    candidate_features["persistence_seconds"]
                    >= minimum_persistence_seconds
                )
                insect_like = (
                    candidate_features["insect_penalty"] >= 0.55
                    and candidate_features["size"] < 0.25
                )
                stationary_foreground = (
                    candidate_features["persistence"] >= 0.4
                    and (
                        (
                            candidate_features["path_length"] < stationary_path_ratio
                            and candidate_features["robust_displacement"]
                            < stationary_displacement_ratio
                        )
                        or (
                            candidate_features["containment_radius"]
                            < stationary_containment_ratio
                            and candidate_features["motion_progress"] < 0.65
                            and candidate_features["robust_displacement"]
                            < stationary_max_displacement_ratio
                        )
                        or (
                            candidate_features["motion_progress"]
                            < stationary_progress_ratio
                            and candidate_features["robust_displacement"]
                            < stationary_max_displacement_ratio
                        )
                    )
                )
                stationary_region = (
                    candidate_features["persistence"] >= 0.4
                    and candidate_features["motion_progress"] < 0.55
                    and candidate_features["robust_displacement"]
                    < stationary_max_displacement_ratio
                    and self._matches_stationary_region(
                        candidate_track.box,
                        stationary_regions,
                    )
                )
                micro_jitter = (
                    candidate_features["median_area_ratio"] < self.micro_area_ratio
                    and candidate_features["net_displacement"]
                    < self.micro_displacement_ratio
                )
                # Duration alone cannot distinguish recurring scene noise from
                # a person or vehicle that remains visible for several
                # seconds.  Only age out a long-running track when its recent
                # path is also contained and oscillatory.  A sustained,
                # directional traversal remains eligible for validation.
                persistent_scene_motion = (
                    candidate_features["persistence_seconds"]
                    > self.maximum_credible_track_seconds
                    and candidate_features["motion_progress"] < 0.45
                    and candidate_features["direction_consistency"] < 0.55
                    and candidate_features["containment_radius"]
                    < max(0.05, stationary_containment_ratio * 2.0)
                )
                candidate_accepted = (
                    candidate_score >= threshold
                    and persistence_ok
                    and not insect_like
                    and not stationary_foreground
                    and not stationary_region
                    and not micro_jitter
                    and not persistent_scene_motion
                )
                candidate_reason = "qualified" if candidate_accepted else (
                    "low_persistence" if not persistence_ok else
                    "persistent_scene_motion" if persistent_scene_motion else
                    "insect_like_motion" if insect_like else
                    "stationary_foreground" if stationary_foreground else
                    "stationary_region" if stationary_region else
                    "micro_jitter" if micro_jitter else
                    "low_score"
                )
                evaluations.append((
                    candidate_score,
                    candidate_track,
                    candidate_features,
                    candidate_accepted,
                    candidate_reason,
                ))
            if is_new_score:
                with score_state.lock:
                    for _candidate_score, candidate_track, _features, _accepted, candidate_reason in evaluations:
                        if candidate_reason in _STATIONARY_REGION_EVIDENCE_REASONS:
                            self._remember_stationary_region(
                                score_state.stationary_regions,
                                candidate_track.box,
                                context.captured_at,
                            )
            accepted_evaluations = [item for item in evaluations if item[3]]
            score, best, features, accepted, reason = max(
                accepted_evaluations or evaluations,
                key=lambda item: item[0],
            )
            with score_state.lock:
                accumulated = score_state.accumulated_scores.get(
                    best.track_id,
                    best.accumulated_score,
                )
                if is_new_score:
                    accumulated += score
                    score_state.accumulated_scores[best.track_id] = accumulated
                    score_state.last_seen[best.track_id] = context.captured_at
                    score_state.last_processed_at = context.captured_at
                    expired = [
                        track_id for track_id, last_seen in score_state.last_seen.items()
                        if context.captured_at - last_seen > 30.0
                    ]
                    for track_id in expired:
                        score_state.last_seen.pop(track_id, None)
                        score_state.accumulated_scores.pop(track_id, None)
            scored = replace(best, score=round(score, 4), accumulated_score=accumulated)
            context.dominant_track = scored
            context.tracked_objects = [scored if item.track_id == scored.track_id else item for item in context.tracked_objects]
        else:
            score = 0.0
            accepted = False
            reason = "no_motion_blobs"
            features = {
                "persistence": 0.0,
                "size": 0.0,
                "direction_consistency": 0.0,
                "speed_consistency": 0.0,
                "fill": 0.0,
                "interior": 0.0,
                "zone_weight": 0.0,
                "insect_penalty": 0.0,
                "persistence_seconds": 0.0,
                "median_area_ratio": 0.0,
                "net_displacement": 0.0,
                "path_length": 0.0,
                "translation": 0.0,
                "raw_translation": 0.0,
                "robust_displacement": 0.0,
                "containment_radius": 0.0,
                "motion_progress": 0.0,
            }
        global_changes = context.debug.values.get("global_change_ratios", [])
        global_change = max(global_changes, default=0.0) if isinstance(global_changes, list) else 0.0
        global_change_threshold = min(
            1.0,
            max(
                0.05,
                float(context.debug.values.get("global_change_threshold", 0.55)),
            ),
        )
        if global_change >= global_change_threshold:
            accepted = False
            score = min(score, threshold * 0.5)
            reason = "global_illumination_change"
        with score_state.lock:
            confirmed_region_count = sum(
                1 for region in score_state.stationary_regions if region.confirmed
            )
        scoring_features: dict[str, Any] = {
            **{key: round(value, 4) for key, value in features.items()},
            "stationary_object_tolerance": stationary_tolerance or "custom",
            "stationary_displacement_threshold": stationary_displacement_ratio,
            "stationary_path_threshold": stationary_path_ratio,
            "stationary_containment_threshold": stationary_containment_ratio,
            "stationary_progress_threshold": stationary_progress_ratio,
            "stationary_max_displacement_threshold": stationary_max_displacement_ratio,
            "stationary_region_count": confirmed_region_count,
            "background_learning_rate": round(
                max(context.debug.values.get("background_learning_rates", [0.0]), default=0.0),
                5,
            ),
            "background_moving_learning_rate": round(
                max(context.debug.values.get("background_moving_learning_rates", [0.0]), default=0.0),
                5,
            ),
            "background_persistent_change_ratio": round(
                max(context.debug.values.get("background_persistent_change_ratios", [0.0]), default=0.0),
                6,
            ),
            "scene_noise": round(scene_noise, 4),
            "scene_mode": "night" if night else "day",
            "adaptive_threshold": round(threshold, 4),
            "global_change": round(global_change, 4),
            "global_change_threshold": round(global_change_threshold, 4),
            "track_count": len(context.tracked_objects),
        }
        context.scoring = MotionScoring(
            accepted=accepted,
            score=round(score, 4),
            threshold=round(threshold, 4),
            reason=reason,
            frame_count=len(context.processed_frame_history),
            features=scoring_features,
        )
        return context

    @staticmethod
    def _track_features(
        track: MotionTrack,
        sample_fps: float,
        credible_displacement_ratio: float,
    ) -> dict[str, float]:
        observations = track.observations[-20:]
        consecutive_started_at = track.consecutive_started_at or max(
            track.first_seen,
            track.last_seen - max(0, track.consecutive_frames - 1) / sample_fps,
        )
        persistence_seconds = max(
            track.last_seen - consecutive_started_at + 1.0 / sample_fps,
            track.consecutive_frames / sample_fps,
        )
        persistence = min(1.0, persistence_seconds / 1.0)
        median_size = float(np.median(track.size_history[-20:])) if track.size_history else 0.0
        size = min(1.0, median_size / 0.012)
        fill = float(np.mean([blob.fill_ratio for blob in observations])) if observations else 0.0
        interior = float(np.mean([not blob.touches_edge for blob in observations])) if observations else 0.0
        zone_overlap = max((blob.zone_overlap for blob in observations), default=0.0)
        zone_weight = 0.65 + min(0.35, zone_overlap * 0.35)
        path = np.asarray(track.path[-20:], dtype=np.float32)
        vectors = np.diff(path, axis=0)
        path_length = float(np.sum(np.linalg.norm(vectors, axis=1))) if len(vectors) else 0.0
        net_displacement = (
            float(np.linalg.norm(path[-1] - path[0]))
            if len(path) > 1
            else 0.0
        )
        if len(path) > 1:
            anchor_count = min(3, max(1, len(path) // 3))
            start_anchor = np.median(path[:anchor_count], axis=0)
            end_anchor = np.median(path[-anchor_count:], axis=0)
            robust_displacement = float(np.linalg.norm(end_anchor - start_anchor))
            median_center = np.median(path, axis=0)
            containment_radius = float(
                np.percentile(np.linalg.norm(path - median_center, axis=1), 90)
            )
        else:
            robust_displacement = 0.0
            containment_radius = 0.0
        motion_progress = min(
            1.0,
            robust_displacement / max(path_length, 1e-6),
        )
        raw_translation = min(1.0, robust_displacement / credible_displacement_ratio)
        translation = raw_translation * (
            0.35 + 0.65 * min(1.0, motion_progress / 0.75)
        )
        median_speed = 0.0
        if len(vectors):
            speeds = np.linalg.norm(vectors, axis=1)
            moving = speeds > 0.001
            if np.any(moving):
                unit = vectors[moving] / speeds[moving, None]
                direction_consistency = float(np.linalg.norm(np.sum(unit, axis=0)) / len(unit))
                median_speed = float(np.median(speeds[moving]))
                deviation = float(np.median(np.abs(speeds[moving] - median_speed))) / max(median_speed, 1e-6)
                speed_consistency = max(0.0, 1.0 - deviation * 2.0)
            else:
                direction_consistency = 0.25
                speed_consistency = 0.5
        else:
            direction_consistency = 0.0
            speed_consistency = 0.0
            median_speed = 0.0
        edge_fraction = 1.0 - interior
        tiny = max(0.0, 1.0 - median_size / 0.003)
        erratic = 1.0 - direction_consistency
        fast = min(1.0, median_speed / 0.12)
        insect_penalty = min(1.0, tiny * 0.45 + erratic * 0.30 + edge_fraction * 0.15 + fast * 0.10)
        return {
            "persistence": persistence,
            "size": size,
            "direction_consistency": direction_consistency,
            "speed_consistency": speed_consistency,
            "fill": fill,
            "interior": interior,
            "zone_weight": zone_weight,
            "insect_penalty": insect_penalty,
            "persistence_seconds": persistence_seconds,
            "median_area_ratio": median_size,
            "net_displacement": net_displacement,
            "path_length": path_length,
            "translation": translation,
            "raw_translation": raw_translation,
            "robust_displacement": robust_displacement,
            "containment_radius": containment_radius,
            "motion_progress": motion_progress,
        }

    @staticmethod
    def _stationary_region_overlap(
        box: tuple[float, float, float, float],
        region_box: tuple[float, float, float, float],
    ) -> tuple[float, float]:
        """Return the IoU and the smaller-to-larger area ratio of two boxes."""
        x1, y1, x2, y2 = box
        rx1, ry1, rx2, ry2 = region_box
        intersection = max(0.0, min(x2, rx2) - max(x1, rx1)) * max(
            0.0,
            min(y2, ry2) - max(y1, ry1),
        )
        area = max(0.0, x2 - x1) * max(0.0, y2 - y1)
        region_area = max(0.0, rx2 - rx1) * max(0.0, ry2 - ry1)
        union = max(1e-9, area + region_area - intersection)
        area_ratio = min(area, region_area) / max(1e-9, area, region_area)
        return intersection / union, area_ratio

    @classmethod
    def _matches_stationary_region(
        cls,
        box: tuple[float, float, float, float],
        regions: list[_StationaryRegion],
    ) -> bool:
        return any(
            cls._stationary_region_overlap(box, region.box)[0]
            >= _STATIONARY_REGION_MIN_IOU
            for region in regions
        )

    @classmethod
    def _remember_stationary_region(
        cls,
        regions: list[_StationaryRegion],
        box: tuple[float, float, float, float],
        observed_at: float,
    ) -> None:
        best: tuple[float, float, _StationaryRegion] | None = None
        for region in regions:
            iou, area_ratio = cls._stationary_region_overlap(box, region.box)
            if iou >= _STATIONARY_REGION_MIN_IOU and (best is None or iou > best[0]):
                best = (iou, area_ratio, region)
        if best is not None:
            _iou, area_ratio, region = best
            if area_ratio >= _STATIONARY_REGION_BLEND_MIN_AREA_RATIO:
                region.box = tuple(
                    old * 0.75 + new * 0.25
                    for old, new in zip(region.box, box)
                )
            # Count each evaluation once, so several tracks or a replayed
            # window cannot confirm a region within a single cycle.
            if observed_at > region.last_seen:
                region.last_seen = observed_at
                region.hits += 1
            return
        added = _StationaryRegion(
            box=box,
            first_seen=observed_at,
            last_seen=observed_at,
        )
        regions.append(added)
        excess = len(regions) - _STATIONARY_REGION_LIMIT
        if excess > 0:
            # Evict the oldest unconfirmed regions first, so a burst of
            # one-off rejections cannot push out a confirmed region. The
            # region just added is never the one evicted, so new evidence
            # still enters a scene whose regions are all confirmed.
            evicted = {
                id(region)
                for region in sorted(
                    (region for region in regions if region is not added),
                    key=lambda region: (region.confirmed, region.last_seen),
                )[:excess]
            }
            regions[:] = [region for region in regions if id(region) not in evicted]


class IlluminationChangeFilterStage:
    """Reject only high-confidence brightness motion with preserved structure.

    EMA operates on luminance, so a moving shadow can resemble a translating
    object.  This stage uses the original downscaled color frames to measure
    chroma change, luminance polarity, and gradient-structure preservation.
    Missing or ambiguous evidence is deliberately fail-open.
    """

    def __init__(
        self,
        stage_id: str,
        *,
        minimum_evidence_frames: int = 2,
        rejection_threshold: float = 0.78,
    ) -> None:
        self._stage_id = stage_id
        self.minimum_evidence_frames = max(1, int(minimum_evidence_frames))
        self.rejection_threshold = min(1.0, max(0.5, float(rejection_threshold)))

    @property
    def stage_id(self) -> str:
        return self._stage_id

    @staticmethod
    def _unit(value: float) -> float:
        return min(1.0, max(0.0, value))

    @staticmethod
    def _cached_gray(color: np.ndarray, cached: np.ndarray | None) -> np.ndarray:
        """Use the analysis gray when it is the unblurred conversion of this frame."""
        if (
            cached is not None
            and cached.ndim == 2
            and cached.dtype == np.uint8
            and cached.shape == color.shape[:2]
        ):
            return cached
        return cv2.cvtColor(color, cv2.COLOR_BGR2GRAY)

    def _windowed_pair_evidence(
        self,
        state: _IlluminationRuntime,
        context: MotionContext,
        luminance: tuple[np.ndarray, ...],
        *,
        evaluate: bool,
    ) -> list[dict[str, float]]:
        """Return pair evidence for every consecutive frame pair in the window.

        Continuous analysis passes only the newest frames, so the stage keeps
        its own bounded per-frame history and computes each pair's evidence at
        most once. Each pair uses the motion mask produced when its newer frame
        was analysed, not a mask recomputed later against an advanced
        background. The window starts at ``history_started_at`` when the caller
        supplies one, otherwise at the first supplied frame. A complete window
        without ``history_started_at`` that starts before the retained history
        replaces it and scores pairs with the masks it carries, so its scores
        can differ slightly (fourth decimal on lighting scenes) from the
        incremental path, which keeps the contemporaneous masks.
        """
        frames = context.frame_history
        masks = context.motion_mask_history
        timestamps = context.frame_timestamps
        raw_start = context.configuration.get("history_started_at")
        window_start = float(timestamps[0] if raw_start is None else raw_start)
        with state.lock:
            history = state.history
            if history and timestamps[0] < history[-1].timestamp and raw_start is None:
                # A complete window that starts before retained history (for
                # example after a replay) replaces it rather than interleaving.
                history.clear()
                state.pair_evidence.clear()
            for index, (timestamp, color) in enumerate(zip(timestamps, frames)):
                mask_index = index - 1
                mask = masks[mask_index] if 0 <= mask_index < len(masks) else None
                gray = luminance[index] if index < len(luminance) else None
                if not history or timestamp > history[-1].timestamp:
                    history.append(_IlluminationFrame(float(timestamp), color, gray, mask))
                elif (
                    timestamp == history[-1].timestamp
                    and history[-1].mask is None
                    and mask is not None
                ):
                    history[-1] = replace(history[-1], mask=mask)
            while history and history[0].timestamp < window_start:
                history.popleft()
            retained = tuple(history)
            for key in [key for key in state.pair_evidence if key[0] < window_start]:
                del state.pair_evidence[key]
            if not evaluate:
                return []
            evidence: list[dict[str, float]] = []
            for previous, current in zip(retained, retained[1:]):
                if current.mask is None:
                    continue
                key = (previous.timestamp, current.timestamp)
                if key not in state.pair_evidence:
                    state.pair_evidence[key] = self._pair_evidence(
                        previous.color,
                        current.color,
                        current.mask,
                        previous.gray,
                        current.gray,
                    )
                pair = state.pair_evidence[key]
                if pair is not None:
                    evidence.append(pair)
            return evidence

    @classmethod
    def _pair_evidence(
        cls,
        previous: np.ndarray,
        current: np.ndarray,
        mask: np.ndarray,
        previous_gray: np.ndarray | None = None,
        current_gray: np.ndarray | None = None,
    ) -> dict[str, float] | None:
        if (
            previous.ndim != 3
            or current.ndim != 3
            or previous.shape != current.shape
            or previous.shape[:2] != mask.shape[:2]
        ):
            return None
        active = mask > 0
        active_count = int(np.count_nonzero(active))
        if active_count < max(64, round(active.size * 0.001)):
            return None
        active_ratio = active_count / active.size
        # Lab is pointwise, so limit it to the active rectangle. Keep Sobel
        # and magnitude on the original image for the same border and rounding.
        x, y, w, h = cv2.boundingRect(active.view(np.uint8))
        region = np.s_[y:y + h, x:x + w]
        local = active[region]
        previous_lab = cv2.cvtColor(previous[region], cv2.COLOR_BGR2LAB)
        current_lab = cv2.cvtColor(current[region], cv2.COLOR_BGR2LAB)
        delta = cv2.subtract(current_lab, previous_lab, dtype=cv2.CV_32F)
        luminance_delta = delta[..., 0][local]
        luminance_change = float(np.mean(np.abs(luminance_delta)))
        if luminance_change < 4.0:
            return None

        a, b = delta[..., 1], delta[..., 2]
        chroma_delta = np.sqrt(a * a + b * b)
        chroma_change = float(np.mean(chroma_delta[local]))
        chroma_ratio = chroma_change / max(1e-6, luminance_change + chroma_change)
        brightness_only = cls._unit(1.0 - chroma_ratio / 0.35)

        # Illumination usually moves pixels predominantly brighter or darker.
        # A physical object crossing a region tends to create both leading and
        # trailing changes, reducing this signed-to-absolute ratio.
        polarity = cls._unit(
            abs(float(np.mean(luminance_delta)))
            / max(1e-6, luminance_change)
        )
        polarity_score = cls._unit((polarity - 0.55) / 0.35)

        previous_gray = cls._cached_gray(previous, previous_gray)
        current_gray = cls._cached_gray(current, current_gray)
        previous_x = cv2.Sobel(previous_gray, cv2.CV_32F, 1, 0, ksize=3)
        previous_y = cv2.Sobel(previous_gray, cv2.CV_32F, 0, 1, ksize=3)
        current_x = cv2.Sobel(current_gray, cv2.CV_32F, 1, 0, ksize=3)
        current_y = cv2.Sobel(current_gray, cv2.CV_32F, 0, 1, ksize=3)
        previous_magnitude = cv2.magnitude(previous_x, previous_y)
        current_magnitude = cv2.magnitude(current_x, current_y)
        textured = active & (previous_magnitude > 12.0) & (current_magnitude > 12.0)
        if int(np.count_nonzero(textured)) < 32:
            structure_preservation = 0.0
        else:
            dot = previous_x * current_x + previous_y * current_y
            denominator = previous_magnitude * current_magnitude
            # Both magnitudes in the textured set exceed 12.
            cosine = dot[textured] / denominator[textured]
            structure_preservation = cls._unit(
                float(np.median(np.clip(cosine, 0.0, 1.0)))
            )
        structure_score = cls._unit((structure_preservation - 0.55) / 0.35)
        illumination_score = (
            brightness_only * 0.40
            + polarity_score * 0.30
            + structure_score * 0.30
        )
        return {
            "score": illumination_score,
            "luminance_change": luminance_change,
            "chroma_change": chroma_change,
            "chroma_ratio": chroma_ratio,
            "brightness_only": brightness_only,
            "polarity": polarity,
            "structure_preservation": structure_preservation,
            "active_ratio": active_ratio,
        }

    def process(self, context: MotionContext) -> MotionContext:
        enabled = bool(context.configuration.get("illumination_filter_enabled", False))
        features = context.scoring.features
        features["illumination_filter_enabled"] = enabled
        features["illumination_filter_threshold"] = round(self.rejection_threshold, 4)
        if not enabled:
            features["illumination_evidence_frames"] = 0
            features["illumination_clear_streak"] = 0
            features["illumination_evidence_available"] = False
            features["illumination_would_reject"] = False
            context.debug.values["illumination_filter_skipped"] = True
            return context

        frames = context.frame_history
        luminance = context.luminance_frame_history
        masks = context.motion_mask_history
        evidence: list[dict[str, float]] = []
        evaluate = context.scoring.accepted
        aligned_gray = len(luminance) == len(frames)
        state = context.runtime.state_for(self.stage_id, _IlluminationRuntime)
        timestamps = context.frame_timestamps
        if len(timestamps) == len(frames) and frames:
            evidence.extend(self._windowed_pair_evidence(
                state,
                context,
                luminance if aligned_gray else (),
                evaluate=evaluate,
            ))
        elif evaluate:
            for index, (previous, current) in enumerate(zip(frames, frames[1:])):
                if index >= len(masks):
                    break
                pair = self._pair_evidence(
                    previous,
                    current,
                    masks[index],
                    luminance[index] if aligned_gray else None,
                    luminance[index + 1] if aligned_gray else None,
                )
                if pair is not None:
                    evidence.append(pair)

        current_color = frames[-1] if frames and frames[-1].ndim == 3 else None
        with state.lock:
            is_new_state = (
                state.last_processed_at is None
                or context.captured_at > state.last_processed_at
            )
            color_background = None
            if (
                evaluate
                and current_color is not None
                and masks
                and state.color_background is not None
                and state.color_background.shape == current_color.shape
            ):
                color_background = np.clip(state.color_background, 0, 255).astype(np.uint8)
            if (
                evaluate
                and current_color is not None
                and masks
                and state.anchor_frame is not None
                and state.anchor_frame.shape == current_color.shape
                and state.anchor_at is not None
                and 0.55 <= context.captured_at - state.anchor_at <= 3.0
            ):
                anchored = self._pair_evidence(
                    state.anchor_frame,
                    current_color,
                    masks[-1],
                )
                if anchored is not None:
                    evidence.append(anchored)
            if is_new_state and current_color is not None and (
                state.anchor_frame is None
                or state.anchor_frame.shape != current_color.shape
                or state.anchor_at is None
                or context.captured_at < state.anchor_at
                or context.captured_at - state.anchor_at >= 0.8
            ):
                state.anchor_frame = current_color.copy()
                state.anchor_at = context.captured_at
        if color_background is not None and current_color is not None:
            background_evidence = self._pair_evidence(
                color_background,
                current_color,
                masks[-1],
            )
            if background_evidence is not None:
                evidence.append(background_evidence)
        if is_new_state and current_color is not None:
            with state.lock:
                current_float = current_color.astype(np.float32, copy=False)
                if (
                    state.color_background is None
                    or state.color_background.shape != current_color.shape
                ):
                    state.color_background = current_float.copy()
                elif masks:
                    active_mask = (masks[-1] > 0).astype(np.uint8)
                    stable_mask = np.logical_not(active_mask).astype(np.uint8)
                    cv2.accumulateWeighted(
                        current_float,
                        state.color_background,
                        0.04,
                        mask=stable_mask,
                    )
                    cv2.accumulateWeighted(
                        current_float,
                        state.color_background,
                        0.001,
                        mask=active_mask,
                    )
        if is_new_state:
            with state.lock:
                state.last_processed_at = context.captured_at

        if not evidence:
            with state.lock:
                if is_new_state and (
                    state.last_evaluated_at is not None
                    and context.captured_at - state.last_evaluated_at > 3.0
                ):
                    state.clear_streak = 0
                clear_streak = state.clear_streak
            features["illumination_evidence_frames"] = 0
            features["illumination_clear_streak"] = clear_streak
            features["illumination_evidence_available"] = False
            features["illumination_would_reject"] = False
            return context

        aggregate = {
            key: float(np.median([sample[key] for sample in evidence]))
            for key in evidence[0]
        }
        score = aggregate["score"]
        area_ratio = float(features.get("median_area_ratio", 0.0) or 0.0)
        displacement = float(features.get("robust_displacement", 0.0) or 0.0)
        motion_progress = float(features.get("motion_progress", 0.0) or 0.0)
        physical_translation_override = bool(
            area_ratio >= 0.02
            and displacement >= 0.18
            and motion_progress >= 0.55
        )
        instantaneous_clear = bool(
            score >= self.rejection_threshold
            and aggregate["brightness_only"] >= 0.75
            and aggregate["polarity"] >= 0.80
            and aggregate["structure_preservation"] >= 0.70
            and not physical_translation_override
        )
        supporting_pairs = sum(
            1
            for sample in evidence
            if sample["score"] >= self.rejection_threshold
            and sample["brightness_only"] >= 0.75
            and sample["polarity"] >= 0.80
            and sample["structure_preservation"] >= 0.70
        )
        with state.lock:
            if is_new_state and (
                state.last_evaluated_at is None
                or context.captured_at < state.last_evaluated_at
                or context.captured_at - state.last_evaluated_at > 3.0
            ):
                state.clear_streak = 0
            if is_new_state:
                if context.scoring.accepted and instantaneous_clear:
                    state.clear_streak += 1
                else:
                    state.clear_streak = 0
                state.last_evaluated_at = context.captured_at
            clear_streak = state.clear_streak
        evidence_support = max(supporting_pairs, clear_streak)
        clear_illumination = bool(
            context.scoring.accepted
            and instantaneous_clear
            and evidence_support >= self.minimum_evidence_frames
        )
        features.update({
            "illumination_evidence_available": True,
            "illumination_evidence_frames": len(evidence),
            "illumination_supporting_frames": evidence_support,
            "illumination_clear_streak": clear_streak,
            "illumination_score": round(score, 4),
            "illumination_luminance_change": round(aggregate["luminance_change"], 4),
            "illumination_chroma_change": round(aggregate["chroma_change"], 4),
            "illumination_chroma_ratio": round(aggregate["chroma_ratio"], 4),
            "illumination_brightness_only": round(aggregate["brightness_only"], 4),
            "illumination_polarity": round(aggregate["polarity"], 4),
            "illumination_structure_preservation": round(
                aggregate["structure_preservation"],
                4,
            ),
            "illumination_active_ratio": round(aggregate["active_ratio"], 6),
            "illumination_physical_translation_override": physical_translation_override,
            "illumination_would_reject": clear_illumination,
        })
        if enabled and clear_illumination:
            features["pre_illumination_reason"] = context.scoring.reason
            context.scoring.accepted = False
            context.scoring.reason = "illumination_change"
        return context


def _build_background(stage_id: str, options: Mapping[str, Any], dependencies: MotionStageDependencies) -> AdaptiveEmaBackgroundStage:
    del dependencies
    return AdaptiveEmaBackgroundStage(
        stage_id,
        learning_rate=float(options.get("learning_rate", 0.025)),
        fast_learning_rate=float(options.get("fast_learning_rate", 0.18)),
        motion_learning_scale=float(options.get("motion_learning_scale", 0.03)),
        stationary_learning_seconds=float(
            options.get("stationary_learning_seconds", 8.0)
        ),
        stationary_learning_rate=float(
            options.get("stationary_learning_rate", 0.05)
        ),
        global_change_ratio=float(options.get("global_change_ratio", 0.55)),
    )


def _build_threshold(stage_id: str, options: Mapping[str, Any], dependencies: MotionStageDependencies) -> AdaptiveStatisticalThresholdStage:
    del dependencies
    return AdaptiveStatisticalThresholdStage(
        stage_id,
        sigma=float(options.get("sigma", 4.0)),
        minimum=float(options.get("minimum", 7.0)),
        maximum=float(options.get("maximum", 72.0)),
        smoothing=float(options.get("smoothing", 0.25)),
    )


def _build_zone_exclusion(
    stage_id: str,
    options: Mapping[str, Any],
    dependencies: MotionStageDependencies,
) -> EmaZoneExclusionStage:
    del options, dependencies
    return EmaZoneExclusionStage(stage_id)


def _build_components(stage_id: str, options: Mapping[str, Any], dependencies: MotionStageDependencies) -> ConnectedComponentBlobStage:
    del dependencies
    return ConnectedComponentBlobStage(stage_id, float(options.get("edge_margin_ratio", 0.06)))


def _build_filter(stage_id: str, options: Mapping[str, Any], dependencies: MotionStageDependencies) -> AdaptiveBlobFilterStage:
    del dependencies
    return AdaptiveBlobFilterStage(
        stage_id,
        minimum_area_ratio=float(options.get("minimum_area_ratio", 0.00025)),
        minimum_fill_ratio=float(options.get("minimum_fill_ratio", 0.12)),
        maximum_aspect_ratio=float(options.get("maximum_aspect_ratio", 12.0)),
        ignored_zone_overlap=float(options.get("ignored_zone_overlap", 0.6)),
    )


def _build_tracker(stage_id: str, options: Mapping[str, Any], dependencies: MotionStageDependencies) -> PersistentCentroidTrackerStage:
    del dependencies
    return PersistentCentroidTrackerStage(
        stage_id,
        maximum_distance=float(options.get("maximum_distance", 0.18)),
        maximum_missed_frames=int(options.get("maximum_missed_frames", 3)),
        maximum_track_age_seconds=float(options.get("maximum_track_age_seconds", 8.0)),
    )


def _build_scorer(stage_id: str, options: Mapping[str, Any], dependencies: MotionStageDependencies) -> AdaptiveMotionScoringStage:
    del dependencies
    return AdaptiveMotionScoringStage(
        stage_id,
        int(options.get("minimum_persistence_frames", 2)),
        stationary_displacement_ratio=(
            float(options["stationary_displacement_ratio"])
            if "stationary_displacement_ratio" in options
            else None
        ),
        stationary_path_ratio=(
            float(options["stationary_path_ratio"])
            if "stationary_path_ratio" in options
            else None
        ),
        micro_area_ratio=float(options.get("micro_area_ratio", 0.001)),
        micro_displacement_ratio=float(
            options.get("micro_displacement_ratio", 0.04)
        ),
        credible_displacement_ratio=float(
            options.get("credible_displacement_ratio", 0.03)
        ),
        maximum_credible_track_seconds=float(
            options.get("maximum_credible_track_seconds", 6.0)
        ),
    )


def _build_illumination_filter(
    stage_id: str,
    options: Mapping[str, Any],
    dependencies: MotionStageDependencies,
) -> IlluminationChangeFilterStage:
    del dependencies
    return IlluminationChangeFilterStage(
        stage_id,
        minimum_evidence_frames=int(options.get("minimum_evidence_frames", 2)),
        rejection_threshold=float(options.get("rejection_threshold", 0.78)),
    )


def register_adaptive_motion_stages(registry: MotionStageRegistry) -> None:
    registry.register(MotionStageRegistration(
        implementation="adaptive_ema_background",
        builder=_build_background,
        requires=frozenset({"processed_frame_history", "runtime"}),
        provides=frozenset({"background_image", "difference_image", "difference_history", "debug"}),
        graph="qualification",
        category="background",
        display_name="Adaptive scene background",
        description="Learns the normal scene while protecting moving regions from immediate absorption.",
        continuous_analysis=True,
        motion_source="adaptive_background",
        options=(
            MotionStageOption("learning_rate", "Normal learning speed", "number", 0.025, minimum=0.0001, maximum=1, advanced=True),
            MotionStageOption("fast_learning_rate", "Scene-change learning speed", "number", 0.18, minimum=0.001, maximum=1, advanced=True),
            MotionStageOption("motion_learning_scale", "Moving-region learning", "number", 0.03, minimum=0, maximum=1, advanced=True),
            MotionStageOption("stationary_learning_seconds", "Stable foreground wait", "number", 8.0, minimum=1, maximum=120, advanced=True),
            MotionStageOption("stationary_learning_rate", "Stable foreground learning", "number", 0.05, minimum=0.0001, maximum=1, advanced=True),
            MotionStageOption("global_change_ratio", "Whole-scene change level", "number", 0.55, minimum=0.05, maximum=1, advanced=True),
        ),
    ))
    registry.register(MotionStageRegistration(
        implementation="adaptive_statistical_threshold",
        builder=_build_threshold,
        requires=frozenset({"difference_history", "runtime"}),
        provides=frozenset({"binary_motion_mask", "threshold_mask_history", "debug"}),
        graph="qualification",
        category="threshold",
        display_name="Scene-adaptive noise threshold",
        description="Continuously adjusts pixel sensitivity for sensor noise and lighting conditions.",
        options=(
            MotionStageOption("sigma", "Noise separation", "number", 4.0, minimum=0.5, maximum=12, advanced=True),
            MotionStageOption("minimum", "Minimum threshold", "number", 7.0, minimum=0, maximum=255, advanced=True),
            MotionStageOption("maximum", "Maximum threshold", "number", 72.0, minimum=1, maximum=255, advanced=True),
            MotionStageOption("smoothing", "Adaptation speed", "number", 0.25, minimum=0.01, maximum=1, advanced=True),
        ),
    ))
    registry.register(MotionStageRegistration(
        implementation="ema_zone_exclusion",
        builder=_build_zone_exclusion,
        requires=frozenset({"threshold_mask_history", "configuration", "runtime"}),
        provides=frozenset({"threshold_mask_history", "binary_motion_mask", "motion_exclusion_mask", "motion_inclusion_mask", "debug"}),
        graph="qualification",
        category="threshold",
        display_name="EMA exclusion zones",
        description="Removes configured nuisance regions before mask cleanup and motion-region extraction.",
    ))
    registry.register(MotionStageRegistration(
        implementation="connected_component_blobs",
        builder=_build_components,
        requires=frozenset({"processed_frame_history", "difference_history", "motion_mask_history", "configuration"}),
        provides=frozenset({"raw_blob_history"}),
        graph="qualification",
        category="blob_extraction",
        display_name="Detailed motion regions",
        description="Measures connected regions, shape, intensity, edges, and configured-zone overlap.",
        options=(MotionStageOption("edge_margin_ratio", "Edge area", "number", 0.06, minimum=0, maximum=0.25, advanced=True),),
    ))
    registry.register(MotionStageRegistration(
        implementation="adaptive_blob_filter",
        builder=_build_filter,
        requires=frozenset({"raw_blob_history"}),
        provides=frozenset({"filtered_blob_history", "blobs", "debug"}),
        graph="qualification",
        category="blob_filtering",
        display_name="Adaptive nuisance filter",
        description="Rejects noise-sized, sparse, extreme, edge, and ignored-zone regions.",
        options=(
            MotionStageOption("minimum_area_ratio", "Base minimum area", "number", 0.00025, minimum=0, maximum=1, advanced=True),
            MotionStageOption("minimum_fill_ratio", "Minimum solidity", "number", 0.12, minimum=0, maximum=1, advanced=True),
            MotionStageOption("maximum_aspect_ratio", "Maximum shape ratio", "number", 12.0, minimum=1, maximum=100, advanced=True),
            MotionStageOption("ignored_zone_overlap", "Ignored-zone overlap", "number", 0.6, minimum=0, maximum=1, advanced=True),
        ),
    ))
    registry.register(MotionStageRegistration(
        implementation="persistent_centroid_tracker",
        builder=_build_tracker,
        requires=frozenset({"filtered_blob_history", "runtime", "configuration"}),
        provides=frozenset({"dominant_track", "tracked_objects", "debug"}),
        graph="qualification",
        category="tracking",
        display_name="Persistent multi-region tracking",
        description="Tracks multiple motion regions over time with stable IDs, velocity, direction, and size history.",
        options=(
            MotionStageOption("maximum_distance", "Maximum match distance", "number", 0.18, minimum=0.01, maximum=1, advanced=True),
            MotionStageOption("maximum_missed_frames", "Allowed missed samples", "integer", 3, minimum=0, maximum=30, advanced=True),
            MotionStageOption("maximum_track_age_seconds", "Track memory", "number", 8.0, minimum=0.5, maximum=60, advanced=True),
        ),
    ))
    registry.register(MotionStageRegistration(
        implementation="adaptive_motion_score",
        builder=_build_scorer,
        requires=frozenset({"tracked_objects", "processed_frame_history"}),
        provides=frozenset({"dominant_track", "tracked_objects", "scoring"}),
        graph="qualification",
        category="scoring",
        display_name="Adaptive credibility score",
        description="Scores persistence, size, direction, velocity, zones, scene noise, and insect-like behavior.",
        options=(
            MotionStageOption("minimum_persistence_frames", "Minimum persistent samples", "integer", 2, minimum=1, maximum=20),
            MotionStageOption("stationary_displacement_ratio", "Minimum position change", "number", 0.01, minimum=0, maximum=0.1, advanced=True),
            MotionStageOption("stationary_path_ratio", "Minimum movement path", "number", 0.025, minimum=0, maximum=0.2, advanced=True),
            MotionStageOption("micro_area_ratio", "Tiny disturbance size", "number", 0.001, minimum=0, maximum=0.1, advanced=True),
            MotionStageOption("micro_displacement_ratio", "Tiny disturbance travel", "number", 0.04, minimum=0, maximum=0.5, advanced=True),
            MotionStageOption("credible_displacement_ratio", "Full movement credit distance", "number", 0.03, minimum=0.0001, maximum=0.5, advanced=True),
            MotionStageOption("maximum_credible_track_seconds", "Maximum single motion age", "number", 6.0, minimum=0.5, maximum=60, advanced=True),
        ),
    ))
    registry.register(MotionStageRegistration(
        implementation="illumination_change_filter",
        builder=_build_illumination_filter,
        requires=frozenset({
            "frame_history",
            "motion_mask_history",
            "scoring",
        }),
        provides=frozenset({"scoring"}),
        graph="qualification",
        category="scoring",
        display_name="Light and shadow filtering",
        description=(
            "Distinguishes brightness movement from physical scene changes using "
            "color, luminance direction, and preserved image structure."
        ),
        options=(
            MotionStageOption(
                "minimum_evidence_frames",
                "Minimum evidence samples",
                "integer",
                2,
                minimum=1,
                maximum=20,
                advanced=True,
            ),
            MotionStageOption(
                "rejection_threshold",
                "Rejection confidence",
                "number",
                0.78,
                minimum=0.5,
                maximum=1.0,
                advanced=True,
            ),
        ),
    ))
