// Shell-wide fixtures for the guide screenshots: what every page asks for
// (system status for the top bar, configuration, camera runtime status, the
// recent-incidents feed and the pictures behind them). Screens answer first,
// so a screen can override any of these.
//
// The story of the morning (Wed 25 Nov 2026, "now" is 10:30 AM New York):
//   07:31 Back Patio: person (morning coffee)    07:58 Front Driveway: car leaves
//   08:15 Street: person walking a dog            08:52 Garage: person and car leave
//   09:20 Side Yard: person                       09:47 Back Patio: dog
//   09:58 Street: car passing                     10:11 Street: delivery van and driver
//   10:12 Front Door: person drops a package      10:24 Front Driveway: car arrives, a
//         person walks to Front Door, a possible dog in Side Yard (incident-story-1,
//         the same incident as frontend/tests/fixtures/incident-story.mjs)
//   10:29 Side Yard: person on the path, still moving now (the camera with motion)
// Motion-only incidents (no objects): 06:52 Back Patio, 08:40 Side Yard.
// Live pictures now: package on the porch, the car back in the driveway, the
// person in the side yard, the dog on the patio, a red car parked on the street.
//
// Exports other screens can reuse:
//   CONFIG                     GET /api/config: the full redacted configuration
//                              (generated from survng/app/config.py's AppConfig through
//                              redacted_config_payload), six cameras with main and sub
//                              streams, ONVIF, zones; detection enabled.
//   ZONES                      { cameraId: [zone names] }.
//   cameraStatus(id, extra)    One GET /api/cameras entry (CameraStatusReporter.snapshot
//                              plus the manager's recording fields), healthy and recording.
//   cameraStatuses(overrides)  All six; overrides = { cameraId: { ...fields } }.
//   statusFor(overrides)       GET /api/system/status; overrides are merged shallowly.
//   LIVE_SUBJECTS              Subjects on each camera's live picture right now.
//   livePicture(id, opts)      SVG for /api/cameras/<id>/snapshot.jpg (and stream stills).
//   INCIDENTS                  This morning's incident cards, newest first, in the
//                              /api/incidents/feed item shape (event_store/scenes.py).
//   incidentCard(spec)         Build one card from { id, camera, at, seconds, subjects,
//                              labels, zones, event, trigger }.
//   incidentById(id), incidentForEvent(eventId)
//   incidentPicture(card, opts) SVG of an incident's cover picture (boxes line up with
//                              card.objects); opts.crop = { x1, y1, x2, y2 } crops it.
//   feedPayload(url, items)    GET /api/incidents/feed for a request URL (filters, pages).
//   subjectBox(subject)        Bounding box, in 1280×720 scene pixels, of a sceneSvg subject.
//   shellHandler(ctx)          The handler the harness calls after a screen's own.
import { CAMERAS, NOW, isoAt, epochAt, sceneSvg, RESTING_SUBJECTS } from "./harness.mjs";

// ---------------------------------------------------------------------------
// Configuration
// ---------------------------------------------------------------------------

