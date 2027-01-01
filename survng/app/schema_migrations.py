"""Per-file, forward-only SQLite migrations starting with the v2.1 schema.

Only use this during store initialization. Database recovery and potentially
large data backfills keep their own lifecycle and progress markers.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime, timezone

from . import speech_fts
from .face_capture import crop_schema
from .schema_contracts import (
    MAIN_ANALYSIS_RETIRED_VERSION, SchemaMigrationError, equivalent_sql, missing_indexes,
    validate_decision_links, validate_tables,
)


@dataclass(frozen=True)
class Migration:
    name: str
    # Identifiers and declarations are trusted constants from this module.
    required: tuple[tuple[str, str], ...] = ()
    additions: tuple[tuple[str, str, str], ...] = ()
    sql: tuple[str, ...] = ()

    def checksum(self, database: str, version: int) -> str:
        payload = (database, version, self.name, self.required, self.additions, self.sql)
        return hashlib.sha256(json.dumps(payload, separators=(",", ":")).encode()).hexdigest()

    def apply(self, conn: sqlite3.Connection, database: str) -> None:
        for table, fields in self.required:
            missing = set(fields.split()) - _columns(conn, table)
            if missing:
                raise SchemaMigrationError(
                    f"{database}: {self.name} missing {table} columns {sorted(missing)}"
                )
        for table, column, declaration in self.additions:
            if column not in _columns(conn, table):
                conn.execute(f"alter table {table} add column {column} {declaration}")
        for statement in self.sql:
            # One statement at a time. executescript implicitly commits pending work.
            conn.execute(statement)


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in conn.execute(f"pragma main.table_info({table})")}


def _baseline(*tables: tuple[str, str]) -> Migration:
    return Migration("v2.1 baseline", required=tables)


# Versions are 1-based positions. Only append to these sequences. Required
# columns identify the owning store after its v2.1 bootstrap, not optional
# projections such as semantic embeddings that may be created later.
_CLASSIFIER_HINTS = Migration(
    "complete classifier hints",
    additions=(
        ("object_crop_classes", "hint_class", "text not null default ''"),
        ("object_crop_classes", "hint_score", "real not null default 0"),
    ),
    sql=(
        "create index if not exists object_crop_classes_hint on object_crop_classes(classifier_id) "
        "where hint_class != ''",
    ),
)
# This projection was optional before main v4. Bootstrap its original shape
# for stores where semantic search has never been enabled.
MEDIA_FAILURE_TABLE = """
create table if not exists semantic_media_failures (
    event_id integer not null references events(id) on delete cascade,
    model_fingerprint text not null,
    preprocessing_fingerprint text not null,
    failure_count integer not null default 0,
    last_error text not null default '',
    last_attempt_at real not null,
    next_attempt_at real not null,
    primary key(event_id,model_fingerprint,preprocessing_fingerprint)
)
"""
# Only used when crossing main v3. Its released migration indexes the queue,
# so even a fresh database needs the historical shape until main v7.
_LEGACY_SCENE_ANALYSIS_TABLE = """
create table if not exists scene_analysis_jobs (
    episode_id text primary key references scene_episodes(id) on delete cascade,
    event_id integer not null references events(id) on delete cascade,
    camera_id text not null, event_epoch real not null,
    start_epoch real not null, end_epoch real not null, cursor_epoch real,
    state text not null default 'queued', lease_owner text not null default '',
    lease_expires real not null default 0, retry_at real not null default 0,
    attempts integer not null default 0, last_error text not null default '',
    analyzed_epoch real, coverage_gaps_json text not null default '[]', end_limit_epoch real,
    admission text not null default 'automatic', requested_until real not null default 0,
    request_end_epoch real
)
"""
MEDIA_FAILURE_REVISION = Migration(
    "scope media retries to the failed evidence revision",
    required=(("semantic_media_failures", "event_id model_fingerprint preprocessing_fingerprint "
               "failure_count last_error last_attempt_at next_attempt_at"),),
    additions=(("semantic_media_failures", "evidence_key", "text not null default ''"),),
)
_RECORDING_ISSUES = Migration(
    "retain unresolved recording attachments with their evidence",
    required=(("events", "id"), ("acquired_observations", "id"), ("scene_observations", "id")),
    sql=("""
        CREATE TABLE IF NOT EXISTS recording_attachment_issues (
            event_id INTEGER UNIQUE REFERENCES events(id) ON DELETE CASCADE,
            acquired_id TEXT UNIQUE REFERENCES acquired_observations(id) ON DELETE CASCADE,
            scene_id TEXT UNIQUE REFERENCES scene_observations(id) ON DELETE CASCADE,
            attempted_path TEXT NOT NULL,
            reason TEXT NOT NULL,
            CHECK ((event_id IS NOT NULL) + (acquired_id IS NOT NULL) +
                   (scene_id IS NOT NULL) = 1)
        )
    """,),
)


# Invalidate whole UTC days. A row moved by UPDATE or implicitly displaced
# by REPLACE can affect a different day. SQLite can skip the implicit delete
# trigger when recursive_triggers is off, so capture conflicts beforehand.
_STAMP_DAY = """
    insert into recording_total_days(day,revision)
    values (cast({row}.end_epoch / 86400 as integer), randomblob(16))
    on conflict(day) do update set revision=excluded.revision;
