"""Pure, replayable activity decisions over persisted acquisition evidence.

Object confidence, detector label changes and alert admission are deliberately
not activity witnesses. Pixel witnesses are produced while source frames are
available; this evaluator verifies their references against the durable ledger.
"""
from __future__ import annotations

import math
from typing import Any


def _number(value):
    try:
        value = float(value)
        return value if math.isfinite(value) else None
    except (TypeError, ValueError, OverflowError):
        return None


LOCALIZED_CHANGE_POLICY_VERSION = 2
MINIMUM_LOCAL_CHANGE_FRACTION = 0.08
MAXIMUM_BACKGROUND_CHANGE_FRACTION = 0.08


def localized_change_supported(local, background) -> bool:
    """Require localized change above the measured background change rate.

    The old independent cutoffs admitted 8% local change against nearly 8%
    background change. That is not evidence that the detected subject acted.
    Apply the existing minimum to the excess, without requiring box movement:
    arrival and genuine activity inside a fixed box remain valid evidence.
    """
    local, background = _number(local), _number(background)
    return bool(
        local is not None and background is not None
        and 0 <= local <= 1 and 0 <= background <= MAXIMUM_BACKGROUND_CHANGE_FRACTION
        and (local - background >= MINIMUM_LOCAL_CHANGE_FRACTION
             or math.isclose(local - background, MINIMUM_LOCAL_CHANGE_FRACTION, rel_tol=0, abs_tol=1e-12))
    )


def unconfirmed_single_sighting(payload) -> bool:
    """SurvNG's own tracker saw this undecided subject in one sample only.

    Only an explicit record counts: an observation without track fields
    (a raw per-sample detection, a legacy record) is not judged by this.
    """
    if not isinstance(payload, dict) or payload.get("temporal_consensus") is True:
        return False
    if str(payload.get("activity_role") or "") == "active":
        return False
    observed = payload.get("temporal_track_observations")
    if isinstance(observed, bool) or not isinstance(observed, (int, float)):
        return False
    return observed < 2


