from __future__ import annotations

from collections import Counter
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import logging
import math
import time
from typing import Any, Callable, Protocol

from ..detector import detection_failure
from ..domain_events import IncidentCreated, ObjectDetected
from ..event_store.evidence import EventSnapshotChangedError
from ..evidence_work import EvidenceWorkPreempted, check_evidence_cancellation
from ..object_activity import AttributionMode, ObjectActivityAttributor
from ..motion_correlation import assess_motion_objects, motion_clearly_separate
from .context import Frame
from .recorded_evidence import RecordedRefinement, SamplingFailure
from .scene_evidence import scene_batches, scene_observation


# Every detection provider receives the event time and the durable
# qualification for the decision; providers may ignore the latter.
MotionDetectionProvider = Callable[[datetime, dict[str, Any]], Any]
MotionEvidenceDetectionProvider = Callable[[datetime, dict[str, Any]], Any]
MotionSnapshotWriter = Callable[[Frame, datetime], str]
MotionEventCallback = Callable[[str, dict[str, Any]], None]
MotionObjectSerializer = Callable[[list[dict[str, Any]]], str]
RefinementCoverPromoter = Callable[..., dict[str, Any] | None]


LOGGER = logging.getLogger(__name__)


def _steady_route_region(previous: Any, current: Any) -> bool:
    """Compare a rolling track history with the last actual live look."""
    if not isinstance(previous, list) or not previous or not isinstance(current, list) or not current:
        return False
    anchor = previous[-1]
    for box in (anchor, *current):
        if not (
            isinstance(box, (list, tuple)) and len(box) == 4
            and all(isinstance(edge, (float, int)) for edge in box)
            and 0 <= box[0] < box[2] <= 1 and 0 <= box[1] < box[3] <= 1
        ):
            return False
    # Allow edge jitter up to 0.5% of the image and 5% of the shorter
    # box dimension. Never move the reference on a deferred frame.
    tolerance = min(.005, .05 * min(anchor[2] - anchor[0], anchor[3] - anchor[1]))
    return all(abs(edge - original) <= tolerance for box in current for edge, original in zip(box, anchor))


def _route_origin(
    qualification: dict[str, Any],
) -> tuple[str, int] | None:
    features = qualification.get("features")
    if not isinstance(features, dict):
        return None
    watch = features.get("route_detection_watch")
    if not isinstance(watch, dict):
        return None
    camera_id = str(
        watch.get("origin_camera_id") or watch.get("source_camera_id") or ""
    ).strip()
    try:
        event_id = int(
            watch.get("origin_event_id") or watch.get("source_event_id") or 0
        )
    except (TypeError, ValueError):
        return None
    return (camera_id, event_id) if camera_id and event_id > 0 else None


def _route_confirmation(event_at: datetime, eligible: list[dict[str, Any]]) -> datetime | None:
    """A retry can move an alert back only to the first confirmed sighting."""
    first = None
    for obj in eligible:
        if "temporal_first_confirmed_offset_seconds" in obj:
            offset = obj["temporal_first_confirmed_offset_seconds"]
            if offset is None:
                continue
        else:
            epoch = obj.get("frame_captured_at_epoch")
            if obj.get("decoder_damage"):
                continue
            if not obj.get("frame_timestamp_exact") or not isinstance(epoch, (int, float)) or not math.isfinite(epoch):
                continue
            offset = epoch - event_at.timestamp()
        # Pre-roll can confirm presence at the trigger, never before it.
        if first is None or offset < first:
            first = offset
    return event_at + timedelta(seconds=max(0.0, first)) if first is not None else None


def _empty_recorded_check(result: Any, objects: list[dict[str, Any]]) -> bool:
    """Only a fully sampled absence is independent of this occurrence's policy."""
    if (
        getattr(result, "had_raw_observations", False)
        or getattr(result, "sampling_failure", None)
        or getattr(result, "refinement_pending", False)
        or not getattr(result, "frame_timestamp_exact", False)
        or getattr(result, "frame_source", "") != "recorded_main"
    ):
        return False
    for item in objects:
        if (
            item.get("status") != "scene_observations"
            or item.get("observations")
            or (item.get("coverage") or {}).get("state", "sampled") != "sampled"
        ):
            return False
        for sample in item.get("samples") or ():
            if sample.get("status") != "complete" or sample.get("observations") or sample.get("observation_refs"):
                return False
    return True


