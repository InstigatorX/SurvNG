"""Physical SQLite contracts that cannot be inferred from migration receipts.

These checks are metadata-only. Store owners run them before bootstrap and
on the same transaction as each new receipt. Keep released checksums stable.
"""
from __future__ import annotations

from dataclasses import dataclass
import re
import sqlite3


class SchemaMigrationError(sqlite3.DatabaseError):
    """The database cannot safely be opened by this build."""


@dataclass(frozen=True)
class Table:
    # An ON CONFLICT target may also be backed by a non-partial UNIQUE
    # index. Rowid users need the actual INTEGER PRIMARY KEY alias.
    key: str
    text: str = ""
    integer: str = ""
    real: str = ""
    blob: str = ""
    rowid: bool = False


_METADATA = Table("key", "key value")
_HISTORY = Table("version", "database_name name checksum applied_at", "version", "duration_ms", rowid=True)
_TABLES = {
    "volume_identity": {
        "volume_identity": Table("root", "root token", "external history_verified"),
    },
    "recordings": {
        "recording_index_metadata": _METADATA,
        "recordings": Table(
            "path", "path camera_id source name health_error stream_fingerprint location_id",
            "size_bytes playable validated fingerprint_checked",
            "modified_at start_epoch duration_seconds end_epoch playback_duration_seconds",
        ),
    },
    "main": {
        "survng_metadata": _METADATA,
        "media_deletion_claims": Table("path", "path role claimed_at"),
        "events": Table(
            "id", "camera_id kind topic message snapshot_path recording_path objects_json created_at detection_intent_id",
            "id snapshot_size_bytes evidence_revision scene_media_revision", rowid=True,
        ),
        "motion_audits": Table(
            "id", "decision_id camera_id snapshot_path created_at mode sensitivity reason features_json category",
            "id event_id related_event_id object_detected trigger_count", "score threshold", rowid=True,
        ),
        "scene_incidents": Table("id", "id state", "revision historical", "start_epoch end_epoch"),
        "scene_episodes": Table("id", "id incident_id camera_id coverage_json", "boundary_locked",
                                "start_epoch end_epoch last_activity_epoch"),
        "scene_event_membership": Table("event_id", "episode_id", "event_id"),
        "scene_observations": Table(
            "id", "id episode_id object_id camera_id track_key payload_json snapshot_path recording_path "
            "source_observation_id", "event_id object_index", "captured_epoch",
        ),
        "acquired_observations": Table("id", "id camera_id payload_json snapshot_path recording_path", "", "captured_epoch"),
        "object_crop_classes": Table(
            "observation_id classifier_id", "observation_id class_key embedding_created_at model_fingerprint "
            "preprocessing_fingerprint scored_at hint_class", "classifier_id classifier_revision", "hint_score",
        ),
        "scene_activity_decisions": Table("id", "id camera_id sample_ids_json verdict reason policy_version evidence_json",
                                          "", "activity_epoch created_at"),
        "scene_activity_admissions": Table("decision_id", "decision_id episode_id", "event_id", "created_at"),
        "scene_event_establishment": Table("event_id", "decision_id", "event_id", rowid=True),
        "scene_candidate_jobs": Table("id", "id camera_id state seed_sample_ids_json decision_id", "", "updated_at"),
        "scene_candidate_admissions": Table("candidate_id generation", "candidate_id decision_id", "generation event_id"),
        "scene_candidate_seeds": Table("sample_id", "sample_id candidate_id"),
        "acquired_sample_events": Table("sample_id event_id", "sample_id", "event_id"),
        "acquired_sample_episodes": Table("sample_id episode_id", "sample_id episode_id"),
        "scene_decision_samples": Table("decision_id sample_id", "decision_id sample_id"),
        "acquired_samples": Table("id", "id camera_id source status metadata_json snapshot_path recording_path",
                                  "", "captured_epoch created_at"),
        "acquired_sample_observations": Table("sample_id observation_id", "sample_id observation_id"),
        "scene_analysis_jobs": Table("episode_id", "episode_id", "attempts", "end_epoch"),
        "semantic_media_failures": Table(
            "event_id model_fingerprint preprocessing_fingerprint",
            "model_fingerprint preprocessing_fingerprint last_error evidence_key", "event_id failure_count",
            "last_attempt_at next_attempt_at",
        ),
    },
    "jobs": {
        "detection_jobs": Table("id", "id camera_id dedupe_key payload_json state lease_owner last_error created_at "
                                "updated_at", "attempts event_id", "available_at lease_expires_at"),
        "motion_trigger_jobs": Table("id", "id camera_id payload_json state lease_owner last_error created_at updated_at",
                                     "attempts", "available_at lease_expires_at"),
        "route_watch_consumptions": Table("target_camera_id source_event_id", "target_camera_id consumed_at",
                                           "source_event_id"),
    },
    "speech": {
        "speech_metadata": _METADATA,
        "speech_segments": Table(
            "id", "camera_id status text language model device reason conversation_id",
            "id content_expired chunk_index conversation_final conversation_interrupted transcript_in_conversation",
            "started_at ended_at peak_probability score created_at updated_at voiced_dbfs noise_dbfs", rowid=True,
        ),
    },
    "face": {
        "face_captures": Table(
            "id", "camera_id box_json landmarks_json detector embedding_model crop_path created_at assignment",
            "id event_id track capture_version group_id frame_width frame_height", "offset_seconds captured_epoch "
            "confidence norm", "embedding", rowid=True,
        ),
        "face_capture_events": Table(
            "event_id", "camera_id state moment_source error updated_at", "event_id capture_version attempts "
            "faces candidates sub_frames main_frames", "event_epoch seconds",
        ),
    },
    "telemetry": {
        "telemetry_metadata": _METADATA,
        "camera_metric_buckets": Table(
            "resolution_minutes camera_id sampled_at", "sampled_at camera_id", "resolution_minutes capture_interruptions "
            "ema_frames_sampled ema_frames_superseded ema_credible_episodes object_checks_admitted object_checks_completed "
            "object_check_failures tracking_requested tracking_delayed tracking_skipped", "expected available live_fps main_fps",
        ),
        "system_metric_buckets": Table(
            "resolution_minutes sampled_at", "sampled_at", "resolution_minutes application_rss_bytes worker_rss_bytes "
            "detector_requests detector_failures", "cpu_load_percent memory_used_percent inference_ms detection_fps",
        ),
    },
    "exports": {
        "media_exports": Table(
            "id", "id kind camera_id source options_json status phase output_path output_name error created_at started_at "
            "finished_at expires_at label origin", "size_bytes cancel_requested protected", "start_epoch end_epoch progress",
        ),
    },
    "ema": {
        "ema_route_candidates": Table("camera_id captured_at", "camera_id payload_json created_at", "", "captured_at"),
    },
    # The shadow run's own file. Keys back its upserts (ON CONFLICT) and its
    # gap ids (rowid); the other tables are append-only logs.
    "shadow": {
        "shadow_stretches": Table(
            "id", "id camera incident_id chain_id end_reason fact_line record_json",
            "movement follow_on would_describe zone_not_checked", "opened_t closed_t last_presence_t",
        ),
        "shadow_incidents": Table("id", "id cameras_json", "stretches follow_ons", "start_t closed_t"),
        "shadow_gaps": Table("id", "camera reason", "id", "start_t end_t", rowid=True),
        "shadow_ledger": Table("hour stage", "stage", "hour count shed failed", "seconds"),
        "shadow_state": _METADATA,
        "shadow_reports": Table("day", "day report_json", "", "written_t"),
        "shadow_pictures": Table(
            "stretch_id key", "stretch_id camera slot key reason source light detections_json path",
            "id seq width height bytes", "t written_t",
        ),
        "shadow_verdicts": Table("pair_key", "pair_key verdict note", "", "updated_t"),
    },
    # Incident records. Keys back their upserts (ON CONFLICT); the mark is the
    # owner's and is never written by an upsert.
    "records": {
        "record_incidents": Table(
            "id", "id follow_on_of state cameras_json kinds_json mark",
            "movement cover_picture_id last_sound_n presses revision", "start_t end_t marked_t updated_t",
        ),
        "record_stretches": Table(
            "id", "id incident_id camera state kinds_json start_facts_json end_facts_json zones_json fact_line "
            "flags_json", "presses follow_on", "start_t end_t",
        ),
        "record_pictures": Table(
            "id", "stretch_id incident_id camera role light path detections_json kept_path",
            "id n width height", "t", rowid=True,
        ),
        "record_sounds": Table("incident_id n", "incident_id causes_json", "n", "t"),
        "record_keep_spans": Table("incident_id camera start_t", "incident_id camera why", "", "start_t end_t"),
        "record_gaps": Table("camera start_t", "camera reason", "", "start_t end_t"),
        "record_staying": Table("camera kind start_t", "camera kind", "", "start_t end_t"),
        "record_state": _METADATA,
    },
}


