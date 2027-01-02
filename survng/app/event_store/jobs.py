from __future__ import annotations

import json
import logging
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from ..database_polling import polling_connection
from ..durable_payload import durable_json_dumps
from ..main_database import (
    connect_database,
    create_index_logged,
    mark_startup_recovered,
    stamp_startup_recovery,
    startup_event_links_intact,
    startup_recovery_guard,
    startup_recovery_pending,
)
from ..motion_audits import RECORDED_MISSES, refinement_audit
from ..motion_topics import motion_trigger_kind
from ..schema_migrations import migrate_schema, preflight_owner_schema, preflight_schema
from . import motion_history

LOGGER = logging.getLogger(__name__)

DETECTION_JOB_MAXIMUM_AGE_SECONDS = 20.0
# Security inference keeps its existing freshness window. Optional cover
# recovery is owned independently by the event evidence ledger.
DETECTION_EVENT_JOB_MAXIMUM_AGE_SECONDS = 60.0
# Inference freshness no longer matters once its result is checkpointed.
# Bound unfinished bookkeeping independently, including recovery after restart.
DETECTION_COMPLETION_JOB_MAXIMUM_AGE_SECONDS = 24 * 60 * 60.0

# A release supersedes an admission-based skip, never a measured result.
# Clearing the lease also fences completion by the old owner after a crash.
_REOPEN_ROUTE_CHECK_SQL = (
    "update detection_jobs set state='queued', available_at=?, updated_at=?, "
    "lease_owner='', lease_expires_at=null, sampled_from=null, sampled_to=null, route_policy=null, "
    "payload_json=json_set(json_remove(payload_json,'$.route_skip_invalidated'),'$.refined_outcome',null) "
)

# Parse the ledger's UTC timestamps without SQLite's millisecond rounding,
# which can move a tie or the start of the final claim window.
_CREATED_EPOCH_SQL = (
    "unixepoch(substr(created_at, 1, 19)) + case when substr(created_at, 20, 1) = '.' "
    "then cast(substr(created_at, 20, 7) as real) else 0 end"
)
_PREDICTED_READY_SQL = "coalesce(json_extract(payload_json, '$.evidence_ready_epoch'), 0)"
_WATCH_RELEASE_SQL = (
    "(select max(coalesce(w.lease_expires_at,w.released_at)) from detection_jobs w "
    "where w.camera_id=detection_jobs.camera_id and w.route_watch_id=detection_jobs.route_watch_id)"
)

# A slow check or a crashed worker can occupy a watch for one full lease.
# Bound the shared delay by one event window from this check's own evidence,
# then allow its normal claim window. This cap only determines expiry.
_EXPIRY_READY_SQL = (
    f"max({_PREDICTED_READY_SQL}, case when route_watch_id is null then 0 else "
    f"min(max({_CREATED_EPOCH_SQL}, {_PREDICTED_READY_SQL}) + {DETECTION_EVENT_JOB_MAXIMUM_AGE_SECONDS}, "
    f"coalesce({_WATCH_RELEASE_SQL}, 0)) end)"
)

_STALE_EVENT_SQL = (
    "state='failed' and last_error='stale_refinement' and attempts=0 "
    "and json_extract(payload_json, '$.existing_event_id') is not null"
)

# A failed speech job remains an admission obligation until the main event
# transaction has settled its pending look. Keep that obligation through pruning.
_UNFINISHED_SPEECH_LOOK_SQL = (
    "state='failed' "
    "and coalesce(json_extract(payload_json, '$.qualification.trigger_source'),'')='speech' "
    "and json_extract(payload_json, '$.existing_event_id') is not null "
    "and coalesce(json_extract(payload_json, '$.qualification.cover_only'),0)=0 "
    "and coalesce(json_extract(payload_json, '$.speech_look_finished'),0)=0"
)

# The state transition itself creates the obligation, including on upgrade.
# Acknowledge only the observed attempt, after its main-database audit commits.
_UNFINISHED_MOTION_AUDIT_SQL = (
    "((state='failed' and audit_ack_attempt is not attempts) "
    "or (state in ('queued','running') and audit_ack_attempt=-1)) "
    "and json_valid(payload_json) "
    "and json_type(payload_json,'$.completion_context.decision_id') is 'text' "
    "and json_type(payload_json,'$.completion_context.event_at') is 'text' "
    "and json_type(payload_json,'$.completion_context.result') is 'object'"
)


# Terminal jobs past the general retention window, oldest first.
PRUNE_EXPIRED_JOBS_SQL = (
    "select id from detection_jobs "
    "where state in ('completed','failed') and updated_at < ? "
    f"and not ({_UNFINISHED_SPEECH_LOOK_SQL}) "
    f"and not ({_UNFINISHED_MOTION_AUDIT_SQL}) "
    "order by updated_at asc limit ?"
)
# Scene-discovery jobs keep a shorter history. The partial index carries the
# discovery flag, so finding them never parses other jobs' payloads. The
# WHERE must repeat the index's terms literally for SQLite to use it.
_DISCOVERY_TERMINAL_WHERE = (
    "state in ('completed','failed') "
    "and json_extract(payload_json, '$.qualification.scene_discovery') = 1"
)
# Failed jobs keep their full payload (about 16 KB); reading every camera's
# failed rows to parse it cost 2-22 ms per camera every few seconds. This
# index holds only the obligations still open, usually none.
_UNFINISHED_SPEECH_LOOK_INDEX_SQL = (
    "create index if not exists idx_detection_jobs_unfinished_speech_look "
    f"on detection_jobs(camera_id, updated_at) where {_UNFINISHED_SPEECH_LOOK_SQL}"
)
_DISCOVERY_TERMINAL_INDEX_SQL = (
    "create index if not exists idx_detection_jobs_discovery_terminal "
    f"on detection_jobs(updated_at) where {_DISCOVERY_TERMINAL_WHERE}"
)
# INDEXED BY: without statistics the planner prefers the (state, updated_at)
# range, which is the full scan this avoids; SQLite errors instead of falling
# back if the index ever stops matching.
PRUNE_EXPIRED_DISCOVERY_JOBS_SQL = (
    "select id from detection_jobs INDEXED BY idx_detection_jobs_discovery_terminal "
    f"where {_DISCOVERY_TERMINAL_WHERE} "
    f"and updated_at < ? and not ({_UNFINISHED_SPEECH_LOOK_SQL}) "
    f"and not ({_UNFINISHED_MOTION_AUDIT_SQL}) "
    "order by updated_at asc limit ?"
)

# Rows per orphan-repair transaction (a rowid window, not a row count). A
# 20,000-row window held the write lock for 1.3 s on a production database.
ORPHAN_REPAIR_BATCH_ROWS = 5_000
# Tables of the removed face pipeline, children before parents.
_RETIRED_FACE_TABLES = (
    "face_rejections",
    "face_unknown_members",
    "face_observations",
    "face_people",
    "event_face_requirements",
    "person_visit_decisions",
)
_RETIRED_FACE_METADATA_KEYS = (
    "face_people_directory_revision_v1",
    "face_unknown_clusters_revision_v1",
    "face_requirements_migrated",
    "face_storage_root",
)
_ORPHAN_REPAIRS = (
    ("motion_audits_event_nulled",
     "update motion_audits set event_id = null where rowid between ? and ? "
     "and event_id is not null "
     "and not exists (select 1 from events where events.id = motion_audits.event_id)"),
    ("motion_audits_related_nulled",
     "update motion_audits set related_event_id = null where rowid between ? and ? "
     "and related_event_id is not null "
     "and not exists (select 1 from events where events.id = motion_audits.related_event_id)"),
)

def _detection_job_occurrence(payload: dict[str, Any]) -> dict[str, Any]:
    qualification = payload.get("qualification")
    qualification = qualification if isinstance(qualification, dict) else {}
    return {
        "topic": str(payload.get("topic") or ""),
        "event_at": str(payload.get("event_at") or ""),
        "existing_event_id": payload.get("existing_event_id"),
        "detection_intent_id": str(
            qualification.get("detection_intent_id") or ""
        ),
        "require_eligible_object": bool(payload.get("require_eligible_object")),
        "require_motion_correlation": bool(
            payload.get("require_motion_correlation")
        ),
    }


def detection_job_occurrence_equivalent(
    existing_payload: dict[str, Any],
    payload: dict[str, Any],
) -> bool:
    """Whether two refinement payloads represent one durable occurrence.

    Route-watch delivery is keyed by its stable ``route:...`` intent.  The
    same watch can qualify more than once while runtime cleanup catches up.
    A decision batch takes its topic and time from its earliest trigger
    (for example an active follow-up that coalesced with the route trigger),
    while route provenance supplies the durable identity.  A later
    qualification of the same watch therefore can carry a different
    adaptive (EMA) topic and capture time without being a new physical
    occurrence.  Camera, manual, speech and doorbell topics, and the
    admission requirements, must still agree.
    """
    existing = _detection_job_occurrence(existing_payload)
    candidate = _detection_job_occurrence(payload)
    if existing == candidate:
        return True
    existing_intent = str(existing["detection_intent_id"])
    candidate_intent = str(candidate["detection_intent_id"])
    if (
        not existing_intent.startswith("route:")
        or existing_intent != candidate_intent
    ):
        return False
    if existing["topic"] != candidate["topic"] and not (
        motion_trigger_kind(existing["topic"]).is_ema
        and motion_trigger_kind(candidate["topic"]).is_ema
    ):
        return False
    presentation = {"event_at", "topic"}
    return {
        key: value for key, value in existing.items() if key not in presentation
    } == {
        key: value for key, value in candidate.items() if key not in presentation
    }


def _needs_first_alert_validation(payload: dict[str, Any]) -> bool:
    """Only a live hit still awaiting a verdict on its own event may advance."""
    event_id = payload.get("existing_event_id")
    context = payload.get("completion_context")
    qualification = payload.get("qualification")
    return (
        event_id is not None
        and isinstance(context, dict) and context.get("live_event_id") == event_id
        and isinstance(qualification, dict)
        and qualification.get("alert_eligible") is False
        and qualification.get("object_requirement_evidence_present") is True
        and not qualification.get("cover_only")
        and not qualification.get("scene_discovery")
        and not isinstance(payload.get("refined_outcome"), dict)
    )


def queued_detection_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Record enqueue intent separately from the worker's mutable evidence."""
    if payload.get("existing_event_id") is None:
        return payload
    return {**payload, "first_alert_validation": _needs_first_alert_validation(payload)}


def _legacy_first_alert_validation(raw: str) -> bool:
    return _needs_first_alert_validation(json.loads(raw))


def route_check_key(occurrence: str) -> str:
    """The same key links a live delivery and its recorded follow-up."""
    return f"check:{occurrence}"


def route_watch_of_check(payload: dict[str, Any]) -> str | None:
    """An admitted event owns its own refinement, even if it came from a watch."""
    qualification = payload.get("qualification")
    if payload.get("existing_event_id") is not None or not isinstance(qualification, dict):
        return None
    intent = str(qualification.get("detection_intent_id") or "")
    return intent if intent.startswith("route:") else None