"""
_DISPLACED_DAYS = """
    insert into recording_total_days(day,revision)
    select cast(end_epoch / 86400 as integer), randomblob(16)
    from recordings where (path=new.path or rowid=new.rowid)
      and cast(end_epoch / 86400 as integer) != cast(new.end_epoch / 86400 as integer)
    on conflict(day) do update set revision=excluded.revision;
"""
RECORDING_DAY_TRIGGERS = (
    "create trigger if not exists retention_days_conflict before insert on recordings begin "
    f"{_DISPLACED_DAYS} end",
    "create trigger if not exists retention_days_insert after insert on recordings begin "
    f"{_STAMP_DAY.format(row='new')} end",
    "create trigger if not exists retention_days_move before update on recordings "
    "when old.path is not new.path or old.rowid!=new.rowid or "
    "cast(old.end_epoch / 86400 as integer)!=cast(new.end_epoch / 86400 as integer) begin "
    f"{_DISPLACED_DAYS} {_STAMP_DAY.format(row='old')} end",
    "create trigger if not exists retention_days_update after update on recordings "
    "when old.path is not new.path or old.rowid!=new.rowid or old.size_bytes!=new.size_bytes "
    "or old.camera_id!=new.camera_id or old.source!=new.source "
    "or cast(old.end_epoch / 86400 as integer)!=cast(new.end_epoch / 86400 as integer) begin "
    f"{_STAMP_DAY.format(row='new')} end",
    f"create trigger if not exists retention_days_delete before delete on recordings begin "
    f"{_STAMP_DAY.format(row='old')} end",
)

SEMANTIC_BLOCK_TABLE = "create table if not exists semantic_cache_blocks(block integer primary key, revision blob not null)"

SHADOW_RUN_SCHEMA = (
    "create table if not exists shadow_looks (camera text not null, t real not null, seq integer not null, "
    "stream text not null, status text not null, outcome text not null, source text not null, "
    "width integer not null, height integer not null, light text not null, motion integer not null, "
    "late integer not null, crop integer not null, stretch_id text, detections_json text not null)",
    "create index if not exists shadow_looks_time on shadow_looks(t)",
    "create table if not exists shadow_triggers (camera text not null, t real not null, source text not null, "
    "absorbed integer not null)",
    "create index if not exists shadow_triggers_time on shadow_triggers(t)",
    "create table if not exists shadow_doorbells (camera text not null, t real not null, verdict text not null)",
    "create table if not exists shadow_stretches (id text primary key, camera text not null, incident_id text, "
    "opened_t real not null, closed_t real, last_presence_t real, movement integer not null, "
    "follow_on integer not null, chain_id text not null, end_reason text, would_describe integer, "
    "zone_not_checked integer not null, fact_line text not null, record_json text not null)",
    "create index if not exists shadow_stretches_time on shadow_stretches(opened_t)",
    "create table if not exists shadow_incidents (id text primary key, start_t real not null, closed_t real, "
    "cameras_json text not null, stretches integer not null, follow_ons integer not null)",
    "create index if not exists shadow_incidents_time on shadow_incidents(start_t)",
    "create table if not exists shadow_sounds (t real not null, incident_id text not null, causes_json text not null)",
    "create table if not exists shadow_spot_events (camera text not null, t real not null, event text not null, "
    "fact text, spot_json text not null)",
    "create table if not exists shadow_windows (camera text not null, t real not null, outcome text not null)",
    "create table if not exists shadow_gaps (id integer primary key, camera text not null, start_t real not null, "
    "end_t real, reason text not null)",
    "create table if not exists shadow_ledger (hour integer not null, stage text not null, "
    "count integer not null default 0, seconds real not null default 0, shed integer not null default 0, "
    "failed integer not null default 0, primary key (hour, stage)) without rowid",
    "create table if not exists shadow_state (key text primary key, value text not null)",
    "create table if not exists shadow_reports (day text primary key, written_t real not null, "
    "report_json text not null)",
)

# Every shadow table and the columns its owner reads and writes, so a
# restored or damaged file is refused like any other store's.
SHADOW_RUN_REQUIRED = (
    ("shadow_looks", "camera t seq stream status outcome source width height light motion late crop stretch_id "
     "detections_json"),
    ("shadow_triggers", "camera t source absorbed"),
    ("shadow_doorbells", "camera t verdict"),
    ("shadow_stretches", "id camera incident_id opened_t closed_t last_presence_t movement follow_on chain_id "
     "end_reason would_describe zone_not_checked fact_line record_json"),
    ("shadow_incidents", "id start_t closed_t cameras_json stretches follow_ons"),
    ("shadow_sounds", "t incident_id causes_json"),
    ("shadow_spot_events", "camera t event fact spot_json"),
    ("shadow_windows", "camera t outcome"),
    ("shadow_gaps", "id camera start_t end_t reason"),
    ("shadow_ledger", "hour stage count seconds shed failed"),
    ("shadow_state", "key value"),
    ("shadow_reports", "day written_t report_json"),
)

_SPEECH_FTS = Migration("rebuild and verify transcript search", sql=speech_fts.REPAIR)

# Episodes can outlive the job's triggering event. Preserve gaps, timestamps
# and malformed coverage, and revise each affected incident only once.
_PENDING_ANALYSIS = """
    case when json_valid(coverage_json) then json_extract(coverage_json, '$.reason') end in (
        'recorded analysis queued', 'recorded analysis deferred until viewed',
        'analysis pending', 'active'
    )
