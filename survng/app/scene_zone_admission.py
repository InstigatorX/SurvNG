"""Zone interpretation for incident establishment.

Physical activity and alert eligibility stay independent. A zone can keep
activity from opening or prolonging an incident, and it never removes an
observation from an incident that eligible activity already established.
Notification settings are not part of this policy. The detector acceptance
threshold is snapshotted separately so a located box still has to meet it.
"""
from __future__ import annotations

import math
from typing import Any

from .camera_semantics import DETECTOR_FIELD_BASIS, semantic_label_compatible
from .config import CameraConfig, DetectionZone
from .motion_correlation import _aligned_motion_regions, assess_motion_objects
from .scene_activity import _number, evaluate_scene_activity
from .scene_context_memory import known_long_enough, normalized_box, same_subject_label
from .stationary_policy import (
    DEFAULT_PERSON_SUPPRESSION,
    ESTABLISHMENT_SCENE_MEMORY_MIN_KNOWN_SECONDS,
    PERSON_SUPPRESSION_VALUES,
    STATIONARY_EXEMPTABLE_LABELS,
    policy_person_suppression,
    stationary_object_policy,
    stationary_suppression_exempt,
)
from .zones import _point_in_polygon, apply_depth_zone_filters, apply_detection_zones, class_confidence_threshold, zone_geometry_required

ESTABLISHMENT_ZONE_POLICY_VERSION = "establishment_zones_v1"
ESTABLISHMENT_ZONE_POLICY_VERSION_V2 = "establishment_zones_v2"
# A box verifies where a notice occurred. Only boxes this soon after the notice
# date it; a stationary subject seen later is not further activity.
NOTICE_VERIFICATION_SECONDS = 10.0
# Motion the qualifier located, with no detector class that explains it.
MOTION_REGION_EVIDENCE_KIND = "zone_located_motion"

# What an established incident is. An object incident has a qualifying object;
# otherwise a doorbell press, speech or validated motion established it.
INCIDENT_KINDS = ("object", "doorbell", "speech", "motion")
# Supported reasons that rest on no qualifying object.
MOTION_INCIDENT_REASONS = frozenset({"eligible_zone_motion", "measured_motion"})
# Evidence from before zone policies admitted a notice without judging objects;
# such a decision does not say which kind of incident it is.
UNCLASSIFIED_INCIDENT_REASONS = frozenset({"admitted_camera_notice"})
SPEECH_INCIDENT_REASONS = frozenset({"admitted_speech_notice"})
DOORBELL_INCIDENT_REASONS = frozenset({"admitted_doorbell_press"})


def incident_kind(reason: str, evidence: dict[str, Any] | None = None) -> str | None:
    """The kind of incident one supported establishment decision makes.

    It follows from the reason alone (and, for a doorbell press, whether a
    visitor was seen), so stored decisions and SQL filters classify the same
    way. ``event_store.scenes`` mirrors this rule in SQL. ``None`` for a
    pre-zone notice admission, which did not judge objects.
    """
    evidence = evidence if isinstance(evidence, dict) else {}
    if reason in UNCLASSIFIED_INCIDENT_REASONS:
        return None
    if reason in MOTION_INCIDENT_REASONS:
        return "motion"
    if reason in SPEECH_INCIDENT_REASONS:
        return "speech"
    if reason in DOORBELL_INCIDENT_REASONS:
        return "object" if evidence.get("supporting_observation_ids") else "doorbell"
    return "object"


def combined_incident_kind(kinds) -> str | None:
    """One incident's kind from its supported decisions: an object wins, then
    a doorbell press, then speech, then motion. ``None`` when none says."""
    present = set(kinds)
    return next((kind for kind in INCIDENT_KINDS if kind in present), None)
# Double-check of a parked vehicle: seconds of footage after the shaky look
# that may still show the vehicle in its place. 0 turns the check off.
PARKED_DOUBLE_CHECK_CHOICES = (0, 3, 5, 10, 30)
DEFAULT_PARKED_DOUBLE_CHECK_SECONDS = 5
# Time allowed beyond that footage for its later pass to be analysed. When it
# has passed with no clear look, the incident stands.
PARKED_DOUBLE_CHECK_ANALYSIS_GRACE_SECONDS = 3.0
PARKED_DOUBLE_CHECK_WITHDRAWN = "parked_subject_still_at_place"
# Overlap with the remembered box at which a cut box is considered at all;
# the place geometry (_at_place) then decides.
PARKED_DOUBLE_CHECK_MIN_IOU = 0.3


def effective_stationary_presence(camera: CameraConfig, detector_config: Any | None = None) -> str:
    """Resolve a camera inherit to the detector's presence mode."""
    value = getattr(camera, "stationary_subject_presence", "inherit")
    if value == "inherit":
        value = getattr(detector_config, "stationary_subject_presence", "ignore")
    return value if value in {"ignore", "activity"} else "ignore"


def effective_stationary_person_suppression(camera: CameraConfig, detector_config: Any | None = None) -> str:
    """Resolve a camera inherit to the detector's person setting."""
    value = getattr(camera, "stationary_person_suppression", "inherit")
    if value == "inherit":
        value = getattr(detector_config, "stationary_person_suppression", DEFAULT_PERSON_SUPPRESSION)
    return value if value in PERSON_SUPPRESSION_VALUES else DEFAULT_PERSON_SUPPRESSION


def _stationary_suppressible(payload: dict[str, Any], policy: dict[str, Any] | None) -> bool:
    """A scene-context box this snapshot may suppress; an exempt person is not."""
    return not stationary_suppression_exempt(payload.get("label"), policy_person_suppression(policy))


def effective_parked_double_check_seconds(camera: CameraConfig, detector_config: Any | None = None) -> int:
    """Resolve a camera inherit to the detector's double-check time."""
    value = getattr(camera, "parked_double_check_seconds", "inherit")
    if value == "inherit":
        value = getattr(detector_config, "parked_double_check_seconds", DEFAULT_PARKED_DOUBLE_CHECK_SECONDS)
    return _double_check_seconds(value, DEFAULT_PARKED_DOUBLE_CHECK_SECONDS)


def _double_check_seconds(value: Any, default: int) -> int:
    try:
        seconds = int(value)
    except (TypeError, ValueError):
        return default
    return seconds if seconds in PARKED_DOUBLE_CHECK_CHOICES and seconds == value else default


def policy_parked_double_check_seconds(policy: dict[str, Any] | None) -> int:
    """The double-check time a snapshot recorded; a snapshot without one has none."""
    if not isinstance(policy, dict) or "parked_double_check_seconds" not in policy:
        return 0
    return _double_check_seconds(policy.get("parked_double_check_seconds"), 0)


def effective_activity_attribution(camera: CameraConfig, detector_config: Any | None = None) -> str:
    value = getattr(camera, "object_activity_attribution", "inherit")
    if value == "inherit":
        value = getattr(detector_config, "object_activity_attribution", "enforce")
    return value if value in {"off", "shadow", "enforce"} else "enforce"


def stationary_presence_enforced(policy: dict[str, Any] | None) -> bool:
    return bool(
        isinstance(policy, dict)
        and policy.get("stationary_subject_presence") == "ignore"
        and policy.get("object_activity_attribution") == "enforce"
    )


def stationary_presence_shadow(policy: dict[str, Any] | None) -> bool:
    return bool(
        isinstance(policy, dict)
        and policy.get("stationary_subject_presence") == "ignore"
        and policy.get("object_activity_attribution") == "shadow"
    )


def establishment_zone_policy(
    camera: CameraConfig,
    *,
    require_incident_zone: bool | None = None,
    confidence_threshold: float | None = None,
    class_confidence_thresholds: dict[str, float] | None = None,
    detector_config: Any | None = None,
) -> dict[str, Any]:
    """Snapshot the geometry used to admit activity, without alert settings.

    ``notifications_enabled`` is omitted on purpose. Each zone carries its two
    switches: ``behavior`` (whether objects count) and its motion switch
    (``exclude_from_ema`` and ``motion_incidents``: count, detect only or
    ignore), plus its own confidence threshold, so an object
    meets the same threshold here as at detection. The detector acceptance
    threshold is included when the caller has one, so a later replay does not
    borrow whatever threshold is configured then. A snapshot recorded without
    a field keeps its original meaning.
    """
    if require_incident_zone is None:
        require_incident_zone = True if camera.require_incident_zone is None else bool(camera.require_incident_zone)
    zones = []
    for zone in camera.zones:
        zones.append({
            "name": zone.name,
            "enabled": bool(zone.enabled),
            "behavior": zone.behavior,
            "points": [{"x": float(point.x), "y": float(point.y)} for point in zone.points],
            "object_classes": list(zone.object_classes),
            "min_depth_m": zone.min_depth_m,
            "max_depth_m": zone.max_depth_m,
            "exclude_from_ema": bool(zone.exclude_from_ema),
            "motion_incidents": bool(zone.motion_incidents),
            "confidence_threshold": zone.confidence_threshold,
        })
    policy = {
        "version": 1,
        "require_incident_zone": bool(require_incident_zone),
        "zones": zones,
    }
    if confidence_threshold is not None:
        policy["confidence_threshold"] = float(confidence_threshold)
    normalized = _class_thresholds(class_confidence_thresholds)
    if normalized:
        policy["class_confidence_thresholds"] = normalized
    policy["stationary_subject_presence"] = effective_stationary_presence(camera, detector_config)
    policy["object_activity_attribution"] = effective_activity_attribution(camera, detector_config)
    policy["stationary_person_suppression"] = effective_stationary_person_suppression(camera, detector_config)
    policy["parked_double_check_seconds"] = effective_parked_double_check_seconds(camera, detector_config)
    return policy