# The acquisition and admission writers use positional INSERTs. Retention
# treats missing references as permission to expire a sample or a decision.
_POSITIONAL_LINKS: dict[str, tuple[str, dict[str, str]]] = {
    "scene_activity_decisions": ("id camera_id sample_ids_json verdict activity_epoch reason policy_version "
                                 "evidence_json created_at", {}),
    "acquired_samples": ("id camera_id captured_epoch source status metadata_json snapshot_path recording_path created_at",
                         {}),
    "acquired_observations": ("id camera_id captured_epoch payload_json snapshot_path recording_path", {}),
    "acquired_sample_observations": ("sample_id observation_id",
                                     {"sample_id": "acquired_samples", "observation_id": "acquired_observations"}),
    "acquired_sample_events": ("sample_id event_id", {"sample_id": "acquired_samples"}),
    "acquired_sample_episodes": ("sample_id episode_id", {"sample_id": "acquired_samples", "episode_id": "scene_episodes"}),
    "scene_candidate_seeds": ("sample_id candidate_id",
                              {"sample_id": "acquired_samples", "candidate_id": "scene_candidate_jobs"}),
    "scene_activity_admissions": ("decision_id event_id episode_id created_at", {"decision_id": "scene_activity_decisions"}),
    "scene_candidate_admissions": ("candidate_id generation decision_id event_id",
                                   {"candidate_id": "scene_candidate_jobs", "decision_id": "scene_activity_decisions",
                                    "event_id": "events"}),
    "scene_event_establishment": ("event_id decision_id", {"event_id": "events", "decision_id": "scene_activity_decisions"}),
}