"""

MIGRATIONS: dict[str, tuple[Migration, ...]] = {
    "main": (
        _baseline(
            ("events", "id camera_id kind topic message snapshot_path snapshot_size_bytes recording_path "
             "objects_json created_at detection_intent_id evidence_revision scene_media_revision"),
            ("scene_incidents", "id revision start_epoch end_epoch state historical"),
            ("scene_episodes", "id incident_id camera_id start_epoch end_epoch last_activity_epoch "
             "coverage_json boundary_locked"),
            ("scene_event_membership", "event_id episode_id"),
            ("scene_observations", "id event_id episode_id object_id camera_id captured_epoch track_key "
             "object_index payload_json snapshot_path recording_path source_observation_id"),
            ("motion_audits", "id event_id related_event_id decision_id camera_id snapshot_path created_at mode "
             "sensitivity score threshold reason object_detected trigger_count features_json category"),
            ("object_crop_classes", "observation_id classifier_id class_key embedding_created_at "
             "model_fingerprint preprocessing_fingerprint classifier_revision scored_at"),
        ),
        _CLASSIFIER_HINTS,
        Migration(
            "seek recent system review evidence",
            required=(
                ("scene_activity_decisions", "created_at reason"),
                ("scene_analysis_jobs", "attempts end_epoch"),
            ),
            sql=(
                "create index if not exists scene_review_decisions "
                "on scene_activity_decisions(created_at,reason)",
                "create index if not exists scene_review_reclaims "
                "on scene_analysis_jobs(end_epoch) where attempts > 1",
            ),
        ),
        MEDIA_FAILURE_REVISION,
        _RECORDING_ISSUES,
        Migration("track semantic cache block revisions", sql=(
            SEMANTIC_BLOCK_TABLE,
        )),
        Migration("retire recorded scene analysis", sql=(
            "update scene_incidents set revision=revision+1 "
            f"where id in (select incident_id from scene_episodes where {_PENDING_ANALYSIS})",
            "update scene_episodes set coverage_json=json_set(coverage_json, '$.reason', "
            f"'recorded analysis discontinued') where {_PENDING_ANALYSIS}",
            # These two cache invalidation triggers belong to the retained
            # acquired_sample_episodes table. The queue owns its other triggers.
            "drop trigger if exists main.scene_tracking_unlink",
            "drop trigger if exists main.scene_tracking_relink",
            "drop table if exists main.scene_tracking_context",
            "drop table main.scene_analysis_jobs",
            "delete from survng_metadata where key='scene_analysis_retired'",
        )),
        Migration("retire obsolete classifier gallery requests", sql=(
            "delete from event_evidence_outbox where kind='classifier_gallery_updated'",
            "drop index if exists idx_event_classifier_gallery_revision",
            "drop index if exists idx_event_evidence_unpaused",
        )),
        Migration("preserve route evidence and release unestablished admissions", additions=(
            ("events", "evidence_at", "text"),
        ), sql=(
            # A shared target admission cannot say which trigger acquired
            # evidence. Retain that association until its event is retired.
            "create table if not exists route_occurrence_results ("
            "camera_id text not null,occurrence_id text not null,recorded integer not null,"
            "event_id integer not null references events(id) on delete cascade,result_json text not null,"
            "primary key(camera_id,occurrence_id,recorded))",
            "create index if not exists idx_route_occurrence_results_event on route_occurrence_results(event_id)",
            # Read old occurrence payloads on demand, never scan the event
            # history or infer a receipt for an incomplete post-upgrade look.
            "insert or ignore into survng_metadata(key,value) "
            "select 'route_legacy_last_event',coalesce(max(event_id),0) from route_incident_admissions",
            # Keep the jobs-ledger correction durable until its separate
            # transaction commits. Retain the raw events and their samples.
            "create table if not exists route_admission_releases ("
            "event_id integer primary key,origin_camera_id text not null,origin_event_id integer not null,"
            "target_camera_id text not null,watch_id text)",
            "create index if not exists idx_route_releases_watch "
            "on route_admission_releases(target_camera_id,watch_id,event_id)",
            "insert or ignore into route_admission_releases "
            "select a.event_id,a.origin_camera_id,a.origin_event_id,a.target_camera_id,e.detection_intent_id "
            "from route_incident_admissions a join events e on e.id=a.event_id where not exists ("
            "select 1 from scene_event_establishment x join scene_activity_decisions d on d.id=x.decision_id "
            "join scene_event_membership m on m.event_id=x.event_id where x.event_id=a.event_id and d.verdict='supported')",
            "update events set detection_intent_id=null where id in (select event_id from route_admission_releases)",
            "update event_evidence_outbox set publication_done=1 where kind='evidence_updated' "
            "and event_id in (select event_id from route_admission_releases) "
            "and json_valid(payload_json) and json_extract(payload_json,'$.reason')='incident_admitted'",
            "delete from route_incident_admissions where event_id in (select event_id from route_admission_releases)",
        )),
    ),
    "jobs": (_baseline(
        ("detection_jobs", "id camera_id dedupe_key payload_json state attempts available_at "
         "lease_expires_at lease_owner event_id last_error created_at updated_at"),
        ("motion_trigger_jobs", "id camera_id payload_json state attempts available_at lease_expires_at "
         "lease_owner last_error created_at updated_at"),
        ("route_watch_consumptions", "target_camera_id source_event_id consumed_at"),
    ), Migration("schedule route checks by watch and sampled interval",
        additions=(
            ("detection_jobs", "route_watch_id", "text"),
            ("detection_jobs", "route_policy", "text"),
            ("detection_jobs", "requested_from", "real"),
            ("detection_jobs", "requested_to", "real"),
            ("detection_jobs", "sampled_from", "real"),
            ("detection_jobs", "sampled_to", "real"),
            ("detection_jobs", "released_at", "real"),
        ),
        sql=(
            # Existing checks retain ordering, but a legacy plan cannot prove coverage.
            "update detection_jobs set route_watch_id=json_extract(payload_json, '$.qualification.detection_intent_id') "
            "where state in ('queued','running') and json_valid(payload_json) "
            "and json_extract(payload_json, '$.existing_event_id') is null "
            "and json_extract(payload_json, '$.qualification.detection_intent_id') glob 'route:*'",
            "create index if not exists idx_detection_jobs_watch on detection_jobs("
            "camera_id,route_watch_id,coalesce(lease_expires_at,released_at)) "
            "where route_watch_id is not null",
            "create index if not exists idx_motion_trigger_receipts on motion_trigger_jobs(updated_at) "
            "where state='completed'",
        ),
    ), Migration("recover failed motion audits and bound route redelivery", additions=(
        ("detection_jobs", "audit_ack_attempt", "integer"),
        ("detection_jobs", "redelivery_deadline", "real"),
    ), sql=(
        # Negative one cannot be an attempt. It asks the main database to
        # correct a pre-upgrade provisional negative, without changing leases.
        "update detection_jobs set audit_ack_attempt=-1 where state in ('queued','running') "
        "and json_valid(payload_json) "
        "and json_type(payload_json,'$.completion_context.decision_id') is 'text' "
        "and json_type(payload_json,'$.completion_context.event_at') is 'text' "
        "and json_type(payload_json,'$.completion_context.result') is 'object'",
    ))),
    "recordings": (_baseline(
        ("recordings", "path camera_id source name size_bytes modified_at start_epoch duration_seconds "
         "end_epoch playable health_error validated stream_fingerprint fingerprint_checked "
         "playback_duration_seconds location_id"),
        ("recording_index_metadata", "key value"),
    ), Migration("track recording total revisions by day", sql=(
        "create table if not exists recording_total_days(day integer primary key, revision blob not null)",
        *RECORDING_DAY_TRIGGERS,
    ))),
    "exports": (_baseline(
        ("media_exports", "id kind camera_id source start_epoch end_epoch options_json status phase progress "
         "output_path output_name size_bytes error created_at started_at finished_at expires_at "
         "cancel_requested protected label origin"),
    ),),
    "ema": (_baseline(("ema_route_candidates", "camera_id captured_at payload_json created_at")),),
    "volume_identity": (
        _baseline(("volume_identity", "root token external")),
        Migration("track historical media verification", additions=(
            ("volume_identity", "history_verified", "integer not null default 0"),
        )),
    ),
    "face": (_baseline(
        ("face_captures", "id event_id camera_id track offset_seconds captured_epoch box_json landmarks_json "
         "detector confidence norm embedding embedding_model crop_path capture_version created_at "
         "group_id assignment frame_width frame_height"),
        ("face_capture_events", "event_id camera_id event_epoch capture_version state attempts faces "
         "candidates moment_source sub_frames main_frames seconds error updated_at"),
    ), Migration(
        "retain interrupted face crop deletions",
        # Never adopt pre-existing, unverified values as deletion authority.
        sql=("alter table face_captures add column crop_witness text not null default ''",
             crop_schema.JOURNAL, *crop_schema.CREATE_INDEXES),
    )),
    "speech": (_baseline(
        ("speech_segments", "id camera_id started_at ended_at peak_probability status text language "
         "score model device reason created_at updated_at content_expired voiced_dbfs noise_dbfs "
         "conversation_id chunk_index conversation_final conversation_interrupted transcript_in_conversation"),
    ), _SPEECH_FTS),
    # The shadow run's own file (clean-slate incident design, step 1).
    "shadow": (Migration("shadow run step 1", sql=SHADOW_RUN_SCHEMA),),
    "telemetry": (_baseline(
        ("camera_metric_buckets", "camera_id sampled_at resolution_minutes expected available live_fps "
         "main_fps capture_interruptions ema_frames_sampled ema_frames_superseded ema_credible_episodes "
         "object_checks_admitted object_checks_completed object_check_failures tracking_requested "
         "tracking_delayed tracking_skipped"),
        ("system_metric_buckets", "sampled_at resolution_minutes cpu_load_percent memory_used_percent "
         "application_rss_bytes worker_rss_bytes inference_ms detection_fps detector_requests detector_failures"),
    ), Migration("hourly database file sizes", sql=(
        "create table database_file_sizes (hour integer not null, domain text not null, "
        "size_bytes integer not null, primary key(hour, domain)) without rowid",
    ))),
}


# Only these columns may be absent *before* v2.1's bootstrap. The baseline
# receipt requires every column in the catalog after bootstrap succeeds.
_BOOTSTRAP_ADDITIONS = {
    "events": "detection_intent_id evidence_revision scene_media_revision",
    "scene_observations": "source_observation_id",
    "face_captures": "group_id assignment frame_width frame_height",
    "speech_segments": "content_expired voiced_dbfs noise_dbfs conversation_id chunk_index "
                       "conversation_final conversation_interrupted transcript_in_conversation",
    "camera_metric_buckets": "expected",
    "system_metric_buckets": "detection_fps",
}


# The pre-v3 bucket rebuild copies each table through this scratch name. An
# older build created it in autocommit and filled it in a later transaction.
_BUCKET_SCRATCH = {
    "system_metric_buckets_v3": ["resolution_minutes", "sampled_at"],
    "camera_metric_buckets_v3": ["resolution_minutes", "camera_id", "sampled_at"],
}


# Comments, the four quoted forms and bare words of stored schema SQL. SQLite
# can read any quoted form as an identifier, so each counts by its content.
_SQL_WORD = re.compile(
    r"""--[^\n]*|/\*.*?(?:\*/|\Z)"""
    r"""|'((?:[^']|'')*)'|"((?:[^"]|"")*)"|`((?:[^`]|``)*)`|\[([^\]]*)\]"""
    r"""|((?:[\w$]|[^\x00-\x7f])+)""",
    re.DOTALL,
)