def _camera_from_policy(policy: dict[str, Any]) -> CameraConfig:
    zones = []
    for raw in policy.get("zones") or []:
        if not isinstance(raw, dict):
            continue
        points = raw.get("points") or []
        zones.append(DetectionZone(
            name=str(raw.get("name") or "zone"),
            enabled=bool(raw.get("enabled", True)),
            behavior=raw.get("behavior") if raw.get("behavior") in {"incident", "ignore", "none"} else "none",
            points=[{"x": float(point["x"]), "y": float(point["y"])} for point in points if isinstance(point, dict) and "x" in point and "y" in point],
            object_classes=[str(item) for item in raw.get("object_classes") or []],
            min_depth_m=raw.get("min_depth_m"),
            max_depth_m=raw.get("max_depth_m"),
            exclude_from_ema=_snapshot_ignores_motion(raw),
            motion_incidents=raw.get("motion_incidents") is not False,
            confidence_threshold=_zone_threshold(raw.get("confidence_threshold")),
        ))
    return CameraConfig(
        id="establishment-policy",
        name="establishment-policy",
        stream_url="rtsp://establishment-policy.invalid/main",
        require_incident_zone=bool(policy.get("require_incident_zone", True)),
        zones=zones,
    )


def _class_thresholds(values: dict[str, float] | None) -> dict[str, float]:
    if not isinstance(values, dict):
        return {}
    normalized = {}
    for key, value in values.items():
        try:
            normalized[str(key).strip().lower()] = float(value)
        except (TypeError, ValueError):
            continue
    return normalized


def _snapshot_ignores_motion(raw: dict[str, Any]) -> bool:
    """Whether a snapshotted zone ignores motion.

    Snapshots taken before zones recorded their motion switch let an Ignore
    zone with no class list block motion, so such a zone keeps that meaning.
    """
    if "exclude_from_ema" in raw:
        return bool(raw.get("exclude_from_ema"))
    return raw.get("behavior") == "ignore" and not any(str(item).strip() for item in raw.get("object_classes") or [])


def _zone_threshold(value: Any) -> float | None:
    try:
        threshold = float(value)
    except (TypeError, ValueError):
        return None
    return threshold if math.isfinite(threshold) and 0.01 <= threshold <= 0.99 else None


def _incident_zone_thresholds(camera: CameraConfig, label: str, point: dict[str, Any] | None) -> list[float | None]:
    """Thresholds of the incident zones that take this class at its foot point.

    ``None`` stands for a zone without its own threshold (it uses the class or
    detector threshold). An empty list means no such zone contains the point.
    """
    if not isinstance(point, dict):
        return []
    try:
        x, y = float(point["x"]), float(point["y"])
    except (KeyError, TypeError, ValueError):
        return []
    lowered = label.lower()
    thresholds = []
    for item in camera.zones:
        classes = {value.strip().lower() for value in item.object_classes if value.strip()}
        if (item.enabled and item.behavior == "incident" and len(item.points) >= 3
                and (not classes or lowered in classes) and _point_in_polygon(x, y, item)):
            thresholds.append(item.confidence_threshold)
    return thresholds


def _admission_confidence(payload: dict[str, Any]) -> float:
    """Real score for admission. A same-track median replaces the frame score."""
    median = payload.get("semantic_median_confidence")
    try:
        if median is not None and math.isfinite(float(median)):
            return float(median)
    except (TypeError, ValueError):
        pass
    try:
        value = float(payload.get("confidence") or 0.0)
    except (TypeError, ValueError):
        return 0.0
    return value if math.isfinite(value) else 0.0


def _confidence_admitted(
    payload: dict[str, Any], policy: dict[str, Any] | None, zone_thresholds: list[float | None] | None = None,
    *, zone_required: bool = False,
) -> bool:
    """True when the score meets the threshold that applies where the object is.

    Inside incident zones that take its class, the lowest of those zones'
    thresholds applies (a zone without its own uses the class or detector
    threshold), as at detection. In full-frame mode the class or detector
    threshold also admits it, as at detection. Elsewhere the class or detector
    threshold applies. A snapshot with neither kind of threshold admits any score.
    """
    zone_values = [value for value in zone_thresholds or [] if value is not None]
    default = None
    if isinstance(policy, dict) and "confidence_threshold" in policy:
        try:
            default = float(policy["confidence_threshold"])
        except (TypeError, ValueError):
            default = None
        if default is not None and not math.isfinite(default):
            default = None
    label = str(payload.get("label") or "")
    base = (
        class_confidence_threshold(label, default, _class_thresholds(policy.get("class_confidence_thresholds")))
        if default is not None else None
    )
    if zone_thresholds:
        uses_base = len(zone_values) < len(zone_thresholds) or not zone_required
        # An unknown base threshold admits any score wherever it applies.
        required = None if uses_base and base is None else min(zone_values + ([base] if uses_base else []))
    else:
        required = base
    if required is None:
        return True
    return _admission_confidence(payload) >= required


def _admits_activity(item: dict[str, Any]) -> bool:
    if item.get("admission_reason") == "stationary_scene_context":
        return False
    return bool(item.get("establishment_eligible")) and item.get("confidence_admitted") is not False


def discovery_requires_confirmation(observations, policy: dict[str, Any] | None, *, frame_width: int = 0, frame_height: int = 0) -> bool:
    """Recorded confirmation is for activity that can still establish an incident.

    The discovery observations themselves stay in the acquisition ledger either
    way. A restricting snapshot with only Ignore-zone or outside-zone boxes does
    not schedule another recorded pass. The next discovery that sees an eligible
    object still includes the preceding discovery instant.
    """
    if not isinstance(policy, dict) or not policy_restricts(policy):
        return True
    if frame_width <= 0 or frame_height <= 0:
        return True
    saw_box = False
    for observation in observations or []:
        if not isinstance(observation, dict):
            continue
        saw_box = True
        # An unaligned substream cannot prove that a subject is excluded.
        # Request main-stream evidence even for an apparent ignore-zone hit.
        payload = observation.get("payload", observation)
        if isinstance(payload, dict) and payload.get("frame_geometry_trusted") is False:
            return True
        if interpret_establishment_observation(
            observation, policy, frame_width=frame_width, frame_height=frame_height,
        )["establishment_eligible"]:
            return True
    return not saw_box


def policy_restricts(policy: dict[str, Any] | None) -> bool:
    """True when some of the frame cannot establish an incident."""
    if not isinstance(policy, dict):
        return False
    zones = [
        zone for zone in policy.get("zones") or []
        if isinstance(zone, dict) and zone.get("enabled", True) and zone.get("behavior") in {"incident", "ignore"}
        and len(zone.get("points") or []) >= 3
    ]
    if any(zone.get("behavior") == "ignore" for zone in zones):
        return True
    return bool(policy.get("require_incident_zone")) and any(zone.get("behavior") == "incident" for zone in zones)


def _frame_size(observation: dict[str, Any], sample: dict[str, Any]) -> tuple[int, int]:
    metadata = sample.get("metadata") or {}
    width = observation.get("detection_frame_width", metadata.get("frame_width", 0))
    height = observation.get("detection_frame_height", metadata.get("frame_height", 0))
    try:
        return int(width), int(height)
    except (TypeError, ValueError):
        return 0, 0


