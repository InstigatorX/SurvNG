from __future__ import annotations

import logging
import json
import os
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .tracking_window import recorded_tracking_window
from .activity_events import ActivityEventBus, ActivityTransition
from .homekit import HomeKitService
from .camera import CameraWorker
from .camera_capture import (
    CaptureOpenLimiter,
    FfmpegCaptureOptions,
    FfmpegCaptureBackend,
)
from .camera_control import CameraControlService
from .camera_fleet import CameraFleetLifecycle, CameraFleetOperationError
from .camera_startup import (
    CAMERA_STARTUP_FIRST_FRAME_TIMEOUT_SECONDS,
    CAMERA_STARTUP_MAX_CONCURRENCY,
    CAMERA_STARTUP_RECORDER_SETTLE_SECONDS,
    CameraStartupCoordinator,
)
from .appearance_backfill import DeferredAppearanceBackfill
from .appearance_index import AppearanceIndex
from .config import (
    AppConfig,
    CameraConfig,
    CameraMotionQualificationConfig,
    DetectorConfig,
    DetectionZone,
    ImageStorageConfig,
    MqttConfig,
    SemanticSearchConfig,
)
from .events import EventStore
from .ema_route_cache import EmaRouteCandidateCache
from .detector import objects_to_json
from .detection_watch import RouteDetectionWatch
from .go2rtc import Go2RtcAdapter
from .inference_lifecycle import InferenceLifecycle
from .inference_runtime.worker_topology import object_worker_recommendation_from_status
from .image_cache import LocalImageCache
from .image_storage import DurableImageWriter
from .identity_projection import apply_event_identity
from .media_storage import MediaStorageRegistry
from .media_sessions import (
    MediaSessionKind,
    MediaSessionManager,
)
from .mqtt import MqttService
from .mqtt_lifecycle import MqttLifecycle
from .runtime_monitor import (
    ApplicationRuntimeMonitor,
    process_rss_bytes,
    system_memory_usage,
)
from .semantic_search import DisabledSemanticSearch, SemanticIndex
from .motion_pipeline import (
    LoggingMotionPipelineObserver,
    EVIDENCE_REPOSITORY_SERVICE,
    MotionDecisionHandlerFactory,
    MotionEvidenceRepository,
    MotionPipeline,
    MotionPipelineFactory,
    MotionStageDependencies,
    MotionStageRegistry,
    RecordedMotionObjectDetectorFactory,
    build_builtin_motion_registry,
    resolve_motion_pipeline_graphs,
)
from .motion_pipeline.recorded_decode_budget import RecordedDecodeBudget
from .database_health import DatabaseHealth
from .database_retention import DatabaseRetention
from .face_capture.service import FaceCaptureService
from .object_classes.service import ObjectClassificationService
from .evidence_projection import EvidenceProjection
from .event_store.scene_alert_policy import notifying_subjects, subjects_allow
from .scene_repair_worker import SceneRepairWorker
from .motion_analysis import FairMotionAnalysisLimiter
from .recording_lifecycle import RecordingLifecycle
from .state_events import StateEventBroker
from .incident_lifecycle import IncidentLifecycle
from .security import redact_secret_text
from .telemetry_store import TelemetryStore
from .speech import SpeechLifecycle
from .speech.attach import ATTACH_PAD_SECONDS


LOGGER = logging.getLogger("uvicorn.error")
# An event face capture finishes within this long of its time is live: its
# names refresh the incident and its notification. Older ones (a backfill, a
# seed of past incidents) only record scene identities.
FACE_IDENTITY_LIVE_SECONDS = 30 * 60.0
FACE_CAPTURE_IDENTITY_OFFSET = 1_000_000_000
# A name sync that could not record anything waits this long to try again.
IDENTITY_SYNC_RETRY_SECONDS = 60.0
# Give the first recording pass priority. Even sustained storage pressure,
# a stuck optional service or a large backfill must not starve later work.
STARTUP_RETENTION_WAIT_SECONDS = 120.0
STARTUP_SPEECH_WAIT_SECONDS = 30.0
STARTUP_CACHE_WAIT_SECONDS = 60.0


def _route_provenance_from_event(
    event: object,
) -> tuple[tuple[str, ...], str, int]:
    """Return persisted route ancestry and its original incident identity."""
    if not isinstance(event, dict):
        return (), "", 0
    try:
        objects = json.loads(str(event.get("objects_json") or "[]"))
    except (TypeError, ValueError):
        return (), "", 0
    if not isinstance(objects, list):
        return (), "", 0
    for item in objects:
        if not isinstance(item, dict):
            continue
        qualification = item.get("motion_qualification")
        if not isinstance(qualification, dict):
            continue
        features = qualification.get("features")
        if not isinstance(features, dict):
            continue
        watch = features.get("route_detection_watch")
        if not isinstance(watch, dict):
            continue
        path = watch.get("route_path")
        if not isinstance(path, (list, tuple)):
            continue
        normalized = tuple(
            value
            for value in (str(camera_id).strip() for camera_id in path)
            if value
        )
        if normalized:
            origin_camera_id = str(
                watch.get("origin_camera_id")
                or watch.get("source_camera_id")
                or ""
            ).strip()
            try:
                origin_event_id = int(
                    watch.get("origin_event_id")
                    or watch.get("source_event_id")
                    or 0
                )
            except (TypeError, ValueError):
                origin_event_id = 0
            return normalized, origin_camera_id, origin_event_id
    return (), "", 0


class ManagerShutdownIncompleteError(RuntimeError):
    """Camera-owned work remains active, so shared services must stay alive."""

    def __init__(self, error: CameraFleetOperationError | str) -> None:
        self.fleet_error = error if isinstance(error, CameraFleetOperationError) else None
        residuals = (", ".join(error.residual_camera_ids) or "unknown cameras") if self.fleet_error else error
        super().__init__(f"shutdown remains active: {residuals}")


class MotionReconfigurationIncompleteError(RuntimeError):
    """A replacement worker could not be retired safely.

    Continuing in-process replacement after this condition could create a
    third, unmanaged camera generation. The manager remains fenced until a
    full manager generation replacement.
    """


def validate_media_storage_configuration(config: AppConfig) -> None:
    if not config.media_storage.locations:
        raise ValueError("media_storage.locations requires at least one location")
    required_roles = {
        "recordings": "recordings",
        "snapshots": "snapshots",
        "motion_audits": "motion audits",
        "clips": "clips",
        "exports": "exports",
    }
    enabled_roles = {
        role
        for location in config.media_storage.locations
        if location.enabled
        for role in location.roles
    }
    missing_roles = [
        label for role, label in required_roles.items()
        if role not in enabled_roles
    ]
    if missing_roles:
        raise ValueError(
            "at least one enabled media location must accept: "
            + ", ".join(missing_roles)
        )


def validate_motion_pipeline_configuration(config: AppConfig) -> None:
    registry = build_builtin_motion_registry()
    targets = [("global", CameraMotionQualificationConfig())] + [
        (camera.id, camera.motion_qualification)
        for camera in config.cameras
    ]
    for camera_id, camera_config in targets:
        evidence = MotionEvidenceRepository(camera_id)
        factory = MotionPipelineFactory(
            registry=registry,
            dependencies=MotionStageDependencies(
                services={EVIDENCE_REPOSITORY_SERVICE: evidence},
            ),
        )
        pipelines: list[MotionPipeline] = []
        try:
            graphs = resolve_motion_pipeline_graphs(
                config.motion_qualification,
                camera_config,
            )
            pipelines.append(factory.create(
                camera_id,
                graphs.qualification,
                required_artifacts={"scoring"},
            ))
            pipelines.append(factory.create(
                camera_id,
                graphs.observation,
                required_artifacts={"source_evidence"},
            ))
            pipelines.append(factory.create(
                camera_id,
                graphs.fusion,
                initial_artifacts={"scoring"},
                required_artifacts={"scoring"},
            ))
        except ValueError as error:
            raise ValueError(
                f"invalid motion pipeline for camera {camera_id!r}: {error}"
            ) from error
        finally:
            for pipeline in reversed(pipelines):
                pipeline.close()


def validate_manager_configuration(config: AppConfig) -> None:
    config.validate_homekit()
    validate_media_storage_configuration(config)
    validate_motion_pipeline_configuration(config)


