from __future__ import annotations

import math
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

import numpy as np

from .main_database import connect_main_database, create_index_logged
from .schema_bootstrap import schema_bootstrap
from .schema_migrations import preflight_schema


@dataclass(frozen=True, slots=True)
class _Match:
    anchor: sqlite3.Row
    candidate: sqlite3.Row
    similarity: float

    @property
    def created_at(self) -> str:
        return str(self.candidate["event_created_at"] or self.candidate["created_at"])

    def rank(self) -> tuple[float, str, int]:
        # Round only for display. Tie-break on stable event fields so later
        # evidence can only improve this event's rank, even for undated rows.
        return (-self.similarity, str(self.candidate["event_created_at"] or ""), int(self.candidate["event_id"]))

    def evidence_rank(self) -> tuple[float, str, int, int]:
        # Prefer newer evidence, then the first equally strong anchor by id.
        return (self.similarity, str(self.candidate["created_at"]), int(self.candidate["id"]), -int(self.anchor["id"]))

    def public(self) -> dict[str, Any]:
        threshold = max(
            float(self.anchor["match_threshold"] or 0.0),
            float(self.candidate["match_threshold"] or 0.0),
        )
        return {
            "event_id": int(self.candidate["event_id"]),
            "camera_id": str(self.candidate["camera_id"]),
            "created_at": self.created_at,
            "anchor_track_id": int(self.anchor["track_id"]),
            "candidate_track_id": int(self.candidate["track_id"]),
            "anchor_label": str(self.anchor["label"]),
            "candidate_label": str(self.candidate["label"]),
            "model_kind": str(self.candidate["model_kind"]),
            "similarity": round(self.similarity, 4),
            "threshold": round(threshold, 4),
            "visually_similar": self.similarity >= threshold,
        }