// Every section except cameras, as GET /api/config returns it (secrets masked).
const CONFIG_BASE = {
  homekit: {"enabled": false, "bind": "", "node_path": "node", "ingest_origin": null},
  weather: {"enabled": false, "name": "Local weather", "latitude": null, "longitude": null, "units": "imperial", "radar_zoom": 6, "animate": true},
  property: {"image": null, "address": "", "latitude": null, "longitude": null, "width_m": null, "cameras": [], "zones": []},
  base_path: "/survng",
  storage_dir: "/srv/survng/storage",
  database_dir: "",
  recording_index_dir: "",
  ffmpeg_path: "ffmpeg",
  capture_rtsp_transport: "tcp",
  capture_frame_transport: "rawvideo",
  hardware_acceleration: "auto",
  event_clip_before_seconds: 5.0,
  event_clip_after_seconds: 5.0,
  incident_thumbnail_annotations: false,
  incident_thumbnail_object_focus: "off",
  incident_thumbnail_object_focus_zoom: 1.0,
  recording_segment_seconds: 10.0,
  recording_cache_max_gb: 5.0,
  recording_cache_max_days: 7,
  recording_cache_prewarm: true,
  image_storage: {"format": "webp", "quality": 95},
  media_storage: {"placement": "balanced", "locations": [{"id": "primary", "name": "Primary media", "path": "/srv/survng/storage", "enabled": true, "roles": ["recordings", "snapshots", "motion_audits", "clips", "exports"], "reserve_percent": 15.0, "priority": 100, "require_mount": false}]},
  api_auth: {"enabled": false, "tokens": []},
  web_auth: {"enabled": true, "session_key": "__SURVNG_SECRET_SET__", "session_days": 14, "users": [{"id": "alex", "username": "alex", "display_name": "Alex", "role": "admin", "password_hash": "__SURVNG_SECRET_SET__", "session_epoch": 0}]},
  tls: {"enabled": false, "port": 0, "hostname": ""},
  proxy: {"trusted_proxies": ["127.0.0.1", "::1"]},
  retention: {"enabled": true, "automatic_cleanup": true, "storage_limit_tb": 3.6, "minimum_free_percent": 15.0, "target_free_percent": 20.0, "emergency_free_percent": 5.0, "main_days": 7, "live_days": 21, "snapshot_days": 1095, "cleanup_batch_files": 2000},
  database_retention: {"enabled": true, "dry_run": true, "run_at": "03:00", "interval_hours": 24.0, "empty_discovery_hours": 24.0, "activity_days": 30, "motion_audit_days": 30},
  motion_qualification: {"mode": "camera_rescue", "sensitivity": "balanced", "stationary_object_tolerance": "balanced", "illumination_filter_enabled": false, "frame_width": 320, "sample_fps": 5.0, "camera_mode_background_fps": 2.0, "visual_backup_warmup_seconds": 10.0, "visual_backup_grace_seconds": 1.5, "visual_backup_min_score": 0.7, "visual_backup_score_margin": 0.15, "visual_backup_min_consecutive": 3, "visual_backup_cooldown_seconds": 20.0, "visual_backup_max_triggers_5m": 3, "window_seconds": 1.6, "post_trigger_seconds": 2.5, "burst_quiet_seconds": 0.5, "max_concurrent_analysis": 2, "rejected_sample_rate": 1.0, "suppression_verification_rate": 0.05, "borderline_rescue_enabled": true, "borderline_margin": 0.03, "pipeline": {"qualification": [], "observation": [], "fusion": []}},
  audit_ai: {"enabled": false, "assistant_enabled": true, "provider": "openai", "api_key": "", "base_url": "", "model": "", "assistant_reasoning_model": "", "timeout_seconds": 45.0, "allow_apply_recommendations": false, "incident_titles_enabled": false},
  system_review: {"cadence": "off", "automatic_classes": []},
  semantic_search: {"enabled": false, "implementation": "mobileclip2_openvino", "model_dir": "", "siglip2_model_dir": "", "device": "GPU", "ollama_base_url": "http://127.0.0.1:11434", "ollama_model": "embeddinggemma-2", "ollama_dimensions": 768, "ollama_timeout_seconds": 60.0, "index_full_frame": true, "index_object_crops": true, "person_attributes": true, "object_classifiers": true, "attribute_calibration_path": "", "max_object_crops_per_event": 24, "max_results": 100, "search_cache_days": 30, "backfill_batch_size": 25, "backfill_pause_seconds": 0.25, "worker_queue_size": 256},
  integration_notifications: {"enabled": true, "exclude_motion": false, "base_url": ""},
  mqtt: {"enabled": false, "host": "", "port": 1883, "username": "", "password": "", "client_id": "survng", "topic_prefix": "survng", "qos": 0, "tls": false, "discovery_enabled": true, "discovery_prefix": "homeassistant", "incident_events_enabled": true, "server_status_enabled": true, "server_name": "SurvNG Server", "server_metrics_interval_seconds": 30},
  speech: {"enabled": false, "vad_model_path": "", "whisper_models_dir": "", "transcription_device": "CPU", "transcription_model": "auto", "transcription_cpu_threads": 0, "max_queue_per_camera": 8, "retention_days": 7, "mqtt_publish_transcripts": false},
  detector: {"enabled": true, "backend": "openvino", "object_worker_count": 2, "max_concurrent_refinements": 4, "recorded_adaptive_sampling": true, "recorded_decode_max_processes": 2, "model_path": "/srv/survng/models/yolo11s", "model_xml": "/srv/survng/models/yolo11s/yolo11s.xml", "model_output_format": "auto", "model_input_layout": "auto", "coreml_model_path": "", "labels_path": "/srv/survng/models/yolo11s/labels.txt", "device": "GPU", "cache_enabled": true, "cache_dir": ".cache/openvino", "warmup_enabled": true, "face_max_observations": 1000, "face_recognition_enabled": false, "face_embedding_profile": "openvino_raw", "face_evidence_enabled": true, "face_evidence_max_extra_frames": 4, "face_evidence_timeout_seconds": 4.0, "face_embedding_model_path": "", "face_landmark_model_path": "", "face_detection_model_path": "", "face_recognition_device": "AUTO", "face_detection_threshold": 0.6, "face_enrich_max_people": 4, "face_match_threshold": 0.3, "face_unknown_cluster_threshold": 0.55, "face_auto_identify_enabled": false, "face_auto_identify_threshold": 0.55, "face_auto_identify_margin": 0.12, "face_min_size": 48, "face_max_references": 20, "face_capture_enabled": false, "face_capture_detector_model_path": "models/face_detector/yunet/face_detection_yunet_2023mar.onnx", "face_capture_embedding_model_path": "models/face_model/adaface-ir50-webface4m/adaface-ir50-webface4m-norm.xml", "face_capture_detection_threshold": 0.6, "face_capture_min_norm": 13.0, "face_capture_min_size": 48, "face_capture_moments_per_track": 4, "face_capture_faces_per_track": 3, "face_capture_margin_seconds": 3.0, "face_capture_moment_radius_seconds": 0.5, "face_group_threshold": 0.4, "face_capture_backfill_hours": 24.0, "confidence_threshold": 0.45, "event_candidate_confidence_threshold": 0.25, "scene_discovery_enabled": true, "scene_discovery_interval_seconds": 10.0, "scene_discovery_heartbeat_seconds": 120.0, "nms_threshold": 0.45, "event_confirmation_frames": 2, "event_class_confirmation_frames": {}, "event_class_confidence_thresholds": {}, "event_refinement_stages": [[-1.0, -0.5, 0.0, 0.5, 1.0], [1.5, 2.0, 2.5, 3.0], [3.5, 4.0, 4.5], [8.0, 8.5], [12.0, 12.5]], "event_route_refinement_stages": [[-1.0, -0.5, 0.0, 0.5, 1.0], [1.5, 2.0, 2.5, 3.0], [3.5, 4.0, 4.5, 5.0, 5.5, 6.0], [6.5, 7.0, 7.5], [8.0, 8.5], [12.0, 12.5]], "event_refinement_retry_seconds": 24.0, "event_refinement_settle_seconds": 0.75, "event_refinement_retry_interval_seconds": 1.0, "event_representative_refinement_timeout_seconds": 6.0, "best_cover_pass_enabled": false, "best_cover_max_frames": 12, "best_cover_sample_interval_seconds": 1.5, "object_activity_attribution": "enforce", "stationary_subject_presence": "ignore", "stationary_person_suppression": "exempt", "parked_double_check_seconds": 5, "require_incident_zone": true, "labels": ["person", "bicycle", "car", "motorcycle", "truck", "cat", "dog"], "depth": {"enabled": false, "model_path": "", "device": "AUTO", "input_size": 768, "min_distance_m": 0.05, "max_distance_m": 150.0, "max_incident_distance_m": null, "store_heatmap": false, "heatmap_max_width": 192}, "tracking": {"analysis_mode": "eager", "visit_auto_link_enabled": false, "visit_match_threshold": 0.85, "visit_top_two_margin": 0.08, "visit_min_quality": 0.4, "visit_max_seconds": 1200.0, "enabled": true, "implementation": "survng_sparse_identity", "excluded_labels": ["face"], "sample_fps": 2.0, "adaptive_sampling_enabled": true, "stable_sample_fps": 0.75, "adaptive_stable_frames": 3, "max_catchup_frames_per_tick": 8, "persist_interval_seconds": 1.0, "max_session_seconds": 15.0, "recorded_processing_budget_seconds": 60.0, "lost_timeout_seconds": 3.0, "min_confirmations": 2, "low_confidence_threshold": 0.25, "confirmation_confidence_threshold": 0.45, "match_iou_threshold": 0.2, "match_center_distance_ratio": 0.65, "max_active_cameras": 2, "adaptive_burst_enabled": true, "burst_max_active_cameras": 3, "capacity_wait_seconds": 5.0, "deferred_reid_enabled": true, "deferred_reid_delay_seconds": 20.0, "deferred_reid_min_crop_pixels": 4096, "deferred_reid_rate_per_minute": 6, "related_sequence_window_seconds": 30.0, "camera_transition_routes": [], "max_tracks_per_session": 100, "reid_enabled": false, "reid_model_path": "", "reid_device": "AUTO", "reid_match_threshold": 0.7, "reid_max_age_seconds": 30.0, "reid_max_embeddings_per_frame": 8, "reid_refresh_interval_frames": 8, "vehicle_reid_enabled": false, "vehicle_reid_model_path": "", "vehicle_reid_device": "AUTO", "vehicle_reid_match_threshold": 0.8, "vehicle_reid_labels": ["car", "truck", "bus", "motorcycle"], "tracking_profile": "default", "reid_spatial_gate_ratio": 1.35, "reid_top_two_margin": 0.05, "reid_gallery_size": 5, "reid_provisional_hits": 2, "sparse_buffer_iou_small": 0.08, "sparse_buffer_iou_large": 0.2, "entity_relink_enabled": false, "ambiguity_min_person_tracks": 2}},
};
const CAMERA_DEFAULTS = {
  homekit: {"enabled": false, "allow_software_encoding": false, "source": "live", "audio": false, "object_motion": false, "port": 0, "encoder": "local"},
  incident_notifications_enabled: true,
  live_view: {"main": {"fit": "cover", "focal_x": 50.0, "focal_y": 50.0, "zoom": 1.0}, "live": {"fit": "cover", "focal_x": 50.0, "focal_y": 50.0, "zoom": 1.0}, "lens": {"projection": "standard", "fov_degrees": 180.0, "center_x": 50.0, "center_y": 50.0, "radius": 50.0, "vertical_fov_degrees": null}},
  record: true,
  record_sub: true,
  recording_fragmented: false,
  retention: {"main_days": null, "live_days": null},
  require_incident_zone: null,
  object_activity_attribution: "inherit",
  stationary_subject_presence: "inherit",
  stationary_person_suppression: "inherit",
  parked_double_check_seconds: "inherit",
  motion_qualification: {"mode": "inherit", "sensitivity": "inherit", "stationary_object_tolerance": "inherit", "illumination_filter_enabled": null, "frame_width": null, "visual_backup_grace_seconds": null, "visual_backup_min_score": null, "visual_backup_min_consecutive": null, "visual_backup_cooldown_seconds": null, "visual_backup_max_triggers_5m": null, "borderline_rescue_enabled": null, "borderline_margin": null, "suppression_verification_rate": null, "spatial_alignment": {"mode": "auto", "confidence": 0.0, "scale_x": 1.0, "scale_y": 1.0, "offset_x": 0.0, "offset_y": 0.0}, "pipeline": {"qualification": null, "observation": null, "fusion": null}},
  speech: {"enabled": false, "transcribe": false, "source": "main", "vad_threshold": 0.5, "min_speech_ms": 300, "hangover_ms": 800, "pre_roll_ms": 500, "max_segment_seconds": 30.0, "conversation_idle_ms": 10000, "incidents": "attach", "trigger_min_speech_ms": 1500, "trigger_cooldown_seconds": 60.0, "trigger_max_per_5m": 5, "notify": "motion"},
};