def _sql_words(sql: str) -> set[str]:
    return {word for match in _SQL_WORD.finditer(sql) for word in match.groups() if word}


def abandoned_bucket_scratch(conn: sqlite3.Connection) -> list[str]:
    """Return the scratch tables an interrupted pre-v3 upgrade left behind.

    Only an empty table with the rebuild's own key is recognized, and only
    when no other schema object uses or mentions its name. Any other use of a
    scratch name may hold data or belong to another owner, so it stops the
    upgrade. Never reuse a name based only on its suffix.
    """
    objects = [
        (str(kind), str(name), str(table).lower(), _sql_words(str(sql or "").lower()))
        for kind, name, table, sql in conn.execute("select type, name, tbl_name, sql from main.sqlite_schema")
    ]
    abandoned = []
    for scratch, expected in _BUCKET_SCRATCH.items():
        # An index or trigger on the table, including the automatic index of
        # a rowid table, shares its tbl_name. A view, a trigger elsewhere or a
        # foreign key names it in its definition. A longer name, other text
        # or a comment that merely contains this name is unrelated.
        uses = [
            (kind, name) for kind, name, table, words in objects
            if scratch in (name.lower(), table) or scratch in words
        ]
        if not uses:
            continue
        owned = uses == [("table", scratch)]
        if owned:
            key = sorted(
                (int(row[5]), str(row[1]))
                for row in conn.execute(f"pragma main.table_info({scratch})") if row[5]
            )
            owned = (
                [column for _, column in key] == expected
                and conn.execute(f"select 1 from main.{scratch} limit 1").fetchone() is None
            )
        if not owned:
            raise SchemaMigrationError("telemetry: bucket migration scratch name already in use")
        abandoned.append(scratch)
    return abandoned