def evaluate_scene_activity(samples, *, policy_version=1, ignore_stationary_scene_context=False,
                            stationary_exempt_labels=frozenset()) -> dict[str, Any]:
    if policy_version != 1:
        raise ValueError("unsupported scene activity policy version")
    # A retry, a second model, or a second resolution of one capture does not
    # constitute another instant of physical evidence.
    complete = {}
    by_id = {}
    failed = 0
    finished = False
    for raw in samples:
        if not isinstance(raw, dict):
            continue
        captured = _number(raw.get("captured_epoch"))
        metadata = raw.get("metadata") or {}
        finished = finished or metadata.get("confirmation_complete") is True
        if raw.get("status") != "complete" or captured is None:
            failed += 1
            continue
        camera = str(raw.get("camera_id") or "")
        key = (camera, captured)
        complete.setdefault(key, []).append(raw)
        if raw.get("id"):
            by_id[str(raw["id"])] = raw
    epochs = [key[1] for key in complete]
    summary = {"policy_version": policy_version, "sample_count": len(complete)+failed,
               "complete_sample_count": len(complete), "failed_sample_count": failed,
               "witness_count": 0, "evidence_kind": "none",
               "localized_change_policy_version": LOCALIZED_CHANGE_POLICY_VERSION}
    result = {"status": "pending", "reason": "awaiting_activity_confirmation",
              "summary": "Waiting for evidence of physical activity.", "diagnostics": summary,
              "supporting_observation_ids": [], "activity_epoch": None,
              "start_epoch": min(epochs) if epochs else None}
    supported = []
    witnesses = []
    # Distinct frames in which each tracked subject was observed. Live
    # tracking stamps a track's count as it stood at that frame, so its first
    # frame reads one even when later frames of this decision show it again.
    track_frames: dict[str, set[float]] = {}
    for (_camera, captured), variants in complete.items():
        for sample in variants:
            for observation in sample.get("observations", []):
                if isinstance(observation, dict):
                    payload = observation.get("payload", observation)
                    track = payload.get("scene_track_key") if isinstance(payload, dict) else None
                    if track:
                        track_frames.setdefault(str(track), set()).add(captured)
    for variants in complete.values():
        for sample in variants:
            metadata = sample.get("metadata") or {}
            if metadata.get("validated_motion") is True:
                if metadata.get("motion_source") != "camera_reported":
                    supported.append((float(sample["captured_epoch"]), [], "measured_motion"))
                    witnesses.append({"epoch": float(sample["captured_epoch"]), "observation_ids": [],
                                      "kind": "measured_motion"})
            observations = {}
            for observation in sample.get("observations", []):
                if not isinstance(observation, dict):
                    continue
                payload = observation.get("payload", observation)
                identifier = observation.get("id", payload.get("id", payload.get("observation_key")))
                if identifier:
                    observations[str(identifier)] = payload
            for witness in metadata.get("activity_witnesses", []):
                if not isinstance(witness, dict) or witness.get("validated") is not True:
                    continue
                if witness.get("kind") not in {"localized_arrival", "localized_movement", "localized_motion"}:
                    continue
                previous = by_id.get(str(witness.get("from_sample_id")))
                if previous is None or str(previous.get("camera_id") or "") != str(sample.get("camera_id") or ""):
                    continue
                before, after = _number(previous.get("captured_epoch")), _number(sample.get("captured_epoch"))
                if before is None or after is None or not .05 <= after-before <= 10:
                    continue
                if witness.get("to_sample_id") != sample.get("id"):
                    continue
                if witness.get("camera_stable") is not True:
                    continue
                local = _number(witness.get("local_change_fraction"))
                background = _number(witness.get("background_change_fraction"))
                if not localized_change_supported(local, background):
                    continue
                ids = [str(key) for key in witness.get("observation_ids", []) if str(key) in observations]
                if metadata.get("frame_monochrome") is True:
                    # In an infrared frame an insect or a snowflake at the
                    # lens is a bright, sudden, local change that the
                    # detector can name once. A subject the tracker saw in
                    # one sample only is not a witness there. In colour a
                    # brief one-frame arrival still is.
                    ids = [
                        key for key in ids
                        if not unconfirmed_single_sighting(observations[key])
                        or len(track_frames.get(str(observations[key].get("scene_track_key") or ""), ())) >= 2
                    ]
                if not ids:
                    continue
                if witness["kind"] == "localized_movement":
                    displacement = _number(witness.get("normalized_displacement"))
                    if displacement is None or displacement < .01:
                        continue
                # Whatever the frame-to-frame kind. The kind compares a box
                # only with the nearest detection in the previous frame: when
                # snow hides a parked car there it reads as an arrival, and a
                # snow-shortened box there reads as movement. The track-level
                # role already weighs arrival and departure, and a subject that
                # moves credibly is active, not scene context.
                if (
                    ignore_stationary_scene_context
                    and all(
                        str(observations[key].get("activity_role") or "") == "scene_context"
                        and str(observations[key].get("label") or "").strip().lower()
                        not in stationary_exempt_labels
                        for key in ids
                    )
                ):
                    # Pixel change on a known stationary subject is retained
                    # on the sample, but it is not activity. An
                    # exempt label (a still person, when so configured) is.
                    continue
                supported.append((after, ids, "video_verified_activity"))
                witnesses.append({"epoch": after, "observation_ids": ids, "kind": "video_verified_activity"})
    result["witnesses"] = witnesses
    if supported:
        summary.update(witness_count=len(supported), evidence_kind=(
            "video_verified_activity" if any(s[2] == "video_verified_activity" for s in supported)
            else supported[0][2]))
        result.update(status="supported", reason=summary["evidence_kind"],
                      summary="Physical scene activity is supported by recorded evidence.",
                      activity_epoch=max(s[0] for s in supported),
                      supporting_observation_ids=sorted({key for _, ids, _ in supported for key in ids}))
    elif failed or not complete:
        result.update(status="incomplete", reason="source_evidence_unavailable",
                      summary="Source evidence is unavailable; activity remains unresolved.")
    elif finished:
        result.update(status="unsupported" if len(complete) >= 2 else "incomplete",
                      reason="no_supported_physical_change" if len(complete) >= 2 else "insufficient_distinct_frames",
                      summary="No physical activity was established in the sampled interval." if len(complete)>=2
                      else "There are too few distinct frames to assess activity.")
    elif all(
        (sample.get("metadata") or {}).get("source") == "live_discovery"
        and not any(isinstance(observation, dict) for observation in sample.get("observations", []))
        for variants in complete.values()
        for sample in variants
    ):
        # An empty live-discovery look schedules no confirmation, so
        # "awaiting confirmation" misdescribes it. The verdict stays pending:
        # that is what lets a completed look replace (and clear) zone
        # occupancy. Notice-triggered samples keep the original reason.
        result.update(reason="no_observations",
                      summary="No objects were detected in the sampled frame.")
    return result