const zone = (name, points, objectClasses, { color = "#22c55e", behavior = "incident" } = {}) => ({
  name, color, enabled: true, points: points.map(([x, y]) => ({ x, y })), object_classes: objectClasses,
  confidence_threshold: null, min_depth_m: null, max_depth_m: null, behavior, exclude_from_ema: false,
  notifications_enabled: true, trigger: "bottom_center",
});

const CAMERA_SETUP = {
  "front-door": { host: "10.0.20.11", doorbell: true, zones: [zone("Porch", [[0.2, 0.68], [0.8, 0.68], [0.86, 1], [0.14, 1]], ["person", "dog", "cat"])] },
  "front-driveway": { host: "10.0.20.12", zones: [zone("Driveway", [[0.03, 0.46], [0.55, 0.46], [1, 1], [0, 1]], ["person", "car", "truck", "bicycle"])] },
  "side-yard": { host: "10.0.20.13", zones: [
    zone("Side path", [[0.36, 0.55], [0.52, 0.55], [0.62, 1], [0.28, 1]], ["person", "dog", "cat"]),
    zone("Lawn", [[0, 0.56], [1, 0.56], [1, 1], [0, 1]], ["person", "dog"], { color: "#38bdf8" }),
  ] },
  garage: { host: "10.0.20.14", zones: [zone("Garage apron", [[0.2, 0.68], [0.8, 0.68], [0.92, 1], [0.08, 1]], ["person", "car", "truck", "bicycle"])] },
  "back-patio": { host: "10.0.20.15", zones: [zone("Patio", [[0, 0.62], [0.6, 0.62], [0.7, 1], [0, 1]], ["person", "dog", "cat"])] },
  street: { host: "10.0.20.16", zones: [
    zone("Sidewalk", [[0, 0.57], [1, 0.57], [1, 0.63], [0, 0.63]], ["person", "dog", "bicycle"]),
    zone("Road", [[0, 0.63], [1, 0.63], [1, 0.9], [0, 0.9]], ["car", "truck"], { color: "#f59e0b", behavior: "none" }),
  ] },
};

