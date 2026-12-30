"""Build the same audit for a recorded decision and its durable recovery."""
from __future__ import annotations

from typing import Any


AUDITED_MODES = frozenset({"camera", "camera_rescue", "adaptive"})

# A delayed clear needs its original recording clock and sampling policy.
# An admission-based skip has no recorded verdict to verify.
RECORDED_MISSES = frozenset({"no_eligible_object", "route_interval_already_sampled"})


def refinement_audit(context: dict[str, Any], outcome: dict[str, Any]) -> dict[str, Any] | None:
    """Translate durable completion data without relying on a live camera."""
    result = context.get("result") or {}
    visual = bool(context.get("visual_backup"))
    followup = bool(context.get("active_followup"))
    # Accepted events normally stand on their own. Keep a linked record when
    # the recording job expired without a verdict, preserving the live look.
    event_id = outcome.get("event_id") or context.get("live_event_id")
    expired_event = event_id is not None and outcome.get("rejection_reason") == "stale_refinement"
    qualification = context.get("mode") in AUDITED_MODES and (not result.get("accepted") or expired_event)
    if not (visual or followup or qualification):
        return None
    reason = outcome.get("rejection_reason") or (
        "visual_backup_trigger" if visual else "active_event_followup" if followup else result.get("reason")
    )
    # A skipped check says nothing about its frame. A failed recording
    # likewise cannot erase a subject seen in the live look.
    recorded = None if reason == "route_target_already_admitted" else outcome.get("object_detected")
    live = context.get("live_object_detected")
    snapshot = outcome.get("snapshot_path") or ""
    if not snapshot or (live is True and recorded is not True):
        snapshot = context.get("live_snapshot_path") or ""
    features = {
        **(result.get("features") or {}),
        "late_object_refinement": True,
        "refinement_pending": False,
        "refinement_attempt": int(context.get("refinement_attempt") or 0),
        "live_object_detected": live,
        "recorded_object_detected": recorded,
        "motion_correlation": outcome.get("motion_correlation"),
        "suppression_verification": bool(context.get("suppression_verification_candidate")),
        "object_detection_timing": outcome.get("processing_timing"),
        "object_activity_attribution": outcome.get("object_activity"),
    }
    if result.get("telemetry"):
        features["pipeline_telemetry"] = result["telemetry"]
    if visual:
        features["visual_backup_original_reason"] = result.get("reason")
    if isinstance(outcome.get("depth_attribution"), dict):
        features["depth_attribution"] = outcome["depth_attribution"]
    return {
        "event_id": event_id,
        "decision_id": str(context["decision_id"]),
        "snapshot_path": str(snapshot),
        "created_at": str(context["event_at"]),
        "mode": str(context.get("mode") or ""),
        "sensitivity": str(context.get("sensitivity") or ""),
        "score": float(result.get("score") or 0),
        "threshold": float(result.get("threshold") or 0),
        "reason": str(reason or "refinement"),
        "object_detected": True if live is True else recorded,
        "trigger_count": int(context.get("trigger_count") or 1),
        "features": features,
        "category": "visual_backup" if visual else "active_followup" if followup else "qualification",
    }