def _affinity(declaration: str) -> str:
    declared = declaration.upper()
    if "INT" in declared:
        return "integer"
    if any(t in declared for t in ("TEXT", "CHAR", "CLOB")):
        return "text"
    if "BLOB" in declared or not declared:
        return "blob"
    if any(t in declared for t in ("REAL", "FLOA", "DOUB")):
        return "real"
    return "numeric"


def _index_key(conn: sqlite3.Connection, name: str, *, ordered: bool = True) -> tuple[str, ...] | None:
    # Exclude the implicit rowid and auxiliary WITHOUT ROWID columns.
    rows = conn.execute("select name, desc, coll from pragma_index_xinfo(?, 'main') where key order by seqno", (name,))
    key = []
    for column, descending, collation in rows:
        if column is None or (ordered and descending) or collation.upper() != "BINARY":
            return None
        key.append(column.lower())
    return tuple(key)


def _legacy_motion_occurrence_index(
    conn: sqlite3.Connection, name: str, column: sqlite3.Row | tuple | None, table_sql: str,
) -> bool:
    # The current writer omits occurrence_id. In the legacy layout, new rows
    # get NULL and stay outside the partial index. Keep the ID key mandatory.
    if name.lower() != "idx_motion_trigger_occurrence" or column is None:
        return False
    _, _, declared, not_null, default, primary, hidden = column
    if declared.upper() != "TEXT" or not_null or primary or hidden:
        return False
    if (default is not None and default.upper() != "NULL") or "check" in _tokens(table_sql):
        return False
    if conn.execute(
        "select 1 from main.sqlite_schema where type='trigger' and tbl_name='motion_trigger_jobs' collate nocase"
    ).fetchone():
        return False
    row = conn.execute("select sql from main.sqlite_schema where type='index' and name=?", (name,)).fetchone()
    return bool(row and row[0] and equivalent_sql(
        row[0], "create unique index idx_motion_trigger_occurrence on motion_trigger_jobs(occurrence_id) "
        "where occurrence_id is not null",
    ))