function cameraConfig({ id, name }) {
  const { host, doorbell = false, zones } = CAMERA_SETUP[id];
  return {
    homekit: structuredClone(CAMERA_DEFAULTS.homekit),
    incident_notifications_enabled: true,
    id, name,
    // Streams come through the go2rtc relay, as the install guides recommend,
    // so no camera password is part of the address.
    stream_url: `rtsp://127.0.0.1:8554/${id.replace(/-/g, "_")}_main`,
    live_stream_url: `rtsp://127.0.0.1:8554/${id.replace(/-/g, "_")}_sub`,
    ...structuredClone(Object.fromEntries(Object.entries(CAMERA_DEFAULTS).filter(([key]) => key !== "homekit" && key !== "incident_notifications_enabled"))),
    onvif: { enabled: true, host, port: 8000, username: "survng", password: "__SURVNG_SECRET_SET__" },
    doorbell: { enabled: doorbell, topics: ["RuleEngine/MyRuleDetector/Visitor"], cooldown_seconds: 30.0, max_per_5m: 5, notify: "always" },
    zones: structuredClone(zones),
  };
}

export const CONFIG = { ...CONFIG_BASE, cameras: CAMERAS.map(cameraConfig) };
export const ZONES = Object.fromEntries(CONFIG.cameras.map((camera) => [camera.id, camera.zones.map((item) => item.name)]));