def interpret_establishment_observation(observation: dict[str, Any], policy: dict[str, Any] | None, *, frame_width: int = 0, frame_height: int = 0) -> dict[str, Any]:
    """Spatial zone result for one box. The zone test ignores confidence.

    ``establishment_eligible`` stays spatial so a weak in-zone box can still be
    confirmed. ``confidence_admitted`` is whether that box may open or prolong
    an incident.
    """
    payload = observation.get("payload", observation) if isinstance(observation, dict) else {}
    if not isinstance(payload, dict):
        payload = {}
    identifier = str(observation.get("id") or payload.get("id") or payload.get("observation_key") or "")
    width = frame_width or _frame_size(payload, {})[0]
    height = frame_height or _frame_size(payload, {})[1]
    box = payload.get("box")
    label = str(payload.get("label") or "")
    base = {"observation_id": identifier, "establishment_eligible": False, "reason": "insufficient_spatial_evidence",
            "zones": [], "behaviors": []}
    if not isinstance(policy, dict) or not label or not isinstance(box, dict) or width <= 0 or height <= 0:
        return base
    try:
        camera = _camera_from_policy(policy)
    except (TypeError, ValueError):
        return base
    if payload.get("frame_geometry_trusted") is False:
        if zone_geometry_required(camera, label):
            return base
        # Preserve full-frame admission without assigning speculative zones.
        camera = camera.model_copy(update={"zones": []})
    item = {"label": label, "confidence": 0.99, "box": box}
    if isinstance(payload.get("depth_stats"), dict):
        item["depth_stats"] = payload["depth_stats"]
    apply_detection_zones(camera, [item], width, height, 0.01)
    apply_depth_zone_filters(camera, [item])
    matches = item.get("spatial_zone_matches") or []
    names = [str(zone.get("name")) for zone in matches if isinstance(zone, dict) and zone.get("name")]
    behaviors = [str(zone.get("behavior")) for zone in matches if isinstance(zone, dict)]
    if item.get("depth_zone_filtered") is True:
        reason = "depth_ignore_zone"
        eligible = False
    elif item.get("spatial_zone_eligible") is True:
        reason = "incident_zone" if "incident" in behaviors else "full_frame"
        eligible = True
    elif "ignore" in behaviors:
        reason = "ignored_zone"
        eligible = False
    else:
        # Outside every zone that admits it: an incident zone that does not
        # list its class also leaves it out, in full-frame mode too.
        unlisted = item.get("zone_admission_reason") == "outside_incident_zone"
        reason = "outside_incident_zone" if policy_restricts(policy) or unlisted else "full_frame"
        eligible = reason == "full_frame"
    # The substituted confidence answers only "which zone contains the foot."
    # Opening an incident uses the detection's own score, or the median already
    # computed for this same track, against the threshold that applies there.
    zone_required = bool(policy.get("require_incident_zone")) and any(
        entry.enabled and entry.behavior == "incident" and len(entry.points) >= 3 for entry in camera.zones
    )
    admitted = _confidence_admitted(
        payload, policy, _incident_zone_thresholds(camera, label, item.get("zone_point")),
        zone_required=zone_required,
    )
    admission_reason = "below_confidence" if eligible and not admitted else reason
    role = str(payload.get("activity_role") or "")
    effect = ""
    exempt = role == "scene_context" and not _stationary_suppressible(payload, policy)
    if eligible and role == "scene_context" and not exempt:
        if stationary_presence_enforced(policy):
            effect = "enforce"
            admission_reason = "stationary_scene_context"
        elif stationary_presence_shadow(policy):
            effect = "shadow"
    return {
        "observation_id": identifier,
        "establishment_eligible": eligible,
        "reason": reason,
        "admission_reason": admission_reason,
        "confidence_admitted": admitted,
        "zones": names,
        "behaviors": behaviors,
        "activity_role": role or "indeterminate",
        "stationary_presence": policy.get("stationary_subject_presence") if isinstance(policy, dict) else None,
        "stationary_counterfactual": effect == "shadow",
        "stationary_person_exempt": exempt,
    }


def interpret_motion_region(region, policy: dict[str, Any] | None) -> dict[str, Any]:
    """Spatial zone result for one normalized motion region with no label.

    The region's bottom centre is tested like a detection's foot point. Each
    zone has two switches: whether motion counts (count, detect only or
    ignore) and whether objects count (``behavior``). Only the motion switch
    and the incident-zone requirement decide motion:

    - in a zone that ignores motion (``exclude_from_ema``): ignored, whatever
      else covers the spot;
    - in a Detect only zone (``motion_incidents`` false): it helped find
      objects, but opens no motion incident, whatever else covers the spot;
    - in an incident zone (whatever classes it lists): counts;
    - elsewhere, including Ignore-objects zones: counts unless the camera
      requires an incident zone.
    """
    base = {"region": None, "establishment_eligible": False, "reason": "insufficient_spatial_evidence",
            "zones": [], "behaviors": []}
    try:
        x1, y1, x2, y2 = (float(value) for value in region)
    except (TypeError, ValueError):
        return base
    if not all(math.isfinite(value) for value in (x1, y1, x2, y2)) or not (0 <= x1 < x2 <= 1 and 0 <= y1 < y2 <= 1):
        return base
    base["region"] = [round(value, 5) for value in (x1, y1, x2, y2)]
    if not isinstance(policy, dict):
        return base
    try:
        camera = _camera_from_policy(policy)
    except (TypeError, ValueError):
        return base
    zones = [zone for zone in camera.zones if zone.enabled and len(zone.points) >= 3]
    x, y = (x1 + x2) / 2.0, y2
    matches = [zone for zone in zones if _point_in_polygon(x, y, zone)]
    behaviors = [zone.behavior for zone in matches]
    if any(zone.exclude_from_ema for zone in matches):
        reason, eligible = "motion_ignored_zone", False
    elif any(not zone.motion_incidents for zone in matches):
        reason, eligible = "motion_detect_only_zone", False
    elif "incident" in behaviors:
        reason, eligible = "incident_zone", True
    elif bool(policy.get("require_incident_zone")) and any(zone.behavior == "incident" for zone in zones):
        reason, eligible = "outside_incident_zone", False
    else:
        reason, eligible = "full_frame", True
    return {**base, "establishment_eligible": eligible, "reason": reason,
            "zones": [zone.name for zone in matches], "behaviors": behaviors}


def _notice_motion_regions(notice, policy: dict[str, Any] | None) -> dict[str, Any] | None:
    """Place the qualifier's motion regions, when it recorded any, against the zones.

    Regions are in the motion frame. The alignment snapshotted with the notice
    maps them onto the detection frame; an unverified alignment cannot place
    them, so it establishes nothing.
    """
    features = notice.get("features") if isinstance(notice, dict) else None
    regions = features.get("motion_regions") if isinstance(features, dict) else None
    if not isinstance(regions, list) or not regions:
        return None
    activity_policy = notice.get("activity_policy")
    alignment = dict((activity_policy or {}).get("alignment") or {}) if isinstance(activity_policy, dict) else {}
    reliable = bool(alignment.get("reliable", True))
    if reliable:
        regions = _aligned_motion_regions(regions, alignment)
    interpretations = [interpret_motion_region(region, policy) for region in regions]
    interpretations = [item for item in interpretations if item["region"] is not None]
    return {
        "alignment_reliable": reliable,
        "regions": interpretations,
        "eligible": [item for item in interpretations if reliable and item["establishment_eligible"]],
    }


def _notice_camera_claim(notice, *, semantic_only: bool = False) -> dict[str, Any] | None:
    """The camera's class claim on a notice. ``semantic_only`` skips claims
    read from detector fields, which never make a notice semantic."""
    semantics = notice.get("camera_semantics") if isinstance(notice, dict) else None
    reports = semantics.get("reports") if isinstance(semantics, dict) else None
    for report in reports or []:
        if semantic_only and isinstance(report, dict) and report.get("basis") == DETECTOR_FIELD_BASIS:
            continue
        if isinstance(report, dict) and report.get("category"):
            claim = {"category": str(report["category"])}
            if report.get("reported_class"):
                claim["reported_class"] = str(report["reported_class"])
            return claim
    return None


CAMERA_NOTICE_POLICY_CLASSES = frozenset({"generic_camera", "semantic_camera"})
# The only ineligibility a camera's affirmative semantic claim may stand in for.
SEMANTIC_WAIVABLE_REASONS = frozenset({"temporal_unconfirmed"})


def _camera_notice_policy(notice) -> dict[str, Any] | None:
    """The persisted camera-notice policy, when this notice recorded one.

    Older notices, and manual, speech and adaptive triggers, keep the legacy
    notice behavior unchanged.
    """
    policy = notice.get("camera_admission") if isinstance(notice, dict) else None
    if not isinstance(policy, dict) or policy.get("version") != 1:
        return None
    if policy.get("trigger_class") not in CAMERA_NOTICE_POLICY_CLASSES:
        return None
    return policy


def _camera_notice_object_admission(payload: dict[str, Any], camera_policy: dict[str, Any], notice) -> tuple[bool, str]:
    """May this observation corroborate the camera notice that triggered it?

    Generic motion needs SurvNG's own temporal consensus. An affirmative
    semantic claim is independent confirmation in place of that consensus, but
    only for a compatible, otherwise eligible detection seen near the notice.
    Zone, Ignore-zone, confidence and stationary policy are applied separately.
    """
    if payload.get("auxiliary_detection"):
        return False, "auxiliary_detection"
    if payload.get("confidence_eligible") is False:
        return False, "below_confidence"
    if camera_policy.get("trigger_class") != "semantic_camera":
        if payload.get("temporal_consensus") is not True:
            return False, "temporal_unconfirmed"
        if payload.get("incident_eligible") is False:
            return False, "object_not_incident_eligible"
        return True, "temporal_consensus"
    if not semantic_label_compatible(payload.get("label"), camera_policy.get("compatible_labels") or []):
        return False, "semantic_category_mismatch"
    if payload.get("incident_eligible") is False:
        reasons = payload.get("incident_ineligible_reasons")
        reasons = [str(item) for item in reasons] if isinstance(reasons, list) else [str(reasons)] if reasons else []
        if not reasons or not set(reasons) <= SEMANTIC_WAIVABLE_REASONS:
            return False, "object_not_incident_eligible"
    captured = _number(payload.get("captured_at_epoch", payload.get("frame_captured_at_epoch")))
    noticed = _number((notice or {}).get("epoch"))
    if captured is not None and noticed is not None and abs(captured - noticed) > NOTICE_VERIFICATION_SECONDS:
        return False, "outside_notice_window"
    return True, "semantic_camera_confirmation"


def _unrestricted_admits(payload: dict[str, Any], policy: dict[str, Any] | None) -> bool:
    """Confidence and stationary policy for a full frame, where zones do not apply."""
    if not _confidence_admitted(payload, policy):
        return False
    return not (
        stationary_presence_enforced(policy)
        and str(payload.get("activity_role") or "") == "scene_context"
        and _stationary_suppressible(payload, policy)
    )