def _validate_table(conn: sqlite3.Connection, table: str, spec: Table, sql: str) -> None:
    columns = {row[1].lower(): row for row in conn.execute(f"pragma main.table_xinfo({table})")}
    for kind in ("text", "integer", "real", "blob"):
        for field in getattr(spec, kind).split():
            col = columns.get(field)
            # The versioned catalog decides when an additive field becomes mandatory.
            if col is not None and (col[6] or _affinity(col[2]) != kind):
                raise SchemaMigrationError(f"incompatible {table}.{field} column")
    key = tuple(spec.key.split())
    if not set(key) <= columns.keys():
        raise SchemaMigrationError(f"missing {table} key {spec.key}")
    indexes = conn.execute(f"pragma main.index_list({table})").fetchall()
    rowid = (len(key) == 1 and columns[key[0]][2].upper() == "INTEGER" and
             columns[key[0]][5] == 1 and not any(row[3] == "pk" for row in indexes))
    # A second UNIQUE constraint with ON CONFLICT REPLACE can discard an
    # unrelated owner even when the intended upsert key is present. Named
    # migration indexes are checked separately, including their predicates.
    named = {
        name for group in (*_UNIQUE.values(), _REVIEW)
        for name, index in group.items() if index.table == table
    }
    required = {key}
    if table == "detection_jobs":
        required.add(("camera_id", "dedupe_key"))
    found: set[tuple[str, ...]] = {key} if rowid else set()
    for index in indexes:
        if not index[2] or index[1].lower() in named:
            continue
        columns_in_key = _index_key(conn, index[1], ordered=False)
        if columns_in_key is not None and columns_in_key in required and not index[4]:
            found.add(columns_in_key)
        elif (table == "motion_trigger_jobs" and index[4] and columns_in_key == ("occurrence_id",)
              and _legacy_motion_occurrence_index(conn, index[1], columns.get("occurrence_id"), sql)):
            continue
        elif columns_in_key is None or not any(set(k) <= set(columns_in_key) for k in required):
            # A binary superkey of an independently verified key cannot
            # conflict with a second owner. It cannot replace that key either.
            raise SchemaMigrationError(f"incompatible {table} unique key")
    if (spec.rowid and not rowid) or required != found:
        raise SchemaMigrationError(f"incompatible {table} key {spec.key}")
    if table in {"recordings", "scene_activity_decisions"}:
        # Both retention pagination and the recording revision triggers
        # bind the implicit rowid.
        without_rowid = conn.execute(
            "select wr from pragma_table_list where schema='main' and name=? collate nocase", (table,),
        ).fetchone()[0]
        if without_rowid or "rowid" in columns:
            raise SchemaMigrationError(f"incompatible {table} row identity")
    if table in _POSITIONAL_LINKS:
        fields, targets = _POSITIONAL_LINKS[table]
        if [name for name, col in columns.items() if not col[6]] != fields.split():
            raise SchemaMigrationError(f"incompatible {table} field order")
        # A missing restrictive FK allows a decision to disappear between
        # retention's initial reference scan and the deleting transaction.
        foreign = sorted(
            (r[3].lower(), r[2].lower(), (r[4] or "id").lower(), r[5], r[6])
            for r in conn.execute(f"pragma main.foreign_key_list({table})")
        )
        expected = sorted((key, owner, "id", "NO ACTION", "CASCADE" if key == "event_id"
                           and table == "scene_event_establishment" else "NO ACTION")
                          for key, owner in targets.items())
        if foreign != expected:
            raise SchemaMigrationError(f"incompatible {table} references")
    if table in _POSITIONAL_LINKS or table in {
        "recordings", "volume_identity", "media_deletion_claims", "scene_decision_samples",
        "scene_candidate_jobs", "media_exports",
    }:
        # An explicit BINARY index can mask a column declared NOCASE. A path
        # comparison can then remove multiple rows with differently cased names.
        tokens = _tokens(sql)
        if any(b.strip("'") != "binary" for a, b in zip(tokens, tokens[1:]) if a == "collate"):
            raise SchemaMigrationError(f"incompatible {table} collation")