// ---------------------------------------------------------------------------
// Pictures
// ---------------------------------------------------------------------------

/** Bounding box of a sceneSvg subject in scene pixels (1280×720). */
export function subjectBox({ kind, x, y, s = 1 }) {
  const round = (box) => Object.fromEntries(Object.entries(box).map(([key, value]) => [key, Math.round(value)]));
  if (kind === "person") return round({ x1: x - 46 * s, y1: y - 300 * s, x2: x + 46 * s, y2: y + 2 * s });
  if (kind === "car") return round({ x1: x - 180 * s, y1: y - 165 * s, x2: x + 180 * s, y2: y + 2 * s });
  if (kind === "van") return round({ x1: x - 200 * s, y1: y - 230 * s, x2: x + 200 * s, y2: y + 2 * s });
  if (kind === "dog") return round({ x1: x - 84 * s, y1: y - 122 * s, x2: x + 74 * s, y2: y });
  return round({ x1: x - 40 * s, y1: y - 52 * s, x2: x + 40 * s, y2: y });
}

const LABEL_FOR = { person: "person", car: "car", van: "truck", dog: "dog" };

/** What each camera sees right now (10:30 AM). */
export const LIVE_SUBJECTS = {
  ...RESTING_SUBJECTS,
  "side-yard": [{ kind: "person", x: 640, y: 640, s: 1.05, color: "#4d6b3c" }],
};

/** The live still of a camera (snapshot.jpg, preview frames). */
export function livePicture(cameraId, { subjects = LIVE_SUBJECTS[cameraId] || [], stamp = NOW, ...rest } = {}) {
  return sceneSvg(cameraId, { subjects, stamp, ...rest });
}

/** An incident's cover picture; opts.crop = { x1, y1, x2, y2 } returns that part of it. */
export function incidentPicture(card, { crop = null } = {}) {
  const svg = sceneSvg(card.camera_id, { subjects: card._subjects || [], stamp: Date.parse(card.snapshot_captured_at || card.start_at) });
  if (!crop) return svg;
  const width = Math.max(1, crop.x2 - crop.x1);
  const height = Math.max(1, crop.y2 - crop.y1);
  return svg.replace(/width="\d+" height="\d+" viewBox="[^"]*"/, `width="${Math.round(width)}" height="${Math.round(height)}" viewBox="${crop.x1} ${crop.y1} ${width} ${height}"`);
}

// ---------------------------------------------------------------------------
// Runtime status
// ---------------------------------------------------------------------------

// Last motion per camera, in seconds before NOW (Side Yard is moving now).
const LAST_MOTION = { "front-door": -1060, "front-driveway": -310, "side-yard": -6, garage: -5490, "back-patio": -2560, street: -1100 };

/** One /api/cameras entry: a healthy, connected, recording camera. */
export function cameraStatus(id, extra = {}) {
  const name = CAMERAS.find((camera) => camera.id === id)?.name || id;
  const frameAt = isoAt(-0.4);
  return {
    id, name,
    running: true, connected: true, capture_running: true, capture_connectivity: "healthy", capture_reconnects: 0,
    frame_fresh: true, last_frame_age_seconds: 0.4,
    main_running: true, main_frame_fresh: true, main_last_frame_age_seconds: 0.5,
    last_frame_at: frameAt, main_last_frame_at: frameAt, last_error: "", main_last_error: "",
    capture_stats: { live: { frames: 1_843_220, reconnects: 0, fps: 10.0 }, main: { frames: 3_686_410, reconnects: 0, fps: 20.0 } },
    stream_dimensions: { live: { width: 640, height: 360 }, main: { width: 2560, height: 1440 } },
    onvif_enabled: true, onvif_connected: true,
    onvif_last_event_at: isoAt(-4), onvif_last_camera_event_at: isoAt(-4),
    onvif_last_motion_event_at: LAST_MOTION[id] != null ? isoAt(LAST_MOTION[id]) : null,
    spatial_alignment: { mode: "auto", state: "aligned", confidence: 0.94 },
    last_motion_at: LAST_MOTION[id] != null ? isoAt(LAST_MOTION[id]) : null,
    detection_enabled: true,
    object_tracking: { enabled: true, active: id === "side-yard", sessions: id === "side-yard" ? 1 : 0 },
    motion_qualification: { mode: "camera_rescue", sensitivity: "balanced", sample_fps: 5.0, frame_width: 320, queue_depth: 0, retry_queue_depth: 0, analysis_queue_depth: 0, analysis_worker_running: true, event_worker_running: true, generation_clean: true },
    lifecycle: { phase: "running" },
    startup: { state: "ready" },
    expected_enabled: true,
    incident_notifications_enabled: true,
    recording: true, sub_recording: true, recording_enabled: true, recording_configured: true, record_sub_enabled: true,
    recording_timestamp_health: { main: { state: "healthy" }, live: { state: "healthy" } },
    media_sessions: {},
    ...extra,
  };
}