def _motion_region_rejection(located: dict[str, Any] | None) -> str | None:
    if not located or not located["alignment_reliable"] or not located["regions"]:
        return None
    reasons = {item["reason"] for item in located["regions"]}
    if reasons <= {"ignored_zone", "motion_ignored_zone", "motion_detect_only_zone"}:
        return "ignored_zone"
    if reasons == {"outside_incident_zone"}:
        return "outside_incident_zone"
    return "ineligible_zone"


def _iter_observations(samples):
    for sample in samples or []:
        if not isinstance(sample, dict):
            continue
        for observation in sample.get("observations") or []:
            if not isinstance(observation, dict):
                continue
            payload = observation.get("payload", observation)
            if not isinstance(payload, dict):
                continue
            width, height = _frame_size(payload, sample)
            identifier = str(observation.get("id") or payload.get("id") or payload.get("observation_key") or "")
            yield identifier, observation, width, height


def _compact_activity(activity: dict[str, Any]) -> dict[str, Any]:
    return {
        "status": activity.get("status"),
        "reason": activity.get("reason"),
        "activity_epoch": activity.get("activity_epoch"),
        "supporting_observation_ids": list(activity.get("supporting_observation_ids") or []),
        "evidence_kind": (activity.get("diagnostics") or {}).get("evidence_kind"),
        "witnesses": [
            {"epoch": witness.get("epoch"), "observation_ids": list(witness.get("observation_ids") or []), "kind": witness.get("kind")}
            for witness in activity.get("witnesses") or []
        ],
    }


def _rejection_reason(interpretations: list[dict[str, Any]]) -> str:
    localized = [item for item in interpretations if (item.get("admission_reason") or item.get("reason")) != "insufficient_spatial_evidence"]
    if not localized:
        return "insufficient_spatial_evidence"
    reasons = {item.get("admission_reason") or item["reason"] for item in localized}
    if reasons == {"stationary_scene_context"}:
        return "stationary_scene_context"
    reasons.discard("stationary_scene_context")
    if not reasons:
        return "stationary_scene_context"
    if reasons <= {"ignored_zone", "depth_ignore_zone"}:
        return "depth_ignore_zone" if reasons == {"depth_ignore_zone"} else "ignored_zone"
    if reasons == {"outside_incident_zone"}:
        return "outside_incident_zone"
    if reasons == {"below_confidence"}:
        return "below_confidence"
    # Ignore-zone witnesses and witnesses outside every incident zone are both
    # ineligible. The headline must not claim that all of the activity was ignored.
    if "below_confidence" in reasons or ("outside_incident_zone" in reasons and ({"ignored_zone", "depth_ignore_zone"} & reasons)):
        return "ineligible_zone"
    if "ignored_zone" in reasons or "depth_ignore_zone" in reasons:
        return "ignored_zone"
    return "outside_incident_zone"


def _zone_summary(reason: str, *, established: bool, notice: bool) -> str:
    if established and notice:
        return "A camera or motion notice was verified by a detection in an eligible zone."
    if established:
        return "Physical activity in an eligible zone established the incident."
    if reason == "insufficient_spatial_evidence":
        return "The notice has no localized detection that can be checked against the configured zones."
    if reason in {"ignored_zone", "depth_ignore_zone"}:
        return "Activity was only in an ignored zone, so it did not establish or prolong an incident."
    if reason == "ineligible_zone":
        return "Activity was not in a zone that can establish an incident."
    if reason == "outside_incident_zone":
        return "Activity was outside the zones that can establish an incident."
    if reason == "below_confidence":
        return "Activity was below the confidence required to establish an incident."
    if reason == "stationary_scene_context":
        return "A stationary object already known at this location did not establish an incident."
    return "Activity was not in a zone that can establish an incident."


def _assign_known_stationary_roles(
    samples,
    memory,
    *,
    event_key: str,
    observed_at_epoch: float | None,
) -> None:
    """A box with no role that sits on a known stationary subject is scene context.

    An explicit role is left alone. The current event does not count as a prior,
    and a snapshot recorded before this policy does not consult the live ledger.
    The subject must also have been known for the minimum known time at the
    event's own time; the policy snapshot does not record the camera's
    tolerance, so the longest minimum applies.
    """
    if memory is None:
        return
    thresholds = stationary_object_policy("balanced")
    for sample in samples or []:
        if not isinstance(sample, dict):
            continue
        camera_id = str(sample.get("camera_id") or "")
        sample_epoch = _number(sample.get("captured_epoch"))
        epoch = float(sample_epoch if observed_at_epoch is None else observed_at_epoch)
        if sample_epoch is not None:
            epoch = max(epoch, sample_epoch)
        # A sample is one frame: its other detections may show that a box is
        # a remembered subject partly hidden, as in live attribution.
        detections = []
        for observation in sample.get("observations") or []:
            if not isinstance(observation, dict):
                continue
            payload = observation.get("payload", observation)
            if not isinstance(payload, dict):
                continue
            label = str(payload.get("label") or "").strip().lower()
            box = normalized_box(payload)
            if label and box is not None:
                detections.append((payload, label, box))
        for index, (payload, label, box) in enumerate(detections):
            if str(payload.get("activity_role") or ""):
                continue
            found = memory.lookup(
                camera_id=camera_id,
                label=label,
                box=box,
                event_key=event_key,
                observed_at_epoch=epoch,
                min_iou=thresholds.scene_memory_min_iou,
                ttl_seconds=thresholds.scene_memory_ttl_seconds,
                occluders=tuple(
                    (other_label, other_box)
                    for other, (_payload, other_label, other_box) in enumerate(detections)
                    if other != index
                ),
            )
            if (
                found is not None
                and found.prior_sightings >= thresholds.scene_memory_min_prior_sightings
                and known_long_enough(
                    found.known_seconds, ESTABLISHMENT_SCENE_MEMORY_MIN_KNOWN_SECONDS,
                )
            ):
                payload["activity_role"] = "scene_context"


# A box that lies this much inside a scene-context subject's box and is at
# least this large a part of it is a part of that parked vehicle: its box
# shortened by snow or rain at the lens, or cut at a light change. Overlap
# alone is not enough: a vehicle that stops in front of a parked one is
# closer to the camera, so its box is larger and reaches outside the place.
STILL_PLACE_MIN_CONTAINED = 0.9
STILL_PLACE_MIN_AREA_FRACTION = 0.4
# A part of the vehicle also keeps at least three of its box's edges, each
# within a tenth of the box's width or height: snow or a light change cuts
# one side. A smaller vehicle in front of a large parked one (a car before a
# truck) shares at most its bottom edge.
STILL_PLACE_MIN_SHARED_EDGES = 3
STILL_PLACE_EDGE_TOLERANCE = 0.1
# The parked subject must be at the same place before the box and after it,
# by the memory's own match: a vehicle leaving in steps is not.
STILL_PLACE_SAME_PLACE_IOU = 0.72
STILL_PLACE_ROLE_SOURCE = "later_still_subject_at_place"


def _sample_box(payload: dict[str, Any], sample: dict[str, Any]) -> tuple[float, float, float, float] | None:
    width, height = _frame_size(payload, sample)
    box = payload.get("box")
    try:
        if not isinstance(box, dict) or float(width) <= 0 or float(height) <= 0:
            return None
        values = (float(box["x1"]) / float(width), float(box["y1"]) / float(height),
                  float(box["x2"]) / float(width), float(box["y2"]) / float(height))
    except (KeyError, TypeError, ValueError):
        return None
    if not all(math.isfinite(value) for value in values) or values[2] <= values[0] or values[3] <= values[1]:
        return None
    return values


def _on_place(box: tuple[float, float, float, float], place: tuple[float, float, float, float]) -> bool:
    width = min(box[2], place[2]) - max(box[0], place[0])
    height = min(box[3], place[3]) - max(box[1], place[1])
    if width <= 0 or height <= 0:
        return False
    overlap = width * height
    area = (box[2] - box[0]) * (box[3] - box[1])
    place_area = (place[2] - place[0]) * (place[3] - place[1])
    place_width, place_height = place[2] - place[0], place[3] - place[1]
    shared = sum((
        abs(box[0] - place[0]) <= STILL_PLACE_EDGE_TOLERANCE * place_width,
        abs(box[2] - place[2]) <= STILL_PLACE_EDGE_TOLERANCE * place_width,
        abs(box[1] - place[1]) <= STILL_PLACE_EDGE_TOLERANCE * place_height,
        abs(box[3] - place[3]) <= STILL_PLACE_EDGE_TOLERANCE * place_height,
    ))
    if shared < STILL_PLACE_MIN_SHARED_EDGES:
        return False
    return overlap / area >= STILL_PLACE_MIN_CONTAINED and area / place_area >= STILL_PLACE_MIN_AREA_FRACTION


def _iou(box: tuple[float, float, float, float], other: tuple[float, float, float, float]) -> float:
    width = min(box[2], other[2]) - max(box[0], other[0])
    height = min(box[3], other[3]) - max(box[1], other[1])
    if width <= 0 or height <= 0:
        return 0.0
    overlap = width * height
    union = (box[2] - box[0]) * (box[3] - box[1]) + (other[2] - other[0]) * (other[3] - other[1]) - overlap
    return overlap / union if union > 0 else 0.0