class AppearanceIndex:
    """Durable, model-versioned appearance vectors for incident investigation."""

    MAX_EMBEDDING_DIMENSIONS = 8192
    ANCHOR_BATCH_SIZE = 64
    CANDIDATE_BATCH_SIZE = 512

    def __init__(
        self,
        database_path: Path,
        database_write_lock: threading.RLock | None = None,
    ) -> None:
        self.database_path = Path(database_path)
        self._lock = threading.Lock()
        self._database_write_lock = database_write_lock or threading.RLock()
        # Whether scene_observations exists, once found: tests use the index alone.
        self._scene_observations = False
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        connection = connect_main_database(
            self.database_path, timeout=10.0, write_lock=self._database_write_lock, enable_foreign_keys=True,
        )
        connection.row_factory = sqlite3.Row
        return connection

    def _init_db(self) -> None:
        with schema_bootstrap(self.database_path), self._connect() as connection:
            preflight_schema(connection, "main", projection=True)
            connection.execute("pragma journal_mode = wal")
            connection.execute("pragma synchronous = normal")
            connection.execute(
                """
                create table if not exists appearance_embeddings (
                    id integer primary key autoincrement,
                    event_id integer not null,
                    camera_id text not null,
                    track_id integer not null,
                    label text not null,
                    model_kind text not null,
                    model_fingerprint text not null,
                    embedding_size integer not null,
                    embedding_blob blob not null,
                    match_threshold real not null,
                    observation_count integer not null default 0,
                    quality real not null default 0,
                    first_seen text not null default '',
                    last_seen text not null default '',
                    source text not null default 'tracking_multiframe',
                    created_at text not null,
                    foreign key(event_id) references events(id) on delete cascade,
                    unique(event_id, track_id, model_kind, model_fingerprint)
                )
                """
            )
            columns = {
                str(row[1])
                for row in connection.execute("pragma table_info(appearance_embeddings)")
            }
            for name in ("observation_id", "scene_object_id"):
                if name not in columns:
                    connection.execute(f"alter table appearance_embeddings add column {name} text not null default ''")
            connection.execute(
                "create index if not exists idx_appearance_event on appearance_embeddings(event_id)"
            )
            # Scene subject joins and remaps filter on scene_object_id with a
            # bound value, so this is a full index, not a partial one.
            create_index_logged(
                connection,
                "idx_appearance_scene_object",
                "create index if not exists idx_appearance_scene_object "
                "on appearance_embeddings(scene_object_id)",
            )
            connection.execute(
                """
                create index if not exists idx_appearance_model_created
                on appearance_embeddings(model_kind, model_fingerprint, created_at desc)
                """
            )

    @staticmethod
    def _normalized_embedding(value: object) -> np.ndarray | None:
        try:
            vector = np.asarray(value, dtype=np.float32).reshape(-1)
        except (TypeError, ValueError):
            return None
        if not 0 < vector.size <= AppearanceIndex.MAX_EMBEDDING_DIMENSIONS:
            return None
        norm = float(np.linalg.norm(vector))
        if not np.all(np.isfinite(vector)) or not np.isfinite(norm) or norm <= 1e-9:
            return None
        return np.ascontiguousarray(vector / norm, dtype=np.float32)

    def _prepare_records(
        self,
        event_id: int,
        camera_id: str,
        records: Iterable[dict[str, Any]],
    ) -> list[tuple[Any, ...]]:
        prepared: list[tuple[Any, ...]] = []
        for record in records:
            vector = self._normalized_embedding(record.get("embedding"))
            fingerprint = str(record.get("model_fingerprint") or "").strip()
            model_kind = str(record.get("model_kind") or "").strip().lower()
            label = str(record.get("label") or "").strip().lower()
            if vector is None or not fingerprint or model_kind not in {"person", "vehicle"} or not label:
                continue
            default_threshold = 0.7 if model_kind == "person" else 0.8
            match_threshold = min(
                1.0,
                max(
                    0.1,
                    float(record.get("match_threshold") or default_threshold),
                ),
            )
            prepared.append((
                int(event_id),
                str(camera_id),
                int(record.get("track_id") or 0),
                label,
                model_kind,
                fingerprint,
                int(vector.size),
                vector.tobytes(),
                match_threshold,
                max(0, int(record.get("observation_count") or 0)),
                min(1.0, max(0.0, float(record.get("quality") or 0.0))),
                str(record.get("first_seen") or ""),
                str(record.get("last_seen") or ""),
                str(record.get("source") or "tracking_multiframe"),
                str(record.get("created_at") or record.get("last_seen") or ""),
                str(record.get("observation_id") or ""),
                str(record.get("scene_object_id") or ""),
            ))
        return prepared

    def _insert_values(self, connection: sqlite3.Connection, prepared: list[tuple[Any, ...]]) -> tuple[str, list[tuple[Any, ...]]]:
        """The VALUES clause and rows: a row with an observation id takes that observation's current subject.

        A subject join or move between the caller's read and this insert then
        does not leave the row on the old subject.
        """
        if not self._scene_observations:
            self._scene_observations = connection.execute(
                "select 1 from sqlite_master where type='table' and name='scene_observations'"
            ).fetchone() is not None
        if not self._scene_observations:
            return "?", prepared
        return (
            "coalesce((select object_id from scene_observations where id = ?), ?)",
            [(*row[:-1], row[-2], row[-1]) for row in prepared],
        )

    def replace_event(
        self,
        event_id: int,
        camera_id: str,
        records: Iterable[dict[str, Any]],
    ) -> int:
        """Atomically replace an event's valid vectors without exposing them in event JSON."""
        prepared = self._prepare_records(event_id, camera_id, records)
        if not prepared:
            return 0
        with self._lock, self._connect() as connection:
            connection.execute(
                "delete from appearance_embeddings where event_id = ? and observation_id=''",
                (int(event_id),),
            )
            subject, rows = self._insert_values(connection, prepared)
            connection.executemany(
                """
                insert into appearance_embeddings (
                    event_id, camera_id, track_id, label, model_kind,
                    model_fingerprint, embedding_size, embedding_blob,
                    match_threshold, observation_count, quality,
                    first_seen, last_seen, source, created_at, observation_id, scene_object_id
                ) values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, %s)
                """ % subject,
                rows,
            )
        return len(prepared)

    def append_event(
        self,
        event_id: int,
        camera_id: str,
        records: Iterable[dict[str, Any]],
    ) -> int:
        """Add fallback vectors without replacing stronger multi-frame evidence."""
        prepared = self._prepare_records(event_id, camera_id, records)
        if not prepared:
            return 0
        with self._lock, self._connect() as connection:
            before = connection.total_changes
            subject, rows = self._insert_values(connection, prepared)
            connection.executemany(
                """
                insert or ignore into appearance_embeddings (
                    event_id, camera_id, track_id, label, model_kind,
                    model_fingerprint, embedding_size, embedding_blob,
                    match_threshold, observation_count, quality,
                    first_seen, last_seen, source, created_at, observation_id, scene_object_id
                ) values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, %s)
                """ % subject,
                rows,
            )
            return connection.total_changes - before

    def has_event(self, event_id: int) -> bool:
        with self._connect() as connection:
            row = connection.execute(
                "select 1 from appearance_embeddings where event_id = ? limit 1",
                (int(event_id),),
            ).fetchone()
        return row is not None

    def scene_coverage(self, event_id: int) -> tuple[set[str], set[tuple[str, int]]]:
        with self._connect() as connection:
            rows = connection.execute("select scene_object_id,label,track_id from appearance_embeddings where event_id=?", (event_id,)).fetchall()
        return ({str(row["scene_object_id"]) for row in rows if row["scene_object_id"]},
                {(str(row["label"]), int(row["track_id"])) for row in rows if not row["scene_object_id"]})

    @staticmethod
    def _vector(row: sqlite3.Row) -> np.ndarray | None:
        size = row["embedding_size"]
        raw = row["embedding_blob"]
        if not isinstance(size, int) or not 0 < size <= AppearanceIndex.MAX_EMBEDDING_DIMENSIONS:
            return None
        if not isinstance(raw, bytes) or len(raw) != size * 4:
            return None
        vector = np.frombuffer(raw, dtype=np.float32)
        # Writers store normalized float32 vectors. An invalid norm (including
        # NaN or infinity) could otherwise displace a real match in argmax.
        if not math.isclose(float(np.dot(vector, vector)), 1.0, rel_tol=1e-4):
            return None
        return vector

    def _anchor_batches(self, anchors: sqlite3.Cursor) -> Iterator[list[tuple[sqlite3.Row, np.ndarray]]]:
        while page := anchors.fetchmany(self.ANCHOR_BATCH_SIZE):
            groups: dict[tuple[str, str, int, str], list[tuple[sqlite3.Row, np.ndarray]]] = {}
            for row in page:
                vector = self._vector(row)
                if vector is not None:
                    key = (row["model_kind"], row["model_fingerprint"], vector.size, row["camera_id"])
                    groups.setdefault(key, []).append((row, vector))
            yield from groups.values()

    def _score_candidates(
        self,
        candidates: sqlite3.Cursor,
        group: list[tuple[sqlite3.Row, np.ndarray]],
        best: dict[int, _Match],
        limit: int,
    ) -> None:
        anchor_matrix = np.stack([vector for _, vector in group])
        while page := candidates.fetchmany(self.CANDIDATE_BATCH_SIZE):
            valid = [(row, vector) for row in page if (vector := self._vector(row)) is not None]
            if not valid:
                continue
            candidate_matrix = np.stack([vector for _, vector in valid])
            # Use the same reduction on every page, even a final single row
            # where a BLAS implementation could switch kernels.
            scores = np.einsum("ik,jk->ij", anchor_matrix, candidate_matrix, dtype=np.float64)
            # Clamp roundoff before picking an anchor so equally strong rows
            # tie the same way within a page and across pages.
            np.clip(scores, -1.0, 1.0, out=scores)
            for i, anchor_index in enumerate(np.argmax(scores, axis=0)):
                candidate = valid[i][0]
                similarity = float(scores[anchor_index, i])
                match = _Match(group[anchor_index][0], candidate, similarity)
                candidate_id = int(candidate["event_id"])
                current = best.get(candidate_id)
                if current is None or match.evidence_rank() > current.evidence_rank():
                    best[candidate_id] = match
            # A discarded event can only re-enter via stronger evidence.
            # Retain at most one candidate page plus the top K.
            if len(best) > limit:
                winners = sorted(best.values(), key=_Match.rank)[:limit]
                best.clear()
                best.update((int(m.candidate["event_id"]), m) for m in winners)

    def matches(
        self,
        event_id: int,
        *,
        start_at: str | None = None,
        end_at: str | None = None,
        cross_camera_only: bool = True,
        limit: int = 12,
        track_id: int | None = None,
        scene_object_id: str = "",
        model_kind: str = "",
        subject_track_id: int | None = None,
    ) -> list[dict[str, Any]]:
        """Return strongest compatible incident matches without exposing vectors.

        ``scene_object_id`` narrows the anchor to one subject of the event.
        Only backfilled vectors name their subject; live tracking stores them
        by track. So the anchor is the subject's own vectors when any exist,
        else those of ``subject_track_id``, else all of ``model_kind``.
        """
        bounded_limit = max(1, min(int(limit), 100))
        best: dict[int, _Match] = {}
        with self._connect() as connection:
            # One deferred WAL snapshot covers anchors and every model.
            connection.execute("begin deferred")
            anchor_sql = """
                select id, event_id, camera_id, track_id, label, model_kind, model_fingerprint,
                       match_threshold, embedding_size, embedding_blob
                from appearance_embeddings
                where event_id = ? and embedding_size between 1 and ?
                  and typeof(embedding_blob) = 'blob' and length(embedding_blob) = embedding_size * 4
            """
            args: list[Any] = [int(event_id), self.MAX_EMBEDDING_DIMENSIONS]
            if track_id is not None:
                anchor_sql += " and track_id = ?"
                args.append(int(track_id))
            subject = str(scene_object_id or "").strip()
            family = str(model_kind or "").strip().lower()
            if subject and connection.execute(
                "select 1 from appearance_embeddings where event_id = ? and scene_object_id = ? limit 1",
                (int(event_id), subject),
            ).fetchone():
                anchor_sql += " and scene_object_id = ?"
                args.append(subject)
            elif subject and subject_track_id is not None and connection.execute(
                "select 1 from appearance_embeddings where event_id = ? and track_id = ?"
                " and (? = '' or model_kind = ?) limit 1",
                (int(event_id), int(subject_track_id), family, family),
            ).fetchone():
                anchor_sql += " and track_id = ? and (? = '' or model_kind = ?)"
                args += [int(subject_track_id), family, family]
            elif family:
                anchor_sql += " and model_kind = ?"
                args.append(family)
            elif subject:
                # A subject with no vector of its own and no ReID family has
                # no appearance to compare; another subject's must not stand in.
                anchor_sql += " and 0"
            # Close cursors before the connection even on cancellation. A
            # traceback retaining a partially read statement can pin the WAL.
            with closing(connection.execute(anchor_sql + " order by id", args)) as anchors:
                for group in self._anchor_batches(anchors):
                    anchor = group[0][0]
                    clauses = [
                        "candidate.event_id != ?", "candidate.model_kind = ?",
                        "candidate.model_fingerprint = ?", "candidate.embedding_size = ?",
                        "typeof(candidate.embedding_blob) = 'blob'",
                        "length(candidate.embedding_blob) = candidate.embedding_size * 4",
                    ]
                    params: list[Any] = [
                        int(event_id), anchor["model_kind"], anchor["model_fingerprint"], anchor["embedding_size"],
                    ]
                    if cross_camera_only:
                        clauses.append("candidate.camera_id != ?")
                        params.append(anchor["camera_id"])
                    if start_at:
                        clauses.append("candidate.created_at >= ?")
                        params.append(str(start_at))
                    if end_at:
                        clauses.append("candidate.created_at <= ?")
                        params.append(str(end_at))

                    # No SQL sort or cap before scoring. The oldest eligible
                    # row may be the best one.
                    sql = f"""
                        select candidate.id, candidate.event_id, candidate.camera_id, candidate.track_id,
                               candidate.label, candidate.model_kind, candidate.match_threshold,
                               candidate.embedding_size, candidate.embedding_blob, candidate.created_at,
                               event.created_at as event_created_at
                        from appearance_embeddings as candidate
                        join events as event on event.id = candidate.event_id
                        where {' and '.join(clauses)}
                    """
                    with closing(connection.execute(sql, params)) as candidates:
                        self._score_candidates(candidates, group, best, bounded_limit)

        return [item.public() for item in sorted(best.values(), key=_Match.rank)]

    def status(self) -> dict[str, Any]:
        with self._connect() as connection:
            row = connection.execute(
                """
                select count(*) as vectors, count(distinct event_id) as events,
                       min(created_at) as oldest_at, max(created_at) as newest_at
                from appearance_embeddings
                """
            ).fetchone()
        return {
            "vectors": int(row["vectors"] or 0),
            "events": int(row["events"] or 0),
            "oldest_at": str(row["oldest_at"] or ""),
            "newest_at": str(row["newest_at"] or ""),
        }