def route_policy(payload: dict[str, Any]) -> str | None:
    """Version the proof of emptiness separately from the watch identity."""
    topic = str(payload.get("topic") or "")
    qualification = payload.get("qualification") or {}
    if any(qualification.get(key) for key in (
        "scene_evidence_present", "raw_observations_present", "borderline_candidate", "suppression_verification_candidate",
        "evidence_sampling", "scene_confirmation", "scene_discovery",
    )):
        return None
    return durable_json_dumps([
        "verified_empty_v3",
        None if motion_trigger_kind(topic).is_ema else topic,
        bool(payload.get("require_eligible_object")), bool(payload.get("require_motion_correlation")),
        qualification.get("mode"), qualification.get("sensitivity"), qualification.get("establishment_zone_policy"),
    ], sort_keys=True)


def _motion_trigger_occurrence(payload: dict[str, Any]) -> dict[str, Any]:
    return {
        "topic": str(payload.get("topic") or ""),
        "event_at": str(payload.get("event_at") or ""),
        "episode_id": str(payload.get("episode_id") or ""),
        "detection_intent_id": str(payload.get("detection_intent_id") or ""),
        "lifecycle_generation": int(payload.get("lifecycle_generation") or 0),
    }


def _route_motion_trigger_identity(
    job_id: str,
    payload: dict[str, Any],
) -> str | None:
    """Return the stable route key when this trigger is route-derived.

    Route delivery jobs are keyed by target/source/source-event identity, for
    example ``route:<target>:<source>:<event_id>``. Future prefixes such as
    ``route:v2:...`` remain compatible because comparison uses the full
    identity string carried by the job/intent/episode fields.
    """
    for candidate in (
        str(payload.get("detection_intent_id") or "").strip(),
        str(payload.get("episode_id") or "").strip(),
        str(job_id or "").strip(),
    ):
        if candidate.startswith("route:"):
            return candidate
    return None


def _route_motion_trigger_equivalent(
    job_id: str,
    existing_payload: dict[str, Any],
    payload: dict[str, Any],
) -> bool:
    """Whether two payloads are the same route occurrence despite capture drift.

    Repeated Gate EMA replay for one Lower-Garage source event can rebuild the
    same ``route:...`` job with a different captured ``event_at`` or worker
    ``lifecycle_generation``. Those fields are not part of the durable route
    identity, so treat them as an idempotent no-op while still rejecting
    different cameras, topics, or route identities.
    """
    route_identity = _route_motion_trigger_identity(job_id, payload)
    existing_identity = _route_motion_trigger_identity(job_id, existing_payload)
    if (
        route_identity is None
        or existing_identity is None
        or route_identity != existing_identity
    ):
        return False
    return (
        str(existing_payload.get("topic") or "") == str(payload.get("topic") or "")
        and str(existing_payload.get("episode_id") or "")
        == str(payload.get("episode_id") or "")
        and str(existing_payload.get("detection_intent_id") or "")
        == str(payload.get("detection_intent_id") or "")
    )