/** All six cameras; overrides = { cameraId: { ...fields } }. */
export function cameraStatuses(overrides = {}) {
  return CAMERAS.map((camera) => cameraStatus(camera.id, overrides[camera.id]));
}

/** GET /api/system/status: running for 6 days, 2.4 TB free of 3.6 TB, detector on the GPU. */
export function statusFor(overrides = {}) {
  const total = 3_600_000_000_000;
  const free = 2_410_000_000_000;
  return {
    instance_id: "guide-7f3a2c",
    package_version: "2.1.0",
    lifecycle: "running",
    uptime_seconds: 6 * 86400 + 3 * 3600 + 14 * 60,
    version: { deployment_mode: "docker", sha: "634b50d9c1e2", short_sha: "634b50d", branch: "v2.1" },
    resources: { cpu_load_percent: 23.4, application_memory_bytes: 2_310_000_000 },
    storage: { total_bytes: total, used_bytes: total - free, free_bytes: free, used_percent: Math.round(((total - free) / total) * 1000) / 10, sampled_at: isoAt(-140), available: true },
    cameras: { total: 6, enabled: 6, online: 6, recording_expected: 6, recording: 6 },
    mqtt: { enabled: false, connected: false, server_lifecycle: "running" },
    detector: {
      enabled: true, configured_backend: "openvino", loaded_backend: "openvino", configured_device: "GPU", loaded_device: "GPU",
      input_shape: [1, 3, 640, 640], output_format: "yolo", labels: 80, openvino_loaded: true, coreml_loaded: false, opencv_loaded: false,
      cache_enabled: true, model_load_ms: 1840, warmup_enabled: true, warmup_ms: 212, warmup_error: "",
      runtime: { last_inference_ms: 11.6, average_inference_ms: 12.3, detection_fps: 7.8, inferences: 2_184_330, errors: 0 },
      lifecycle: { state: "running" },
    },
    go2rtc: { healthy: true, hosts: [{ host: "127.0.0.1:1984", healthy: true, streams: 12, error: "" }] },
    camera_startup: { state: "complete", cameras: {}, application_startup: {} },
    ...overrides,
  };
}

// ---------------------------------------------------------------------------
// Incidents
// ---------------------------------------------------------------------------

/**
 * One incident card, shaped like the feed items event_store/scenes.py builds.
 * spec = { id, camera, at (seconds from NOW), seconds (length), subjects (sceneSvg
 * subjects on the cover), labels (defaults to the subjects' labels), zones,
 * event (representative event id), trigger, cameras (other cameras it reached) }.
 */