def _validate_existing_tables(
    conn: sqlite3.Connection, database: str, tables: set[str], legacy: int,
) -> None:
    if database == "telemetry" and legacy < 3:
        abandoned_bucket_scratch(conn)
    # CREATE TABLE IF NOT EXISTS cannot fix a name collision. Check existing
    # tables before index creation, legacy cleanup or interrupted-job recovery.
    # Absent tables are safe for the store's normal first-use bootstrap.
    for table, fields in MIGRATIONS[database][0].required:
        if table not in tables:
            continue
        required = set(fields.split())
        if database == "telemetry" and legacy < 3:
            # The pre-v3 path rebuilds typed buckets from the available metrics.
            required &= {"sampled_at", "camera_id", "resolution_minutes"}
        elif database != "telemetry" or (table == "system_metric_buckets" and legacy < 4):
            required.difference_update(_BOOTSTRAP_ADDITIONS.get(table, "").split())
        missing = required - _columns(conn, table)
        if missing:
            raise SchemaMigrationError(f"{database}: v2.1 missing {table} columns {sorted(missing)}")


# Supplemental physical requirements for tables created by SQL rather than
# declared via Migration.required/additions. Never rewrite a released checksum.
_ADOPTED_REQUIREMENTS = {
    ("main", 1): (
        ("media_deletion_claims", "path role claimed_at"),
        ("scene_activity_decisions", "id sample_ids_json"),
        ("scene_event_establishment", "event_id decision_id"),
        ("scene_activity_admissions", "decision_id event_id episode_id created_at"),
        ("scene_candidate_jobs", "id camera_id state seed_sample_ids_json decision_id updated_at"),
        ("scene_candidate_seeds", "sample_id candidate_id"),
        ("scene_candidate_admissions", "candidate_id generation decision_id event_id"),
        ("acquired_sample_events", "sample_id event_id"),
        ("acquired_sample_episodes", "sample_id episode_id"),
        ("scene_decision_samples", "decision_id sample_id"),
        ("acquired_samples", "id camera_id captured_epoch status snapshot_path recording_path"),
        ("acquired_sample_observations", "sample_id observation_id"),
        ("survng_metadata", "key value"),
    ),
    ("main", 5): (("recording_attachment_issues", "event_id acquired_id scene_id attempted_path reason"),),
    ("main", 6): (("semantic_cache_blocks", "block revision"),),
    ("main", 9): (
        ("route_admission_releases", "event_id origin_camera_id origin_event_id target_camera_id watch_id"),
        ("route_occurrence_results", "camera_id occurrence_id recorded event_id result_json"),
    ),
    ("recordings", 2): (("recording_total_days", "day revision"),),
    ("face", 2): (("face_captures", "crop_witness"), ("face_crop_deletions", "crop_path witness attempts")),
    ("speech", 1): (("speech_metadata", "key value"),),
    ("telemetry", 1): (("telemetry_metadata", "key value"),),
    ("telemetry", 2): (("database_file_sizes", "hour domain size_bytes"),),
    ("shadow", 1): SHADOW_RUN_REQUIRED,
}