class AppManager:
    def __init__(
        self,
        config: AppConfig,
        database_write_lock: threading.RLock | None = None,
        media_sessions: MediaSessionManager | None = None,
        motion_pipeline_registry: MotionStageRegistry | None = None,
    ) -> None:
        validate_manager_configuration(config)
        # The process owns one builtin registry. Assign it before any startup
        # step that can fail so a generation cannot be observed without it.
        self.motion_pipeline_registry = (
            motion_pipeline_registry
            if motion_pipeline_registry is not None
            else build_builtin_motion_registry()
        )
        self.config = config
        self.media_session_generation = uuid.uuid4().hex
        self.media_sessions = media_sessions or MediaSessionManager()
        self.detection_watch = RouteDetectionWatch(
            config.detector.tracking.camera_transition_routes
        )
        self._motion_reconfiguration_fenced = False
        self._restored_detection_watches: list[Any] = []
        self._restored_watch_retry_lock = threading.Lock()
        self._restored_watch_retry_timer: threading.Timer | None = None
        self.storage_dir = Path(config.storage_dir)
        self.storage_dir.mkdir(parents=True, exist_ok=True)
        self.database_dir = Path(config.database_dir) if config.database_dir else self.storage_dir
        self.database_dir.mkdir(parents=True, exist_ok=True)
        self.database_write_lock = database_write_lock or threading.RLock()
        self.image_cache = LocalImageCache(self.database_dir / "image-cache")
        self.image_writer = DurableImageWriter(config.image_storage)
        self.media_storage = MediaStorageRegistry(self.storage_dir, config.media_storage)
        self.media_storage.configure_volume_identity(
            database_dir=self.database_dir,
            recording_index_dir=Path(config.recording_index_dir) if config.recording_index_dir else self.storage_dir,
        )
        self.events = EventStore(
            self.storage_dir,
            database_dir=self.database_dir,
            media_storage=self.media_storage,
            database_write_lock=self.database_write_lock,
            zone_alert_rules=self._zone_alert_rules,
        )
        self.ema_route_candidates = EmaRouteCandidateCache(
            self.database_dir / "ema-route-cache.sqlite3",
        )
        self._restore_detection_watches()
        self.telemetry = TelemetryStore(self.database_dir)
        self.appearance_index = AppearanceIndex(
            self.events.db_path, self.database_write_lock
        )
        self.semantic_index = SemanticIndex(
            self.events.db_path, self.database_write_lock,
            initial_warm_ready=self._startup_cache_ready,
        )
        self.recording = RecordingLifecycle(
            config=config,
            storage_dir=self.storage_dir,
            protected_recording_paths=self.events.protected_recording_paths,
            protected_recording_subset=self.events.protected_recording_subset,
            snapshot_retention_plan=self.events.snapshot_retention_plan,
            apply_snapshot_retention=self.events.apply_snapshot_retention,
            migrate_snapshot_sizes=self.events.migrate_snapshot_sizes,
            prepare_motion_history=self.events.prepare_motion_history,
            media_storage=self.media_storage,
            initial_plan_ready=self._startup_cameras_ready,
        )
        # Compatibility handle for media APIs and camera dependencies. Shared
        # lifecycle/reconfiguration ownership lives in ``self.recording``.
        self.recorder = self.recording.recorder
        self.go2rtc = Go2RtcAdapter()
        # Camera startup pacing is an internal safety policy. Keep external
        # FFmpeg admission and the startup coordinator on the same fixed cap.
        self._capture_open_limiter = CaptureOpenLimiter(
            CAMERA_STARTUP_MAX_CONCURRENCY
        )
        self.capture_backend = FfmpegCaptureBackend(
            self._capture_open_limiter,
            FfmpegCaptureOptions(
                ffmpeg_path=config.ffmpeg_path,
                rtsp_transport=config.capture_rtsp_transport,
                frame_transport=config.capture_frame_transport,
                # Live capture stays on the software bgr24 path. QSV on this
                # process shares the one render node with recorded evidence
                # frames and replaces their full-size snapshots with the
                # substream. hardware_acceleration still applies to those
                # recorded frames.
                hardware_acceleration="off",
                frame_rate=lambda: max(
                    self.config.motion_qualification.sample_fps,
                    self.config.detector.tracking.sample_fps,
                ),
            ),
        )
        self.state_events = StateEventBroker()
        self.activity_events = ActivityEventBus(self._publish_activity_transition)
        self.homekit = HomeKitService(config, self.media_sessions, self.media_session_generation,
            lambda camera_id: self.camera_fleet.camera_enabled(camera_id),
            lambda camera_id: self.camera_controls.detection_enabled(camera_id))
        try:
            self.incidents = IncidentLifecycle(
                self.events, self._publish_incident_notification,
            )
            self.inference = InferenceLifecycle(
                config=config.detector,
                semantic_config=config.semantic_search,
                storage_dir=self.storage_dir,
                events=self.events,
                appearance_index=self.appearance_index,
                semantic_index=self.semantic_index,
                event_publisher=self.publish_event,
                tracking_burst_guard=self._tracking_burst_available,
                tracking_window_provider=lambda event_id, event_at: recorded_tracking_window(
                    self.events.get(event_id) or {}, event_at,
                    before=self.config.event_clip_before_seconds,
                    after=self.config.event_clip_after_seconds,
                    activity_seconds=self.config.detector.tracking.max_session_seconds,
                ),
                database_dir=self.database_dir,
                media_storage=self.media_storage,
                database_write_lock=self.database_write_lock,
            )
        except BaseException:
            for label, operation in (
                ("recording lifecycle", self.recording.close),
                ("activity event bus", self.activity_events.close),
                ("state event broker", self.state_events.close),
            ):
                try:
                    operation()
                except Exception as error:
                    LOGGER.error(
                        "%s cleanup failed during inference construction: %s",
                        label,
                        redact_secret_text(error),
                    )
            raise
        # Stable compatibility handles used throughout the application. The
        # lifecycle replaces generations behind these supervisors, not the
        # supervisor objects themselves.
        self.detector = self.inference.detector
        self.person_reidentifier = self.inference.person_reidentifier
        self.motion_decision_handler_factory = MotionDecisionHandlerFactory(
            events=self.events,
            object_serializer=objects_to_json,
        )
        self.motion_object_detector_factory = RecordedMotionObjectDetectorFactory(
            detector=self.detector,
            recorder=self.recorder,
            decode_budget=RecordedDecodeBudget.from_detector_config(config.detector),
        )
        self.evidence_projection = EvidenceProjection(
            self.events, lambda: self.semantic_search, self.state_events,
            self._refresh_incident_notification,
        )
        # Regroups an episode's sightings by its tracks once tracking is done.
        # scene_repair_enabled and scene_repair_max_sightings apply live: the
        # worker reads the current configuration on every poll.
        self.scene_repair = SceneRepairWorker(self.events, settings=lambda: self.config.detector.tracking)
        # Idle unless detector.face_capture_enabled; reads the config each pass.
        self.face_capture = FaceCaptureService(
            config=lambda: self.config,
            events_db_path=self.events.db_path,
            inference=lambda: self.detector,
            recording_rows=lambda *args, **kwargs: self.recorder.recording_rows_between(*args, **kwargs),
            on_identities=self._face_capture_identities,
            on_sync_queued=self._start_identity_sync,
        )
        # Names Smart Search crops with the operator's object classifiers
        # (docs/engineering/vehicle-classification-design.md). Reads the config each pass.
        self.object_classes = ObjectClassificationService(
            events=self.events,
            semantic_index=self.semantic_index,
            semantic_search=lambda: self.semantic_search,
            enabled=lambda: bool(self.config.semantic_search.enabled and self.config.semantic_search.object_classifiers),
            storage_dir=self.storage_dir,
            media_storage=self.media_storage,
            on_changes=self._object_class_changes,
            initial_prune_ready=self._startup_prune_ready,
        )
        self.database_retention = DatabaseRetention(
            self.events, lambda: self.config.database_retention,
        )
        # Shadow run (clean-slate incident design, step 1): built only when
        # enabled, in start_all, so a disabled flag adds nothing at all.
        self.shadow_run: Any = None
        try:
            self.mqtt = MqttLifecycle(config.mqtt, self._build_mqtt_service)
        except BaseException:
            for label, operation in (
                ("inference lifecycle", self.inference.close),
                ("recording lifecycle", self.recording.close),
                ("activity event bus", self.activity_events.close),
                ("state event broker", self.state_events.close),
            ):
                try:
                    operation()
                except Exception as error:
                    LOGGER.error(
                        "%s cleanup failed during MQTT construction: %s",
                        label,
                        redact_secret_text(error),
                    )
            raise
        # One worker records names changed on the People page (queued in the
        # face capture store).
        self._identity_sync_lock = threading.Lock()
        self._identity_sync_running = False
        # Serializes replacing speech against final shutdown stopping it.
        self._speech_swap_lock = threading.Lock()
        self._speech_closed = False
        # Construction is inert (no database, model, or process) until start.
        self.speech = self._build_speech(config)
        self._process_started_monotonic = time.monotonic()
        self._process_started_at = datetime.now(timezone.utc).isoformat()
        self._lifecycle_lock = threading.RLock()
        # Camera, recording, and detection preferences are restored by the
        # control service. In-process reloads explicitly transfer the same
        # snapshot before the replacement manager starts.
        self._stopping = False
        self._started = False
        self._closed = False
        self._startup_services_ready = False
        self._startup_read_deadline = 0.0
        self._startup_timings: dict[str, float] = {}
        camera_startup = CameraStartupCoordinator(
            max_concurrency=CAMERA_STARTUP_MAX_CONCURRENCY,
            readiness_timeout_seconds=CAMERA_STARTUP_FIRST_FRAME_TIMEOUT_SECONDS,
            recorder_settle_seconds=CAMERA_STARTUP_RECORDER_SETTLE_SECONDS,
        )
        self.motion_evidence: dict[str, MotionEvidenceRepository] = {}
        # Keep the established two-camera CPU ceiling by default, but dispatch
        # those slots fairly so continuous EMA work from one camera cannot
        # starve another. Operators can raise this on a larger NVR.
        self._motion_analysis_limiter = FairMotionAnalysisLimiter(
            self.config.motion_qualification.max_concurrent_analysis
        )
        workers: dict[str, CameraWorker] = {}
        try:
            for camera in self._unique_cameras():
                workers[camera.id] = self._create_camera_worker(camera)
        except BaseException:
            for worker in reversed(tuple(workers.values())):
                try:
                    worker.close()
                except Exception as error:
                    LOGGER.error(
                        "camera cleanup failed during manager construction: %s",
                        redact_secret_text(error),
                    )
            for label, callback in (
                ("MQTT", self.mqtt.stop),
                ("inference lifecycle", self.inference.close),
                ("recording lifecycle", self.recording.close),
                ("activity event bus", self.activity_events.close),
                ("state event broker", self.state_events.close),
            ):
                try:
                    callback()
                except Exception as error:
                    LOGGER.error(
                        "%s cleanup failed during manager construction: %s",
                        label,
                        redact_secret_text(error),
                    )
            raise
        self.workers = workers
        self.inference.bind_workers(self.workers)
        self.camera_fleet = CameraFleetLifecycle(
            cameras=tuple(self._unique_cameras()),
            workers=self.workers,
            recorder=self.recorder,
            startup=camera_startup,
            state_publisher=self.mqtt,
        )
        self.database_health = DatabaseHealth(
            self.telemetry, self.recorder.index_path, self.media_storage.volume_gate().store.path,
            self.database_write_lock,
            # The shadow run's file is monitored only while the shadow run is on.
            optional={
                **({"shadow": self.database_dir / "shadow-run.sqlite3"}
                   if getattr(getattr(config, "shadow_run", None), "enabled", False) else {}),
                # Incident records: monitored only while incident_records is on.
                **({"records": self.database_dir / "incident-records.sqlite3"}
                   if getattr(getattr(config, "incident_records", None), "enabled", False) else {}),
            } or None,
        )
        self.runtime_monitor = ApplicationRuntimeMonitor(
            sample_database_sizes=self.database_health.sample_sizes,
            inference=self.inference,
            telemetry_store=self.telemetry,
            state_events=self.state_events,
            camera_statuses=self.statuses,
            reap_detection_stops=self._reap_detection_stops,
            storage_status=self.recorder.retention_status,
            camera_startup_status=self.camera_fleet.status,
        )
        self.camera_controls = CameraControlService(
            cameras=tuple(self._unique_cameras()),
            workers=self.workers,
            recording=self.recording,
            fleet=self.camera_fleet,
            mqtt=self.mqtt,
            runtime_monitor=self.runtime_monitor,
            state_path=self.database_dir / "runtime_state.json",
        )

    def _publish_activity_transition(
        self,
        transition: ActivityTransition,
    ) -> None:
        payload = transition.to_payload()
        self.state_events.publish("activity", payload)
        mqtt = getattr(self, "mqtt", None)
        if mqtt is not None:
            mqtt.publish(
                f"camera/{transition.camera_id}/activity",
                payload,
                retain=True,
            )

    def _tracking_burst_available(self) -> bool:
        """Allow the optional extra tracker only while inference and memory are healthy."""
        if getattr(self, "_stopping", False) or getattr(self, "_closed", False):
            return False
        detector = getattr(self, "detector", None)
        if detector is None:
            # The limiter is assembled with the inference lifecycle. Deny a
            # burst if a future implementation evaluates the guard before the
            # manager has published its stable detector handle.
            return False
        try:
            if not detector.object_inference_idle():
                return False
            _total, _used, memory_percent = system_memory_usage()
            return memory_percent <= 0.0 or memory_percent < 85.0
        except Exception:
            LOGGER.exception("could not evaluate adaptive tracking burst capacity")
            return False

    def _restore_detection_watches(self) -> None:
        """Rebuild unexpired route windows from locally durable incidents."""
        routes = tuple(self.config.detector.tracking.camera_transition_routes)
        maximum_window = max(
            (float(route.max_seconds) for route in routes if route.enabled),
            default=0.0,
        )
        if maximum_window <= 0.0:
            return
        now = datetime.now(timezone.utc)
        start = datetime.fromtimestamp(
            now.timestamp() - maximum_window,
            timezone.utc,
        ).isoformat()
        for event in self.events.between(start, now.isoformat(), limit=200000):
            try:
                objects = json.loads(str(event.get("objects_json") or "[]"))
            except (TypeError, ValueError):
                continue
            eligible = [
                item
                for item in objects
                if isinstance(item, dict)
                and item.get("label")
                and item.get("incident_eligible") is not False
            ] if isinstance(objects, list) else []
            if not eligible:
                continue
            try:
                event_at = datetime.fromisoformat(
                    str(event.get("created_at") or "")
                ).timestamp()
                route_path, origin_camera_id, origin_event_id = (
                    _route_provenance_from_event(event)
                )
                observe_kwargs = {
                    "camera_id": str(event.get("camera_id") or ""),
                    "event_id": int(event.get("id") or 0),
                    "event_at": event_at,
                    "objects": eligible,
                }
                if route_path:
                    observe_kwargs["route_path"] = route_path
                if origin_camera_id and origin_event_id > 0:
                    observe_kwargs["origin_camera_id"] = origin_camera_id
                    observe_kwargs["origin_event_id"] = origin_event_id
                created = self.detection_watch.observe_incident(
                    **observe_kwargs,
                )
                for watch in created:
                    route_target_admitted = getattr(
                        self.events,
                        "route_target_admitted",
                        None,
                    )
                    already_admitted = (
                        route_target_admitted(
                            watch.origin_camera_id,
                            watch.origin_event_id,
                            watch.target_camera_id,
                        )
                        if callable(route_target_admitted)
                        else False
                    )
                    if already_admitted is True:
                        self.detection_watch.consume_origin(
                            watch.target_camera_id,
                            watch.origin_camera_id,
                            watch.origin_event_id,
                        )
                    elif self.events.route_watch_consumed(
                        watch.target_camera_id,
                        watch.source_event_id,
                    ):
                        self.detection_watch.consume(
                            watch.target_camera_id,
                            watch.source_event_id,
                        )
                    else:
                        self._restored_detection_watches.append(watch)
            except (TypeError, ValueError):
                continue

    def _route_target_admitted(
        self,
        target_camera_id: str,
        origin_camera_id: str,
        origin_event_id: int,
    ) -> bool:
        consumed = self.detection_watch.consume_origin(
            target_camera_id,
            origin_camera_id,
            origin_event_id,
        )
        for watch in consumed:
            self.events.mark_route_watch_consumed(
                watch.target_camera_id,
                watch.source_event_id,
            )
        return bool(consumed)

    def _replay_restored_detection_watches(self) -> None:
        """Join restored route windows with durable EMA after workers exist."""
        retry_lock = getattr(self, "_restored_watch_retry_lock", None)
        if retry_lock is None:
            retry_lock = threading.Lock()
            self._restored_watch_retry_lock = retry_lock
        with retry_lock:
            pending = getattr(self, "_restored_detection_watches", None)
            if not pending:
                return
            restored = tuple(pending)
            pending.clear()
        retry: list[Any] = []
        now = time.time()
        for watch in restored:
            if not self.detection_watch.is_active(watch, now):
                continue
            target = self.workers.get(watch.target_camera_id)
            if target is None:
                retry.append(watch)
                continue
            try:
                replayed = target.consider_route_detection_watch(watch)
            except Exception:
                retry.append(watch)
                LOGGER.exception(
                    "restored route detection replay failed for camera=%s event=%s",
                    watch.target_camera_id,
                    watch.source_event_id,
                )
            else:
                if not replayed:
                    retry.append(watch)
        # Live admission or a route reload can consume this exact instance
        # while the target is reading its durable pre-roll.
        retry = [watch for watch in retry if self.detection_watch.is_active(watch, time.time())]
        if retry:
            with retry_lock:
                known = {
                    (item.target_camera_id, item.source_event_id)
                    for item in pending
                }
                pending.extend(
                    item
                    for item in retry
                    if (item.target_camera_id, item.source_event_id) not in known
                )
            self._schedule_restored_watch_retry()

    def _schedule_restored_watch_retry(self) -> None:
        if not getattr(self, "_started", False) or getattr(self, "_stopping", False):
            return
        with self._restored_watch_retry_lock:
            timer = self._restored_watch_retry_timer
            if timer is not None and timer.is_alive():
                return
            timer = threading.Timer(2.0, self._retry_restored_detection_watches)
            timer.daemon = True
            self._restored_watch_retry_timer = timer
            timer.start()

    def _retry_restored_detection_watches(self) -> None:
        with self._restored_watch_retry_lock:
            self._restored_watch_retry_timer = None
        if getattr(self, "_stopping", False) or getattr(self, "_closed", False):
            return
        self._replay_restored_detection_watches()

    def _create_camera_worker(self, camera: CameraConfig) -> CameraWorker:
        # The worker owns its settings: a live update such as a zone edit must
        # not change the published configuration before it is saved.
        camera = camera.model_copy(deep=True)
        motion_config = self.config.motion_qualification
        override = camera.motion_qualification
        graphs = resolve_motion_pipeline_graphs(motion_config, override)
        evidence = MotionEvidenceRepository(
            camera.id,
            max_samples_per_source=motion_config.motion_ring_size(),
        )
        self.motion_evidence[camera.id] = evidence
        dependencies = MotionStageDependencies(
            services={EVIDENCE_REPOSITORY_SERVICE: evidence},
        )
        factory = MotionPipelineFactory(
            registry=self.motion_pipeline_registry,
            dependencies=dependencies,
            observer=LoggingMotionPipelineObserver(),
        )
        pipelines: list[MotionPipeline] = []
        try:
            qualification_pipeline = factory.create(
                camera.id,
                graphs.qualification,
                required_artifacts={"scoring"},
            )
            pipelines.append(qualification_pipeline)
            observation_pipeline = factory.create(
                camera.id,
                graphs.observation,
                required_artifacts={"source_evidence"},
            )
            pipelines.append(observation_pipeline)
            fusion_pipeline = factory.create(
                camera.id,
                graphs.fusion,
                initial_artifacts={"scoring"},
                required_artifacts={"scoring"},
            )
            pipelines.append(fusion_pipeline)
            return CameraWorker(
                camera,
                self.storage_dir,
                motion_config,
                self.publish_event,
                activity_events=self.activity_events,
                media_sessions=self.media_sessions,
                media_session_generation=self.media_session_generation,
                motion_pipeline=qualification_pipeline,
                motion_observation_pipeline=observation_pipeline,
                motion_fusion_pipeline=fusion_pipeline,
                motion_evidence=evidence,
                motion_pipeline_origins=graphs.origins,
                motion_decision_handler_factory=self.motion_decision_handler_factory,
                motion_object_detector_factory=self.motion_object_detector_factory,
                object_tracking_session_factory=self.inference.tracking_factory,
                motion_analysis_limiter=self._motion_analysis_limiter,
                image_writer=self.image_writer,
                onvif_cache_dir=self.database_dir / "onvif",
                capture_backend=self.capture_backend,
                media_storage=self.media_storage,
                route_detection_watch=self.detection_watch.match,
                route_target_admitted=self._route_target_admitted,
                record_ema_route_candidate=self.ema_route_candidates.submit,
                load_ema_route_candidates=self.ema_route_candidates.between,
                is_route_target=self.detection_watch.is_inbound_target,
            )
        except BaseException:
            for pipeline in reversed(pipelines):
                pipeline.close()
            raise

    def _start_shadow_run(self) -> None:
        """Start the shadow run when enabled. It must never affect startup."""
        settings_config = getattr(self.config, "shadow_run", None)
        if settings_config is None or not settings_config.enabled:
            return
        try:
            from .shadow_run.runtime import ShadowRuntime
            from .shadow_run.settings import ShadowSettings

            record: dict[str, Any] = dict(settings_config.thresholds)
            record["pictures_enabled"] = bool(settings_config.pictures)
            shadow_settings = ShadowSettings.from_record(record)
            records = None
            records_config = getattr(self.config, "incident_records", None)
            if records_config is not None and records_config.enabled:
                try:
                    from .incident_records.service import IncidentRecords
                    from .incident_records.settings import RecordSettings

                    records = IncidentRecords(
                        self.database_dir, RecordSettings.from_record(dict(records_config.thresholds)),
                        shadow_settings=shadow_settings,
                    )
                except Exception as error:
                    LOGGER.warning("Incident records did not start: %s", type(error).__name__)
            runtime = ShadowRuntime(self, shadow_settings, records=records)
            runtime.start()
            self.shadow_run = runtime
        except Exception as error:
            LOGGER.warning("Shadow run did not start: %s", type(error).__name__)
            self.shadow_run = None

    def _unique_cameras(self):
        seen: set[str] = set()
        for camera in self.config.cameras:
            if camera.id in seen:
                continue
            seen.add(camera.id)
            yield camera

    def _reap_detection_stops(self) -> None:
        # Skip this poll during replacement or shutdown. In particular, the
        # shutdown owner can be waiting for this monitor thread to exit.
        if not self._lifecycle_lock.acquire(blocking=False):
            return
        try:
            if self._stopping or self._closed:
                return
            for worker in self.workers.values():
                worker.lifecycle.reap_detection_stop()
        finally:
            self._lifecycle_lock.release()

    def recording_enabled(self, camera_id: str) -> bool:
        return self.camera_controls.recording_enabled(camera_id)

    def detection_enabled(self, camera_id: str) -> bool:
        return self.camera_controls.detection_enabled(camera_id)

    def set_recording(self, camera_id: str, enabled: bool) -> bool:
        return self.camera_controls.set_recording(camera_id, enabled)

    def set_detection(self, camera_id: str, enabled: bool) -> bool:
        changed = self.camera_controls.set_detection(camera_id, enabled)
        self._refresh_speech()
        return changed

    def runtime_preferences(self) -> dict[str, dict[str, bool]]:
        return self.camera_controls.snapshot()

    def apply_runtime_preferences(
        self,
        preferences: dict[str, dict[str, bool]],
        *,
        persist: bool = False,
    ) -> None:
        self.camera_controls.apply(preferences, persist=persist)

    def start_all(self) -> None:
        with self._lifecycle_lock:
            if self._closed:
                raise RuntimeError("application manager is closed")
            if self._stopping:
                raise RuntimeError("application manager is still stopping")
            if self._started:
                return
            self._stopping = False
            self._startup_services_ready = False
            startup_started = time.monotonic()
            self._startup_read_deadline = startup_started + STARTUP_RETENTION_WAIT_SECONDS
            phase_started = startup_started
            try:
                self.ema_route_candidates.start()
                # Rewrite the restored or explicitly transferred snapshot so
                # removed cameras are pruned before startup admission.
                self.camera_controls.persist()
                self.inference.start_core()
                self._startup_timings = {
                    "inference_seconds": round(time.monotonic() - phase_started, 3),
                }
                cameras = list(self._unique_cameras())
                recording_timings = self.recording.start_services(
                    cameras,
                    self.camera_fleet.recorder_keys(),
                )
                self._startup_timings["recorder_cleanup_seconds"] = round(
                    recording_timings.cleanup_seconds, 3
                )
                preferences = self.camera_controls.startup_preferences()
                startup_tasks = self.camera_fleet.prepare_startup(
                    camera_enabled=preferences["camera_enabled"],
                    recording_enabled=preferences["recording_enabled"],
                    detection_enabled=preferences["detection_enabled"],
                    recording_is_enabled=self.recording_enabled,
                )
                self._replay_restored_detection_watches()
                self._startup_timings["recorder_services_seconds"] = round(
                    recording_timings.services_seconds, 3
                )
                # Publish discovery only after persisted recording/detection preferences
                # have been applied to every worker.
                phase_started = time.monotonic()
                self.incidents.start()
                self.mqtt.start()
                self.mqtt.set_server_lifecycle("starting")
                self.runtime_monitor.start()
                self._startup_timings["mqtt_seconds"] = round(
                    time.monotonic() - phase_started,
                    3,
                )
                self._started = True
                self.evidence_projection.start()
                if getattr(self, "scene_repair", None) is not None:
                    self.scene_repair.start()
                if getattr(self, "database_retention", None) is not None:
                    self.database_retention.start()
                self._start_shadow_run()
                if getattr(self, "face_capture", None) is not None:
                    self.face_capture.start()
                    self._resume_identity_sync()
                if getattr(self, "object_classes", None) is not None:
                    self.object_classes.start()
                self.camera_fleet.start_admission(
                    startup_tasks,
                    on_complete=self._camera_startup_completed,
                )
                self._start_speech()
                if getattr(self, "homekit", None) is not None:
                    self.homekit.start()
                phase_started = time.monotonic()
                self.inference.start_auxiliary()
                self._startup_timings["auxiliary_services_seconds"] = round(
                    time.monotonic() - phase_started,
                    3,
                )
                self._startup_timings["application_ready_seconds"] = round(
                    time.monotonic() - startup_started,
                    3,
                )
                self._startup_services_ready = True
                self._mark_running_if_startup_complete()
                LOGGER.info(
                    "SurvNG application ready in %.2fs; camera admission continues in background (%s)",
                    self._startup_timings["application_ready_seconds"],
                    self._startup_timings,
                )
            except BaseException:
                self._stopping = True
                try:
                    self._shutdown_components()
                except Exception:
                    # A later stop must still reach any surviving components.
                    LOGGER.exception("application startup rollback was incomplete")
                else:
                    self._closed = True
                self._started = False
                raise

    def _startup_cameras_ready(self) -> bool:
        return self._startup_services_ready and not self._stopping and self.wait_for_camera_startup(0)

    def _startup_retention_ready(self) -> bool:
        # These probes run on the existing background workers. Never wait
        # on the manager lifecycle lock while shutdown may be joining them.
        return time.monotonic() >= self._startup_read_deadline or (
            self._startup_cameras_ready() and self.recorder.retention_status()["state"] == "idle"
        )

    def _startup_cache_ready(self) -> bool:
        return time.monotonic() >= self._startup_read_deadline + STARTUP_SPEECH_WAIT_SECONDS or (
            self._startup_retention_ready() and not self.speech.initial_retention_pending
        )

    def _startup_prune_ready(self) -> bool:
        deadline = self._startup_read_deadline + STARTUP_SPEECH_WAIT_SECONDS + STARTUP_CACHE_WAIT_SECONDS
        return time.monotonic() >= deadline or not self.semantic_index.initial_warm_pending

    def _build_speech(self, config: AppConfig) -> SpeechLifecycle:
        return SpeechLifecycle(
            config,
            database_dir=self.database_dir,
            camera_enabled=self._speech_camera_active,
            audio_available=self._speech_audio_available,
            publish=self.mqtt.publish,
            episode_windows=lambda camera_id, start, end: self.events.scene_episode_windows_overlapping(camera_id, start, end),
            recording_windows=self._speech_recording_ranges,
            request_incident_check=self._speech_incident_check,
            initial_retention_ready=self._startup_retention_ready,
        )

    def reconfigure_speech(self, config: AppConfig) -> None:
        """Replace speech listening alone; cameras and recorders keep running."""
        with self._lifecycle_lock:
            if self._stopping or self._closed:
                raise RuntimeError("application manager is stopping")
            running = self._started
        with self._speech_swap_lock:
            if self._speech_closed:
                raise RuntimeError("application manager is stopping")
            previous = getattr(self, "speech", None)
            replacement = self._build_speech(config)
            if previous is not None:
                previous.stop()
            self.speech = replacement
            if running:
                self._start_speech()
        try:
            # Home Assistant shows speech entities only for listening cameras.
            self._mqtt_connected()
        except Exception:
            LOGGER.exception("MQTT discovery refresh failed after speech reconfiguration")

    def _start_speech(self) -> None:
        speech = getattr(self, "speech", None)
        if speech is None:
            return
        try:
            speech.start()
        except Exception:
            # Optional enrichment: never block surveillance startup.
            LOGGER.exception("Speech listening failed to start")

    def _speech_camera_active(self, camera_id: str) -> bool:
        # Speech is detection: it listens only while the camera is powered on
        # and its Detection switch is on.
        return bool(
            self.camera_fleet.camera_enabled(camera_id)
            and self.camera_controls.detection_enabled(camera_id)
        )

    def _refresh_speech(self) -> None:
        speech = getattr(self, "speech", None)
        if speech is not None:
            speech.refresh()

    def _speech_incident_check(self, camera_id: str, started_at: float) -> bool:
        """Ask the camera's motion pipeline for an incident check (speech thread)."""
        if not self._speech_camera_active(camera_id):
            return False
        worker = getattr(self, "workers", {}).get(camera_id)
        handle = getattr(worker, "handle_speech", None)
        if handle is None:
            return False
        return bool(handle(datetime.fromtimestamp(started_at, timezone.utc)))

    def _speech_recording_ranges(
        self, camera_id: str, start: float, end: float, windows: list[tuple[float, float]] | None = None,
    ) -> list[tuple[float, float]]:
        if windows is not None:
            return self.recorder.recording_ranges_for_windows(camera_id, start, end, windows)
        ranges: list[tuple[float, float]] = []
        for source in ("main", "live"):
            availability = self.recorder.recording_availability_between(
                camera_id, start, end, source, discover_missing=False,
            )
            ranges.extend(
                (float(item["start_epoch"]), float(item["end_epoch"]))
                for item in availability.get("ranges", [])
            )
        return ranges

    def _speech_audio_available(self, camera) -> bool | None:
        info = self.recorder.audio_stream_info(camera, camera.speech.source)
        if not info.known:
            return None
        return bool(info.codec)

    def attach_incident_speech(self, incidents: list[dict]) -> list[dict]:
        """Add speech counts (never text) to incident payloads in place."""
        speech = getattr(self, "speech", None)
        ids = [str(item.get("incident_id") or item.get("id") or "") for item in incidents if isinstance(item, dict)]
        ids = [item for item in ids if item]
        if speech is None or not ids:
            return incidents
        try:
            summaries = speech.incident_speech(self.events.scene_episode_windows(ids))
        except Exception:
            # Speech is enrichment; incident pages must load without it.
            LOGGER.warning("Speech could not be attached to incidents", exc_info=True)
            return incidents
        for item in incidents:
            if not isinstance(item, dict):
                continue
            summary = summaries.get(str(item.get("incident_id") or item.get("id") or ""))
            if summary:
                item["speech"] = summary
        return incidents

    def speech_incident_ids(self, segments: list[dict]) -> None:
        """Add the overlapping incident id to transcript rows (admin API only)."""
        for segment in segments:
            try:
                start = datetime.fromisoformat(str(segment["started_at"])).timestamp()
                end = datetime.fromisoformat(str(segment["ended_at"])).timestamp()
                ids = self.events.scene_incident_ids_overlapping(
                    segment["camera_id"], start - ATTACH_PAD_SECONDS, end + ATTACH_PAD_SECONDS,
                )
            except Exception:
                ids = []
            segment["incident_id"] = ids[0] if ids else None

    def speech_status(self) -> dict:
        speech = getattr(self, "speech", None)
        if speech is None:
            return {"enabled": False, "state": "disabled", "reason": "", "cameras": {}, "transcriber": None, "models": None}
        return speech.status()

    def _camera_startup_completed(self) -> None:
        self._replay_restored_detection_watches()
        self._mark_running_if_startup_complete()

    def _mark_running_if_startup_complete(self) -> None:
        if (
            self._stopping
            or self._closed
            or not self._started
            or not self._startup_services_ready
            or not self.camera_fleet.status().get("complete")
        ):
            return
        self.mqtt.set_server_lifecycle("running")

    def wait_for_camera_startup(self, timeout: float | None = None) -> bool:
        return self.camera_fleet.wait(timeout)

    def camera_startup_status(self) -> dict[str, object]:
        return {
            **self.camera_fleet.status(),
            "application_startup": dict(self._startup_timings),
            "ema_route_cache": self.ema_route_candidates.status(),
        }

    def stop_all(self) -> None:
        self.stop_all_with_runtime_preferences()

    def stop_all_with_runtime_preferences(self) -> dict[str, dict[str, bool]]:
        with self._lifecycle_lock:
            if self._closed:
                return self.runtime_preferences()
            self._stopping = True
            try:
                preferences = self._shutdown_components()
            except ManagerShutdownIncompleteError:
                # Keep the manager retryable and, critically, keep shared
                # inference/recording dependencies alive beneath residual
                # camera workers. The process supervisor owns the hard limit.
                self._started = False
                raise
            except BaseException:
                self._started = False
                # A failed close is not a completed lifecycle transition.
                # Preserve the owner so shutdown can be retried.
                raise
            self._started = False
            self._closed = True
            return preferences

    def release_onvif_subscriptions(self) -> None:
        """Stop ONVIF listeners early while leaving video and recorders running."""
        with self._lifecycle_lock:
            if self._closed:
                return
            self.camera_fleet.quiesce_onvif()

    def _shutdown_components(self) -> dict[str, dict[str, bool]]:
        errors: list[tuple[str, Exception]] = []

        retry_timer = getattr(self, "_restored_watch_retry_timer", None)
        if retry_timer is not None:
            retry_timer.cancel()
            self._restored_watch_retry_timer = None

        def attempt(label: str, callback) -> None:
            try:
                callback()
            except Exception as exc:
                errors.append((label, exc))
                LOGGER.exception("SurvNG shutdown step failed: %s", label)

        started = time.monotonic()
        if getattr(self, "homekit", None) is not None:
            # Retain this generation and its dependencies if an owned worker
            # cannot be drained; a replacement must not share its identity.
            self.homekit.close()
        preferences = self.camera_controls.quiesce()
        self.ema_route_candidates.close_admission()
        media_sessions = getattr(self, "media_sessions", None)
        if media_sessions is not None:
            media_sessions.cancel_generation(
                getattr(self, "media_session_generation", ""),
                "manager_stopping",
            )
        self.mqtt.set_server_lifecycle("stopping", refresh_status=False)
        activity_events = getattr(self, "activity_events", None)
        if activity_events is not None:
            attempt("activity event bus", activity_events.close)
        LOGGER.info(
            "SurvNG shutdown: cancelling camera admission and releasing ONVIF subscriptions"
        )
        try:
            self.release_onvif_subscriptions()
        except CameraFleetOperationError as error:
            if error.residual_camera_ids:
                raise ManagerShutdownIncompleteError(error) from None
            errors.extend(
                (f"camera ONVIF {failure.label}", failure.error)
                for failure in error.failures
            )
        attempt("runtime monitor", self.runtime_monitor.stop)
        if getattr(self, "shadow_run", None) is not None:
            attempt("shadow run", self.shadow_run.stop)
            self.shadow_run = None
        if getattr(self, "database_retention", None) is not None:
            attempt("database retention", self.database_retention.stop)
        if getattr(self, "face_capture", None) is not None:
            attempt("face capture", self.face_capture.stop)
        if getattr(self, "object_classes", None) is not None:
            attempt("object classification", self.object_classes.stop)
        speech_swap_lock = getattr(self, "_speech_swap_lock", None)
        if speech_swap_lock is not None:
            # Waits for a replacement in progress, then stops whichever runs.
            with speech_swap_lock:
                self._speech_closed = True
                speech = getattr(self, "speech", None)
        else:
            speech = getattr(self, "speech", None)
        if speech is not None:
            LOGGER.info("SurvNG shutdown: stopping speech listeners")
            attempt("speech listeners", speech.stop)
        if getattr(self, "scene_repair", None) is not None:
            try:
                self.scene_repair.stop()
            except Exception as error:
                raise ManagerShutdownIncompleteError("scene subject repair") from error
        if getattr(self, "evidence_projection", None) is not None:
            try:
                self.evidence_projection.stop()
            except Exception as error:
                raise ManagerShutdownIncompleteError("evidence projections") from error
        LOGGER.info("SurvNG shutdown: stopping MQTT command intake")
        attempt("MQTT", self.mqtt.stop)
        LOGGER.info("SurvNG shutdown: stopping camera and ONVIF workers")
        try:
            self.camera_fleet.stop_workers()
        except CameraFleetOperationError as error:
            if error.residual_camera_ids:
                raise ManagerShutdownIncompleteError(error) from None
            errors.extend(
                (f"camera {failure.label}", failure.error)
                for failure in error.failures
            )

        attempt(
            "EMA route candidate cache",
            lambda: self.ema_route_candidates.close(timeout=2.0),
        )

        LOGGER.info("SurvNG shutdown: stopping inference lifecycle")
        attempt("inference lifecycle", self.inference.close)

        LOGGER.info("SurvNG shutdown: stopping recorder processes")
        attempt("recording lifecycle", self.recording.close)
        attempt("incident notifications", self.incidents.close)
        attempt("state event broker", self.state_events.close)
        LOGGER.info("SurvNG shutdown complete in %.2fs", time.monotonic() - started)
        if errors:
            labels = ", ".join(label for label, _exc in errors)
            raise RuntimeError(
                f"one or more shutdown steps failed: {labels}"
            ) from None
        return preferences

    def camera(self, camera_id: str):
        return self.camera_fleet.camera(camera_id)

    def start_camera(self, camera_id: str) -> bool:
        started = self.camera_controls.start_camera(camera_id)
        self._refresh_speech()
        return started

    def stop_camera(self, camera_id: str) -> bool:
        media_sessions = getattr(self, "media_sessions", None)
        if media_sessions is not None:
            media_sessions.cancel_camera(
                camera_id,
                "camera_power_off",
                kinds={
                    MediaSessionKind.GO2RTC_WEBRTC,
                    MediaSessionKind.GO2RTC_MSE,
                    MediaSessionKind.MJPEG,
                    MediaSessionKind.SNAPSHOT,
                    MediaSessionKind.CAPTURE_LIVE,
                    MediaSessionKind.CAPTURE_MAIN,
                },
            )
        stopped = self.camera_controls.stop_camera(camera_id)
        self._refresh_speech()
        return stopped

    def update_camera_zones(
        self,
        camera_id: str,
        zones: list[DetectionZone],
        previous_zones: list[dict],
    ) -> bool:
        worker = self.workers.get(camera_id)
        if worker is None:
            return False
        worker.update_zones(zones)
        self.mqtt.remove_zone_discovery(camera_id, previous_zones, self.detector.labels)
        # The caller publishes the configuration only after saving it, so it
        # still holds the previous zones.
        self._mqtt_connected(applied_zones={camera_id: zones})
        return True

    def _mqtt_power_command(self, camera_id: str, turn_on: bool) -> bool:
        return self.start_camera(camera_id) if turn_on else self.stop_camera(camera_id)

    def _build_mqtt_service(self, mqtt_config: MqttConfig) -> MqttService:
        return MqttService(
            mqtt_config,
            self._mqtt_power_command,
            self.set_recording,
            self.set_detection,
            self._mqtt_connected,
            self._mqtt_server_status,
        )

    def reconfigure_mqtt(self, mqtt_config: MqttConfig) -> None:
        """Replace only the MQTT runtime, leaving cameras and recorders untouched."""
        with self._lifecycle_lock:
            if self._stopping or self._closed:
                raise RuntimeError("application manager is stopping")
            running = self._started
        # Do not hold the manager lock while the old MQTT command worker
        # drains: a command already in flight may need that same lock to finish.
        # MqttLifecycle serializes cutover against stop(), and this guard is
        # evaluated only after that lifecycle lock has been acquired.
        self.mqtt.reconfigure(
            mqtt_config,
            running=running,
            allowed=lambda: not self._stopping and not self._closed,
        )

    @staticmethod
    def _detector_runtime_ready(status: dict[str, object]) -> bool:
        """Normalize readiness across legacy and isolated detector payloads."""
        explicit_ready = status.get("ready")
        if explicit_ready is not None:
            return bool(explicit_ready)
        if status.get("enabled") is False:
            return False
        backend_loaded = bool(
            status.get("loaded_backend")
            or status.get("openvino_loaded")
            or status.get("opencv_loaded")
            or status.get("coreml_loaded")
        )
        isolation = status.get("isolation")
        if isinstance(isolation, dict) and isolation.get("enabled"):
            return backend_loaded and bool(isolation.get("worker_alive"))
        return backend_loaded

    def _mqtt_server_status(self) -> dict[str, dict[str, object]]:
        """Build a bounded MQTT snapshot without scanning recording storage."""
        statuses = self.statuses()
        startup = self.camera_fleet.status()
        startup_counts = dict(startup.get("counts") or {})
        startup_active = bool(startup.get("active"))
        enabled_ids = {
            camera.id
            for camera in self._unique_cameras()
            if self.camera_controls.camera_enabled(camera.id)
        }
        running_cameras = sum(
            1 for status in statuses
            if status.get("id") in enabled_ids and status.get("running")
        )
        recorder_total = 0
        recorders_running = 0
        for status in statuses:
            camera = self.camera(str(status.get("id") or ""))
            if camera is None or camera.id not in enabled_ids or not self.recording_enabled(camera.id):
                continue
            if camera.record:
                recorder_total += 1
                recorders_running += int(bool(status.get("recording")))
            if camera.record_sub and camera.live_stream_url:
                recorder_total += 1
                recorders_running += int(bool(status.get("sub_recording")))

        detector_state = "disabled"
        detector_device = str(self.config.detector.device or "")
        object_queue_depth = 0
        detector_ready = True
        detector_degraded = False
        object_workers_configured = 0
        object_workers_alive = 0
        if self.config.detector.enabled:
            try:
                detector = self.detector_status()
                runtime = dict(detector.get("runtime") or {})
                isolation = dict(detector.get("isolation") or {})
                detector_ready = self._detector_runtime_ready(detector)
                object_workers_configured = int(
                    isolation.get("configured_workers")
                    or int(bool(isolation.get("enabled")))
                )
                object_workers_alive = int(
                    isolation.get("alive_workers")
                    or int(bool(isolation.get("worker_alive")))
                )
                detector_degraded = bool(
                    detector_ready
                    and object_workers_configured > 0
                    and object_workers_alive < object_workers_configured
                )
                detector_state = (
                    "degraded"
                    if detector_degraded
                    else "ready" if detector_ready else "unavailable"
                )
                detector_device = str(detector.get("configured_device") or detector_device)
                object_queue_depth = int(runtime.get("queue_depth") or 0)
            except Exception:
                detector_ready = False
                detector_state = "unavailable"
                LOGGER.warning("failed to sample detector status for MQTT", exc_info=True)

        retention = self.recorder.retention_status()
        retention_state = str(retention.get("state") or "idle")
        if retention_state == "planning":
            activity = "planning"
        elif retention_state in {"queued", "cleaning", "waiting"}:
            activity = "cleaning"
        else:
            activity = "idle"
        if startup_active and activity == "idle":
            activity = "starting_cameras"
        plan = dict(retention.get("plan") or {})
        storage = dict(plan.get("storage") or {})

        health = "ok"
        if self._started and not self._stopping:
            if self.config.detector.enabled and not detector_ready:
                health = "fault"
            elif detector_degraded:
                health = "degraded"
            elif startup_active:
                health = "degraded"
            elif enabled_ids and running_cameras == 0:
                health = "fault"
            elif running_cameras < len(enabled_ids) or recorders_running < recorder_total:
                health = "degraded"
            if bool(storage.get("emergency")):
                health = "fault"

        memory_total, memory_used, memory_percent = system_memory_usage()
        cpu_count = os.cpu_count() or 1
        try:
            load_1m = os.getloadavg()[0]
        except OSError:
            load_1m = 0.0
        storage_free_percent = storage.get("free_percent")
        route_watch = self.detection_watch.status(time.time())
        return {
            "state": {
                "health": health,
                "activity": activity,
                "started_at": self._process_started_at,
                "uptime_seconds": round(
                    max(0.0, time.monotonic() - self._process_started_monotonic),
                    1,
                ),
            },
            "metrics": {
                "cameras_running": running_cameras,
                "cameras_total": len(enabled_ids),
                "recorders_running": recorders_running,
                "recorders_total": recorder_total,
                "cpu_load_percent": round(min(100.0, (load_1m / cpu_count) * 100.0), 1),
                "memory_used_percent": memory_percent,
                "memory_used_bytes": memory_used,
                "memory_total_bytes": memory_total,
                "process_rss_bytes": process_rss_bytes(),
                "storage_free_percent": storage_free_percent,
                "storage_free_bytes": storage.get("free_bytes"),
                "storage_total_bytes": storage.get("total_bytes"),
                "detector_state": detector_state,
                "detector_device": detector_device,
                "object_queue_depth": object_queue_depth,
                "object_workers_configured": object_workers_configured,
                "object_workers_alive": object_workers_alive,
                "retention_state": retention_state,
                "camera_startup_active": startup_active,
                "camera_startup_ready": int(startup_counts.get("ready") or 0),
                "camera_startup_degraded": int(startup_counts.get("degraded") or 0),
                "camera_startup_failed": int(startup_counts.get("failed") or 0),
                "camera_startup_queued": int(startup_counts.get("queued") or 0),
                "route_watches_active": int(route_watch.get("active") or 0),
                "route_watches_opened": int(route_watch.get("opened") or 0),
                "route_watches_matched": int(route_watch.get("matched") or 0),
                "route_watches_consumed": int(route_watch.get("consumed") or 0),
                "route_watches_expired": int(route_watch.get("expired") or 0),
                "route_watches_overflowed": int(route_watch.get("overflowed") or 0),
            },
        }

    def reconfigure_recorders(self, next_config: AppConfig) -> None:
        """Restart recorder processes only; camera capture workers remain active."""
        with self._lifecycle_lock:
            if self._stopping or self._closed:
                raise RuntimeError("application manager is stopping")
            self.camera_controls.reconfigure_recorders(
                next_config,
                restart_recorders=self._started,
            )

    def reconfigure_recording_retention(self, next_config: AppConfig) -> None:
        self.recording.reconfigure_retention(
            next_config.retention,
            list(self._unique_cameras()),
        )

    def reconfigure_database_retention(self, next_config: AppConfig) -> None:
        # The job reads self.config on each run; reschedule so a policy
        # change (such as leaving dry run) takes effect soon, not next day.
        retention = getattr(self, "database_retention", None)
        if retention is not None:
            retention.reschedule()

    def reconfigure_image_storage(self, config: ImageStorageConfig) -> None:
        self.image_writer.reconfigure(config)

    def reconfigure_detector_policy(self, config: AppConfig) -> None:
        """Apply policy-only detector settings without disturbing camera workers."""
        self.inference.reconfigure_policy(config.detector)
        self.motion_object_detector_factory.reconfigure_decode_budget(config.detector)
        cameras = {camera.id: camera for camera in config.cameras}
        for worker in self.camera_fleet.workers.values():
            camera = cameras.get(worker.camera.id)
            if camera is not None and hasattr(worker, "reconfigure_stationary_subject_policy"):
                worker.reconfigure_stationary_subject_policy(camera, config.detector)
                continue
            mode = (
                config.detector.object_activity_attribution
                if camera is None or camera.object_activity_attribution == "inherit"
                else camera.object_activity_attribution
            )
            worker.reconfigure_object_activity_attribution(
                mode
            )

    def reconfigure_motion(
        self,
        config: AppConfig,
        *,
        restart_camera_ids: set[str],
        hot_camera_ids: set[str],
    ) -> None:
        """Apply EMA policy live and replace only structurally affected cameras."""
        cameras = {camera.id: camera for camera in config.cameras}
        with self._lifecycle_lock, self.camera_controls.serialize_reconfiguration():
            if self._stopping or self._closed:
                raise RuntimeError("application manager is stopping")
            if getattr(self, "_motion_reconfiguration_fenced", False):
                raise MotionReconfigurationIncompleteError(
                    "motion reconfiguration is fenced after an incomplete rollback; "
                    "reload the application manager before applying another motion change"
                )
            self._motion_analysis_limiter.set_capacity(
                config.motion_qualification.max_concurrent_analysis
            )
            for camera_id in sorted(hot_camera_ids):
                worker = self.workers.get(camera_id)
                camera = cameras.get(camera_id)
                if worker is not None and camera is not None:
                    worker.reconfigure_motion_policy(
                        config.motion_qualification,
                        camera,
                    )
            if not restart_camera_ids:
                return

            replacements: dict[str, CameraWorker] = {}
            previous: dict[str, CameraWorker] = {}
            previous_evidence: dict[str, MotionEvidenceRepository] = {}
            enabled: dict[str, bool] = {}
            detection: dict[str, bool] = {}
            publication_attempted: set[str] = set()
            replacement_start_attempted: set[str] = set()
            try:
                for camera_id in sorted(restart_camera_ids):
                    camera = cameras.get(camera_id)
                    old_worker = self.workers.get(camera_id)
                    if camera is None or old_worker is None:
                        raise RuntimeError(f"camera {camera_id} cannot be reconfigured")
                    previous[camera_id] = old_worker
                    previous_evidence[camera_id] = self.motion_evidence[camera_id]
                    enabled[camera_id] = self.camera_controls.camera_enabled(camera_id)
                    detection[camera_id] = self.camera_controls.detection_enabled(camera_id)
                    replacements[camera_id] = self._create_camera_worker(camera)

                for camera_id, old_worker in previous.items():
                    old_worker.stop()
                    replacement = replacements[camera_id]
                    replacement.set_detection_enabled(detection[camera_id])
                    if enabled[camera_id]:
                        # start() can fail after launching a subset of owned
                        # workers, so rollback must treat invocation as enough
                        # evidence that an explicit stop is required.
                        replacement_start_attempted.add(camera_id)
                        replacement.start()
                    camera = cameras[camera_id]
                    # From this point forward a failed registry operation may
                    # have mutated its owner before raising. Rollback therefore
                    # restores every owner for this camera unconditionally.
                    publication_attempted.add(camera_id)
                    self.workers[camera_id] = replacement
                    self.camera_fleet.replace_worker(camera, replacement)
                    self.camera_controls.replace_worker(camera, replacement)
                    self.inference.replace_worker(camera_id, replacement)
            except BaseException as error:
                rollback_incomplete = False
                replacement_stopped: dict[str, bool] = {}
                for camera_id, replacement in replacements.items():
                    replacement_stopped[camera_id] = True
                    if camera_id in replacement_start_attempted:
                        try:
                            replacement.stop()
                        except Exception:
                            LOGGER.exception(
                                "failed to stop replacement camera %s during rollback",
                                camera_id,
                            )
                            replacement_stopped[camera_id] = False
                            rollback_incomplete = True
                    if replacement_stopped[camera_id]:
                        try:
                            replacement.close()
                        except Exception:
                            LOGGER.exception(
                                "failed to close replacement camera %s during rollback",
                                camera_id,
                            )
                            rollback_incomplete = True
                for camera_id in publication_attempted:
                    old_worker = previous[camera_id]
                    old_camera = old_worker.camera
                    self.workers[camera_id] = old_worker
                    for label, restore in (
                        (
                            "camera fleet",
                            lambda: self.camera_fleet.replace_worker(
                                old_camera,
                                old_worker,
                            ),
                        ),
                        (
                            "camera controls",
                            lambda: self.camera_controls.replace_worker(
                                old_camera,
                                old_worker,
                            ),
                        ),
                        (
                            "inference lifecycle",
                            lambda: self.inference.replace_worker(
                                camera_id,
                                old_worker,
                            ),
                        ),
                    ):
                        try:
                            restore()
                        except Exception:
                            LOGGER.exception(
                                "failed to restore %s for camera %s during rollback",
                                label,
                                camera_id,
                            )
                            rollback_incomplete = True
                    self.motion_evidence[camera_id] = previous_evidence[camera_id]
                for camera_id in previous.keys() - publication_attempted:
                    self.motion_evidence[camera_id] = previous_evidence[camera_id]
                for camera_id, old_worker in previous.items():
                    if enabled.get(camera_id) and replacement_stopped.get(
                        camera_id,
                        True,
                    ):
                        try:
                            old_worker.start()
                        except Exception:
                            LOGGER.exception(
                                "failed to restart camera %s after motion rollback",
                                camera_id,
                            )
                            rollback_incomplete = True
                if rollback_incomplete:
                    self._motion_reconfiguration_fenced = True
                    raise MotionReconfigurationIncompleteError(
                        "camera replacement rollback was incomplete; manager is fenced"
                    ) from error
                raise

            for camera_id, old_worker in previous.items():
                try:
                    old_worker.close()
                except Exception:
                    LOGGER.exception(
                        "retired camera %s did not close after motion reconfiguration",
                        camera_id,
                    )
            try:
                self._mqtt_connected()
            except Exception:
                # Camera replacement is already committed. Discovery refresh
                # is observational and must not turn a healthy cutover into a
                # second camera-generation rollback.
                LOGGER.exception(
                    "MQTT discovery refresh failed after motion reconfiguration"
                )

    def reconfigure_object_tracking(self, config: DetectorConfig) -> None:
        """Replace tracking sessions without restarting camera-owned services."""
        with self._lifecycle_lock, self.camera_controls.serialize_reconfiguration():
            if self._stopping or self._closed:
                raise RuntimeError("application manager is stopping")
            self.inference.reconfigure_tracking(config)
            self.detection_watch.reconfigure(
                config.tracking.camera_transition_routes
            )

    def object_model_unavailable(self) -> bool:
        return self.detector.object_model_unavailable()

    def reconfigure_inference(
        self,
        config: DetectorConfig,
        roles: set[str],
        *,
        refresh_tracking: bool = False,
        restore_degraded: bool = False,
    ) -> None:
        """Restart selected inference roles without restarting camera workers."""
        with self._lifecycle_lock, self.camera_controls.serialize_reconfiguration():
            if self._stopping or self._closed:
                raise RuntimeError("application manager is stopping")
            self.inference.reconfigure_roles(
                config,
                roles,
                refresh_tracking=refresh_tracking,
                restore_degraded=restore_degraded,
            )
            if refresh_tracking:
                self.detection_watch.reconfigure(
                    config.tracking.camera_transition_routes
                )
            if "object" in roles:
                try:
                    self._mqtt_connected()
                except Exception:
                    LOGGER.exception(
                        "MQTT discovery refresh failed after detector reconfiguration"
                    )

    def reconfigure_semantic_search(self, config: SemanticSearchConfig) -> None:
        """Replace semantic search independently of cameras and object inference."""
        with self._lifecycle_lock:
            if self._stopping or self._closed:
                raise RuntimeError("application manager is stopping")
            self.inference.reconfigure_semantic_search(config)

    def semantic_search_status(self) -> dict:
        return self.inference.semantic_search.status()

    @property
    def semantic_search(self) -> DisabledSemanticSearch:
        return self.inference.semantic_search

    @property
    def appearance_backfill(self) -> DeferredAppearanceBackfill:
        return self.inference.appearance_backfill

    def _mqtt_connected(self, *, applied_zones: dict[str, list[DetectionZone]] | None = None) -> None:
        applied_zones = applied_zones or {}
        self.mqtt.publish_discovery([
            {
                "id": camera.id,
                "name": camera.name,
                "model_classes": self.detector.labels,
                "recording_configured": bool(camera.record or camera.record_sub),
                "speech_enabled": bool(self.config.speech.enabled and camera.speech.enabled),
                "zones": [
                    {
                        "name": zone.name,
                        "enabled": zone.enabled,
                        "object_classes": zone.object_classes or self.detector.labels,
                    }
                    for zone in applied_zones.get(camera.id, camera.zones)
                ],
            }
            for camera in self._unique_cameras()
        ])
        for status in self.statuses():
            camera_id = str(status.get("id") or "")
            self.mqtt.publish_camera_state(camera_id, bool(status.get("running")))
            self.mqtt.publish_camera_feature_state(camera_id, "recording", bool(status.get("recording_enabled")))
            self.mqtt.publish_camera_feature_state(camera_id, "detection", bool(status.get("detection_enabled")))
            self.mqtt.publish(
                f"camera/{camera_id}/activity",
                self.activity_events.snapshot(camera_id),
                retain=True,
            )

    def _zone_notification_targets(self, camera) -> list[dict]:
        return [
            {
                "name": zone.name,
                "enabled": zone.enabled,
                "notifications_enabled": zone.notifications_enabled,
                "object_classes": zone.object_classes or self.detector.labels,
            }
            for zone in camera.zones
        ]

    def _publish_zone_occupancy(self, payload: dict) -> None:
        from .zone_occupancy import ZoneOccupancyBook

        camera_id = str(payload.get("camera_id") or "")
        camera = next((item for item in self.config.cameras if item.id == camera_id), None)
        if camera is None:
            return
        book = getattr(self, "zone_occupancy", None)
        if book is None:
            book = ZoneOccupancyBook()
            self.zone_occupancy = book
        heartbeat = float(getattr(
            self.config.detector, "scene_discovery_heartbeat_seconds", 120.0,
        ) or 120.0)
        snapshot = book.observe(
            camera,
            payload,
            fail_safe_seconds=heartbeat * 2,
        )
        if snapshot is None:
            return
        self.state_events.publish("zone_occupancy", snapshot)

    def incident_notification_allowed(self, payload: dict) -> bool:
        if not self.config.integration_notifications.enabled or payload.get("historical"):
            return False
        if payload.get("schema_version") != 3:
            return False
        return any(self._scene_alert_enabled(decision, payload) for decision in payload.get("alert_decisions", []))

    def _zone_alert_rules(self, camera_id: str) -> dict[str, bool]:
        config = self.config
        camera = next((item for item in config.cameras if item.id == camera_id), None)
        if camera is None:
            return {}
        enabled = config.integration_notifications.enabled and camera.incident_notifications_enabled
        return {zone.name: enabled and zone.notifications_enabled for zone in camera.zones
                if zone.enabled and zone.behavior == "incident"}

    def incident_notification_payload(self, payload: dict) -> dict:
        camera = next((camera for camera in self.config.cameras if camera.id == payload.get("camera_id")), None)
        result = {**payload, "notifications_enabled": self.incident_notification_allowed(payload)}
        if payload.get("zone_alerts"):
            zone_alerts = payload["zone_alerts"]
            rules = {camera_id: self._zone_alert_rules(camera_id)
                     for camera_id in {alert["camera_id"] for alert in zone_alerts}}
            result["zone_alerts"] = [{
                **alert,
                "notifications_enabled": (
                    payload.get("schema_version") == 3 and not payload.get("historical")
                    and alert["notifications_enabled"] and rules[alert["camera_id"]].get(alert["zone"], False)
                ),
            } for alert in zone_alerts]
        if camera is not None or payload.get("camera_id"):
            result["camera_name"] = camera.name if camera else payload["camera_id"]
        base_url = self.config.integration_notifications.base_url
        incident_id = str(payload.get("incident_id") or "")
        if incident_id:
            from urllib.parse import quote
            result["incident_path"] = f"/incidents/{quote(incident_id, safe='')}"
            result["event_url"] = f"{base_url or self.config.base_path}{result['incident_path']}"
        if base_url:
            event_id = payload.get("representative_event_id")
            result["incidents_url"] = f"{base_url}/incidents"
            if not incident_id:
                result["event_url"] = f"{base_url}/incidents?event_ids={int(event_id)}" if event_id else result["incidents_url"]
            if event_id:
                revision_query = f"?v={int(result['evidence_revision'])}" if result.get("evidence_revision") is not None else ""
                result["snapshot_url"] = f"{base_url}/api/events/{int(event_id)}/snapshot.jpg{revision_query}"
        return result

    def _publish_incident_notification(self, payload: dict) -> None:
        payload = self.incident_notification_payload(payload)
        self.state_events.publish("incident_lifecycle", payload)
        if (self.incident_notification_allowed(payload) and payload["notifications_enabled"]
                and self.config.mqtt.enabled and self.config.mqtt.incident_events_enabled):
            if not self.mqtt.publish("events/incidents", payload, retain=False, confirm=True):
                raise RuntimeError("incident notification transport has not acknowledged delivery")

    def _scene_alert_enabled(self, decision: dict, payload: dict) -> bool:
        event = next((e for e in payload.get("events", []) if e.get("id") == decision.get("event_id")), {})
        camera = next((c for c in self.config.cameras if c.id == event.get("camera_id", payload.get("camera_id"))), None)
        if camera is not None and not camera.incident_notifications_enabled:
            return False
        doorbell_started = "doorbell" in {event.get("trigger_source"), payload.get("trigger_source")}
        if doorbell_started and camera is not None and camera.doorbell.notify == "always":
            # A press is a visitor at the door: notify whatever the video found.
            return True
        if payload.get("kind") == "motion":
            # No qualifying object established it: subjects seen beside the
            # motion (ignored, below threshold, stationary) do not make it an
            # object incident, so the motion-incident setting decides.
            return not self.config.integration_notifications.exclude_motion
        rules = {zone.name: zone.notifications_enabled for zone in camera.zones} if camera else {}
        # Outcomes only analysis requested after the fact reached (a demand
        # job on recorded footage) are shown on the incident, never notified
        # (scene_alert_policy.notifying_subjects).
        subjects = notifying_subjects(decision)
        if subjects:
            return subjects_allow(subjects, zone_enabled=lambda zone: rules.get(zone, True), fallback=False)
        if doorbell_started and camera is not None and camera.doorbell.notify == "never":
            fallback = False
        else:
            speech_started = "speech" in {event.get("trigger_source"), payload.get("trigger_source")}
            if speech_started and camera is not None and camera.speech.notify != "motion":
                fallback = camera.speech.notify == "always"
            else:
                fallback = not self.config.integration_notifications.exclude_motion
        return subjects_allow(subjects, zone_enabled=lambda zone: rules.get(zone, True), fallback=fallback)

    def identity_people(self) -> list[dict]:
        """People named on the People page (id, name): the incident person
        filter and the Assistant's catalog use these."""
        face_capture = getattr(self, "face_capture", None)
        if face_capture is None or not face_capture.has_store():
            return []
        return [{"id": int(person["id"]), "name": str(person.get("name") or "")}
                for person in face_capture.groups.people() if person.get("id") is not None]

    def face_identity_observations(self, event_ids: list[int]) -> list[dict]:
        """Named faces of these events, from face capture."""
        face_capture = getattr(self, "face_capture", None)
        if face_capture is None or not face_capture.has_store():
            return []  # never captured here: leave nothing on disk
        return face_capture.groups.identity_observations(list(event_ids))

    def _object_class_changes(self, payloads: list[dict]) -> None:
        """Object classes that changed on live incidents: MQTT events/object_class
        ('assigned' or 'cleared', best-effort like events/identity), and the
        incident's notification refreshed with its new summary. The incident
        itself was already re-published through the scene outbox."""
        refreshed: set[tuple[str, int]] = set()
        for payload in payloads:
            self.state_events.publish("object_class_update", payload)
            self.mqtt.publish("events/object_class", payload)
            refreshed.add((str(payload["camera_id"]), int(payload["event_id"])))
        for camera_id, event_id in sorted(refreshed):
            self._refresh_incident_notification(camera_id, event_id)

    def _face_capture_identities(self, event_id: int, camera_id: str, epoch: float) -> None:
        """Names face capture found in an event reach its incident.

        A recent event refreshes its incident and notification as recognition
        did, and announces on MQTT events/identity each name it gained
        ('assigned') or lost ('cleared') since its last recording; an older
        one (a backfill or a seed of past incidents) only records its scene
        identities. A failure queues the event for the name sync to retry.
        """
        try:
            faces = self._event_identity_faces(event_id)
            live = time.time() - float(epoch) <= FACE_IDENTITY_LIVE_SECONDS
            before = {int(item.get("person_id") or 0): item for item in self.events.scene_identities_of(event_id)}
            self._record_scene_identities(event_id, faces)
        except Exception:
            LOGGER.exception("could not record the names of event %s; queued to retry", event_id)
            self.face_capture.store.queue_identity_sync([event_id])
            self._start_identity_sync()
            return
        if not live:
            return
        now = {int(face["person_id"]): face for face in faces}
        published_at = datetime.now(timezone.utc).isoformat()
        changes = [("assigned", face) for person_id, face in now.items() if person_id not in before]
        changes += [("cleared", item) for person_id, item in before.items() if person_id and person_id not in now]
        for action, face in changes:
            payload = {
                "type": "identity_update",
                "action": action,
                "active": action == "assigned",
                "source": "face_capture",
                "observation_id": int(face.get("observation_id") or 0),
                "event_id": int(event_id),
                "camera_id": camera_id,
                "person_id": int(face.get("person_id") or 0),
                "name": str(face.get("name") or ""),
                "confidence": round(float(face.get("confidence") or 0.0), 4) if action == "assigned" else None,
                "identity_status": str(face.get("status") or ""),
                "review_status": str(face.get("review_status") or ""),
                "published_at": published_at,
            }
            self.state_events.publish("identity_update", payload)
            self.mqtt.publish("events/identity", payload)
        if changes:
            self._refresh_incident_notification(camera_id, int(event_id))

    def sync_face_identities(self, event_ids: list[int]) -> None:
        """Record changed names (a group named, merged, a face removed) as
        these events' scene identities, in the background: a person's events
        can be many. No notifications are sent again.

        The events wait in the face capture store, so a reload or restart
        finishes the work; one worker reads each event's names when it gets
        to it, so quick successive edits end with the last one's names.
        """
        ids = {int(event_id) for event_id in event_ids}
        if not ids:
            return
        self.face_capture.store.queue_identity_sync(ids)
        self._start_identity_sync()

    def _start_identity_sync(self) -> None:
        if self._stopping or self._closed:
            return
        with self._identity_sync_lock:
            if self._identity_sync_running:
                return
            self._identity_sync_running = True
        threading.Thread(target=self._drain_identity_sync, name="face-identity-sync", daemon=True).start()

    def _resume_identity_sync(self) -> None:
        """Finish name syncs a previous generation or process left queued."""
        face_capture = getattr(self, "face_capture", None)
        if face_capture is None or not face_capture.has_store():
            return
        try:
            pending = face_capture.store.identity_sync_pending()
        except Exception:
            LOGGER.exception("could not read queued face name syncs")
            return
        if pending:
            self._start_identity_sync()

    def _drain_identity_sync(self) -> None:
        store = self.face_capture.store
        stalled = False
        try:
            while not (self._stopping or self._closed):
                batch = store.identity_sync_batch(50)
                if not batch:
                    return
                synced: list[int] = []
                failure: Exception | None = None
                for event_id, version in batch:
                    if self._stopping or self._closed:
                        return  # the rows stay queued for the next start
                    try:
                        self._record_scene_identities(event_id, self._event_identity_faces(event_id))
                    except Exception as error:
                        failure = failure or error
                        continue
                    store.identity_sync_done(event_id, version)
                    synced.append(event_id)
                if synced:
                    # Open views (Timeline) refresh their names: one notice per
                    # batch, no MQTT, no notification.
                    self.state_events.publish("identity_update", {
                        "type": "identity_update", "action": "synced", "source": "face_capture",
                        "event_ids": synced, "event_id": synced[0],
                        "published_at": datetime.now(timezone.utc).isoformat(),
                    })
                if failure is not None:
                    # One line per batch. Nothing went through: the event store
                    # is unavailable; stop until the next start or edit.
                    LOGGER.error(
                        "could not record the names of %d of %d events: %s",
                        len(batch) - len(synced), len(batch), redact_secret_text(failure),
                    )
                    if not synced:
                        stalled = True
                        # Try again later by itself, not only at the next
                        # start or People page edit.
                        retry = threading.Timer(IDENTITY_SYNC_RETRY_SECONDS, self._start_identity_sync)
                        retry.daemon = True
                        retry.start()
                        return
        except Exception:
            LOGGER.exception("face name sync stopped; it tries again in a minute")
            stalled = True
            retry = threading.Timer(IDENTITY_SYNC_RETRY_SECONDS, self._start_identity_sync)
            retry.daemon = True
            retry.start()
        finally:
            with self._identity_sync_lock:
                self._identity_sync_running = False
            # An edit that queued events after the last batch was read and
            # before the flag cleared would otherwise wait for the next start.
            try:
                if not stalled and not (self._stopping or self._closed) and store.identity_sync_pending():
                    self._start_identity_sync()
            except Exception:
                LOGGER.exception("could not check queued face name syncs; they resume at the next start")

    def _record_scene_identities(self, event_id: int, faces: list[dict]) -> None:
        """Scene identities join episodes by identity id: face capture's people
        get ids of their own there, so they never equal ones the previous
        recognizer recorded. Everywhere else they keep their person id."""
        recorded = [
            {**face, "identity_id": FACE_CAPTURE_IDENTITY_OFFSET + int(face["person_id"])}
            if face.get("origin") == "face_capture" else face
            for face in faces
        ]
        self.events.update_scene_identities(
            event_id, recorded, routes=self.config.detector.tracking.camera_transition_routes,
        )

    def _event_identity_faces(self, event_id: int) -> list[dict]:
        faces: list[dict] = []
        for observation in self.face_identity_observations([event_id]):
            person_id = observation.get("person_id")
            if person_id is None:
                continue
            faces.append({
                "origin": str(observation.get("source") or "recognition"),
                "observation_id": int(observation.get("observation_id") or 0),
                "identity_id": int(person_id),
                "person_id": int(person_id),
                "name": str(
                    observation.get("person_name")
                    or f"Person {int(person_id)}"
                ),
                "status": (
                    "automatic"
                    if bool(observation.get("auto_identified"))
                    or str(observation.get("review_status") or "")
                    == "auto_identified"
                    else "confirmed"
                ),
                "review_status": str(
                    observation.get("review_status") or "confirmed"
                ),
                "source": (
                    "automatic"
                    if bool(observation.get("auto_identified"))
                    or str(observation.get("review_status") or "")
                    == "auto_identified"
                    else "operator"
                ),
                "confidence": float(
                    observation.get("match_confidence") or 0.0
                ),
            })
        return faces

    def _refresh_incident_notification(self, camera_id: str, event_id: int, *, allow_new: bool = False) -> None:
        event = self.events.get(event_id) if event_id else None
        camera = self.camera(camera_id)
        if event is not None:
            event = dict(event)
            faces = self._event_identity_faces(event_id)
            event["faces"] = faces
            event = apply_event_identity(event)
            self._record_scene_identities(event_id, faces)
            self.incidents.track_incident(
                event,
                camera.name if camera is not None else camera_id,
                self.config.base_path,
                allow_new=allow_new,
            )

    def publish_event(self, event_type: str, payload: dict) -> None:
        camera_id = str(payload.get("camera_id") or "")
        if not camera_id:
            return
        if event_type == "zone_occupancy_source":
            self._publish_zone_occupancy(payload)
            return
        if (event_type == "object_tracking"
                and (payload.get("scene_analysis_job") or {}).get("admission") == "demand"):
            # The lifecycle supplies this provenance from the durable claimed
            # job, not an HTTP body. Reviewing old footage updates the browser
            # and indexes, never external live notifications or route watches.
            if payload.get("cover_promoted") and payload.get("event_id"):
                event = self.events.get(int(payload["event_id"]))
                if event is not None:
                    self.semantic_search.refresh_event(event)
            self.state_events.publish(event_type, payload)
            self.state_events.publish("incident", {
                "event_id": payload.get("event_id"), "camera_id": camera_id,
                "updated": True, "reason": "on_demand_analysis",
            })
            return
        if event_type == "incident_update":
            event_id = int(payload.get("event_id") or 0)
            event = self.events.get(event_id) if event_id else None
            if event is not None:
                # Cover changes and manual evidence corrections must refresh
                # image-derived indexes without reopening an MQTT incident or
                # emitting another object notification.
                self.semantic_search.refresh_event(event)
            self._refresh_incident_notification(camera_id, event_id)
            self.state_events.publish("incident", payload)
            return
        if event_type in {"incident", "object"}:
            self._refresh_incident_notification(
                camera_id, int(payload.get("event_id") or 0), allow_new=event_type == "incident",
            )
        if event_type == "object":
            if getattr(self, "homekit", None) is not None:
                self.homekit.observe_objects(payload)
            objects = payload.get("objects") or []
            incident_objects = payload.get("incident_objects")
            alert_objects = (
                incident_objects if isinstance(incident_objects, list) else objects
            )
            event_id = payload.get("event_id")
            route_objects = [
                item
                for item in alert_objects
                if isinstance(item, dict)
                and item.get("label")
                and item.get("incident_eligible") is not False
            ]
            if event_id and route_objects:
                try:
                    observed_at = datetime.fromisoformat(
                        str(payload.get("timestamp") or "")
                    ).timestamp()
                    event = self.events.get(int(event_id))
                    route_path, origin_camera_id, origin_event_id = (
                        _route_provenance_from_event(event)
                    )
                    observe_kwargs = {
                        "camera_id": camera_id,
                        "event_id": int(event_id),
                        "event_at": observed_at,
                        "objects": route_objects,
                    }
                    if route_path:
                        observe_kwargs["route_path"] = route_path
                    if origin_camera_id and origin_event_id > 0:
                        observe_kwargs["origin_camera_id"] = origin_camera_id
                        observe_kwargs["origin_event_id"] = origin_event_id
                    opened_watches = self.detection_watch.observe_incident(
                        **observe_kwargs,
                    )
                    for watch in opened_watches:
                        target = self.workers.get(watch.target_camera_id)
                        if target is not None:
                            try:
                                target.consider_route_detection_watch(watch)
                            except Exception:
                                LOGGER.exception(
                                    "route detection replay failed for camera=%s event=%s",
                                    watch.target_camera_id,
                                    event_id,
                                )
                except (TypeError, ValueError):
                    LOGGER.warning(
                        "could not open route detection watch for camera=%s event=%s",
                        camera_id,
                        event_id,
                    )
            if event_id:
                event = self.events.get(int(event_id))
                if event:
                    self.semantic_search.queue_event(event)
                    self.appearance_backfill.enqueue(int(event_id), camera_id)
            payload = {
                **payload,
                "classes": sorted({str(item.get("label")) for item in alert_objects if item.get("label")}),
                "zones": sorted({str(zone) for item in alert_objects for zone in item.get("zones", []) if zone}),
            }
        self.mqtt.publish(f"camera/{camera_id}/{event_type}", payload)
        self.state_events.publish(event_type, payload)
        if event_type == "object_tracking" and payload.get("state") != "active":
            if payload.get("cover_promoted") and payload.get("event_id"):
                event_id = int(payload["event_id"])
                event = self.events.get(event_id)
                if event:
                    # The full-frame and object-crop embeddings must describe
                    # the newly promoted cover, not the original early sample.
                    self.semantic_search.refresh_event(event)
            self._refresh_incident_notification(camera_id, int(payload.get("event_id") or 0))
            # Existing incident clients already use this event to coalesce refreshes.
            self.state_events.publish("incident", {
                "event_id": payload.get("event_id"),
                "camera_id": camera_id,
                "updated": True,
            })
        if event_type == "object":
            camera = next((camera for camera in self.config.cameras if camera.id == camera_id), None)
            if camera is not None:
                self.mqtt.publish_zone_objects(
                    camera_id,
                    self._zone_notification_targets(camera),
                    {**payload, "objects": alert_objects},
                )

    def mqtt_status(self) -> dict:
        return self.mqtt.status()

    def statuses(self) -> list[dict]:
        recording_keys = set()
        camera_config = {camera.id: camera for camera in self._unique_cameras()}
        for camera in camera_config.values():
            if camera.record:
                recording_keys.add((camera.id, "main"))
            if camera.record_sub and camera.live_stream_url:
                recording_keys.add((camera.id, "live"))
        recordings = self.recorder.status(recording_keys)
        timestamp_health = self.recorder.timestamp_health()
        startup_cameras = dict(self.camera_fleet.status().get("cameras") or {})
        media_cameras = dict(
            self.media_sessions.snapshot().get("cameras") or {}
        )
        return [
            {
                **worker.status(),
                "startup": dict(startup_cameras.get(camera_id) or {}),
                "expected_enabled": self.camera_controls.camera_enabled(camera_id),
                "incident_notifications_enabled": camera_config[camera_id].incident_notifications_enabled if camera_id in camera_config else True,
                "recording": recordings.get((camera_id, "main"), False),
                "sub_recording": recordings.get((camera_id, "live"), False),
                "recording_enabled": self.recording_enabled(camera_id),
                "recording_configured": bool(
                    camera_config.get(camera_id)
                    and (camera_config[camera_id].record or camera_config[camera_id].record_sub)
                ),
                "record_sub_enabled": bool(camera_config.get(camera_id) and camera_config[camera_id].record_sub),
                "recording_timestamp_health": {
                    source: dict(timestamp_health[(camera_id, source)])
                    for source in ("main", "live")
                    if (camera_id, source) in timestamp_health
                },
                "media_sessions": dict(media_cameras.get(camera_id) or {}),
            }
            for camera_id, worker in self.workers.items()
        ]

    def detector_status(self) -> dict:
        recorded_decode = self.motion_object_detector_factory.decode_budget.status()
        status = {
            **self.detector.status(),
            "lifecycle": self.inference.status(),
            "recorded_decode": recorded_decode,
        }
        status["object_worker_recommendation"] = (
            object_worker_recommendation_from_status(
                status,
                recorded_decode=recorded_decode,
            )
        )
        return status

    def go2rtc_status(self) -> dict:
        return self.go2rtc.status(list(self._unique_cameras()))

    def media_session_status(self, *, include_sessions: bool = False) -> dict:
        return self.media_sessions.snapshot(include_sessions=include_sessions)