export function incidentCard({ id, camera, at, seconds = 20, subjects = [], labels, zones = [], event, trigger = "camera", cameras = [], coverOffset }) {
  const cover = coverOffset ?? Math.min(seconds / 2, 8);
  const objects = subjects.filter((item) => LABEL_FOR[item.kind]).map((item, index) => ({
    label: LABEL_FOR[item.kind], confidence: item.confidence ?? Math.round((0.88 - index * 0.06) * 100) / 100, box: subjectBox(item),
    zones: zones.filter((name) => (ZONES[camera] || []).includes(name)),
    detection_frame_width: 1280, detection_frame_height: 720, incident_eligible: true, track_id: index + 1, snapshot_visible: true,
  }));
  const allLabels = [...new Set(labels || objects.map((item) => item.label))].sort();
  const observation = `obs-${id.replace(/^incident-/, "")}-cover`;
  const events = [event, ...cameras.map((_, index) => event + 1 + index)];
  return {
    id, incident_id: id, revision: 3, schema_version: 3,
    camera_id: camera, camera_ids: [camera, ...cameras],
    start_at: isoAt(at), end_at: isoAt(at + seconds), start_epoch: epochAt(at), last_epoch: epochAt(at + seconds),
    created_at: isoAt(at + cover), representative_event_id: event, evidence_revision: 1,
    snapshot_path: "available", snapshot_url: `/api/incidents/observations/${observation}/snapshot`, snapshot_observation_id: observation,
    snapshot_captured_at: isoAt(at + cover), image_version: `${event}-1`,
    labels: allLabels, zones: [...new Set(zones)].sort(), has_objects: allLabels.length > 0, kind: allLabels.length ? "object" : "motion",
    trigger_source: trigger, review_verdict: null,
    event_count: events.length, event_ids: events, objects,
    events: events.map((eventId, index) => ({
      id: eventId, camera_id: index ? cameras[index - 1] : camera, kind: allLabels.length ? "object" : "motion",
      created_at: isoAt(at + (index ? cover + 20 * index : cover)), snapshot_captured_at: isoAt(at + (index ? cover + 20 * index : cover)),
      evidence_revision: 1, has_objects: allLabels.length > 0, labels: allLabels, trigger_source: index ? "camera" : trigger,
      ...(index ? {} : { objects }),
    })),
    // Not part of the API: what the cover picture shows (stripped from responses).
    _subjects: subjects,
  };
}

const STORY_START = Date.parse("2026-11-25T15:24:20Z");
const storyAt = Math.round((STORY_START - NOW) / 1000);

/** This morning's incidents, newest first. */
export const INCIDENTS = [
  incidentCard({ id: "incident-side-yard-1029", camera: "side-yard", at: -14, seconds: 12, coverOffset: 6, event: 990, zones: ["Lawn", "Side path"],
    subjects: [{ kind: "person", x: 600, y: 600, s: 1.0, color: "#4d6b3c" }] }),
  incidentCard({ id: "incident-story-1", camera: "front-driveway", at: storyAt, seconds: 102, coverOffset: 30.5, event: 930, cameras: ["front-door", "side-yard"],
    labels: ["car", "dog", "person"], zones: ["Driveway", "Entry", "Lawn"],
    subjects: [RESTING_SUBJECTS["front-driveway"][0], { kind: "person", x: 700, y: 610, s: 1.1, color: "#7a3b3b" }] }),
  incidentCard({ id: "incident-front-door-1012", camera: "front-door", at: -1075, seconds: 34, event: 924, zones: ["Porch"],
    subjects: [{ kind: "person", x: 560, y: 600, s: 1.2, color: "#5b3a1e" }, { kind: "package", x: 680, y: 585, s: 1 }] }),
  incidentCard({ id: "incident-street-1011", camera: "street", at: -1110, seconds: 48, event: 921, zones: ["Sidewalk"],
    subjects: [{ kind: "van", x: 560, y: 610, s: 1.0 }, { kind: "person", x: 900, y: 448, s: 0.72, color: "#5b3a1e" }, ...RESTING_SUBJECTS.street] }),
  incidentCard({ id: "incident-street-0958", camera: "street", at: -1890, seconds: 9, event: 917, zones: [],
    subjects: [{ kind: "car", x: 420, y: 600, s: 0.85, color: "#c9ced4" }, ...RESTING_SUBJECTS.street] }),
  incidentCard({ id: "incident-back-patio-0947", camera: "back-patio", at: -2570, seconds: 41, event: 912, zones: ["Patio"],
    subjects: [{ kind: "dog", x: 520, y: 640, s: 1.15 }] }),
  incidentCard({ id: "incident-side-yard-0920", camera: "side-yard", at: -4185, seconds: 95, event: 905, zones: ["Lawn"],
    subjects: [{ kind: "person", x: 840, y: 650, s: 1.1, color: "#2f4f7f" }] }),
  incidentCard({ id: "incident-garage-0852", camera: "garage", at: -5850, seconds: 64, event: 896, zones: ["Garage apron"],
    subjects: [{ kind: "car", x: 700, y: 655, s: 1.35, color: "#3d4f66" }, { kind: "person", x: 300, y: 640, s: 1.1, color: "#2f4f7f" }] }),
  incidentCard({ id: "incident-street-0815", camera: "street", at: -8080, seconds: 26, event: 884, zones: ["Sidewalk"],
    subjects: [{ kind: "person", x: 420, y: 448, s: 0.78, color: "#6b2f5a" }, { kind: "dog", x: 520, y: 448, s: 0.5, color: "#d8c3a0" }, ...RESTING_SUBJECTS.street] }),
  incidentCard({ id: "incident-front-driveway-0758", camera: "front-driveway", at: -9080, seconds: 18, event: 879, zones: ["Driveway"],
    subjects: [{ kind: "car", x: 760, y: 600, s: 1.0, color: "#8a8f96" }] }),
  incidentCard({ id: "incident-back-patio-0731", camera: "back-patio", at: -10710, seconds: 380, event: 872, zones: ["Patio"],
    subjects: [{ kind: "person", x: 300, y: 600, s: 1.05, color: "#7a3b3b" }] }),
  // Motion only: wind in the trees, a shadow moving across the path.
  incidentCard({ id: "incident-side-yard-0840", camera: "side-yard", at: -6580, seconds: 7, event: 892 }),
  incidentCard({ id: "incident-back-patio-0652", camera: "back-patio", at: -13680, seconds: 5, event: 866 }),
];