def _overlaps(box: tuple[float, float, float, float], place: tuple[float, float, float, float]) -> bool:
    return min(box[2], place[2]) > max(box[0], place[0]) and min(box[3], place[3]) > max(box[1], place[1])


def _moves_on_its_own(payload: dict[str, Any]) -> bool:
    evidence = payload.get("activity_evidence")
    evidence = evidence if isinstance(evidence, dict) else {}
    return bool(
        evidence.get("credible_movement") is True
        or evidence.get("zone_entry") is True
        or payload.get("temporal_zone_entry") is True
        or evidence.get("robust_new_appearance") is True
        or payload.get("temporal_robust_new_appearance") is True
    )


def _still_subject_places(samples, policy: dict[str, Any] | None) -> dict[str, list[tuple[float, str, str, tuple]]]:
    """Places of suppressible scene-context subjects, by camera, with their times."""
    places: dict[str, list[tuple[float, str, str, tuple]]] = {}
    for sample in samples or []:
        if not isinstance(sample, dict) or sample.get("status") != "complete":
            continue
        captured = _number(sample.get("captured_epoch"))
        if captured is None:
            continue
        for observation in sample.get("observations") or []:
            payload = observation.get("payload", observation) if isinstance(observation, dict) else None
            if not isinstance(payload, dict) or str(payload.get("activity_role") or "") != "scene_context":
                continue
            if not _stationary_suppressible(payload, policy) or _moves_on_its_own(payload):
                continue
            box = _sample_box(payload, sample)
            label = str(payload.get("label") or "").strip().lower()
            if box is not None and label:
                places.setdefault(str(sample.get("camera_id") or ""), []).append(
                    (captured, label, str(observation.get("id") or payload.get("id") or ""), box))
    return places


def _with_still_place_roles(samples, policy: dict[str, Any] | None):
    """Treat an undecided box that is part of a parked subject as that subject.

    A light change can split a parked car's track, and one jumping end frame
    then keeps the short track undecided (the departure guard); snow at the
    lens shortens its box until the memory no longer matches it. Either box
    is the remembered subject when the same subject is seen still, as scene
    context, at the same place in an earlier and a later frame of the same
    decision: a subject that was leaving could not be. The box must lie
    inside the subject's and keep at least three of its edges.

    A box keeps its own role when it moves credibly, enters a zone or appears
    robustly as new; when, in its own frame, it overlaps a scene-context
    subject without lying inside it (another vehicle beside or in front of
    the parked one; a box nested inside is the detector boxing the same
    vehicle twice); or when its track is seen so in any frame of the decision.

    Returns copies of the samples, so stored observations keep the role they
    were stamped with, and the identifiers whose role was taken from the place.
    """
    places = _still_subject_places(samples, policy)
    if not places:
        return samples, []

    def beside_place(sample, box, label, own_id) -> bool:
        captured = _number(sample.get("captured_epoch"))
        return any(
            when == captured and place_id != own_id
            and same_subject_label(place_label, label)
            and _overlaps(box, place) and not _on_place(box, place)
            for when, place_label, place_id, place in places.get(str(sample.get("camera_id") or ""), [])
        )

    # Tracks seen overlapping a scene-context subject without lying inside it.
    # "Inside" is _on_place, edges included, so a box nested in the subject
    # that keeps fewer than three of its edges (snow cutting a corner, the
    # detector boxing half the vehicle) also counts as another vehicle here,
    # with its whole track. That errs towards raising an incident.
    beside_tracks: set[str] = set()
    for sample in samples or []:
        if not isinstance(sample, dict) or sample.get("status") != "complete":
            continue
        for observation in sample.get("observations") or []:
            payload = observation.get("payload", observation) if isinstance(observation, dict) else None
            if not isinstance(payload, dict) or not payload.get("scene_track_key"):
                continue
            box = _sample_box(payload, sample)
            label = str(payload.get("label") or "").strip().lower()
            own_id = str(observation.get("id") or payload.get("id") or "")
            if box is not None and label and str(payload.get("activity_role") or "") != "scene_context" \
                    and beside_place(sample, box, label, own_id):
                beside_tracks.add(str(payload["scene_track_key"]))
    promoted: list[str] = []
    result = []
    for sample in samples or []:
        if not isinstance(sample, dict) or sample.get("status") != "complete":
            result.append(sample)
            continue
        captured = _number(sample.get("captured_epoch"))
        camera_places = places.get(str(sample.get("camera_id") or ""), [])
        # A later sighting of the subject still at the place it held before.
        later = [
            item for item in camera_places
            if captured is not None and item[0] > captured and any(
                earlier[0] < captured and same_subject_label(earlier[1], item[1])
                and _iou(earlier[3], item[3]) >= STILL_PLACE_SAME_PLACE_IOU
                for earlier in camera_places
            )
        ]
        if not later:
            result.append(sample)
            continue
        observations = []
        changed = False
        for observation in sample.get("observations") or []:
            payload = observation.get("payload", observation) if isinstance(observation, dict) else None
            label = str(payload.get("label") or "").strip().lower() if isinstance(payload, dict) else ""
            if (
                not isinstance(payload, dict)
                or not label
                or str(payload.get("activity_role") or "") not in {"", "indeterminate"}
                or not _stationary_suppressible({**payload, "activity_role": "scene_context"}, policy)
                or _moves_on_its_own(payload)
            ):
                observations.append(observation)
                continue
            box = _sample_box(payload, sample)
            own_id = str(observation.get("id") or payload.get("id") or "")
            if (
                box is None
                or str(payload.get("scene_track_key") or "") in beside_tracks
                or beside_place(sample, box, label, own_id)
            ) or not any(
                same_subject_label(place_label, label) and _on_place(box, place)
                for _, place_label, _, place in later
            ):
                observations.append(observation)
                continue
            updated = {**payload, "activity_role": "scene_context", "activity_role_source": STILL_PLACE_ROLE_SOURCE}
            observations.append({**observation, "payload": updated} if "payload" in observation else updated)
            identifier = str(observation.get("id") or payload.get("id") or payload.get("observation_key") or "")
            if identifier:
                promoted.append(identifier)
            changed = True
        result.append({**sample, "observations": observations} if changed else sample)
    return result, sorted(set(promoted))


def _notice_activity_assessment(samples, notice):
    """Replay the alert path's physical assessment, never its notification rules.

    Raw scene observations precede alert filtering. Their presence or stale
    incident_eligible flag cannot override a required motion assessment.
    Older notices retain their recorded policy when no snapshot is available.
    """
    policy = (notice or {}).get("activity_policy")
    if not isinstance(policy, dict) or not policy.get("require_motion_correlation"):
        return None
    objects = []
    noticed = _number(notice.get("epoch"))
    complete = [sample for sample in samples if isinstance(sample, dict) and sample.get("status") == "complete"]
    for identifier, observation, width, height in _iter_observations(complete):
        payload = dict(observation.get("payload", observation))
        captured = _number(payload.get("captured_at_epoch", payload.get("frame_captured_at_epoch")))
        if not identifier or captured is None or noticed is None or abs(captured - noticed) > NOTICE_VERIFICATION_SECONDS:
            continue
        payload.update(id=identifier, detection_frame_width=width, detection_frame_height=height)
        objects.append(payload)
    admitted, diagnostics = assess_motion_objects(
        objects, {"features": notice.get("features") or {}}, policy.get("alignment"),
    )
    return {
        "version": 1,
        "supporting_observation_ids": sorted({item["id"] for item in admitted}),
        "observations": [{"observation_id": item["id"],
                          "supported": item["motion_correlated"],
                          "reason": item["motion_correlation"] if item["motion_correlated"] else "object_not_motion_correlated"}
                         for item in objects],
        "diagnostics": diagnostics,
    }


SPEECH_SUBJECT_LABELS = frozenset({"person", "face"})
_IGNORED_REASONS = frozenset({"ignored_zone", "depth_ignore_zone"})


def _speech_sample_metadata(sample: dict) -> dict:
    metadata = sample.get("metadata")
    return metadata if isinstance(metadata, dict) else {}


def _speech_sample_was_analyzed(sample: dict) -> bool:
    """A complete empty record is not an analyzed frame.

    The event store keeps a notice when no frame was decoded and marks it
    ``analysis_unknown``. That is unavailable video, not an empty room.
    """
    if sample.get("status") != "complete":
        return False
    metadata = _speech_sample_metadata(sample)
    if metadata.get("analysis_unknown") is True:
        return False
    source = str(metadata.get("source") or sample.get("source") or "")
    return source not in {"legacy", "event_notice"}


def _speech_work_pending(samples) -> bool:
    """True when this look still has work that can change who is visible.

    A completed recorded frame is not pending work. Speech checks do not queue
    the discovery confirmation pass, so a vehicle in an eligible zone does not
    keep the decision open by itself. An unfinished frame, a look whose coverage
    is still pending, or a confirmation job that is actually queued does.
    """
    for sample in samples or []:
        if not isinstance(sample, dict):
            continue
        if sample.get("status") not in {"complete", "failed", None}:
            return True
        metadata = _speech_sample_metadata(sample)
        if metadata.get("look_pending") is True or metadata.get("confirmation_pending") is True:
            return True
    return False