# One source for the actual bootstrap and the retention precondition.
DECISION_TRIGGERS = (
    """create trigger if not exists scene_decision_samples_insert
after insert on scene_activity_decisions when json_valid(new.sample_ids_json)
begin
    insert or ignore into scene_decision_samples
    select new.id,cast(value as text) from json_each(new.sample_ids_json)
    where value is not null;
end""",
    """create trigger if not exists scene_decision_samples_update
after update of sample_ids_json on scene_activity_decisions
begin
    delete from scene_decision_samples where decision_id=new.id;
    insert or ignore into scene_decision_samples
    select new.id,cast(value as text)
    from json_each(case when json_valid(new.sample_ids_json)
                        then new.sample_ids_json else '[]' end)
    where value is not null;
end""",
)


def validate_decision_links(conn: sqlite3.Connection, version: int) -> None:
    """Retention may delete a referenced sample if any of these objects are lost."""
    if not version:
        # A fresh bootstrap can have stopped halfway through its DDL. Only
        # let it finish missing objects if there are no decisions to protect.
        tables = {r[0] for r in conn.execute("select lower(name) from main.sqlite_schema where type='table'")}
        for source, links in (
            ("acquired_samples", ("scene_decision_samples", "acquired_sample_events", "acquired_sample_episodes",
                                  "acquired_sample_observations", "scene_candidate_seeds")),
            ("scene_candidate_jobs", ("scene_candidate_admissions", "scene_candidate_seeds")),
            ("scene_activity_decisions", ("scene_activity_admissions", "scene_candidate_admissions",
                                          "scene_event_establishment", "scene_candidate_jobs")),
        ):
            if source in tables and conn.execute(f"select 1 from main.{source} limit 1").fetchone():
                for link in links:
                    if link not in tables:
                        raise SchemaMigrationError(f"main: missing table {link}")
        if ("scene_activity_decisions" not in tables
                or not conn.execute("select 1 from main.scene_activity_decisions limit 1").fetchone()):
            return
    # The triggers write positional values. Validate physical order, nullability
    # and cascade semantics in addition to the two-column conflict key.
    columns = [(r[1], r[3]) for r in conn.execute("pragma main.table_info(scene_decision_samples)")]
    foreign = [tuple(r[2:7]) for r in conn.execute("pragma main.foreign_key_list(scene_decision_samples)")]
    if (columns != [("decision_id", 1), ("sample_id", 1)]
            or foreign != [("scene_activity_decisions", "decision_id", "id", "NO ACTION", "CASCADE")]):
        raise SchemaMigrationError("main: invalid scene_decision_samples layout")
    objects = dict(conn.execute("select lower(name), sql from main.sqlite_schema where type='trigger' "
                                "and tbl_name='scene_activity_decisions'"))
    for ddl in DECISION_TRIGGERS:
        expected = ddl.replace("create trigger if not exists", "create trigger")
        name = expected.split()[2]
        if not equivalent_sql(objects.get(name, ""), expected):
            raise SchemaMigrationError(f"main: missing or incompatible {name}")


def validate_tables(conn: sqlite3.Connection, database: str) -> None:
    """Reject incompatible existing objects before any legacy or recovery write."""
    expected = _TABLES.get(database, {})
    for name, kind, sql in conn.execute(
        "select lower(name),type,sql from main.sqlite_schema where type in ('table','view','index')"
    ):
        spec = _HISTORY if name == "schema_migrations" else expected.get(name)
        if spec is None:
            continue
        if kind != "table" or not sql or re.match("create virtual", sql, re.I):
            raise SchemaMigrationError(f"{database}: incompatible object {name}")
        _validate_table(conn, name, spec, sql)


