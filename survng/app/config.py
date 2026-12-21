from __future__ import annotations

import json
import math
import os
import re
import tempfile
from pathlib import Path
from typing import Any, Literal, Optional
from urllib.parse import unquote, urlsplit

from pydantic import BaseModel, ConfigDict, Field, HttpUrl, ValidationInfo, field_validator, model_validator

from .proxy import ProxyConfig

CONFIG_PATH_ENV = "SURVNG_CONFIG_PATH"

ApiScope = Literal["read", "camera:control", "admin"]


class ApiTokenConfig(BaseModel):
    id: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9._-]+$")
    name: str = Field(min_length=1, max_length=128)
    token_hash: str = Field(
        min_length=20,
        max_length=64,
        pattern=r"^(?:[0-9a-f]{64}|__SURVNG_SECRET_SET__)$",
    )
    scopes: list[ApiScope] = Field(default_factory=lambda: ["read"])

    @field_validator("scopes")
    @classmethod
    def validate_scopes(cls, value: list[ApiScope]) -> list[ApiScope]:
        normalized = list(dict.fromkeys(value))
        if not normalized:
            raise ValueError("API tokens require at least one scope")
        return normalized


class ApiAuthConfig(BaseModel):
    enabled: bool = False
    tokens: list[ApiTokenConfig] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_tokens(self) -> "ApiAuthConfig":
        token_ids = [token.id for token in self.tokens]
        # Masked values are resolved by the HTTP boundary before persistence.
        token_hashes = [token.token_hash for token in self.tokens if token.token_hash != "__SURVNG_SECRET_SET__"]
        if len(token_ids) != len(set(token_ids)):
            raise ValueError("API token ids must be unique")
        if len(token_hashes) != len(set(token_hashes)):
            raise ValueError("API token hashes must be unique")
        if self.enabled and not self.tokens:
            raise ValueError("API authentication cannot be enabled without a token")
        return self


WebRole = Literal["admin", "viewer"]
PASSWORD_HASH_PATTERN = (
    r"^(?:__SURVNG_SECRET_SET__|scrypt\$\d+\$\d+\$\d+\$[0-9a-f]+\$[0-9a-f]+)$"
)


class WebUserConfig(BaseModel):
    id: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9._-]+$")
    username: str = Field(min_length=3, max_length=64, pattern=r"^[A-Za-z][A-Za-z0-9._-]*$")
    display_name: str = Field(default="", max_length=128)
    role: WebRole = "viewer"
    password_hash: str = Field(min_length=20, max_length=256, pattern=PASSWORD_HASH_PATTERN)
    session_epoch: int = Field(default=0, ge=0)

    @field_validator("username")
    @classmethod
    def normalize_username(cls, value: str) -> str:
        return value.strip()

    @field_validator("display_name")
    @classmethod
    def normalize_display_name(cls, value: str) -> str:
        return value.strip()


class WebAuthConfig(BaseModel):
    enabled: bool = False
    session_key: str = Field(default="", max_length=64, pattern=r"^(?:|[0-9a-f]{64}|__SURVNG_SECRET_SET__)$")
    session_days: int = Field(default=14, ge=1, le=365)
    users: list[WebUserConfig] = Field(default_factory=list)
    # Server-managed cookie digests; persisted so logout survives process restart.
    revoked_sessions: dict[str, int] = Field(default_factory=dict)

    @field_validator("revoked_sessions")
    @classmethod
    def validate_revoked_sessions(cls, value: dict[str, int]) -> dict[str, int]:
        if any(not re.fullmatch(r"[0-9a-f]{64}", digest) or expires <= 0 for digest, expires in value.items()):
            raise ValueError("revoked sessions require SHA-256 digests and positive expirations")
        return value

    @model_validator(mode="after")
    def validate_users(self) -> "WebAuthConfig":
        user_ids = [user.id for user in self.users]
        usernames = [user.username.casefold() for user in self.users]
        if len(user_ids) != len(set(user_ids)):
            raise ValueError("web user ids must be unique")
        if len(usernames) != len(set(usernames)):
            raise ValueError("web usernames must be unique")
        if self.enabled and self.users and not any(user.role == "admin" for user in self.users):
            raise ValueError("sign-in cannot be enabled without an administrator")
        return self


class TlsConfig(BaseModel):
    enabled: bool = False
    port: int = Field(default=0, ge=0, le=65535)
    hostname: str = Field(default="", max_length=255)

    @field_validator("hostname")
    @classmethod
    def normalize_hostname(cls, value: str) -> str:
        host = value.strip().rstrip(".")
        if not host:
            return ""
        if any(ch.isspace() for ch in host) or "/" in host or "@" in host:
            raise ValueError("TLS hostname must be a DNS name or IP address")
        return host


class OnvifConfig(BaseModel):
    enabled: bool = False
    host: str = Field(default="", max_length=255)
    port: int = Field(default=8000, ge=1, le=65535)
    username: str = Field(default="", max_length=256)
    password: str = Field(default="", max_length=1024)


class ZonePoint(BaseModel):
    x: float = Field(ge=0.0, le=1.0)
    y: float = Field(ge=0.0, le=1.0)


class DetectionZone(BaseModel):
    name: str
    color: str = "#22c55e"
    enabled: bool = True
    points: list[ZonePoint] = Field(default_factory=list)
    object_classes: list[str] = Field(default_factory=list)
    confidence_threshold: float | None = Field(default=None, ge=0.01, le=0.99)
    min_depth_m: float | None = Field(default=None, ge=0.01, le=500.0)
    max_depth_m: float | None = Field(default=None, ge=0.01, le=500.0)
    behavior: Literal["incident", "ignore", "none"] = "incident"
    exclude_from_ema: bool = False
    # False is "Detect only": motion here still feeds motion analysis and helps
    # find objects, but never opens a motion incident by itself.
    motion_incidents: bool = True
    notifications_enabled: bool = True
    trigger: Literal["bottom_center"] = "bottom_center"

    @model_validator(mode="after")
    def validate_depth_range(self) -> "DetectionZone":
        if (
            self.min_depth_m is not None
            and self.max_depth_m is not None
            and self.min_depth_m > self.max_depth_m
        ):
            raise ValueError("zone minimum depth must not exceed its maximum depth")
        return self


class IntegrationNotificationConfig(BaseModel):
    enabled: bool = True
    exclude_motion: bool = False
    base_url: str = ""

    @field_validator("base_url")
    @classmethod
    def validate_base_url(cls, value: str) -> str:
        value = value.strip().rstrip("/")
        if not value:
            return ""
        parsed = urlsplit(value)
        if (parsed.scheme not in {"http", "https"} or not parsed.hostname
                or parsed.username is not None or parsed.password is not None
                or parsed.query or parsed.fragment or any(char.isspace() for char in value)):
            raise ValueError("Notification URL must be an HTTP(S) base URL without credentials, query, or fragment")
        try:
            parsed.port
        except ValueError as error:
            raise ValueError("Notification URL has an invalid port") from error
        return value


class MqttConfig(BaseModel):
    enabled: bool = False
    host: str = Field(default="", max_length=255)
    port: int = Field(default=1883, ge=1, le=65535)
    username: str = Field(default="", max_length=256)
    password: str = Field(default="", max_length=1024)
    client_id: str = "survng"
    topic_prefix: str = "survng"
    qos: int = Field(default=0, ge=0, le=2)
    tls: bool = False
    discovery_enabled: bool = True
    discovery_prefix: str = "homeassistant"
    incident_events_enabled: bool = True
    server_status_enabled: bool = True
    server_name: str = Field(default="SurvNG Server", min_length=1, max_length=128)
    server_metrics_interval_seconds: int = Field(default=30, ge=10, le=3600)

    @field_validator("topic_prefix", "discovery_prefix", mode="before")
    @classmethod
    def normalize_mqtt_topic_prefix(cls, value: object, info: ValidationInfo) -> str:
        prefix = str(value or "").strip().strip("/")
        if not prefix:
            return "survng" if info.field_name == "topic_prefix" else "homeassistant"
        if any(character in prefix for character in ("+", "#", "\x00")):
            raise ValueError("MQTT topic prefix cannot contain wildcards or null bytes")
        return prefix


class SystemReviewConfig(BaseModel):
    """Cadence for the site briefing. Automatic classes are an allowlist."""

    # Scheduled AI review can upload retained images and incur provider cost.
    # Existing installations must opt in explicitly.
    cadence: Literal["off", "daily", "weekly"] = "off"
    automatic_classes: list[str] = Field(default_factory=list)

    @field_validator("automatic_classes")
    @classmethod
    def known_automatic_classes(cls, value: list[str]) -> list[str]:
        from .system_review import AUTOMATIC_CLASS_IDS, normalize_automatic_classes

        normalized = normalize_automatic_classes(value)
        unknown = [item for item in normalized if item not in AUTOMATIC_CLASS_IDS]
        if unknown:
            raise ValueError(
                "unknown system review automatic class: " + ", ".join(unknown)
            )
        return normalized