def _speech_establishment(result, zone, activity, interpretations, samples, notice):
    """Speech on a camera whose zones restrict incidents.

    Audio has no position, so zones cannot place it and do not decide it.
    Instead the video can explain it away: speech heard while the only people
    visible stand in ignore zones (passers-by on the sidewalk) is theirs. A
    person in an eligible zone, including a resident marked as stationary
    scene context, supports it. With nobody visible it stands on its own.
    Vehicles and other objects neither support nor explain away speech.
    Establishment is never downgraded once supported, so undecided evidence
    waits instead of establishing early.
    """
    labels = {
        identifier: str((observation.get("payload", observation) or {}).get("label") or "").lower()
        for identifier, observation, _, _ in _iter_observations(samples)
        if identifier
    }
    people = [item for item in interpretations if labels.get(item.get("observation_id")) in SPEECH_SUBJECT_LABELS]
    # A person supports speech where an object would count, at its threshold.
    # A resident standing still still counts: speech is their activity.
    present = [item for item in people if item.get("establishment_eligible") and item.get("confidence_admitted") is not False]
    ignored = [item for item in people if item.get("reason") in _IGNORED_REASONS]
    epoch = notice.get("epoch")
    if present:
        ids = sorted(item["observation_id"] for item in present if item.get("observation_id"))
        zone.update(
            establishment_eligible=True,
            reason="incident_zone" if any(item.get("reason") == "incident_zone" for item in present) else "full_frame",
        )
        result.update(
            status="supported", reason="speech_with_subject",
            summary="The camera heard speech while a person was in an eligible zone.",
            activity_epoch=epoch, supporting_observation_ids=ids, evidence_kind="speech_reported",
        )
        return result
    if ignored:
        zone.update(establishment_eligible=False, reason="speech_attributed_to_ignored_subject")
        result.update(
            status="unsupported", reason="speech_attributed_to_ignored_subject",
            summary="Speech was heard while the only people visible were in ignore zones.",
            activity_epoch=None, supporting_observation_ids=[], evidence_kind="none",
        )
        return result
    status = activity.get("status")
    analyzed = [
        sample for sample in samples or []
        if isinstance(sample, dict) and _speech_sample_was_analyzed(sample)
    ]
    if _speech_work_pending(samples):
        # Physical evidence can be supported or unavailable while this look
        # still has work. Neither settles who the speech can be attributed to.
        result.update(
            status="pending", reason="awaiting_activity_confirmation",
            summary="Waiting for video to finish checking who was visible.",
            activity_epoch=None, supporting_observation_ids=[],
        )
        return result
    # Pending with no confirmation pass is a finished look: analyzed frames
    # saw nobody eligible, and a notice with no analysis could not be checked.
    unverified = status == "incomplete" or (status == "pending" and not analyzed)
    zone.update(establishment_eligible=True, reason="speech_unlocated")
    result.update(
        status="supported",
        reason="admitted_speech_notice",
        summary=(
            "The camera heard speech; the video could not be checked."
            if unverified else
            "The camera heard speech; nobody was visible in an ignore zone."
        ),
        activity_epoch=epoch, supporting_observation_ids=[],
        evidence_kind="speech_unverified" if unverified else "speech_reported",
    )
    return result


DOORBELL_EVIDENCE_KIND = "doorbell_press"


def _doorbell_establishment(result, zone, interpretations, samples, notice):
    """A doorbell press establishes activity on its own.

    It is a deliberate human act, so neither a missing detection nor zones
    decide it: the visitor often stands where a doorbell camera cannot detect
    them, and the button is at the door whatever the zones cover. People seen
    in eligible zones are recorded as supporting evidence only.
    """
    labels = {
        identifier: str((observation.get("payload", observation) or {}).get("label") or "").lower()
        for identifier, observation, _, _ in _iter_observations(samples)
        if identifier
    }
    visitors = sorted(
        item["observation_id"]
        for item in interpretations
        if item.get("observation_id")
        and labels.get(item["observation_id"]) in SPEECH_SUBJECT_LABELS
        and _admits_activity(item)
    )
    zone.update(establishment_eligible=True, reason="doorbell_press")
    result.update(
        status="supported",
        reason="admitted_doorbell_press",
        summary="Someone rang the doorbell.",
        activity_epoch=notice.get("epoch"),
        supporting_observation_ids=visitors,
        evidence_kind=DOORBELL_EVIDENCE_KIND,
    )
    return result


def _complete_observations(samples):
    """Each observation of a complete sample with its frame time and identifier."""
    for sample in samples or []:
        if not isinstance(sample, dict) or sample.get("status") != "complete":
            continue
        captured = _number(sample.get("captured_epoch"))
        for observation in sample.get("observations") or []:
            payload = observation.get("payload", observation) if isinstance(observation, dict) else None
            if not isinstance(payload, dict):
                continue
            identifier = str(observation.get("id") or payload.get("id") or payload.get("observation_key") or "")
            yield sample, captured, identifier, payload


def _at_place(box: tuple[float, float, float, float], place: tuple[float, float, float, float]) -> bool:
    """The box is the subject at its place: part of it (still-place geometry) or the same box."""
    return _on_place(box, place) or _iou(box, place) >= STILL_PLACE_SAME_PLACE_IOU


def provisional_parked_support(
    result: dict[str, Any],
    samples,
    *,
    policy: dict[str, Any] | None,
    memory,
    event_key: str,
    observed_at_epoch: float | None,
) -> dict[str, Any] | None:
    """Whether a supported decision rests only on a remembered parked subject's place.

    Every supporting observation must be an undecided box (not active, not a
    person, not moving on its own) of a subject the scene memory knows as
    parked, long enough and with enough prior sightings, lying at that
    subject's place. Such a decision is a shaky look at the parked subject:
    snow or rain at the lens, or a light switching, can make it look as if it
    moved. Anything else (a person, a new arrival, motion with no box, a box
    that moves credibly) is never provisional.
    """
    hold = policy_parked_double_check_seconds(policy)
    supporting = set(str(item) for item in result.get("supporting_observation_ids") or [])
    if (
        result.get("status") != "supported" or hold <= 0 or memory is None
        or not supporting or not stationary_presence_enforced(policy)
    ):
        return None
    thresholds = stationary_object_policy("balanced")
    places: dict[tuple, dict[str, Any]] = {}
    found_ids: set[str] = set()
    support_epoch: float | None = None
    for sample, captured, identifier, payload in _complete_observations(samples):
        if identifier not in supporting:
            continue
        label = str(payload.get("label") or "").strip().lower()
        box = normalized_box(payload)
        if (
            not label or label in STATIONARY_EXEMPTABLE_LABELS or box is None or captured is None
            or str(payload.get("activity_role") or "") not in {"", "indeterminate"}
            or _moves_on_its_own(payload)
            or not _stationary_suppressible({**payload, "activity_role": "scene_context"}, policy)
        ):
            return None
        epoch = captured if observed_at_epoch is None else max(float(observed_at_epoch), captured)
        # A box cut by snow overlaps the remembered box less than the memory's
        # own match needs, so look wider and then require the place geometry.
        query = dict(camera_id=str(sample.get("camera_id") or ""), label=label, box=box, event_key=event_key,
                     observed_at_epoch=epoch, ttl_seconds=thresholds.scene_memory_ttl_seconds)
        if callable(getattr(memory, "known_subjects", None)):
            candidates = memory.known_subjects(**query, min_iou=PARKED_DOUBLE_CHECK_MIN_IOU)
        else:
            candidates = [memory.lookup(**query, min_iou=thresholds.scene_memory_min_iou)]
        candidates = [
            found for found in candidates
            if found is not None
            and found.prior_sightings >= thresholds.scene_memory_min_prior_sightings
            and known_long_enough(found.known_seconds, ESTABLISHMENT_SCENE_MEMORY_MIN_KNOWN_SECONDS)
            and _at_place(box, tuple(found.box))
        ]
        if not candidates:
            return None
        found = max(candidates, key=lambda subject: (subject.prior_sightings, _iou(box, tuple(subject.box))))
        places[(label, tuple(round(value, 6) for value in found.box))] = {"label": label, "box": [float(v) for v in found.box]}
        found_ids.add(identifier)
        # The hold runs from the first shaky look.
        support_epoch = captured if support_epoch is None else min(support_epoch, captured)
    if found_ids != supporting or support_epoch is None:
        return None
    return {
        "hold_seconds": hold,
        "support_epoch": support_epoch,
        "deadline_epoch": support_epoch + hold + PARKED_DOUBLE_CHECK_ANALYSIS_GRACE_SECONDS,
        "places": sorted(places.values(), key=lambda item: (item["label"], item["box"])),
        "observation_ids": sorted(found_ids),
    }


def resolve_provisional_support(provisional: dict[str, Any], samples) -> str | None:
    """Settle a provisional decision from frames after its first shaky look, within its hold.

    ``"confirm"`` when a later frame shows the subject leaving its place:
    active, moving on its own, or a box of it overlapping the place without
    being at it. ``"withdraw"`` when a later frame shows it still at its place,
    as scene context or undecided (another shaky look at the same place), and
    none shows it leaving. ``None`` while no later frame has been seen. A
    departure in any frame wins over a still one.
    """
    try:
        start = float(provisional["support_epoch"])
        end = start + float(provisional["hold_seconds"])
        places = [(str(item["label"]), tuple(float(v) for v in item["box"])) for item in provisional["places"]]
    except (KeyError, TypeError, ValueError):
        return None
    still = departed = False
    for _sample, captured, _identifier, payload in _complete_observations(samples):
        if captured is None or not start < captured <= end:
            continue
        label = str(payload.get("label") or "").strip().lower()
        box = normalized_box(payload)
        if not label or box is None:
            continue
        for place_label, place in places:
            if not same_subject_label(place_label, label) or not _overlaps(box, place):
                continue
            if str(payload.get("activity_role") or "") == "active" or _moves_on_its_own(payload) or not _at_place(box, place):
                departed = True
            else:
                still = True
    if departed:
        return "confirm"
    return "withdraw" if still else None


