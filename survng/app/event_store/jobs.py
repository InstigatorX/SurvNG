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

# A failed speech job remains an admission obligation until the main event
# transaction has settled its pending look. Keep that obligation through pruning.
_UNFINISHED_SPEECH_LOOK_SQL = (
    "state='failed' "
    "and coalesce(json_extract(payload_json, '$.qualification.trigger_source'),'')='speech' "
    "and json_extract(payload_json, '$.existing_event_id') is not null "
    "and coalesce(json_extract(payload_json, '$.qualification.cover_only'),0)=0 "
    "and coalesce(json_extract(payload_json, '$.speech_look_finished'),0)=0"
)


# Terminal jobs past the general retention window, oldest first.
PRUNE_EXPIRED_JOBS_SQL = (
    "select id from detection_jobs "
    "where state in ('completed','failed') and updated_at < ? "
    f"and not ({_UNFINISHED_SPEECH_LOOK_SQL}) "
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


# One watch's plain key and its suffixed ones. ';' follows ':', so the range
# leaves out a watch whose number merely starts the same.
_ROUTE_WATCH_KEYS_SQL = "(dedupe_key = ? or (dedupe_key > ? and dedupe_key < ?))"

_WITHOUT_RESULT_SQL = "json_type(payload_json, '$.refined_outcome') is not 'object'"


def _route_watch_keys(watch_key: str) -> tuple[str, str, str]:
    return watch_key, f"{watch_key}:", f"{watch_key};"


def route_watch_of_check(dedupe_key: str, payload_json: str | dict[str, Any]) -> str | None:
    """The key shared by every recorded check of a job's route watch, if it has one."""
    if not dedupe_key.startswith("intent:route:"):
        return None
    try:
        payload = json.loads(payload_json) if isinstance(payload_json, str) else payload_json
        look = str(payload.get("look") or "")
    except (AttributeError, TypeError, ValueError):
        return None
    return dedupe_key.removesuffix(look) if look else dedupe_key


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
        return connect_database(self.jobs_db_path, "jobs")

    def _init_jobs_db(self) -> None:
        """Initialize the small local security-work ledger independently."""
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
        """Durably admit mandatory delayed object discovery."""
        now = time.time()
        now_iso = datetime.fromtimestamp(now, timezone.utc).isoformat()
        available_at = now if available_at is None else max(now, float(available_at))
        payload_json = durable_json_dumps(payload, sort_keys=True)
        with self._jobs_lock, self._connect_jobs() as conn:
            cursor = conn.execute(
                "insert or ignore into detection_jobs "
                "(id, camera_id, dedupe_key, payload_json, state, available_at, "
                "created_at, updated_at) values (?, ?, ?, ?, 'queued', ?, ?, ?)",
                (
                    job_id,
                    camera_id,
                    dedupe_key,
                    payload_json,
                    available_at,
                    now_iso,
                    now_iso,
                ),
            )
            if cursor.rowcount:
                self._hold_behind_waiting_check(conn, job_id)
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

    def route_watch_checks(self, camera_id: str, watch_key: str) -> list[dict[str, Any]]:
        """What each recorded check of one route watch covers, in the order asked."""
        with self._connect_jobs() as conn:
            rows = conn.execute(
                "select state, json_extract(payload_json, '$.look') as look, "
                "json_extract(payload_json, '$.covers') as covers, "
                "json_extract(payload_json, '$.topic') as topic, "
                "json_extract(payload_json, '$.require_eligible_object') as eligible, "
                "json_extract(payload_json, '$.require_motion_correlation') as correlation "
                f"from detection_jobs where camera_id = ? and {_ROUTE_WATCH_KEYS_SQL} "
                "order by created_at asc, id asc",
                (camera_id, *_route_watch_keys(watch_key)),
            ).fetchall()
        return [
            {
                "state": str(row["state"]),
                "look": str(row["look"] or ""),
                "covers": json.loads(row["covers"]) if row["covers"] else None,
                "topic": str(row["topic"] or ""),
                "require_eligible_object": bool(row["eligible"]),
                "require_motion_correlation": bool(row["correlation"]),
            }
            for row in rows
        ]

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

    def next_camera_work_delay_seconds(self, camera_id: str) -> float | None:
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
            main = conn.execute(
                """select min(due_at) from (
                    select max(min(available_at_epoch,deadline_epoch),
                               coalesce(lease_expires_at_epoch,0)) as due_at
                    from scene_candidate_jobs
                    where camera_id=? and state in ('pending','running')
                    union all
                    select max(case when attempts>=3 then 0
                                    else min(r.available_at_epoch,r.deadline_epoch) end,
                               coalesce(r.lease_expires_at_epoch,0)) as due_at
                    from event_cover_requirements r cross join events e on e.id=r.event_id
                    where e.camera_id=? and r.state='pending'
                )""",
                (camera_id, camera_id),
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

        now = time.time()
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._jobs_lock, self._connect_jobs() as conn:
            conn.execute("begin immediate")
            # Admission must expire stale work in this transaction.  The
            # periodic maintenance pass is intentionally rate-limited, so it
            # cannot protect a fresh job arriving between maintenance ticks.
            self._expire_stale_detection_jobs_locked(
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
                row = conn.execute(
                    "select * from detection_jobs where camera_id = ? and "
                    "state = 'queued' and available_at <= ? "
                    # A security re-check of a live miss is the only path to an
                    # incident that does not exist yet, and has the shortest
                    # freshness window. Admitted events already alerted; their
                    # refinement improves evidence. Legacy durable discovery
                    # rows run last. Retain LIFO freshness within each class.
                    "order by case "
                    "when json_extract(payload_json, '$.qualification.scene_discovery') = 1 then 2 "
                    "when json_extract(payload_json, '$.existing_event_id') is not null then 1 "
                    "else 0 end, "
                    # Refinement is time-sensitive evidence, not a FIFO batch.
                    # After restart, processing an old backlog before a current
                    # incident makes the current event unrecoverably stale.
                    "created_at desc, id desc limit 1",
                    (camera_id, now),
                ).fetchone()
                if row is not None:
                    row = self._first_due_check_of_route_watch(conn, row, now)
            if row is None:
                return None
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
            return result

    @staticmethod
    def _hold_behind_waiting_check(conn: sqlite3.Connection, job_id: str) -> None:
        """Keep later checks of a route watch from overtaking one that must run again.

        They share one incident, so the check that ran first would decide where
        it starts and the earlier one would be discarded. That one waits for a
        retry, or to look again at all of its recording. A check that already
        has its result and only failed to store it holds nothing back. Nor does
        one that paused for later footage: it has seen nobody so far. The time
        held does not count against a check's freshness.
        """
        held_until = 0.0
        for check in EventStoreJobsMixin._queued_checks_of_same_watch(conn, job_id):
            if check["available_at"] < held_until:
                conn.execute(
                    "update detection_jobs set available_at = ?, "
                    "payload_json = json_set(payload_json, '$.evidence_ready_epoch', ?) where id = ?",
                    (held_until, held_until, check["id"]),
                )
            elif check["runs_again"]:
                held_until = check["available_at"]

    @staticmethod
    def _refresh_checks_that_waited(conn: sqlite3.Connection, job_id: str) -> None:
        """Count the freshness of a watch's due checks from when the one before let go.

        Taking them in order made them wait for it, however long it ran.
        """
        now = time.time()
        for check in EventStoreJobsMixin._queued_checks_of_same_watch(conn, job_id):
            if check["id"] != job_id and check["available_at"] <= now:
                conn.execute(
                    "update detection_jobs set "
                    "payload_json = json_set(payload_json, '$.evidence_ready_epoch', ?) where id = ?",
                    (now, check["id"]),
                )

    @staticmethod
    def _queued_checks_of_same_watch(conn: sqlite3.Connection, job_id: str) -> list[sqlite3.Row]:
        """The undecided queued checks of a job's route watch, in the order asked."""
        job = conn.execute(
            "select camera_id, dedupe_key, payload_json from detection_jobs where id = ?", (job_id,),
        ).fetchone()
        watch = route_watch_of_check(str(job["dedupe_key"]), str(job["payload_json"]))
        if watch is None:
            return []
        return conn.execute(
            "select id, available_at, (last_error != '' "
            "or json_type(payload_json, '$.qualification.evidence_sampling') = 'object') as runs_again "
            f"from detection_jobs where camera_id = ? and state = 'queued' and {_ROUTE_WATCH_KEYS_SQL} "
            f"and {_WITHOUT_RESULT_SQL} order by created_at asc, id asc",
            (job["camera_id"], *_route_watch_keys(watch)),
        ).fetchall()

    @staticmethod
    def _first_due_check_of_route_watch(
        conn: sqlite3.Connection, row: sqlite3.Row, now: float,
    ) -> sqlite3.Row:
        """Take the checks of one route watch in the order they were asked for.

        They share one incident, which starts at the check that finds it. Newest
        first, as between unrelated jobs, would start it at the later motion.
        """
        watch = route_watch_of_check(str(row["dedupe_key"]), str(row["payload_json"]))
        if watch is None:
            return row
        return conn.execute(
            "select * from detection_jobs where camera_id = ? and state = 'queued' "
            f"and available_at <= ? and {_ROUTE_WATCH_KEYS_SQL} and {_WITHOUT_RESULT_SQL} "
            "order by created_at asc, id asc limit 1",
            (row["camera_id"], now, *_route_watch_keys(watch)),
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
            return self._expire_stale_detection_jobs_locked(
                conn,
                camera_id,
                maximum_age_seconds=maximum_age_seconds,
                event_maximum_age_seconds=event_maximum_age_seconds,
                now=now,
                now_iso=now_iso,
            )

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
        probe_cutoff = datetime.fromtimestamp(
            now - max(0.0, float(maximum_age_seconds)),
            timezone.utc,
        ).isoformat()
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
        ready = "coalesce(json_extract(payload_json, '$.evidence_ready_epoch'), 0)"
        cursor = conn.execute(
            "update detection_jobs set state = 'failed', lease_expires_at = null, "
            "lease_owner = '', last_error = case when "
            "json_type(payload_json, '$.refined_outcome') = 'object' "
            "then 'expired_refinement_completion' else 'stale_refinement' end, updated_at = ? "
            "where camera_id = ? and state in ('queued', 'running') and (case when "
            "json_type(payload_json, '$.refined_outcome') = 'object' then created_at <= ? "
            "when json_extract(payload_json, '$.existing_event_id') is not null "
            "or json_extract(payload_json, '$.qualification.scene_discovery') = 1 "
            f"then created_at <= ? and {ready} <= ? "
            f"else created_at <= ? and {ready} <= ? end) and (state = 'queued' "
            "or (state = 'running' and lease_expires_at <= ?))",
            (
                now_iso, camera_id, completion_cutoff,
                event_cutoff, now - event_maximum_age,
                probe_cutoff, now - max(0.0, float(maximum_age_seconds)),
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
            return max(0, int(cursor.rowcount))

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
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._jobs_lock, self._connect_jobs() as conn:
            cursor = conn.execute(
                "update detection_jobs set state = 'completed', event_id = ?, "
                "lease_expires_at = null, lease_owner = '', last_error = '', updated_at = ? "
                "where id = ? and state = 'running' and (lease_owner = ? or ? = '')",
                (event_id, now_iso, job_id, lease_owner, lease_owner),
            )
            if cursor.rowcount > 0:
                self._refresh_checks_that_waited(conn, job_id)
            return cursor.rowcount > 0

    def checkpoint_detection_job(
        self,
        job_id: str,
        payload: dict[str, Any],
        *,
        lease_owner: str = "",
    ) -> bool:
        """Persist successful inference while retaining the active job lease."""
        payload_json = durable_json_dumps(payload, sort_keys=True)
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._jobs_lock, self._connect_jobs() as conn:
            cursor = conn.execute(
                "update detection_jobs set payload_json = ?, updated_at = ? "
                "where id = ? and state = 'running' "
                "and (lease_owner = ? or ? = '')",
                (payload_json, now_iso, job_id, lease_owner, lease_owner),
            )
            return cursor.rowcount == 1

    def defer_detection_job(self, job_id: str, *, lease_owner: str) -> bool:
        """Release cancelled work without spending a failure attempt."""
        with self._jobs_lock, self._connect_jobs() as conn:
            cursor = conn.execute(
                "update detection_jobs set state='queued', attempts=max(0, attempts-1), "
                "available_at=?, lease_expires_at=null, lease_owner='', "
                "last_error='detection_stopped', updated_at=? "
                "where id=? and state='running' and lease_owner=?",
                (time.time(), datetime.now(timezone.utc).isoformat(), job_id, lease_owner),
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
                "payload_json=?, available_at=?, lease_expires_at=null, lease_owner='', "
                "last_error='', updated_at=? "
                "where id=? and state='running' and lease_owner=?",
                (
                    payload_json, max(time.time(), float(available_at)),
                    datetime.now(timezone.utc).isoformat(), job_id, lease_owner,
                ),
            )
            if cursor.rowcount == 1:
                self._refresh_checks_that_waited(conn, job_id)
                self._hold_behind_waiting_check(conn, job_id)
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
            available_at = time.time() + max(0.0, retry_delay_seconds)
            cursor = conn.execute(
                "update detection_jobs set state = ?, available_at = ?, "
                "lease_expires_at = null, lease_owner = '', last_error = ?, updated_at = ? "
                "where id = ? and state = 'running' "
                "and (lease_owner = ? or ? = '')",
                (
                    "queued" if retry else "failed",
                    available_at,
                    str(error)[:1000],
                    now_iso,
                    job_id,
                    lease_owner,
                    lease_owner,
                ),
            )
            if cursor.rowcount == 1:
                # Later motion relies on a second look, so one that failed
                # slowly gets its retry instead of expiring first.
                conn.execute(
                    "update detection_jobs set "
                    "payload_json = json_set(payload_json, '$.evidence_ready_epoch', ?) where id = ? "
                    "and json_extract(payload_json, '$.qualification.evidence_sampling.second_look') = 1",
                    (available_at, job_id),
                )
                self._refresh_checks_that_waited(conn, job_id)
                if retry:
                    self._hold_behind_waiting_check(conn, job_id)
            return retry if cursor.rowcount == 1 else None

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
            rows = conn.execute(
                "select state, count(*) as count from detection_jobs "
                "where camera_id = ? group by state",
                (camera_id,),
            ).fetchall()
            oldest = conn.execute(
                "select min(created_at) as created_at from detection_jobs "
                "where camera_id = ? and state in ('queued', 'running')",
                (camera_id,),
            ).fetchone()
        result: dict[str, int | float] = {
            str(row["state"]): int(row["count"])
            for row in rows
        }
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
            self._next_detection_job_prune_monotonic = now_monotonic + max(1.0, float(
                backlog_interval_seconds if len(rows) >= batch else minimum_interval_seconds
            ))
            return len(rows)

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
                "select camera_id, payload_json from motion_trigger_jobs where id = ?",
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
            return False

    def claim_motion_trigger(
        self,
        camera_id: str,
        job_id: str | None = None,
        *,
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
                    "select 1 from motion_trigger_jobs where camera_id = ? and "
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
            if job_id:
                row = conn.execute(
                    "select * from motion_trigger_jobs where id = ? and camera_id = ? "
                    "and ((state = 'queued' and available_at <= ?) or "
                    "(state = 'running' and lease_expires_at <= ?))",
                    (job_id, camera_id, now_epoch, now_epoch),
                ).fetchone()
            else:
                row = conn.execute(
                    "select * from motion_trigger_jobs where camera_id = ? and "
                    "((state = 'queued' and available_at <= ?) or "
                    "(state = 'running' and lease_expires_at <= ?)) "
                    "order by created_at, id limit 1",
                    (camera_id, now_epoch, now_epoch),
                ).fetchone()
            if row is None:
                return None
            conn.execute(
                "update motion_trigger_jobs set state = 'running', attempts = attempts + 1, "
                "lease_expires_at = ?, lease_owner = ?, updated_at = ? where id = ?",
                (now_epoch + lease_seconds, lease_owner, now_iso, str(row["id"])),
            )
            return {
                **dict(row),
                "attempts": int(row["attempts"]) + 1,
                "payload": json.loads(str(row["payload_json"])),
            }

    def complete_motion_trigger(self, job_id: str, *, lease_owner: str = "") -> None:
        with self._jobs_lock, self._connect_jobs() as conn:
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
                "where camera_id = ? group by state",
                (camera_id,),
            ).fetchall()
        return {str(row["state"]): int(row["count"]) for row in rows}

    def mark_route_watch_consumed(
        self,
        target_camera_id: str,
        source_event_id: int,
    ) -> None:
        """Persist route admission so restart recovery cannot replay it."""
        with self._jobs_lock, self._connect_jobs() as conn:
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