class AuditAiConfig(BaseModel):
    enabled: bool = False
    assistant_enabled: bool = True
    provider: Literal["openai", "gemini", "openai_compatible"] = "openai"
    api_key: str = Field(default="", max_length=4096)
    base_url: str = Field(default="", max_length=2048)
    model: str = Field(default="", max_length=256)
    assistant_reasoning_model: str = Field(default="", max_length=256)
    timeout_seconds: float = Field(default=45.0, ge=5.0, le=120.0)
    allow_apply_recommendations: bool = False
    # Opt-in: word incident titles with the provider. The built-in title from
    # objects, cameras and zones stays the default and the fallback.
    incident_titles_enabled: bool = False
    incident_reviews_enabled: bool = False  # Automatically review evidence when an incident is opened.


class SemanticSearchConfig(BaseModel):
    """Optional local vision-language search runtime and indexing policy."""

    enabled: bool = False
    implementation: Literal[
        "mobileclip2_openvino", "openvino_manifest", "ollama", "siglip2"
    ] = "mobileclip2_openvino"
    model_dir: str = Field(default="", max_length=4096)
    siglip2_model_dir: str = Field(default="", max_length=4096)
    device: str = Field(default="GPU", min_length=1, max_length=64)
    ollama_base_url: str = Field(default="http://127.0.0.1:11434", max_length=2048)
    ollama_model: str = Field(default="embeddinggemma-2", max_length=256)
    ollama_dimensions: Literal[128, 256, 512, 768] = 768
    ollama_timeout_seconds: float = Field(default=60.0, ge=5.0, le=180.0)
    index_full_frame: bool = True
    index_object_crops: bool = True
    # Zero-shot person attribute filters over indexed person crops. Offered
    # only for attributes with a calibration for the active model generation.
    person_attributes: bool = True
    # User-trained object classifiers over indexed crops (Delivery vehicle
    # and any the operator creates). Off: nothing new is scored; stored
    # results and tags still show (docs/engineering/vehicle-classification-design.md).
    object_classifiers: bool = True
    # Calibration from scripts/calibrate-semantic-attributes.py report. Empty
    # reads semantic-attributes.json beside the database; a relative path is
    # read from the SurvNG folder.
    attribute_calibration_path: str = Field(default="", max_length=4096)
    max_object_crops_per_event: int = Field(default=24, ge=1, le=100)
    max_results: int = Field(default=100, ge=10, le=500)
    # Days of recent vectors Smart Search scores from memory (float16, about
    # 1.7 MB per 1,000 vectors at 768 dimensions). Searches reaching further
    # back also read the older vectors from the database, which takes longer.
    # 0 keeps every vector in memory, within the cache's fixed memory limit.
    search_cache_days: int = Field(default=30, ge=0, le=3650)
    backfill_batch_size: int = Field(default=25, ge=1, le=250)
    backfill_pause_seconds: float = Field(default=0.25, ge=0.01, le=5.0)
    worker_queue_size: int = Field(default=256, ge=16, le=4096)

    @field_validator("model_dir", "siglip2_model_dir", "attribute_calibration_path", mode="before")
    @classmethod
    def normalize_model_dir(cls, value: object) -> str:
        return str(value or "").strip()

    @field_validator("device", mode="before")
    @classmethod
    def normalize_device(cls, value: object) -> str:
        return str(value or "GPU").strip().upper() or "GPU"

    @field_validator("ollama_base_url", mode="before")
    @classmethod
    def normalize_ollama_base_url(cls, value: object) -> str:
        text = str(value or "").strip().rstrip("/")
        if not text:
            return "http://127.0.0.1:11434"
        parsed = urlsplit(text)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
            or any(char.isspace() for char in text)
        ):
            raise ValueError(
                "Ollama URL must be an HTTP(S) base URL without credentials, query, or fragment"
            )
        try:
            parsed.port
        except ValueError as error:
            raise ValueError("Ollama URL has an invalid port") from error
        return text

    @field_validator("ollama_model", mode="before")
    @classmethod
    def normalize_ollama_model(cls, value: object) -> str:
        text = str(value or "").strip()
        if not text or any(char.isspace() for char in text):
            raise ValueError("Ollama embedding model cannot be empty")
        return text

    @field_validator("ollama_dimensions", mode="before")
    @classmethod
    def normalize_ollama_dimensions(cls, value: object) -> object:
        if isinstance(value, str) and value.strip().isdigit():
            return int(value.strip())
        return value


class MotionStageSelection(BaseModel):
    stage_id: str
    implementation: str
    options: dict[str, Any] = Field(default_factory=dict)
    parallel_group: str = ""

    @field_validator("stage_id", "implementation", mode="before")
    @classmethod
    def normalize_stage_name(cls, value: object) -> str:
        normalized = str(value or "").strip()
        if not normalized:
            raise ValueError("motion stage name cannot be empty")
        return normalized

    @field_validator("parallel_group", mode="before")
    @classmethod
    def normalize_parallel_group(cls, value: object) -> str:
        return str(value or "").strip()


def _validate_unique_motion_stage_ids(
    graphs: dict[str, list[MotionStageSelection] | None],
) -> None:
    for graph_name, stages in graphs.items():
        if stages is None:
            continue
        stage_ids = [stage.stage_id for stage in stages]
        if len(stage_ids) != len(set(stage_ids)):
            raise ValueError(f"duplicate motion stage ID in {graph_name} graph")


class MotionPipelineConfig(BaseModel):
    qualification: list[MotionStageSelection] = Field(default_factory=list)
    observation: list[MotionStageSelection] = Field(default_factory=list)
    fusion: list[MotionStageSelection] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_unique_stage_ids(self) -> "MotionPipelineConfig":
        _validate_unique_motion_stage_ids(
            {
                "qualification": self.qualification,
                "observation": self.observation,
                "fusion": self.fusion,
            }
        )
        return self


class CameraMotionPipelineConfig(BaseModel):
    qualification: list[MotionStageSelection] | None = None
    observation: list[MotionStageSelection] | None = None
    fusion: list[MotionStageSelection] | None = None

    @model_validator(mode="after")
    def validate_unique_stage_ids(self) -> "CameraMotionPipelineConfig":
        _validate_unique_motion_stage_ids(
            {
                "qualification": self.qualification,
                "observation": self.observation,
                "fusion": self.fusion,
            }
        )
        return self


class MotionQualificationConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["camera", "camera_rescue", "adaptive"] = "camera_rescue"
    sensitivity: Literal["low", "balanced", "high"] = "balanced"
    stationary_object_tolerance: Literal["low", "balanced", "high"] = "balanced"
    illumination_filter_enabled: bool = False
    frame_width: int = Field(default=320, ge=240, le=960)
    sample_fps: float = Field(default=5.0, ge=2.0, le=10.0)
    camera_mode_background_fps: float = Field(default=2.0, ge=0.5, le=5.0)
    visual_backup_warmup_seconds: float = Field(default=10.0, ge=0.0, le=120.0)
    visual_backup_grace_seconds: float = Field(default=1.5, ge=0.0, le=5.0)
    visual_backup_min_score: float = Field(default=0.70, ge=0.0, le=1.0)
    visual_backup_score_margin: float = Field(default=0.15, ge=0.0, le=0.5)
    visual_backup_min_consecutive: int = Field(default=3, ge=2, le=10)
    visual_backup_cooldown_seconds: float = Field(default=20.0, ge=5.0, le=300.0)
    visual_backup_max_triggers_5m: int = Field(default=3, ge=1, le=30)
    window_seconds: float = Field(default=1.6, ge=0.8, le=4.0)
    post_trigger_seconds: float = Field(default=2.5, ge=0.5, le=6.0)
    burst_quiet_seconds: float = Field(default=0.5, ge=0.1, le=2.0)
    max_concurrent_analysis: int = Field(default=2, ge=1, le=16)
    rejected_sample_rate: float = Field(default=1.0, ge=0.0, le=1.0)
    suppression_verification_rate: float = Field(default=0.05, ge=0.0, le=1.0)
    borderline_rescue_enabled: bool = True
    borderline_margin: float = Field(default=0.03, ge=0.0, le=0.10)
    pipeline: MotionPipelineConfig = Field(default_factory=MotionPipelineConfig)

    def motion_ring_size(self) -> int:
        """Frames retained per camera for qualification and its evidence.

        Covers the analysis window, the post-trigger horizon, and three
        seconds of margin for timestamp jitter.
        """
        return max(
            12,
            round(
                self.sample_fps
                * (self.window_seconds + self.post_trigger_seconds + 3.0)
            ),
        )


class MotionSpatialAlignmentConfig(BaseModel):
    mode: Literal["auto", "identity", "affine", "untrusted"] = "auto"
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    scale_x: float = Field(default=1.0, ge=0.1, le=10.0)
    scale_y: float = Field(default=1.0, ge=0.1, le=10.0)
    offset_x: float = Field(default=0.0, ge=-1.0, le=1.0)
    offset_y: float = Field(default=0.0, ge=-1.0, le=1.0)


class CameraMotionQualificationConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["inherit", "camera", "camera_rescue", "adaptive"] = "inherit"
    sensitivity: Literal["inherit", "low", "balanced", "high"] = "inherit"
    stationary_object_tolerance: Literal["inherit", "low", "balanced", "high"] = "inherit"
    illumination_filter_enabled: bool | None = None
    frame_width: int | None = Field(default=None, ge=240, le=960)
    visual_backup_grace_seconds: float | None = Field(default=None, ge=0.0, le=5.0)
    visual_backup_min_score: float | None = Field(default=None, ge=0.0, le=1.0)
    visual_backup_min_consecutive: int | None = Field(default=None, ge=2, le=10)
    visual_backup_cooldown_seconds: float | None = Field(default=None, ge=5.0, le=300.0)
    visual_backup_max_triggers_5m: int | None = Field(default=None, ge=1, le=30)
    borderline_rescue_enabled: bool | None = None
    borderline_margin: float | None = Field(default=None, ge=0.0, le=0.10)
    suppression_verification_rate: float | None = Field(default=None, ge=0.0, le=1.0)
    spatial_alignment: MotionSpatialAlignmentConfig = Field(
        default_factory=MotionSpatialAlignmentConfig
    )
    pipeline: CameraMotionPipelineConfig = Field(default_factory=CameraMotionPipelineConfig)


class CameraRetentionConfig(BaseModel):
    main_days: int | None = Field(default=None, ge=1, le=3650)
    live_days: int | None = Field(default=None, ge=1, le=3650)


class ShadowRunConfig(BaseModel):
    """Shadow run of the clean-slate incident design (step 1). Off by default.

    When on, the new rules run beside today's system and record, in their own
    ``shadow-run.sqlite3`` file, what they would have produced. Nothing today's
    system does or shows changes: no notification, no AI call, no change to
    incidents, recordings, UI or integrations.
    """

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    # Save the frames the shadow run judged as small pictures (its own folder
    # beside its database; pruned by age and size).
    pictures: bool = True
    # Optional overrides of named thresholds from shadow_run/settings.py, for
    # tuning during the shadow week. Unknown names are ignored.
    thresholds: dict[str, float] = Field(default_factory=dict)


class IncidentRecordsConfig(BaseModel):
    """Incident records and the daily review page (clean-slate incident design). Off by default.

    Requires ``shadow_run.enabled``: records are built from what the shadow run
    produces, in their own ``incident-records.sqlite3`` file. When off: no
    file, no writes, no routes, no page. Nothing today's system does changes;
    Keep stores the mark and the recording spans it would pin, and pins none.
    """

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    # Optional overrides of named thresholds from incident_records/settings.py.
    thresholds: dict[str, float] = Field(default_factory=dict)


