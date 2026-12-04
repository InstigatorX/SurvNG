"""Private SQLite cache for embeddings, training runs, and model activation."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import sqlite3
import threading
from pathlib import Path

import numpy as np

from .contracts import ArtifactError


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def embedding_cache_key(
    content_hash: str,
    box: dict[str, int],
    preprocessing_version: str,
    augmentation_id: str,
    extractor_fingerprint: str,
) -> str:
    """Key one crop vector. A different backbone or preprocess cannot hit it."""

    payload = {
        "augmentation_id": augmentation_id,
        "box": {name: int(box[name]) for name in ("x1", "y1", "x2", "y2")},
        "content_hash": content_hash,
        "extractor_fingerprint": extractor_fingerprint,
        "preprocessing_version": preprocessing_version,
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


class ClassificationStore:
    """Own ``aoc.sqlite3``. This file does not share the event-store lock."""

    SCHEMA_VERSION = 1

    def __init__(self, database_path: Path, *, max_embedding_bytes: int | None = None) -> None:
        self.path = Path(database_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.max_embedding_bytes = max_embedding_bytes
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("pragma journal_mode = wal")
        self._conn.execute("pragma synchronous = normal")
        self._conn.execute("pragma busy_timeout = 10000")
        self._initialize()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _initialize(self) -> None:
        self._conn.executescript(
            """
            create table if not exists schema_meta (
                key text primary key,
                value text not null
            );
            create table if not exists embeddings (
                cache_key text primary key,
                extractor_fingerprint text not null,
                preprocessing_version text not null,
                augmentation_id text not null,
                dimensions integer not null,
                vector blob not null,
                content_hash text not null,
                last_used text not null,
                created_at text not null
            );
            create table if not exists training_runs (
                run_id text primary key,
                pipeline_id text not null,
                snapshot_id text not null,
                seed integer not null,
                state text not null,
                model_id text not null default '',
                error text not null default '',
                created_at text not null
            );
            create table if not exists models (
                model_id text primary key,
                pipeline_id text not null,
                version integer not null,
                state text not null,
                directory text not null,
                created_at text not null
            );
            create table if not exists activation (
                pipeline_id text primary key,
                active_model_id text not null default '',
                previous_model_id text not null default ''
            );
            """
        )
        current = self._conn.execute(
            "select value from schema_meta where key = 'schema_version'"
        ).fetchone()
        if current is None:
            self._conn.execute(
                "insert into schema_meta(key, value) values('schema_version', ?)",
                (str(self.SCHEMA_VERSION),),
            )
        elif int(current["value"]) != self.SCHEMA_VERSION:
            raise ArtifactError(f"unsupported classification schema {current['value']}")
        self._conn.executescript(
            """
            create table if not exists sample_labels (
                sample_id text primary key,
                verified_label text not null,
                review_status text not null,
                updated_at text not null
            );
            create table if not exists dataset_rows (
                sample_id text primary key,
                row_json text not null,
                created_at text not null
            );
            create table if not exists jobs (
                job_id text primary key,
                kind text not null,
                state text not null,
                pid integer not null default 0,
                seed integer not null default 0,
                extractor text not null default '',
                run_id text not null default '',
                model_id text not null default '',
                error text not null default '',
                created_at text not null,
                finished_at text not null default ''
            );
            create table if not exists shadow_results (
                observation_id text not null,
                model_id text not null,
                scene_object_id text not null,
                parent_label text not null,
                subclass text not null,
                effective_label text not null,
                accepted integer not null,
                advisory integer not null,
                score real not null,
                margin real not null,
                prototype_cosine real not null,
                elapsed_ms real not null,
                created_at text not null,
                primary key (observation_id, model_id)
            );
            """
        )
        self._conn.commit()

    def get_embedding(
        self,
        cache_key: str,
        *,
        extractor_fingerprint: str,
        dimensions: int,
    ) -> np.ndarray | None:
        with self._lock:
            row = self._conn.execute(
                "select vector, dimensions, extractor_fingerprint from embeddings where cache_key = ?",
                (cache_key,),
            ).fetchone()
            if row is None:
                return None
            if row["extractor_fingerprint"] != extractor_fingerprint or int(row["dimensions"]) != dimensions:
                raise ArtifactError("cached embedding does not match the requested backbone")
            vector = np.frombuffer(row["vector"], dtype="<f4")
            if vector.size != dimensions or not np.all(np.isfinite(vector)):
                raise ArtifactError("cached embedding failed its integrity check")
            self._conn.execute(
                "update embeddings set last_used = ? where cache_key = ?",
                (_now(), cache_key),
            )
            self._conn.commit()
            return np.array(vector, dtype=np.float32, copy=True)

    def put_embedding(
        self,
        cache_key: str,
        vector: np.ndarray,
        *,
        extractor_fingerprint: str,
        preprocessing_version: str,
        augmentation_id: str,
        content_hash: str,
    ) -> None:
        array = np.ascontiguousarray(vector, dtype=np.float32).reshape(-1)
        if array.size < 1 or not np.all(np.isfinite(array)):
            raise ArtifactError("refusing to cache an empty or non-finite embedding")
        stamp = _now()
        with self._lock:
            self._conn.execute(
                """
                insert into embeddings(
                    cache_key, extractor_fingerprint, preprocessing_version, augmentation_id,
                    dimensions, vector, content_hash, last_used, created_at
                ) values(?, ?, ?, ?, ?, ?, ?, ?, ?)
                on conflict(cache_key) do update set
                    last_used = excluded.last_used
                """,
                (
                    cache_key,
                    extractor_fingerprint,
                    preprocessing_version,
                    augmentation_id,
                    int(array.size),
                    array.astype("<f4", copy=False).tobytes(),
                    content_hash,
                    stamp,
                    stamp,
                ),
            )
            self._evict_embeddings()
            self._conn.commit()

    def _evict_embeddings(self) -> None:
        limit = self.max_embedding_bytes
        if limit is None:
            return
        total = int(self._conn.execute("select coalesce(sum(length(vector)), 0) from embeddings").fetchone()[0])
        while total > limit:
            row = self._conn.execute(
                "select cache_key, length(vector) as size from embeddings order by last_used asc limit 1"
            ).fetchone()
            if row is None:
                return
            self._conn.execute("delete from embeddings where cache_key = ?", (row["cache_key"],))
            total -= int(row["size"])

    def insert_run(
        self,
        run_id: str,
        *,
        pipeline_id: str,
        snapshot_id: str,
        seed: int,
        state: str,
        model_id: str = "",
        error: str = "",
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                insert into training_runs(
                    run_id, pipeline_id, snapshot_id, seed, state, model_id, error, created_at
                ) values(?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (run_id, pipeline_id, snapshot_id, seed, state, model_id, error, _now()),
            )
            self._conn.commit()

    def finish_run(self, run_id: str, *, state: str, model_id: str = "", error: str = "") -> None:
        with self._lock:
            self._conn.execute(
                "update training_runs set state = ?, model_id = ?, error = ? where run_id = ?",
                (state, model_id, error, run_id),
            )
            self._conn.commit()

    def get_run(self, run_id: str) -> dict[str, object] | None:
        with self._lock:
            row = self._conn.execute("select * from training_runs where run_id = ?", (run_id,)).fetchone()
        return dict(row) if row is not None else None

    def next_version(self, pipeline_id: str) -> int:
        with self._lock:
            row = self._conn.execute(
                "select coalesce(max(version), 0) from models where pipeline_id = ?",
                (pipeline_id,),
            ).fetchone()
        return int(row[0]) + 1

    def insert_model(self, model_id: str, *, pipeline_id: str, version: int, directory: str) -> None:
        with self._lock:
            self._conn.execute(
                """
                insert into models(model_id, pipeline_id, version, state, directory, created_at)
                values(?, ?, ?, 'candidate', ?, ?)
                """,
                (model_id, pipeline_id, version, directory, _now()),
            )
            self._conn.commit()

    def list_models(self) -> list[dict[str, object]]:
        with self._lock:
            rows = self._conn.execute(
                "select * from models order by created_at, model_id"
            ).fetchall()
        return [dict(row) for row in rows]

    def put_sample_label(self, sample_id: str, verified_label: str, *, review_status: str = "verified") -> None:
        with self._lock:
            self._conn.execute(
                """
                insert into sample_labels(sample_id, verified_label, review_status, updated_at)
                values(?, ?, ?, ?)
                on conflict(sample_id) do update set
                    verified_label = excluded.verified_label,
                    review_status = excluded.review_status,
                    updated_at = excluded.updated_at
                """,
                (sample_id, verified_label, review_status, _now()),
            )
            self._conn.commit()

    def put_dataset_row(self, sample_id: str, row: dict[str, object]) -> None:
        with self._lock:
            self._conn.execute(
                """
                insert into dataset_rows(sample_id, row_json, created_at)
                values(?, ?, ?)
                on conflict(sample_id) do update set
                    row_json = excluded.row_json
                """,
                (sample_id, json.dumps(row, sort_keys=True), _now()),
            )
            self._conn.commit()

    def dataset_rows(self) -> list[dict[str, object]]:
        with self._lock:
            stored = self._conn.execute(
                "select row_json from dataset_rows order by sample_id"
            ).fetchall()
        rows = []
        for stored_row in stored:
            parsed = json.loads(str(stored_row["row_json"]))
            if isinstance(parsed, dict):
                rows.append(parsed)
        return rows

    def sample_labels(self) -> dict[str, dict[str, object]]:
        with self._lock:
            rows = self._conn.execute("select * from sample_labels").fetchall()
        return {str(row["sample_id"]): dict(row) for row in rows}

    def insert_job(
        self,
        job_id: str,
        *,
        kind: str,
        state: str,
        seed: int = 0,
        extractor: str = "",
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                insert into jobs(
                    job_id, kind, state, pid, seed, extractor, created_at
                ) values(?, ?, ?, 0, ?, ?, ?)
                """,
                (job_id, kind, state, seed, extractor, _now()),
            )
            self._conn.commit()

    def update_job(self, job_id: str, **fields: object) -> None:
        allowed = {"state", "pid", "run_id", "model_id", "error", "finished_at"}
        unknown = set(fields) - allowed
        if unknown:
            raise ValueError(f"unknown job fields: {sorted(unknown)}")
        if not fields:
            return
        assignments = ", ".join(f"{name} = ?" for name in fields)
        with self._lock:
            self._conn.execute(
                f"update jobs set {assignments} where job_id = ?",
                (*fields.values(), job_id),
            )
            self._conn.commit()

    def get_job(self, job_id: str) -> dict[str, object] | None:
        with self._lock:
            row = self._conn.execute("select * from jobs where job_id = ?", (job_id,)).fetchone()
        return dict(row) if row is not None else None

    def list_jobs(self) -> list[dict[str, object]]:
        with self._lock:
            rows = self._conn.execute("select * from jobs order by created_at, job_id").fetchall()
        return [dict(row) for row in rows]

    def put_shadow_result(
        self,
        *,
        observation_id: str,
        model_id: str,
        scene_object_id: str,
        parent_label: str,
        subclass: str,
        effective_label: str,
        accepted: bool,
        advisory: bool,
        score: float,
        margin: float,
        prototype_cosine: float,
        elapsed_ms: float,
    ) -> bool:
        """Record one shadow score. A repeat for the same model does not replace it."""

        with self._lock:
            cursor = self._conn.execute(
                """
                insert or ignore into shadow_results(
                    observation_id, model_id, scene_object_id, parent_label, subclass,
                    effective_label, accepted, advisory, score, margin, prototype_cosine,
                    elapsed_ms, created_at
                ) values(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    observation_id,
                    model_id,
                    scene_object_id,
                    parent_label,
                    subclass,
                    effective_label,
                    1 if accepted else 0,
                    1 if advisory else 0,
                    float(score),
                    float(margin),
                    float(prototype_cosine),
                    float(elapsed_ms),
                    _now(),
                ),
            )
            self._conn.commit()
            return cursor.rowcount == 1

    def shadow_agreement(self, scene_object_id: str, model_id: str) -> int:
        """Largest number of accepted, non-advisory scores that share one subclass."""

        with self._lock:
            row = self._conn.execute(
                """
                select count(*) from shadow_results
                where scene_object_id = ? and model_id = ? and accepted = 1 and advisory = 0
                group by effective_label
                order by count(*) desc
                limit 1
                """,
                (scene_object_id, model_id),
            ).fetchone()
        return int(row[0]) if row is not None else 0

    def shadow_summary(self) -> dict[str, object]:
        with self._lock:
            row = self._conn.execute(
                """
                select
                    count(*) as scores,
                    coalesce(sum(case when accepted = 1 and advisory = 0 then 1 else 0 end), 0) as accepted,
                    coalesce(sum(case when accepted = 0 then 1 else 0 end), 0) as rejected,
                    coalesce(sum(advisory), 0) as advisory,
                    coalesce(avg(elapsed_ms), 0) as mean_elapsed_ms
                from shadow_results
                """
            ).fetchone()
        return {
            "scores": int(row["scores"]),
            "accepted": int(row["accepted"]),
            "rejected": int(row["rejected"]),
            "advisory": int(row["advisory"]),
            "mean_elapsed_ms": float(row["mean_elapsed_ms"]),
        }

    def running_job(self) -> dict[str, object] | None:
        with self._lock:
            row = self._conn.execute(
                "select * from jobs where state = 'running' order by created_at desc limit 1"
            ).fetchone()
        return dict(row) if row is not None else None

    def get_model(self, model_id: str) -> dict[str, object] | None:
        with self._lock:
            row = self._conn.execute("select * from models where model_id = ?", (model_id,)).fetchone()
        return dict(row) if row is not None else None

    def activation(self, pipeline_id: str) -> tuple[str, str]:
        with self._lock:
            row = self._conn.execute(
                "select active_model_id, previous_model_id from activation where pipeline_id = ?",
                (pipeline_id,),
            ).fetchone()
        if row is None:
            return "", ""
        return str(row["active_model_id"]), str(row["previous_model_id"])

    def activate(self, model_id: str) -> str:
        """Point the pipeline at ``model_id`` and remember the previous active id."""

        with self._lock:
            try:
                self._conn.execute("begin immediate")
                row = self._conn.execute(
                    "select pipeline_id from models where model_id = ?",
                    (model_id,),
                ).fetchone()
                if row is None:
                    raise KeyError(model_id)
                pipeline_id = str(row["pipeline_id"])
                current = self._conn.execute(
                    "select active_model_id from activation where pipeline_id = ?",
                    (pipeline_id,),
                ).fetchone()
                previous = str(current["active_model_id"]) if current is not None else ""
                if previous and previous != model_id:
                    self._conn.execute(
                        "update models set state = 'candidate' where model_id = ?",
                        (previous,),
                    )
                self._conn.execute("update models set state = 'active' where model_id = ?", (model_id,))
                self._conn.execute(
                    """
                    insert into activation(pipeline_id, active_model_id, previous_model_id)
                    values(?, ?, ?)
                    on conflict(pipeline_id) do update set
                        active_model_id = excluded.active_model_id,
                        previous_model_id = excluded.previous_model_id
                    """,
                    (pipeline_id, model_id, previous),
                )
                self._conn.execute("commit")
            except Exception:
                self._conn.execute("rollback")
                raise
        return previous

    def rollback(self, pipeline_id: str) -> str:
        """Restore the model that was active before the latest activation."""

        with self._lock:
            try:
                self._conn.execute("begin immediate")
                row = self._conn.execute(
                    "select active_model_id, previous_model_id from activation where pipeline_id = ?",
                    (pipeline_id,),
                ).fetchone()
                if row is None or not row["previous_model_id"]:
                    raise ArtifactError(f"{pipeline_id} has no model to restore")
                restored = str(row["previous_model_id"])
                current = str(row["active_model_id"])
                self._conn.execute("update models set state = 'candidate' where model_id = ?", (current,))
                self._conn.execute("update models set state = 'active' where model_id = ?", (restored,))
                self._conn.execute(
                    """
                    update activation
                    set active_model_id = ?, previous_model_id = ?
                    where pipeline_id = ?
                    """,
                    (restored, current, pipeline_id),
                )
                self._conn.execute("commit")
            except Exception:
                self._conn.execute("rollback")
                raise
        return restored