# Two supported independent restores can lose optional, additive fields.
# Validate all other physical requirements before allowing either repair.
_OWNER_REPAIRS = {
    "main": _CLASSIFIER_HINTS,
    "face": Migration("complete face frame dimensions", additions=(
        ("face_captures", "frame_width", "integer"),
        ("face_captures", "frame_height", "integer"),
    )),
}


class _IncompleteRestore(SchemaMigrationError):
    """Only a store owner can complete an explicitly supported restore."""


def _validate_applied_schema(conn: sqlite3.Connection, database: str, version: int) -> None:
    required: dict[str, set[str]] = {}
    for number, step in enumerate(MIGRATIONS[database][:version], 1):
        extra = _ADOPTED_REQUIREMENTS.get((database, number), ())
        for table, fields in step.required + extra:
            required.setdefault(table, set()).update(fields.split())
        for table, column, _ in step.additions:
            required.setdefault(table, set()).add(column)
    if database == "main" and version >= MAIN_ANALYSIS_RETIRED_VERSION:
        required.pop("scene_analysis_jobs", None)
    missing: set[tuple[str, str]] = set()
    for table, columns in required.items():
        if not _has_table(conn, table):
            raise SchemaMigrationError(f"{database}: missing table {table}")
        missing.update((table, field) for field in columns - _columns(conn, table))
    validate_tables(conn, database)
    absent = missing_indexes(conn, database, version)
    if database == "main":
        validate_decision_links(conn, version)
    if missing:
        repair = _OWNER_REPAIRS.get(database)
        message = f"{database}: missing required columns {sorted(missing)}"
        if repair and missing <= {(table, field) for table, field, _ in repair.additions}:
            raise _IncompleteRestore(message)
        raise SchemaMigrationError(message)
    if database == "face" and version >= 2:
        crop_schema.validate(conn)
    if database == "telemetry" and version >= 2:
        _validate_size_history(conn)
    if database == "main" and version >= 6:
        _validate_revision_table(conn, "semantic_cache_blocks", "block")
    if database == "recordings" and version >= 2:
        _validate_revision_table(conn, "recording_total_days", "day")
        triggers = dict(conn.execute(
            "select name,sql from main.sqlite_schema where type='trigger' and tbl_name='recordings'"
        ))
        for ddl in RECORDING_DAY_TRIGGERS:
            expected = ddl.replace("create trigger if not exists", "CREATE TRIGGER")
            if not any(equivalent_sql(sql, expected) for sql in triggers.values()):
                raise SchemaMigrationError("recordings: invalid retention revision triggers")
    if absent:
        raise _IncompleteRestore(f"{database}: missing indexes {absent}")


def _validate_size_history(conn: sqlite3.Connection) -> None:
    # Restoring columns in another order is safe. The conflict target and
    # key order must still support one sample per domain and bounded range reads.
    columns = {
        row[1]: (row[2].lower(), row[3], row[5], row[6])
        for row in conn.execute("pragma main.table_xinfo(database_file_sizes)")
    }
    expected = {
        "hour": ("integer", 1, 1, 0),
        "domain": ("text", 1, 2, 0),
        "size_bytes": ("integer", 1, 0, 0),
    }
    unique = [
        row for row in conn.execute("pragma main.index_list(database_file_sizes)") if row[2]
    ]
    if columns != expected or len(unique) != 1 or unique[0][3] != "pk":
        raise SchemaMigrationError("telemetry: invalid database_file_sizes columns or primary key")
    keys = conn.execute(
        "select name, desc, coll from pragma_index_xinfo(?) where key order by seqno", (unique[0][1],),
    )
    if [(name, desc, str(coll).upper()) for name, desc, coll in keys] != [
        ("hour", 0, "BINARY"), ("domain", 0, "BINARY"),
    ]:
        raise SchemaMigrationError("telemetry: invalid database_file_sizes key order or collation")