def withdrawn_provisional_result(result: dict[str, Any], provisional: dict[str, Any]) -> dict[str, Any]:
    """The decision once a later frame showed the parked subject still at its place."""
    withdrawn = dict(result)
    zone = dict(result.get("zone_interpretation") or {})
    zone.update(establishment_eligible=False, reason=PARKED_DOUBLE_CHECK_WITHDRAWN)
    withdrawn.update(
        status="unsupported",
        reason=PARKED_DOUBLE_CHECK_WITHDRAWN,
        summary="A parked vehicle SurvNG knows looked different for a moment; a later look showed it still in its place.",
        activity_epoch=None,
        supporting_observation_ids=[],
        evidence_kind="none",
        zone_interpretation=zone,
        provisional={**provisional, "resolution": "withdrawn"},
    )
    withdrawn.pop("incident_kind", None)
    return withdrawn


def evaluate_scene_establishment(
    samples,
    *,
    policy: dict[str, Any] | None = None,
    notice: dict[str, Any] | None = None,
    scene_context_memory=None,
    event_key: str = "",
    observed_at_epoch: float | None = None,
) -> dict[str, Any]:
    """Establish from evidence; a parked subject's shaky look waits for a clearer one.

    A supported decision that rests only on a remembered parked subject's
    place (provisional_parked_support) carries ``provisional``. When frames
    within its hold already settle it, it is withdrawn or confirmed here;
    otherwise the store settles it from a later pass or at its deadline.
    """
    result = _evaluate_scene_establishment(
        samples, policy=policy, notice=notice, scene_context_memory=scene_context_memory,
        event_key=event_key, observed_at_epoch=observed_at_epoch,
    )
    kind = incident_kind(str(result.get("reason") or ""), result) if result.get("status") == "supported" else None
    if kind:
        result["incident_kind"] = kind
    provisional = provisional_parked_support(
        result, samples, policy=policy if isinstance(policy, dict) else None, memory=scene_context_memory,
        event_key=event_key, observed_at_epoch=observed_at_epoch,
    )
    if provisional is None:
        return result
    outcome = resolve_provisional_support(provisional, samples)
    if outcome == "withdraw":
        return withdrawn_provisional_result(result, provisional)
    if outcome == "confirm":
        provisional = {**provisional, "resolution": "confirmed", "resolved_by": "later_frame"}
    return {**result, "provisional": provisional}