class EventStoreJobsMixin:
    """Durable detection-job and motion-trigger ledger on detection-jobs.sqlite3."""

    def _connect_jobs(self) -> sqlite3.Connection:
        conn = connect_database(self.jobs_db_path, "jobs")
        # Register once per connection. Replacing the function during a
        # claim invalidates SQLite's prepared statements on a reused writer.
        conn.create_function("legacy_first_alert_validation", 1, _legacy_first_alert_validation,
                             deterministic=True)
        return conn

    def _init_jobs_db(self) -> None:
        """Initialize the small local security-work ledger independently."""
        # Scheduling hints only, under _jobs_lock. The durable queue owns leases.
        self._last_probe_turn: dict[str, tuple[bool, str | None]] = {}
        self._last_route_claim: dict[str, str] = {}
        self._last_live_turn: dict[str, float] = {}
        with self._connect_jobs() as conn:
            preflight_schema(conn, "jobs")
            conn.execute("pragma journal_mode = wal")
            conn.execute("pragma synchronous = full")
            conn.execute(
                """
                create table if not exists detection_jobs (
                    id text primary key,
                    camera_id text not null,
                    dedupe_key text not null,
                    payload_json text not null,
                    state text not null,
                    attempts integer not null default 0,
                    available_at real not null,
                    lease_expires_at real,
                    lease_owner text not null default '',
                    event_id integer,
                    last_error text not null default '',
                    created_at text not null,
                    updated_at text not null,
                    unique(camera_id, dedupe_key)
                )
                """
            )
            conn.execute(
                "create index if not exists idx_detection_jobs_claim "
                "on detection_jobs(camera_id, state, available_at, created_at)"
            )
            conn.execute(
                "create index if not exists idx_detection_jobs_terminal "
                "on detection_jobs(state, updated_at)"
            )
            create_index_logged(
                conn, "idx_detection_jobs_discovery_terminal", _DISCOVERY_TERMINAL_INDEX_SQL,
            )
            create_index_logged(
                conn, "idx_detection_jobs_unfinished_speech_look", _UNFINISHED_SPEECH_LOOK_INDEX_SQL,
            )
            conn.execute(
                """
                create table if not exists motion_trigger_jobs (
                    id text primary key,
                    camera_id text not null,
                    payload_json text not null,
                    state text not null,
                    attempts integer not null default 0,
                    available_at real not null default 0,
                    lease_expires_at real,
                    lease_owner text not null default '',
                    last_error text not null default '',
                    created_at text not null,
                    updated_at text not null
                )
                """
            )
            conn.execute(
                "create index if not exists idx_motion_trigger_jobs_claim "
                "on motion_trigger_jobs(camera_id, state, available_at, created_at)"
            )
            conn.execute(
                """
                create table if not exists route_watch_consumptions (
                    target_camera_id text not null,
                    source_event_id integer not null,
                    consumed_at text not null,
                    primary key(target_camera_id, source_event_id)
                )
                """
            )
            migrate_schema(conn, "jobs")
            self._records_motion_audits = conn.execute("pragma user_version").fetchone()[0] >= 3
            if self._records_motion_audits:
                create_index_logged(
                    conn, "idx_detection_jobs_stale_event",
                    "create index if not exists idx_detection_jobs_stale_event "
                    f"on detection_jobs(camera_id, released_at) where {_STALE_EVENT_SQL}",
                )
                create_index_logged(
                    conn, "idx_detection_jobs_unfinished_audit",
                    "create index if not exists idx_detection_jobs_unfinished_audit "
                    f"on detection_jobs(updated_at,id) where {_UNFINISHED_MOTION_AUDIT_SQL}",
                )


    def _init_db(self) -> None:
        with self._lock, self._connect() as conn:
            preflight_owner_schema(conn, "main")
            conn.execute("pragma journal_mode = wal")
            conn.execute("pragma synchronous = normal")
            conn.execute(
                """
                create table if not exists events (
                    id integer primary key autoincrement,
                    camera_id text not null,
                    kind text not null,
                    topic text,
                    message text,
                    snapshot_path text,
                    snapshot_size_bytes integer not null default 0,
                    recording_path text,
                    objects_json text not null default '[]',
                    created_at text not null
                )
                """
            )
            event_columns = {
                str(row["name"])
                for row in conn.execute("pragma table_info(events)").fetchall()
            }
            if "detection_intent_id" not in event_columns:
                conn.execute("alter table events add column detection_intent_id text")
            conn.execute(
                "create unique index if not exists idx_events_detection_intent "
                "on events(detection_intent_id) where detection_intent_id is not null"
            )
            conn.execute(
                """
                create table if not exists route_incident_admissions (
                    origin_camera_id text not null,
                    origin_event_id integer not null,
                    target_camera_id text not null,
                    event_id integer not null unique,
                    admitted_at text not null,
                    primary key(origin_camera_id, origin_event_id, target_camera_id),
                    foreign key(event_id) references events(id) on delete cascade
                )
                """
            )
            # event_id is unique, which already indexes it.
            conn.execute("drop index if exists idx_route_incident_admissions_event")
            conn.execute(
                "create index if not exists idx_events_created_at on events(created_at desc)"
            )
            conn.execute(
                "create index if not exists idx_events_camera_created_at on events(camera_id, created_at desc)"
            )
            # Snapshot retention ranks every snapshot-bearing event by path; with
            # camera and size in the index it never reads the event rows (and
            # their objects_json): 10-25 s became index-page reads.
            create_index_logged(
                conn,
                "idx_events_snapshot_retention_covering",
                "create index if not exists idx_events_snapshot_retention_covering "
                "on events(snapshot_path, created_at desc, id desc, camera_id, snapshot_size_bytes) "
                "where snapshot_path != ''",
            )
            conn.execute("drop index if exists idx_events_snapshot_retention")
            # Created by v1.2.0 and no longer used; it only taxed event inserts.
            conn.execute("drop index if exists idx_event_camera_epoch")
            conn.execute(
                "create index if not exists idx_events_snapshot_size_pending "
                "on events(id, snapshot_path) where snapshot_path != '' and snapshot_size_bytes <= 0"
            )
            conn.execute(
                "create index if not exists idx_events_recording_retention "
                "on events(recording_path) where recording_path != ''"
            )
            conn.execute(
                "create table if not exists survng_metadata (key text primary key, value text not null)"
            )
            # The previous face pipeline's tables and bookkeeping; nothing reads
            # them now. Children go first: with foreign keys on, DROP TABLE
            # deletes the rows first, and a parent cannot go while children
            # still reference it. Indexes and triggers go with their table.
            for table in _RETIRED_FACE_TABLES:
                conn.execute(f"drop table if exists {table}")
            conn.execute(
                "delete from survng_metadata where key in ("
                + ",".join("?" for _key in _RETIRED_FACE_METADATA_KEYS) + ")",
                _RETIRED_FACE_METADATA_KEYS,
            )
            conn.execute(
                "create table if not exists snapshot_size_migration ("
                "snapshot_path text primary key, checked_at text not null)"
            )
            conn.execute(
                "create table if not exists media_deletion_claims ("
                "path text primary key, role text not null, claimed_at text not null)"
            )
            conn.execute(
                """
                create table if not exists motion_audits (
                    id integer primary key autoincrement,
                    event_id integer,
                    related_event_id integer,
                    decision_id text,
                    camera_id text not null,
                    snapshot_path text not null default '',
                    created_at text not null,
                    mode text not null,
                    sensitivity text not null,
                    score real not null,
                    threshold real not null,
                    reason text not null,
                    object_detected integer,
                    trigger_count integer not null default 1,
                    features_json text not null default '{}',
                    category text not null default 'qualification',
                    foreign key(event_id) references events(id) on delete set null,
                    foreign key(related_event_id) references events(id) on delete set null
                )
                """
            )
            conn.execute(
                "create index if not exists idx_motion_audits_created_at on motion_audits(created_at desc, id desc)"
            )
            conn.execute(
                "create index if not exists idx_motion_audits_camera_created_at on motion_audits(camera_id, created_at desc)"
            )
            conn.execute(
                "create index if not exists idx_motion_audits_category_created_at on motion_audits(category, created_at desc, id desc)"
            )
            conn.execute(
                "create index if not exists idx_motion_audits_related_event on motion_audits(related_event_id, created_at) where related_event_id is not null"
            )
            conn.execute(
                "create index if not exists idx_motion_audits_snapshot on motion_audits(snapshot_path)"
            )

            conn.execute(
                "create unique index if not exists idx_motion_audits_event on motion_audits(event_id) where event_id is not null"
            )
            conn.execute(
                "create unique index if not exists idx_motion_audits_decision on motion_audits(decision_id) where decision_id is not null and decision_id != ''"
            )
            conn.execute(
                """
                create table if not exists motion_audit_pipeline_configs (
                    fingerprint text primary key,
                    configuration_json text not null,
                    created_at text not null
                )
                """
            )
            conn.execute(
                """
                create table if not exists motion_ai_reviews (
                    id integer primary key autoincrement,
                    camera_id text not null,
                    status text not null,
                    audits_considered integer not null default 0,
                    images_available integer not null default 0,
                    analyzed integer not null default 0,
                    failed integer not null default 0,
                    result_json text not null default '{}',
                    error text not null default '',
                    created_at text not null,
                    updated_at text not null
                )
                """
            )
            conn.execute(
                "create index if not exists idx_motion_ai_reviews_camera_created on motion_ai_reviews(camera_id, created_at desc, id desc)"
            )
            conn.execute(
                """
                create table if not exists camera_intelligence_evaluations (
                    id integer primary key autoincrement,
                    camera_id text not null,
                    baseline_review_id integer not null unique,
                    followup_review_id integer,
                    status text not null default 'collecting',
                    evaluation_hours real not null default 24,
                    applied_changes_json text not null default '[]',
                    baseline_result_json text not null default '{}',
                    followup_result_json text not null default '{}',
                    comparison_json text not null default '{}',
                    error text not null default '',
                    applied_at text not null,
                    updated_at text not null,
                    completed_at text
                )
                """
            )
            conn.execute(
                "create index if not exists idx_camera_intelligence_evaluations_camera_applied on camera_intelligence_evaluations(camera_id, applied_at desc, id desc)"
            )
            conn.execute(
                """
                create table if not exists calibration_runs (
                    id integer primary key autoincrement,
                    status text not null default 'queued',
                    mode text not null,
                    camera_ids_json text not null default '[]',
                    configuration_fingerprint text not null,
                    result_json text not null default '{}',
                    error text not null default '',
                    created_at text not null,
                    updated_at text not null,
                    completed_at text
                )
                """
            )
            conn.execute(
                "create index if not exists idx_calibration_runs_created on calibration_runs(created_at desc, id desc)"
            )
            conn.execute(
                """
                create table if not exists calibration_change_sets (
                    id integer primary key autoincrement,
                    run_id integer,
                    parent_change_set_id integer,
                    action text not null default 'apply',
                    status text not null default 'applied',
                    evaluation_hours real not null default 24,
                    configuration_fingerprint_before text not null,
                    configuration_fingerprint_after text not null,
                    changes_json text not null default '[]',
                    apply_result_json text not null default '{}',
                    evaluation_json text not null default '{}',
                    created_at text not null,
                    updated_at text not null,
                    foreign key(run_id) references calibration_runs(id),
                    foreign key(parent_change_set_id) references calibration_change_sets(id)
                )
                """
            )
            conn.execute(
                "create index if not exists idx_calibration_change_sets_created on calibration_change_sets(created_at desc, id desc)"
            )
            # Work left mid-flight is marked interrupted on every construction,
            # including a settings reload: a reload is refused while any AI
            # operation is registered, so a row still in a running state then
            # has no live worker.
            conn.execute(
                "update calibration_runs set status = 'interrupted', error = 'SurvNG restarted before calibration completed', updated_at = ? where status in ('queued', 'running', 'cancelling')",
                (datetime.now(timezone.utc).isoformat(),),
            )
            conn.execute(
                "update calibration_change_sets set status = 'evaluation_failed', evaluation_json = ?, updated_at = ? where status = 'reviewing'",
                (
                    json.dumps({
                        "outcome": "failed",
                        "error": "SurvNG restarted during calibration follow-up; run the evaluation again",
                    }, separators=(",", ":")),
                    datetime.now(timezone.utc).isoformat(),
                ),
            )
            conn.execute(
                "update motion_ai_reviews set status = 'interrupted', error = 'SurvNG restarted before this review completed' where status in ('queued', 'running')"
            )
            conn.execute(
                """
                update camera_intelligence_evaluations
                set status = 'collecting', followup_review_id = null,
                    error = 'SurvNG restarted during the follow-up; run it again',
                    updated_at = ?
                where status = 'reviewing'
                """,
                (datetime.now(timezone.utc).isoformat(),),
            )
            motion_history.install(conn)
            # The audit backfill and the orphan repair run once per process.
            # A reload builds this store while the previous one still runs,
            # and repeating them there held the write lock for seconds.
            recover = startup_recovery_pending(conn, "event_store", self.db_path)
            if recover:
                check_file = startup_recovery_guard("event_store", self.db_path)
                try:
                    backfill_after_id = int(
                        self._metadata_value(conn, "motion_audit_backfill_event_id") or 0
                    )
                except ValueError:
                    backfill_after_id = 0
                latest_event_id = int(
                    conn.execute("select coalesce(max(id), 0) from events").fetchone()[0]
                )
                if latest_event_id > backfill_after_id:
                    self._backfill_motion_audits(conn, after_event_id=backfill_after_id)
                    self._set_metadata_value(
                        conn,
                        "motion_audit_backfill_event_id",
                        str(latest_event_id),
                    )
        if not recover:
            return
        check_file()
        repaired = self._repair_orphan_event_references_in_batches()
        if any(repaired.values()):
            LOGGER.info(
                "Repaired orphan event references: %s",
                ", ".join(f"{key}={value}" for key, value in repaired.items() if value),
            )
        with self._lock, self._connect() as conn:
            check_file()
            stamp_startup_recovery(conn, "event_store")
        mark_startup_recovered("event_store", self.db_path)

    def _repair_orphan_event_references_in_batches(self) -> dict[str, int]:
        """Clear soft-linked child rows whose parent events no longer exist.

        Deployed databases grew without hard FKs on the audit table. New
        CREATE TABLE statements declare FKs for fresh installs; this repair
        covers legacy rows left by event deletes (for example route-admission
        rollback). Motion-audit links are nulled so training negatives
        survive. Each rowid window is its own short transaction, so the
        whole-table scan never holds the write lock for long.
        """
        counts = {key: 0 for key, _sql in _ORPHAN_REPAIRS}
        with self._connect() as conn:
            if not conn.execute(
                "select 1 from sqlite_master where type='table' and name='motion_audits'"
            ).fetchone():
                return counts
            if not conn.execute(
                "select 1 from motion_audits where event_id is not null union all "
                "select 1 from motion_audits where related_event_id is not null limit 1"
            ).fetchone():
                return counts
        if startup_event_links_intact(self._connect, self.db_path):
            return counts
        with self._connect() as conn:
            # A healthy restart needs only the two partial audit indexes and
            # a narrow events index (the integer primary key is its rowid).
            # EXCEPT avoids a seek into each wide parent row. This read can
            # skip repair, but never authorizes an update without a recheck.
            if not conn.execute(
                "select event_id from motion_audits where event_id is not null "
                "union select related_event_id from motion_audits where related_event_id is not null "
                "except select id from events limit 1"
            ).fetchone():
                return counts
            # Separate endpoint seeks avoid a full min/max aggregate scan.
            low, high = conn.execute(
                "select (select rowid from motion_audits order by rowid limit 1), "
                "(select rowid from motion_audits order by rowid desc limit 1)"
            ).fetchone()
        for key, sql in _ORPHAN_REPAIRS:
            start = low
            while start is not None and start <= high:
                stop = min(high, start + ORPHAN_REPAIR_BATCH_ROWS - 1)
                with self._lock, self._connect() as conn:
                    counts[key] += max(0, int(conn.execute(sql, (start, stop)).rowcount))
                    # Sparse legacy ids can span billions of empty windows.
                    following = conn.execute(
                        "select rowid from motion_audits where rowid>? order by rowid limit 1", (stop,)
                    ).fetchone()
                    start = following[0] if following is not None else None
        return counts

    def enqueue_detection_job(
        self,
        *,
        job_id: str,
        camera_id: str,
        dedupe_key: str,
        payload: dict[str, Any],
        available_at: float | None = None,
    ) -> str:
        """Each occurrence remains durable until a measured result answers it."""
        now = time.time()
        now_iso = datetime.fromtimestamp(now, timezone.utc).isoformat()
        available_at = now if available_at is None else max(now, float(available_at))
        payload_json = durable_json_dumps(queued_detection_payload(payload), sort_keys=True)
        watch = route_watch_of_check(payload)
        policy = route_policy(payload) if watch else None
        requested_window = payload["qualification"].get("route_requested_window") if watch else None
        with self._jobs_lock, self._connect_jobs() as conn:
            cursor = conn.execute(
                "insert or ignore into detection_jobs "
                "(id, camera_id, dedupe_key, payload_json, state, available_at, created_at, updated_at, "
                "route_watch_id, route_policy, requested_from, requested_to) "
                "values (?, ?, ?, ?, 'queued', ?, ?, ?, ?, ?, ?, ?)",
                (
                    job_id,
                    camera_id,
                    dedupe_key,
                    payload_json,
                    available_at,
                    now_iso,
                    now_iso,
                    watch, policy, *(requested_window or (None, None)),
                ),
            )
            if cursor.rowcount:
                return "queued"
            existing = conn.execute(
                "select id, camera_id, dedupe_key, payload_json "
                "from detection_jobs where id = ? "
                "or (camera_id = ? and dedupe_key = ?)",
                (job_id, camera_id, dedupe_key),
            ).fetchone()
            if existing is None:
                raise RuntimeError("detection job insert collision was not recoverable")
            if (
                str(existing["id"]) != job_id
                or str(existing["camera_id"]) != camera_id
                or str(existing["dedupe_key"]) != dedupe_key
            ):
                raise RuntimeError(
                    "detection job identity collision with different occurrence"
                )
            try:
                existing_payload = json.loads(str(existing["payload_json"]))
            except (TypeError, ValueError):
                existing_payload = {}
            if not detection_job_occurrence_equivalent(existing_payload, payload):
                raise RuntimeError(
                    "detection job identity collision with different occurrence"
                )
            return "coalesced"

    def has_due_detection_job(self, camera_id: str) -> bool:
        """Read-only priority check for optional work yielding to durable retries."""
        now = time.time()
        with self._connect_jobs() as conn:
            return conn.execute(
                "select 1 from detection_jobs where camera_id=? and "
                "((state='queued' and available_at<=?) or "
                "(state='running' and lease_expires_at<=?)) limit 1",
                (camera_id, now, now),
            ).fetchone() is not None

    def next_camera_work_delay_seconds(
        self, camera_id: str, *, scene_probe_seconds: float | None = None,
    ) -> float | None:
        """Read the next durable camera deadline without reserving a writer.

        This is only a sleeping hint. Claim transactions remain authoritative,
        and callers perform a bounded recovery scan even when no row is found.
        """
        now = time.time()
        with polling_connection(self.jobs_db_path) as conn:
            detection = conn.execute(
                "select min(case when state='queued' then available_at "
                "else coalesce(lease_expires_at,?) end) from detection_jobs "
                "where camera_id=? and state in ('queued','running')",
                (now, camera_id),
            ).fetchone()[0]
        with polling_connection(self.db_path) as conn:
            # CROSS JOIN keeps event_cover_requirements first, so SQLite starts
            # from its few pending rows (idx_cover_requirements_due) instead of
            # walking every event the camera ever recorded (about 100 ms).
            # Only a fresh candidate can use early verification. Anchor its
            # next probe to the later of now and the last required frame so
            # missing footage never leaves a permanently overdue sleep hint.
            main = conn.execute(
                """select min(due_at) from (
                    select max(min(available_at_epoch, deadline_epoch,
                               case when :probe is not null and state='pending'
                                         and generation=1 and attempts=0
                                    then max(end_epoch,:now) + :probe
                                    else available_at_epoch end),
                               coalesce(lease_expires_at_epoch,0)) as due_at
                    from scene_candidate_jobs
                    where camera_id=:camera and state in ('pending','running')
                    union all
                    select max(case when attempts>=3 then 0
                                    else min(r.available_at_epoch,r.deadline_epoch) end,
                               coalesce(r.lease_expires_at_epoch,0)) as due_at
                    from event_cover_requirements r cross join events e on e.id=r.event_id
                    where e.camera_id=:camera and r.state='pending'
                )""",
                {"camera": camera_id, "now": now, "probe": scene_probe_seconds},
            ).fetchone()[0]
        due = [float(value) for value in (detection, main) if value is not None]
        return max(0.0, min(due) - now) if due else None

    def claim_detection_job(
        self,
        camera_id: str,
        *,
        lease_seconds: float = 60.0,
        lease_owner: str = "",
        maximum_age_seconds: float = DETECTION_JOB_MAXIMUM_AGE_SECONDS,
        event_maximum_age_seconds: float | None = None,
    ) -> dict[str, Any] | None:
        """Claim one due job, reclaiming an expired worker lease atomically."""
        now = time.time()
        # Idle refiners poll frequently.  Do not acquire SQLite's exclusive
        # writer reservation until a due job is actually present.
        with polling_connection(self.jobs_db_path) as conn:
            due = conn.execute(
                "select 1 from detection_jobs where camera_id = ? and "
                "((state = 'queued' and available_at <= ?) or "
                "(state = 'running' and (lease_expires_at <= ? or lease_owner = ?))) "
                "limit 1",
                (camera_id, now, now, lease_owner),
            ).fetchone()
            if due is None:
                return None

        with self._jobs_lock, self._connect_jobs() as conn:
            conn.execute("begin immediate")
            # A wait for the writer can cross a freshness or lease boundary.
            now = time.time()
            now_iso = datetime.fromtimestamp(now, timezone.utc).isoformat()
            # Admission must expire stale work in this transaction.  The
            # periodic maintenance pass is intentionally rate-limited, so it
            # cannot protect a fresh job arriving between maintenance ticks.
            expired = self._expire_stale_detection_jobs_locked(
                conn,
                camera_id,
                maximum_age_seconds=maximum_age_seconds,
                event_maximum_age_seconds=event_maximum_age_seconds,
                now=now,
                now_iso=now_iso,
            )
            # Reclaim expired/owned running leases before LIFO queued work.
            # Otherwise continuous fresh enqueue can starve zombie running rows
            # forever (expire_stale only fails queued jobs).
            row = conn.execute(
                "select * from detection_jobs where camera_id = ? and "
                "state = 'running' and (lease_expires_at <= ? or lease_owner = ?) "
                "order by created_at asc, id asc limit 1",
                (camera_id, now, lease_owner),
            ).fetchone()
            if row is None:
                row = self._next_queued_detection_job(
                    conn, camera_id, now, maximum_age_seconds, event_maximum_age_seconds,
                )
                if row is not None:
                    row = self._first_due_check_of_route_watch(conn, row, now)
            result = None
            if row is not None:
                conn.execute(
                    "update detection_jobs set state = 'running', attempts = attempts + 1, "
                    "lease_expires_at = ?, lease_owner = ?, updated_at = ? where id = ?",
                    (
                        now + max(1.0, lease_seconds),
                        lease_owner,
                        now_iso,
                        str(row["id"]),
                    ),
                )
                result = dict(row)
                result["attempts"] = int(row["attempts"]) + 1
                result["payload"] = json.loads(str(row["payload_json"]))
                if result.pop("borrowed_turn", False):
                    # Carry the turn through checkpointing and restart. Only
                    # checks already due when we took the worker may use it.
                    result["payload"]["completion_context"]["route_yielded_at_epoch"] = now
                    result["payload_json"] = durable_json_dumps(result["payload"], sort_keys=True)
                    conn.execute(
                        "update detection_jobs set payload_json=? where id=?",
                        (result["payload_json"], result["id"]),
                    )
                watch = row["route_watch_id"]
                if watch is not None:
                    # The camera owns the frames. Different watches can use the
                    # same pixels, but only this watch can supply a prior verdict.
                    result["route_siblings_pending"] = conn.execute(
                        "select 1 from detection_jobs indexed by idx_detection_jobs_claim "
                        "where camera_id=? and route_watch_id is not null "
                        "and state='queued' limit 1", (camera_id,),
                    ).fetchone() is not None
                if (
                    row["requested_from"] is not None and not result["payload"].get("refined_outcome")
                    and row["route_policy"] and row["route_policy"] == route_policy(result["payload"])
                ):
                    # A queued row can carry the same obsolete policy as a
                    # completed row. Only a current proof can answer a new check.
                    previous = conn.execute(
                        "select id, case when json_valid(payload_json) then "
                        "case when json_type(payload_json, '$.refined_outcome.sampled_look')='object' then "
                        "json_extract(payload_json, '$.refined_outcome.sampled_look') end end as sampled_look "
                        "from detection_jobs where camera_id=? and route_watch_id=? and route_policy=? "
                        "and state='completed' and sampled_from<=? and sampled_to>=? limit 1",
                        (camera_id, row["route_watch_id"], row["route_policy"], row["requested_from"], row["requested_to"]),
                    ).fetchone()
                    if previous and previous["sampled_look"]:
                        result["sampled_by"] = previous["id"]
                        result["sampled_look"] = json.loads(previous["sampled_look"])
                # Advance the watch rotation only after the lease is durable.
                conn.commit()
                payload = result["payload"]
                completion = isinstance(payload.get("refined_outcome"), dict)
                qualification = payload.get("qualification")
                discovery = isinstance(qualification, dict) and qualification.get("scene_discovery")
                self._last_live_turn.pop(camera_id, None)
                if result.pop("live_validation", False):
                    self._last_live_turn[camera_id] = now
                self._last_route_claim.pop(camera_id, None)
                if payload.get("existing_event_id") is None and not discovery and not completion:
                    if watch is not None:
                        self._last_route_claim[camera_id] = result["id"]
                    _, last_watch = self._last_probe_turn.get(camera_id, (None, None))
                    self._last_probe_turn[camera_id] = (watch is not None, watch or last_watch)
        if expired:
            self.reconcile_motion_audits()
        return result

    def _next_queued_detection_job(
        self, conn: sqlite3.Connection, camera_id: str, now: float,
        maximum_age_seconds: float, event_maximum_age_seconds: float | None,
    ) -> sqlite3.Row | None:
        """Choose among due jobs by how long each job or watch has waited.

        Either a probe or a linked event can establish an incident. Once a
        linked event competes with a probe, compare their claim deadlines.
        A planned pause returns its attempt. A failed retry stays in normal
        event order. For a shared watch, its earliest deadline competes for
        the turn and the oldest due occurrence runs first. Probes win
        ties, rotating between watches and ordinary notices on equal urgency.

        When no probe competes, a first live validation that has the
        earliest claim deadline goes ahead of routine work if newest-first
        would pick a refinement rather than another live validation. Give the
        displaced batch one tie-break over later arrivals on the next claim.

        A live hit that still needs validation can compete for one turn
        between repeat checks of recently served watches. If it runs long,
        the displaced checks retain their bounded first-turn grace.
        """
        last_route, last_watch = self._last_probe_turn.get(camera_id, (None, None))
        probe_age = max(0.0, maximum_age_seconds)
        event_age = event_maximum_age_seconds or 0.0
        # Rank the watch from its actual release. Applying the expiry cap
        # here would give each old sibling priority over waiting notices.
        # Materialize once so the ranking and contention checks share
        # watch lookups and JSON parsing.
        return conn.execute(
            f"""
            with due as materialized (
                select id, created_at, available_at, route_watch_id, attempts, redelivery_deadline,
                       max({_CREATED_EPOCH_SQL}, {_PREDICTED_READY_SQL}) as own_ready,
                       max({_CREATED_EPOCH_SQL}, {_PREDICTED_READY_SQL},
                           case when route_watch_id is null then 0
                                else coalesce({_WATCH_RELEASE_SQL}, 0) end) as ready,
                       case
                           when json_type(payload_json, '$.refined_outcome') = 'object' then 3
                           when json_extract(payload_json, '$.qualification.scene_discovery') = 1 then 2
                           when json_extract(payload_json, '$.existing_event_id') is not null then 1
                           else 0
                       end as kind
                from detection_jobs
                where camera_id = :camera and state = 'queued' and available_at <= :now
            ),
            -- Only the next linked event may advance. Do not jump an earlier
            -- deadline or a watch that has not yet had a turn.
            next_event as (
                select id, ready from due where kind = 1 and attempts = 0
                order by own_ready, created_at desc, id desc limit 1
            ),
            newest as (
                select id from due where kind = 1 and not exists (select 1 from due where kind = 0)
                order by created_at desc, id desc limit 1
            ),
            -- Test at most two candidate payloads, including legacy rows.
            validations as materialized (
                select j.id from detection_jobs j
                where :event_age > :probe_age
                  and j.id in ((select id from next_event), (select id from newest))
                  and j.attempts = 0 and j.route_watch_id is null
                  and j.released_at is null and j.redelivery_deadline is null
                  and coalesce(json_extract(j.payload_json, '$.first_alert_validation'),
                               legacy_first_alert_validation(j.payload_json)) = 1
            ),
            first_alert as materialized (
                select id, ready from next_event where id in (select id from validations)
                  and not exists (select 1 from newest join validations using(id))
            ),
            live_turn as materialized (
                select id from first_alert where ready + :probe_age > :now
                  and exists (select 1 from due where kind = 0)
                  and exists (select 1 from detection_jobs where id = :last_route_claim and state = 'completed')
                  -- Each competing watch needs a completion while its
                  -- siblings waited. A pause or a lease cannot count.
                  and not exists (
                      select 1 from due p where p.kind = 0 and (
                          p.route_watch_id is null or p.attempts > 0 or p.redelivery_deadline is not null
                          or p.own_ready <= :final_window
                          or p.ready <= max(p.own_ready, p.available_at, :recent_release)
                          or not exists (
                              select 1 from detection_jobs w
                              where w.camera_id = :camera and w.route_watch_id = p.route_watch_id
                                and coalesce(w.lease_expires_at, w.released_at) = p.ready
                                and w.state = 'completed'
                          )
                      )
                  )
            )
            select *, id = (select id from live_turn) as borrowed_turn,
                   -- A final-window claim would win without the promotion.
                   id = (select id from first_alert where ready + :event_age > :now + :probe_age)
                       and not exists (select 1 from due where kind = 0) as live_validation
            from detection_jobs where id = (
                select id from due
                order by case
                    when :event_age <= :probe_age then null
                    -- A first check kept alive by progress on another route
                    -- competes on its extended deadline, not an expired one.
                    when kind = 0 and route_watch_id is not null and attempts = 0
                         and redelivery_deadline is null and ready + :probe_age <= :now
                         then own_ready + :event_age
                    when kind = 0 then min(coalesce(redelivery_deadline, 1e30), ready + :probe_age)
                    when kind = 1 and id = (select id from live_turn) then ready + :probe_age
                    -- Keep a pending first validation at the head once
                    -- it has the earliest event deadline, even without a probe.
                    when kind = 1 and attempts = 0 and (
                        ready + :event_age <= :now + :probe_age
                        or exists (select 1 from due where kind = 0)
                        or id = (select id from first_alert)
                    ) then ready + :event_age
                end asc nulls last,
                kind,
                -- Respect claim deadlines first. Limit this in-memory
                -- tie-break to unclaimed work due at the previous turn.
                case when kind = 1 and attempts = 0 and available_at <= :last_live
                          and own_ready <= :last_live then 0 else 1 end,
                (route_watch_id is not null) = :last_route, route_watch_id = :last_watch,
                created_at desc, id desc limit 1
            )
            """,
            {
                "camera": camera_id, "now": now, "probe_age": probe_age, "event_age": event_age,
                "last_route": last_route, "last_watch": last_watch,
                "last_route_claim": self._last_route_claim.get(camera_id),
                "last_live": self._last_live_turn.get(camera_id),
                # Leave a full probe window before the watch cap and at
                # least three quarters of its current window for a slow check.
                "final_window": now + probe_age - min(event_age, DETECTION_EVENT_JOB_MAXIMUM_AGE_SECONDS),
                "recent_release": now - probe_age / 4,
            },
        ).fetchone()

    @staticmethod
    def _first_due_check_of_route_watch(
        conn: sqlite3.Connection, row: sqlite3.Row, now: float,
    ) -> sqlite3.Row:
        """Take the checks of one route watch in the order they were asked for.

        They share one incident, which starts at the check that finds it. Newest
        first, as between unrelated jobs, would start it at the later motion.
        """
        watch = row["route_watch_id"]
        if watch is None:
            return row
        return conn.execute(
            "select * from detection_jobs where camera_id = ? and state = 'queued' "
            "and available_at <= ? and route_watch_id = ? "
            "and json_type(payload_json, '$.refined_outcome') is not 'object' "
            "order by created_at asc, id asc limit 1",
            (row["camera_id"], now, watch),
        ).fetchone() or row

    def expire_stale_detection_jobs(
        self,
        camera_id: str,
        *,
        maximum_age_seconds: float,
        event_maximum_age_seconds: float | None = None,
    ) -> int:
        """Terminally mark stale queued or reclaimable evidence jobs."""
        now = time.time()
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._jobs_lock, self._connect_jobs() as conn:
            expired = self._expire_stale_detection_jobs_locked(
                conn,
                camera_id,
                maximum_age_seconds=maximum_age_seconds,
                event_maximum_age_seconds=event_maximum_age_seconds,
                now=now,
                now_iso=now_iso,
            )
        if expired:
            self.reconcile_motion_audits()
        return expired

    @staticmethod
    def _expire_stale_detection_jobs_locked(
        conn: sqlite3.Connection,
        camera_id: str,
        *,
        maximum_age_seconds: float,
        event_maximum_age_seconds: float | None,
        now: float,
        now_iso: str,
    ) -> int:
        probe_deadline = now - max(0.0, float(maximum_age_seconds))
        probe_cutoff = datetime.fromtimestamp(probe_deadline, timezone.utc).isoformat()
        event_maximum_age = (
            float(maximum_age_seconds)
            if event_maximum_age_seconds is None
            else max(0.0, float(event_maximum_age_seconds))
        )
        event_cutoff = datetime.fromtimestamp(
            now - event_maximum_age,
            timezone.utc,
        ).isoformat()
        completion_cutoff = datetime.fromtimestamp(
            now - DETECTION_COMPLETION_JOB_MAXIMUM_AGE_SECONDS,
            timezone.utc,
        ).isoformat()
        # Scene samples are retained evidence work. A routine recorded
        # refinement can outlast the shorter freshness window for probes.
        # Inference freshness counts from predicted evidence readiness, so
        # waiting for a segment to close does not consume the window.
        # A crash can leave an active lease longer than the freshness
        # window. Its expiry replaces the missing release for the entire
        # watch. One indexed seek, with no edits to sibling evidence.
        cursor = conn.execute(
            "update detection_jobs set state = 'failed', lease_expires_at = null, "
            "lease_owner = '', last_error = case when "
            "json_type(payload_json, '$.refined_outcome') = 'object' "
            "then 'expired_refinement_completion' else 'stale_refinement' end, updated_at = ? "
            "where camera_id = ? and state in ('queued', 'running') and (case when "
            "json_type(payload_json, '$.refined_outcome') = 'object' then created_at <= ? "
            # A fresh redelivery may spend its remaining window only once.
            # Neither a deferral nor another check's lease can extend it.
            "when redelivery_deadline <= ? then 1 "
            "when json_extract(payload_json, '$.existing_event_id') is not null "
            "or json_extract(payload_json, '$.qualification.scene_discovery') = 1 "
            f"then created_at <= ? and {_EXPIRY_READY_SQL} <= ? "
            f"else created_at <= ? and {_EXPIRY_READY_SQL} <= ? "
            # A camera has one worker. While it is finishing other routes,
            # allow a first check up to the event deadline measured from
            # its own readiness. Later completions cannot move that cap.
            "and not (route_watch_id is not null and attempts=0 and redelivery_deadline is null "
            f"and max({_CREATED_EPOCH_SQL}, {_PREDICTED_READY_SQL}) > ? "
            "and (exists (select 1 from detection_jobs as recent indexed by idx_detection_jobs_terminal "
            "where recent.state='completed' and recent.updated_at > ? and recent.camera_id=? "
            "and recent.route_watch_id is not null and recent.released_at > ?) "
            # A long first validation can occupy the entire probe window.
            # As with a slow route, protect only the checks it displaced.
            "or coalesce(available_at <= (select max(json_extract(b.payload_json, "
            "'$.completion_context.route_yielded_at_epoch')) "
            "from detection_jobs b indexed by idx_detection_jobs_terminal "
            "where b.state in ('running','queued','completed','failed') and b.updated_at > ? "
            "and b.camera_id=? and b.route_watch_id is null "
            "and (b.released_at > ? or b.lease_expires_at > ?)), 0))) "
            "end) and (state = 'queued' "
            "or (state = 'running' and lease_expires_at <= ?))",
            (
                now_iso, camera_id, completion_cutoff, now,
                event_cutoff, now - event_maximum_age,
                probe_cutoff, probe_deadline, now - event_maximum_age,
                probe_cutoff, camera_id, probe_deadline,
                event_cutoff, camera_id, probe_deadline, now,
                now,
            ),
        )
        return max(0, int(cursor.rowcount))

    def cancel_queued_detection_jobs(
        self, camera_id: str, *, reason: str = "detection_disabled",
    ) -> int:
        """Terminally drop unstarted inference for a camera that no longer detects.

        Jobs whose inference already finished keep their completion pending,
        and leased jobs remain with their owner.
        """
        with self._jobs_lock, self._connect_jobs() as conn:
            cursor = conn.execute(
                "update detection_jobs set state='failed', last_error=?, updated_at=? "
                "where camera_id=? and state='queued' "
                "and json_type(payload_json, '$.refined_outcome') is not 'object'",
                (str(reason)[:200], datetime.now(timezone.utc).isoformat(), camera_id),
            )
            cancelled = max(0, int(cursor.rowcount))
        if cancelled:
            self.reconcile_motion_audits()
        return cancelled

    def close_camera_evidence(self, camera_id: str, *, reason: str) -> int:
        """Settle unfinished verification and cover work after a bounded drain.

        The detection worker has stopped admitting work. Preserve other
        workers' live claims and the evidence behind each terminal decision.
        """
        with self._lock, self._connect() as conn:
            conn.execute("begin immediate")
            now = time.time()
            scenes = self._expire_scene_candidates(conn, camera_id, now, close_reason=reason)
            covers = self._expire_cover_requirements(conn, camera_id, now, close_reason=reason)
            return scenes + covers

    def pending_detection_job_ids(self, camera_id: str) -> set[str]:
        """Identify live jobs when their owner reconciles expired local state."""
        with self._connect_jobs() as conn:
            return {str(row["id"]) for row in conn.execute(
                "select id from detection_jobs where camera_id = ? "
                "and state in ('queued', 'running')", (camera_id,),
            )}

    def complete_detection_job(
        self,
        job_id: str,
        event_id: int | None,
        *,
        lease_owner: str = "",
    ) -> bool:
        now = time.time()
        now_iso = datetime.fromtimestamp(now, timezone.utc).isoformat()
        with self._jobs_lock, self._connect_jobs() as conn:
            cursor = conn.execute(
                "update detection_jobs set state = 'completed', event_id = ?, released_at = ?, "
                "lease_expires_at = null, lease_owner = '', last_error = '', updated_at = ? "
                "where id = ? and state = 'running' and (lease_owner = ? or ? = '')",
                (event_id, now, now_iso, job_id, lease_owner, lease_owner),
            )
            return cursor.rowcount > 0

    def checkpoint_detection_job(
        self,
        job_id: str,
        payload: dict[str, Any],
        *,
        lease_owner: str = "",
    ) -> bool:
        """Checkpoint measured coverage with its evidence while retaining the lease."""
        outcome = payload.get("refined_outcome") or {}
        sampled = outcome.get("sampled_window")
        if sampled and (
            outcome.get("object_detected") is not False or outcome.get("event_id") is not None
            or outcome.get("detected_objects") or outcome.get("rejection_reason") != "no_eligible_object"
            or not route_watch_of_check(payload) or not route_policy(payload)
            or not isinstance(outcome.get("sampled_look"), dict)
        ):
            sampled = None
        payload_json = durable_json_dumps(payload, sort_keys=True)
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._jobs_lock, self._connect_jobs() as conn:
            if outcome.get("rejection_reason") == "route_target_already_admitted":
                # Withdrawal can drain after the worker reads the winner
                # but before it checkpoints. Fence only that attempt's skip.
                invalidated = conn.execute(
                    _REOPEN_ROUTE_CHECK_SQL +
                    "where id=? and state='running' and (lease_owner=? or ?='') "
                    "and json_extract(payload_json,'$.route_skip_invalidated')=attempts",
                    (time.time(), now_iso, job_id, lease_owner, lease_owner),
                )
                if invalidated.rowcount:
                    return False
            cursor = conn.execute(
                "update detection_jobs set payload_json = ?, updated_at = ?, sampled_from = ?, sampled_to = ? "
                "where id = ? and state = 'running' "
                "and (lease_owner = ? or ? = '')",
                (payload_json, now_iso, *(sampled or (None, None)), job_id, lease_owner, lease_owner),
            )
            return cursor.rowcount == 1

    def defer_detection_job(self, job_id: str, *, lease_owner: str) -> bool:
        """Release cancelled work without spending a failure attempt."""
        now = time.time()
        with self._jobs_lock, self._connect_jobs() as conn:
            cursor = conn.execute(
                "update detection_jobs set state='queued', attempts=max(0, attempts-1), "
                "available_at=?, released_at=?, lease_expires_at=null, lease_owner='', "
                "last_error='detection_stopped', updated_at=? "
                "where id=? and state='running' and lease_owner=?",
                (now, now, datetime.fromtimestamp(now, timezone.utc).isoformat(), job_id, lease_owner),
            )
            return cursor.rowcount == 1

    def reschedule_detection_job(
        self,
        job_id: str,
        payload: dict[str, Any],
        *,
        available_at: float,
        lease_owner: str,
    ) -> bool:
        """Release a paused job until its next evidence exists, without spending an attempt."""
        payload_json = durable_json_dumps(payload, sort_keys=True)
        with self._jobs_lock, self._connect_jobs() as conn:
            cursor = conn.execute(
                "update detection_jobs set state='queued', attempts=max(0, attempts-1), "
                "payload_json=?, available_at=?, released_at=?, lease_expires_at=null, lease_owner='', "
                "last_error='', updated_at=? "
                "where id=? and state='running' and lease_owner=?",
                (
                    payload_json, max(time.time(), float(available_at)), time.time(),
                    datetime.now(timezone.utc).isoformat(), job_id, lease_owner,
                ),
            )
            return cursor.rowcount == 1

    def retry_detection_job(
        self,
        job_id: str,
        error: str,
        *,
        retry_delay_seconds: float = 2.0,
        maximum_attempts: int = 5,
        lease_owner: str = "",
    ) -> bool | None:
        """Release an owned lease; return None when ownership is stale."""
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._jobs_lock, self._connect_jobs() as conn:
            conn.execute("begin immediate")
            row = conn.execute(
                "select attempts from detection_jobs where id = ? and state = 'running' "
                "and (lease_owner = ? or ? = '')",
                (job_id, lease_owner, lease_owner),
            ).fetchone()
            if row is None:
                return None
            retry = int(row["attempts"]) < maximum_attempts
            now = time.time()
            # Persist the first miss with the lease release. A stop before
            # the next lookup can replace both last_error and released_at.
            cursor = conn.execute(
                "update detection_jobs set state = ?, available_at = ?, released_at = ?, "
                "payload_json = case when route_watch_id is not null and ? then "
                "json_insert(payload_json, '$.qualification.route_gap_since', ?) else payload_json end, "
                "lease_expires_at = null, lease_owner = '', last_error = ?, updated_at = ? "
                "where id = ? and state = 'running' "
                "and (lease_owner = ? or ? = '')",
                (
                    "queued" if retry else "failed",
                    now + max(0.0, retry_delay_seconds), now,
                    retry and error == "recording_not_ready", now,
                    str(error)[:1000],
                    now_iso,
                    job_id,
                    lease_owner,
                    lease_owner,
                ),
            )
        if cursor.rowcount == 1 and not retry:
            self.reconcile_motion_audits()
        return retry if cursor.rowcount == 1 else None

    def reconcile_motion_audits(self, *, limit: int = 100) -> int:
        """Recover pending or terminal audits without holding both stores or requiring a camera worker."""
        if not self._records_motion_audits:
            return 0
        # Keep failed writes pending, but rotate through the partial index.
        # A batch of permanently invalid contexts must not block later jobs.
        batch = max(1, min(int(limit), 1000))
        select = (
            "select id,camera_id,payload_json,state,attempts,last_error,updated_at from detection_jobs "
            "indexed by idx_detection_jobs_unfinished_audit "
            f"where {_UNFINISHED_MOTION_AUDIT_SQL} "
        )
        order = "order by updated_at,id limit ?"
        with self._jobs_maintenance_lock, self._connect_jobs() as conn:
            cursor = getattr(self, "_audit_recovery_cursor", None)
            rows = conn.execute(
                select + "and (updated_at,id)>(?,?) " + order, (*cursor, batch),
            ).fetchall() if cursor else []
            if not rows:
                rows = conn.execute(select + order, (batch,)).fetchall()
            self._audit_recovery_cursor = (rows[-1]["updated_at"], rows[-1]["id"]) if len(rows) == batch else None
        settled = 0
        for row in rows:
            try:
                self._recover_motion_audit(row)
                with self._jobs_lock, self._connect_jobs() as conn:
                    settled += conn.execute(
                        "update detection_jobs set audit_ack_attempt=case when state='failed' then attempts end "
                        "where id=? and state=? and attempts=? and audit_ack_attempt is not attempts",
                        (row["id"], row["state"], row["attempts"]),
                    ).rowcount
            except Exception as error:
                # Keep the obligation for startup or periodic maintenance.
                now = time.monotonic()
                if now >= getattr(self, "_next_audit_recovery_log", 0):
                    self._next_audit_recovery_log = now + 30
                    LOGGER.warning("Failed motion audit remains pending for job %s (%s)",
                                   row["id"], type(error).__name__)
        return settled

    def _recover_motion_audit(self, row: sqlite3.Row) -> None:
        payload = json.loads(row["payload_json"])
        context = payload["completion_context"]
        if row["state"] != "failed":
            self._mark_motion_audit_pending(row["camera_id"], context["decision_id"])
            return
        outcome = payload.get("refined_outcome")
        if not isinstance(outcome, dict) and (watch_id := route_watch_of_check(payload)):
            occurrence = payload["qualification"].get("route_occurrence_id")
            if occurrence:
                outcome = self.route_occurrence_result(
                    row["camera_id"], occurrence, recorded=True, watch_id=watch_id,
                )
        if isinstance(outcome, dict):
            # Terminal recovery runs without a recorder or current detector.
            # It cannot verify a delayed clear against the original clock.
            if outcome.get("object_detected") is False and outcome.get("rejection_reason") in RECORDED_MISSES:
                outcome = {"event_id": outcome.get("event_id"), "rejection_reason": "recording_incomplete"}
            context.setdefault("refinement_attempt", outcome.get("refinement_attempt") or row["attempts"])
        else:
            reason = row["last_error"]
            if reason not in {"stale_refinement", "camera_disabled", "detection_disabled"}:
                reason = "refinement_failed"
            outcome = {"event_id": payload.get("existing_event_id"), "rejection_reason": reason}
            context["refinement_attempt"] = row["attempts"]
        audit = refinement_audit(context, outcome)
        if audit is not None:
            if audit["event_id"] and self.get(audit["event_id"]) is None:
                audit["event_id"] = None
            self.add_motion_audit(camera_id=row["camera_id"], **audit)

    def failed_speech_looks(self, camera_id: str, *, limit: int = 100) -> list[dict[str, Any]]:
        """Read terminal admission obligations, including ones left by a crash.

        Another live mandatory job for the event still owns its pending look.
        No jobs write lock is held while the caller updates the main database.
        """
        with self._connect_jobs() as conn:
            return [dict(row) for row in conn.execute(
                "select job.id, json_extract(job.payload_json, '$.existing_event_id') event_id "
                "from detection_jobs job INDEXED BY idx_detection_jobs_unfinished_speech_look "
                f"where job.camera_id=? and {_UNFINISHED_SPEECH_LOOK_SQL} "
                "and not exists(select 1 from detection_jobs active "
                "where active.camera_id=job.camera_id and active.state in ('queued','running') "
                "and json_extract(active.payload_json, '$.existing_event_id')="
                "json_extract(job.payload_json, '$.existing_event_id')) "
                "order by job.updated_at,job.id limit ?",
                (camera_id, max(1, min(int(limit), 1000))),
            )]

    def finish_speech_look_job(self, job_id: str) -> None:
        """Acknowledge only after the main event transaction has committed."""
        with self._jobs_lock, self._connect_jobs() as conn:
            conn.execute(
                "update detection_jobs set payload_json="
                "json_set(payload_json, '$.speech_look_finished', json('true')) "
                "where id=? and state='failed'",
                (job_id,),
            )

    def detection_job_status(self, camera_id: str) -> dict[str, int | float]:
        with self._connect_jobs() as conn:
            # Read retained failure subsets and totals at the same WAL snapshot.
            conn.execute("begin")
            rows = conn.execute(
                "select state, count(*) as count from detection_jobs "
                "where camera_id = ? group by state",
                (camera_id,),
            ).fetchall()
            # A pause returns its attempt. Only an untouched row also
            # lacks a release. Counts follow terminal-job retention.
            # Without statistics SQLite can prefer the claim index and parse
            # every failed payload. Only audit-capable ledgers build this index.
            index = "indexed by idx_detection_jobs_stale_event" if self._records_motion_audits else ""
            stale = conn.execute(
                "select count(*) as total, count(released_at) as released from detection_jobs "
                f"{index} where camera_id = ? and {_STALE_EVENT_SQL}",
                (camera_id,),
            ).fetchone()
            oldest = conn.execute(
                "select min(created_at) as created_at from detection_jobs "
                "where camera_id = ? and state in ('queued', 'running')",
                (camera_id,),
            ).fetchone()
        result: dict[str, int | float] = {
            str(row["state"]): int(row["count"])
            for row in rows
        }
        result["stale_event_unclaimed"] = int(stale["total"]) - int(stale["released"])
        result["stale_event_released"] = int(stale["released"])
        oldest_age_ms = 0.0
        created_at = oldest["created_at"] if oldest is not None else None
        if created_at:
            try:
                created = datetime.fromisoformat(str(created_at))
                if created.tzinfo is None:
                    created = created.replace(tzinfo=timezone.utc)
                oldest_age_ms = max(
                    0.0,
                    (datetime.now(timezone.utc) - created.astimezone(timezone.utc))
                    .total_seconds()
                    * 1000.0,
                )
            except (TypeError, ValueError):
                oldest_age_ms = 0.0
        result["oldest_age_ms"] = round(oldest_age_ms, 3)
        return result

    def prune_detection_jobs(
        self,
        *,
        retention_seconds: float = 7 * 24 * 60 * 60,
        discovery_retention_seconds: float = 6 * 60 * 60,
        limit: int = 250,
        minimum_interval_seconds: float = 60 * 60,
        backlog_interval_seconds: float = 60.0,
        force: bool = False,
    ) -> int:
        """Bound terminal security-job history without touching active work.

        Scene-discovery history is kept for a shorter window. A full batch
        means a backlog remains, so the next pass runs after the backlog
        interval instead of the routine interval.
        """
        now_monotonic = time.monotonic()
        with self._jobs_maintenance_lock:
            if (
                not force
                and now_monotonic < self._next_detection_job_prune_monotonic
            ):
                return 0
            batch = max(1, min(int(limit), 1000))
            now = datetime.now(timezone.utc)
            cutoff = (
                now - timedelta(seconds=max(60.0, float(retention_seconds)))
            ).isoformat()
            discovery_cutoff = max(cutoff, (
                now - timedelta(seconds=max(60.0, float(discovery_retention_seconds)))
            ).isoformat())
            with self._jobs_lock, self._connect_jobs() as conn:
                # Two index-driven passes instead of one query over every
                # terminal job newer than the discovery window: that form
                # parsed up to a week of payloads to find a batch, every
                # minute while a backlog remained.
                rows = conn.execute(
                    PRUNE_EXPIRED_JOBS_SQL, (cutoff, batch),
                ).fetchall()
                if len(rows) < batch:
                    rows += conn.execute(
                        PRUNE_EXPIRED_DISCOVERY_JOBS_SQL,
                        (discovery_cutoff, batch - len(rows)),
                    ).fetchall()
                if rows:
                    conn.executemany(
                        "delete from detection_jobs "
                        "where id = ? and state in ('completed','failed')",
                        [(str(row["id"]),) for row in rows],
                    )
                # Retain compact replay receipts for the same horizon as
                # the recorded results. No active payloads are examined.
                receipts = conn.execute(
                    "delete from motion_trigger_jobs where rowid in ("
                    "select rowid from motion_trigger_jobs where state='completed' "
                    "and updated_at < ? order by updated_at limit ?)",
                    (cutoff, batch),
                ).rowcount
            self._next_detection_job_prune_monotonic = now_monotonic + max(1.0, float(
                backlog_interval_seconds if max(len(rows), receipts) >= batch else minimum_interval_seconds
            ))
            return len(rows)

    def update_motion_evidence(
        self, job_id: str, camera_id: str, evidence: dict[str, Any], *, lease_owner: str,
    ) -> None:
        """Retain newly joined observations without changing the original claim.

        Producers can finish out of order. Each request only adds evidence,
        so an older snapshot may never replace a more complete one.
        """
        payload = durable_json_dumps(evidence, sort_keys=True)
        with self._jobs_lock, self._connect_jobs() as conn:
            conn.execute(
                "update motion_trigger_jobs set payload_json=json_set(payload_json,'$.peer_evidence',json(?)) "
                "where id=? and camera_id=? and (state='queued' or (state='running' and lease_owner=?)) "
                "and coalesce(json_extract(payload_json,'$.peer_evidence.count'),0) < ?",
                (payload, job_id, camera_id, lease_owner, evidence["count"]),
            )

    def enqueue_motion_trigger(
        self,
        *,
        job_id: str,
        camera_id: str,
        payload: dict[str, Any],
    ) -> bool:
        now = datetime.now(timezone.utc).isoformat()
        payload_json = durable_json_dumps(payload, sort_keys=True)
        with self._jobs_lock, self._connect_jobs() as conn:
            cursor = conn.execute(
                "insert or ignore into motion_trigger_jobs "
                "(id, camera_id, payload_json, state, available_at, created_at, updated_at) "
                "values (?, ?, ?, 'queued', ?, ?, ?)",
                (job_id, camera_id, payload_json, time.time(), now, now),
            )
            if cursor.rowcount:
                return True
            existing = conn.execute(
                "select camera_id, payload_json, state, created_at from motion_trigger_jobs where id = ?",
                (job_id,),
            ).fetchone()
            if existing is None:
                raise RuntimeError("motion trigger collision was not recoverable")
            try:
                existing_payload = json.loads(str(existing["payload_json"]))
            except (TypeError, ValueError):
                existing_payload = {}
            if (
                str(existing["camera_id"]) != camera_id
                or (
                    _motion_trigger_occurrence(existing_payload)
                    != _motion_trigger_occurrence(payload)
                    and not _route_motion_trigger_equivalent(
                        job_id,
                        existing_payload,
                        payload,
                    )
                )
            ):
                raise RuntimeError(
                    "motion trigger identity collision with different occurrence"
                )
            if (
                existing["state"] == "completed"
                and _route_motion_trigger_identity(job_id, payload)
                and existing_payload.get("event_at") == payload.get("event_at")
            ):
                epoch = time.time()
                cutoff = epoch - DETECTION_JOB_MAXIMUM_AGE_SECONDS
                cutoff_iso = datetime.fromtimestamp(cutoff, timezone.utc).isoformat()
                skipped = existing_payload.get("retry_skipped_until")
                if isinstance(skipped, (int, float)) and skipped >= epoch and existing["created_at"] > cutoff_iso:
                    # A withdrawn admission skipped the live occurrence
                    # before any handoff. Only its exact source can refill it.
                    conn.execute(
                        "update motion_trigger_jobs set payload_json=?, state='queued', available_at=?, updated_at=? "
                        "where id=? and state='completed'", (payload_json, epoch, now, job_id),
                    )
                    return True
                # Keep the live receipt. An exact redelivery can give the
                # original failed check one more try within its own deadline.
                failed = conn.execute(
                    "select id,created_at,coalesce(json_extract(payload_json,'$.evidence_ready_epoch'),0) ready, "
                    "json_extract(payload_json,'$.qualification.features.route_detection_watch.expires_at') expiry "
                    "from detection_jobs "
                    "where camera_id=? and dedupe_key=? and route_watch_id=? "
                    "and json_extract(payload_json,'$.qualification.route_occurrence_id')=? "
                    "and state='failed' and attempts>0 and redelivery_deadline is null and event_id is null "
                    "and lease_expires_at is null and lease_owner='' "
                    "and json_type(payload_json,'$.refined_outcome') is not 'object' "
                    "and last_error not in ('stale_refinement','camera_disabled','detection_disabled') "
                    "and last_error not like 'invalid_refinement_payload:%' "
                    f"and not ({_UNFINISHED_MOTION_AUDIT_SQL})",
                    (camera_id, route_check_key(job_id), payload.get("detection_intent_id"), job_id),
                ).fetchone()
                if failed and isinstance(failed["expiry"], (int, float)):
                    ready = max(datetime.fromisoformat(failed["created_at"]).timestamp(), failed["ready"])
                    deadline = min(failed["expiry"], ready + DETECTION_JOB_MAXIMUM_AGE_SECONDS)
                    if epoch < deadline:
                        conn.execute(
                            "update detection_jobs set state='queued', redelivery_deadline=?, available_at=?, "
                            "updated_at=?, last_error='', route_policy=null, sampled_from=null, sampled_to=null "
                            "where id=? and state='failed' and redelivery_deadline is null",
                            (deadline, max(epoch, ready), now, failed["id"]),
                        )
            return False

    @staticmethod
    def _due_trigger_payload(
        conn: sqlite3.Connection, row: sqlite3.Row, now_iso: str,
    ) -> dict[str, Any] | None:
        try:
            payload = json.loads(row["payload_json"])
        except (ValueError, TypeError):
            payload = None
        if isinstance(payload, dict):
            return payload
        # Quarantine only the malformed due job in this claim transaction.
        # Keep its payload for diagnosis and never touch an unexpired lease.
        conn.execute(
            "update motion_trigger_jobs set state='failed', last_error='invalid_motion_trigger_payload', "
            "lease_owner='', lease_expires_at=null, updated_at=? where id=?",
            (now_iso, row["id"]),
        )
        return None

    def claim_motion_trigger(
        self,
        camera_id: str,
        job_id: str | None = None,
        *,
        after_route: str = "",
        lease_seconds: float = 60.0,
        lease_owner: str = "",
    ) -> dict[str, Any] | None:
        now_epoch = time.time()
        # Idle decision workers poll this every 100 ms per camera. Probe
        # read-only and take the shared jobs lock only for a due trigger.
        with polling_connection(self.jobs_db_path) as conn:
            if job_id:
                due = conn.execute(
                    "select 1 from motion_trigger_jobs where id = ? and camera_id = ? "
                    "and ((state = 'queued' and available_at <= ?) or "
                    "(state = 'running' and lease_expires_at <= ?)) "
                    "limit 1",
                    (job_id, camera_id, now_epoch, now_epoch),
                ).fetchone()
            else:
                due = conn.execute(
                    "select 1 from motion_trigger_jobs where camera_id = ? and state in ('queued','running') and "
                    "((state = 'queued' and available_at <= ?) or "
                    "(state = 'running' and lease_expires_at <= ?)) limit 1",
                    (camera_id, now_epoch, now_epoch),
                ).fetchone()
            if due is None:
                return None

        now_epoch = time.time()
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._jobs_lock, self._connect_jobs() as conn:
            conn.execute("begin immediate")
            overtook_route = False
            route_backlog = False
            if job_id:
                row = conn.execute(
                    "select * from motion_trigger_jobs where id = ? and camera_id = ? "
                    "and ((state = 'queued' and available_at <= ?) or "
                    "(state = 'running' and lease_expires_at <= ?))",
                    (job_id, camera_id, now_epoch, now_epoch),
                ).fetchone()
                if row is None or (payload := self._due_trigger_payload(conn, row, now_iso)) is None:
                    return None
            else:
                due_sql = (
                    "select * from motion_trigger_jobs where camera_id = ? and state in ('queued','running') and "
                    "((state = 'queued' and available_at <= ?) or "
                    "(state = 'running' and lease_expires_at <= ?)) "
                )
                args = (camera_id, now_epoch, now_epoch)
                head = [
                    (item, decoded)
                    for item in conn.execute(due_sql + "order by created_at, id limit 2", args).fetchall()
                    if (decoded := self._due_trigger_payload(conn, item, now_iso)) is not None
                ]
                if not head:
                    return None
                row, payload = head[0]
                if len(head) == 2 or after_route:
                    watch = _route_motion_trigger_identity(row["id"], payload)
                    if watch and after_route:
                        # One busy watch must yield to unrelated motion, even
                        # after the in-memory wake queue has overflowed.
                        other = conn.execute(
                            due_sql + "and case when json_valid(payload_json) then "
                            "json_type(payload_json)='object' and "
                            "json_extract(payload_json,'$.detection_intent_id') is not ? end "
                            "order by coalesce(json_extract(payload_json,'$.detection_intent_id'),'') "
                            "glob 'route:*', created_at, id limit 1", (*args, after_route),
                        ).fetchone()
                        if other is not None and other["id"] != row["id"]:
                            row = other
                            payload = json.loads(row["payload_json"])
                            overtook_route = True
                    if watch and not overtook_route and not row["attempts"] and len(head) == 2:
                        route_backlog = head[1][1].get("detection_intent_id") == watch
            if (
                row["attempts"] and _route_motion_trigger_identity(row["id"], payload)
                and conn.execute(
                    "select 1 from detection_jobs where camera_id=? and dedupe_key=?",
                    (camera_id, route_check_key(row["id"])),
                ).fetchone()
            ):
                # A crash after handoff but before acknowledgment cannot
                # restart live inference. The recorded job owns completion.
                self._retain_route_receipt(conn, row["id"], row["lease_owner"], now_iso)
                return None
            conn.execute(
                "update motion_trigger_jobs set state = 'running', attempts = attempts + 1, "
                "lease_expires_at = ?, lease_owner = ?, updated_at = ? where id = ?",
                (now_epoch + lease_seconds, lease_owner, now_iso, str(row["id"])),
            )
            return {
                **dict(row),
                "attempts": int(row["attempts"]) + 1,
                "payload": payload,
                "overtook_route": overtook_route,
                "route_backlog": route_backlog,
            }

    @staticmethod
    def _retain_route_receipt(
        conn: sqlite3.Connection, job_id: str, lease_owner: str, now: str,
    ) -> None:
        # Drop diagnostics and qualification on acknowledgment. Keep the
        # occurrence fields used to distinguish a replay from an ID collision.
        conn.execute(
            "update motion_trigger_jobs set state='completed', updated_at=?, "
            "lease_owner='', lease_expires_at=null, last_error='', payload_json=json_object("
            "'topic', json_extract(payload_json,'$.topic'), 'event_at', json_extract(payload_json,'$.event_at'), "
            "'episode_id', json_extract(payload_json,'$.episode_id'), "
            "'detection_intent_id', json_extract(payload_json,'$.detection_intent_id'), "
            "'lifecycle_generation', json_extract(payload_json,'$.lifecycle_generation')) "
            "where id=? and state in ('queued','running') and (lease_owner=? or ?='')",
            (now, job_id, lease_owner, lease_owner),
        )

    def complete_motion_trigger(
        self, job_id: str, *, lease_owner: str = "", retain_receipt: bool = False,
    ) -> None:
        with self._jobs_lock, self._connect_jobs() as conn:
            if retain_receipt:
                # A withdrawal may have released the watch while the live
                # decision was still running. Its payload is still here, so
                # retry a confirmed skip without waiting for an EMA replay.
                conn.execute("begin immediate")
                now = time.time()
                cutoff = datetime.fromtimestamp(now - DETECTION_JOB_MAXIMUM_AGE_SECONDS, timezone.utc).isoformat()
                released = conn.execute(
                    "select camera_id from motion_trigger_jobs where id=? and state='running' "
                    "and (lease_owner=? or ?='') and created_at>? "
                    "and json_extract(payload_json,'$.route_skip_invalidated')=attempts "
                    "and not exists (select 1 from detection_jobs where camera_id=motion_trigger_jobs.camera_id "
                    "and dedupe_key=?)",
                    (job_id, lease_owner, lease_owner, cutoff, route_check_key(job_id)),
                ).fetchone()
                if released and self._skipped_live_route_checks(released["camera_id"], cutoff, now, job_id):
                    conn.execute(
                        "update motion_trigger_jobs set state='queued', available_at=?, updated_at=?, "
                        "lease_owner='', lease_expires_at=null, payload_json=json_remove(payload_json, "
                        "'$.route_skip_invalidated') where id=?",
                        (now, datetime.fromtimestamp(now, timezone.utc).isoformat(), job_id),
                    )
                    return
                self._retain_route_receipt(conn, job_id, lease_owner, datetime.now(timezone.utc).isoformat())
                return
            conn.execute(
                "delete from motion_trigger_jobs where id = ? "
                "and (lease_owner = ? or ? = '')",
                (job_id, lease_owner, lease_owner),
            )

    def release_motion_trigger(self, job_id: str, *, lease_owner: str = "") -> None:
        """Return a graceful-shutdown lease without disturbing another owner."""
        now = datetime.now(timezone.utc).isoformat()
        with self._jobs_lock, self._connect_jobs() as conn:
            conn.execute(
                "update motion_trigger_jobs set state = 'queued', "
                "lease_expires_at = null, lease_owner = '', updated_at = ? "
                "where id = ? and state = 'running' "
                "and (lease_owner = ? or ? = '')",
                (now, job_id, lease_owner, lease_owner),
            )

    def fail_motion_trigger(
        self,
        job_id: str,
        error: str,
        *,
        payload: dict[str, Any] | None = None,
        maximum_attempts: int = 5,
        lease_owner: str = "",
    ) -> bool | None:
        now = datetime.now(timezone.utc).isoformat()
        payload_json = (
            durable_json_dumps(payload, sort_keys=True)
            if payload is not None
            else None
        )
        with self._jobs_lock, self._connect_jobs() as conn:
            conn.execute("begin immediate")
            row = conn.execute(
                "select attempts from motion_trigger_jobs where id = ? "
                "and state = 'running' "
                "and (lease_owner = ? or ? = '')",
                (job_id, lease_owner, lease_owner),
            ).fetchone()
            if row is None:
                return None
            retry = int(row["attempts"]) < maximum_attempts
            cursor = conn.execute(
                "update motion_trigger_jobs set state = ?, available_at = ?, "
                "payload_json = coalesce(?, payload_json), "
                "lease_expires_at = null, lease_owner = '', last_error = ?, updated_at = ? "
                "where id = ? and state = 'running' "
                "and (lease_owner = ? or ? = '')",
                (
                    "queued" if retry else "failed",
                    time.time() + min(30.0, max(1, int(row["attempts"])) * 2.0),
                    payload_json,
                    str(error)[:1000],
                    now,
                    job_id,
                    lease_owner,
                    lease_owner,
                ),
            )
            return retry if cursor.rowcount == 1 else None

    def motion_trigger_status(self, camera_id: str) -> dict[str, int]:
        with self._connect_jobs() as conn:
            rows = conn.execute(
                "select state, count(*) as count from motion_trigger_jobs "
                "where camera_id = ? and state in ('queued','running','failed') group by state",
                (camera_id,),
            ).fetchall()
        return {str(row["state"]): int(row["count"]) for row in rows}

    def mark_route_watch_consumed(
        self,
        target_camera_id: str,
        source_event_id: int,
        *,
        origin: tuple[str, int] | None = None,
    ) -> bool:
        """Persist route admission so restart recovery cannot replay it."""
        with self._jobs_lock, self._connect_jobs() as conn:
            if origin is not None:
                # Serialize with release on the jobs ledger. The main query
                # is read-only. A subsequent withdrawal clears this receipt.
                conn.execute("begin immediate")
                if not self.route_target_admitted(*origin, target_camera_id):
                    return False
            conn.execute(
                "insert or ignore into route_watch_consumptions "
                "(target_camera_id, source_event_id, consumed_at) values (?, ?, ?)",
                (
                    str(target_camera_id),
                    int(source_event_id),
                    datetime.now(timezone.utc).isoformat(),
                ),
            )
            cutoff = (
                datetime.now(timezone.utc) - timedelta(hours=24)
            ).isoformat()
            conn.execute(
                "delete from route_watch_consumptions where consumed_at < ?",
                (cutoff,),
            )
            return True

    def _skipped_live_route_checks(
        self, target: str, cutoff_iso: str, now: float, decision_id: str | None = None,
    ) -> list[sqlite3.Row]:
        with self._connect() as conn:
            return conn.execute(
                "select decision_id,json_extract(features_json,'$.route_detection_watch.expires_at') "
                "from motion_audits where camera_id=? and created_at>? and decision_id!='' "
                "and event_id is null and related_event_id is null and reason='route_target_already_admitted' "
                "and json_valid(features_json) and json_extract(features_json,'$.route_detection_watch.expires_at')>=? "
                + ("and decision_id=?" if decision_id else ""),
                (target, cutoff_iso, now, decision_id) if decision_id else (target, cutoff_iso, now),
            ).fetchall()

    def restore_route_checks(self, target: str, sources: list, watch_id: str | None) -> None:
        """Retry only fresh occurrences suppressed by a withdrawn admission."""
        now = time.time()
        now_iso = datetime.fromtimestamp(now, timezone.utc).isoformat()
        cutoff = now - DETECTION_JOB_MAXIMUM_AGE_SECONDS
        cutoff_iso = datetime.fromtimestamp(cutoff, timezone.utc).isoformat()
        watches = {f"route:{target}:{camera}:{event}" for camera, event in sources}
        source_ids = {int(event) for _, event in sources}
        if watch_id:
            watches.add(watch_id)
            suffix = watch_id.rsplit(":", 1)[-1]
            if watch_id.startswith(f"route:{target}:") and suffix.isdecimal():
                source_ids.add(int(suffix))
        watch_ids = json.dumps(sorted(watches))
        with self._jobs_lock, self._connect_jobs() as conn:
            conn.execute("begin immediate")
            conn.executemany(
                "delete from route_watch_consumptions where target_camera_id=? and source_event_id=?",
                [(target, event) for event in source_ids],
            )
            fresh = (
                "where camera_id=? and route_watch_id in (select value from json_each(?)) "
                "and event_id is null and json_valid(payload_json) "
                "and (created_at>? or json_extract(payload_json,'$.evidence_ready_epoch')>?) "
                "and coalesce(json_extract(payload_json,'$.qualification.features.route_detection_watch.expires_at'),?)>=? "
            )
            check_params = (target, watch_ids, cutoff_iso, cutoff, now, now)
            conn.execute(
                _REOPEN_ROUTE_CHECK_SQL + fresh +
                "and state in ('completed','queued','running') "
                "and json_extract(payload_json,'$.refined_outcome.rejection_reason')='route_target_already_admitted'",
                (now, now_iso, *check_params),
            )
            # A running worker may already have read the old admission.
            # Keep its lease and any real evidence. Only a skip is fenced.
            conn.execute(
                "update detection_jobs set payload_json=json_set(payload_json,'$.route_skip_invalidated',attempts) "
                + fresh + "and state='running' and json_type(payload_json,'$.refined_outcome') is not 'object'",
                check_params,
            )
            conn.execute(
                "update motion_trigger_jobs set payload_json=json_set(payload_json,'$.route_skip_invalidated',attempts) "
                "where camera_id=? and state='running' and created_at>? and json_valid(payload_json) "
                "and json_extract(payload_json,'$.detection_intent_id') in (select value from json_each(?))",
                (target, cutoff_iso, watch_ids),
            )
            # A compact live receipt has no image or qualification left to
            # replay on its own. Preserve it until the original EMA returns.
            conn.executemany(
                "update motion_trigger_jobs set payload_json=json_set(payload_json,'$.retry_skipped_until',?) "
                "where id=? and camera_id=? and state='completed' and created_at>? "
                "and json_extract(payload_json,'$.detection_intent_id') in (select value from json_each(?)) "
                "and not exists (select 1 from detection_jobs where camera_id=? and dedupe_key=?)",
                [(expiry, decision, target, cutoff_iso, watch_ids, target, route_check_key(decision))
                 for decision, expiry in self._skipped_live_route_checks(target, cutoff_iso, now)],
            )

    def route_watch_consumed(
        self,
        target_camera_id: str,
        source_event_id: int,
    ) -> bool:
        with self._connect_jobs() as conn:
            row = conn.execute(
                "select 1 from route_watch_consumptions "
                "where target_camera_id = ? and source_event_id = ?",
                (str(target_camera_id), int(source_event_id)),
            ).fetchone()
        return row is not None