export const incidentById = (id) => INCIDENTS.find((card) => card.id === id || card.incident_id === id) || null;
export const incidentForEvent = (eventId) => INCIDENTS.find((card) => card.event_ids.includes(Number(eventId))) || null;
const incidentForObservation = (observation) => INCIDENTS.find((card) => card.snapshot_observation_id === observation) || null;

/** A card as the API sends it (without the private picture description). */
export const publicCard = ({ _subjects, ...card }) => structuredClone(card);

/** GET /api/incidents/feed for this request URL. */
export function feedPayload(url, items = INCIDENTS) {
  const params = url.searchParams;
  const type = params.get("event_type") || "object";
  const cameraId = params.get("camera_id") || "";
  const label = params.get("object_label") || "";
  const zoneName = params.get("zone") || "";
  const limit = Math.max(1, Math.min(Number(params.get("limit")) || 18, 100));
  const offset = Math.max(0, Number(params.get("offset")) || 0);
  const scanned = items.filter((card) => type === "object" ? card.has_objects : type === "motion" ? !card.has_objects : true);
  const matched = scanned.filter((card) => (!cameraId || card.camera_ids.includes(cameraId))
    && (!label || card.labels.includes(label)) && (!zoneName || card.zones.includes(zoneName)));
  return {
    items: matched.slice(offset, offset + limit).map(publicCard),
    limit, offset, has_more: offset + limit < matched.length,
    facets: {
      camera_ids: [...new Set(scanned.flatMap((card) => card.camera_ids))].sort(),
      labels: [...new Set(scanned.flatMap((card) => card.labels))].sort(),
      zones: [...new Set(scanned.flatMap((card) => card.zones))].sort(),
    },
  };
}

// ---------------------------------------------------------------------------
// Handler
// ---------------------------------------------------------------------------

function cropFromQuery(url) {
  const values = (url.searchParams.get("focus_bbox") || "").split(",").map(Number);
  if (values.length !== 4 || !values.every(Number.isFinite)) return null;
  const [x1, y1, x2, y2] = values;
  const zoom = Math.max(1, Number(url.searchParams.get("zoom")) || 1);
  const aspect = (Number(url.searchParams.get("aspect_w")) || 16) / (Number(url.searchParams.get("aspect_h")) || 9);
  let width = (x2 - x1) * 1.6 / zoom;
  let height = (y2 - y1) * 1.6 / zoom;
  if (width / height < aspect) width = height * aspect; else height = width / aspect;
  width = Math.min(width, 1280);
  height = Math.min(height, 720);
  const cx = (x1 + x2) / 2;
  const cy = (y1 + y2) / 2;
  const left = Math.max(0, Math.min(1280 - width, cx - width / 2));
  const top = Math.max(0, Math.min(720 - height, cy - height / 2));
  return { x1: Math.round(left), y1: Math.round(top), x2: Math.round(left + width), y2: Math.round(top + height) };
}

/** Return true when the request was answered. */
export async function shellHandler(ctx) {
  const { path, url } = ctx;
  if (path === "/api/system/status") return ctx.json(statusFor()), true;
  if (path === "/api/config") return ctx.json(structuredClone(CONFIG)), true;
  if (path === "/api/cameras") return ctx.json(cameraStatuses()), true;
  if (path === "/api/incidents/feed") return ctx.json(feedPayload(url)), true;
  let match = path.match(/^\/api\/cameras\/([^/]+)\/(snapshot\.jpg|stream\.mjpg|zone-snapshot\.jpg)$/);
  if (match) return ctx.svg(livePicture(decodeURIComponent(match[1]))), true;
  match = path.match(/^\/api\/incidents\/observations\/([^/]+)\/snapshot$/);
  if (match && incidentForObservation(decodeURIComponent(match[1]))) {
    return ctx.svg(incidentPicture(incidentForObservation(decodeURIComponent(match[1])), { crop: cropFromQuery(url) })), true;
  }
  match = path.match(/^\/api\/events\/(\d+)\/(snapshot|thumbnail)\.jpg$/);
  if (match && incidentForEvent(match[1])) return ctx.svg(incidentPicture(incidentForEvent(match[1]))), true;
  return false;
}