def _validate_revision_table(conn: sqlite3.Connection, table: str, key: str) -> None:
    # A text key misses integer lookups. A non-unique key breaks upserts.
    # Require our own layout, including INTEGER PRIMARY KEY rowid semantics.
    row = conn.execute(
        "select sql from main.sqlite_schema where type='table' and name=?", (table,),
    ).fetchone()
    expected = f"create table {table}({key} integer primary key, revision blob not null)"
    if not row or not equivalent_sql(str(row[0]), expected) or conn.execute(
        f"pragma main.index_list({table})"
    ).fetchone():
        raise SchemaMigrationError(f"incompatible revision table: {table}")


def ensure_standalone_blocks(conn: sqlite3.Connection) -> None:
    """Use the v6 table for a projection without stamping the main store."""
    if conn.execute("pragma main.user_version").fetchone()[0]:
        raise SchemaMigrationError("only the event store can upgrade a versioned projection")
    conn.execute(SEMANTIC_BLOCK_TABLE)
    _validate_revision_table(conn, "semantic_cache_blocks", "block")


def preflight_owner_schema(conn: sqlite3.Connection, database: str) -> None:
    """Complete a supported partial restore before normal setup and recovery."""
    try:
        preflight_schema(conn, database)
    except _IncompleteRestore:
        conn.execute("begin immediate")
        try:
            try:
                preflight_schema(conn, database)
            except _IncompleteRestore:
                _OWNER_REPAIRS[database].apply(conn, database)
                version = conn.execute("pragma user_version").fetchone()[0]
                if database == "main" and version >= 3:
                    # Only missing indexes can reach this point. Never replace
                    # an existing object or alter the original receipts.
                    decisions, reclaims = MIGRATIONS["main"][2].sql
                    conn.execute(decisions)
                    if version < MAIN_ANALYSIS_RETIRED_VERSION:
                        conn.execute(reclaims)
                preflight_schema(conn, database)
            conn.commit()
        except BaseException:
            conn.rollback()
            raise


def _has_table(conn: sqlite3.Connection, table: str) -> bool:
    return conn.execute(
        "select 1 from sqlite_master where type='table' and name=?", (table,)
    ).fetchone() is not None


def _validate_recording_issues(conn: sqlite3.Connection) -> None:
    # IF NOT EXISTS must not adopt an unrelated table or view. SQLite exposes
    # no CHECK catalog. Compare this fixed definition, including its one-owner
    # constraint, ignoring whitespace, case and the omitted IF NOT EXISTS.
    row = conn.execute(
        "select type, sql from main.sqlite_master where name='recording_attachment_issues' "
        "collate nocase and type in ('table', 'view', 'index')"
    ).fetchone()
    if row is None:
        return  # First install. A stamped v5 also checks _ADOPTED_REQUIREMENTS.
    expected = _RECORDING_ISSUES.sql[0].replace(" IF NOT EXISTS", "")
    if row[0] != "table" or re.findall(r"\w+|\S", row[1].lower()) != re.findall(r"\w+|\S", expected.lower()):
        raise SchemaMigrationError("main: incompatible recording_attachment_issues definition")
    for table, _ in _RECORDING_ISSUES.required:
        columns = conn.execute(f"pragma main.table_info({table})").fetchall()
        if columns and [col[1] for col in columns if col[5]] != ["id"]:
            raise SchemaMigrationError(f"main: invalid recording_attachment_issues parent key {table}.id")


def preflight_schema(
    conn: sqlite3.Connection, database: str, *, projection: bool = False,
) -> int:
    """Read-only compatibility check before any bootstrap or restart writes."""
    # A concurrent opener may commit the receipt and header together. Read
    # both in a single snapshot even when called before a store's first DDL.
    if conn.in_transaction:
        return _read_history(conn, database, projection)
    conn.execute("begin")
    try:
        return _read_history(conn, database, projection)
    finally:
        conn.rollback()


