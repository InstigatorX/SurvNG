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
        "scene_activity_decisions": Table("id", "id reason", "", "created_at"),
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
    if rowid:
        return
    unique = {_index_key(conn, row[1], ordered=False) for row in indexes if row[2] and not row[4]}
    if table == "recordings":
        # Both validation and the revision triggers bind the implicit rowid.
        # A second uniqueness constraint can evict an unrelated day on REPLACE.
        without_rowid = conn.execute(
            "select wr from pragma_table_list where schema='main' and name='recordings'"
        ).fetchone()[0]
        if without_rowid or "rowid" in columns or unique - {key} or any(r[2] and r[4] for r in indexes):
            raise SchemaMigrationError("incompatible recordings row identity")
    if spec.rowid or key not in unique:
        raise SchemaMigrationError(f"incompatible {table} key {spec.key}")
    if table == "detection_jobs" and ("camera_id", "dedupe_key") not in unique:
        raise SchemaMigrationError("missing detection_jobs deduplication key")
    if table == "volume_identity":
        # A binary index alone cannot prevent WHERE root=? from matching a
        # second path when the column itself has a different collation.
        tokens = _tokens(sql)
        if any(b != "binary" for a, b in zip(tokens, tokens[1:]) if a == "collate"):
            raise SchemaMigrationError("incompatible volume_identity root collation")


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