@dataclass(frozen=True)
class Index:
    table: str
    columns: tuple[str, ...]
    predicate: str = ""
    unique: bool = False


# Names are stable migration objects. Only absent performance indexes
# can be recreated. Never drop a conflicting object to reuse its name.
_REVIEW = {
    "object_crop_classes_hint": Index("object_crop_classes", ("classifier_id",), "hint_class != ''"),
    "scene_review_decisions": Index("scene_activity_decisions", ("created_at", "reason")),
    "scene_review_reclaims": Index("scene_analysis_jobs", ("end_epoch",), "attempts > 1"),
}
_UNIQUE = {
    "main": {
        "idx_events_detection_intent": Index("events", ("detection_intent_id",), "detection_intent_id is not null", True),
        "idx_motion_audits_event": Index("motion_audits", ("event_id",), "event_id is not null", True),
        "idx_motion_audits_decision": Index("motion_audits", ("decision_id",),
                                           "decision_id is not null and decision_id != ''", True),
    },
    "speech": {
        "speech_segments_conversation_chunk": Index(
            "speech_segments", ("conversation_id", "chunk_index"), "conversation_id is not null", True
        ),
    },
}


_SQL_TOKEN = re.compile(
    r"""--[^\n]*|/\*.*?\*/|'(?:[^']|'')*'|"(?:""|[^"])*"|`[^`]*`|\[[^\]]*\]|\w+|<>|!=|[^\s]""",
    re.S,
)


def equivalent_sql(actual: str, expected: str) -> bool:
    """Compare fixed DDL, preserving grouping, operators and literal values."""
    return _tokens(actual, grouping=True) == _tokens(expected, grouping=True)


def _tokens(sql: str, *, grouping: bool = False) -> list[str]:
    tokens = []
    for token in _SQL_TOKEN.findall(sql):
        if token.startswith(("--", "/*")) or (not grouping and token in ("(", ")")):
            continue
        if token.startswith("'"):
            tokens.append(token)
            continue
        if token[0] in ('"', '[', '`'):
            token = token[1:-1]
        tokens.append("!=" if token == "<>" else token.lower())
    return tokens


def missing_indexes(conn: sqlite3.Connection, database: str, version: int) -> list[str]:
    indexes = dict(_UNIQUE.get(database, {}))
    if database == "main":
        indexes.update(_REVIEW)
    missing = []
    for name, spec in indexes.items():
        obj = conn.execute("select type,tbl_name,sql from main.sqlite_schema where name=? collate nocase "
                           "and type!='trigger'", (name,)).fetchone()
        if obj is None:
            if spec.unique and version:
                raise SchemaMigrationError(f"{database}: missing unique index {name}")
            if not spec.unique and version >= (2 if name == "object_crop_classes_hint" else 3):
                missing.append(name)
            continue
        if obj[0] != "index" or obj[1].lower() != spec.table:
            raise SchemaMigrationError(f"{database}: conflicting object {name}")
        unique, partial = conn.execute(
            "select [unique], partial from pragma_index_list(?, 'main') where name=? collate nocase",
            (spec.table, name),
        ).fetchone()
        if unique != spec.unique or partial != bool(spec.predicate) or _index_key(conn, name) != spec.columns:
            raise SchemaMigrationError(f"{database}: incompatible index {name}")
        if spec.predicate:
            # SQLite can use a wider predicate (e.g. A OR B for A). Require
            # the exact terms as well as planner compatibility.
            tokens = _tokens(obj[2])
            if "where" not in tokens or tokens[tokens.index("where") + 1:] != _tokens(spec.predicate):
                raise SchemaMigrationError(f"{database}: incompatible predicate {name}")
            # Have SQLite test the actual expression tree, including column
            # bindings. A partial index with a different condition cannot
            # serve this exact query. EXPLAIN never executes a data scan.
            try:
                conn.execute(f"explain query plan select 1 from main.{spec.table} indexed by {name} "
                             f"where {spec.predicate}").fetchall()
            except sqlite3.OperationalError as exc:
                raise SchemaMigrationError(f"{database}: incompatible predicate {name}") from exc
    return missing