def _read_history(conn: sqlite3.Connection, database: str, projection: bool) -> int:
    steps = MIGRATIONS[database]
    legacy = 0
    header = conn.execute("pragma user_version").fetchone()[0]
    if header > len(steps):
        raise SchemaMigrationError(f"{database}: newer schema version {header}, upgrade SurvNG")
    if database == "main":
        _validate_recording_issues(conn)
    if database == "speech":
        conflict = speech_fts.conflict(conn)
        if conflict:
            raise SchemaMigrationError(f"speech: incompatible {conflict} definition")
    if database in ("speech", "telemetry"):
        # These are v2.1's original, independent metadata versions.
        metadata = f"{database}_metadata"
        if _has_table(conn, metadata):
            missing = {"key", "value"} - _columns(conn, metadata)
            if missing:
                raise SchemaMigrationError(f"{database}: missing {metadata} columns {sorted(missing)}")
            row = conn.execute(
                f"select value from {metadata} where key='schema_version'"
            ).fetchone()
            if row is not None:
                try:
                    legacy = int(row[0])
                except (ValueError, TypeError) as exc:
                    raise SchemaMigrationError(f"{database}: invalid legacy schema version") from exc
                if legacy > 4:
                    raise SchemaMigrationError(f"{database}: newer legacy schema version {legacy}")
    if not _has_table(conn, "schema_migrations"):
        if header:
            raise SchemaMigrationError(f"{database}: missing migration history")
        # Do not run a store's CREATE/UPDATE statements against an unrelated
        # SQLite file. A projection or metadata table may be the first table
        # created during a v2.1 bootstrap interrupted before adoption.
        tables = {row[0] for row in conn.execute(
            "select name from sqlite_master where type='table' and name not glob 'sqlite_*'"
        )}
        anchors = {table for table, _ in steps[0].required}
        if database == "main":
            anchors.update(("appearance_embeddings", "appearance_backfill_jobs", "semantic_embeddings"))
        if database in ("speech", "telemetry"):
            anchors.add(f"{database}_metadata")
        if tables and anchors and tables.isdisjoint(anchors):
            raise SchemaMigrationError(f"{database}: unrecognized v2.1 database")
        # Offline projection tools may open a minimal events table. They
        # cannot adopt the main store or issue migration receipts.
        if not (projection and database == "main"):
            _validate_existing_tables(conn, database, tables, legacy)
            validate_tables(conn, database)
            missing_indexes(conn, database, 0)
            if database == "main":
                validate_decision_links(conn, 0)
        return 0
    receipt = {"version", "database_name", "name", "checksum", "applied_at", "duration_ms"}
    missing = receipt - _columns(conn, "schema_migrations")
    if missing:
        raise SchemaMigrationError(f"{database}: missing schema_migrations columns {sorted(missing)}")
    count = 0
    for row in conn.execute(
        "select version, database_name, name, checksum from schema_migrations order by version"
    ):
        version, owner, name, checksum = row
        if owner != database:
            raise SchemaMigrationError(f"{database}: migration history belongs to {owner}")
        if version != count + 1:
            raise SchemaMigrationError(f"{database}: non-contiguous migration history at {version}")
        if version > len(steps):
            raise SchemaMigrationError(f"{database}: newer schema version {version}, upgrade SurvNG")
        step = steps[count]
        if name != step.name or checksum != step.checksum(database, version):
            raise SchemaMigrationError(f"{database}: migration {version} checksum or name mismatch")
        count = version
    if not count or count != header:
        raise SchemaMigrationError(f"{database}: migration history does not match user_version")
    _validate_applied_schema(conn, database, count)
    if database in ("speech", "telemetry") and legacy != 4:
        raise SchemaMigrationError(f"{database}: missing or incompatible legacy schema version")
    return count


def migrate_schema(conn: sqlite3.Connection, database: str) -> None:
    """Validate and adopt v2.1, then commit each new step together with its receipt."""
    if conn.in_transaction:
        raise SchemaMigrationError(f"{database}: migration requires an idle connection")
    steps = MIGRATIONS[database]
    version = preflight_schema(conn, database)
    while version < len(steps):
        conn.execute("begin immediate")
        try:
            # A different opener may have finished while this one waited.
            version = preflight_schema(conn, database)
            if version == len(steps):
                conn.commit()
                return
            if not version:
                conn.execute(
                    "create table schema_migrations (version integer primary key, "
                    "database_name text not null, name text not null, checksum text not null, "
                    "applied_at text not null, duration_ms real not null)"
                )
            step = steps[version]
            started = time.monotonic()
            if database == "main" and version == 2:
                conn.execute(_LEGACY_SCENE_ANALYSIS_TABLE)
            step.apply(conn, database)
            if step is _SPEECH_FTS:
                speech_fts.install_update_trigger(conn)
            version += 1
            conn.execute(
                "insert into schema_migrations "
                "(version, database_name, name, checksum, applied_at, duration_ms) "
                "values (?, ?, ?, ?, ?, ?)",
                (version, database, step.name, step.checksum(database, version),
                 datetime.now(timezone.utc).isoformat(), (time.monotonic() - started) * 1000),
            )
            conn.execute(f"pragma user_version = {version}")
            # A step must satisfy the same contract on adoption as on restart.
            preflight_schema(conn, database)
            if step is _RECORDING_ISSUES:
                # An interrupted bootstrap may already have this table and
                # data. Check only its links, once, before committing the receipt.
                if conn.execute("pragma main.foreign_key_check(recording_attachment_issues)").fetchone():
                    raise SchemaMigrationError("main: orphaned recording_attachment_issues")
            conn.commit()
        except BaseException:
            conn.rollback()
            raise


def _restore_speech_index(conn: sqlite3.Connection, *, disable: bool) -> None:
    conn.execute("begin immediate")
    try:
        preflight_schema(conn, "speech")
        if disable:
            for statement in speech_fts.DISABLE:
                conn.execute(statement)
        elif not speech_fts.verify_and_upgrade(conn):
            _SPEECH_FTS.apply(conn, "speech")
            speech_fts.install_update_trigger(conn)
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def migrate_speech_schema(conn: sqlite3.Connection, previous_version: int) -> bool:
    """Adopt once and verify a restored index without replaying its receipt."""
    try:
        migrate_schema(conn, "speech")
        if previous_version >= 2:
            _restore_speech_index(conn, disable=False)
        return True
    except sqlite3.OperationalError as error:
        if str(error).lower() != "no such module: fts5":
            raise
        # Leave v1 at v1 and v2 at v2. Missing triggers signal an index
        # needing repair when FTS5 returns, even after offline writes.
        _restore_speech_index(conn, disable=True)
        return False