class DatabaseRetentionConfig(BaseModel):
    """Age out working data that no incident or retained evidence depends on.

    Event-linked rows follow their event; images follow snapshot retention,
    except motion-sample images, which are removed with their audit rows.
    """

    enabled: bool = True
    # Report what would be removed without deleting anything.
    dry_run: bool = True
    # Daily run at this host-local time (HH:MM), when camera activity is low.
    run_at: str = Field(default="03:00", pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    # Catch-up threshold: when the last completed run started longer ago than
    # this (the service was down at ``run_at``), startup runs the job after a
    # short delay instead of waiting for the next ``run_at``.
    interval_hours: float = Field(default=24.0, ge=1.0, le=168.0)
    # Empty live-discovery frames serve only as a 40-second confirmation baseline.
    empty_discovery_hours: float = Field(default=24.0, ge=1.0, le=720.0)
    # Unadmitted activity decisions, their samples and observations, and
    # finished candidate jobs. Main-stream recordings they point into expire
    # sooner.
    activity_days: int = Field(default=30, ge=1, le=3650)
    # Motion audits not linked to an incident.
    motion_audit_days: int = Field(default=30, ge=1, le=3650)


class RecordingRetentionConfig(BaseModel):
    enabled: bool = True
    automatic_cleanup: bool = False
    storage_limit_tb: float = Field(default=13.0, ge=0.1, le=1000.0)
    minimum_free_percent: float = Field(default=15.0, ge=1.0, le=95.0)
    target_free_percent: float = Field(default=20.0, ge=2.0, le=99.0)
    emergency_free_percent: float = Field(default=5.0, ge=0.5, le=50.0)
    main_days: int = Field(default=7, ge=1, le=3650)
    live_days: int = Field(default=21, ge=1, le=3650)
    snapshot_days: int = Field(default=3 * 365, ge=1, le=3650)
    cleanup_batch_files: int = Field(default=2000, ge=100, le=10000)

    @model_validator(mode="after")
    def validate_watermarks(self) -> "RecordingRetentionConfig":
        if self.target_free_percent <= self.minimum_free_percent:
            raise ValueError("retention target free percent must exceed the minimum")
        if self.emergency_free_percent >= self.minimum_free_percent:
            raise ValueError("retention emergency free percent must be below the minimum")
        return self


class ImageStorageConfig(BaseModel):
    format: Literal["webp", "jpeg"] = "webp"
    quality: int = Field(default=95, ge=1, le=100)


MediaStorageRole = Literal["recordings", "snapshots", "motion_audits", "clips", "exports"]

ALL_MEDIA_STORAGE_ROLES: list[MediaStorageRole] = [
    "recordings",
    "snapshots",
    "motion_audits",
    "clips",
    "exports",
]

DEFAULT_MEDIA_LOCATION_ID = "primary"
DEFAULT_MEDIA_LOCATION_NAME = "Primary media"


class MediaStorageLocationConfig(BaseModel):
    id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
    name: str = Field(default="", max_length=128)
    path: str = Field(min_length=1, max_length=4096)
    enabled: bool = True
    roles: list[MediaStorageRole] = Field(
        default_factory=lambda: list(ALL_MEDIA_STORAGE_ROLES)
    )
    # Retention trigger, never a capacity admission limit for media writes.
    reserve_percent: float = Field(default=15.0, ge=0.0, le=95.0)
    priority: int = Field(default=100, ge=1, le=1000)
    require_mount: bool = False

    @field_validator("roles")
    @classmethod
    def unique_roles(cls, value: list[MediaStorageRole]) -> list[MediaStorageRole]:
        roles = list(dict.fromkeys(value))
        if not roles:
            raise ValueError("media storage location requires at least one role")
        return roles


def primary_media_location(
    path: str,
    *,
    location_id: str = DEFAULT_MEDIA_LOCATION_ID,
    name: str = DEFAULT_MEDIA_LOCATION_NAME,
) -> MediaStorageLocationConfig:
    """Build the default single-disk media location for a storage root."""
    return MediaStorageLocationConfig(
        id=location_id,
        name=name,
        path=path,
        roles=list(ALL_MEDIA_STORAGE_ROLES),
    )


class MediaStorageConfig(BaseModel):
    placement: Literal["balanced", "priority"] = "balanced"
    locations: list[MediaStorageLocationConfig] = Field(
        default_factory=lambda: [primary_media_location("survng/storage")],
        min_length=1,
    )

    @model_validator(mode="after")
    def validate_locations(self) -> "MediaStorageConfig":
        if not self.locations:
            raise ValueError("media_storage.locations requires at least one location")
        ids = [location.id for location in self.locations]
        if len(ids) != len(set(ids)):
            raise ValueError("media storage location ids must be unique")
        paths = [str(Path(location.path).expanduser().resolve(strict=False)) for location in self.locations]
        if len(paths) != len(set(paths)):
            raise ValueError("media storage location paths must be unique")
        return self


def primary_media_storage(path: str) -> MediaStorageConfig:
    """Build a media pool with one primary location at *path*."""
    return MediaStorageConfig(locations=[primary_media_location(path)])


class CameraViewFrameConfig(BaseModel):
    """Display-only framing for one camera stream."""

    fit: Literal["cover", "contain"] = "cover"
    focal_x: float = Field(default=50.0, ge=0.0, le=100.0)
    focal_y: float = Field(default=50.0, ge=0.0, le=100.0)
    zoom: float = Field(default=1.0, ge=1.0, le=3.0)


class CameraLensConfig(BaseModel):
    """Display-only lens description for a camera whose picture is not flat.

    ``fisheye`` is a round image circle; ``panorama`` is a wide stitched strip
    in which angle grows evenly across and up the frame.

    The viewer flattens the picture in the browser. Recordings, snapshots and
    detection keep the image exactly as the camera sends it.
    """

    projection: Literal["standard", "fisheye", "panorama"] = "standard"
    # Angle the image circle, or the width of a panorama, covers edge to edge.
    fov_degrees: float = Field(default=180.0, ge=90.0, le=220.0)
    # Image circle centre and radius, as percentages of the frame width
    # (centre_y of the frame height). A 180-degree circle that spans the
    # frame width and is cut at the top and bottom has radius 50.
    center_x: float = Field(default=50.0, ge=0.0, le=100.0)
    center_y: float = Field(default=50.0, ge=0.0, le=100.0)
    radius: float = Field(default=50.0, ge=10.0, le=100.0)
    # Angle a panorama covers top to bottom. None derives it from the frame
    # shape, taking a degree to be as tall as it is wide.
    vertical_fov_degrees: float | None = Field(default=None, ge=20.0, le=180.0)


class CameraLiveViewConfig(BaseModel):
    """Presentation framing kept separate for Main and Sub streams."""

    main: CameraViewFrameConfig = Field(default_factory=CameraViewFrameConfig)
    live: CameraViewFrameConfig = Field(default_factory=CameraViewFrameConfig)
    lens: CameraLensConfig = Field(default_factory=CameraLensConfig)


WHISPER_DEFAULT_MODEL_BY_DEVICE: dict[str, str] = {"CPU": "base.en", "GPU": "small.en"}


class SpeechConfig(BaseModel):
    """Process-wide speech listening and transcription (off by default).

    Speech work runs only for cameras whose own ``speech.enabled`` is also
    true. Audio is never stored separately: playback uses the recording.
    """

    enabled: bool = False
    vad_model_path: str = Field(default="", max_length=4096)
    # Directory holding OpenVINO Whisper packages named ``whisper-<model>``
    # (for example ``whisper-base.en``), as written by the model installer.
    whisper_models_dir: str = Field(default="", max_length=4096)
    transcription_device: Literal["CPU", "GPU"] = "CPU"
    # ``auto`` picks base.en on CPU and small.en on GPU.
    transcription_model: Literal["auto", "tiny.en", "base.en", "small.en", "medium.en"] = "auto"
    # CPU threads for Whisper; 0 = automatic (half the cores, 1-4).
    transcription_cpu_threads: int = Field(default=0, ge=0, le=64)
    max_queue_per_camera: int = Field(default=8, ge=1, le=64)
    retention_days: int = Field(default=7, ge=1, le=365)
    mqtt_publish_transcripts: bool = False

    @field_validator("vad_model_path", "whisper_models_dir", mode="before")
    @classmethod
    def normalize_paths(cls, value: object) -> str:
        return str(value or "").strip()

    def resolved_whisper_model(self, device: str | None = None) -> str:
        if self.transcription_model != "auto":
            return self.transcription_model
        return WHISPER_DEFAULT_MODEL_BY_DEVICE.get(
            (device or self.transcription_device).upper(), "base.en"
        )

    def whisper_model_path(self, device: str | None = None) -> str:
        if not self.whisper_models_dir:
            return ""
        model = self.resolved_whisper_model(device)
        return str(Path(self.whisper_models_dir) / f"whisper-{model}")


class CameraDoorbellConfig(BaseModel):
    """ONVIF doorbell-button recognition for a camera that is a doorbell.

    Off by default: many cameras advertise doorbell topics such as Reolink's
    Visitor whether or not they have a button, so SurvNG never infers a
    doorbell from the topic alone.
    """

    enabled: bool = False
    # ONVIF topics that report the button, compared after namespace prefixes
    # are removed. Reolink doorbells use RuleEngine/MyRuleDetector/Visitor.
    topics: list[str] = Field(
        default_factory=lambda: ["RuleEngine/MyRuleDetector/Visitor"], max_length=8
    )
    # A press opens an incident check. Reolink already holds a press for about
    # 15 s; the cooldown and 5-minute cap bound a stuck or noisy button.
    cooldown_seconds: float = Field(default=30.0, ge=0.0, le=3600.0)
    max_per_5m: int = Field(default=5, ge=1, le=60)
    # Notifications for incidents a press started: "always" notifies even with
    # no eligible object, "motion" follows the motion-only rules, "never"
    # leaves notification to the objects the incident finds.
    notify: Literal["always", "motion", "never"] = "always"

    @field_validator("topics")
    @classmethod
    def validate_topics(cls, value: list[str]) -> list[str]:
        topics = list(dict.fromkeys(str(topic).strip() for topic in value if str(topic).strip()))
        if any(len(topic) > 256 for topic in topics):
            raise ValueError("doorbell topics must be at most 256 characters")
        return topics

    @model_validator(mode="after")
    def require_topic_when_enabled(self) -> "CameraDoorbellConfig":
        if self.enabled and not self.topics:
            raise ValueError("an enabled doorbell needs at least one topic")
        return self


class CameraSpeechConfig(BaseModel):
    """Per-camera speech listening; requires the global ``speech.enabled``."""

    enabled: bool = False
    transcribe: bool = False
    source: Literal["main", "live"] = "main"
    vad_threshold: float = Field(default=0.5, ge=0.1, le=0.95)
    min_speech_ms: int = Field(default=300, ge=100, le=5000)
    hangover_ms: int = Field(default=800, ge=100, le=5000)
    pre_roll_ms: int = Field(default=500, ge=0, le=3000)
    max_segment_seconds: float = Field(default=30.0, ge=5.0, le=120.0)
    conversation_idle_ms: int = Field(default=10000, ge=0, le=60000)
    # "attach": speech is shown on incidents that video creates.
    # "trigger": confirmed speech also asks for an incident check.
    incidents: Literal["attach", "trigger"] = "attach"
    trigger_min_speech_ms: int = Field(default=1500, ge=300, le=10000)
    trigger_cooldown_seconds: float = Field(default=60.0, ge=0.0, le=3600.0)
    trigger_max_per_5m: int = Field(default=5, ge=1, le=60)
    # Notifications for incidents started by speech with no eligible object:
    # "motion" behaves like motion-only incidents (the global "exclude
    # motion" setting decides), "always" or "never" override it.
    notify: Literal["motion", "always", "never"] = "motion"

    @field_validator("conversation_idle_ms")
    @classmethod
    def validate_conversation_idle_ms(cls, value: int) -> int:
        if 0 < value < 5000:
            raise ValueError("conversation_idle_ms must be 0 or at least 5000")
        return value


class CameraHomeKitConfig(BaseModel):
    enabled: bool = False
    allow_software_encoding: bool = False
    source: Literal["main", "live"] = "live"
    audio: bool = False
    object_motion: bool = False
    port: int = Field(default=0, ge=0, le=65535)
    encoder: str = "local"

    @field_validator("port")
    @classmethod
    def validate_port(cls, value: int) -> int:
        if value and value < 1024:
            raise ValueError("HomeKit port must be zero (automatic) or at least 1024")
        return value

    @field_validator("encoder")
    @classmethod
    def validate_encoder(cls, value: str) -> str:
        value = value.strip()
        if value == "local" or re.fullmatch(r"[a-f0-9]{16}", value):
            return value
        raise ValueError("HomeKit encoder must be local or an enrolled node")


class HomeKitConfig(BaseModel):
    enabled: bool = False
    bind: str = Field(default="", max_length=64)
    node_path: str = Field(default="node", min_length=1, max_length=4096)
    ingest_origin: str | None = Field(default=None, max_length=2048)

    @field_validator("ingest_origin")
    @classmethod
    def validate_ingest_origin(cls, value: str | None) -> str | None:
        if not value:
            return None
        # Check the raw input before URL parsers can discard delimiters or normalize paths.
        authority = r"https://(?:[a-z0-9.-]+|\[[0-9a-f:.]+\])(?::[0-9]+)?/?"
        if not re.fullmatch(authority, value, re.IGNORECASE | re.ASCII):
            raise ValueError("HomeKit ingest_origin must be an HTTPS origin with only a host and optional port")
        origin = HttpUrl(value)
        if origin.port == 0:
            raise ValueError("HomeKit ingest_origin port must be at least 1")
        return str(origin).removesuffix("/")

    @field_validator("bind")
    @classmethod
    def validate_bind(cls, value: str) -> str:
        import ipaddress
        value = value.strip()
        if value:
            address = ipaddress.IPv4Address(value)
            if address.is_unspecified or address.is_multicast or address.is_loopback:
                raise ValueError("HomeKit bind must be a LAN IPv4 address")
        return value


class CameraConfig(BaseModel):
    homekit: CameraHomeKitConfig = Field(default_factory=CameraHomeKitConfig)
    incident_notifications_enabled: bool = True
    id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
    name: str = Field(min_length=1, max_length=128)
    stream_url: str = Field(max_length=4096)
    live_stream_url: str | None = Field(default=None, max_length=4096)
    live_view: CameraLiveViewConfig = Field(default_factory=CameraLiveViewConfig)
    record: bool = True
    record_sub: bool = False
    # Write this camera's segments as fragmented MP4: same files and length,
    # but readable while still open and after an unclean stop.
    recording_fragmented: bool = False
    retention: CameraRetentionConfig = Field(default_factory=CameraRetentionConfig)
    require_incident_zone: bool | None = None
    object_activity_attribution: Literal["inherit", "off", "shadow", "enforce"] = "inherit"
    stationary_subject_presence: Literal["inherit", "ignore", "activity"] = "inherit"
    # Whether a still person is suppressed like other stationary subjects.
    stationary_person_suppression: Literal["inherit", "suppress", "exempt"] = "inherit"
    # Seconds of footage to wait for a clearer look when the only sign of
    # activity is a remembered parked vehicle looking different; 0 is off.
    parked_double_check_seconds: Literal["inherit", 0, 3, 5, 10, 30] = "inherit"
    motion_qualification: CameraMotionQualificationConfig = Field(default_factory=CameraMotionQualificationConfig)
    onvif: OnvifConfig = Field(default_factory=OnvifConfig)
    speech: CameraSpeechConfig = Field(default_factory=CameraSpeechConfig)
    doorbell: CameraDoorbellConfig = Field(default_factory=CameraDoorbellConfig)
    zones: list[DetectionZone] = Field(default_factory=list)

    @model_validator(mode="after")
    def derive_connection_from_url(self) -> "CameraConfig":
        try:
            parsed = urlsplit(self.stream_url.strip())
        except ValueError as exc:
            raise ValueError("stream_url must be a valid camera URL") from exc
        if parsed.scheme.lower() not in {"rtsp", "rtsps", "http", "https"}:
            raise ValueError("stream_url must use RTSP, HTTP, or HTTPS")
        if not parsed.hostname:
            raise ValueError("stream_url must include a camera host")
        self.stream_url = self.stream_url.strip()
        if self.live_stream_url is not None:
            self.live_stream_url = self.live_stream_url.strip() or None
            if self.live_stream_url:
                try:
                    live = urlsplit(self.live_stream_url)
                except ValueError as exc:
                    raise ValueError("live_stream_url must be a valid camera URL") from exc
                if live.scheme.lower() not in {"rtsp", "rtsps", "http", "https"} or not live.hostname:
                    raise ValueError("live_stream_url must include a supported scheme and camera host")
        apply_stream_url_defaults(self)
        return self

    def live_url(self) -> str:
        return self.live_stream_url or self.stream_url

    def normalized_source(self, source: str | None, default: str = "live") -> str:
        value = (source or default).lower()
        return "main" if value == "main" else "live"

    def source_url(self, source: str = "live") -> str:
        return self.stream_url if self.normalized_source(source) == "main" else self.live_url()



class CameraTransitionRoute(BaseModel):
    from_camera: str = Field(min_length=1, max_length=128)
    to_camera: str = Field(min_length=1, max_length=128)
    min_seconds: float = Field(default=0.0, ge=0.0, le=300.0)
    max_seconds: float = Field(default=30.0, ge=1.0, le=300.0)
    bidirectional: bool = False
    enabled: bool = True
    name: str = Field(default="", max_length=128)

    @model_validator(mode="after")
    def validate_route(self) -> "CameraTransitionRoute":
        self.from_camera = self.from_camera.strip()
        self.to_camera = self.to_camera.strip()
        self.name = self.name.strip()
        if self.from_camera == self.to_camera:
            raise ValueError("camera transition route must connect two different cameras")
        if self.max_seconds <= self.min_seconds:
            raise ValueError("camera transition route maximum time must exceed its minimum")
        return self


class DepthConfig(BaseModel):
    """Optional monocular depth enrichment for incident objects."""

    enabled: bool = False
    model_path: str = Field(default="", max_length=4096)
    device: str = Field(default="AUTO", min_length=1, max_length=64)
    input_size: int = Field(default=768, ge=320, le=1280)
    min_distance_m: float = Field(default=0.05, ge=0.01, le=500.0)
    max_distance_m: float = Field(default=150.0, ge=1.0, le=500.0)
    max_incident_distance_m: float | None = Field(default=None, ge=0.5, le=500.0)
    store_heatmap: bool = False
    heatmap_max_width: int = Field(default=192, ge=64, le=512)

    @model_validator(mode="after")
    def validate_distance_range(self) -> "DepthConfig":
        if self.min_distance_m > self.max_distance_m:
            raise ValueError("depth minimum distance must not exceed its maximum distance")
        return self

    @field_validator("model_path", mode="before")
    @classmethod
    def normalize_model_path(cls, value: object) -> str:
        return str(value or "").strip()

    @field_validator("device", mode="before")
    @classmethod
    def normalize_device(cls, value: object) -> str:
        return str(value or "AUTO").strip().upper() or "AUTO"

    def resolved_model_path(self) -> str:
        return str(self.model_path or "").strip()


class ObjectTrackingConfig(BaseModel):
    # Experimental: initial incident verification stays immediate; only the
    # optional detailed recorded tracking is admitted by an incident viewer.
    analysis_mode: Literal["eager", "on_demand"] = "eager"
    visit_auto_link_enabled: bool = False
    visit_match_threshold: float = Field(default=0.85, ge=0.0, le=1.0)
    visit_top_two_margin: float = Field(default=0.08, ge=0.0, le=1.0)
    visit_min_quality: float = Field(default=0.4, ge=0.0, le=1.0)
    visit_max_seconds: float = Field(default=1200.0, ge=30.0, le=7200.0)
    enabled: bool = True
    implementation: Literal["survng_sparse_identity", "survng_hybrid"] = "survng_sparse_identity"
    excluded_labels: list[str] = Field(default_factory=lambda: ["face"], max_length=128)
    sample_fps: float = Field(default=2.0, ge=0.5, le=5.0)
    adaptive_sampling_enabled: bool = True
    stable_sample_fps: float = Field(default=0.75, ge=0.5, le=1.0)
    adaptive_stable_frames: int = Field(default=3, ge=1, le=30)
    max_catchup_frames_per_tick: int = Field(default=8, ge=1, le=120)
    # How recorded tracking decodes H.264 and H.265 (HEVC) recordings; other
    # codecs always decode in software. ``gpu_decode`` decodes on the GPU
    # (VAAPI) and scales on the CPU: the frames are byte-identical to
    # software. ``gpu_decode_and_scale`` also scales on the GPU: least CPU,
    # but the pictures differ slightly and the GPU is shared with the
    # detector. Either falls back to software when the GPU cannot decode.
    recorded_decode_h264: Literal["software", "gpu_decode", "gpu_decode_and_scale"] = "software"
    recorded_decode_hevc: Literal["software", "gpu_decode", "gpu_decode_and_scale"] = "software"
    persist_interval_seconds: float = Field(default=1.0, ge=0.0, le=60.0)
    max_session_seconds: float = Field(default=15.0, ge=3.0, le=120.0)
    recorded_processing_budget_seconds: float = Field(default=60.0, ge=3.0, le=300.0)
    lost_timeout_seconds: float = Field(default=3.0, ge=0.5, le=15.0)
    min_confirmations: int = Field(default=2, ge=1, le=10)
    low_confidence_threshold: float = Field(default=0.25, ge=0.01, le=0.95)
    confirmation_confidence_threshold: float = Field(default=0.45, ge=0.01, le=0.99)
    match_iou_threshold: float = Field(default=0.20, ge=0.05, le=0.90)
    match_center_distance_ratio: float = Field(default=0.65, ge=0.1, le=2.0)
    max_active_cameras: int = Field(default=2, ge=1, le=16)
    adaptive_burst_enabled: bool = True
    burst_max_active_cameras: int = Field(default=3, ge=1, le=16)
    capacity_wait_seconds: float = Field(default=5.0, ge=0.0, le=30.0)
    deferred_reid_enabled: bool = True
    deferred_reid_delay_seconds: float = Field(default=20.0, ge=0.0, le=300.0)
    deferred_reid_min_crop_pixels: int = Field(default=4096, ge=256, le=10_000_000)
    deferred_reid_rate_per_minute: int = Field(default=6, ge=1, le=120)
    related_sequence_window_seconds: float = Field(default=30.0, ge=1.0, le=300.0)
    camera_transition_routes: list[CameraTransitionRoute] = Field(
        default_factory=list,
        max_length=256,
    )
    max_tracks_per_session: int = Field(default=100, ge=1, le=1000)
    reid_enabled: bool = False
    reid_model_path: str = Field(default="", max_length=4096)
    reid_device: str = Field(default="AUTO", min_length=1, max_length=64)
    reid_match_threshold: float = Field(default=0.70, ge=0.0, le=1.0)
    reid_max_age_seconds: float = Field(default=30.0, ge=1.0, le=300.0)
    reid_max_embeddings_per_frame: int = Field(default=8, ge=1, le=64)
    reid_refresh_interval_frames: int = Field(default=8, ge=1, le=120)
    vehicle_reid_enabled: bool = False
    vehicle_reid_model_path: str = Field(default="", max_length=4096)
    vehicle_reid_device: str = Field(default="AUTO", min_length=1, max_length=64)
    vehicle_reid_match_threshold: float = Field(default=0.80, ge=0.0, le=1.0)
    vehicle_reid_labels: list[str] = Field(
        default_factory=lambda: ["car", "truck", "bus", "motorcycle"],
        max_length=32,
    )
    tracking_profile: Literal["default", "person_retention"] = "default"
    reid_spatial_gate_ratio: float = Field(default=1.35, ge=0.2, le=4.0)
    reid_top_two_margin: float = Field(default=0.05, ge=0.0, le=0.5)
    reid_gallery_size: int = Field(default=5, ge=1, le=16)
    reid_provisional_hits: int = Field(default=2, ge=0, le=10)
    sparse_buffer_iou_small: float = Field(default=0.08, ge=0.0, le=0.5)
    sparse_buffer_iou_large: float = Field(default=0.20, ge=0.0, le=0.8)
    entity_relink_enabled: bool = False
    # Off by default: a wrong appearance join hides a second person, so an
    # incident follows a relinked tracklet only when the operator asks.
    entity_relink_joins_objects: bool = False
    ambiguity_min_person_tracks: int = Field(default=2, ge=1, le=32)
    # Once tracking finishes, regroup an incident's untracked sightings by its
    # tracks. Applied live; turned off, jobs stay queued until it is back on.
    scene_repair_enabled: bool = True
    # Camera episodes with more stored sightings are not regrouped: the plan
    # is pure Python and slows tracking writes that overlap it.
    scene_repair_max_sightings: int = Field(default=5000, ge=100, le=100000)


    @model_validator(mode="after")
    def validate_reid_model(self) -> "ObjectTrackingConfig":
        if self.reid_enabled and not self.reid_model_path.strip():
            raise ValueError("reid_model_path is required when person ReID is enabled")
        if self.vehicle_reid_enabled and not self.vehicle_reid_model_path.strip():
            raise ValueError(
                "vehicle_reid_model_path is required when vehicle ReID is enabled"
            )
        self.vehicle_reid_labels = list(dict.fromkeys(
            label
            for value in self.vehicle_reid_labels
            if (label := str(value).strip().lower())
        ))
        self.excluded_labels = list(dict.fromkeys(
            label
            for value in self.excluded_labels
            if (label := str(value).strip().lower())
        ))
        if self.vehicle_reid_enabled and not self.vehicle_reid_labels:
            raise ValueError("vehicle_reid_labels must contain at least one label")
        if self.burst_max_active_cameras < self.max_active_cameras:
            raise ValueError(
                "burst_max_active_cameras cannot be lower than max_active_cameras"
            )
        if self.sparse_buffer_iou_large < self.sparse_buffer_iou_small:
            raise ValueError(
                "sparse_buffer_iou_large cannot be lower than sparse_buffer_iou_small"
            )
        if self.tracking_profile == "person_retention":
            # Raise floors only; operators can still set higher values.
            self.lost_timeout_seconds = max(self.lost_timeout_seconds, 5.0)
            self.reid_max_age_seconds = max(self.reid_max_age_seconds, 30.0)
            self.reid_match_threshold = max(self.reid_match_threshold, 0.72)
            self.entity_relink_enabled = True
        return self

    def tracks_label(self, label: object) -> bool:
        normalized = str(label or "").strip().lower()
        return bool(normalized and normalized not in self.excluded_labels)

    @property
    def appearance_reid_enabled(self) -> bool:
        return self.reid_enabled or self.vehicle_reid_enabled

    def reid_enabled_for_label(self, label: str) -> bool:
        normalized = str(label or "").strip().lower()
        if normalized == "person":
            return self.reid_enabled
        return self.vehicle_reid_enabled and normalized in self.vehicle_reid_labels

    def reid_threshold_for_label(self, label: str) -> float:
        return (
            self.reid_match_threshold
            if str(label or "").strip().lower() == "person"
            else self.vehicle_reid_match_threshold
        )


RECORDED_EVENT_FRAME_STAGES = (
    (-1.0, -0.5, 0.0, 0.5, 1.0),
    (1.5, 2.0, 2.5, 3.0),
    (3.5, 4.0, 4.5),
    (8.0, 8.5),
    (12.0, 12.5),
)
RECORDED_ROUTE_DENSE_EVENT_FRAME_STAGES = (
    (-1.0, -0.5, 0.0, 0.5, 1.0),
    (1.5, 2.0, 2.5, 3.0),
    (3.5, 4.0, 4.5, 5.0, 5.5, 6.0),
    (6.5, 7.0, 7.5),
    (8.0, 8.5),
    (12.0, 12.5),
)


class DetectorConfig(BaseModel):
    enabled: bool = False
    backend: Literal["openvino", "coreml"] = "openvino"
    object_worker_count: int = Field(default=2, ge=1, le=4)
    max_concurrent_refinements: int = Field(default=4, ge=1, le=32)
    recorded_adaptive_sampling: bool = True
    recorded_decode_max_processes: int = Field(default=2, ge=1, le=16)
    model_path: str = ""
    model_xml: str = ""
    model_output_format: Literal["auto", "yolo", "yolo-e2e", "yolo-seg", "yolo-seg-e2e", "ssd"] = "auto"
    model_input_layout: Literal["auto", "NCHW", "NHWC"] = "auto"
    coreml_model_path: str = ""
    labels_path: str = ""
    device: str = "CPU"
    cache_enabled: bool = True
    cache_dir: str = ".cache/openvino"
    warmup_enabled: bool = True
    # Face capture: a deferred job per recorded person event that finds each
    # person's closest moments on the sub-stream and keeps the best faces
    # from the main stream around them (docs/engineering/face-capture-design.md).
    face_capture_enabled: bool = False
    face_capture_detector_model_path: str = Field(
        default="models/face_detector/yunet/face_detection_yunet_2023mar.onnx", max_length=4096,
    )
    face_capture_embedding_model_path: str = Field(
        default="models/face_model/adaface-ir50-webface4m/adaface-ir50-webface4m-norm.xml", max_length=4096,
    )
    face_capture_detection_threshold: float = Field(default=0.60, ge=0.05, le=0.99)
    face_capture_min_norm: float = Field(default=13.0, ge=0.0, le=40.0)
    face_capture_min_size: int = Field(default=48, ge=16, le=1024)
    face_capture_moments_per_track: int = Field(default=4, ge=1, le=16)
    face_capture_faces_per_track: int = Field(default=3, ge=1, le=16)
    face_capture_margin_seconds: float = Field(default=3.0, ge=0.0, le=15.0)
    face_capture_moment_radius_seconds: float = Field(default=0.5, ge=0.05, le=2.0)
    # Cosine similarity a person's faces in one event need to the mean face of
    # a group to join it (docs/engineering/face-capture-design.md, grouping).
    face_group_threshold: float = Field(default=0.40, ge=0.20, le=0.90)
    # The whole look-back window: it must reach past the recording settle time
    # (minutes), or no event is ever old enough and young enough to capture.
    face_capture_backfill_hours: float = Field(default=24.0, ge=1.0, le=720.0)
    confidence_threshold: float = Field(default=0.45, ge=0.01, le=0.99)
    event_candidate_confidence_threshold: float = Field(default=0.25, ge=0.01, le=0.95)
    scene_discovery_enabled: bool = True
    scene_discovery_interval_seconds: float = Field(default=10.0, ge=5.0, le=300.0)
    scene_discovery_heartbeat_seconds: float = Field(default=120.0, ge=10.0, le=3600.0)
    nms_threshold: float = Field(default=0.45, ge=0.01, le=0.99)
    event_confirmation_frames: int = Field(default=2, ge=1, le=5)
    event_class_confirmation_frames: dict[str, int] = Field(default_factory=dict)
    event_class_confidence_thresholds: dict[str, float] = Field(default_factory=dict)
    # Recorded refinement occupancy budgets. The bridge after the initial
    # window confirms subjects that enter or become clear a few seconds late.
    event_refinement_stages: list[list[float]] = Field(
        default_factory=lambda: [list(stage) for stage in RECORDED_EVENT_FRAME_STAGES]
    )
    # Route-confirmed motion gets denser coverage during the likely transit
    # window, while retaining the ordinary refinement plan for all other work.
    event_route_refinement_stages: list[list[float]] = Field(
        default_factory=lambda: [list(stage) for stage in RECORDED_ROUTE_DENSE_EVENT_FRAME_STAGES]
    )
    event_refinement_retry_seconds: float = Field(default=24.0, ge=0.0, le=120.0)
    event_refinement_settle_seconds: float = Field(default=0.75, ge=0.0, le=5.0)
    event_refinement_retry_interval_seconds: float = Field(
        default=1.0,
        ge=0.05,
        le=5.0,
    )
    event_representative_refinement_timeout_seconds: float = Field(
        default=6.0,
        ge=0.0,
        le=60.0,
    )
    # Background whole-episode cover search once an episode has closed. Off by
    # default: it adds detector work (at most best_cover_max_frames + a few
    # verification frames per episode) on the refinement worker.
    best_cover_pass_enabled: bool = False
    best_cover_max_frames: int = Field(default=12, ge=1, le=60)
    best_cover_sample_interval_seconds: float = Field(default=1.5, ge=0.5, le=10.0)
    object_activity_attribution: Literal["off", "shadow", "enforce"] = "enforce"
    stationary_subject_presence: Literal["ignore", "activity"] = "ignore"
    # "exempt": a person proven stationary still establishes incidents and
    # alerts; "suppress": it is suppressed like any other stationary subject.
    stationary_person_suppression: Literal["suppress", "exempt"] = "exempt"
    # A decision resting only on a remembered parked vehicle looking different
    # (snow, rain, a light switching) waits this many seconds of footage for
    # a clearer look; if the vehicle is still in its place, nothing is raised.
    # People, arrivals and vehicles driving away are never delayed. 0 is off.
    parked_double_check_seconds: Literal[0, 3, 5, 10, 30] = 5
    require_incident_zone: bool = True
    labels: list[str] = Field(default_factory=list)
    depth: DepthConfig = Field(default_factory=DepthConfig)
    tracking: ObjectTrackingConfig = Field(default_factory=ObjectTrackingConfig)

    @staticmethod
    def _normalize_refinement_stages(
        value: object,
        *,
        field_name: str,
        default: tuple[tuple[float, ...], ...],
    ) -> list[list[float]]:
        if value in (None, ""):
            return [list(stage) for stage in default]
        if not isinstance(value, (list, tuple)):
            raise ValueError(f"{field_name} must be a list of offset lists")
        if not value:
            raise ValueError(f"{field_name} cannot be empty")
        if len(value) > 8:
            raise ValueError(f"{field_name} cannot exceed 8 stages")
        normalized: list[list[float]] = []
        total_offsets = 0
        for stage_index, raw_stage in enumerate(value):
            if not isinstance(raw_stage, (list, tuple)) or not raw_stage:
                raise ValueError(
                    f"{field_name} stage {stage_index} must be a non-empty list"
                )
            if len(raw_stage) > 16:
                raise ValueError(
                    f"{field_name} stage {stage_index} cannot exceed 16 offsets"
                )
            stage: list[float] = []
            for raw_offset in raw_stage:
                try:
                    offset = float(raw_offset)
                except (TypeError, ValueError) as exc:
                    raise ValueError(
                        f"{field_name} offsets must be numbers"
                    ) from exc
                if isinstance(raw_offset, bool) or not math.isfinite(offset):
                    raise ValueError(
                        f"{field_name} offsets must be finite numbers"
                    )
                if offset < -30.0 or offset > 60.0:
                    raise ValueError(
                        f"{field_name} offsets must be between -30 and 60 seconds"
                    )
                stage.append(offset)
            total_offsets += len(stage)
            if total_offsets > 32:
                raise ValueError(f"{field_name} cannot exceed 32 offsets")
            normalized.append(stage)
        return normalized

    @field_validator("event_refinement_stages", mode="before")
    @classmethod
    def normalize_event_refinement_stages(cls, value: object) -> list[list[float]]:
        return cls._normalize_refinement_stages(
            value,
            field_name="event_refinement_stages",
            default=RECORDED_EVENT_FRAME_STAGES,
        )

    @field_validator("event_route_refinement_stages", mode="before")
    @classmethod
    def normalize_event_route_refinement_stages(cls, value: object) -> list[list[float]]:
        return cls._normalize_refinement_stages(
            value,
            field_name="event_route_refinement_stages",
            default=RECORDED_ROUTE_DENSE_EVENT_FRAME_STAGES,
        )

    @field_validator("event_class_confirmation_frames", mode="before")
    @classmethod
    def normalize_event_class_confirmations(cls, value: object) -> dict[str, int]:
        if value in (None, ""):
            return {}
        if not isinstance(value, dict):
            raise ValueError("event class confirmations must be an object")
        if len(value) > 256:
            raise ValueError("event class confirmations cannot exceed 256 labels")
        normalized: dict[str, int] = {}
        for raw_label, raw_confirmations in value.items():
            label = str(raw_label or "").strip().lower()
            if not label:
                raise ValueError("event class confirmation labels cannot be empty")
            try:
                numeric_confirmations = float(raw_confirmations)
            except (TypeError, ValueError) as exc:
                raise ValueError("event class confirmations must be whole numbers") from exc
            if (
                isinstance(raw_confirmations, bool)
                or not numeric_confirmations.is_integer()
            ):
                raise ValueError("event class confirmations must be whole numbers")
            confirmations = int(numeric_confirmations)
            if confirmations < 1 or confirmations > 5:
                raise ValueError("event class confirmations must be between 1 and 5")
            normalized[label] = confirmations
        return normalized

    @field_validator("event_class_confidence_thresholds", mode="before")
    @classmethod
    def normalize_event_class_confidence_thresholds(
        cls,
        value: object,
    ) -> dict[str, float]:
        if value in (None, ""):
            return {}
        if not isinstance(value, dict):
            raise ValueError("event class confidence thresholds must be an object")
        if len(value) > 256:
            raise ValueError("event class confidence thresholds cannot exceed 256 labels")
        normalized: dict[str, float] = {}
        for raw_label, raw_threshold in value.items():
            label = str(raw_label or "").strip().lower()
            if not label:
                raise ValueError("event class confidence threshold labels cannot be empty")
            try:
                threshold = float(raw_threshold)
            except (TypeError, ValueError) as exc:
                raise ValueError("event class confidence thresholds must be numbers") from exc
            if isinstance(raw_threshold, bool) or not math.isfinite(threshold):
                raise ValueError("event class confidence thresholds must be finite numbers")
            if threshold < 0.01 or threshold > 0.99:
                raise ValueError("event class confidence thresholds must be between 0.01 and 0.99")
            normalized[label] = threshold
        return normalized

    @model_validator(mode="after")
    def ensure_tracking_protected_incident_lane(self) -> "DetectorConfig":
        """Keep a dedicated object worker when tracking shares the accelerator.

        Tracking reuses the object detector. With one worker, an in-flight
        tracking frame can occupy the only lane long enough for a new live
        incident check to miss its admission window. A second OpenVINO worker
        is the protected incident lane already assumed by the supervisor.
        The stored default is therefore 2 whenever tracking is enabled.
        """
        if (
            self.backend == "openvino"
            and self.tracking.enabled
            and self.object_worker_count < 2
        ):
            self.object_worker_count = 2
        return self

    def face_worker_enabled(self) -> bool:
        """The isolated face worker runs only for face capture."""
        return bool(self.face_capture_enabled)

    def effective_object_worker_count(self) -> int:
        """Worker processes actually spawned for object inference."""
        if self.backend != "openvino":
            return 1
        if self.tracking.enabled:
            return max(int(self.object_worker_count), 2)
        return int(self.object_worker_count)

    def resolved_model_path(self) -> str:
        return self.model_path or self.model_xml

    def resolved_coreml_model_path(self) -> str:
        return self.coreml_model_path


class WeatherConfig(BaseModel):
    enabled: bool = False
    name: str = Field(default="Local weather", min_length=1, max_length=80)
    latitude: float | None = Field(default=None, ge=-85, le=85, allow_inf_nan=False)
    longitude: float | None = Field(default=None, ge=-180, le=180, allow_inf_nan=False)
    units: Literal["imperial", "metric"] = "imperial"
    radar_zoom: int = Field(default=6, ge=2, le=7)
    animate: bool = True

    @model_validator(mode="after")
    def require_location(self) -> "WeatherConfig":
        if self.enabled and (self.latitude is None or self.longitude is None):
            raise ValueError("Weather requires latitude and longitude when enabled")
        return self


class PropertyImageConfig(BaseModel):
    """One downloaded north-up aerial photo. Bytes live under storage, not in config."""

    latitude: float = Field(ge=-85, le=85, allow_inf_nan=False)
    longitude: float = Field(ge=-180, le=180, allow_inf_nan=False)
    address: str = Field(default="", max_length=300)
    width_m: float = Field(ge=20, le=2000, allow_inf_nan=False)
    height_m: float = Field(ge=20, le=2000, allow_inf_nan=False)
    image_path: Literal["property/aerial.jpg"] = "property/aerial.jpg"
    source: Literal["esri", "naip"]
    attribution: str = Field(default="", max_length=300)
    captured_at: str = Field(default="", max_length=40)
    resolution_m: float = Field(gt=0, le=50, allow_inf_nan=False)
    fetched_at: str = Field(min_length=1, max_length=40)


class PropertyCameraPlacement(BaseModel):
    camera_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
    make: str = Field(default="", max_length=80)
    model: str = Field(default="", max_length=80)
    hfov_deg: float = Field(ge=1, le=180, allow_inf_nan=False)
    x: float = Field(ge=0, le=1, allow_inf_nan=False)
    y: float = Field(ge=0, le=1, allow_inf_nan=False)
    heading_deg: float = Field(ge=0, le=360, allow_inf_nan=False)
    range_m: float = Field(default=20, ge=1, le=500, allow_inf_nan=False)

    @field_validator("heading_deg")
    @classmethod
    def normalize_heading(cls, value: float) -> float:
        if value >= 360:
            return 0.0
        return value


class PropertyZoneOverlay(BaseModel):
    """Visual stand-in for a configured detection zone. It does not edit that zone."""

    model_config = ConfigDict(extra="forbid")

    camera_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
    zone_name: str = Field(min_length=1, max_length=128)
    points: list[ZonePoint] = Field(default_factory=list, max_length=32)


    @field_validator("zone_name")
    @classmethod
    def strip_zone_name(cls, value: str) -> str:
        name = value.strip()
        if not name:
            raise ValueError("zone name is required")
        return name


class PropertyViewConfig(BaseModel):
    image: PropertyImageConfig | None = None
    address: str = Field(default="", max_length=300)
    latitude: float | None = Field(default=None, ge=-85, le=85, allow_inf_nan=False)
    longitude: float | None = Field(default=None, ge=-180, le=180, allow_inf_nan=False)
    width_m: float | None = Field(default=None, ge=20, le=2000, allow_inf_nan=False)
    cameras: list[PropertyCameraPlacement] = Field(default_factory=list)
    zones: list[PropertyZoneOverlay] = Field(default_factory=list)

    @model_validator(mode="after")
    def unique_placements(self) -> "PropertyViewConfig":
        camera_ids = [item.camera_id for item in self.cameras]
        if len(camera_ids) != len(set(camera_ids)):
            raise ValueError("property camera placements must be unique")
        zone_keys = [(item.camera_id, item.zone_name) for item in self.zones]
        if len(zone_keys) != len(set(zone_keys)):
            raise ValueError("property zone overlays must be unique")
        return self


class AppConfig(BaseModel):
    homekit: HomeKitConfig = Field(default_factory=HomeKitConfig)

    weather: WeatherConfig = Field(default_factory=WeatherConfig)
    property: PropertyViewConfig = Field(default_factory=PropertyViewConfig)
    base_path: str = "/survng"
    storage_dir: str = "survng/storage"
    database_dir: str = ""
    recording_index_dir: str = ""
    ffmpeg_path: str = "ffmpeg"
    capture_rtsp_transport: Literal["tcp", "udp"] = "tcp"
    capture_frame_transport: Literal["rawvideo", "bmp"] = "rawvideo"
    hardware_acceleration: str = "auto"
    event_clip_before_seconds: float = Field(default=5.0, ge=0.0, le=3600.0)
    event_clip_after_seconds: float = Field(default=5.0, ge=0.0, le=3600.0)
    incident_thumbnail_annotations: bool = False
    incident_thumbnail_object_focus: Literal["off", "auto", "button"] = "off"
    incident_thumbnail_object_focus_zoom: float = Field(default=1.0, ge=0.25, le=5.5)
    recording_segment_seconds: float = Field(default=10.0, ge=2.0, le=300.0)
    recording_cache_max_gb: float = Field(default=5.0, ge=0.5, le=100.0)
    recording_cache_max_days: int = Field(default=7, ge=1, le=90)
    recording_cache_prewarm: bool = True
    image_storage: ImageStorageConfig = Field(default_factory=ImageStorageConfig)
    media_storage: MediaStorageConfig = Field(default_factory=MediaStorageConfig)
    api_auth: ApiAuthConfig = Field(default_factory=ApiAuthConfig)
    web_auth: WebAuthConfig = Field(default_factory=WebAuthConfig)
    tls: TlsConfig = Field(default_factory=TlsConfig)
    proxy: ProxyConfig = Field(default_factory=ProxyConfig)
    retention: RecordingRetentionConfig = Field(default_factory=RecordingRetentionConfig)
    database_retention: DatabaseRetentionConfig = Field(default_factory=DatabaseRetentionConfig)
    shadow_run: ShadowRunConfig = Field(default_factory=ShadowRunConfig)
    incident_records: IncidentRecordsConfig = Field(default_factory=IncidentRecordsConfig)
    motion_qualification: MotionQualificationConfig = Field(default_factory=MotionQualificationConfig)
    audit_ai: AuditAiConfig = Field(default_factory=AuditAiConfig)
    system_review: SystemReviewConfig = Field(default_factory=SystemReviewConfig)
    semantic_search: SemanticSearchConfig = Field(default_factory=SemanticSearchConfig)
    integration_notifications: IntegrationNotificationConfig = Field(default_factory=IntegrationNotificationConfig)
    mqtt: MqttConfig = Field(default_factory=MqttConfig)
    speech: SpeechConfig = Field(default_factory=SpeechConfig)
    detector: DetectorConfig = Field(default_factory=DetectorConfig)
    cameras: list[CameraConfig] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_incident_records(self) -> "AppConfig":
        if self.incident_records.enabled and not self.shadow_run.enabled:
            raise ValueError("incident_records.enabled requires shadow_run.enabled")
        return self

    @model_validator(mode="after")
    def validate_homekit(self) -> "AppConfig":
        import hashlib
        if self.homekit.enabled and not self.homekit.bind:
            raise ValueError("Set the HomeKit LAN IPv4 address before enabling HomeKit")
        ports = [camera.homekit.port or 52000 + int.from_bytes(hashlib.sha256(camera.id.encode()).digest()[:4], "big") % 10000
                 for camera in self.cameras if camera.homekit.enabled]
        if len(ports) != len(set(ports)):
            raise ValueError("HomeKit cameras require different ports; set a custom port for a conflicting camera")
        return self


    @field_validator("base_path", mode="before")
    @classmethod
    def normalize_base_path(cls, value: object) -> str:
        path = str(value or "").strip()
        if not path or path == "/":
            return ""
        if "?" in path or "#" in path:
            raise ValueError("base_path must contain only a URL path")
        normalized = f"/{path.strip('/')}"
        if (
            not re.fullmatch(r"/[A-Za-z0-9._~-]+(?:/[A-Za-z0-9._~-]+)*", normalized)
            or any(part in {".", ".."} for part in normalized.split("/"))
        ):
            raise ValueError("base_path contains unsupported or unsafe characters")
        return normalized

    @model_validator(mode="after")
    def validate_event_clip_window(self) -> "AppConfig":
        if self.event_clip_before_seconds + self.event_clip_after_seconds <= 0:
            raise ValueError("event clip window must include time before or after the event")
        camera_ids = [camera.id for camera in self.cameras]
        if len(camera_ids) != len(set(camera_ids)):
            raise ValueError("camera ids must be unique")
        known_camera_ids = set(camera_ids)
        route_edges: set[tuple[str, str]] = set()
        for route in self.detector.tracking.camera_transition_routes:
            unknown = {route.from_camera, route.to_camera} - known_camera_ids
            if unknown:
                raise ValueError(
                    "camera transition route references unknown camera(s): "
                    + ", ".join(sorted(unknown))
                )
            edges = {(route.from_camera, route.to_camera)}
            if route.bidirectional:
                edges.add((route.to_camera, route.from_camera))
            if edges & route_edges:
                raise ValueError("camera transition routes cannot contain duplicates")
            route_edges.update(edges)
        return self




def slugify_camera_id(value: str) -> str:
    cleaned = []
    previous_dash = False
    for char in (value or "").strip().lower():
        if char.isascii() and char.isalnum():
            cleaned.append(char)
            previous_dash = False
        elif not previous_dash:
            cleaned.append("-")
            previous_dash = True
    return ("".join(cleaned).strip("-") or "camera")[:128]


def apply_stream_url_defaults(camera: CameraConfig) -> None:
    raw_url = camera.stream_url or camera.live_stream_url or ""
    try:
        parsed = urlsplit(raw_url)
    except ValueError:
        return
    scheme = parsed.scheme.lower()
    if not scheme or not parsed.hostname:
        return

    username = unquote(parsed.username or "")
    password = unquote(parsed.password or "")
    host = parsed.hostname
    if host:
        camera.onvif = OnvifConfig.model_validate({
            **camera.onvif.model_dump(mode="json"),
            "host": camera.onvif.host or host,
            "username": camera.onvif.username or username,
            "password": camera.onvif.password or password,
        })


def normalize_config(config: AppConfig, assign_ids: bool = False) -> AppConfig:
    used: set[str] = set()
    for camera in config.cameras:
        if assign_ids:
            base = slugify_camera_id(camera.name or camera.id)
            candidate = base
            index = 2
            while candidate in used:
                suffix = f"-{index}"
                candidate = f"{base[:128 - len(suffix)]}{suffix}"
                index += 1
            camera.id = candidate
            used.add(candidate)
        apply_stream_url_defaults(camera)
    return config


def _config_path(path: str | Path | None = None) -> Path:
    if path is not None:
        return Path(path)
    configured_path = os.environ.get(CONFIG_PATH_ENV, "").strip()
    return Path(configured_path or "config.json")


def config_path(path: str | Path | None = None) -> Path:
    """Return the effective configuration path for administrative tooling."""
    return _config_path(path)


def load_config(path: str | Path | None = None) -> AppConfig:
    from .config_secrets import (
        apply_secrets_to_raw_config,
        assert_secrets_materialized,
        load_secrets_file,
        secrets_path,
        assert_public_config,
    )

    config_path = _config_path(path)
    if not config_path.exists():
        if path is None and os.environ.get(CONFIG_PATH_ENV, "").strip():
            raise FileNotFoundError(
                f"configured SurvNG config does not exist: {config_path}"
            )
        config_path = Path("config.example.json")
    with config_path.open("r", encoding="utf-8") as handle:
        raw = json.load(handle)
    sidecar_path = secrets_path(config_path)
    sidecar = load_secrets_file(sidecar_path)
    if sidecar is None:
        raise FileNotFoundError(f"required secrets sidecar does not exist: {sidecar_path}")
    assert_public_config(raw)
    raw = apply_secrets_to_raw_config(raw, sidecar)
    config = normalize_config(AppConfig.model_validate(raw), assign_ids=False)
    assert_secrets_materialized(config)
    return config


def save_config(
    config: AppConfig,
    path: str | Path | None = None,
    assign_ids: bool = True,
) -> None:
    from .config_secrets import (
        PRIVATE_FILE_MODE,
        extract_secrets,
        public_config_dict,
        save_secrets_file,
        secrets_path,
    )

    config = normalize_config(config.model_copy(deep=True), assign_ids=assign_ids)
    config_path = _config_path(path)
    config_path.parent.mkdir(parents=True, exist_ok=True)
    # Write secrets first so a crash mid-save never leaves redacted config.json
    # without a matching secrets.json. Both files are forced 0600.
    save_secrets_file(extract_secrets(config), secrets_path(config_path))
    public_payload = public_config_dict(config)
    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=config_path.parent,
            prefix=f".{config_path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            temporary_path = Path(handle.name)
            try:
                os.chmod(temporary_path, PRIVATE_FILE_MODE)
            except OSError:
                pass
            json.dump(public_payload, handle, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_path, config_path)
        temporary_path = None
        try:
            os.chmod(config_path, PRIVATE_FILE_MODE)
        except OSError:
            pass
        try:
            directory_fd = os.open(config_path.parent, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        except OSError:
            pass
    finally:
        if temporary_path is not None:
            try:
                temporary_path.unlink()
            except FileNotFoundError:
                pass


def camera_by_id(config: AppConfig, camera_id: str) -> Optional[CameraConfig]:
    return next((camera for camera in config.cameras if camera.id == camera_id), None)