def _evaluate_scene_establishment(
    samples,
    *,
    policy: dict[str, Any] | None = None,
    notice: dict[str, Any] | None = None,
    scene_context_memory=None,
    event_key: str = "",
    observed_at_epoch: float | None = None,
) -> dict[str, Any]:
    """Combine physical evidence with the snapshotted zone policy.

    An unlocalized camera or motion notice is not spatial evidence. When ignore
    zones or required incident zones exist, that notice establishes activity
    only if retained evidence on the same camera is establishment-eligible.
    A snapshotted motion-correlation requirement is shared with alert assessment;
    a box's presence cannot satisfy it. Measured motion that names no observation
    cannot satisfy a spatial restriction.
    """
    if isinstance(policy, dict) and "stationary_subject_presence" in policy and policy.get("object_activity_attribution") != "off":
        _assign_known_stationary_roles(
            samples,
            scene_context_memory,
            event_key=event_key,
            observed_at_epoch=observed_at_epoch,
        )
    still_place_ids: list[str] = []
    if (
        isinstance(policy, dict) and "stationary_subject_presence" in policy
        and policy.get("object_activity_attribution") != "off"
        and (stationary_presence_enforced(policy) or stationary_presence_shadow(policy))
    ):
        samples, still_place_ids = _with_still_place_roles(samples, policy)
    activity = evaluate_scene_activity(
        samples,
        ignore_stationary_scene_context=stationary_presence_enforced(policy),
        stationary_exempt_labels=(
            STATIONARY_EXEMPTABLE_LABELS
            if policy_person_suppression(policy) == "exempt"
            else frozenset()
        ),
    )
    if not isinstance(policy, dict):
        policy = None
    restricting = policy_restricts(policy)
    # Every camera with a zone policy is judged by the same rules; a camera
    # without zones is one full-frame area. Only evidence recorded before zone
    # policies were snapshotted keeps the old unrestricted handling.
    zoned = policy is not None
    notice_activity = _notice_activity_assessment(samples, notice)
    camera_policy = _camera_notice_policy(notice)
    indexed = {}
    interpretations = []
    notice_admissions: dict[str, tuple[bool, str]] = {}
    unrestricted_allowed: dict[str, bool] = {}
    for identifier, observation, width, height in _iter_observations(samples):
        interpreted = interpret_establishment_observation(observation, policy, frame_width=width, frame_height=height)
        if identifier:
            indexed[identifier] = interpreted
            if camera_policy is not None:
                payload = observation.get("payload", observation)
                notice_admissions[identifier] = _camera_notice_object_admission(payload, camera_policy, notice)
                unrestricted_allowed[identifier] = _unrestricted_admits(payload, policy)
        interpretations.append(interpreted)
    zone = {
        "policy_version": 1,
        "restricting": restricting,
        "require_incident_zone": bool(policy.get("require_incident_zone")) if isinstance(policy, dict) else False,
        "establishment_eligible": False,
        "reason": "full_frame" if not restricting else "insufficient_spatial_evidence",
        "observations": interpretations,
        "eligible_observation_ids": sorted(item["observation_id"] for item in interpretations if item["establishment_eligible"] and item["observation_id"]),
        "ignored_observation_ids": sorted(item["observation_id"] for item in interpretations if item["reason"] in {"ignored_zone", "depth_ignore_zone"} and item["observation_id"]),
    }
    result = {
        **{key: activity[key] for key in ("status", "reason", "summary", "activity_epoch", "supporting_observation_ids", "start_epoch") if key in activity},
        "diagnostics": activity.get("diagnostics") or {},
        "policy_version": activity.get("policy_version", 1) if policy is None else (
            ESTABLISHMENT_ZONE_POLICY_VERSION_V2
            if isinstance(policy, dict) and "stationary_subject_presence" in policy
            else ESTABLISHMENT_ZONE_POLICY_VERSION
        ),
        "physical_evidence": _compact_activity(activity),
        "zone_interpretation": zone,
        "witnesses": activity.get("witnesses") or [],
    }
    if still_place_ids:
        result["diagnostics"] = {
            **(result.get("diagnostics") or {}),
            "still_place_observation_ids": still_place_ids,
        }
    if any(item.get("stationary_counterfactual") for item in interpretations):
        result["diagnostics"] = {
            **(result.get("diagnostics") or {}),
            "stationary_scene_context_counterfactual": True,
        }
    if notice_activity is not None:
        result["notice_activity"] = notice_activity
        result["policy_version"] = "establishment_activity_v3"
    if isinstance(notice, dict) and notice.get("source") == "doorbell":
        return _doorbell_establishment(result, zone, interpretations, samples, notice)
    if zoned and isinstance(notice, dict) and notice.get("source") == "speech":
        return _speech_establishment(result, zone, activity, interpretations, samples, notice)
    if camera_policy is not None:
        result["camera_notice_admission"] = {
            "trigger_class": camera_policy.get("trigger_class"),
            "observations": [
                {"observation_id": key, "admitted": admitted, "reason": reason}
                for key, (admitted, reason) in sorted(notice_admissions.items())
            ],
        }

    def establish_from_camera_notice(eligible_ids) -> bool:
        admitted_ids = sorted(key for key in eligible_ids if notice_admissions.get(key, (False, ""))[0])
        semantic = camera_policy.get("trigger_class") == "semantic_camera"
        if admitted_ids:
            epochs = []
            for identifier, observation, _, _ in _iter_observations(samples):
                if identifier in admitted_ids:
                    captured = _number(observation.get("payload", observation).get("captured_at_epoch"))
                    if captured is not None:
                        epochs.append(captured)
            # Consensus can corroborate a generic notice long after it fired.
            # Keep every supporting ID, but only date the notice from nearby
            # frames. Measured movement has its own activity clock.
            noticed = _number(notice.get("epoch"))
            if not semantic and noticed is not None:
                cutoff = noticed + NOTICE_VERIFICATION_SECONDS
                activity_epoch = max((at for at in epochs if at <= cutoff), default=noticed)
                # A pass containing only late frames can begin after the notice.
                if result.get("start_epoch") is not None:
                    result["start_epoch"] = min(result["start_epoch"], activity_epoch)
            else:
                activity_epoch = max(epochs) if epochs else notice.get("epoch")
            zone_reason = "incident_zone" if any(indexed[key]["reason"] == "incident_zone" for key in admitted_ids) else "full_frame"
            zone.update(establishment_eligible=True, reason=zone_reason)
            result.update(
                status="supported",
                reason="semantic_camera_notice_confirmed" if semantic else "verified_camera_notice",
                summary=(
                    "The camera's object report was confirmed by a matching detection."
                    if semantic else
                    "A temporally confirmed object verified the camera's motion report."
                ),
                activity_epoch=activity_epoch,
                supporting_observation_ids=admitted_ids,
                evidence_kind="camera_semantic_confirmed_object" if semantic else "temporally_confirmed_object",
            )
            claim = _notice_camera_claim(notice, semantic_only=True)
            if semantic and claim:
                result["camera_claim"] = claim
            return True
        return False

    def reject_camera_notice(eligible_ids) -> dict[str, Any]:
        semantic = camera_policy.get("trigger_class") == "semantic_camera"
        reasons = {notice_admissions[key][1] for key in eligible_ids if key in notice_admissions}
        if not semantic:
            reason = "camera_notice_unconfirmed"
        elif reasons == {"semantic_category_mismatch"}:
            reason = "semantic_category_mismatch"
        else:
            reason = "semantic_notice_unconfirmed"
        zone.update(establishment_eligible=False, reason=reason)
        result.update(
            status="unsupported",
            reason=reason,
            summary=(
                "The camera reported motion; no temporally confirmed object verified it."
                if not semantic else
                "The camera reported an object; no matching eligible detection confirmed it."
            ),
            activity_epoch=None,
            supporting_observation_ids=[],
            evidence_kind="none",
        )
        return result

    # Named apart from the witness loop below, which binds its own `located`.
    region_placement = _notice_motion_regions(notice, policy) if notice else None
    if region_placement is not None:
        zone["motion_regions"] = region_placement["regions"]
        zone["motion_alignment_reliable"] = region_placement["alignment_reliable"]
    # A notice that carries no motion placement (a manual test, an older
    # adaptive or camera notice) on a camera whose zones restrict nothing is
    # handled as before zones were snapshotted: it is the reason to look and
    # stands for the incident itself. The rules table covers placed motion.
    unplaced_notice = (
        not restricting and isinstance(notice, dict) and camera_policy is None
        and region_placement is None and notice.get("source") in {"camera", "motion"}
    )
    if (not zoned or unplaced_notice) and (notice_activity is None or activity["status"] == "supported"):
        if notice and result.get("status") != "supported" and camera_policy is not None:
            # A camera notice is a reason to look, not activity by itself.
            eligible_ids = [key for key, allowed in unrestricted_allowed.items() if allowed]
            if establish_from_camera_notice(eligible_ids):
                return result
            return reject_camera_notice(eligible_ids)
        if notice and result.get("status") != "supported":
            source = notice.get("source") if notice.get("source") in {"camera", "speech"} else "motion"
            result.update(
                status="supported",
                reason="admitted_speech_notice" if source == "speech" else "admitted_camera_notice",
                summary={
                    "camera": "The camera reported activity.",
                    "speech": "The camera heard speech.",
                }.get(source, "The motion pipeline reported activity."),
                activity_epoch=notice.get("epoch"),
                supporting_observation_ids=[],
                evidence_kind="speech_reported" if source == "speech" else "camera_reported",
            )
            zone.update(establishment_eligible=True, reason="full_frame")
        elif result.get("status") == "supported":
            zone.update(establishment_eligible=True, reason="full_frame")
        return result


    def establish_from_motion_regions():
        # Validated motion where motion counts makes a motion incident when no
        # qualifying object does: motion alone, or motion beside objects that
        # are ignored, below threshold, stationary or not listed for the spot.
        if not region_placement or not region_placement["eligible"]:
            return False
        if camera_policy is not None and not (
            camera_policy.get("trigger_class") == "generic_camera" and camera_policy.get("motion_validated") is True
        ):
            # Regions measured on motion SurvNG rejected, or bypassed, cannot
            # stand in for the object a camera notice still needs.
            return False
        # No detector class explained the notice, but the motion itself sits in
        # an eligible zone. The incident stays unlabeled.
        zone_reason = "incident_zone" if any(item["reason"] == "incident_zone" for item in region_placement["eligible"]) else "full_frame"
        zone.update(establishment_eligible=True, reason=zone_reason)
        claim = _notice_camera_claim(notice)
        subject = f"{claim['category']} motion" if claim else "motion"
        result.update(
            status="supported",
            reason="eligible_zone_motion",
            summary=f"The camera reported {subject} in an eligible zone; no recognized object explained it.",
            activity_epoch=notice.get("epoch"),
            supporting_observation_ids=[],
            evidence_kind=MOTION_REGION_EVIDENCE_KIND,
        )
        if claim:
            result["camera_claim"] = claim
        return True

    eligible_witnesses = []
    witness_interpretations = []
    for witness in activity.get("witnesses") or []:
        identifiers = [str(item) for item in witness.get("observation_ids") or []]
        located = [indexed[item] for item in identifiers if item in indexed]
        witness_interpretations.extend(located)
        eligible = [item["observation_id"] for item in located if _admits_activity(item)]
        # Motion with no observation cannot prove it occurred outside an ignore zone.
        if eligible:
            eligible_witnesses.append((float(witness["epoch"]), eligible))
    if eligible_witnesses:
        eligible_ids = sorted({item for _, ids in eligible_witnesses for item in ids})
        zone.update(establishment_eligible=True, reason="incident_zone" if any(indexed[item]["reason"] == "incident_zone" for item in eligible_ids) else "full_frame")
        result.update(
            status="supported",
            reason="eligible_zone_activity",
            summary=_zone_summary(zone["reason"], established=True, notice=False),
            activity_epoch=max(epoch for epoch, _ in eligible_witnesses),
            supporting_observation_ids=eligible_ids,
            evidence_kind=(activity.get("diagnostics") or {}).get("evidence_kind") or "video_verified_activity",
        )
        return result
    if notice_activity is not None and not interpretations and activity["status"] in {"pending", "incomplete"}:
        if establish_from_motion_regions():
            return result
        return result
    if activity.get("status") == "supported" or notice:
        considered = witness_interpretations or interpretations
        reason = _rejection_reason(considered)
        if zoned and not considered:
            reason = _motion_region_rejection(region_placement) or reason
        # A notice must satisfy its recorded activity policy as well as the
        # zone policy. No eligible witness exists here (one would have
        # established above), so movement that only ignored or ineligible
        # objects showed must not stop an eligible object verifying the notice.
        if notice:
            # When only ignored or ineligible subjects were seen moving, that
            # movement is theirs: an eligible box verifies the notice only if
            # it was seen moving itself or explains the triggering motion.
            moved_elsewhere = activity.get("status") == "supported"
            correlated = set((notice_activity or {}).get("supporting_observation_ids") or [])
            eligible_ids = sorted(
                item["observation_id"] for item in interpretations
                if _admits_activity(item) and item["observation_id"]
                and (not moved_elsewhere or item.get("activity_role") == "active" or item["observation_id"] in correlated)
            )
            if notice_activity is not None:
                supporting = set(notice_activity["supporting_observation_ids"])
                verified_ids = [identifier for identifier in eligible_ids if identifier in supporting]
                if eligible_ids and not verified_ids:
                    if establish_from_motion_regions():
                        return result
                    result.update(
                        status=activity["status"] if activity["status"] in {"pending", "incomplete"} else "unsupported",
                        reason="object_not_motion_correlated",
                        summary="Detected objects did not explain the triggering motion; relevant activity remains unconfirmed.",
                        activity_epoch=None, supporting_observation_ids=[], evidence_kind="none",
                    )
                    zone.update(establishment_eligible=False, reason="object_not_motion_correlated")
                    return result
                eligible_ids = verified_ids
            if camera_policy is not None:
                if establish_from_camera_notice(eligible_ids):
                    return result
                if eligible_ids:
                    if establish_from_motion_regions():
                        return result
                    return reject_camera_notice(eligible_ids)
                eligible_ids = []
            if eligible_ids:
                epochs = []
                noticed = _number(notice.get("epoch"))
                verifying = set(eligible_ids)
                for identifier, observation, _, _ in _iter_observations(samples):
                    if identifier in verifying:
                        payload = observation.get("payload", observation)
                        captured = _number(payload.get("captured_at_epoch"))
                        if captured is not None and (noticed is None or captured <= noticed + NOTICE_VERIFICATION_SECONDS):
                            epochs.append(captured)
                zone_reason = "incident_zone" if any(indexed[key]["reason"] == "incident_zone" for key in eligible_ids) else "full_frame"
                zone.update(establishment_eligible=True, reason=zone_reason)
                result.update(
                    status="supported",
                    reason="verified_object_activity" if notice_activity is not None else "verified_camera_notice",
                    summary="Object activity explained the triggering motion in an eligible zone." if notice_activity is not None else _zone_summary("incident_zone", established=True, notice=True),
                    activity_epoch=max(epochs) if epochs else notice.get("epoch"),
                    supporting_observation_ids=eligible_ids,
                    evidence_kind="motion_correlated_object" if notice_activity is not None else "camera_reported",
                )
                return result
        if establish_from_motion_regions():
            return result
        zone.update(establishment_eligible=False, reason=reason)
        result.update(
            status="unsupported",
            reason=reason,
            summary=_zone_summary(reason, established=False, notice=bool(notice)),
            activity_epoch=None,
            supporting_observation_ids=[],
            evidence_kind="zone_restricted",
        )
    return result