def motion_correlated_objects(
    frame: Frame,
    objects: list[dict[str, Any]],
    qualification: dict[str, Any],
    alignment: dict[str, Any] | None = None,
    *,
    depth_attribution_mode: str = "off",
    depth_shadow_maximum_m: float = 10.0,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    return assess_motion_objects(
        objects, qualification, alignment,
        frame_width=frame.shape[1], frame_height=frame.shape[0],
        depth_attribution_mode=depth_attribution_mode,
        depth_shadow_maximum_m=depth_shadow_maximum_m,
    )


def _admit_semantic_rescues(
    frame: Frame,
    objects: list[dict[str, Any]],
    qualification: dict[str, Any],
    alignment: dict[str, Any],
    *,
    stationary_suppressed: Callable[[dict[str, Any]], bool] | None = None,
) -> dict[str, Any]:
    """Reject below-threshold candidates after recording causal context.

    A stationary subject is not rescued unless ``stationary_suppressed`` says
    its label is exempt (a still person, when so configured).

    The configured object confidence is the incident admission floor. Causal
    motion may explain a candidate, but must not override that operator policy.
    """
    candidates = [
        item for item in objects
        if item.get("label") and item.get("semantic_tier") == "rescue_candidate"
    ]
    if not candidates:
        return {
            "policy": "causal_v1",
            "candidate_count": 0,
            "admitted_count": 0,
            "rejected_count": 0,
        }
    correlated, correlation = motion_correlated_objects(
        frame,
        candidates,
        qualification,
        alignment,
        depth_attribution_mode="shadow",
    )
    admitted_ids = {id(item) for item in correlated}
    admitted = 0
    for detected in candidates:
        activity_role = str(detected.get("activity_role") or "indeterminate")
        stationary = activity_role == "scene_context" and (
            stationary_suppressed is None or stationary_suppressed(detected)
        )
        zone_allowed = detected.get("spatial_zone_eligible") is True
        confidence_allowed = bool(detected.get("confidence_eligible") is True)
        qualifying_observations = max(
            0,
            int(detected.get("temporal_incident_observations") or 0),
        )
        required_observations = max(
            1,
            int(detected.get("temporal_required_observations") or 1),
        )
        # Older providers only supplied the in-zone count. A current
        # candidate must also have enough independent ordinary votes.
        votes = detected.get("temporal_confirming_observations", qualifying_observations)
        confirmations_allowed = (
            qualifying_observations >= required_observations
            and type(votes) is int and votes >= required_observations
        )
        eligible = bool(
            confidence_allowed
            and confirmations_allowed
            and id(detected) in admitted_ids
            and zone_allowed
            and not stationary
        )
        detected["semantic_rescue_admitted"] = eligible
        detected["semantic_rescue_policy"] = "causal_v1"
        detected["semantic_previous_policy_admitted"] = True
        detected["semantic_final_admission"] = (
            "rescue" if eligible else "rejected"
        )
        detected["incident_eligible"] = eligible
        detected["temporal_eligible"] = eligible
        reasons = detected.get("incident_ineligible_reasons")
        normalized = (
            [str(value) for value in reasons]
            if isinstance(reasons, list)
            else [str(reasons)] if reasons else []
        )
        normalized = [reason for reason in normalized if reason != "pending_causal_confirmation"]
        if eligible:
            admitted += 1
            detected["incident_ineligible_reasons"] = normalized
            detected["incident_admission_reason"] = "temporal_rescue_with_causal_motion"
        else:
            rejection = (
                "below_confidence_threshold"
                if not confidence_allowed
                else "insufficient_qualifying_confirmations"
                if not confirmations_allowed
                else "stationary_scene_context"
                if stationary
                else "outside_incident_zone"
                if not zone_allowed
                else "low_confidence_without_causal_motion"
            )
            detected["incident_ineligible_reasons"] = list(dict.fromkeys([
                *normalized,
                rejection,
            ]))
            detected["incident_admission_reason"] = rejection
    return {
        "policy": "causal_v1",
        "candidate_count": len(candidates),
        "admitted_count": admitted,
        "rejected_count": len(candidates) - admitted,
        "correlation": correlation,
    }


# Zone outcomes that are final for the box they were evaluated on: the operator
# excluded this class at this place. Scene establishment treats the same reasons
# as ignored, so such a box can never support the incident it would open.
_CATEGORICAL_ZONE_EXCLUSIONS = frozenset({"ignored_zone", "depth_ignore_zone"})


def _categorically_excluded(detected: dict[str, Any]) -> bool:
    """Only trusted ignore matches are final for the object requirement."""
    if (
        detected.get("incident_eligible") is not False
        or detected.get("fast_geometry_untrusted") is True
        or detected.get("frame_geometry_trusted") is False
    ):
        return False
    if detected.get("zone_admission_reason") in _CATEGORICAL_ZONE_EXCLUSIONS:
        return True

    # A weak observation can report below_confidence even inside an ignore
    # zone. Use the same class-filtered spatial matches as scene establishment.
    # Missing a required incident zone alone must remain provisional.
    return detected.get("spatial_zone_eligible") is False and any(
        isinstance(zone, dict) and zone.get("behavior") == "ignore"
        for zone in detected.get("spatial_zone_matches") or []
    )


def _only_distant_parked_vehicles(
    objects: list[dict[str, Any]],
    observations: list[dict[str, Any]],
    qualification: dict[str, Any],
    alignment: dict[str, Any],
) -> bool:
    """An enforced parking decision can disqualify only unrelated adaptive evidence."""
    vehicles = {"car", "truck", "bus", "motorcycle"}
    parked = [item for item in objects if not _categorically_excluded(item)]
    if not parked or not all(
        item.get("label") in vehicles
        and item.get("activity_role") == "scene_context"
        and item.get("activity_admission_reason") == "stationary_scene_context"
        and item.get("incident_eligible") is False
        for item in parked
    ):
        return False

    # Recorded samples have their own activity roles. The live provider copies
    # its single frame before attribution, so only an exact copy can inherit it.
    samples = [item for item in observations if not _categorically_excluded(item)]
    for sample in samples:
        if sample.get("label") in vehicles and sample.get("activity_role") == "scene_context":
            continue
        if not (
            sample.get("activity_role") is None
            and sample.get("frame_source") == "live_fast_path"
            and sample.get("frame_captured_at_epoch") is not None
            and any(
                all(sample.get(k) == item.get(k) for k in (
                    "label", "box", "frame_source", "frame_captured_at_epoch",
                    "detection_frame_width", "detection_frame_height",
                ))
                for item in parked
            )
        ):
            return False
    return motion_clearly_separate([*parked, *samples], qualification, alignment)


def _depth_attribution_summary(objects: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Return bounded, decision-scoped depth diagnostics for motion audits."""
    entries: list[dict[str, Any]] = []
    for detected in objects:
        attribution = detected.get("depth_attribution")
        if not isinstance(attribution, dict):
            continue
        entries.append({
            "label": str(detected.get("label") or ""),
            "box": dict(detected["box"]) if isinstance(detected.get("box"), dict) else None,
            "median_m": attribution.get("median_m"),
            "valid_depth": bool(attribution.get("valid_depth")),
            "near_depth": bool(attribution.get("near_depth")),
            "would_admit": bool(attribution.get("would_admit")),
            "alignment_reliable": bool(attribution.get("alignment_reliable")),
            "spatial_match": bool(attribution.get("spatial_match")),
            "stable_geometry": bool(attribution.get("stable_geometry")),
            "provenance": dict(attribution.get("provenance") or {}),
        })
    if not entries:
        return None
    return {
        "schema_version": 1,
        "evaluated_count": len(entries),
        "valid_depth_count": sum(item["valid_depth"] for item in entries),
        "near_depth_count": sum(item["near_depth"] for item in entries),
        "would_admit_count": sum(item["would_admit"] for item in entries),
        "alignment_reliable_count": sum(item["alignment_reliable"] for item in entries),
        "spatial_match_count": sum(item["spatial_match"] for item in entries),
        "stable_geometry_count": sum(item["stable_geometry"] for item in entries),
        "objects": entries[:12],
        "truncated": len(entries) > 12,
    }


class MotionEventStore(Protocol):
    def add_event(
        self,
        camera_id: str,
        kind: str,
        topic: str = "",
        message: str = "",
        snapshot_path: str = "",
        recording_path: str = "",
        objects_json: str = "[]",
        created_at: str | None = None,
        detection_intent_id: str | None = None,
        route_origin_camera_id: str | None = None,
        route_origin_event_id: int | None = None,
        route_confirmation: datetime | None = None,
        route_result: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        ...

    def add_motion_audit(
        self,
        camera_id: str,
        snapshot_path: str,
        created_at: str,
        mode: str,
        sensitivity: str,
        score: float,
        threshold: float,
        reason: str,
        object_detected: bool | None,
        trigger_count: int,
        features: dict[str, Any],
        category: str = "qualification",
        event_id: int | None = None,
        related_event_id: int | None = None,
        decision_id: str = "",
    ) -> dict[str, Any]:
        ...

    def refine_event_evidence(
        self,
        event_id: int,
        *,
        snapshot_path: str,
        recording_path: str,
        objects_json: str,
        context_only: bool = False,
    ) -> dict[str, Any] | None:
        ...


@dataclass(frozen=True, slots=True)
class MotionDecisionOutcome:
    event_id: int | None
    snapshot_path: str
    object_detected: bool | None
    detected_objects: tuple[dict[str, Any], ...] = ()
    rejection_reason: str = ""
    motion_correlation: dict[str, Any] | None = None
    refinement_pending: bool = False
    processing_timing: dict[str, Any] | None = None
    object_activity: dict[str, Any] | None = None
    depth_attribution: dict[str, Any] | None = None
    cover_promoted: bool = False
    cover_promotion_reason: str = ""
    # A replay can lose the route-admission race after the canonical event was
    # persisted but before its recorded job was admitted. Keep duplicate user
    # side effects suppressed while still allowing that event to own recovery.
    refinement_event_id: int | None = None
    scene_activity_decision_id: str | None = None
    # Recorded sampling paused before an unindexed stage. Nothing was decided
    # or persisted; the durable job resumes from this stage.
    refinement_resume_stage: int | None = None
    refinement_resume_at: float | None = None
    # ``evidence_sampling`` for the pass that follows, if it needs its own.
    refinement_resume_sampling: dict[str, Any] | None = None
    sampled_window: tuple[float, float] | None = None
    sampled_look: dict[str, Any] | None = None
    # Only used before checkpointing. An intentional stop is not a read error.
    retry_recording: bool = True

    def as_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "snapshot_path": self.snapshot_path,
            "object_detected": self.object_detected,
            "rejection_reason": self.rejection_reason,
            "motion_correlation": self.motion_correlation,
            "refinement_pending": self.refinement_pending,
            "processing_timing": self.processing_timing,
            "object_activity": self.object_activity,
            "depth_attribution": self.depth_attribution,
            "cover_promoted": self.cover_promoted,
            "cover_promotion_reason": self.cover_promotion_reason,
            "refinement_event_id": self.refinement_event_id,
            "scene_activity_decision_id": self.scene_activity_decision_id,
        }


def _recorded_subject(item, observations):
    # A representative can move into another zone or onto another frame.
    # Match its original track, including off-cover observations.
    label, model = item["label"], item.get("model_version")
    offset = item.get("temporal_sample_offset_seconds")
    track = next((
        raw.get("scene_track_key") for raw in observations
        if raw.get("label") == label and raw.get("model_version") == model
        and raw.get("box") == item.get("box") and offset is not None
        and raw.get("offset_seconds") == round(offset, 6)
    ), None)
    return label, model, track or item.get("temporal_first_observation_offset_seconds")


def _saved_prefix(event, intent, admitted):
    """Resume only the saved job's own unmodified evidence."""
    if not intent or not isinstance(event, dict):
        return False
    try:
        objects = json.loads(event.get("objects_json") or "[]")
    except (TypeError, ValueError):
        return False
    if not isinstance(objects, list) or not all(isinstance(o, dict) for o in objects):
        return False
    saved = next((i["motion_qualification"] for i in objects
                  if isinstance(i, dict) and isinstance(i.get("motion_qualification"), dict)), {})
    if saved.get("detection_intent_id") != intent or "first_subject_revision" not in saved:
        return False
    revision = event.get("evidence_revision")
    observations = scene_batches(objects)
    admitted["revision"] = revision if revision == saved["first_subject_revision"] else None
    admitted["subjects"] = [_recorded_subject(i, observations) for i in objects
                            if i.get("label") and i.get("alert_eligible") is True]
    return True


class MotionDecisionHandler:
    """Consumes a motion decision and owns downstream event side effects."""

    def __init__(
        self,
        camera_id: str,
        events: MotionEventStore,
        detection_provider: MotionDetectionProvider,
        snapshot_writer: MotionSnapshotWriter,
        object_serializer: MotionObjectSerializer,
        initial_detection_provider: MotionDetectionProvider | None = None,
        initial_evidence_detection_provider: MotionEvidenceDetectionProvider | None = None,
        event_callback: MotionEventCallback | None = None,
        activity_attributor: ObjectActivityAttributor | None = None,
        spatial_alignment: dict[str, Any] | None = None,
        refinement_cover_promoter: RefinementCoverPromoter | None = None,
        route_admission_callback: Callable[[str, str, int], object] | None = None,
        establishment_zone_policy: Callable[[], dict[str, Any]] | None = None,
    ) -> None:
        self.camera_id = camera_id
        self.establishment_zone_policy = establishment_zone_policy
        self._last_route_miss: tuple[tuple, datetime, Any] | None = None
        self.events = events
        self.detection_provider = detection_provider
        self.initial_detection_provider = initial_detection_provider
        self.initial_evidence_detection_provider = initial_evidence_detection_provider
        self.snapshot_writer = snapshot_writer
        self.object_serializer = object_serializer
        self.event_callback = event_callback
        self.activity_attributor = activity_attributor
        self.spatial_alignment = dict(spatial_alignment or {"reliable": True})
        self.refinement_cover_promoter = refinement_cover_promoter
        self.route_admission_callback = route_admission_callback

    def activity_status(self) -> dict[str, Any]:
        if self.activity_attributor is None:
            return {"mode": "off", "evaluated": 0}
        return self.activity_attributor.status()

    def _recover_recorded_event(self, event_id: int, intent_id: str) -> None:
        lookup = getattr(self.events, "get", None)
        if intent_id and self.activity_attributor is not None and callable(lookup):
            event = lookup(event_id)
            if isinstance(event, dict):
                self.recover_recorded_activity(event, intent_id)

    def recover_recorded_activity(self, event: dict[str, Any], intent_id: str) -> None:
        """Replay the verified admission after a failed memory flush or restart.

        Only the original event revision can teach for this intent. The
        event key makes an already applied sighting idempotent.
        """
        if (self.activity_attributor is None or not intent_id
                or event.get("camera_id") != self.camera_id or event.get("detection_intent_id") != intent_id
                or event.get("evidence_revision") != 1):
            return
        batches = json.loads(event["objects_json"])
        accepted = scene_batches([item for item in batches if item.get("recorded_activity_verified") is True])
        if accepted:
            # A delayed route extension can backdate the incident while
            # preserving the original observation time in evidence_at.
            original = datetime.fromisoformat(event.get("evidence_at") or event["created_at"])
            event_at = (original.replace(tzinfo=timezone.utc) if original.tzinfo is None
                        else original.astimezone(timezone.utc))
            self.activity_attributor.learn_recorded(
                accepted, event_key=event_at.isoformat(), observed_at_epoch=event_at.timestamp(),
            )

    def reconfigure_activity_attribution(self, mode: AttributionMode) -> None:
        if self.activity_attributor is not None:
            self.activity_attributor.reconfigure(mode)

    def reconfigure_stationary_tolerance(self, tolerance: str) -> None:
        if self.activity_attributor is not None:
            self.activity_attributor.reconfigure_stationary_tolerance(tolerance)

    def reconfigure_stationary_person_suppression(self, value: str) -> None:
        if self.activity_attributor is not None:
            self.activity_attributor.reconfigure_stationary_person_suppression(value)

    def handle(
        self,
        topic: str,
        message: str,
        event_at: datetime,
        qualification: dict[str, Any],
        *,
        require_eligible_object: bool = False,
        require_motion_correlation: bool = False,
    ) -> MotionDecisionOutcome:
        replay = self._route_replay(qualification, recorded=False)
        if replay is not None:
            return replay
        # Keep the leading and trailing frames of a burst. Between them,
        # sample unchanged motion at most once a second while behind. A
        # recorded handoff remains mandatory for every unsampled frame.
        route_key = None
        features = qualification.get("features") or {}
        backlogged = qualification.pop("route_backlog", False)
        if (
            qualification.get("route_occurrence_id") and qualification.get("trigger_count") == 1
            and qualification.get("trigger_source") == "visual_backup"
            and require_eligible_object and require_motion_correlation
            and not qualification.get("retry_count") and not qualification.get("live_probe")
            and (self.initial_detection_provider or self.initial_evidence_detection_provider)
            and features.get("motion_regions") and features.get("motion_region_track_id")
            and features.get("track_count") == 1
        ):
            route_key = (
                qualification["detection_intent_id"], qualification.get("evidence_lifecycle_generation"),
                qualification.get("evidence_capture_generation"), features.get("motion_region_track_id"),
            )
            if backlogged and self._last_route_miss is not None:
                previous, checked_at, regions = self._last_route_miss
                if (
                    previous == route_key and 0 < (event_at - checked_at).total_seconds() < 1.0
                    and _steady_route_region(regions, features["motion_regions"])
                ):
                    if callable(self.establishment_zone_policy):
                        qualification["establishment_zone_policy"] = self.establishment_zone_policy()
                    return MotionDecisionOutcome(
                        None, "", None, rejection_reason="route_live_deferred", refinement_pending=True,
                    )
        with ExitStack() as cleanup:
            outcome = self._handle_with_provider(
                self.initial_detection_provider or self.detection_provider,
                topic,
                message,
                event_at,
                qualification,
                cleanup=cleanup,
                require_eligible_object=require_eligible_object,
                require_motion_correlation=require_motion_correlation,
                evidence_provider=self.initial_evidence_detection_provider,
            )
        if qualification.get("route_occurrence_id"):
            self._last_route_miss = (
                (route_key, event_at, features["motion_regions"])
                if route_key and outcome.refinement_pending and outcome.event_id is None
                and not qualification.get("raw_observations_present")
                and outcome.object_detected is False and not qualification.get("scene_evidence_present")
                else None
            )
        return outcome

    def refine(
        self,
        topic: str,
        message: str,
        event_at: datetime,
        qualification: dict[str, Any],
        *,
        existing_event_id: int | None,
        require_eligible_object: bool = False,
        require_motion_correlation: bool = False,
    ) -> MotionDecisionOutcome:
        """Run delayed evidence and atomically enrich or create the incident."""
        if existing_event_id is None:
            replay = self._route_replay(qualification, recorded=True)
            if replay is not None:
                return replay
            origin = _route_origin(qualification)
            admitted = getattr(self.events, "route_target_admitted", None)
            if (
                origin is not None
                and callable(admitted)
                and admitted(*origin, self.camera_id, at_or_before=event_at) is True
            ):
                # This check cannot move the start of the incident earlier.
                self._close_route_watch(origin)
                return MotionDecisionOutcome(
                    event_id=None,
                    snapshot_path="",
                    object_detected=False,
                    rejection_reason="route_target_already_admitted",
                )
        with ExitStack() as cleanup:
            return self._handle_with_provider(
                self.detection_provider,
                topic,
                message,
                event_at,
                qualification,
                existing_event_id=existing_event_id,
                recorded_check=True,
                cleanup=cleanup,
                require_eligible_object=require_eligible_object,
                require_motion_correlation=require_motion_correlation,
            )

    def _route_replay(
        self, qualification: dict[str, Any], *, recorded: bool, result: dict[str, Any] | None = None,
    ) -> MotionDecisionOutcome | None:
        occurrence = qualification.get("route_occurrence_id")
        if not occurrence or (origin := _route_origin(qualification)) is None:
            return None
        if result is None:
            lookup = getattr(self.events, "route_occurrence_result", None)
            if callable(lookup):
                result = lookup(self.camera_id, occurrence, recorded, watch_id=qualification.get("detection_intent_id"))
        if not isinstance(result, dict):
            return None
        if result.get("qualification"):
            qualification.update(result["qualification"])
        if result.get("refinement_attempt"):
            qualification["route_refinement_attempt"] = result["refinement_attempt"]
        if result["event_id"] is not None:
            self._close_route_watch(origin)
            if recorded:
                self._recover_recorded_event(result["event_id"], str(qualification.get("detection_intent_id") or ""))
        return MotionDecisionOutcome(
            event_id=result["event_id"], snapshot_path=result["snapshot_path"],
            object_detected=result["object_detected"], rejection_reason=result["rejection_reason"],
            refinement_pending=result["refinement_pending"],
        )

    def _close_route_watch(self, origin: tuple[str, int]) -> None:
        if self.route_admission_callback is None:
            return
        try:
            self.route_admission_callback(self.camera_id, *origin)
        except Exception:
            # The durable event-store admission is authoritative. Runtime
            # watch cleanup can be recovered after restart and must never
            # turn a completed security decision into a retry.
            LOGGER.exception(
                "route target cleanup failed for %s origin=%s/%d", self.camera_id, *origin,
            )

    def _handle_with_provider(
        self,
        provider: MotionDetectionProvider,
        topic: str,
        message: str,
        event_at: datetime,
        qualification: dict[str, Any],
        *,
        cleanup: ExitStack,
        existing_event_id: int | None = None,
        require_eligible_object: bool = False,
        require_motion_correlation: bool = False,
        evidence_provider: MotionEvidenceDetectionProvider | None = None,
        recorded_check: bool = False,
    ) -> MotionDecisionOutcome:
        detection_started = time.monotonic()
        detection_started_epoch = time.time()
        if callable(self.establishment_zone_policy) and not isinstance(qualification.get("establishment_zone_policy"), dict):
            qualification["establishment_zone_policy"] = self.establishment_zone_policy()
        revision_kwargs: dict[str, Any] = {}
        current_event = None
        get_event = getattr(self.events, "get", None)
        if existing_event_id is not None and callable(get_event):
            current_event = get_event(int(existing_event_id))
            if isinstance(current_event, dict) and "evidence_revision" in current_event:
                revision_kwargs["expected_revision"] = int(current_event["evidence_revision"])
        provider_qualification = qualification
        gallery_reservation = None
        gallery_capacity = getattr(type(self.events), "scene_evidence_capacity", None)
        reserve_slots = getattr(self.events, "reserve_scene_evidence_slots", None)

        def release_gallery_reservation() -> None:
            nonlocal gallery_reservation
            reservation = gallery_reservation
            gallery_reservation = None
            if reservation is None:
                return
            release = getattr(self.events, "release_scene_evidence_reservation", None)
            if callable(release):
                release(reservation)

        if callable(gallery_capacity):
            capacity = self.events.scene_evidence_capacity(existing_event_id)
            remaining = max(0, int((capacity or {}).get("remaining") or 0))
            from ..evidence_gallery import MAX_GALLERY_IMAGES
            reserve_count = min(MAX_GALLERY_IMAGES, remaining)
            if callable(reserve_slots) and existing_event_id is not None and reserve_count:
                gallery_reservation = reserve_slots(existing_event_id, reserve_count)
                if gallery_reservation:
                    cleanup.callback(release_gallery_reservation)
                    reserve_count = len(gallery_reservation.get("ids") or [])
            provider_qualification = {**qualification, "evidence_gallery": {
                **(capacity or {}), "remaining": reserve_count,
            }}

        def save_gallery(event_id, images):
            nonlocal gallery_reservation
            finish = getattr(self.events, "finish_scene_evidence_reservation", None)
            if gallery_reservation is not None and callable(finish):
                count = finish(event_id, gallery_reservation, images, self.snapshot_writer)
                gallery_reservation = None
                return count
            return self.events.retain_scene_evidence_images(event_id, images, self.snapshot_writer)

        first = None
        first_result = None
        admitted = {}
        first_qualification = {}

        def apply(result, details, owner, stack, *, initial=False):
            return self._apply_detection(
                result, topic, message, event_at, details, existing_event_id=owner, cleanup=stack,
                recorded_check=recorded_check, require_eligible_object=require_eligible_object,
                require_motion_correlation=require_motion_correlation, detection_started=detection_started,
                detection_started_epoch=detection_started_epoch, revision_kwargs=dict(revision_kwargs),
                save_gallery=save_gallery,
                admitted=admitted, initial=initial,
            )

        def persist_first(result):
            nonlocal first, first_result
            first_result = result
            first_qualification.update(qualification)
            outcome = apply(result, first_qualification, existing_event_id, cleanup, initial=True)
            if outcome.event_id is not None and "revision" in admitted:
                first = outcome
            return first is not None and bool(admitted.get("subjects"))

        # A route receipt or scene verification owns its whole observation
        # window. Only ordinary refinements can commit an early prefix.
        if (recorded_check and not _route_origin(qualification)
                and not any(qualification.get(k) for k in (
                    "cover_only", "scene_discovery", "scene_confirmation", "route_occurrence_id",
                ))):
            # Replaying the same job may read different pixels and never
            # reach the prefix callback again. Recover before sampling.
            intent = qualification.get("detection_intent_id")
            lookup = getattr(self.events, "recorded_event_for_intent", None)
            if existing_event_id is None and intent and callable(lookup):
                current_event = lookup(intent, self.camera_id, event_at.isoformat(), topic, message)
            if (isinstance(current_event, dict) and current_event.get("camera_id") == self.camera_id
                    and _saved_prefix(current_event, intent, admitted)):
                first = MotionDecisionOutcome(current_event["id"], current_event.get("snapshot_path", ""), True)
                if admitted["revision"] is None:
                    return first
            else:
                provider_qualification = RecordedRefinement(provider_qualification, persist_first)
        try:
            provider_result = (evidence_provider or provider)(event_at, provider_qualification)
        except EvidenceWorkPreempted:
            raise
        except Exception:
            if first is None:
                raise
            LOGGER.exception("Secondary sampling failed after admission of event %s", first.event_id)
            qualification.update(first_qualification)
            return first

        if first is None:
            return apply(provider_result, qualification, existing_event_id, cleanup)

        # Never retry an already admitted event or overwrite an intervening edit.
        updated = dict(qualification)
        qualification.update(first_qualification)
        qualification["object_detection_workflow_ms"] = round((time.monotonic() - detection_started) * 1000, 3)
        if getattr(provider_result, "timings_ms", None):
            qualification["object_detection_phases_ms"] = dict(provider_result.timings_ms)
        if provider_result is first_result:
            return first
        revision = admitted["revision"]
        if (revision is None or getattr(provider_result, "frame_source", "") != "recorded_main"
                or not getattr(provider_result, "frame_timestamp_exact", False)):
            if getattr(provider_result, "gallery", None) is not None:
                provider_result.gallery.close()
            return first
        revision_kwargs["expected_revision"] = revision
        try:
            outcome = apply(provider_result, updated, first.event_id, cleanup)
        except EventSnapshotChangedError:
            return first
        if outcome is None or not outcome.object_detected:
            return first
        qualification.update(updated)
        return outcome

    def _apply_detection(
        self, provider_result, topic, message, event_at, qualification, *,
        existing_event_id, cleanup, recorded_check, require_eligible_object,
        require_motion_correlation, detection_started, detection_started_epoch,
        revision_kwargs, save_gallery, admitted, initial,
    ) -> MotionDecisionOutcome | None:
        cover_only = bool(qualification.get("cover_only")) and existing_event_id is not None
        # Route backlog is a transient sampling hint, not event evidence.
        qualification.pop("route_siblings_pending", None)

        gallery = getattr(provider_result, "gallery", None)
        if gallery is not None:
            cleanup.callback(gallery.close)
        check_evidence_cancellation()
        resume_at = getattr(provider_result, "resume_at", None)
        if resume_at is not None:
            return MotionDecisionOutcome(
                event_id=existing_event_id,
                snapshot_path="",
                object_detected=None,
                rejection_reason="refinement_resume_scheduled",
                refinement_resume_stage=int(getattr(provider_result, "resume_stage", 0) or 0),
                refinement_resume_at=float(resume_at),
                sampled_look=getattr(provider_result, "sampled_look", None),
            )
        frame, objects, recording_path = provider_result
        frame_captured_at_epoch = getattr(
            provider_result,
            "frame_captured_at_epoch",
            None,
        )
        if not isinstance(frame_captured_at_epoch, (int, float)) or not math.isfinite(
            float(frame_captured_at_epoch)
        ):
            frame_captured_at_epoch = None
        frame_source = str(getattr(provider_result, "frame_source", "") or "")
        frame_timestamp_exact = bool(
            getattr(provider_result, "frame_timestamp_exact", False)
        )
        if frame_captured_at_epoch is not None:
            for detected in objects:
                if not isinstance(detected, dict) or not detected.get("label"):
                    continue
                if detected.get("snapshot_visible") is False:
                    # Off-cover evidence owns its own timestamp/source. The
                    # representative frame cannot fill in missing provenance.
                    continue
                detected.setdefault(
                    "frame_captured_at_epoch",
                    round(float(frame_captured_at_epoch), 6),
                )
                if frame_source:
                    detected.setdefault("frame_source", frame_source)
                detected.setdefault("frame_timestamp_exact", frame_timestamp_exact)
        processed_at = datetime.now(timezone.utc)
        normalized_event_at = (
            event_at.replace(tzinfo=timezone.utc)
            if event_at.tzinfo is None
            else event_at.astimezone(timezone.utc)
        )
        # Only provider samples can add evidence beyond the representatives.
        # The fallback observations below are copies made before attribution.
        provider_observations = scene_batches(objects)
        observations = provider_observations
        if not any(item.get("status") == "scene_observations" for item in objects):
            observations = [
                observation for detected in objects
                if (observation := scene_observation(
                    detected,
                    captured_at_epoch=detected.get("frame_captured_at_epoch", (
                        None if detected.get("snapshot_visible") is False else frame_captured_at_epoch
                    )),
                    frame_source=str(detected.get("frame_source") or frame_source),
                    recording_path=str(detected.get("recording_path") or (
                        "" if detected.get("snapshot_visible") is False else recording_path
                    )),
                    frame_timestamp_exact=bool(detected.get("frame_timestamp_exact", frame_timestamp_exact)),
                )) is not None
            ]
            objects = [*objects, {"status": "scene_observations", "observations": observations}]
        workflow_ms = round(
            (time.monotonic() - detection_started) * 1000,
            3,
        )
        qualification["object_detection_workflow_ms"] = workflow_ms
        timings = getattr(provider_result, "timings_ms", None)
        if isinstance(timings, dict):
            qualification["object_detection_phases_ms"] = {
                str(key): round(max(0.0, float(value)), 3)
                for key, value in timings.items()
                if isinstance(value, (int, float)) and math.isfinite(float(value))
            }
        received_at_epoch = qualification.get("trigger_received_at_epoch")
        if isinstance(received_at_epoch, (int, float)):
            qualification["decision_queue_wait_ms"] = round(
                max(0.0, (detection_started_epoch - float(received_at_epoch)) * 1000.0),
                3,
            )
        qualification["processed_at"] = processed_at.isoformat()
        qualification["event_processing_delay_seconds"] = round(
            max(0.0, (processed_at - normalized_event_at).total_seconds()),
            3,
        )
        failure = getattr(provider_result, "sampling_failure", None)
        if recorded_check and not failure and any(
            item.get("status") == "scene_observations" and (
                (item.get("coverage") or {}).get("state") == "incomplete"
                or any(sample.get("status") == "failed" for sample in item.get("samples") or ())
            )
            for item in objects
        ):
            # Older providers can report the failed slot only in the
            # acquisition ledger, alongside a displayable representative.
            failure = SamplingFailure.INCOMPLETE
        if failure:
            qualification["recording_sampling_failure"] = getattr(failure, "value", str(failure))
        if getattr(provider_result, "had_raw_observations", False):
            qualification["raw_observations_present"] = True
        sampled_window = getattr(provider_result, "sampled_window", None)
        if sampled_window and (frame_captured_at_epoch is None or not _empty_recorded_check(provider_result, objects)):
            # Capture this before activity attribution or eligibility filters
            # can remove a detection that a sibling would have admitted.
            sampled_window = None
        if frame is None:
            objects = [{"status": "no_recorded_frame"}, *[item for item in objects if item.get("status") == "scene_observations"]]
        processing_timing = {
            "workflow_ms": workflow_ms,
            "decision_queue_wait_ms": qualification.get("decision_queue_wait_ms"),
            "phases_ms": qualification.get("object_detection_phases_ms", {}),
        }

        detection_completed = frame is not None and not detection_failure(objects)
        # A partial window can already support one object. Admitting it would
        # make a retry replay that decision and miss objects in the failed slots.
        if qualification.pop("early_scene_confirmation", False) and (
            failure or not detection_completed or getattr(provider_result, "recording_gap", False)
            or not any(item.get("samples") for item in objects if item.get("status") == "scene_observations")
        ):
            return MotionDecisionOutcome(
                event_id=None, snapshot_path="", object_detected=None,
                rejection_reason=str(failure or SamplingFailure.INCOMPLETE),
                processing_timing=processing_timing, retry_recording=True,
            )
        route_probe = recorded_check and existing_event_id is None and _route_origin(qualification) is not None
        # Retrying a measured hole between verified consecutive cuts adds
        # no evidence. It remains unknown and supplies no negative coverage.
        gap_exhausted = getattr(provider_result, "recording_gap", False) is True and (
            failure == SamplingFailure.GAP or (
                route_probe and failure in (SamplingFailure.NOT_READY, SamplingFailure.INCOMPLETE)
                and (qualification.get("route_refinement_attempt", 0) >= 2
                     or (qualification.get("evidence_sampling") or {}).get("second_look"))
            )
        )
        if recorded_check and existing_event_id is None and require_eligible_object and not detection_completed:
            return MotionDecisionOutcome(
                event_id=None, snapshot_path="", object_detected=None,
                rejection_reason=str(failure or (SamplingFailure.NOT_READY if frame is None else SamplingFailure.INFERENCE)),
                processing_timing=processing_timing,
                retry_recording=not gap_exhausted,
            )
        scene_look = bool(
            (qualification.get("scene_discovery") or qualification.get("scene_confirmation"))
            and not qualification.get("historical")
        )
        recorded = frame_source == "recorded_main" or recorded_check

        # Stopping on positive consensus verifies the observations that were
        # actually made. A partial, damaged or revoked read cannot teach.
        verified_recording = (
            self.activity_attributor is not None and recorded and detection_completed
            and not qualification.get("historical")
            and not getattr(provider_result, "recording_gap", False)
            and (not failure or (
                failure == SamplingFailure.INCOMPLETE
                and getattr(provider_result, "confirmed_early", False) is True
            ))
        )

        def learn_recorded_activity(accepted) -> None:
            if accepted and self.activity_attributor is not None:
                self.activity_attributor.learn_recorded(
                    accepted, event_key=normalized_event_at.isoformat(),
                    observed_at_epoch=normalized_event_at.timestamp(),
                )

        acquisition = None
        if (qualification.get("scene_discovery") or qualification.get("scene_confirmation")) and callable(
            getattr(self.events, "acquire_scene_sample", None)
        ):
            from .scene_acquisition import acquire_detection_result
            acquisition = acquire_detection_result(
                self.events, self.camera_id, normalized_event_at, qualification,
                frame, objects, provider_result, self.snapshot_writer,
            )
            for update in acquisition.get("context_updates") or []:
                self._publish("incident_update", {**update, "reason":"scene_context_acquired"})
            verdict = str((acquisition.get("assessment") or {}).get("status") or "")
            if scene_look:
                self._publish_scene_occupancy(objects, normalized_event_at, verdict, detection_completed)
            if verdict != "supported":
                # A complete quiet look is a valid sighting even though
                # there is no incident to own it.
                if verdict == "unsupported" and verified_recording:
                    learn_recorded_activity(observations)
                return MotionDecisionOutcome(
                    event_id=existing_event_id, snapshot_path=acquisition["snapshot_path"],
                    object_detected=None if failure else False,
                    rejection_reason=str(failure or "scene_activity_" + acquisition["assessment"]["status"]),
                    processing_timing=processing_timing,
                    scene_activity_decision_id=acquisition["decision_id"],
                )
        elif scene_look:
            self._publish_scene_occupancy(objects, normalized_event_at, None, detection_completed)

        incomplete_empty = failure and not observations and not any(item.get("label") for item in objects)
        if existing_event_id is not None and (not detection_completed or incomplete_empty):
            # Refinement is additive. A transient decoder/detector failure must
            # never replace a known-good provisional snapshot or its objects
            # with empty/status-only evidence. Admission is separate: the
            # pending look has now finished, so speech can reach a verdict
            # from the evidence that was kept.
            qualification["refinement_evidence_preserved"] = True
            finish_pending_look = getattr(self.events, "finish_pending_look", None)
            if not cover_only and callable(finish_pending_look):
                finish_pending_look(int(existing_event_id), **revision_kwargs)
            return MotionDecisionOutcome(
                event_id=int(existing_event_id),
                snapshot_path="",
                object_detected=None,
                detected_objects=(),
                rejection_reason=str(failure or "refinement_unavailable_preserved"),
                refinement_pending=False,
                processing_timing=processing_timing,
            )

        activity_summary: dict[str, Any] | None = None
        if (
            self.activity_attributor is not None
            and self.activity_attributor.mode != "off"
        ):
            admissions = self.activity_attributor.admit(
                objects,
                qualification,
                event_key=normalized_event_at.isoformat(),
                observed_at_epoch=normalized_event_at.timestamp(),
                learn=not recorded,
            )
            objects = [admission.stored_observation() for admission in admissions]
            activity_objects = [
                {
                    "label": admission.observation.get("label"),
                    "role": admission.attribution.role.value,
                    "confidence": round(admission.attribution.confidence, 4),
                    "admitted": admission.admitted,
                    "reason": admission.reason,
                }
                for admission in admissions
                if admission.observation.get("label")
            ]
            activity_summary = {
                "mode": self.activity_attributor.mode,
                "observed": len(activity_objects),
                "detector_admitted": sum(
                    admission.detector_eligible for admission in admissions
                    if admission.observation.get("label")
                ),
                "zone_rejected": sum(
                    admission.observation.get("confidence_eligible") is not False
                    and admission.observation.get("zone_eligible") is False
                    for admission in admissions
                    if admission.observation.get("label")
                ),
                "confidence_rejected": sum(
                    admission.observation.get("confidence_eligible") is False
                    for admission in admissions
                    if admission.observation.get("label")
                ),
                "temporal_rejected": sum(
                    admission.observation.get("zone_eligible") is not False
                    and admission.observation.get("temporal_eligible") is False
                    for admission in admissions
                    if admission.observation.get("label")
                ),
                "active": sum(item["role"] == "active" for item in activity_objects),
                "scene_context": sum(
                    item["role"] == "scene_context" for item in activity_objects
                ),
                "indeterminate": sum(
                    item["role"] == "indeterminate" for item in activity_objects
                ),
                "admitted": sum(bool(item["admitted"]) for item in activity_objects),
                "scene_context_suppressed": sum(
                    item["reason"] == "stationary_scene_context"
                    for item in activity_objects
                ),
                "objects": activity_objects,
            }
            qualification["object_activity_attribution"] = activity_summary

        # Keep one calibration for this decision, even if the camera completes
        # an alignment update while the evidence is being assessed.
        alignment = self.spatial_alignment
        if frame is not None:
            rescue_summary = _admit_semantic_rescues(
                frame,
                objects,
                qualification,
                alignment,
                stationary_suppressed=(
                    self.activity_attributor.suppresses_stationary
                    if self.activity_attributor is not None
                    else None
                ),
            )
            rescue_summary["trigger_source"] = str(
                qualification.get("trigger_source") or "unknown"
            )
            qualification["semantic_rescue"] = rescue_summary
            if activity_summary is not None:
                activity_summary["semantic_rescue"] = rescue_summary
                activity_summary["final_admitted"] = sum(
                    bool(item.get("label") and item.get("incident_eligible") is not False)
                    for item in objects
                )
            if self.activity_attributor is not None:
                self.activity_attributor.record_semantic_rescue(
                    source=rescue_summary["trigger_source"],
                    candidates=int(rescue_summary["candidate_count"]),
                    admitted=int(rescue_summary["admitted_count"]),
                    rejected=int(rescue_summary["rejected_count"]),
                )

        eligible_objects = [
            detected
            for detected in objects
            if detected.get("label") and detected.get("incident_eligible") is not False
        ]
        # Persist the evidence policy, not an inferred trigger-source exception.
        # Scene admission replays this same assessment over retained observations.
        qualification["notice_activity_policy"] = {
            "version": 1,
            "require_motion_correlation": bool(require_motion_correlation),
            "alignment": dict(alignment),
        }
        correlation: dict[str, Any] | None = None
        uncorrelated_eligible_objects = 0
        if require_motion_correlation and frame is not None:
            uncorrelated_eligible_objects = len(eligible_objects)
            eligible_objects, correlation = motion_correlated_objects(
                frame,
                eligible_objects,
                qualification,
                alignment,
                depth_attribution_mode="shadow",
            )
            uncorrelated_eligible_objects -= len(eligible_objects)
            qualification["motion_correlation"] = correlation
        scene_objects = [detected for detected in objects if detected.get("label")]
        has_scene_evidence = bool(observations or scene_objects)
        qualification["scene_evidence_present"] = has_scene_evidence
        # A trigger that needs an eligible object may still open an event for a
        # provisionally ineligible one, but not for boxes the zone policy has
        # excluded outright (a parked car in its ignore zone).
        requirement_evidence = any(
            not _categorically_excluded(item)
            for item in (*scene_objects, *observations)
        )
        if (
            existing_event_id is None
            and require_eligible_object
            and require_motion_correlation
            and qualification.get("trigger_source") in {"visual_backup", "active_followup"}
            and _only_distant_parked_vehicles(
                scene_objects, provider_observations, qualification, alignment,
            )
        ):
            requirement_evidence = False
        qualification["object_requirement_evidence_present"] = requirement_evidence
        qualification["alert_eligible"] = bool(eligible_objects)
        for detected in scene_objects:
            detected["alert_eligible"] = detected in eligible_objects
        # Do not publish or write the first result twice. The continuation
        # must add a qualified subject while retaining those already accepted.
        def subject(item):
            return _recorded_subject(item, observations)

        previous = admitted.get("subjects")
        if previous is not None:
            if not Counter(subject(item) for item in eligible_objects) > Counter(previous):
                return None
        depth_attribution = _depth_attribution_summary(objects)
        verification_candidate = bool(qualification.get("suppression_verification_candidate"))
        if qualification.get("borderline_candidate"):
            qualification["rescued_by_object"] = bool(eligible_objects)
            qualification["effective_accepted"] = bool(eligible_objects)
            qualification["would_suppress"] = not bool(eligible_objects)
        if verification_candidate:
            qualification["suppression_verification_rescued"] = bool(eligible_objects)
            qualification["effective_accepted"] = bool(eligible_objects)
            qualification["would_suppress"] = not bool(eligible_objects)

        next_look = getattr(provider_result, "next_look", None)
        if (
            next_look is not None
            and qualification.get("refinement_split_allowed")
            and "evidence_sampling" not in qualification
            and existing_event_id is None
            and require_eligible_object
            and not requirement_evidence
            and route_probe
        ):
            # Sampling stopped at something that opens no incident, such as a
            # parked car, or ran out of time. Later motion of this watch relies
            # on the whole check, so look again once all of it can be read.
            last_offset, ready_at = next_look()
            return MotionDecisionOutcome(
                event_id=None,
                snapshot_path="",
                object_detected=None,
                rejection_reason="refinement_resume_scheduled",
                # Never in the past: freshness counts from here.
                refinement_resume_at=max(time.time(), float(ready_at)),
                refinement_resume_sampling={
                    "minimum_last_offset_seconds": float(last_offset),
                    "second_look": True,
                },
            )

        # An intentional stop on a confirmed subject is a real observation,
        # even when scene establishment rejects it. Retain one receipt for
        # this acquisition. The unseen tail still supplies no empty coverage.
        confirmed_prefix = (
            failure == SamplingFailure.INCOMPLETE
            and getattr(provider_result, "confirmed_early", False) is True
            and any(item.get("temporal_consensus") is True for item in scene_objects)
        )
        if route_probe and confirmed_prefix and requirement_evidence:
            failure = None
            qualification.pop("recording_sampling_failure", None)
            qualification["recording_confirmed_early"] = True

        # A displayable frame can confirm a subject even when some requested
        # samples failed. It cannot establish absence on either kind of probe.
        if recorded_check and failure and existing_event_id is None and not requirement_evidence:
            return MotionDecisionOutcome(
                event_id=None, snapshot_path="", object_detected=None,
                rejection_reason=str(failure), processing_timing=processing_timing,
                retry_recording=not ((route_probe and confirmed_prefix) or gap_exhausted),
            )

        check_evidence_cancellation()
        snapshot_path = acquisition["snapshot_path"] if acquisition else ""
        if frame is not None and acquisition is None:
            snapshot_at = (
                datetime.fromtimestamp(float(frame_captured_at_epoch), timezone.utc)
                if frame_captured_at_epoch is not None
                else event_at
            )
            snapshot_path = self.snapshot_writer(frame, snapshot_at)

        # The requirement decides whether a trigger becomes an event. An event
        # that already exists keeps refining from any scene evidence.
        requirement_met = (
            requirement_evidence if existing_event_id is None else has_scene_evidence
        )
        # A clean, confirmed subject can still be below the alert threshold.
        # Repeating the same adaptive look will stop on the same subject.
        confirmed_context = (
            not cover_only and confirmed_prefix
            and any(item.get("temporal_consensus") is True and not _categorically_excluded(item)
                    for item in scene_objects)
        )
        partial_miss = bool(
            existing_event_id is not None and failure and not eligible_objects and not confirmed_context
        )
        if partial_miss or cover_only or (require_eligible_object and not requirement_met):
            rejection_reason = (
                "object_not_motion_correlated"
                if require_motion_correlation and uncorrelated_eligible_objects > 0
                else "no_eligible_object"
            )
            cover_promoted = False
            cover_promotion_reason = ""
            # This path does not replace the event payload, so retain its
            # observations explicitly after snapshot creation. Normal
            # refinements project them atomically with refine_event_evidence.
            record_scene = getattr(self.events, "record_scene_observations", None)
            if existing_event_id is not None and observations and callable(record_scene):
                retained_observations = [
                    {
                        **observation,
                        **(
                            {"snapshot_path": snapshot_path}
                            if snapshot_path and observation.get("snapshot_visible") is not False
                            and not observation.get("snapshot_path") else {}
                        ),
                    }
                    for observation in observations
                ]
                if partial_miss:
                    # Keep partial observations as context. A failed look
                    # containing only ignored boxes cannot replace the cover
                    # or the visible subject on a confirmed event.
                    record_scene(int(existing_event_id), retained_observations, activity=False)
                else:
                    record_scene(int(existing_event_id), retained_observations)
            if partial_miss:
                qualification["refinement_evidence_preserved"] = True
                finish_pending_look = getattr(self.events, "finish_pending_look", None)
                if not cover_only and callable(finish_pending_look):
                    finish_pending_look(int(existing_event_id), **revision_kwargs)
                rejection_reason = str(failure)
            if (
                not partial_miss and (cover_only or rejection_reason == "object_not_motion_correlated")
                and existing_event_id is not None
                and snapshot_path
                and frame is not None
                and frame_source == "recorded_main"
                and self.refinement_cover_promoter is not None
            ):
                frame_height, frame_width = frame.shape[:2]
                try:
                    promotion_kwargs = dict(revision_kwargs)
                    diagnostics: dict[str, Any] = {}
                    promotion_kwargs["diagnostics"] = diagnostics
                    if cover_only and qualification.get("cover_requirement_lease_owner"):
                        promotion_kwargs["requirement_lease_owner"] = qualification["cover_requirement_lease_owner"]
                    promoted = self.refinement_cover_promoter(
                        int(existing_event_id),
                        snapshot_path=snapshot_path,
                        recording_path=recording_path,
                        captured_at=(
                            float(frame_captured_at_epoch)
                            if frame_captured_at_epoch is not None
                            else normalized_event_at.timestamp()
                        ),
                        frame_width=int(frame_width),
                        frame_height=int(frame_height),
                        cover_objects=[
                            dict(item)
                            for item in objects
                            if isinstance(item, dict) and item.get("label")
                        ],
                        source=frame_source,
                        timestamp_exact=frame_timestamp_exact,
                        **promotion_kwargs,
                    )
                    cover_promoted = promoted is not None
                    cover_promotion_reason = (
                        "compatible_recorded_refinement"
                        if cover_promoted
                        else str(diagnostics.get("reason") or "refinement_cover_not_eligible")
                    )
                except EventSnapshotChangedError as changed:
                    # Newer evidence, another claim or the deadline settled
                    # this cover first. The event keeps the picture it has.
                    cover_promotion_reason = "refinement_cover_superseded"
                    LOGGER.info("refinement cover for %s event %d not used: %s",
                                self.camera_id, int(existing_event_id), changed)
                except Exception:
                    # Presentation enrichment is never allowed to make a
                    # completed security decision retry or fail terminally.
                    cover_promotion_reason = "refinement_cover_promotion_failed"
                    LOGGER.exception(
                        "refinement cover promotion failed for %s event %d",
                        self.camera_id,
                        int(existing_event_id),
                    )
                if cover_promoted:
                    self._publish("incident_update", {
                        "event_id": int(existing_event_id),
                        "camera_id": self.camera_id,
                        "timestamp": normalized_event_at.isoformat(),
                        "updated": True,
                        "reason": "cover_promoted",
                    })
            record_attempt = getattr(self.events, "record_evidence_attempt", None)
            if existing_event_id is not None and callable(record_attempt):
                diagnostic_fields = {
                    "label", "confidence", "box", "incident_eligible", "snapshot_visible",
                    "confidence_eligible", "zone_eligible", "temporal_eligible",
                    "temporal_consensus", "temporal_track_id", "temporal_track_observations",
                    "temporal_first_observation_offset_seconds", "temporal_last_observation_offset_seconds",
                    "motion_correlation", "detection_frame_width", "detection_frame_height",
                    "frame_source", "frame_captured_at_epoch", "frame_timestamp_exact",
                    "frame_reference", "frame_timestamp_uncertainty_seconds",
                }
                record_attempt(int(existing_event_id), {
                    "source": frame_source,
                    "frame_reference": getattr(provider_result, "frame_reference", None),
                    "captured_at_epoch": frame_captured_at_epoch,
                    "snapshot_path": snapshot_path,
                    "objects": [{key: value for key, value in item.items() if key in diagnostic_fields}
                                for item in objects if item.get("label")][:64],
                    "candidate_count": sum(bool(item.get("label")) for item in objects),
                    "motion_correlation": correlation,
                    "security_rejection": rejection_reason,
                    "cover_reason": cover_promotion_reason or "no_compatible_main_evidence",
                    "processing_timing": processing_timing,
                })
            return MotionDecisionOutcome(
                event_id=existing_event_id,
                snapshot_path="" if partial_miss else snapshot_path,
                object_detected=False if detection_completed and not partial_miss else None,
                sampled_window=sampled_window if route_probe and detection_completed else None,
                sampled_look=(
                    getattr(provider_result, "sampled_look", None)
                    if detection_completed and not partial_miss else None
                ),
                detected_objects=tuple(eligible_objects),
                rejection_reason=rejection_reason,
                motion_correlation=correlation,
                refinement_pending=bool(
                    getattr(provider_result, "refinement_pending", False)
                ),
                processing_timing=processing_timing,
                object_activity=activity_summary,
                depth_attribution=depth_attribution,
                cover_promoted=cover_promoted,
                cover_promotion_reason=cover_promotion_reason,
            )

        # Persist the validation result on the original source batch, not
        # its presentation copies. An intent retry may return other pixels.
        stored_objects = [
            {**item, "recorded_activity_verified": True}
            if verified_recording and item.get("status") == "scene_observations" else item
            for item in objects
        ]
        saved_qualification = qualification
        if (initial or previous is not None) and eligible_objects and qualification.get("detection_intent_id"):
            saved_qualification = dict(qualification, first_subject_revision=revision_kwargs.get("expected_revision", 0) + 1)
        stored_objects.append({"status": "motion_qualification", "motion_qualification": saved_qualification})
        if bool(getattr(provider_result, "refinement_pending", False)):
            stored_objects.append({"status": "face_evidence_pending"})
        route_origin = _route_origin(qualification)
        route_admission_duplicate = False
        snapshot_adoption_refused = False
        if recorded:
            check_evidence_cancellation()
        if existing_event_id is None:
            event = self.events.add_event(
                camera_id=self.camera_id,
                kind="motion",
                topic=topic,
                message=message,
                snapshot_path=snapshot_path,
                recording_path=recording_path,
                objects_json=self.object_serializer(stored_objects),
                created_at=event_at.isoformat(),
                detection_intent_id=(
                    str(qualification.get("detection_intent_id") or "") or None
                ),
                route_origin_camera_id=(
                    route_origin[0] if route_origin is not None else None
                ),
                route_origin_event_id=(
                    route_origin[1] if route_origin is not None else None
                ),
                **({"route_result": {
                    "occurrence_id": qualification["route_occurrence_id"], "recorded": recorded_check,
                    "object_detected": has_scene_evidence if detection_completed else None,
                    "sampling_failure": failure,
                    "refinement_attempt": qualification.get("route_refinement_attempt"),
                    "refinement_pending": getattr(provider_result, "refinement_pending", False),
                }} if route_origin and qualification.get("route_occurrence_id") else {}),
                # Provisional scene evidence can open a candidate but cannot
                # move an already admitted incident to an earlier frame.
                **({"route_confirmation": _route_confirmation(normalized_event_at, eligible_objects)} if (
                    route_probe and detection_completed and requirement_evidence and eligible_objects
                ) else {}),
            )
            if event.get("route_occurrence_result"):
                cleanup.close()
                gallery = None
                replay = self._route_replay(
                    qualification, recorded=recorded_check, result=event["route_occurrence_result"],
                )
                if replay is not None:
                    return replay
            event_id = int(event["id"])
            if event.get("snapshot_path") == "":
                snapshot_adoption_refused = bool(snapshot_path)
                snapshot_path = ""
            event_created = bool(event.get("created", True))
            route_admission_duplicate = bool(
                route_origin is not None and not event_created
            )
            current_intent_id = str(
                qualification.get("detection_intent_id") or ""
            ).strip()
            canonical_intent_id = str(
                event.get("canonical_detection_intent_id") or ""
            ).strip()
            route_admission_replay = bool(
                route_admission_duplicate
                # Older jobs have no occurrence key. Current replays already
                # resolved their own receipt above, so this is a sibling.
                and not qualification.get("route_occurrence_id")
                and current_intent_id
                and current_intent_id == canonical_intent_id
            )
        else:
            event_id = int(existing_event_id)
            event_created = False
            if confirmed_context and not eligible_objects:
                revision_kwargs["context_only"] = True
            refined_event = self.events.refine_event_evidence(
                event_id,
                snapshot_path=snapshot_path,
                recording_path=recording_path,
                objects_json=self.object_serializer(stored_objects),
                **revision_kwargs,
            )
            if isinstance(refined_event, dict) and refined_event.get("cover_kept") is True:
                # The event kept the picture that shows its subject, so this
                # frame was not stored and nothing here was seen on that one.
                snapshot_adoption_refused = bool(snapshot_path)
                snapshot_path = ""
            if refined_event is None:
                qualification["refinement_evidence_preserved"] = True
                return MotionDecisionOutcome(
                    event_id=event_id,
                    snapshot_path="",
                    object_detected=None,
                    detected_objects=(),
                    rejection_reason="refinement_unavailable_preserved",
                    refinement_pending=False,
                    processing_timing=processing_timing,
                )
        if route_origin is not None:
            route_admitted = getattr(self.events, "route_event_admitted", None)
            supported = (
                event.get("route_admitted", True) if existing_event_id is None
                else route_admitted(event_id) if callable(route_admitted) else True
            )
            if supported is False:
                # The event is a retained acquisition only. It cannot close
                # the watch, claim this episode, or trigger incident callbacks.
                return MotionDecisionOutcome(
                    event_id=None, snapshot_path=snapshot_path,
                    object_detected=has_scene_evidence if detection_completed and not failure else None,
                    rejection_reason=str(failure or "scene_activity_unsupported"),
                    retry_recording=not gap_exhausted,
                    refinement_pending=bool(getattr(provider_result, "refinement_pending", False)),
                    motion_correlation=correlation, processing_timing=processing_timing,
                )
            self._close_route_watch(route_origin)
        if route_admission_duplicate:
            if event.get("route_start_extended"):
                return MotionDecisionOutcome(
                    event_id=event_id, snapshot_path="", object_detected=True,
                    motion_correlation=correlation, processing_timing=processing_timing,
                )
            return MotionDecisionOutcome(
                # The canonical event belongs to the winning decision. Do not
                # make this alternate job link its episode or audit to it.
                event_id=None,
                snapshot_path="",
                object_detected=False,
                detected_objects=(),
                rejection_reason="route_target_already_admitted",
                motion_correlation=correlation,
                processing_timing=processing_timing,
                object_activity=activity_summary,
                depth_attribution=depth_attribution,
                refinement_pending=bool(
                    route_admission_replay
                    and getattr(provider_result, "refinement_pending", False)
                ),
                refinement_event_id=(event_id if route_admission_replay else None),
            )
        if initial:
            saved = event if existing_event_id is None else refined_event
            admitted["revision"] = (
                saved.get("evidence_revision")
                if isinstance(saved, dict) and (event_created or existing_event_id is not None) else None
            )
            admitted["subjects"] = [subject(item) for item in eligible_objects]
            if existing_event_id is None and not event_created and current_intent_id:
                # add_event echoes the supplied objects even on a duplicate.
                # Only the committed row is authoritative after a restart.
                lookup = getattr(self.events, "get", None)
                if callable(lookup):
                    _saved_prefix(lookup(event_id), current_intent_id, admitted)
        if gallery is not None:
            started = time.monotonic()
            try:
                processing_timing["gallery_saved_images"] = save_gallery(event_id, gallery.images)
            except Exception:
                # The incident is already durable. An optional image failure
                # must not retry admission or turn a successful event into failure.
                LOGGER.warning("additional evidence image persistence failed for event %s", event_id, exc_info=True)
            finally:
                processing_timing["gallery_persist_ms"] = (time.monotonic()-started)*1000
        # Release scarce gallery capacity before invoking notification hooks.
        cleanup.close()
        if self.event_callback and event_created:
            self._publish(
                "incident",
                IncidentCreated(
                    event_id=event_id,
                    camera_id=self.camera_id,
                    timestamp=event_at.isoformat(),
                ).to_payload(),
            )

        detected_objects = [detected for detected in stored_objects if detected.get("label")]
        if self.event_callback and existing_event_id is not None and not detected_objects:
            self._publish("incident_update", {
                "event_id": event_id,
                "camera_id": self.camera_id,
                "updated": True,
                "reason": "evidence_refined",
            })
        if previous is not None:
            remaining = list(previous)
            additional = []
            for item in eligible_objects:
                if subject(item) in remaining:
                    remaining.remove(subject(item))
                else:
                    additional.append(item)
            detected_objects = eligible_objects = additional
        if self.event_callback and detected_objects and (
            existing_event_id is not None or event_created
        ):
            self._publish(
                "object",
                ObjectDetected(
                    event_id=event_id,
                    camera_id=self.camera_id,
                    timestamp=event_at.isoformat(),
                    snapshot_path=snapshot_path,
                    recording_path=recording_path,
                    objects=tuple(detected_objects),
                    incident_objects=tuple(eligible_objects),
                ).to_payload(),
            )
        # The outcome describes this snapshot. Off-frame evidence remains in the
        # durable/event payloads.
        snapshot_objects = tuple(
            detected
            for detected in scene_objects
            if not snapshot_adoption_refused and detected.get("snapshot_visible") is not False
        )
        if existing_event_id is not None or event_created:
            if verified_recording:
                learn_recorded_activity(observations)
        elif recorded:
            self._recover_recorded_event(event_id, current_intent_id)
        return MotionDecisionOutcome(
            event_id=event_id,
            snapshot_path=snapshot_path,
            object_detected=has_scene_evidence if detection_completed else None,
            scene_activity_decision_id=acquisition["decision_id"] if acquisition else None,
            detected_objects=snapshot_objects,
            motion_correlation=correlation,
            refinement_pending=bool(
                getattr(provider_result, "refinement_pending", False)
            ),
            processing_timing=processing_timing,
            object_activity=activity_summary,
            depth_attribution=depth_attribution,
        )

    def record_audit(
        self,
        *,
        event_at: datetime,
        snapshot_path: str,
        mode: str,
        sensitivity: str,
        score: float,
        threshold: float,
        reason: str,
        object_detected: bool | None,
        trigger_count: int,
        features: dict[str, Any],
        category: str = "qualification",
        event_id: int | None = None,
        related_event_id: int | None = None,
        decision_id: str = "",
    ) -> dict[str, Any]:
        audit = self.events.add_motion_audit(
            event_id=event_id,
            related_event_id=related_event_id,
            decision_id=decision_id,
            camera_id=self.camera_id,
            snapshot_path=snapshot_path,
            created_at=event_at.isoformat(),
            mode=mode,
            sensitivity=sensitivity,
            score=score,
            threshold=threshold,
            reason=reason,
            object_detected=object_detected,
            trigger_count=trigger_count,
            features=features,
            category=category,
        )
        if self.event_callback:
            self._publish("motion_audit", audit)
        return audit

    def _publish_scene_occupancy(
        self,
        objects: list[dict[str, Any]],
        observed_at: datetime,
        verdict: str | None,
        detection_completed: bool,
    ) -> None:
        """Report zones on a finished scene sample without opening an incident."""
        from ..zone_occupancy import labeled_zone_observations, scene_look_publishes

        if not scene_look_publishes(verdict, detection_completed=detection_completed):
            return
        self._publish("zone_occupancy_source", {
            "camera_id": self.camera_id,
            "timestamp": observed_at.isoformat(),
            "objects": labeled_zone_observations(objects),
        })

    def _publish(self, event_type: str, payload: dict[str, Any]) -> None:
        if self.event_callback is None:
            return
        try:
            self.event_callback(event_type, payload)
        except Exception:
            LOGGER.exception(
                "post-persistence %s notification failed for camera %s",
                event_type,
                self.camera_id,
            )


class MotionDecisionHandlerFactory:
    def __init__(
        self,
        events: MotionEventStore,
        object_serializer: MotionObjectSerializer,
    ) -> None:
        self.events = events
        self.object_serializer = object_serializer

    def create(
        self,
        camera_id: str,
        detection_provider: MotionDetectionProvider,
        snapshot_writer: MotionSnapshotWriter,
        initial_detection_provider: MotionDetectionProvider | None = None,
        initial_evidence_detection_provider: MotionEvidenceDetectionProvider | None = None,
        event_callback: MotionEventCallback | None = None,
        activity_attributor: ObjectActivityAttributor | None = None,
        spatial_alignment: dict[str, Any] | None = None,
        route_admission_callback: Callable[[str, str, int], object] | None = None,
        establishment_zone_policy: Callable[[], dict[str, Any]] | None = None,
    ) -> MotionDecisionHandler:
        return MotionDecisionHandler(
            camera_id=camera_id,
            events=self.events,
            detection_provider=detection_provider,
            initial_detection_provider=initial_detection_provider,
            initial_evidence_detection_provider=initial_evidence_detection_provider,
            snapshot_writer=snapshot_writer,
            object_serializer=self.object_serializer,
            event_callback=event_callback,
            activity_attributor=activity_attributor,
            spatial_alignment=spatial_alignment,
            route_admission_callback=route_admission_callback,
            establishment_zone_policy=establishment_zone_policy,
            refinement_cover_promoter=getattr(
                self.events,
                "promote_refinement_cover",
                None,
            ),
        )
