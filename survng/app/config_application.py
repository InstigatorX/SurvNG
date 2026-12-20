"""Transactional targeted configuration application."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from typing import Any, Protocol

from .config import AppConfig, normalize_config
from .motion_pipeline.configuration import resolve_motion_pipeline_graphs

LOGGER = logging.getLogger(__name__)

HOT_CONFIG_FIELDS = frozenset({"homekit", "weather", "property", "base_path", "event_clip_before_seconds", "event_clip_after_seconds", "incident_thumbnail_annotations", "incident_thumbnail_object_focus", "incident_thumbnail_object_focus_zoom", "image_storage", "recording_cache_max_gb", "recording_cache_max_days", "recording_cache_prewarm", "api_auth", "web_auth", "tls", "proxy", "audit_ai", "system_review", "integration_notifications", "mqtt", "retention", "database_retention", "semantic_search"})
# The configured FFmpeg binary also owns live capture and reloads the manager.
# Acceleration remains recorder/refinement-only and can be applied in place.
RECORDER_CONFIG_FIELDS = frozenset({"hardware_acceleration", "recording_segment_seconds"})
DETECTOR_HOT_POLICY_FIELDS = frozenset({"scene_discovery_enabled", "scene_discovery_interval_seconds", "scene_discovery_heartbeat_seconds", "confidence_threshold", "event_candidate_confidence_threshold", "event_confirmation_frames", "event_class_confirmation_frames", "event_class_confidence_thresholds", "event_refinement_stages", "event_route_refinement_stages", "event_refinement_retry_seconds", "event_refinement_settle_seconds", "event_refinement_retry_interval_seconds", "event_representative_refinement_timeout_seconds", "best_cover_pass_enabled", "best_cover_max_frames", "best_cover_sample_interval_seconds", "object_activity_attribution", "stationary_subject_presence", "stationary_person_suppression", "parked_double_check_seconds", "require_incident_zone", "max_concurrent_refinements", "recorded_adaptive_sampling", "recorded_decode_max_processes", "face_capture_min_norm", "face_capture_min_size", "face_capture_moments_per_track", "face_capture_faces_per_track", "face_capture_margin_seconds", "face_capture_moment_radius_seconds", "face_capture_backfill_hours", "face_group_threshold"})
TRACKING_SESSION_FIELDS = frozenset({"enabled", "implementation", "excluded_labels", "sample_fps", "adaptive_sampling_enabled", "stable_sample_fps", "adaptive_stable_frames", "max_catchup_frames_per_tick", "persist_interval_seconds", "max_session_seconds", "recorded_processing_budget_seconds", "lost_timeout_seconds", "min_confirmations", "low_confidence_threshold", "confirmation_confidence_threshold", "match_iou_threshold", "match_center_distance_ratio", "max_active_cameras", "adaptive_burst_enabled", "burst_max_active_cameras", "capacity_wait_seconds", "deferred_reid_enabled", "deferred_reid_delay_seconds", "deferred_reid_min_crop_pixels", "deferred_reid_rate_per_minute", "related_sequence_window_seconds", "camera_transition_routes", "max_tracks_per_session", "reid_max_age_seconds", "reid_max_embeddings_per_frame", "reid_refresh_interval_frames", "reid_match_threshold", "vehicle_reid_match_threshold", "tracking_profile", "reid_spatial_gate_ratio", "reid_top_two_margin", "reid_gallery_size", "reid_provisional_hits", "sparse_buffer_iou_small", "sparse_buffer_iou_large", "entity_relink_enabled", "entity_relink_joins_objects", "ambiguity_min_person_tracks"})
TRACKING_VISIT_POLICY_FIELDS = frozenset({"visit_auto_link_enabled", "visit_match_threshold", "visit_top_two_margin", "visit_min_quality", "visit_max_seconds"})
# Read by the scene repair worker on every poll: nothing to restart.
TRACKING_REPAIR_FIELDS = frozenset({"scene_repair_enabled", "scene_repair_max_sightings"})
TRACKING_SESSION_FIELDS = TRACKING_SESSION_FIELDS | {"analysis_mode", "recorded_decode_h264", "recorded_decode_hevc"}
CAPTURE_TRACKING_FIELDS = frozenset({"sample_fps"})
DETECTOR_OBJECT_ENGINE_FIELDS = frozenset({"enabled", "backend", "object_worker_count", "model_path", "model_xml", "model_output_format", "model_input_layout", "coreml_model_path", "labels_path", "device", "nms_threshold", "warmup_enabled", "labels"})
DETECTOR_OBJECT_TRACKING_RESET_FIELDS = frozenset({"enabled", "backend", "model_path", "model_xml", "model_output_format", "model_input_layout", "coreml_model_path", "labels_path", "nms_threshold", "labels"})
DETECTOR_FACE_ENGINE_FIELDS = frozenset({"face_capture_enabled", "face_capture_detector_model_path", "face_capture_embedding_model_path", "face_capture_detection_threshold"})
DETECTOR_SHARED_ENGINE_FIELDS = frozenset({"cache_enabled", "cache_dir"})
DEPTH_ENGINE_FIELDS = frozenset({"enabled", "model_path", "device", "input_size"})
DEPTH_HOT_POLICY_FIELDS = frozenset({"min_distance_m", "max_distance_m", "max_incident_distance_m", "store_heatmap", "heatmap_max_width"})
# Vehicle label routing lives in the inference child as well as the tracker.
# Replace that child when labels change so newly enabled classes reach it.
TRACKING_REID_ENGINE_FIELDS = frozenset({"reid_enabled", "reid_model_path", "reid_device", "vehicle_reid_enabled", "vehicle_reid_model_path", "vehicle_reid_device", "vehicle_reid_labels"})


class ConfigurableRuntime(Protocol):
    config: AppConfig
    def reconfigure_recorders(self, config: AppConfig) -> None: ...
    def reconfigure_mqtt(self, config: Any) -> None: ...
    def reconfigure_recording_retention(self, config: AppConfig) -> None: ...
    def reconfigure_database_retention(self, config: AppConfig) -> None: ...
    def reconfigure_image_storage(self, config: Any) -> None: ...
    def reconfigure_semantic_search(self, config: Any) -> None: ...
    def object_model_unavailable(self) -> bool: ...
    def reconfigure_inference(self, config: Any, roles: set[str], *, refresh_tracking: bool, restore_degraded: bool = False) -> None: ...
    def reconfigure_object_tracking(self, config: Any) -> None: ...
    def reconfigure_detector_policy(self, config: AppConfig) -> None: ...
    def reconfigure_speech(self, config: AppConfig) -> None: ...
    def reconfigure_motion(
        self,
        config: AppConfig,
        *,
        restart_camera_ids: set[str],
        hot_camera_ids: set[str],
    ) -> None: ...


class StorageTasksActiveError(RuntimeError):
    def __init__(self, tasks: list[str]) -> None:
        self.tasks = tasks
        super().__init__("configuration change was not applied because storage work is active: " + f"{', '.join(tasks)}. Wait for it to finish or cancel it from Maintenance.")


def _without_fields(value: dict, fields: frozenset[str]) -> dict:
    return {key: item for key, item in value.items() if key not in fields}


def manager_owned_config(config: AppConfig) -> dict:
    payload = config.model_dump(mode="json")
    for field in HOT_CONFIG_FIELDS | RECORDER_CONFIG_FIELDS:
        payload.pop(field, None)
    for camera in payload.get("cameras", []):
        camera.pop("incident_notifications_enabled", None)
        camera.pop("retention", None)
        camera.pop("live_view", None)
        camera.pop("homekit", None)
        camera.pop("object_activity_attribution", None)
        camera.pop("stationary_subject_presence", None)
        camera.pop("stationary_person_suppression", None)
        camera.pop("parked_double_check_seconds", None)
        camera.pop("motion_qualification", None)
        # Speech listening is replaced on its own (reconfigure_speech).
        camera.pop("speech", None)
    payload.pop("motion_qualification", None)
    payload.pop("speech", None)
    payload["detector"] = _without_fields(payload.get("detector", {}), DETECTOR_HOT_POLICY_FIELDS | DETECTOR_OBJECT_ENGINE_FIELDS | DETECTOR_FACE_ENGINE_FIELDS | DETECTOR_SHARED_ENGINE_FIELDS)
    tracking = payload["detector"].get("tracking")
    if isinstance(tracking, dict):
        payload["detector"]["tracking"] = _without_fields(
            tracking,
            (TRACKING_SESSION_FIELDS - CAPTURE_TRACKING_FIELDS)
            | TRACKING_REID_ENGINE_FIELDS | TRACKING_VISIT_POLICY_FIELDS | TRACKING_REPAIR_FIELDS,
        )
    depth = payload["detector"].get("depth")
    if isinstance(depth, dict):
        payload["detector"]["depth"] = _without_fields(depth, DEPTH_HOT_POLICY_FIELDS)
    return payload


def _motion_structural_signature(config: AppConfig, camera_id: str) -> tuple[Any, ...]:
    camera = next(camera for camera in config.cameras if camera.id == camera_id)
    graphs = resolve_motion_pipeline_graphs(
        config.motion_qualification,
        camera.motion_qualification,
    )
    override = camera.motion_qualification
    alignment = override.spatial_alignment
    def graph_signature(stages: tuple[Any, ...]) -> tuple[Any, ...]:
        return tuple(
            (
                stage.stage_id,
                stage.implementation,
                repr(sorted(dict(stage.options).items())),
                stage.parallel_group,
            )
            for stage in stages
        )

    return (
        graph_signature(graphs.qualification),
        graph_signature(graphs.observation),
        graph_signature(graphs.fusion),
        (
            config.motion_qualification.mode
            if override.mode == "inherit"
            else override.mode
        ),
        int(override.frame_width or config.motion_qualification.frame_width),
        float(config.motion_qualification.sample_fps),
        float(config.motion_qualification.camera_mode_background_fps),
        float(config.motion_qualification.window_seconds),
        float(config.motion_qualification.post_trigger_seconds),
        float(config.motion_qualification.burst_quiet_seconds),
        alignment.model_dump_json(),
    )


def _motion_policy_signature(config: AppConfig, camera_id: str) -> tuple[Any, ...]:
    camera = next(camera for camera in config.cameras if camera.id == camera_id)
    override = camera.motion_qualification

    def inherited(name: str) -> Any:
        value = getattr(override, name)
        return getattr(config.motion_qualification, name) if value in (None, "inherit") else value

    return (
        inherited("sensitivity"),
        inherited("stationary_object_tolerance"),
        inherited("illumination_filter_enabled"),
        inherited("visual_backup_grace_seconds"),
        inherited("visual_backup_min_score"),
        inherited("visual_backup_min_consecutive"),
        inherited("visual_backup_cooldown_seconds"),
        inherited("visual_backup_max_triggers_5m"),
        inherited("borderline_rescue_enabled"),
        inherited("borderline_margin"),
        inherited("suppression_verification_rate"),
        config.motion_qualification.visual_backup_warmup_seconds,
        config.motion_qualification.visual_backup_score_margin,
        config.motion_qualification.rejected_sample_rate,
        config.motion_qualification.max_concurrent_analysis,
    )


def motion_config_changes(
    current: AppConfig,
    incoming: AppConfig,
) -> tuple[set[str], set[str]]:
    """Return camera IDs requiring structural restart and live policy refresh."""
    current_by_id = {camera.id: camera for camera in current.cameras}
    incoming_by_id = {camera.id: camera for camera in incoming.cameras}
    common = current_by_id.keys() & incoming_by_id.keys()
    restart = {
        camera_id
        for camera_id in common
        if _motion_structural_signature(current, camera_id)
        != _motion_structural_signature(incoming, camera_id)
    }
    hot = {
        camera_id
        for camera_id in common - restart
        if _motion_policy_signature(current, camera_id)
        != _motion_policy_signature(incoming, camera_id)
    }
    return restart, hot


def speech_config_changed(current: AppConfig, incoming: AppConfig) -> bool:
    return current.speech != incoming.speech or {
        camera.id: camera.speech for camera in current.cameras
    } != {camera.id: camera.speech for camera in incoming.cameras}


def hot_config_changes(current: AppConfig, incoming: AppConfig) -> list[str]:
    changed = [field for field in sorted(HOT_CONFIG_FIELDS) if getattr(current, field) != getattr(incoming, field)]
    if {c.id: c.retention for c in current.cameras} != {c.id: c.retention for c in incoming.cameras} and "retention" not in changed:
        changed.append("retention")
    if {c.id: c.homekit for c in current.cameras} != {c.id: c.homekit for c in incoming.cameras} and "homekit" not in changed:
        changed.append("homekit")
    return changed


class TargetedConfigApplication:
    """Classify and atomically apply changes that do not rebuild the manager."""

    def __init__(self, *, lock: threading.RLock, save: Callable[..., None], active_exports: Callable[[], list[dict]], storage_error: Callable[[list[str]], Exception] = StorageTasksActiveError) -> None:
        self._lock = lock
        self._save = save
        self._active_exports = active_exports
        self._storage_error = storage_error

    def normalize(self, config: AppConfig, *, assign_ids: bool) -> AppConfig:
        return normalize_config(config.model_copy(deep=True), assign_ids=assign_ids)

    def apply(self, current: AppConfig, incoming: AppConfig, runtime: ConfigurableRuntime, *, persist: bool) -> tuple[AppConfig, dict[str, object]]:
        with self._lock:
            changes = hot_config_changes(current, incoming)
            mqtt_changed = current.mqtt != incoming.mqtt
            recorder_changes = [field for field in sorted(RECORDER_CONFIG_FIELDS) if getattr(current, field) != getattr(incoming, field)]
            retention_changed = "retention" in changes
            database_retention_changed = "database_retention" in changes
            image_changed = "image_storage" in changes
            semantic_changed = "semantic_search" in changes
            speech_changed = speech_config_changed(current, incoming)
            policy_changed = any(getattr(current.detector, f) != getattr(incoming.detector, f) for f in DETECTOR_HOT_POLICY_FIELDS)
            policy_changed = policy_changed or any(
                getattr(current.detector.depth, f) != getattr(incoming.detector.depth, f)
                for f in DEPTH_HOT_POLICY_FIELDS
            )
            policy_changed = policy_changed or {
                camera.id: (
                    camera.object_activity_attribution,
                    camera.stationary_subject_presence,
                    camera.stationary_person_suppression,
                    camera.parked_double_check_seconds,
                )
                for camera in current.cameras
            } != {
                camera.id: (
                    camera.object_activity_attribution,
                    camera.stationary_subject_presence,
                    camera.stationary_person_suppression,
                    camera.parked_double_check_seconds,
                )
                for camera in incoming.cameras
            }
            policy_changed = policy_changed or any(
                getattr(current.detector.tracking, field) != getattr(incoming.detector.tracking, field)
                for field in TRACKING_VISIT_POLICY_FIELDS
            )
            tracking_changed = any(getattr(current.detector.tracking, f) != getattr(incoming.detector.tracking, f) for f in TRACKING_SESSION_FIELDS)
            motion_restart_ids, motion_hot_ids = motion_config_changes(current, incoming)
            motion_capacity_changed = (
                current.motion_qualification.max_concurrent_analysis
                != incoming.motion_qualification.max_concurrent_analysis
            )
            roles: set[str] = set()
            if any(getattr(current.detector, f) != getattr(incoming.detector, f) for f in DETECTOR_OBJECT_ENGINE_FIELDS): roles.add("object")
            if (
                current.detector.effective_object_worker_count()
                != incoming.detector.effective_object_worker_count()
            ):
                roles.add("object")
            if any(getattr(current.detector, f) != getattr(incoming.detector, f) for f in DETECTOR_FACE_ENGINE_FIELDS): roles.add("face")
            if any(getattr(current.detector, f) != getattr(incoming.detector, f) for f in DETECTOR_SHARED_ENGINE_FIELDS): roles.update({"object", "face", "reid", "depth"})
            if any(getattr(current.detector.tracking, f) != getattr(incoming.detector.tracking, f) for f in TRACKING_REID_ENGINE_FIELDS): roles.add("reid")
            if any(
                getattr(current.detector.depth, f)
                != getattr(incoming.detector.depth, f)
                for f in DEPTH_ENGINE_FIELDS | DEPTH_HOT_POLICY_FIELDS
            ):
                # Depth inference runs in a child process. Updating the parent
                # config reference cannot change the estimator's distance
                # bounds, heatmap policy, or evidence policy, so replace that
                # child generation transactionally for every depth change.
                roles.add("depth")
            refresh = (("reid" in roles and current.detector.tracking != incoming.detector.tracking) or any(getattr(current.detector, f) != getattr(incoming.detector, f) for f in DETECTOR_OBJECT_TRACKING_RESET_FIELDS) or (tracking_changed and bool(roles)))
            if recorder_changes and (exports := self._active_exports()):
                kinds = sorted({str(job.get("kind") or "media") for job in exports})
                raise self._storage_error([f"media {'/'.join(kinds)} export"])
            # Only compensation may restore a model that was already unavailable.
            previous_degraded = "object" in roles and runtime.object_model_unavailable()
            if persist: self._save(incoming, assign_ids=False)
            runtime.config = incoming
            applied: list[str] = []
            try:
                steps = [
                    ("homekit" in changes, "homekit", lambda c: runtime.homekit.reconfigure(c), lambda c: runtime.homekit.reconfigure(c, rollback=True)),
                    (bool(recorder_changes), "recorders", lambda c: runtime.reconfigure_recorders(c), lambda c: runtime.reconfigure_recorders(c)),
                    (mqtt_changed, "mqtt", lambda c: runtime.reconfigure_mqtt(c.mqtt), lambda c: runtime.reconfigure_mqtt(c.mqtt)),
                    (retention_changed, "retention", runtime.reconfigure_recording_retention, runtime.reconfigure_recording_retention),
                    (database_retention_changed, "database_retention", runtime.reconfigure_database_retention, runtime.reconfigure_database_retention),
                    (image_changed, "image_storage", lambda c: runtime.reconfigure_image_storage(c.image_storage), lambda c: runtime.reconfigure_image_storage(c.image_storage)),
                    (semantic_changed, "semantic_search", lambda c: runtime.reconfigure_semantic_search(c.semantic_search), lambda c: runtime.reconfigure_semantic_search(c.semantic_search)),
                    (speech_changed, "speech", runtime.reconfigure_speech, runtime.reconfigure_speech),
                    (
                        bool(roles), "inference",
                        lambda c: runtime.reconfigure_inference(c.detector, roles, refresh_tracking=refresh),
                        lambda c: runtime.reconfigure_inference(
                            c.detector, roles, refresh_tracking=refresh, restore_degraded=previous_degraded,
                        ),
                    ),
                    (tracking_changed and not refresh, "tracking", lambda c: runtime.reconfigure_object_tracking(c.detector), lambda c: runtime.reconfigure_object_tracking(c.detector)),
                    (policy_changed, "policy", runtime.reconfigure_detector_policy, runtime.reconfigure_detector_policy),
                    (
                        bool(motion_restart_ids or motion_hot_ids or motion_capacity_changed),
                        "motion",
                        lambda c: runtime.reconfigure_motion(
                            c,
                            restart_camera_ids=motion_restart_ids,
                            hot_camera_ids=motion_hot_ids,
                        ),
                        lambda c: runtime.reconfigure_motion(
                            c,
                            restart_camera_ids=motion_restart_ids,
                            hot_camera_ids=motion_hot_ids,
                        ),
                    ),
                ]
                for changed, name, forward, _rollback in steps:
                    if changed:
                        # Mark before invocation: a partially applied subsystem
                        # must receive its compensating configuration too.
                        applied.append(name)
                        forward(incoming)
            except BaseException:
                runtime.config = current
                for changed, name, _forward, rollback in reversed(steps):
                    if changed and name in applied:
                        try: rollback(current)
                        except Exception: LOGGER.exception("failed to roll back %s configuration", name)
                if persist:
                    try: self._save(current, assign_ids=False)
                    except Exception: LOGGER.exception("failed to restore persisted configuration after targeted apply failure")
                raise
            restarted = [name for name, changed in (("recorders", bool(recorder_changes)), ("mqtt", mqtt_changed), ("semantic_search", semantic_changed), ("speech", speech_changed), ("tracking_sessions", tracking_changed or refresh)) if changed]
            restarted.extend(f"{role}_inference" for role in ("object", "face", "reid", "depth") if role in roles)
            hot = changes + recorder_changes + (["detector_policy"] if policy_changed else [])
            if any(getattr(current.detector.tracking, f) != getattr(incoming.detector.tracking, f) for f in TRACKING_REPAIR_FIELDS):
                hot.append("scene_repair")
            if motion_hot_ids:
                hot.append("motion_policy")
            if motion_capacity_changed:
                hot.append("motion_analysis_capacity")
            restarted.extend(f"camera:{camera_id}" for camera_id in sorted(motion_restart_ids))
            return incoming, {
                "apply_mode": "targeted" if restarted else "hot" if hot else "unchanged",
                "camera_workers_restarted": bool(motion_restart_ids),
                "camera_ids_restarted": sorted(motion_restart_ids),
                "subsystems_restarted": restarted,
                "hot_updated": hot,
            }
