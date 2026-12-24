from __future__ import annotations

import base64
import contextlib
import hashlib
import http.client
import json
import sqlite3
import threading
import logging
import queue
import re
import itertools
import multiprocessing
import time
import weakref
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from collections.abc import Callable
from typing import Any, Iterable, Iterator, Mapping, Protocol, Sequence
from urllib.parse import urlsplit

import numpy as np
import cv2

from .config import SemanticSearchConfig
from .event_store.gallery import CLASSIFIER_GALLERY_SQL
from .event_store.incident_priority import LEVELS as PRIORITY_LEVELS
from .incident_utils import event_snapshot_path
from . import semantic_changes as changes
from .semantic_attributes import (
    DEFAULT_PERSON_ATTRIBUTES,
    AttributeBank,
    AttributeCalibration,
    AttributeCalibrationError,
    attribute_catalog,
    attribute_mask,
    attribute_tags,
    build_attribute_bank,
    class_probabilities,
    gated_probabilities,
    load_attribute_calibration,
)
from .main_database import connect_main_database, create_index_logged
from .media_storage import MediaStorageRegistry
from .schema_bootstrap import schema_bootstrap
from .schema_migrations import (
    MEDIA_FAILURE_REVISION, MEDIA_FAILURE_TABLE, SchemaMigrationError, ensure_standalone_blocks, preflight_schema,
)
from .openclip_tokenizer import OpenClipBpeTokenizer

LOGGER = logging.getLogger("uvicorn.error")
SEMANTIC_WORKER_START_TIMEOUT_SECONDS = 60.0
SEMANTIC_WORKER_REQUEST_TIMEOUT_SECONDS = 60.0
SEMANTIC_WORKER_RETRY_INITIAL_SECONDS = 15.0
SEMANTIC_WORKER_RETRY_MAX_SECONDS = 300.0
SEMANTIC_WORKER_CONFIGURED_DEVICE_ATTEMPTS = 2
SEMANTIC_WORKER_FALLBACK_DELAY_SECONDS = 1.0
MODEL_FINGERPRINT_CHUNK_SIZE = 1024 * 1024
SEMANTIC_BACKFILL_RETRY_SECONDS = 5.0
SEMANTIC_MEDIA_QUARANTINE_ATTEMPTS = 3
SEMANTIC_MEDIA_QUARANTINE_RETRY_SECONDS = 15 * 60.0
SEMANTIC_MEDIA_RETRY_MAX_SECONDS = 24 * 60 * 60.0
OLLAMA_SEARCH_QUERY_PREFIX = "task: search result | query: "
OLLAMA_JPEG_QUALITY = 90
OLLAMA_MAX_IMAGE_EDGE = 768
OLLAMA_IMAGE_BATCH_SIZE = 8
OLLAMA_KEEP_ALIVE = "30m"
OLLAMA_MAX_RESPONSE_BYTES = 8 * 1024 * 1024


# Ranks an attribute-only search (no description) among matching people.
ATTRIBUTE_ONLY_QUERY = "a photo of a person"


class SemanticAttributeError(ValueError):
    """Requested person attributes are unknown, uncalibrated, or turned off."""


class SemanticInferenceError(RuntimeError):
    """A valid worker response reporting a deterministic inference failure."""


@dataclass(frozen=True)
class SemanticModelIdentity:
    implementation: str
    model_fingerprint: str
    preprocessing_fingerprint: str
    dimensions: int

    @property
    def vector_key(self) -> tuple[str, str]:
        """Match the database key even when a standalone fingerprint contains a colon."""
        return self.model_fingerprint, self.preprocessing_fingerprint

    @property
    def generation(self) -> str:
        return f"{self.model_fingerprint}:{self.preprocessing_fingerprint}"


@dataclass(frozen=True)
class SemanticBackfillState:
    """Durable cursor for one image generation's historical walk."""

    before_created_at: str | None = None
    before_id: int | None = None
    head_created_at: str | None = None
    head_id: int | None = None
    complete: bool = False


@dataclass(frozen=True)
class SemanticEvidence:
    event_id: int
    camera_id: str
    captured_at: str
    source_kind: str
    source_key: str
    image_path: str
    object_label: str = ""
    bbox: tuple[int, int, int, int] | None = None
    evidence_revision: int = 0
    observation_id: str = ""


@dataclass(frozen=True)
class SemanticSearchHit:
    event_id: int
    camera_id: str
    captured_at: str
    source_kind: str
    source_key: str
    image_path: str
    object_label: str
    bbox: tuple[int, int, int, int] | None
    score: float
    rank_score: float | None = None
    match_strength: str = "visual_similarity"
    component_scores: Mapping[str, float] | None = None
    observation_id: str = ""
    attributes: Mapping[str, float] | None = None


@dataclass(frozen=True)
class SemanticAttributeQuery:
    """Person attributes to require during a search and to tag hits with.

    For ``required`` attributes, only their groups' prototypes join the query
    matrix, so the filter comes from the same multiply as the prompt scores.
    Returned person hits are tagged from their own vectors afterwards. Only
    crops with a usable box at least ``min_crop_height`` tall (and at least
    1 px) are matched or tagged: the population calibration can label.
    """

    bank: AttributeBank
    required: tuple[str, ...] = ()
    min_crop_height: int = 0


@dataclass(frozen=True)
class SemanticQueryPlan:
    """A bounded set of prompts used to evaluate a compound visual query."""

    original: str
    prompts: Mapping[str, str]
    required: tuple[str, ...] = ()
    contradictions: tuple[str, ...] = ()

    @property
    def composed(self) -> bool:
        return bool(self.required)


@dataclass
class _SemanticVectorCache:
    """Exact vectors for one model generation plus a bounded live delta.

    Holds the rows captured at or after ``horizon`` (all rows when it is
    empty), as stored: float16. ``captured`` is each row's capture time in
    epoch seconds (NaN when it does not parse) for a date prefilter that SQL
    then checks exactly. ``overrides`` are rows re-read after an in-process
    write, at any capture time: (vector, captured).
    """

    generation: tuple[str, str]
    dimensions: int
    row_ids: np.ndarray
    vectors: np.ndarray
    captured: np.ndarray
    positions: dict[int, int]
    signature: tuple[int, int]
    expected_signature: tuple[int, int]
    built_monotonic: float
    horizon: str = ""
    window_days: int = 0
    older_rows: int = 0
    overrides: dict[int, tuple[np.ndarray, float]] = field(default_factory=dict)
    dirty_event_ids: set[int] = field(default_factory=set)
    force_rebuild: bool = False
    build_reason: str = ""
    build_ms: dict[str, float] = field(default_factory=dict)
    revisions: changes.Revisions | None = None

    @property
    def bytes(self) -> int:
        return int(self.row_ids.nbytes + self.vectors.nbytes + self.captured.nbytes) + sum(
            int(vector.nbytes) for vector, _captured in self.overrides.values()
        )


SEMANTIC_COLORS = (
    "black", "blue", "brown", "gold", "gray", "green", "grey",
    "orange", "red", "silver", "white", "yellow",
)
SEMANTIC_VEHICLE_WORDS = frozenset({
    "bus", "car", "cars", "motorcycle", "pickup", "suv", "truck",
    "trucks", "van", "vehicle", "vehicles",
})


def semantic_query_plan(query: str) -> SemanticQueryPlan:
    """Decompose color-qualified vehicle searches without pretending to parse NLP.

    This intentionally handles only a high-confidence grammar. Unknown queries
    retain the original single-vector behavior instead of receiving guessed
    semantics.
    """
    original = " ".join(str(query).strip().split())
    lowered = original.lower()
    words = lowered.replace("-", " ").split()
    colors = [color for color in SEMANTIC_COLORS if color in words]
    if len(colors) != 1 or not SEMANTIC_VEHICLE_WORDS.intersection(words):
        return SemanticQueryPlan(original, {"full": original})
    color = colors[0]
    subject_words = [word for word in words if word != color]
    while subject_words and subject_words[0] in {"a", "an", "the"}:
        subject_words.pop(0)
    subject = " ".join(subject_words).strip()
    if not subject:
        return SemanticQueryPlan(original, {"full": original})
    prompts: dict[str, str] = {
        "full": original,
        "subject": f"a {subject}",
        "attribute": f"a {color} vehicle",
    }
    contradictions: list[str] = []
    for other in SEMANTIC_COLORS:
        if other in {color, "grey" if color == "gray" else "gray" if color == "grey" else ""}:
            continue
        name = f"not_{other}"
        prompts[name] = f"a {other} vehicle"
        contradictions.append(name)
    return SemanticQueryPlan(
        original,
        prompts,
        required=("subject", "attribute"),
        contradictions=tuple(contradictions),
    )


def semantic_event_objects(event: dict[str, Any]) -> list[dict[str, Any]]:
    """Return actual labeled detections, excluding motion/audit metadata."""
    raw_objects: object = event.get("objects")
    if not isinstance(raw_objects, list):
        try:
            raw_objects = json.loads(str(event.get("objects_json") or "[]"))
        except (TypeError, json.JSONDecodeError):
            raw_objects = []
    if not isinstance(raw_objects, list):
        return []
    return [
        item for item in raw_objects
        if isinstance(item, dict)
        and str(item.get("label") or "").strip()
        and item.get("snapshot_visible") is not False
    ]


def semantic_event_searchable(event: dict[str, Any]) -> bool:
    """Search observed evidence independently of recording and alert decisions."""
    return bool(event.get("snapshot_path")) and bool(semantic_event_objects(event))


def semantic_object_bbox(item: dict[str, Any]) -> tuple[float, float, float, float] | None:
    """Return a finite, positive detection box without assuming snapshot dimensions."""
    raw_bbox = item.get("bbox") or item.get("box")
    if isinstance(raw_bbox, dict):
        raw_coordinates = tuple(raw_bbox.get(key) for key in ("x1", "y1", "x2", "y2"))
    elif isinstance(raw_bbox, (list, tuple)) and len(raw_bbox) == 4:
        raw_coordinates = tuple(raw_bbox)
    else:
        return None
    try:
        coordinates = tuple(float(value) for value in raw_coordinates)
    except (TypeError, ValueError, OverflowError):
        return None
    if not all(np.isfinite(value) for value in coordinates):
        return None
    x1, y1, x2, y2 = coordinates
    return coordinates if x2 > x1 and y2 > y1 else None


def semantic_object_crop_candidates(
    objects: Sequence[dict[str, Any]],
    limit: int,
) -> list[tuple[int, dict[str, Any], tuple[float, float, float, float]]]:
    """Choose stable, highest-confidence crop candidates within the configured cap."""
    candidates: list[
        tuple[float, int, dict[str, Any], tuple[float, float, float, float]]
    ] = []
    for index, item in enumerate(objects):
        coordinates = semantic_object_bbox(item)
        if coordinates is None:
            continue
        try:
            confidence = float(item.get("confidence") or 0)
        except (TypeError, ValueError, OverflowError):
            confidence = 0.0
        candidates.append(
            (confidence if np.isfinite(confidence) else 0.0, index, item, coordinates)
        )
    candidates.sort(key=lambda candidate: (-candidate[0], candidate[1]))
    return [
        (index, item, coordinates)
        for _confidence, index, item, coordinates in candidates[:max(0, int(limit))]
    ]


def semantic_crop_source_key(index: int, item: dict[str, Any]) -> str:
    label = str(item.get("label") or "").strip().lower()
    signature = json.dumps(
        {
            "bbox": semantic_object_bbox(item),
            "width": item.get("detection_frame_width"),
            "height": item.get("detection_frame_height"),
        },
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")
    return f"{label}:{index}:{hashlib.sha256(signature).hexdigest()[:12]}"


def positive_dimension(value: object, fallback: int) -> float:
    try:
        number = float(value or fallback)
    except (TypeError, ValueError, OverflowError):
        return float(fallback)
    return number if np.isfinite(number) and number > 0 else float(fallback)


class SemanticEncoder(Protocol):
    @property
    def identity(self) -> SemanticModelIdentity: ...

    def encode_images(self, images: Sequence[np.ndarray]) -> np.ndarray: ...

    def encode_text(self, texts: Sequence[str]) -> np.ndarray: ...

    def close(self) -> None: ...


class SemanticTokenizer(Protocol):
    vocabulary_digest: str

    def __call__(self, texts: Sequence[str]) -> dict[str, np.ndarray]: ...


class OpenClipTokenizerAdapter:
    """Expose the legacy OpenCLIP tokenizer through the manifest input contract."""

    def __init__(self, path: Path, max_length: int) -> None:
        self._tokenizer = OpenClipBpeTokenizer(path, context_length=max_length)
        self.vocabulary_digest = self._tokenizer.vocabulary_digest

    def __call__(self, texts: Sequence[str]) -> dict[str, np.ndarray]:
        return {"input_ids": np.asarray(self._tokenizer(list(texts)), dtype=np.int64)}


def normalized_matrix(value: object, *, max_dimensions: int = 8192) -> np.ndarray:
    matrix = np.asarray(value, dtype=np.float32)
    if matrix.ndim == 1:
        matrix = matrix.reshape(1, -1)
    if matrix.ndim != 2 or matrix.shape[0] < 1 or not 0 < matrix.shape[1] <= max_dimensions:
        raise ValueError("semantic embeddings must be a non-empty 2D matrix")
    if not np.all(np.isfinite(matrix)):
        raise ValueError("semantic embeddings must contain only finite values")
    norms = np.linalg.norm(matrix, axis=1, keepdims=True)
    if np.any(norms <= 1e-9):
        raise ValueError("semantic embeddings must have non-zero magnitude")
    return np.ascontiguousarray(matrix / norms, dtype=np.float32)


_UTC_SECONDS = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|\+00:00)")


def _utc_epoch(text: object) -> float | None:
    """Epoch seconds of a UTC time written as SurvNG stores capture times.

    That is ``YYYY-MM-DDTHH:MM:SS``, optional fraction, then "Z" or "+00:00";
    anything else is None. SQL compares capture times as text. Between two
    strings of this shape, text order is time order except within the same
    second, which the cache's date prefilter allows for.
    """
    if not isinstance(text, str) or not _UTC_SECONDS.fullmatch(text):
        return None
    try:
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        return None


class SemanticIndex:
    """Durable multi-generation semantic evidence index.

    Embeddings remain local and are stored as normalized float16 vectors. Model
    generations remain isolated so incompatible vectors are never compared.
    """

    VECTOR_CACHE_MAX_BYTES = 512 * 1024 * 1024
    VECTOR_CACHE_MAX_DELTA_ROWS = 4_096
    # Also how often the window's start moves forward.
    VECTOR_CACHE_MAX_AGE_SECONDS = 6 * 60 * 60.0
    VECTOR_CACHE_RETRY_SECONDS = 5 * 60.0
    VECTOR_LOAD_BATCH_ROWS = 2_000
    WARM_SINGLE_SNAPSHOT_ROWS = 512
    WARM_INDEX_PAGE_ROWS = 4_096
    WARM_CATCHUP_PASSES = 3
    # float16 rows converted to float32 per block for scoring: numpy has no
    # fast float16 matrix product, and a block stays in the CPU cache.
    VECTOR_SCORE_BLOCK_ROWS = 8_192
    # Database vector reads per second until one is measured; sets the time
    # estimate shown before searching past the cached window.
    SCAN_ROWS_PER_SECOND = 30_000.0
    SCAN_RATE_MIN_ROWS = 10_000
    CONCURRENT_VECTOR_READS = 2
    # The cache's id -> position dict entry per row, roughly, in the budget.
    VECTOR_CACHE_ROW_INDEX_BYTES = 128
    COVERAGE_CACHE_SECONDS = 30.0

    @staticmethod
    def _event_matches(connection: sqlite3.Connection, event: dict[str, Any]) -> bool:
        columns = {row[1] for row in connection.execute("pragma table_info(events)")}
        guarded = [
            name for name in
            ("evidence_revision", "scene_media_revision", "snapshot_path")
            if name in columns
        ]
        row = connection.execute(
            f"select {','.join(['id', *guarded])} from events where id = ?", (int(event["id"]),),
        ).fetchone()
        return row is not None and all(
            row[name] == event.get(
                name, 0 if name in {"evidence_revision", "scene_media_revision"} else "",
            )
            for name in guarded
        )

    def __init__(
        self,
        database_path: Path,
        database_write_lock: threading.RLock | None = None,
        *,
        initial_warm_ready: Callable[[], bool] | None = None,
    ) -> None:
        self.database_path = Path(database_path)
        self._initial_warm_ready = initial_warm_ready
        self._deferring_warm = False
        self._lock = threading.Lock()
        self._database_write_lock = database_write_lock or threading.RLock()
        self._cache_lock = threading.RLock()
        self._vector_cache: _SemanticVectorCache | None = None
        self._warming = False
        self._pending_warm: tuple[str, str] | None = None
        self._cache_build_counts: dict[str, int] = {}
        self._vector_cache_disabled_until = 0.0
        # The window that failed to load; a quarantine holds off only it.
        self._vector_cache_disabled_window = 0
        self._vector_cache_error = ""
        # Days of recent vectors the cache holds; 0 holds the whole generation.
        self._cache_window_days = 0
        # Database reads of vectors the cache does not hold, at once. Searches
        # no longer wait in turn on the cache lock; these reads are large.
        self._scan_slots = threading.BoundedSemaphore(self.CONCURRENT_VECTOR_READS)
        self._scan_rows_per_second = self.SCAN_ROWS_PER_SECOND
        # The calling thread's stop check, set by the service's own threads so
        # a stop can abort the index's long reads on them (and nowhere else).
        self._thread_stop = threading.local()
        self._coverage_lock = threading.Lock()
        self._coverage_cache: dict[
            tuple[str, str] | None, tuple[float, int, dict[str, int]]
        ] = {}
        self._write_listeners: list[Callable[[SemanticModelIdentity | None, frozenset[int]], None]] = []
        self._crop_upserts_only: list[Callable[[SemanticModelIdentity | None, frozenset[int]], None]] = []
        self._crop_delete_lock = threading.Lock()
        self._pending_crop_deletes = 0
        self._init_db()

    def add_write_listener(
        self, listener: Callable[[SemanticModelIdentity | None, frozenset[int]], None],
        *, crop_upserts_only: bool = False,
    ) -> None:
        """Call ``listener(identity, event_ids)`` after committed vector changes.

        An identity of None applies to all generations. Crop subscribers skip
        unrelated upserts and guarded deletes limited to unlinked vectors.
        """
        with self._cache_lock:
            if listener not in self._write_listeners:
                self._write_listeners.append(listener)
                if crop_upserts_only:
                    self._crop_upserts_only.append(listener)

    def remove_write_listener(
        self, listener: Callable[[SemanticModelIdentity | None, frozenset[int]], None],
    ) -> None:
        with self._cache_lock:
            if listener in self._write_listeners:
                self._write_listeners.remove(listener)
            if listener in self._crop_upserts_only:
                self._crop_upserts_only.remove(listener)

    def _notify_write_listeners(
        self, identity: SemanticModelIdentity | None, event_ids: Iterable[int], *,
        crop_event_ids: frozenset[int] | None = None,
    ) -> None:
        all_ids = frozenset(event_ids)
        with self._cache_lock:
            listeners = [(listener, listener in self._crop_upserts_only) for listener in self._write_listeners]
        for listener, crop_only in listeners:
            ids = all_ids
            if crop_only and crop_event_ids is not None:
                if not crop_event_ids:
                    continue  # an empty notification would mean a source purge
                ids = crop_event_ids
            try:
                listener(identity, ids)
            except Exception:
                # A listener only wakes a background job; its failure must not
                # fail indexing, which has already committed.
                LOGGER.exception("semantic index write listener failed")

    def _connect(self) -> sqlite3.Connection:
        connection = connect_main_database(
            self.database_path, timeout=10.0, write_lock=self._database_write_lock, enable_foreign_keys=True,
        )
        connection.row_factory = sqlite3.Row
        return connection

    def _init_db(self) -> None:
        with schema_bootstrap(self.database_path), self._connect() as connection:
            version = preflight_schema(connection, "main", projection=True)
            if 0 < version < 4:
                raise SchemaMigrationError("open the event store to upgrade semantic retries first")
            connection.execute("pragma journal_mode = wal")
            connection.execute("pragma synchronous = normal")
            connection.execute(
                """
                create table if not exists semantic_embeddings (
                    id integer primary key autoincrement,
                    event_id integer not null,
                    camera_id text not null,
                    captured_at text not null,
                    source_kind text not null,
                    source_key text not null,
                    image_path text not null default '',
                    object_label text not null default '',
                    bbox_json text not null default '',
                    implementation text not null,
                    model_fingerprint text not null,
                    preprocessing_fingerprint text not null,
                    embedding_size integer not null,
                    embedding_blob blob not null,
                    created_at text not null,
                    evidence_revision integer not null default 0,
                    foreign key(event_id) references events(id) on delete cascade,
                    unique(
                        event_id, source_kind, source_key,
                        model_fingerprint, preprocessing_fingerprint
                    )
                )
                """
            )
            columns = {row[1] for row in connection.execute("pragma table_info(semantic_embeddings)")}
            if "observation_id" not in columns:
                connection.execute("alter table semantic_embeddings add column observation_id text not null default ''")
            connection.execute(
                """
                create index if not exists idx_semantic_generation_search
                on semantic_embeddings(
                    model_fingerprint, preprocessing_fingerprint,
                    captured_at desc, id desc
                )
                """
            )
            connection.execute(
                """
                create index if not exists idx_semantic_event
                on semantic_embeddings(event_id)
                """
            )
            # coverage() runs on full status reads. Covering the generation's event_id keeps
            # count(distinct event_id) on index pages instead of reading every
            # embedding row (each carries a multi-KB vector blob).
            create_index_logged(
                connection,
                "idx_semantic_generation_event",
                "create index if not exists idx_semantic_generation_event "
                "on semantic_embeddings(model_fingerprint, preprocessing_fingerprint, event_id)",
            )
            # Point lookups by observation must not scan a model generation.
            connection.execute(
                """
                create index if not exists idx_semantic_observation
                on semantic_embeddings(
                    observation_id, image_path, model_fingerprint, preprocessing_fingerprint
                )
                """
            )
            # Search suppresses an event-cover crop when independently retained
            # scene evidence represents the same box.  This partial index keeps
            # that correlated existence check bounded to one event instead of
            # walking a model generation for every candidate row.
            connection.execute(
                """
                create index if not exists idx_semantic_retained_cover
                on semantic_embeddings(
                    event_id, image_path, bbox_json,
                    model_fingerprint, preprocessing_fingerprint
                ) where observation_id <> ''
                """
            )
            connection.execute("""
                create table if not exists semantic_projection_receipts (
                    event_id integer not null references events(id) on delete cascade,
                    model_fingerprint text not null, preprocessing_fingerprint text not null,
                    evidence_revision integer not null, image_path text not null,
                    plan_key text not null, outcome_json text not null,
                    primary key(event_id,model_fingerprint,preprocessing_fingerprint)
                )
            """)
            connection.execute("""
                create table if not exists semantic_generation_sources (
                    image_contract text primary key,
                    implementation text not null,
                    model_fingerprint text not null,
                    preprocessing_fingerprint text not null,
                    dimensions integer not null
                )
            """)
            connection.execute("""
                create table if not exists semantic_backfill_state (
                    model_fingerprint text not null,
                    preprocessing_fingerprint text not null,
                    before_created_at text,
                    before_id integer,
                    head_created_at text,
                    head_id integer,
                    complete integer not null default 0,
                    primary key (model_fingerprint, preprocessing_fingerprint)
                )
            """)
            # Offline tools can use a bare events table without adopting the
            # main database. Only the event store can migrate a versioned file.
            if not version:
                connection.execute(MEDIA_FAILURE_TABLE)
                MEDIA_FAILURE_REVISION.apply(connection, "main")
                ensure_standalone_blocks(connection)
            self._tracked_vectors = changes.install_stamps(connection)

    def upsert(
        self,
        evidence: Iterable[SemanticEvidence],
        embeddings: object,
        identity: SemanticModelIdentity,
        *,
        expected_event: dict[str, Any] | None = None,
        reconcile_sources: dict[str, set[str]] | None = None,
        projection_receipt: dict[str, Any] | None = None,
        expected_observation: dict[str, Any] | None = None,
    ) -> int:
        records = list(evidence)
        if projection_receipt is not None and expected_event is None:
            raise ValueError("projection completion requires an authoritative event guard")
        if not records and not reconcile_sources and projection_receipt is None:
            return 0
        vectors = normalized_matrix(embeddings) if records else np.empty((0, identity.dimensions))
        if vectors.shape != (len(records), identity.dimensions):
            raise ValueError("semantic evidence and embedding dimensions do not match")
        now = datetime.now(timezone.utc).isoformat()
        prepared: list[tuple[Any, ...]] = []
        for record, vector in zip(records, vectors, strict=True):
            bbox_json = json.dumps(record.bbox, separators=(",", ":")) if record.bbox else ""
            prepared.append((
                int(record.event_id), str(record.camera_id), str(record.captured_at),
                str(record.source_kind), str(record.source_key), str(record.image_path),
                str(record.object_label).strip().lower(), bbox_json,
                identity.implementation, identity.model_fingerprint,
                identity.preprocessing_fingerprint, identity.dimensions,
                np.ascontiguousarray(vector, dtype=np.float16).tobytes(), now,
                int(record.evidence_revision),
                str(record.observation_id),
            ))
        mutation_event_ids = {int(record.event_id) for record in records}
        if expected_event is not None:
            mutation_event_ids.add(int(expected_event["id"]))
        with self._lock, self._connect() as connection:
            connection.execute("begin immediate")
            if expected_event is not None:
                # Guard against an event commit that has not yet delivered its
                # outbox notification. In-memory tokens alone cannot see it.
                if not self._event_matches(connection, expected_event):
                    return 0
            if expected_observation is not None:
                if expected_observation.get("gallery_image_id"):
                    # Media may have expired or been superseded during encoding.
                    row = connection.execute(
                        "select g.snapshot_path, o.payload_json " + CLASSIFIER_GALLERY_SQL +
                        "and g.id=? and g.event_id=? and o.id=?",
                        (expected_observation["gallery_image_id"], expected_observation["event_id"],
                         expected_observation["id"])).fetchone()
                else:
                    row = connection.execute("select snapshot_path,payload_json from scene_observations where id=?",
                                             (expected_observation["id"],)).fetchone()
                if row is None or any(row[key] != expected_observation[key] for key in ("snapshot_path", "payload_json")):
                    return 0
            connection.executemany(
                """
                insert into semantic_embeddings (
                    event_id, camera_id, captured_at, source_kind, source_key,
                    image_path, object_label, bbox_json, implementation,
                    model_fingerprint, preprocessing_fingerprint, embedding_size,
                    embedding_blob, created_at, evidence_revision, observation_id
                ) values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                on conflict(
                    event_id, source_kind, source_key,
                    model_fingerprint, preprocessing_fingerprint
                ) do update set
                    camera_id=excluded.camera_id,
                    captured_at=excluded.captured_at,
                    image_path=excluded.image_path,
                    object_label=excluded.object_label,
                    bbox_json=excluded.bbox_json,
                    embedding_size=excluded.embedding_size,
                    embedding_blob=excluded.embedding_blob,
                    created_at=excluded.created_at,
                    evidence_revision=excluded.evidence_revision,
                    observation_id=excluded.observation_id
                """,
                prepared,
            )
            if expected_event is not None:
                for source_kind, desired_keys in (reconcile_sources or {}).items():
                    parameters: list[Any] = [
                        int(expected_event["id"]), identity.model_fingerprint,
                        identity.preprocessing_fingerprint, source_kind,
                    ]
                    clause = ""
                    if desired_keys:
                        clause = f" and source_key not in ({','.join('?' for _ in desired_keys)})"
                        parameters.extend(sorted(desired_keys))
                    connection.execute(
                        "delete from semantic_embeddings where event_id = ? "
                        "and model_fingerprint = ? and preprocessing_fingerprint = ? "
                        f"and source_kind = ? and observation_id=''{clause}", parameters,
                    )
            if projection_receipt is not None:
                receipt = dict(projection_receipt)
                previous = connection.execute(
                    """
                    select outcome_json from semantic_projection_receipts
                    where event_id=? and model_fingerprint=? and preprocessing_fingerprint=?
                    """,
                    (
                        int(expected_event["id"]),
                        identity.model_fingerprint,
                        identity.preprocessing_fingerprint,
                    ),
                ).fetchone()
                if previous is not None:
                    try:
                        previous_outcome = json.loads(previous["outcome_json"])
                    except (TypeError, json.JSONDecodeError):
                        previous_outcome = None
                    stored_revision = (
                        previous_outcome.get("skipped_scene_media_revision")
                        if isinstance(previous_outcome, dict) else None
                    )
                    # A cover rewrite shares this row. Keep terminal scene skips
                    # for the same scene-media revision, and drop them once that
                    # revision advances.
                    if (
                        isinstance(stored_revision, int)
                        and not isinstance(stored_revision, bool)
                        and stored_revision == int(expected_event.get("scene_media_revision") or 0)
                        and previous_outcome.get("skipped_observation_keys")
                    ):
                        receipt["skipped_observation_keys"] = previous_outcome["skipped_observation_keys"]
                        receipt["skipped_scene_media_revision"] = stored_revision
                connection.execute(
                    "insert or replace into semantic_projection_receipts values(?,?,?,?,?,?,?)",
                    (int(expected_event["id"]), identity.model_fingerprint, identity.preprocessing_fingerprint,
                     int(expected_event.get("evidence_revision") or 0), str(expected_event.get("snapshot_path") or ""),
                     receipt["plan_key"], json.dumps(receipt)),
                )
        if prepared or reconcile_sources:
            # A receipt alone changes no vectors. Publishing a new signature
            # for it could hide another connection's insert behind this write.
            self._record_cache_mutation(identity, mutation_event_ids)
            # Source kind belongs to the conflict key. Only a crop upsert
            # can replace a linked crop, even when it clears observation_id.
            # Source reconciliation above deletes only unlinked vectors.
            crop_ids = frozenset(int(row.event_id) for row in records if row.source_kind == "object_crop")
            self._notify_write_listeners(identity, mutation_event_ids, crop_event_ids=crop_ids)
        return len(prepared)

    def projection_receipt(self, event: dict[str, Any], identity: SemanticModelIdentity, plan_key: str):
        with self._connect() as connection:
            row = connection.execute(
                "select outcome_json from semantic_projection_receipts where event_id=? "
                "and model_fingerprint=? and preprocessing_fingerprint=? and evidence_revision=? "
                "and image_path=? and plan_key=?",
                (int(event["id"]), identity.model_fingerprint, identity.preprocessing_fingerprint,
                 int(event.get("evidence_revision") or 0), str(event.get("snapshot_path") or ""), plan_key),
            ).fetchone()
        return json.loads(row[0]) if row else None

    @staticmethod
    def _generation_signature(
        connection: sqlite3.Connection,
        identity: SemanticModelIdentity,
    ) -> tuple[int, int]:
        """Row count and newest id: a delete or insert by any connection.

        Both come from the generation index. Rewrites in place keep their
        ids. Local writes publish their affected events after commit. A
        tracked store also validates changed blocks before scoring,
        including rewrites from other processes. An older versioned file
        without markers is searched directly until its owner upgrades it.
        """
        row = connection.execute(
            """
            select count(*) as row_count, coalesce(max(id), 0) as maximum_id
            from semantic_embeddings
            where model_fingerprint = ? and preprocessing_fingerprint = ?
            """,
            (identity.model_fingerprint, identity.preprocessing_fingerprint),
        ).fetchone()
        return (
            int(row["row_count"] if row else 0),
            int(row["maximum_id"] if row else 0),
        )

    def bind_thread_stop(self, should_stop: Callable[[], bool] | None) -> None:
        """Let ``should_stop`` abort long index reads made on the calling thread."""
        self._thread_stop.check = should_stop

    def _record_cache_mutation(
        self,
        identity: SemanticModelIdentity,
        event_ids: Iterable[int] = (),
        *,
        force_rebuild: bool = False,
    ) -> None:
        """Publish an in-process semantic write to an already-loaded cache.

        Called after the write commits: marking the events before it would let
        a search reload them uncommitted and clear the mark. Until this runs, a
        search sees the cache as it was. A row rewritten across the window's
        start in that moment is missed by that search, not scored stale as a
        whole-generation cache would; the next search has it.
        """
        with self._cache_lock:
            cache = self._vector_cache
            if cache is None or cache.generation != identity.vector_key:
                return
            # A forced load replaces the entire cache from a new snapshot.
            # Its signature and dirty set will never be used for a refresh.
            if force_rebuild or cache.force_rebuild:
                cache.force_rebuild = True
                return
            dirty = {int(event_id) for event_id in event_ids if int(event_id) > 0}
            if self._tracked_vectors and cache.revisions is not None:
                # The next reader already checks its own signature and all
                # changed blocks. A count per committed write adds no proof.
                cache.dirty_event_ids.update(dirty)
                return
        # A cache without revisions needs a post-commit signature. A stop must not
        # wait for this potentially long statement.
        should_stop: Callable[[], bool] | None = getattr(self._thread_stop, "check", None)
        try:
            with self._connect() as connection:
                if should_stop is not None:
                    connection.set_progress_handler(lambda: int(should_stop()), 10_000)
                try:
                    signature = self._generation_signature(connection, identity)
                finally:
                    if should_stop is not None:
                        connection.set_progress_handler(None, 0)
        except sqlite3.OperationalError:
            if should_stop is None or not should_stop():
                raise
            with self._cache_lock:
                if self._vector_cache is cache:
                    cache.force_rebuild = True
            return
        with self._cache_lock:
            if self._vector_cache is not cache:
                return
            cache.expected_signature = signature
            cache.dirty_event_ids.update(dirty)

    @staticmethod
    def _cache_horizon(window_days: int) -> str:
        return (
            datetime.fromtimestamp(time.time() - window_days * 86_400.0, timezone.utc)
            .strftime("%Y-%m-%dT%H:%M:%S+00:00")
            if window_days > 0 else ""
        )

    def _cache_row_bytes(self, identity: SemanticModelIdentity) -> int:
        return (
            identity.dimensions * np.dtype(np.float16).itemsize
            + np.dtype(np.int64).itemsize + np.dtype(np.float64).itemsize
            + self.VECTOR_CACHE_ROW_INDEX_BYTES
        )

    def _check_cache_budget(self, identity: SemanticModelIdentity, window_days: int, rows: int) -> None:
        if rows * self._cache_row_bytes(identity) > self.VECTOR_CACHE_MAX_BYTES:
            raise MemoryError(
                f"the last {window_days} days of semantic vectors exceed the exact vector "
                "cache memory budget; lower semantic_search.search_cache_days"
                if window_days else
                "semantic generation exceeds the exact vector cache memory budget"
            )

    @staticmethod
    def _vector_batch(
        connection: sqlite3.Connection, ids: Sequence[int], generation: str, parameters: tuple[Any, ...],
    ) -> list[sqlite3.Row]:
        # Seek by rowid in increasing order, skipping unrelated generations
        # and history even across large ID gaps. No sort of BLOBs.
        first, last = int(ids[0]), int(ids[-1])
        keys: tuple[int, ...]
        if last - first + 1 == len(ids):
            selection = "id between ? and ?"
            keys = (first, last)
        else:
            selection = f"id in ({','.join('?' * len(ids))})"
            keys = tuple(map(int, ids))
        return connection.execute(
            "select id, captured_at, embedding_size, embedding_blob "
            f"from semantic_embeddings not indexed where {selection} and {generation} order by id",
            (*keys, *parameters),
        ).fetchall()

    @staticmethod
    def _decode_vectors(
        batch: list[sqlite3.Row], dimensions: int,
    ) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        rows = [
            row for row in batch
            if int(row[2] or 0) == dimensions
            and isinstance(row[3], bytes)
            and len(row[3]) == dimensions * 2
        ]
        vectors = np.frombuffer(
            b"".join(row[3] for row in rows), dtype=np.float16,
        ).reshape(len(rows), dimensions)
        usable = np.isfinite(vectors).all(axis=1)
        if not usable.all():
            rows = [row for row, keep in zip(rows, usable, strict=True) if keep]
            vectors = vectors[usable]
        ids = np.fromiter((row[0] for row in rows), dtype=np.int64, count=len(rows))
        captured = np.fromiter(
            (np.nan if epoch is None else epoch for epoch in (_utc_epoch(row[1]) for row in rows)),
            dtype=np.float64, count=len(rows),
        )
        return ids, vectors, captured

    def _build_vector_cache_locked(
        self,
        connection: sqlite3.Connection,
        identity: SemanticModelIdentity,
        signature: tuple[int, int],
        window_days: int | None = None,
        should_stop: Callable[[], bool] | None = None,
    ) -> _SemanticVectorCache:
        started = time.perf_counter()
        # Certify the start of the read. Even a caller without an explicit
        # transaction must not label older rows with a later commit's stamps.
        revisions = changes.revisions(connection) if self._tracked_vectors else None
        if window_days is None:
            window_days = self._cache_window_days
        horizon = self._cache_horizon(window_days)
        generation = (
            "model_fingerprint = ? and preprocessing_fingerprint = ?"
            + (" and captured_at >= ?" if horizon else "")
        )
        parameters: tuple[Any, ...] = (
            identity.model_fingerprint, identity.preprocessing_fingerprint,
            *((horizon,) if horizon else ()),
        )
        # Checked before any row reaches Python, since an install over the
        # budget tries again every VECTOR_CACHE_RETRY_SECONDS. The generation's
        # count is known; a window is counted only when the generation is over.
        if horizon and signature[0] * self._cache_row_bytes(identity) > self.VECTOR_CACHE_MAX_BYTES:
            row = connection.execute(
                f"select count(*) from semantic_embeddings where {generation}", parameters,
            ).fetchone()
            self._check_cache_budget(identity, window_days, int(row[0] if row else 0))
        else:
            self._check_cache_budget(identity, window_days, signature[0])
        # Sort only the IDs from the covering generation index. The BLOBs
        # live in the table, where neighboring IDs tend to share pages.
        row_ids = np.fromiter(
            (int(row[0]) for row in connection.execute(
                f"select id from semantic_embeddings where {generation}", parameters,
            )),
            dtype=np.int64,
        )
        row_ids.sort()
        row_count = len(row_ids)
        self._check_cache_budget(identity, window_days, row_count)
        ids_loaded = time.perf_counter()
        vectors = np.empty((row_count, identity.dimensions), dtype=np.float16)
        captured = np.empty(row_count, dtype=np.float64)
        loaded = np.zeros(row_count, dtype=bool)
        # Stay within SQLite's older 999-parameter limit, including filters.
        fetch_seconds = 0.0
        batch_rows = min(self.VECTOR_LOAD_BATCH_ROWS, 900)
        for offset in range(0, row_count, batch_rows):
            # Short statements may finish before SQLite's progress callback.
            if should_stop is not None and should_stop():
                raise sqlite3.OperationalError("interrupted")
            ids = row_ids[offset:offset + batch_rows]
            fetching = time.perf_counter()
            batch = self._vector_batch(connection, ids, generation, parameters)
            fetch_seconds += time.perf_counter() - fetching
            valid, batch_vectors, epochs = self._decode_vectors(batch, identity.dimensions)
            targets = (
                slice(offset, offset + len(ids)) if len(valid) == len(ids)
                else offset + np.searchsorted(ids, valid)
            )
            vectors[targets] = batch_vectors
            captured[targets] = epochs
            loaded[targets] = True
        if not loaded.all():
            # Unusable rows (and, outside a transaction, rows deleted since
            # the ids were read). Only then are the vectors copied, as before.
            row_ids = row_ids[loaded]
            vectors = vectors[loaded]
            captured = captured[loaded]
        positions = dict(zip(row_ids.tolist(), range(len(row_ids))))
        cache = _SemanticVectorCache(
            generation=identity.vector_key,
            dimensions=identity.dimensions,
            row_ids=row_ids,
            vectors=vectors,
            captured=captured,
            positions=positions,
            signature=signature,
            revisions=revisions,
            expected_signature=signature,
            built_monotonic=time.monotonic(),
            horizon=horizon,
            window_days=window_days,
            older_rows=max(0, signature[0] - row_count) if horizon else 0,
            build_ms={
                "ids_ms": round((ids_loaded - started) * 1000, 3),
                "vector_fetch_ms": round(fetch_seconds * 1000, 3),
                "materialize_ms": round((time.perf_counter() - ids_loaded - fetch_seconds) * 1000, 3),
            },
        )
        if should_stop is not None and should_stop():
            raise sqlite3.OperationalError("interrupted")
        self._vector_cache = cache
        self._vector_cache_error = ""
        return cache

    def _refresh_cache_events_locked(
        self,
        connection: sqlite3.Connection,
        cache: _SemanticVectorCache,
        identity: SemanticModelIdentity,
    ) -> bool:
        """Refresh local writes and check that they explain signature growth.

        Another connection can insert rows before this snapshot. Count every
        new id, including rows outside the window or unusable for scoring,
        before trusting the signature.
        """
        previous_count, previous_max = cache.signature
        new_rows = 0
        event_ids = sorted(cache.dirty_event_ids)
        cache.dirty_event_ids.clear()
        for offset in range(0, len(event_ids), 250):
            chunk = event_ids[offset:offset + 250]
            placeholders = ",".join("?" for _ in chunk)
            rows = connection.execute(
                "select id,captured_at,embedding_size,embedding_blob from semantic_embeddings "
                f"where event_id in ({placeholders}) and model_fingerprint=? "
                "and preprocessing_fingerprint=?",
                (*chunk, identity.model_fingerprint, identity.preprocessing_fingerprint),
            ).fetchall()
            for row in rows:
                row_id = int(row["id"])
                if row_id > previous_max:
                    new_rows += 1
                size = int(row["embedding_size"] or 0)
                raw = row["embedding_blob"]
                vector = (
                    np.frombuffer(raw, dtype=np.float16).astype(np.float32)
                    if size == identity.dimensions and isinstance(raw, bytes)
                    and len(raw) == size * 2 else None
                )
                if vector is None or not np.all(np.isfinite(vector)):
                    # Unusable now: its earlier vector must not be scored, as
                    # the database read skips it. Only a loaded row needs a
                    # rebuild to leave it out.
                    cache.overrides.pop(row_id, None)
                    if row_id in cache.positions:
                        cache.force_rebuild = True
                    continue
                if (
                    cache.horizon
                    and str(row["captured_at"]) < cache.horizon
                    and row_id not in cache.positions
                ):
                    # Before the window and not cached: searches read it from
                    # the database. A cached row moved there stays, so its
                    # cached copy is replaced.
                    cache.overrides.pop(row_id, None)
                    continue
                epoch = _utc_epoch(row["captured_at"])
                cache.overrides[row_id] = (
                    vector, float("nan") if epoch is None else epoch,
                )
        count, newest = cache.expected_signature
        if count > previous_count + new_rows:
            return False
        if newest - previous_max <= new_rows:
            # No gap between refreshed ids for an external insert to occupy.
            return True
        if not new_rows:
            return False
        # An external delete and insert can cancel out in the count, with a
        # local insert accounting for the newest id. Gaps can also be harmless
        # (upserts or other generations). Check just the new rowid range in
        # this snapshot, bounding work even across a long gap between loads.
        checked, matching = connection.execute(
            "select count(*), sum(model_fingerprint=? and preprocessing_fingerprint=?) "
            "from (select model_fingerprint, preprocessing_fingerprint "
            "from semantic_embeddings not indexed where id > ? and id <= ? limit ?)",
            (identity.model_fingerprint, identity.preprocessing_fingerprint,
             previous_max, newest, self.VECTOR_CACHE_MAX_DELTA_ROWS + 1),
        ).fetchone()
        return checked <= self.VECTOR_CACHE_MAX_DELTA_ROWS and matching == new_rows

    @staticmethod
    def _block_slice(row_ids: np.ndarray, block: int) -> slice:
        first = block << changes.BLOCK_SHIFT
        last = first + changes.BLOCK_ROWS - 1
        return slice(np.searchsorted(row_ids, first), np.searchsorted(row_ids, last, side="right"))

    def _validate_cache_blocks_locked(
        self, connection: sqlite3.Connection, cache: _SemanticVectorCache, identity: SemanticModelIdentity,
    ) -> bool:
        """Check even same-count, same-id external rewrites in this search's snapshot.

        A local delta can share a block with unreported external changes. Never
        acknowledge its new stamp without comparing the rest of that block.
        """
        if cache.revisions is None:
            return True
        current = changes.revisions(connection)
        dirty = cache.revisions.changed(current)
        if len(dirty) * changes.BLOCK_ROWS > self.VECTOR_CACHE_MAX_DELTA_ROWS:
            return False
        for block in dirty:
            generation = (identity.model_fingerprint, identity.preprocessing_fingerprint)
            _, batch = changes.reload_block(connection, generation, cache.horizon, block)
            ids, vectors, epochs = self._decode_vectors(batch, identity.dimensions)
            expected = set(cache.row_ids[self._block_slice(cache.row_ids, block)])
            expected.update(key for key in cache.overrides if key >> changes.BLOCK_SHIFT == block)
            if expected != set(ids):
                return False
            for row_id, vector, epoch in zip(ids, vectors, epochs, strict=True):
                if row_id in cache.overrides:
                    cached, captured = cache.overrides[row_id]
                else:
                    position = cache.positions[row_id]
                    cached, captured = cache.vectors[position], cache.captured[position]
                if not np.array_equal(vector, cached) or not (
                    epoch == captured or (np.isnan(epoch) and np.isnan(captured))
                ):
                    return False
        cache.revisions = current
        return True

    def _quarantined(self, now: float, window_days: int) -> bool:
        """Whether a recent failure to load this window holds off loading it."""
        return (
            now < self._vector_cache_disabled_until
            and self._vector_cache_disabled_window == window_days
        )

    def set_cache_window_days(self, days: int) -> None:
        """Hold the last ``days`` of vectors in the cache (0: the whole generation).

        Searches reaching further back read the older vectors from the
        database. A change rebuilds the cache on its next use and retries a
        cache that did not fit the old window.
        """
        days = max(0, int(days))
        # Without the cache lock: a cache load holds it for seconds, and the
        # service applies its window while holding its own lifecycle locks.
        # The next load compares the cache's window with this one.
        self._cache_window_days = days

    def _rebuild_reason_locked(
        self, connection: sqlite3.Connection, identity: SemanticModelIdentity, window_days: int,
        signature: tuple[int, int] | None, *, unchanged: bool = False,
    ) -> str:
        """Check the loaded cache and apply a bounded live delta when possible.

        A large background warm uses transactional block validation instead
        of holding a reader for the generation-wide count. An unchanged cache
        keeps its previous signature. A tracked delta uses the signature of
        the same snapshot that validates its events and changed blocks.
        """
        cache = self._vector_cache
        if cache is None:
            return "signature" if self._pending_warm == identity.vector_key else "cold"
        if cache.generation != identity.vector_key or cache.dimensions != identity.dimensions:
            return "generation"
        if cache.force_rebuild:
            return "forced"
        if cache.window_days != window_days:
            return "window"
        if signature is not None and signature != cache.expected_signature:
            if not (self._tracked_vectors and cache.revisions is not None and cache.dirty_event_ids):
                return "signature"
            cache.expected_signature = signature
        if time.monotonic() - cache.built_monotonic >= self.VECTOR_CACHE_MAX_AGE_SECONDS:
            return "age"
        if max(len(cache.dirty_event_ids), len(cache.overrides)) > self.VECTOR_CACHE_MAX_DELTA_ROWS:
            return "delta_limit"
        if unchanged:
            return ""
        if signature is None:
            # Even a local write can change totals outside the cache window.
            # Without an exact count, let the paged build recount changes.
            return "" if cache.revisions == changes.revisions(connection) else "signature"
        refreshed = not cache.dirty_event_ids or self._refresh_cache_events_locked(connection, cache, identity)
        if cache.force_rebuild:
            return "unusable_vector"
        if len(cache.overrides) > self.VECTOR_CACHE_MAX_DELTA_ROWS:
            return "delta_limit"
        if not refreshed or not self._validate_cache_blocks_locked(connection, cache, identity):
            return "signature"
        cache.signature = cache.expected_signature
        return ""

    def _vector_cache_locked(
        self,
        connection: sqlite3.Connection,
        identity: SemanticModelIdentity,
        *,
        should_stop: Callable[[], bool] | None = None,
        small_warm: bool = False,
    ) -> _SemanticVectorCache | None:
        # A foreground search racing a warm scores its own snapshot
        # directly. It must neither wait for nor duplicate the private build.
        window_days = self._cache_window_days
        if self._warming or self._quarantined(time.monotonic(), window_days):
            return None
        started = time.perf_counter()
        try:
            cache = self._vector_cache
            # Another search may have retired the matrix between our
            # pre-warm check and acquiring the lock. Score this snapshot
            # directly instead of rebuilding the full generation under it.
            if not small_warm and cache is None and self._pending_warm == identity.vector_key:
                return None
            signature = None
            if (
                self._tracked_vectors and cache is not None and cache.generation == identity.vector_key
                and cache.revisions is not None
            ):
                # Stamps cover all generations. A burst of unrelated writes
                # must not force a full locked rebuild for a foreground search.
                dirty = cache.revisions.changed(changes.revisions(connection))
                if not dirty and not cache.dirty_event_ids:
                    # The same schema and complete marker set certify unchanged
                    # membership, including older rows outside the cache window.
                    signature = cache.signature
                elif (not small_warm and cache.signature[0] > self.WARM_SINGLE_SNAPSHOT_ROWS
                      and len(dirty) * changes.BLOCK_ROWS > self.VECTOR_CACHE_MAX_DELTA_ROWS):
                    # The backfill thread can have exited. Drop the stale
                    # matrix now and recover before the next search snapshot.
                    self._vector_cache = None
                    self._pending_warm = identity.vector_key
                    return None
            unchanged = signature is not None
            if signature is None:
                signature = self._generation_signature(connection, identity)
            signature_ms = (time.perf_counter() - started) * 1000
            reason = self._rebuild_reason_locked(connection, identity, window_days, signature, unchanged=unchanged)
            if reason:
                # Let go of the old arrays first, so a rebuild does not hold
                # two caches at once (searches already scoring keep their
                # own view). A failed build leaves no cache either way.
                cache = None
                self._vector_cache = None
                cache = self._build_vector_cache_locked(connection, identity, signature, window_days, should_stop)
                cache.build_reason = reason
                self._pending_warm = None
                cache.build_ms["signature_ms"] = round(signature_ms, 3)
                self._cache_build_counts[reason] = self._cache_build_counts.get(reason, 0) + 1
        except (MemoryError, sqlite3.Error) as exc:
            if (
                isinstance(exc, sqlite3.OperationalError)
                and should_stop is not None
                and should_stop()
            ):
                # A requested stop aborted the load; it is not a cache failure.
                # An interrupted in-place refresh may have consumed its dirty
                # events, so the next load must rebuild rather than trust it.
                if self._vector_cache is not None:
                    self._vector_cache.force_rebuild = True
                raise
            self._disable_cache_locked(exc, window_days)
            return None
        return cache

    def _disable_cache_locked(self, exc: Exception, window_days: int) -> None:
        message = str(exc)
        repeat = message == self._vector_cache_error
        self._vector_cache = None
        self._vector_cache_error = message
        # A changed window may fit the budget and can retry immediately.
        self._vector_cache_disabled_window = window_days
        self._vector_cache_disabled_until = time.monotonic() + self.VECTOR_CACHE_RETRY_SECONDS
        if not repeat:
            LOGGER.warning(
                "semantic exact vector cache unavailable; scoring vectors from the database: %s",
                exc,
            )

    @contextlib.contextmanager
    def _warm_read(self, should_stop: Callable[[], bool] | None) -> Iterator[sqlite3.Connection]:
        # Closing a main connection ends and measures one real transaction.
        # The segmented path releases it before decoding or reading another chunk.
        if should_stop is not None and should_stop():
            raise sqlite3.OperationalError("interrupted")
        with self._connect() as connection:
            if should_stop is not None:
                connection.set_progress_handler(lambda: int(should_stop()), 10_000)
            try:
                connection.execute("begin")
                yield connection
            finally:
                if should_stop is not None:
                    connection.set_progress_handler(None, 0)

    @property
    def initial_warm_pending(self) -> bool:
        return self._initial_warm_ready is not None

    def warm_after_backfill(self, identity: SemanticModelIdentity, stop: threading.Event) -> None:
        ready = self._initial_warm_ready
        if ready is None:
            self.warm_search_cache(identity, should_stop=stop.is_set)
            return
        # Wait outside the cache lock and without holding a reader. Live
        # indexing continues, and searches can still score their own snapshot.
        self._deferring_warm = True
        try:
            while not ready():
                if stop.wait(1.0):
                    return
            if stop.is_set():
                return
            started = time.monotonic()
            self.warm_search_cache(identity, should_stop=stop.is_set)
            if not stop.is_set():
                self._initial_warm_ready = None
                LOGGER.info("Initial semantic cache pass finished in %.3fs", time.monotonic() - started)
        finally:
            self._deferring_warm = False

    def warm_search_cache(
        self,
        identity: SemanticModelIdentity,
        *,
        should_stop: Callable[[], bool] | None = None,
    ) -> None:
        """Warm large generations privately. Small loads still take one snapshot."""
        if not self._tracked_vectors:
            return
        started = time.perf_counter()
        generation = (identity.model_fingerprint, identity.preprocessing_fingerprint)
        incremental = False
        try:
            with self._cache_lock:
                window = self._cache_window_days
                if self._warming or self._quarantined(time.monotonic(), window):
                    return
                with self._warm_read(should_stop) as connection:
                    if (
                        not connection.execute(
                            "select 1 from semantic_embeddings where model_fingerprint=? "
                            "and preprocessing_fingerprint=? limit 1 offset ?",
                            (*generation, self.WARM_SINGLE_SNAPSHOT_ROWS),
                        ).fetchone()
                    ):
                        self._vector_cache_locked(connection, identity, should_stop=should_stop, small_warm=True)
                        return
                    self._warming = incremental = True
                    reason = self._rebuild_reason_locked(connection, identity, window, None)
                    if not reason:
                        return
                    # Release old arrays before allocating any private blocks.
                    self._vector_cache = None
                    baseline = changes.revisions(connection)
                    # A global rowid maximum is a primary-key seek. New rows
                    # (even inserts with older capture dates) join at catch-up.
                    maximum_id = connection.execute(
                        "select max(id) from semantic_embeddings not indexed"
                    ).fetchone()[0]
            self._warm_incremental(identity, window, baseline, maximum_id, reason, started, should_stop)
        except (MemoryError, sqlite3.Error) as exc:
            if isinstance(exc, sqlite3.OperationalError) and should_stop is not None and should_stop():
                # A stopped in-place refresh may already have consumed dirty events.
                if incremental:
                    with self._cache_lock:
                        if self._vector_cache is not None:
                            self._vector_cache.force_rebuild = True
                return
            if not incremental:
                raise
            with self._cache_lock:
                self._disable_cache_locked(exc, window)
        finally:
            if incremental:
                with self._cache_lock:
                    self._warming = False

    @staticmethod
    def _pack_blocks(
        parts: dict[int, tuple[np.ndarray, np.ndarray, np.ndarray]], dimensions: int,
    ) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        # Copy one block at a time and drop the source immediately.
        # Scoring keeps one compact, immutable, rowid-ordered matrix.
        count = sum(len(part[0]) for part in parts.values())
        row_ids = np.empty(count, dtype=np.int64)
        vectors = np.empty((count, dimensions), dtype=np.float16)
        captured = np.empty(count, dtype=np.float64)
        offset = 0
        for key in sorted(parts):
            ids_part, vectors_part, epochs_part = parts.pop(key)
            end = offset + len(ids_part)
            row_ids[offset:end] = ids_part
            vectors[offset:end] = vectors_part
            captured[offset:end] = epochs_part
            offset = end
        return row_ids, vectors, captured

    def _warm_incremental(
        self, identity: SemanticModelIdentity, window: int, baseline: changes.Revisions,
        maximum_id: int, reason: str, started: float, should_stop: Callable[[], bool] | None,
    ) -> None:
        """Converge on one exact snapshot without pinning it for the whole warm.

        The generation index paginates in a total order. Every row unchanged
        since baseline occurs once, even if other rows move. Any block which
        changed (including a newly inserted or now empty block) is replaced
        wholesale. The same argument applies to changes during those retries.
        """
        generation = (identity.model_fingerprint, identity.preprocessing_fingerprint)
        horizon = self._cache_horizon(window)
        index_started = time.perf_counter()
        signature_seconds = index_started - started
        blocks: dict[int, changes.VectorBlock] = {}
        cursor: tuple[str, int] | None = None
        selected = 0
        while True:
            if window != self._cache_window_days:
                return
            with self._warm_read(should_stop) as connection:
                page = changes.generation_page(
                    connection, generation, horizon, maximum_id, cursor, self.WARM_INDEX_PAGE_ROWS,
                )
            for row_id, _captured, in_window in page:
                key = row_id >> changes.BLOCK_SHIFT
                if key not in blocks:
                    blocks[key] = changes.VectorBlock()
                blocks[key].add(row_id, in_window)
                selected += in_window
            self._check_cache_budget(identity, window, selected)
            if len(page) < self.WARM_INDEX_PAGE_ROWS:
                break
            cursor = (page[-1][1], page[-1][0])
        ids_seconds = time.perf_counter() - index_started

        predicate = "model_fingerprint=? and preprocessing_fingerprint=? and captured_at >= ?"
        parts: dict[int, tuple[np.ndarray, np.ndarray, np.ndarray]] = {}
        fetch_seconds = 0.0
        for key in sorted(blocks):
            if window != self._cache_window_days:
                return
            ids = blocks[key].selected
            if not ids:
                continue
            # A moved row can have been seen twice during pagination.
            # Deduplicate here, then replace the entire dirty block below.
            fetching = time.perf_counter()
            with self._warm_read(should_stop) as connection:
                batch = self._vector_batch(connection, sorted(set(ids)), predicate, (*generation, horizon))
            fetch_seconds += time.perf_counter() - fetching
            parts[key] = self._decode_vectors(batch, identity.dimensions)

        # Keep independent blocks until a clean comparison. Retrying from
        # slices of a packed array would retain it throughout the next pack.
        for attempt in range(self.WARM_CATCHUP_PASSES + 1):
            if window != self._cache_window_days:
                return
            checking = time.perf_counter()
            with self._warm_read(should_stop) as connection:
                current = changes.revisions(connection)
            signature_seconds += time.perf_counter() - checking
            dirty = baseline.changed(current)
            if not dirty:
                break
            if attempt == self.WARM_CATCHUP_PASSES:
                raise sqlite3.OperationalError("semantic cache changed throughout bounded warmup")
            baseline = current
            for key in sorted(dirty):
                fetching = time.perf_counter()
                with self._warm_read(should_stop) as connection:
                    metadata, batch = changes.reload_block(connection, generation, horizon, key)
                fetch_seconds += time.perf_counter() - fetching
                if key in blocks:
                    selected -= len(blocks[key].selected)
                selected += len(metadata.selected)
                self._check_cache_budget(identity, window, selected)
                blocks[key] = metadata
                parts[key] = self._decode_vectors(batch, identity.dimensions)

        if window != self._cache_window_days or (should_stop is not None and should_stop()):
            return
        signature = (
            sum(block.count for block in blocks.values()),
            max((block.maximum for block in blocks.values() if block.count), default=0),
        )
        row_ids, vectors, captured = self._pack_blocks(parts, identity.dimensions)
        positions = dict(zip(row_ids.tolist(), range(len(row_ids))))
        # Acquire the cache lock BEFORE taking the publication snapshot.
        # Local writes commit before marking a cache dirty under this
        # lock. External changes are checked again in every search.
        with self._cache_lock:
            if window != self._cache_window_days:
                return
            checking = time.perf_counter()
            with self._warm_read(should_stop) as connection:
                final = changes.revisions(connection)
            signature_seconds += time.perf_counter() - checking
            if baseline.changed(final):
                # A late change may require an entirely different matrix
                # shape. Discard this private build and score exactly in SQL.
                raise sqlite3.OperationalError("semantic cache changed while packing vectors")
            if window != self._cache_window_days or (should_stop is not None and should_stop()):
                return
            elapsed = time.perf_counter() - started
            materialize = elapsed - ids_seconds - fetch_seconds - signature_seconds
            self._vector_cache = _SemanticVectorCache(
                generation=identity.vector_key, dimensions=identity.dimensions,
                row_ids=row_ids, vectors=vectors, captured=captured, positions=positions,
                signature=signature, expected_signature=signature, revisions=final,
                built_monotonic=time.monotonic(), horizon=horizon, window_days=window,
                older_rows=signature[0] - selected, build_reason=reason,
                build_ms={
                    "signature_ms": round(signature_seconds * 1000, 3),
                    "ids_ms": round(ids_seconds * 1000, 3),
                    "vector_fetch_ms": round(fetch_seconds * 1000, 3),
                    "materialize_ms": round(materialize * 1000, 3),
                    "elapsed_ms": round(elapsed * 1000, 3),
                },
            )
            self._cache_build_counts[reason] = self._cache_build_counts.get(reason, 0) + 1
            self._pending_warm = None
            self._vector_cache_error = ""

    def search_cache_status(
        self, identity: SemanticModelIdentity | None = None
    ) -> dict[str, Any]:
        with self._cache_lock:
            cache = self._vector_cache
            matching = bool(
                cache is not None
                and (identity is None or cache.generation == identity.vector_key)
            )
            ready = cache if matching else None
            # Unknown without a loaded cache: then every search reads all
            # vectors from the database.
            older_rows = ready.older_rows if ready is not None else None
            # The loaded cache's window until a changed one is loaded.
            window_days = ready.window_days if ready is not None else self._cache_window_days
            return {
                "mode": "exact_recent_window" if window_days else "exact_full_generation",
                "state": (
                    "ready" if matching
                    else "fallback" if self._quarantined(time.monotonic(), self._cache_window_days)
                    else "cold"
                ),
                "generation": ":".join(ready.generation) if ready is not None else "",
                "rows": len(ready.row_ids) if ready is not None else 0,
                "delta_rows": len(ready.overrides) if ready is not None else 0,
                "bytes": ready.bytes if ready is not None else 0,
                "build_counts": dict(self._cache_build_counts),
                "last_build": (
                    {"reason": ready.build_reason, **ready.build_ms} if ready is not None else None
                ),
                "error": self._vector_cache_error,
                "candidate_cap": None,
                # Searches from ``horizon`` on are scored in memory; earlier
                # vectors (``older_rows``, counted at the last rebuild) are
                # read from the database, in about ``older_read_seconds``.
                "window_days": window_days,
                "horizon": ready.horizon if ready is not None else "",
                "older_rows": older_rows,
                "older_read_seconds": (
                    None if older_rows is None
                    else round(older_rows / self._scan_rows_per_second, 1)
                ),
            }

    def search(
        self,
        query_embedding: object,
        identity: SemanticModelIdentity,
        *,
        query_plan: SemanticQueryPlan | None = None,
        priority: str = "",
        camera_ids: Sequence[str] = (),
        object_labels: Sequence[str] = (),
        source_kinds: Sequence[str] = (),
        exclude_event_ids: Sequence[int] = (),
        unique_events: bool = False,
        classifier_crops: bool = False,
        start_at: str = "",
        end_at: str = "",
        limit: int = 100,
        minimum_score: float = -1.0,
        timing: dict[str, float] | None = None,
        attributes: SemanticAttributeQuery | None = None,
    ) -> list[SemanticSearchHit]:
        """Rank evidence for a query; ``timing`` receives per-phase milliseconds."""
        started = time.perf_counter()
        marks = {"cache": started, "score": started, "database": started}
        scan_seconds = 0.0
        query = normalized_matrix(query_embedding)
        plan = query_plan or SemanticQueryPlan("", {"full": ""})
        component_names = tuple(plan.prompts)
        if query.shape != (len(component_names), identity.dimensions):
            raise ValueError("semantic query dimensions do not match the model")
        attribute_offset = len(component_names)
        if attributes is not None:
            full_prototypes = np.asarray(attributes.bank.prototypes, dtype=np.float32)
            if full_prototypes.ndim != 2 or full_prototypes.shape[1] != identity.dimensions:
                raise ValueError("attribute prototypes do not match the model")
        filter_bank = (
            attributes.bank.restricted(attributes.required)
            if attributes is not None and attributes.required else None
        )
        if filter_bank is not None:
            prototypes = np.asarray(filter_bank.prototypes, dtype=np.float32)
            query = np.vstack((query, prototypes))
            component_names = component_names + tuple(
                f"attribute:{index}" for index in range(prototypes.shape[0])
            )
        clauses = ["model_fingerprint = ?", "preprocessing_fingerprint = ?"]
        parameters: list[Any] = [
            identity.model_fingerprint,
            identity.preprocessing_fingerprint,
        ]
        label_clause: int | None = None
        if classifier_crops:
            # A classifier search still starts from an independently viewable
            # observation. Supplementary photos improve that object's crops
            # later without using up the search budget or displacing a hit.
            clauses.append("source_kind='object_crop' and observation_id!=''")
        if camera_ids:
            normalized_cameras = sorted({str(value) for value in camera_ids if str(value)})
            clauses.append(f"camera_id in ({','.join('?' for _ in normalized_cameras)})")
            parameters.extend(normalized_cameras)
        if object_labels:
            normalized_labels = sorted({str(value).strip().lower() for value in object_labels if str(value).strip()})
            label_clause = len(clauses)
            clauses.append(f"object_label in ({','.join('?' for _ in normalized_labels)})")
            parameters.extend(normalized_labels)
        if source_kinds:
            normalized_source_kinds = sorted({
                str(value).strip().lower()
                for value in source_kinds
                if str(value).strip()
            })
            if normalized_source_kinds:
                clauses.append(
                    f"source_kind in ({','.join('?' for _ in normalized_source_kinds)})"
                )
                parameters.extend(normalized_source_kinds)
        if exclude_event_ids:
            normalized_exclusions = sorted({
                int(value) for value in exclude_event_ids if int(value) > 0
            })
            if normalized_exclusions:
                clauses.append(
                    f"event_id not in ({','.join('?' for _ in normalized_exclusions)})"
                )
                parameters.extend(normalized_exclusions)
        if start_at:
            clauses.append("captured_at >= ?")
            parameters.append(str(start_at))
        if end_at:
            clauses.append("captured_at <= ?")
            parameters.append(str(end_at))
        if filter_bank is not None and attributes is not None:
            # Attributes describe a calibrated person crop. The person-label
            # clause is added below, once the effective label is known.
            clauses.append("source_kind = 'object_crop'")
            # A usable box at least the calibrated height: the crops the
            # calibration script could cut out and label.
            clauses.append(
                "(case when json_valid(bbox_json) "
                "and json_extract(bbox_json, '$[2]') > json_extract(bbox_json, '$[0]') then "
                "json_extract(bbox_json, '$[3]') - json_extract(bbox_json, '$[1]') "
                "else -1 end) >= ?"
            )
            parameters.append(max(1, int(attributes.min_crop_height)))
        # A range ending before the cache's window needs nothing from the
        # cache (a text comparison, as SQL makes it), so it neither takes the
        # cache lock nor waits for a load: it reads from the database like no
        # cache. Only when the loaded cache is for the current window, else
        # the search would never load a changed one.
        current = self._vector_cache
        # Without transactional markers, equal count/max cannot rule out
        # an external same-id rewrite. Versioned v4/v5 projections stay exact
        # without silently adopting the main store's migration.
        skip_cache = not self._tracked_vectors or (current is None and self._deferring_warm) or bool(
            end_at and current is not None and current.horizon
            and current.generation == identity.vector_key
            and not current.force_rebuild
            and current.window_days == self._cache_window_days
            and str(end_at) < current.horizon
        )
        # Not kept: a rebuild during a long database read must free the old arrays.
        del current
        if not skip_cache and self._pending_warm == identity.vector_key:
            # warm_search_cache serializes publication and coalesces concurrent
            # requests. Never hold the scoring snapshot during segmented reads.
            self.warm_search_cache(identity, should_stop=getattr(self._thread_stop, "check", None))
        with self._connect() as connection, contextlib.ExitStack() as cache_held:
            # Hold the cache lock from before the snapshot's first read, so the
            # cache is never refreshed from a snapshot older than writes it has
            # been told of. It is let go once the cache is read (below).
            if not skip_cache:
                cache_held.enter_context(self._cache_lock)
            connection.execute("begin")
            effective_label, scope_clauses = self.evidence_scope(connection)
            # The vector read without the cache uses only filters SQLite can
            # check from the row itself. Label corrections and current-evidence
            # checks run later, on the ranked candidates only. A corrected row
            # is let through on either label, so the read never drops a row
            # the full filter would keep. Corrections are few (operator edits),
            # so the extra rows cost little. CROSS JOIN starts from the
            # corrected objects; SQLite otherwise scans every observation.
            corrected = (
                "observation_id in (select o.id from scene_objects s cross join "
                "scene_observations o on o.object_id=s.id where s.label_override is not null)"
                if effective_label != "object_label" else ""
            )
            scan_clauses = list(clauses)
            scan_parameters = list(parameters)
            if corrected and label_clause is not None:
                scan_clauses[label_clause] = f"({scan_clauses[label_clause]} or {corrected})"
            clauses = [clause.replace("object_label in", f"{effective_label} in") for clause in clauses]
            clauses.extend(scope_clauses)
            if priority:
                # Validate ranked hits before either top-k cutoff. Membership and
                # the incident peak can change without re-embedding an event.
                clauses.append(
                    "exists(select 1 from scene_event_membership m "
                    "join scene_episodes owner on owner.id=m.episode_id "
                    "where m.event_id=semantic_embeddings.event_id and "
                    "coalesce((select max(q.priority_rank) from scene_episodes p "
                    "join scene_episode_priorities q on q.episode_id=p.id "
                    "where p.incident_id=owner.incident_id),1) in (select value from json_each(?)))"
                )
                parameters.append(json.dumps([PRIORITY_LEVELS.index(level) for level in priority.split(",")]))
            if filter_bank is not None:
                # Operator corrections are free text; compare like tagging does.
                # Appended last so its parameter stays last.
                clauses.append(f"lower(trim({effective_label})) = ?")
                parameters.append("person")
                scan_clauses.append(
                    "(lower(trim(object_label)) = ?" + (f" or {corrected})" if corrected else ")")
                )
                scan_parameters.append("person")
            selected_columns = (
                "id,event_id,camera_id,captured_at,source_kind,source_key,"
                "image_path,bbox_json,observation_id,"
                f"{effective_label} as search_object_label"
            )
            where = " and ".join(clauses)
            prepared = time.perf_counter()
            # The lock covers loading the cache and taking a view of it.
            cache = None if skip_cache else self._vector_cache_locked(connection, identity)
            view = None if cache is None else replace(cache, overrides=dict(cache.overrides))
            cache_held.close()
            marks["cache"] = time.perf_counter()
            marks["score"] = marks["database"] = marks["cache"]
            horizon = view.horizon if view is not None else ""
            # The cache holds rows captured at or after the horizon, so a
            # range starting at or after it needs nothing older.
            scan_older = view is None or bool(
                horizon and not (start_at and str(start_at) >= horizon)
            )
            scored_ids = np.empty(0, dtype=np.int64)
            all_components = np.empty((0, query.shape[0]), dtype=np.float32)
            from_cache = view is not None
            if view is not None:
                scored_ids, all_components = self._cached_scores(view, query, start_at, end_at)
            # Let a rebuild during a long database read free the old arrays.
            view = cache = None
            candidates: list[sqlite3.Row | dict[str, Any]] = []
            if scan_older:
                older_clauses = list(scan_clauses)
                older_parameters = list(scan_parameters)
                if horizon:
                    older_clauses.append("captured_at < ?")
                    older_parameters.append(horizon)
                # Fetching the vectors is database time; scoring them is not.
                # Waiting here keeps this search's read snapshot open; with
                # two reads at once that wait is short on a single-user install.
                waiting = time.perf_counter()
                with self._scan_slots:
                    waited = time.perf_counter() - waiting
                    older_ids, older_components, scan_seconds = self._scan_scores(
                        connection, identity, query, " and ".join(older_clauses), older_parameters,
                        # Only the read the estimate is for: every row before
                        # the horizon. A filtered read walks rows it skips.
                        measure_rate=bool(horizon) and len(scan_clauses) == 2,
                    )
                # Waiting for another search's read is database time too.
                scan_seconds += waited
                if from_cache:
                    # A row rewritten since the cache was built can be in both;
                    # the database's copy is current.
                    keep = ~np.isin(scored_ids, older_ids)
                    scored_ids = np.concatenate((scored_ids[keep], older_ids))
                    all_components = np.concatenate((all_components[keep], older_components))
                    order = np.argsort(scored_ids, kind="stable")
                    scored_ids, all_components = scored_ids[order], all_components[order]
                else:
                    scored_ids, all_components = older_ids, older_components
            if filter_bank is not None:
                # Drop rows without the requested attributes before the
                # ranked walk, so the top-k is taken among matches only.
                keep = self._attribute_rows(
                    filter_bank, attributes.required, all_components[:, attribute_offset:],
                )
                scored_ids = scored_ids[keep]
                all_components = all_components[keep]
            marks["score"] = time.perf_counter()
            if plan.composed:
                candidates, component_matrix = self._composed_candidates(
                    connection,
                    # NOT INDEXED: look the ranked ids up by rowid. Otherwise
                    # SQLite walks the generation index (every row in the
                    # date range) for each batch: ~200 ms a batch live.
                    f"select {selected_columns} from semantic_embeddings not indexed where {where}",
                    parameters,
                    plan,
                    component_names,
                    all_components,
                    scored_ids,
                    minimum_score=minimum_score,
                    target=max(1, min(int(limit), 500)),
                    unique_events=unique_events,
                )
            else:
                # Score every retained-generation vector first, then ask
                # SQLite to validate ranked IDs in batches. This proves the
                # exact top-k without transferring metadata for the whole
                # generation on the common single-vector query path.
                scores = all_components[:, component_names.index("full")]
                ranked_positions = np.argsort(scores)[::-1]
                selected_components: list[np.ndarray] = []
                selected_event_ids: set[int] = set()
                target = max(1, int(limit))
                available = 0
                for start, end in self._validation_batches(
                    len(ranked_positions), target + target // 4 + 8,
                ):
                    positions = ranked_positions[start:end]
                    if len(positions) == 0 or float(scores[positions[0]]) < minimum_score:
                        break
                    positions = positions[scores[positions] >= minimum_score]
                    if len(positions) == 0:
                        break
                    ids = [int(scored_ids[position]) for position in positions]
                    placeholders = ",".join("?" for _ in ids)
                    # NOT INDEXED: look the ranked ids up by rowid, not by
                    # walking the generation index for each batch.
                    rows = connection.execute(
                        f"select {selected_columns} from semantic_embeddings not indexed "
                        f"where {where} and id in ({placeholders})",
                        (*parameters, *ids),
                    ).fetchall()
                    rows_by_id = {int(row["id"]): row for row in rows}
                    for position, row_id in zip(positions, ids, strict=True):
                        row = rows_by_id.get(row_id)
                        if row is None:
                            continue
                        candidates.append(row)
                        selected_components.append(all_components[position])
                        selected_event_ids.add(int(row["event_id"]))
                        available = (
                            len(selected_event_ids) if unique_events
                            else len(candidates)
                        )
                        if available >= target:
                            break
                    if available >= target:
                        break
                component_matrix = (
                    np.stack(selected_components)
                    if selected_components
                    else np.empty((0, len(component_names)), dtype=np.float32)
                )
            marks["database"] = time.perf_counter()
        if timing is not None:
            timing.update({
                "prepare_ms": (prepared - started) * 1000.0,
                "cache_ms": (marks["cache"] - prepared) * 1000.0,
                "score_ms": (marks["score"] - marks["cache"] - scan_seconds) * 1000.0,
                "database_ms": (marks["database"] - marks["score"] + scan_seconds) * 1000.0,
            })
        if not candidates:
            return []
        component_indexes = {name: index for index, name in enumerate(component_names)}
        full_scores = component_matrix[:, component_indexes["full"]]
        if plan.composed:
            required_scores = np.stack([
                component_matrix[:, component_indexes[name]] for name in plan.required
            ], axis=1)
            contradiction_scores = np.stack([
                component_matrix[:, component_indexes[name]]
                for name in plan.contradictions
            ], axis=1)
            strongest_contradiction = contradiction_scores.max(axis=1)
            attribute_scores = component_matrix[:, component_indexes["attribute"]]
            contradiction_margin = attribute_scores - strongest_contradiction
            rank_scores = (
                full_scores * 0.45
                + required_scores.mean(axis=1) * 0.55
                + np.minimum(0.04, contradiction_margin) * 0.35
            )
            eligible = contradiction_margin >= -0.005
            if np.any(eligible):
                best_rank = float(rank_scores[eligible].max())
                best_required = required_scores[eligible].max(axis=0)
                eligible &= rank_scores >= best_rank - 0.05
                eligible &= np.all(required_scores >= best_required - 0.07, axis=1)
            else:
                best_rank = 1.0
        else:
            rank_scores = full_scores
            eligible = np.ones(len(candidates), dtype=bool)
            best_rank = float(rank_scores.max())
        ordered = np.argsort(rank_scores)[::-1]
        hits: list[SemanticSearchHit] = []
        tag_rows: list[tuple[int, int]] = []
        seen_event_ids: set[int] = set()
        for candidate_index in ordered:
            if not bool(eligible[candidate_index]):
                continue
            score = float(full_scores[candidate_index])
            if score < minimum_score:
                continue
            row = candidates[int(candidate_index)]
            event_id = int(row["event_id"])
            if unique_events and event_id in seen_event_ids:
                continue
            bbox: tuple[int, int, int, int] | None = None
            try:
                values = json.loads(str(row["bbox_json"] or ""))
                if isinstance(values, list) and len(values) == 4:
                    bbox = tuple(int(value) for value in values)  # type: ignore[assignment]
            except (TypeError, ValueError, json.JSONDecodeError):
                pass
            rank_score = float(rank_scores[candidate_index])
            distance = best_rank - rank_score
            match_strength = (
                "strong_match" if plan.composed and distance <= 0.02
                else "possible_match" if plan.composed
                else "visual_similarity"
            )
            component_scores = {
                name: round(float(component_matrix[candidate_index, index]), 6)
                for name, index in component_indexes.items()
                if name == "full" or name in plan.required
            }
            if (
                attributes is not None
                and str(row["source_kind"]) == "object_crop"
                # Same normalization as the SQL filter: trim() strips spaces only.
                and str(row["search_object_label"]).strip(" ").lower() == "person"
                and bbox is not None
                and bbox[2] > bbox[0]
                and bbox[3] - bbox[1] >= max(1, attributes.min_crop_height)
            ):
                tag_rows.append((len(hits), int(row["id"])))
            hits.append(SemanticSearchHit(
                event_id=event_id, camera_id=str(row["camera_id"]),
                captured_at=str(row["captured_at"]), source_kind=str(row["source_kind"]),
                source_key=str(row["source_key"]), image_path=str(row["image_path"]),
                object_label=str(row["search_object_label"]), bbox=bbox, score=score,
                rank_score=rank_score,
                match_strength=match_strength,
                component_scores=component_scores,
                observation_id=str(row["observation_id"]),
            ))
            seen_event_ids.add(event_id)
            if len(hits) >= max(1, min(int(limit), 500)):
                break
        if attributes is not None and tag_rows:
            hits = self._tag_person_hits(hits, tag_rows, attributes.bank, identity)
        if timing is not None:
            timing["rank_ms"] = (time.perf_counter() - marks["database"]) * 1000.0
        return hits

    def _tag_person_hits(
        self,
        hits: list[SemanticSearchHit],
        tag_rows: Sequence[tuple[int, int]],
        bank: AttributeBank,
        identity: SemanticModelIdentity,
    ) -> list[SemanticSearchHit]:
        """Tag returned person hits from their own stored vectors.

        Only the (at most a few hundred) returned rows are scored, so a plain
        search pays nothing for attributes over the rest of the generation.
        """
        row_ids = [row_id for _position, row_id in tag_rows]
        with self._connect() as connection:
            rows = connection.execute(
                "select id, embedding_size, embedding_blob from semantic_embeddings "
                f"where id in ({','.join('?' for _ in row_ids)})",
                row_ids,
            ).fetchall()
        vectors: dict[int, np.ndarray] = {}
        for row in rows:
            raw = row["embedding_blob"]
            size = int(row["embedding_size"] or 0)
            if size != identity.dimensions or not isinstance(raw, bytes) or len(raw) != size * 2:
                continue
            vector = np.frombuffer(raw, dtype=np.float16).astype(np.float32)
            if np.all(np.isfinite(vector)):
                vectors[int(row["id"])] = vector
        present = [(position, row_id) for position, row_id in tag_rows if row_id in vectors]
        if not present:
            return hits
        # Stored vectors are used as-is, exactly as the filter and the
        # calibration script score them, so a hit and its tags agree.
        matrix = np.stack([vectors[row_id] for _position, row_id in present])
        scores = gated_probabilities(bank, class_probabilities(bank, matrix @ bank.prototypes.T))
        tagged = list(hits)
        for index, (position, _row_id) in enumerate(present):
            tagged[position] = replace(tagged[position], attributes=attribute_tags(bank, scores, index))
        return tagged

    def _cached_scores(
        self,
        cache: _SemanticVectorCache,
        query: np.ndarray,
        start_at: str,
        end_at: str,
    ) -> tuple[np.ndarray, np.ndarray]:
        """Score cached rows that may fall in the range; ids in id order.

        Runs without the cache lock on a view taken under it: a rebuild
        replaces the cache's arrays rather than changing them, and the view
        has its own copy of the live delta.

        The date check here only narrows: it keeps a second either side and
        rows whose time does not parse, and is skipped for a bound that is
        not UTC. The caller's SQL filter decides. Live rewrites replace their
        cached row.
        """
        lower = _utc_epoch(start_at) if start_at else None
        upper = _utc_epoch(end_at) if end_at else None

        def in_range(captured: np.ndarray) -> np.ndarray:
            # Comparisons with NaN are false, so unparsed times stay in.
            keep = np.ones(captured.shape, dtype=bool)
            if lower is not None:
                keep &= ~(captured < lower - 1.0)
            if upper is not None:
                keep &= ~(captured > upper + 1.0)
            return keep

        override_ids = np.fromiter(cache.overrides, dtype=np.int64, count=len(cache.overrides))
        keep = in_range(cache.captured)
        replaced = [cache.positions[row_id] for row_id in cache.overrides if row_id in cache.positions]
        if replaced:
            keep[replaced] = False
        positions = None if keep.all() else np.flatnonzero(keep)
        total = len(cache.row_ids) if positions is None else len(positions)
        blocks: list[np.ndarray] = []
        for start in range(0, total, self.VECTOR_SCORE_BLOCK_ROWS):
            end = min(total, start + self.VECTOR_SCORE_BLOCK_ROWS)
            rows = cache.vectors[start:end] if positions is None else cache.vectors[positions[start:end]]
            blocks.append(rows.astype(np.float32) @ query.T)
        ids = cache.row_ids if positions is None else cache.row_ids[positions]
        components = (
            np.concatenate(blocks) if blocks
            else np.empty((0, query.shape[0]), dtype=np.float32)
        )
        if len(override_ids):
            override_captured = np.fromiter(
                (captured for _vector, captured in cache.overrides.values()),
                dtype=np.float64, count=len(override_ids),
            )
            current = in_range(override_captured)
            if current.any():
                vectors = np.stack([
                    vector for (vector, _captured), wanted
                    in zip(cache.overrides.values(), current, strict=True) if wanted
                ])
                ids = np.concatenate((ids, override_ids[current]))
                components = np.concatenate((components, vectors @ query.T))
                order = np.argsort(ids, kind="stable")
                ids, components = ids[order], components[order]
        return ids, components

    def _scan_scores(
        self,
        connection: sqlite3.Connection,
        identity: SemanticModelIdentity,
        query: np.ndarray,
        where: str,
        parameters: Sequence[Any],
        *,
        measure_rate: bool = False,
    ) -> tuple[np.ndarray, np.ndarray, float]:
        """Score every vector the row-only filters admit, from the database.

        Used for vectors the cache does not hold: those older than its
        window, or all of them when there is no cache. Reads only ids and
        vectors, so it costs one read of the vectors instead of a correlated
        lookup per row. The caller validates the ranked ids with the full
        filter, as it does for cached scores. Vectors are checked like the
        cache loader checks them. Also returns the seconds spent fetching
        rows from SQLite; decoding and scoring are not counted. Runs without
        the cache lock. ``measure_rate`` (a read filtered by time at most)
        updates the estimate status gives for reading the older vectors.
        """
        expected_bytes = identity.dimensions * 2
        id_batches: list[np.ndarray] = []
        score_batches: list[np.ndarray] = []
        read_rows = 0
        fetching = time.perf_counter()
        cursor = connection.execute(
            f"select id, embedding_size, embedding_blob from semantic_embeddings where {where}",
            tuple(parameters),
        )
        # SQL may still have pending rows when decoding raises. Retaining
        # that traceback must never pin the search snapshot.
        with contextlib.closing(cursor):
            read_seconds = time.perf_counter() - fetching
            while True:
                fetching = time.perf_counter()
                batch = cursor.fetchmany(self.VECTOR_LOAD_BATCH_ROWS)
                read_seconds += time.perf_counter() - fetching
                if not batch:
                    break
                read_rows += len(batch)
                rows = [
                    row for row in batch
                    if int(row["embedding_size"] or 0) == identity.dimensions
                    and isinstance(row["embedding_blob"], bytes)
                    and len(row["embedding_blob"]) == expected_bytes
                ]
                if not rows:
                    continue
                vectors = np.frombuffer(
                    b"".join(row["embedding_blob"] for row in rows), dtype=np.float16,
                ).reshape(len(rows), identity.dimensions).astype(np.float32)
                row_ids = np.fromiter((int(row["id"]) for row in rows), dtype=np.int64, count=len(rows))
                finite = np.isfinite(vectors).all(axis=1)
                if not finite.all():
                    vectors = vectors[finite]
                    row_ids = row_ids[finite]
                id_batches.append(row_ids)
                score_batches.append(vectors @ query.T)
        if measure_rate and read_rows >= self.SCAN_RATE_MIN_ROWS and read_seconds > 0:
            # SQLite's part, most of the wait: the next estimate.
            self._scan_rows_per_second = read_rows / read_seconds
        if not id_batches:
            empty = np.empty((0, query.shape[0]), dtype=np.float32)
            return np.empty(0, dtype=np.int64), empty, read_seconds
        row_ids = np.concatenate(id_batches)
        scores = np.concatenate(score_batches)
        # Id order, like the cache, so equal scores tend to rank alike with or
        # without it (not guaranteed: the cache also holds unfiltered and
        # refreshed rows). Sorting here avoids an ORDER BY over the vectors.
        order = np.argsort(row_ids, kind="stable")
        return row_ids[order], scores[order], read_seconds

    def _validation_batches(self, total: int, first: int) -> Iterator[tuple[int, int]]:
        """Grow validation batches from what the caller needs to the bulk size.

        Each candidate runs the current-evidence checks, so starting at the
        bulk size would validate thousands of rows to prove a handful of
        results. (Candidates are looked up by rowid; walking the generation
        index instead cost ~200 ms a batch on a large live database.)
        """
        start = 0
        size = max(1, min(int(first), self.VECTOR_LOAD_BATCH_ROWS))
        while start < total:
            yield start, min(total, start + size)
            start += size
            size = min(self.VECTOR_LOAD_BATCH_ROWS, size * 4)

    @staticmethod
    def evidence_scope(connection: sqlite3.Connection) -> tuple[str, list[str]]:
        """The effective label expression and the clauses for current evidence.

        Shared by search and attribute calibration so both see the same
        rows: operator label corrections apply, a retained observation
        supersedes its identical cover crop, and embeddings of replaced
        evidence revisions are excluded. The clauses take no parameters.
        """
        columns = {row[1] for row in connection.execute("pragma table_info(events)")}
        has_scene_observations = connection.execute(
            "select 1 from sqlite_master where type='table' and name='scene_observations'"
        ).fetchone() is not None
        effective_label = "object_label"
        clauses: list[str] = []
        if has_scene_observations:
            effective_label = ("coalesce((select s.label_override from scene_observations o "
                               "join scene_objects s on s.id=o.object_id where "
                               "o.id=semantic_embeddings.observation_id),object_label)")
            # A retained observation supersedes the identical cover crop,
            # including its corrected label, without duplicating a hit.
            clauses.append("not(observation_id='' and source_kind='object_crop' and exists("
                           "select 1 from semantic_embeddings observed where observed.observation_id<>'' "
                           "and observed.event_id=semantic_embeddings.event_id "
                           "and observed.image_path=semantic_embeddings.image_path "
                           "and observed.bbox_json=semantic_embeddings.bbox_json "
                           "and observed.model_fingerprint=semantic_embeddings.model_fingerprint "
                           "and observed.preprocessing_fingerprint=semantic_embeddings.preprocessing_fingerprint))")
        if "evidence_revision" in columns and "snapshot_path" in columns:
            # Retain prior embeddings until replacement succeeds, but never
            # present their scores/crops as evidence for the current image.
            current = ("(observation_id='' and exists(select 1 from events e where e.id=semantic_embeddings.event_id "
                       "and e.evidence_revision=semantic_embeddings.evidence_revision "
                       "and e.snapshot_path=semantic_embeddings.image_path))")
            retained = ("(observation_id<>'' and exists(select 1 from scene_observations o "
                        "where o.id=semantic_embeddings.observation_id and o.snapshot_path=semantic_embeddings.image_path))")
            clauses.append(f"({current} or {retained})" if has_scene_observations else current)
        return effective_label, clauses

    @staticmethod
    def _attribute_rows(
        bank: AttributeBank, required: Sequence[str], similarities: np.ndarray,
    ) -> np.ndarray:
        """Boolean mask of rows carrying every required attribute group."""
        if len(similarities) == 0:
            return np.zeros(0, dtype=bool)
        scores = gated_probabilities(bank, class_probabilities(bank, similarities))
        return attribute_mask(bank, scores, required)

    def _composed_candidates(
        self,
        connection: sqlite3.Connection,
        select_sql: str,
        parameters: Sequence[Any],
        plan: SemanticQueryPlan,
        component_names: tuple[str, ...],
        all_components: np.ndarray,
        scored_ids: np.ndarray,
        *,
        minimum_score: float,
        target: int,
        unique_events: bool,
    ) -> tuple[list[sqlite3.Row], np.ndarray]:
        """Validate only the candidates a composed ranking can return.

        The composed ranking keeps candidates near the best valid rank and
        near each required component's best valid score. Scores are exact in
        memory, so walking them in descending order and validating in batches
        finds those maxima, and then the eligible window, without asking
        SQLite to filter the whole generation. The returned subset contains
        every row that determines those maxima, so the shared ranking below
        produces the same hits as ranking every valid candidate.
        """
        index = {name: position for position, name in enumerate(component_names)}
        full = all_components[:, index["full"]]
        required = all_components[:, [index[name] for name in plan.required]]
        contradiction = all_components[:, [index[name] for name in plan.contradictions]].max(axis=1)
        margin = all_components[:, index["attribute"]] - contradiction
        rank = (
            full * 0.45
            + required.mean(axis=1) * 0.55
            + np.minimum(0.04, margin) * 0.35
        )
        pool = np.flatnonzero(margin >= -0.005)
        valid: dict[int, sqlite3.Row] = {}
        checked: set[int] = set()

        def validate(positions: np.ndarray) -> None:
            pending = [int(position) for position in positions if int(position) not in checked]
            if not pending:
                return
            ids = [int(scored_ids[position]) for position in pending]
            rows = connection.execute(
                f"{select_sql} and id in ({','.join('?' for _ in ids)})",
                (*parameters, *ids),
            ).fetchall()
            by_id = {int(row["id"]): row for row in rows}
            for position, row_id in zip(pending, ids, strict=True):
                checked.add(position)
                if row_id in by_id:
                    valid[position] = by_id[row_id]

        def best_valid(scores: np.ndarray) -> int | None:
            ordered = pool[np.argsort(scores[pool])[::-1]]
            for start, end in self._validation_batches(len(ordered), 32):
                batch = ordered[start:end]
                validate(batch)
                for position in batch:
                    if int(position) in valid:
                        return int(position)
            return None

        best = best_valid(rank)
        if best is None:
            return [], np.empty((0, len(component_names)), dtype=np.float32)
        anchors = [best]
        for column in range(required.shape[1]):
            anchor = best_valid(required[:, column])
            if anchor is not None:
                anchors.append(anchor)
        best_required = np.asarray([
            required[anchors[column + 1], column] for column in range(required.shape[1])
        ])
        window = pool[
            (rank[pool] >= rank[best] - 0.05)
            & np.all(required[pool] >= best_required - 0.07, axis=1)
            & (full[pool] >= minimum_score)
        ]
        window = window[np.argsort(rank[window])[::-1]]
        selected: list[int] = []
        event_ids: set[int] = set()
        for start, end in self._validation_batches(len(window), target + target // 4 + 8):
            batch = window[start:end]
            validate(batch)
            for position in batch:
                row = valid.get(int(position))
                if row is None:
                    continue
                selected.append(int(position))
                event_ids.add(int(row["event_id"]))
                if (len(event_ids) if unique_events else len(selected)) >= target:
                    break
            if (len(event_ids) if unique_events else len(selected)) >= target:
                break
        positions = list(dict.fromkeys([*anchors, *selected]))
        # Match the full-scan path's candidate order so equal scores tie-break
        # the same way.
        positions.sort(
            key=lambda position: (str(valid[position]["captured_at"]), int(valid[position]["id"])),
            reverse=True,
        )
        return (
            [valid[position] for position in positions],
            all_components[positions].astype(np.float32, copy=False),
        )

    @staticmethod
    def coverage_query(identity: SemanticModelIdentity | None) -> tuple[str, tuple[Any, ...]]:
        """SQL and parameters for coverage().

        Served by covering indexes: idx_semantic_generation_event for one
        generation, idx_semantic_event for all rows.
        """
        select = (
            "select count(*) as evidence_count, count(distinct event_id) as event_count "
            "from semantic_embeddings"
        )
        if identity is None:
            return select, ()
        return (
            select + " where model_fingerprint = ? and preprocessing_fingerprint = ?",
            (identity.model_fingerprint, identity.preprocessing_fingerprint),
        )

    def coverage(self, identity: SemanticModelIdentity | None = None) -> dict[str, int]:
        """Evidence and event counts, cached briefly for status reads.

        count(distinct event_id) walks every index entry of the generation,
        and status reads it about once a minute. A cached result is reused
        while it is younger than COVERAGE_CACHE_SECONDS and no row was added
        since (max rowid, one index lookup). Deletes, including the cascade
        from event retention, show up once the entry expires.
        """
        key = (
            None if identity is None
            else (identity.model_fingerprint, identity.preprocessing_fingerprint)
        )
        sql, parameters = self.coverage_query(identity)
        with self._connect() as connection:
            newest = connection.execute(
                "select coalesce(max(rowid), 0) from semantic_embeddings"
            ).fetchone()[0]
            now = time.monotonic()
            with self._coverage_lock:
                cached = self._coverage_cache.get(key)
            if cached is not None and cached[0] > now and cached[1] == newest:
                return dict(cached[2])
            row = connection.execute(sql, parameters).fetchone()
        result = {
            "evidence_count": int(row["evidence_count"] if row else 0),
            "event_count": int(row["event_count"] if row else 0),
        }
        with self._coverage_lock:
            self._coverage_cache[key] = (now + self.COVERAGE_CACHE_SECONDS, newest, result)
        return dict(result)

    def clone_image_generation(
        self,
        source: SemanticModelIdentity,
        target: SemanticModelIdentity,
    ) -> int:
        """Reuse stored image vectors after external image-tower validation.

        Semantic embeddings contain image evidence only. Callers must first
        prove that image model artifacts and preprocessing are identical.
        """
        if source.dimensions != target.dimensions:
            raise ValueError("semantic generation dimensions do not match")
        if source.vector_key == target.vector_key:
            return 0
        with self._lock, self._connect() as connection:
            inserted = connection.execute(
                """
                insert into semantic_embeddings (
                    event_id, camera_id, captured_at, source_kind, source_key,
                    image_path, object_label, bbox_json, implementation,
                    model_fingerprint, preprocessing_fingerprint, embedding_size,
                    embedding_blob, created_at, evidence_revision, observation_id
                )
                select event_id, camera_id, captured_at, source_kind, source_key,
                    image_path, object_label, bbox_json, ?, ?, ?, ?,
                    embedding_blob, ?, evidence_revision, observation_id
                from semantic_embeddings
                where model_fingerprint = ? and preprocessing_fingerprint = ?
                on conflict(
                    event_id, source_kind, source_key,
                    model_fingerprint, preprocessing_fingerprint
                ) do nothing
                """,
                (
                    target.implementation,
                    target.model_fingerprint,
                    target.preprocessing_fingerprint,
                    target.dimensions,
                    datetime.now(timezone.utc).isoformat(),
                    source.model_fingerprint,
                    source.preprocessing_fingerprint,
                ),
            )
            # total_changes also counts change-stamp triggers.
            written = inserted.rowcount
        if written:
            self._record_cache_mutation(target, force_rebuild=True)
        return written

    def event_indexed(self, event_id: int, identity: SemanticModelIdentity) -> bool:
        with self._connect() as connection:
            row = connection.execute(
                """
                select 1 from semantic_embeddings
                where event_id = ? and model_fingerprint = ?
                    and preprocessing_fingerprint = ? and observation_id='' limit 1
                """,
                (int(event_id), identity.model_fingerprint, identity.preprocessing_fingerprint),
            ).fetchone()
        return row is not None

    def event_source_indexed(
        self,
        event_id: int,
        identity: SemanticModelIdentity,
        source_kind: str,
        *,
        event: dict[str, Any] | None = None,
    ) -> bool:
        return bool(self.event_source_keys(event_id, identity, source_kind, event=event))

    def event_source_keys(
        self,
        event_id: int,
        identity: SemanticModelIdentity,
        source_kind: str,
        *,
        event: dict[str, Any] | None = None,
    ) -> set[str]:
        parameters: list[Any] = [
            int(event_id), identity.model_fingerprint,
            identity.preprocessing_fingerprint, str(source_kind),
        ]
        current_evidence = ""
        if event is not None:
            current_evidence = " and evidence_revision = ? and image_path = ?"
            parameters.extend([
                int(event.get("evidence_revision") or 0), str(event.get("snapshot_path") or ""),
            ])
        with self._connect() as connection:
            rows = connection.execute(
                f"""
                select source_key from semantic_embeddings
                where event_id = ? and model_fingerprint = ?
                    and preprocessing_fingerprint = ? and source_kind = ?
                    and observation_id=''
                    {current_evidence}
                """,
                parameters,
            ).fetchall()
        return {str(row["source_key"]) for row in rows}

    def delete_generation_source(
        self,
        identity: SemanticModelIdentity,
        source_kind: str,
    ) -> int:
        """Remove a disabled evidence source for the active model generation."""
        with self._lock, self._connect() as connection:
            cursor = connection.execute(
                """
                delete from semantic_embeddings
                where model_fingerprint = ? and preprocessing_fingerprint = ?
                    and source_kind = ?
                """,
                (
                    identity.model_fingerprint,
                    identity.preprocessing_fingerprint,
                    str(source_kind),
                ),
            )
        deleted = max(0, int(cursor.rowcount or 0))
        if deleted:
            self._record_cache_mutation(identity, force_rebuild=True)
            # No event ids: every event of the generation may have lost vectors.
            self._notify_write_listeners(identity, ())
        return deleted

    @contextlib.contextmanager
    def _pending_crop_delete(self) -> Iterator[None]:
        """Mark a deletion before commit until listeners have been notified.

        Never hold the counter lock over a commit, cache work or callbacks.
        Writers can overlap here once the first transaction releases its lock.
        """
        with self._crop_delete_lock:
            self._pending_crop_deletes += 1
        try:
            yield
        finally:
            with self._crop_delete_lock:
                self._pending_crop_deletes -= 1

    def crop_delete_pending(self) -> bool:
        """A per-event deletion could be visible before its classifier wake."""
        with self._crop_delete_lock:
            return self._pending_crop_deletes > 0

    def delete_event(
        self,
        event_id: int,
        *,
        expected_event: dict[str, Any] | None = None,
        include_observations: bool = False,
    ) -> int:
        """Remove semantic evidence for an event that is not object-searchable.

        A guarded delete keeps observation rows when scene media still has to
        be reconciled. ``include_observations`` removes those rows too once
        the event has no scene media left, so a retired observation cannot
        stay searchable.
        """
        with contextlib.ExitStack() as pending:
            with self._lock, self._connect() as connection:
                connection.execute("begin immediate")
                if expected_event is not None and not self._event_matches(connection, expected_event):
                    return 0
                # An unguarded delete removes every generation. A guarded delete
                # keeps scene rows unless the caller has already seen that none remain.
                predicate = "where event_id = ?"
                unlinked_only = expected_event is not None and not include_observations
                if unlinked_only:
                    predicate += " and observation_id=''"
                # Read only generation keys, under the same write transaction as
                # the delete. The loaded generation may switch before we commit.
                generations = {
                    (model, preprocessing) for model, preprocessing in connection.execute(
                        "select distinct model_fingerprint, preprocessing_fingerprint "
                        "from semantic_embeddings " + predicate, (int(event_id),),
                    )
                }
                cursor = connection.execute(
                    "delete from semantic_embeddings " + predicate,
                    (int(event_id),),
                )
                connection.execute("delete from semantic_projection_receipts where event_id=?", (int(event_id),))
                if cursor.rowcount > 0 and not unlinked_only:
                    pending.enter_context(self._pending_crop_delete())
            deleted = max(0, int(cursor.rowcount or 0))
            if deleted:
                with self._cache_lock:
                    if self._vector_cache is not None and self._vector_cache.generation in generations:
                        self._vector_cache.force_rebuild = True
                self._notify_write_listeners(
                    None, {int(event_id)}, crop_event_ids=frozenset() if unlinked_only else None)
            return deleted

    def indexed_observation_keys(self, event_id: int, identity: SemanticModelIdentity) -> set[tuple[str, str]]:
        """Observation/image pairs already stored for this event and model generation."""
        if event_id <= 0:
            return set()
        with self._connect() as connection:
            rows = connection.execute(
                "select observation_id, image_path from semantic_embeddings "
                "where event_id=? and model_fingerprint=? and preprocessing_fingerprint=? "
                "and observation_id!=''",
                (int(event_id), identity.model_fingerprint, identity.preprocessing_fingerprint),
            ).fetchall()
        return {(str(row["observation_id"]), str(row["image_path"])) for row in rows}

    def reconcile_observation_keys(
        self, event: dict[str, Any], identity: SemanticModelIdentity,
        desired: set[tuple[str, str]],
    ) -> int:
        """Delete retired observation vectors under the event revision guard."""
        event_id = int(event.get("id") or 0)
        with contextlib.ExitStack() as pending:
            with self._lock, self._connect() as connection:
                connection.execute("begin immediate")
                if not self._event_matches(connection, event):
                    return 0
                rows = connection.execute(
                    "select id,observation_id,image_path from semantic_embeddings "
                    "where event_id=? and model_fingerprint=? and preprocessing_fingerprint=? "
                    "and observation_id!=''",
                    (event_id, identity.model_fingerprint, identity.preprocessing_fingerprint),
                ).fetchall()
                retired = [
                    int(row["id"]) for row in rows
                    if (str(row["observation_id"]), str(row["image_path"])) not in desired
                ]
                connection.executemany(
                    "delete from semantic_embeddings where id=?", ((row_id,) for row_id in retired),
                )
                if retired:
                    pending.enter_context(self._pending_crop_delete())
            if retired:
                self._record_cache_mutation(identity, [event_id])
                self._notify_write_listeners(identity, {event_id})
            return len(retired)

    def indexed_event_ids(self) -> set[int]:
        """Return event IDs with any semantic evidence, across model generations."""
        with self._connect() as connection:
            rows = connection.execute(
                "select distinct event_id from semantic_embeddings"
            ).fetchall()
        return {int(row["event_id"]) for row in rows}

    def has_event_evidence(self, event_id: int) -> bool:
        """True when any generation still holds evidence for this event."""
        if int(event_id) <= 0:
            return False
        with self._connect() as connection:
            row = connection.execute(
                "select 1 from semantic_embeddings where event_id=? limit 1",
                (int(event_id),),
            ).fetchone()
        return row is not None

    def resolve_declared_identity(
        self,
        identity: SemanticModelIdentity,
        contract: str,
    ) -> SemanticModelIdentity:
        """Record and reuse a generation whose contract is independent of a package path."""
        bound = self._generation_source(contract)
        if bound is not None:
            return bound
        with self._lock, self._connect() as connection:
            connection.execute("begin immediate")
            row = self._generation_source_row(connection, contract)
            if row is not None:
                return self._identity_from_source(row)
            connection.execute(
                """
                insert or ignore into semantic_generation_sources (
                    image_contract, implementation, model_fingerprint,
                    preprocessing_fingerprint, dimensions
                ) values (?, ?, ?, ?, ?)
                """,
                (
                    contract,
                    identity.implementation,
                    identity.model_fingerprint,
                    identity.preprocessing_fingerprint,
                    identity.dimensions,
                ),
            )
            row = self._generation_source_row(connection, contract)
        if row is None:
            raise RuntimeError("semantic generation source was not recorded")
        return self._identity_from_source(row)

    def resolve_ollama_identity(self, config: SemanticSearchConfig) -> SemanticModelIdentity:
        """Record and reuse the generation for this Ollama embedding contract."""
        identity, contract = ollama_semantic_contract(config)
        return self.resolve_declared_identity(identity, contract)

    def resolve_siglip2_identity(self) -> SemanticModelIdentity:
        """Record and reuse the generation for the pinned SigLIP 2 checkpoint."""
        from .siglip2_search import siglip2_semantic_contract

        identity, contract = siglip2_semantic_contract()
        return self.resolve_declared_identity(identity, contract)

    def resolve_model_identity(self, model_dir: Path, manifest: dict[str, Any]) -> SemanticModelIdentity:
        """Reuse the generation whose declared joint embedding space matches.

        Packages may explicitly declare a stable ``embedding_space_id``. When
        they do not, both towers and the tokenizer are part of the contract so
        text vectors are never compared with incompatible stored image vectors.
        """
        contract = semantic_embedding_contract(model_dir, manifest)
        bound = self._generation_source(contract)
        if bound is not None:
            return bound
        fresh = SemanticModelIdentity(
            _semantic_implementation(manifest),
            contract,
            _preprocessing_fingerprint(
                manifest, include_text=not bool(str(manifest.get("embedding_space_id") or "").strip())
            ),
            _semantic_dimensions(manifest),
        )
        with self._lock, self._connect() as connection:
            connection.execute("begin immediate")
            row = self._generation_source_row(connection, contract)
            if row is not None:
                return self._identity_from_source(row)
            connection.execute(
                """
                insert or ignore into semantic_generation_sources (
                    image_contract, implementation, model_fingerprint,
                    preprocessing_fingerprint, dimensions
                ) values (?, ?, ?, ?, ?)
                """,
                (
                    contract,
                    fresh.implementation,
                    fresh.model_fingerprint,
                    fresh.preprocessing_fingerprint,
                    fresh.dimensions,
                ),
            )
            row = self._generation_source_row(connection, contract)
        if row is None:
            raise RuntimeError("semantic generation source was not recorded")
        return self._identity_from_source(row)

    def _generation_source(self, contract: str) -> SemanticModelIdentity | None:
        with self._connect() as connection:
            row = self._generation_source_row(connection, contract)
        return self._identity_from_source(row) if row is not None else None

    @staticmethod
    def _generation_source_row(connection: sqlite3.Connection, contract: str) -> sqlite3.Row | None:
        return connection.execute(
            """
            select implementation, model_fingerprint, preprocessing_fingerprint, dimensions
            from semantic_generation_sources where image_contract = ?
            """,
            (contract,),
        ).fetchone()

    @staticmethod
    def _identity_from_source(row: sqlite3.Row) -> SemanticModelIdentity:
        return SemanticModelIdentity(
            str(row["implementation"]),
            str(row["model_fingerprint"]),
            str(row["preprocessing_fingerprint"]),
            int(row["dimensions"]),
        )


    def backfill_state(self, identity: SemanticModelIdentity) -> SemanticBackfillState:
        with self._connect() as connection:
            row = connection.execute(
                """
                select before_created_at, before_id, head_created_at, head_id, complete
                from semantic_backfill_state
                where model_fingerprint = ? and preprocessing_fingerprint = ?
                """,
                (identity.model_fingerprint, identity.preprocessing_fingerprint),
            ).fetchone()
        if row is None:
            return SemanticBackfillState()
        before_id = row["before_id"]
        head_id = row["head_id"]
        return SemanticBackfillState(
            before_created_at=row["before_created_at"],
            before_id=None if before_id is None else int(before_id),
            head_created_at=row["head_created_at"],
            head_id=None if head_id is None else int(head_id),
            complete=bool(row["complete"]),
        )

    def save_backfill_state(
        self,
        identity: SemanticModelIdentity,
        state: SemanticBackfillState,
    ) -> None:
        with self._lock, self._connect() as connection:
            connection.execute(
                """
                insert into semantic_backfill_state (
                    model_fingerprint, preprocessing_fingerprint,
                    before_created_at, before_id, head_created_at, head_id, complete
                ) values (?, ?, ?, ?, ?, ?, ?)
                on conflict (model_fingerprint, preprocessing_fingerprint) do update set
                    before_created_at = excluded.before_created_at,
                    before_id = excluded.before_id,
                    head_created_at = excluded.head_created_at,
                    head_id = excluded.head_id,
                    complete = excluded.complete
                """,
                (
                    identity.model_fingerprint,
                    identity.preprocessing_fingerprint,
                    state.before_created_at,
                    state.before_id,
                    state.head_created_at,
                    state.head_id,
                    int(state.complete),
                ),
            )

    def record_media_failure(
        self, identity: SemanticModelIdentity, event_id: int, error: BaseException,
        *, event: dict[str, Any] | None = None,
    ) -> bool:
        key = _media_failure_key(event) if event is not None else ""
        target = (int(event_id), identity.model_fingerprint, identity.preprocessing_fingerprint)
        with self._lock, self._connect() as connection:
            connection.execute("begin immediate")
            previous = connection.execute(
                "select failure_count,evidence_key from semantic_media_failures where event_id=? "
                "and model_fingerprint=? and preprocessing_fingerprint=?", target,
            ).fetchone()
            count = int(previous[0]) + 1 if previous else 1
            if previous and previous[1] != key:
                # A replacement gets the initial delay. Keep an existing
                # quarantine eligible for recovery even without a live outbox.
                count = min(count, SEMANTIC_MEDIA_QUARANTINE_ATTEMPTS)
            # Bound the exponent before computing it. Older stores can have
            # tens of thousands of misses for the same unavailable image.
            doublings = min(7, max(0, count - SEMANTIC_MEDIA_QUARANTINE_ATTEMPTS))
            delay = min(SEMANTIC_MEDIA_RETRY_MAX_SECONDS, SEMANTIC_MEDIA_QUARANTINE_RETRY_SECONDS * 2**doublings)
            now = time.time()
            connection.execute(
                """
                insert into semantic_media_failures(
                    event_id,model_fingerprint,preprocessing_fingerprint,
                    failure_count,last_error,last_attempt_at,next_attempt_at,evidence_key
                ) values(?,?,?,?,?,?,?,?)
                on conflict(event_id,model_fingerprint,preprocessing_fingerprint)
                do update set failure_count=excluded.failure_count, evidence_key=excluded.evidence_key,
                    last_error=excluded.last_error,last_attempt_at=excluded.last_attempt_at,
                    next_attempt_at=excluded.next_attempt_at
                """,
                (*target, count, str(error)[:500], now, now + delay, key),
            )
        return count >= SEMANTIC_MEDIA_QUARANTINE_ATTEMPTS

    def media_retry_at(self, identity: SemanticModelIdentity, event: dict[str, Any]) -> float | None:
        """Share the supervisor deadline with all producers of the same evidence."""
        with self._connect() as connection:
            row = connection.execute(
                "select evidence_key,next_attempt_at,failure_count from semantic_media_failures where event_id=? "
                "and model_fingerprint=? and preprocessing_fingerprint=?",
                (int(event["id"]), identity.model_fingerprint, identity.preprocessing_fingerprint),
            ).fetchone()
        if row is None:
            return None
        # A prior build lacked a revision key. Recheck changed or unknown
        # evidence immediately, but preserve quarantine eligibility. A
        # failed recheck still needs a supervisor even without an outbox row.
        if not row[0] or row[0] != _media_failure_key(event) or row[2] < SEMANTIC_MEDIA_QUARANTINE_ATTEMPTS:
            return 0.0
        return float(row[1])

    def clear_media_failure(self, identity: SemanticModelIdentity, event_id: int) -> None:
        with self._lock, self._connect() as connection:
            connection.execute(
                "delete from semantic_media_failures where event_id=? and model_fingerprint=? "
                "and preprocessing_fingerprint=?",
                (int(event_id), identity.model_fingerprint, identity.preprocessing_fingerprint),
            )

    def defer_media_failure(self, identity: SemanticModelIdentity, event_id: int) -> None:
        """Move a no-progress quarantine back in line without counting another media miss.

        A retry that neither finishes the projection nor reports missing media
        used to leave ``next_attempt_at`` in the past. The same rows then won
        the due query forever, and the rest of the quarantine never ran.
        """
        now = time.time()
        with self._lock, self._connect() as connection:
            connection.execute(
                """
                update semantic_media_failures
                set last_attempt_at=?, next_attempt_at=?
                where event_id=? and model_fingerprint=? and preprocessing_fingerprint=?
                """,
                (
                    now,
                    now + SEMANTIC_MEDIA_QUARANTINE_RETRY_SECONDS,
                    int(event_id),
                    identity.model_fingerprint,
                    identity.preprocessing_fingerprint,
                ),
            )

    def record_skipped_observations(
        self,
        event: dict[str, Any],
        identity: SemanticModelIdentity,
        keys: set[tuple[str, str]],
    ) -> None:
        """Remember scene crops that cannot produce a vector for this media revision.

        An empty clip is terminal for the current observation image. Leaving it
        as required kept ``projection_current`` false and pinned the quarantine.
        """
        if not keys:
            return
        event_id = int(event.get("id") or 0)
        revision = int(event.get("scene_media_revision") or 0)
        with self._lock, self._connect() as connection:
            connection.execute("begin immediate")
            if not self._event_matches(connection, event):
                return
            row = connection.execute(
                """
                select plan_key, evidence_revision, image_path, outcome_json
                from semantic_projection_receipts
                where event_id=? and model_fingerprint=? and preprocessing_fingerprint=?
                """,
                (event_id, identity.model_fingerprint, identity.preprocessing_fingerprint),
            ).fetchone()
            payload: dict[str, Any] = {}
            if row is not None:
                try:
                    loaded = json.loads(row["outcome_json"])
                except (TypeError, json.JSONDecodeError):
                    loaded = None
                if isinstance(loaded, dict):
                    payload = loaded
            # An old clipped crop can become valid or unavailable on the
            # next media revision. Only combine skips for this revision.
            previous_revision = payload.get("skipped_scene_media_revision")
            existing = {
                (str(item[0]), str(item[1]))
                for item in payload.get("skipped_observation_keys") or []
                if isinstance(item, (list, tuple)) and len(item) == 2
            } if type(previous_revision) is int and previous_revision == revision else set()
            payload["skipped_observation_keys"] = [
                [observation_id, path]
                for observation_id, path in sorted(existing | set(keys))
            ]
            payload["skipped_scene_media_revision"] = revision
            if row is None:
                connection.execute(
                    "insert into semantic_projection_receipts values(?,?,?,?,?,?,?)",
                    (
                        event_id,
                        identity.model_fingerprint,
                        identity.preprocessing_fingerprint,
                        int(event.get("evidence_revision") or 0),
                        str(event.get("snapshot_path") or ""),
                        "",
                        json.dumps(payload, sort_keys=True),
                    ),
                )
                return
            connection.execute(
                """
                update semantic_projection_receipts
                set outcome_json=?
                where event_id=? and model_fingerprint=? and preprocessing_fingerprint=?
                """,
                (
                    json.dumps(payload, sort_keys=True),
                    event_id,
                    identity.model_fingerprint,
                    identity.preprocessing_fingerprint,
                ),
            )

    def skipped_observation_keys(
        self,
        event_id: int,
        identity: SemanticModelIdentity,
        scene_media_revision: int,
    ) -> set[tuple[str, str]]:
        with self._connect() as connection:
            row = connection.execute(
                """
                select outcome_json from semantic_projection_receipts
                where event_id=? and model_fingerprint=? and preprocessing_fingerprint=?
                """,
                (int(event_id), identity.model_fingerprint, identity.preprocessing_fingerprint),
            ).fetchone()
        if row is None:
            return set()
        try:
            payload = json.loads(row["outcome_json"])
        except (TypeError, json.JSONDecodeError):
            return set()
        if not isinstance(payload, dict):
            return set()
        if int(payload.get("skipped_scene_media_revision") or 0) != int(scene_media_revision):
            return set()
        return {
            (str(item[0]), str(item[1]))
            for item in payload.get("skipped_observation_keys") or []
            if isinstance(item, (list, tuple)) and len(item) == 2
        }

    def due_media_failures(
        self, identity: SemanticModelIdentity, *, limit: int = 10,
    ) -> list[int]:
        with self._connect() as connection:
            rows = connection.execute(
                "select event_id from semantic_media_failures where model_fingerprint=? "
                "and preprocessing_fingerprint=? and failure_count>=? and next_attempt_at<=? "
                "order by next_attempt_at,event_id limit ?",
                (identity.model_fingerprint, identity.preprocessing_fingerprint,
                 SEMANTIC_MEDIA_QUARANTINE_ATTEMPTS, time.time(), max(1, min(100, int(limit)))),
            ).fetchall()
        return [int(row[0]) for row in rows]

    def has_media_failures(self, identity: SemanticModelIdentity) -> bool:
        with self._connect() as connection:
            return connection.execute(
                "select 1 from semantic_media_failures where model_fingerprint=? "
                "and preprocessing_fingerprint=? limit 1",
                (identity.model_fingerprint, identity.preprocessing_fingerprint),
            ).fetchone() is not None


def fingerprint_model_package(model_dir: Path) -> str:
    """Fingerprint every byte under a model directory.

    This is the legacy generation key. A current index binds that key to the
    image-encoder contract so an unrelated file cannot start a new generation.
    """
    digest = hashlib.sha256()
    for path in sorted(item for item in Path(model_dir).rglob("*") if item.is_file()):
        relative = path.relative_to(model_dir).as_posix()
        _update_fingerprint(digest, relative, path)
    return digest.hexdigest()[:24]


def _update_fingerprint(digest: Any, name: str, path: Path) -> None:
    encoded_name = name.encode("utf-8")
    digest.update(len(encoded_name).to_bytes(8, "big"))
    digest.update(encoded_name)
    digest.update(path.stat().st_size.to_bytes(8, "big"))
    with path.open("rb") as handle:
        while chunk := handle.read(MODEL_FINGERPRINT_CHUNK_SIZE):
            digest.update(chunk)


def _semantic_dimensions(manifest: dict[str, Any]) -> int:
    dimensions = int(manifest.get("dimensions") or 0)
    if not 0 < dimensions <= 8192:
        raise RuntimeError("semantic manifest dimensions must be between 1 and 8192")
    return dimensions


def _preprocessing_fingerprint(manifest: dict[str, Any], *, include_text: bool) -> str:
    payload: dict[str, Any] = {"image": dict(manifest.get("image") or {})}
    if include_text:
        payload["text"] = dict(manifest.get("text") or {})
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:24]


def ollama_semantic_contract(
    config: SemanticSearchConfig,
) -> tuple[SemanticModelIdentity, str]:
    """Generation key for one Ollama model, dimension, and image encoding."""
    payload = {
        "implementation": "ollama",
        "model": config.ollama_model,
        "dimensions": int(config.ollama_dimensions),
        "query_prefix": OLLAMA_SEARCH_QUERY_PREFIX,
        "jpeg_quality": OLLAMA_JPEG_QUALITY,
        "max_image_edge": OLLAMA_MAX_IMAGE_EDGE,
    }
    digest = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    identity = SemanticModelIdentity(
        "ollama",
        digest[:24],
        digest[24:48],
        int(config.ollama_dimensions),
    )
    return identity, digest


def semantic_image_artifacts(model_dir: Path, manifest: dict[str, Any]) -> tuple[Path, Path]:
    """Return the image encoder IR pair declared by the manifest."""
    xml_path = _semantic_package_path(
        model_dir, manifest.get("image_model"), "image_encoder.xml"
    )
    binary_path = xml_path.with_suffix(".bin")
    return xml_path, binary_path


def semantic_image_contract(model_dir: Path, manifest: dict[str, Any]) -> str:
    """Identity of the image tower that produced stored vectors.

    Text-encoder, tokenizer, license, and cache files are query or package
    metadata. They are not part of an image vector and must not invalidate one.
    """
    xml_path, binary_path = semantic_image_artifacts(model_dir, manifest)
    relative_xml = xml_path.relative_to(Path(model_dir).resolve()).as_posix()
    digest = hashlib.sha256()
    for name, path in ((relative_xml, xml_path), (str(Path(relative_xml).with_suffix(".bin")), binary_path)):
        if not path.is_file():
            raise RuntimeError(f"semantic image model artifact is missing: {path}")
        _update_fingerprint(digest, name, path)
    material = (
        f"{digest.hexdigest()}:{_preprocessing_fingerprint(manifest, include_text=False)}:"
        f"{_semantic_dimensions(manifest)}"
    ).encode("utf-8")
    return hashlib.sha256(material).hexdigest()[:24]


def semantic_embedding_contract(model_dir: Path, manifest: dict[str, Any]) -> str:
    """Identity of the shared image/text vector space used for retrieval."""
    image_contract = semantic_image_contract(model_dir, manifest)
    declared = str(manifest.get("embedding_space_id") or "").strip()
    if declared:
        material = f"declared:{declared}:{image_contract}".encode("utf-8")
        return hashlib.sha256(material).hexdigest()[:24]

    text_spec = dict(manifest.get("text") or {})
    text_xml = _semantic_package_path(
        model_dir, manifest.get("text_model"), "text_encoder.xml"
    )
    text_bin = text_xml.with_suffix(".bin")
    tokenizer = _semantic_package_path(
        model_dir,
        text_spec.get("tokenizer_path"),
        "tokenizer/bpe_simple_vocab_16e6.txt.gz",
    )
    digest = hashlib.sha256()
    for path in (text_xml, text_bin, tokenizer):
        if not path.is_file():
            raise RuntimeError(f"semantic text model artifact is missing: {path}")
        _update_fingerprint(
            digest, path.relative_to(Path(model_dir).resolve()).as_posix(), path
        )
    material = (
        f"derived:{image_contract}:{digest.hexdigest()}:"
        f"{_preprocessing_fingerprint(manifest, include_text=True)}"
    ).encode("utf-8")
    return hashlib.sha256(material).hexdigest()[:24]


def load_semantic_manifest(model_dir: Path) -> dict[str, Any]:
    manifest_path = Path(model_dir) / "semantic_model.json"
    try:
        payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise RuntimeError(f"semantic model manifest not found: {manifest_path}") from exc
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"invalid semantic model manifest: {exc}") from exc
    if not isinstance(payload, dict):
        raise RuntimeError("semantic model manifest must contain a JSON object")
    return payload


def _search_timing(
    started: float,
    locked: float,
    encoded: float,
    index_timing: Mapping[str, float],
    prompts: int,
) -> dict[str, float]:
    """Combine encoder and index phases; lock wait is time behind indexing."""
    timing = {
        "encoder_wait_ms": (locked - started) * 1000.0,
        "encode_ms": (encoded - locked) * 1000.0,
        **{key: float(value) for key, value in index_timing.items()},
        "total_ms": (time.perf_counter() - started) * 1000.0,
    }
    timing["prompts"] = float(prompts)
    return timing


class DisabledSemanticSearch:
    """Stable no-op service used when semantic search is disabled."""

    def __init__(self, config: SemanticSearchConfig, index: SemanticIndex) -> None:
        self.config = config.model_copy(deep=True)
        self.index = index
        # Searches answered since this service started; shows whether the
        # always-on indexing is actually being used.
        self._searches_lock = threading.Lock()
        self._searches_served = {"text": 0, "image": 0}
        self._search_timing_totals: dict[str, float] = {}
        self._last_search_timing: dict[str, float] = {}

    def _count_search(self, kind: str, timing: Mapping[str, float] | None = None) -> None:
        with self._searches_lock:
            self._searches_served[kind] += 1
            if timing:
                self._last_search_timing = {"kind": kind, **dict(timing)}  # type: ignore[dict-item]
                for phase, value in timing.items():
                    self._search_timing_totals[phase] = (
                        self._search_timing_totals.get(phase, 0.0) + float(value)
                    )

    def searches_served(self) -> dict[str, int]:
        """Cheap usage counters; unlike status(), this never touches the index."""
        with self._searches_lock:
            return dict(self._searches_served)

    def search_timing(self) -> dict[str, Any]:
        """Per-phase milliseconds for the last search and the running average."""
        with self._searches_lock:
            count = sum(self._searches_served.values())
            return {
                "last": {
                    key: (round(value, 1) if isinstance(value, float) else value)
                    for key, value in self._last_search_timing.items()
                },
                "average": {
                    phase: round(total / count, 1)
                    for phase, total in self._search_timing_totals.items()
                } if count else {},
            }

    @property
    def worker_pid(self) -> int | None:
        return getattr(getattr(self, "encoder", None), "worker_pid", None)

    def ready_worker_pid(self) -> int | None:
        """Report a ready worker for memory sampling without querying the index."""
        return None

    def status(self) -> dict[str, Any]:
        return {
            "enabled": False,
            "state": "disabled",
            "implementation": self.config.implementation,
            **self.index.coverage(),
        }

    def close(self) -> None:
        return

    def start(self, event_store: Any, storage_dir: Path, media_storage: MediaStorageRegistry | None = None) -> None:
        return

    def queue_event(self, event: dict[str, Any]) -> bool:
        return False

    def refresh_event(self, event: dict[str, Any]) -> bool:
        self.index.delete_event(int(event.get("id") or 0))
        return self.queue_event(event)

    def search_text(self, query: str, **filters: Any) -> list[SemanticSearchHit]:
        raise RuntimeError("semantic search is disabled")

    def current_identity(self) -> SemanticModelIdentity | None:
        """The generation of the loaded encoder, or None while none is loaded."""
        return None

    def encode_text_vectors(self, texts: Sequence[str]) -> tuple[SemanticModelIdentity, np.ndarray]:
        raise RuntimeError("semantic search is disabled")

    def search_image(
        self,
        image: np.ndarray,
        **filters: Any,
    ) -> list[SemanticSearchHit]:
        raise RuntimeError("semantic search is disabled")

    def search_event_object(
        self,
        event: dict[str, Any],
        object_index: int,
        **filters: Any,
    ) -> list[SemanticSearchHit]:
        raise RuntimeError("semantic search is disabled")


class UnavailableSemanticSearch(DisabledSemanticSearch):
    """Failure-isolated placeholder for an enabled but unusable model package."""

    def __init__(
        self,
        config: SemanticSearchConfig,
        index: SemanticIndex,
        reason: str,
    ) -> None:
        super().__init__(config, index)
        self.reason = str(reason)

    def status(self) -> dict[str, Any]:
        return {
            "enabled": True,
            "state": "unavailable",
            "implementation": self.config.implementation,
            "reason": self.reason,
            **self.index.coverage(),
        }


def build_semantic_search(
    config: SemanticSearchConfig,
    index: SemanticIndex,
) -> DisabledSemanticSearch:
    """Build safely; semantic failures must never prevent camera startup."""
    if not config.enabled:
        return DisabledSemanticSearch(config, index)
    if config.implementation in {"ollama", "siglip2"}:
        return SemanticSearchService(config, index, Path(), {})
    model_dir = Path(config.model_dir)
    if not config.model_dir:
        return UnavailableSemanticSearch(config, index, "model directory is not configured")
    if not model_dir.is_dir():
        return UnavailableSemanticSearch(config, index, f"model directory does not exist: {model_dir}")
    try:
        manifest = load_semantic_manifest(model_dir)
    except RuntimeError as exc:
        return UnavailableSemanticSearch(config, index, str(exc))
    return SemanticSearchService(config, index, model_dir, manifest)


def _semantic_package_path(model_dir: Path, value: object, default: str) -> Path:
    package_root = Path(model_dir).resolve()
    path = (package_root / str(value or default)).resolve()
    try:
        path.relative_to(package_root)
    except ValueError as exc:
        raise RuntimeError("semantic manifest path escapes the model package") from exc
    return path


def _semantic_implementation(manifest: dict[str, Any]) -> str:
    return str(manifest.get("implementation") or "openvino_manifest")


def _semantic_model_identity(
    model_dir: Path,
    manifest: dict[str, Any],
) -> SemanticModelIdentity:
    """Generation key for a compatible joint image/text embedding space."""
    return SemanticModelIdentity(
        _semantic_implementation(manifest),
        semantic_embedding_contract(model_dir, manifest),
        _preprocessing_fingerprint(
            manifest, include_text=not bool(str(manifest.get("embedding_space_id") or "").strip())
        ),
        _semantic_dimensions(manifest),
    )


def _semantic_tokenizer(
    model_dir: Path,
    text_spec: Mapping[str, Any],
) -> SemanticTokenizer:
    tokenizer_kind = str(text_spec.get("tokenizer_kind") or "openclip_bpe")
    if tokenizer_kind == "openclip_bpe":
        path = _semantic_package_path(
            model_dir,
            text_spec.get("tokenizer_path"),
            "tokenizer/bpe_simple_vocab_16e6.txt.gz",
        )
        if not path.is_file():
            raise RuntimeError("semantic tokenizer file is missing")
        return OpenClipTokenizerAdapter(
            path,
            max_length=int(text_spec.get("max_length") or 77),
        )
    if tokenizer_kind == "siglip2":
        from .siglip2_search import Siglip2Tokenizer

        path = _semantic_package_path(
            model_dir,
            text_spec.get("tokenizer_path"),
            "tokenizer.json",
        )
        if not path.is_file():
            raise RuntimeError("semantic tokenizer file is missing")
        return Siglip2Tokenizer(path)
    raise RuntimeError(f"unsupported semantic tokenizer: {tokenizer_kind}")


def _semantic_text_inputs(
    text_spec: Mapping[str, Any],
    tokenized: Mapping[str, np.ndarray],
    compiled_model: Any,
) -> dict[str, np.ndarray]:
    configured = text_spec.get("inputs")
    if isinstance(configured, dict) and configured:
        input_names = {str(key): str(value) for key, value in configured.items()}
    else:
        input_names = {
            "input_ids": str(
                text_spec.get("input") or compiled_model.input(0).get_any_name()
            )
        }
    missing = sorted(set(input_names) - set(tokenized))
    if missing:
        raise RuntimeError(
            "semantic tokenizer did not produce required inputs: " + ", ".join(missing)
        )
    return {
        model_input: np.asarray(tokenized[logical_name], dtype=np.int64)
        for logical_name, model_input in input_names.items()
    }


def _semantic_named_inputs(
    spec: Mapping[str, Any],
    prepared: Mapping[str, np.ndarray],
    compiled_model: Any,
) -> dict[str, np.ndarray]:
    configured = spec.get("inputs")
    if not isinstance(configured, dict) or not configured:
        raise RuntimeError("semantic manifest is missing its input mapping")
    names = {str(key): str(value) for key, value in configured.items()}
    missing = sorted(set(names) - set(prepared))
    if missing:
        raise RuntimeError(
            "semantic preprocessor did not produce required inputs: " + ", ".join(missing)
        )
    return {model_name: np.asarray(prepared[key]) for key, model_name in names.items()}


class OpenVinoManifestEncoder:
    """OpenVINO dual-encoder loaded entirely from a local model package."""

    def __init__(
        self,
        model_dir: Path,
        manifest: dict[str, Any],
        device: str,
        identity: SemanticModelIdentity | None = None,
    ) -> None:
        from openvino import Core
        self.model_dir = Path(model_dir)
        image_spec = dict(manifest.get("image") or {})
        text_spec = dict(manifest.get("text") or {})
        image_model = _semantic_package_path(
            self.model_dir, manifest.get("image_model"), "image_encoder.xml"
        )
        text_model = _semantic_package_path(
            self.model_dir, manifest.get("text_model"), "text_encoder.xml"
        )
        if not image_model.is_file() or not text_model.is_file():
            raise RuntimeError("semantic image or text OpenVINO model is missing")
        from .inference_runtime.worker_topology import openvino_gpu_compile_config

        core = Core()
        compile_config = openvino_gpu_compile_config(device)
        self._image_model = core.compile_model(str(image_model), device, compile_config)
        self._text_model = core.compile_model(str(text_model), device, compile_config)
        self._tokenizer = _semantic_tokenizer(self.model_dir, text_spec)
        self.vocabulary_digest = self._tokenizer.vocabulary_digest
        self._image_spec = image_spec
        self._text_spec = text_spec
        self._identity = identity or _semantic_model_identity(self.model_dir, manifest)

    @property
    def identity(self) -> SemanticModelIdentity:
        return self._identity

    @staticmethod
    def _output(compiled: Any, result: Any, name: str) -> np.ndarray:
        if name:
            return np.asarray(result[compiled.output(name)])
        return np.asarray(result[compiled.output(0)])

    def encode_images(self, images: Sequence[np.ndarray]) -> np.ndarray:
        return self.encode_prepared_images(self.prepare_images(images, self._image_spec))

    @staticmethod
    def prepare_images(
        images: Sequence[np.ndarray],
        spec: dict[str, Any],
    ) -> np.ndarray | dict[str, np.ndarray]:
        size = int(spec.get("size") or 256)
        mean = np.asarray(spec.get("mean") or [0.48145466, 0.4578275, 0.40821073], dtype=np.float32)
        std = np.asarray(spec.get("std") or [0.26862954, 0.26130258, 0.27577711], dtype=np.float32)
        prepared = []
        for image in images:
            height, width = image.shape[:2]
            interpolation_name = str(spec.get("interpolation") or "bicubic").lower()
            if interpolation_name == "linear":
                interpolation = cv2.INTER_LINEAR
            elif interpolation_name == "bicubic":
                interpolation = cv2.INTER_CUBIC
            else:
                interpolation = cv2.INTER_AREA
            resize_mode = str(spec.get("resize_mode") or "shortest_center_crop")
            if resize_mode == "fixed":
                resized = cv2.resize(image, (size, size), interpolation=interpolation)
            elif resize_mode == "shortest_center_crop":
                scale = size / max(1, min(height, width))
                resized = cv2.resize(
                    image,
                    (max(size, round(width * scale)), max(size, round(height * scale))),
                    interpolation=interpolation,
                )
                top = max(0, (resized.shape[0] - size) // 2)
                left = max(0, (resized.shape[1] - size) // 2)
                resized = resized[top:top + size, left:left + size]
            else:
                raise RuntimeError(f"unsupported semantic resize mode: {resize_mode}")
            rgb = cv2.cvtColor(resized, cv2.COLOR_BGR2RGB).astype(np.float32) / 255.0
            prepared.append(np.transpose((rgb - mean) / std, (2, 0, 1)))
        return np.stack(prepared).astype(np.float32)

    def encode_prepared_images(
        self, batch: np.ndarray | Mapping[str, np.ndarray]
    ) -> np.ndarray:
        spec = self._image_spec
        batch_size = int(spec.get("batch_size") or 0)
        row_count = (
            len(next(iter(batch.values())))
            if isinstance(batch, Mapping)
            else len(batch)
        )
        if batch_size == 1 and row_count > 1:
            return np.concatenate([
                self.encode_prepared_images(
                    {name: value[index:index + 1] for name, value in batch.items()}
                    if isinstance(batch, Mapping)
                    else batch[index:index + 1]
                )
                for index in range(row_count)
            ])
        if isinstance(batch, Mapping):
            inputs = _semantic_named_inputs(spec, batch, self._image_model)
        else:
            input_name = str(spec.get("input") or self._image_model.input(0).get_any_name())
            inputs = {input_name: batch}
        result = self._image_model(inputs)
        return normalized_matrix(self._output(self._image_model, result, str(spec.get("output") or "")))

    def encode_text(self, texts: Sequence[str]) -> np.ndarray:
        try:
            tokens = self._tokenizer(list(texts))
        except Exception as exc:
            # A tokenizer exception can include the query. Only report the
            # failure type across the worker boundary.
            raise SemanticInferenceError(f"semantic tokenization failed ({type(exc).__name__})") from exc
        return self.encode_tokens(tokens)

    def encode_tokens(self, tokens: Mapping[str, np.ndarray]) -> np.ndarray:
        inputs = _semantic_text_inputs(self._text_spec, tokens, self._text_model)
        result = self._text_model(inputs)
        return normalized_matrix(self._output(self._text_model, result, str(self._text_spec.get("output") or "")))

    def close(self) -> None:
        self._image_model = None
        self._text_model = None


def _semantic_encoder_worker_main(
    connection: Any,
    model_dir: str,
    manifest: dict[str, Any],
    device: str,
    identity: SemanticModelIdentity | None = None,
) -> None:
    from .inference import _disable_worker_core_dumps, _set_worker_process_name

    _set_worker_process_name("semantic")
    _disable_worker_core_dumps()
    encoder: OpenVinoManifestEncoder | None = None
    try:
        encoder = OpenVinoManifestEncoder(
            Path(model_dir), manifest, device, identity=identity
        )
        connection.send({
            "type": "ready", "pid": multiprocessing.current_process().pid,
            "vocabulary_digest": encoder.vocabulary_digest,
        })
        while True:
            request = connection.recv()
            request_id = int(request.get("id") or 0)
            operation = str(request.get("op") or "")
            if operation == "shutdown":
                connection.send({"id": request_id, "type": "stopped"})
                return
            try:
                if operation == "images":
                    raw_batch = request["batch"]
                    if isinstance(raw_batch, dict):
                        batch = {
                            str(name): np.asarray(value)
                            for name, value in raw_batch.items()
                        }
                    else:
                        batch = np.asarray(raw_batch, dtype=np.float32)
                    result = encoder.encode_prepared_images(batch)
                elif operation == "text":
                    # Drop the prompts before blocking on the next request.
                    result = encoder.encode_text(request.pop("texts"))
                else:
                    raise ValueError(f"unknown semantic inference operation: {operation}")
                connection.send({"id": request_id, "type": "result", "value": result})
            except Exception as exc:
                connection.send({"id": request_id, "type": "error", "error": str(exc)})
    except (EOFError, BrokenPipeError):
        return
    except BaseException as exc:
        try:
            connection.send({"type": "fatal", "error": str(exc)})
        except (BrokenPipeError, OSError):
            pass
    finally:
        if encoder is not None:
            encoder.close()
        connection.close()


class IsolatedOpenVinoManifestEncoder:
    """OpenVINO encoder proxy backed by a named, failure-isolated process."""

    def __init__(
        self,
        model_dir: Path,
        manifest: dict[str, Any],
        device: str,
        identity: SemanticModelIdentity | None = None,
    ) -> None:
        self.model_dir = Path(model_dir)
        self.manifest = dict(manifest)
        self.device = str(device)
        self._image_spec = dict(manifest.get("image") or {})
        # The worker owns the tokenizer. Loading a second vocabulary here
        # holds the GIL long enough to stall the server during startup.
        self._vocabulary_digest: str | None = None
        self._vocabulary_error = ""
        self._identity = identity or _semantic_model_identity(self.model_dir, manifest)
        self._context = multiprocessing.get_context("spawn")
        self._connection: Any = None
        self._process: Any = None
        self._lock = threading.RLock()
        self._request_id = 0
        self._closed = False
        self._start_locked()

    @property
    def identity(self) -> SemanticModelIdentity:
        return self._identity

    @property
    def worker_pid(self) -> int | None:
        process = self._process
        return int(process.pid) if process is not None and process.is_alive() else None

    def _start_locked(self) -> None:
        parent, child = self._context.Pipe(duplex=True)
        process = self._context.Process(
            target=_semantic_encoder_worker_main,
            args=(child, str(self.model_dir), self.manifest, self.device, self._identity),
            name="survng-semantic-inference",
            daemon=False,
        )
        try:
            process.start()
            child.close()
            if not parent.poll(SEMANTIC_WORKER_START_TIMEOUT_SECONDS):
                raise RuntimeError("semantic inference worker startup timed out")
            try:
                message = parent.recv()
            except EOFError as exc:
                process.join(timeout=0.25)
                exitcode = process.exitcode
                if exitcode is None:
                    detail = ""
                elif exitcode < 0:
                    detail = f" (signal {-exitcode})"
                else:
                    detail = f" (exit code {exitcode})"
                raise RuntimeError(
                    f"semantic inference worker exited during startup{detail}"
                ) from exc
            if message.get("type") != "ready":
                raise RuntimeError(
                    str(message.get("error") or "semantic inference worker failed to start")
                )
            # A retry must use the exact tokenizer bytes loaded by the
            # original worker, even if the package was replaced in place.
            digest = message.get("vocabulary_digest")
            if not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest):
                self._vocabulary_error = "semantic worker did not identify its vocabulary"
            elif self._vocabulary_digest is not None and digest != self._vocabulary_digest:
                self._vocabulary_error = "semantic worker vocabulary changed, reload Smart Search"
            if self._vocabulary_error:
                raise SemanticInferenceError(self._vocabulary_error)
            self._vocabulary_digest = digest
        except BaseException:
            parent.close()
            try:
                child.close()
            except OSError:
                pass
            if process.pid is not None:
                if process.is_alive():
                    process.terminate()
                process.join(timeout=3.0)
                if process.is_alive():
                    process.kill()
                    process.join(timeout=2.0)
                if process.is_alive():
                    self._closed = True
                    self._process = process
                    raise SemanticInferenceError("rejected semantic inference worker did not stop")
            raise
        self._connection = parent
        self._process = process
        LOGGER.info(
            "Semantic inference worker ready pid=%s device=%s",
            process.pid,
            self.device,
        )

    def _stop_locked(self) -> None:
        process = self._process
        connection = self._connection
        stubborn = False
        if process is not None and process.is_alive() and connection is not None:
            try:
                self._request_id += 1
                connection.send({"id": self._request_id, "op": "shutdown"})
                if connection.poll(5.0):
                    connection.recv()
            except (BrokenPipeError, EOFError, OSError):
                pass
        if process is not None:
            process.join(timeout=5.0)
            if process.is_alive():
                process.terminate()
                process.join(timeout=3.0)
            if process.is_alive():
                process.kill()
                process.join(timeout=2.0)
            stubborn = process.is_alive()
        if connection is not None:
            connection.close()
        self._process = None
        self._connection = None
        if stubborn:
            raise RuntimeError("semantic inference worker did not stop")

    def _request(self, operation: str, field: str, value: Any) -> np.ndarray:
        with self._lock:
            if self._closed:
                raise RuntimeError("semantic inference worker is closed")
            if self._vocabulary_error:
                # Do not recompile both towers for every queued event.
                raise SemanticInferenceError(self._vocabulary_error)
            for attempt in range(2):
                try:
                    if self._closed:
                        raise RuntimeError("semantic inference worker is closed")
                    if self._process is None or not self._process.is_alive():
                        self._stop_locked()
                        self._start_locked()
                    self._request_id += 1
                    request_id = self._request_id
                    self._connection.send({
                        "id": request_id,
                        "op": operation,
                        field: value,
                    })
                    if not self._connection.poll(SEMANTIC_WORKER_REQUEST_TIMEOUT_SECONDS):
                        raise RuntimeError("semantic inference worker request timed out")
                    message = self._connection.recv()
                    if int(message.get("id") or 0) != request_id:
                        raise RuntimeError("semantic inference worker response was out of sequence")
                    if message.get("type") != "result":
                        raise SemanticInferenceError(
                            str(message.get("error") or "semantic inference worker failed")
                        )
                    return normalized_matrix(message["value"])
                except SemanticInferenceError:
                    raise
                except (BrokenPipeError, EOFError, OSError, RuntimeError):
                    self._stop_locked()
                    if attempt:
                        raise
            raise RuntimeError("semantic inference worker failed")

    def encode_images(self, images: Sequence[np.ndarray]) -> np.ndarray:
        batch = OpenVinoManifestEncoder.prepare_images(images, self._image_spec)
        return self._request("images", "batch", batch)

    def encode_text(self, texts: Sequence[str]) -> np.ndarray:
        return self._request("text", "texts", [str(text) for text in texts])

    def close(self) -> None:
        self.abort()
        with self._lock:
            self._stop_locked()

    def abort(self) -> None:
        """Interrupt in-flight inference so application shutdown stays bounded."""
        self._closed = True
        process = self._process
        if process is not None and process.is_alive():
            process.terminate()


@dataclass
class _SemanticEventRevision:
    event: dict[str, Any]
    valid: bool = True
    pending: bool = False
    historical: bool = False
    outcome: str = ""


def _semantic_revision_value(value: object) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError, OverflowError):
        return 0


def _media_failure_key(event: Mapping[str, Any]) -> str:
    # The revision counters include object changes. Avoid hashing the raw
    # object representation, which differs between history and live reads.
    key = (_semantic_revision_value(event.get("evidence_revision")),
           _semantic_revision_value(event.get("scene_media_revision")),
           str(event.get("snapshot_path") or ""))
    return hashlib.sha256(json.dumps(key).encode()).hexdigest()


def _semantic_evidence_identity(event: Mapping[str, Any]) -> tuple[Any, ...]:
    """Identity of the image and detections an in-flight embedding describes.

    Operational fields such as cover-requirement attempts change without
    changing that image. They must not cancel an encode that is already running.
    """
    objects = event.get("objects_json")
    if not isinstance(objects, str):
        try:
            objects = json.dumps(
                event.get("objects") or [],
                sort_keys=True,
                default=str,
                separators=(",", ":"),
            )
        except (TypeError, ValueError):
            objects = ""
    return (
        _semantic_revision_value(event.get("id")),
        _semantic_revision_value(event.get("evidence_revision")),
        _semantic_revision_value(event.get("scene_media_revision")),
        str(event.get("snapshot_path") or ""),
        objects,
    )


def _ollama_jpeg_bytes(image: np.ndarray) -> bytes:
    if not isinstance(image, np.ndarray) or image.ndim != 3 or image.shape[2] != 3 or image.size == 0:
        raise RuntimeError("semantic image must be a BGR frame")
    if image.dtype != np.uint8:
        raise RuntimeError("semantic image must be an 8-bit BGR frame")
    frame = np.ascontiguousarray(image)
    height, width = frame.shape[:2]
    longest = max(height, width)
    if longest > OLLAMA_MAX_IMAGE_EDGE:
        scale = OLLAMA_MAX_IMAGE_EDGE / longest
        frame = cv2.resize(
            frame,
            (max(1, round(width * scale)), max(1, round(height * scale))),
            interpolation=cv2.INTER_AREA,
        )
    success, encoded = cv2.imencode(
        ".jpg",
        frame,
        [int(cv2.IMWRITE_JPEG_QUALITY), OLLAMA_JPEG_QUALITY],
    )
    if not success:
        raise RuntimeError("semantic image could not be encoded")
    return encoded.tobytes()


class OllamaEmbeddingEncoder:
    """EmbeddingGemma-style encoder backed by a local or configured Ollama server.

    Text queries receive the search-task prefix. Images are sent as JPEG bytes
    with no prefix, matching EmbeddingGemma 2's multimodal input contract.
    """

    def __init__(self, config: SemanticSearchConfig, identity: SemanticModelIdentity) -> None:
        self.config = config
        self._identity = identity
        self._closed = False
        self._lock = threading.Lock()
        self._active: http.client.HTTPConnection | None = None
        self._connection: http.client.HTTPConnection | None = None
        self._connection_key: tuple[str, str, int] | None = None

    @property
    def identity(self) -> SemanticModelIdentity:
        return self._identity

    def probe(self) -> None:
        self.encode_text(["ready"])

    def encode_text(self, texts: Sequence[str]) -> np.ndarray:
        prompts = [str(text) for text in texts]
        if not prompts:
            raise RuntimeError("semantic text batch cannot be empty")
        return self._embed([f"{OLLAMA_SEARCH_QUERY_PREFIX}{prompt}" for prompt in prompts])

    def encode_images(self, images: Sequence[np.ndarray]) -> np.ndarray:
        if not images:
            raise RuntimeError("semantic image batch cannot be empty")
        encoded = [
            {"image": base64.b64encode(_ollama_jpeg_bytes(image)).decode("ascii")}
            for image in images
        ]
        parts = [
            self._embed(encoded[offset:offset + OLLAMA_IMAGE_BATCH_SIZE])
            for offset in range(0, len(encoded), OLLAMA_IMAGE_BATCH_SIZE)
        ]
        return parts[0] if len(parts) == 1 else np.concatenate(parts)

    def _embed(self, inputs: list[Any]) -> np.ndarray:
        payload = self._post_embed({
            "model": self.config.ollama_model,
            "input": inputs,
            "dimensions": int(self.config.ollama_dimensions),
            "keep_alive": OLLAMA_KEEP_ALIVE,
        })
        embeddings = payload.get("embeddings")
        if not isinstance(embeddings, list) or len(embeddings) != len(inputs):
            raise RuntimeError("Ollama embeddings response did not match the request")
        matrix = normalized_matrix(embeddings)
        if matrix.shape[1] != self._identity.dimensions:
            raise RuntimeError(
                f"Ollama embeddings returned {matrix.shape[1]} dimensions; "
                f"expected {self._identity.dimensions}"
            )
        return matrix

    def _drop_connection(self) -> None:
        with self._lock:
            connection = self._connection
            self._connection = None
            self._connection_key = None
            if self._active is connection:
                self._active = None
        if connection is not None:
            try:
                connection.close()
            except OSError:
                return

    def _open_connection(self) -> tuple[http.client.HTTPConnection, str]:
        parsed = urlsplit(self.config.ollama_base_url)
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        key = (parsed.scheme, parsed.hostname or "", port)
        request_path = f"{parsed.path.rstrip('/')}/api/embed"
        with self._lock:
            if self._closed:
                raise RuntimeError("Ollama embedding encoder is closed")
            reusable = self._connection
            if (
                reusable is not None
                and self._connection_key == key
                and reusable.sock is not None
            ):
                self._active = reusable
                return reusable, request_path
            previous = self._connection
            self._connection = None
            self._connection_key = None
        if previous is not None:
            try:
                previous.close()
            except OSError:
                pass
        connection_type = (
            http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
        )
        connection = connection_type(key[1], port, timeout=self.config.ollama_timeout_seconds)
        with self._lock:
            if self._closed:
                connection.close()
                raise RuntimeError("Ollama embedding encoder is closed")
            self._connection = connection
            self._connection_key = key
            self._active = connection
        return connection, request_path

    def _post_embed(self, payload: dict[str, Any]) -> dict[str, Any]:
        body = json.dumps(payload, separators=(",", ":"), allow_nan=False).encode("utf-8")
        for attempt in (1, 2):
            connection, request_path = self._open_connection()
            try:
                connection.request(
                    "POST",
                    request_path,
                    body=body,
                    headers={"Content-Type": "application/json", "Connection": "keep-alive"},
                )
                response = connection.getresponse()
                raw = response.read(OLLAMA_MAX_RESPONSE_BYTES + 1)
                status = int(response.status)
            except Exception as exc:
                self._drop_connection()
                if self._closed:
                    raise RuntimeError("Ollama embedding encoder is closed") from exc
                if attempt == 2:
                    raise RuntimeError(
                        f"Ollama embeddings request failed ({type(exc).__name__})"
                    ) from exc
                continue
            finally:
                with self._lock:
                    if self._active is connection:
                        self._active = None
            break
        else:
            raise RuntimeError("Ollama embeddings request failed")
        if len(raw) > OLLAMA_MAX_RESPONSE_BYTES:
            self._drop_connection()
            raise RuntimeError("Ollama embeddings response was too large")
        try:
            decoded = json.loads(raw.decode("utf-8"))
        except (UnicodeError, json.JSONDecodeError) as exc:
            if status >= 400:
                raise RuntimeError(f"Ollama embeddings returned HTTP {status}") from exc
            raise RuntimeError("Ollama embeddings returned an invalid response") from exc
        if not isinstance(decoded, dict):
            raise RuntimeError("Ollama embeddings returned an invalid response")
        if status >= 400:
            detail = decoded.get("error")
            message = f"Ollama embeddings returned HTTP {status}"
            if isinstance(detail, str) and detail.strip():
                message = f"{message}: {' '.join(detail.split())[:200]}"
            raise RuntimeError(message)
        return decoded

    def abort(self) -> None:
        with self._lock:
            self._closed = True
        self._drop_connection()

    def close(self) -> None:
        self.abort()


def _quarantine_failure_is_systemic(exc: BaseException) -> bool:
    """True when the next quarantine item would fail for the same reason.

    Event-specific decode and payload errors are deferred. Database, encoder,
    and worker failures return to supervisor recovery instead of being recorded
    as a run of bad events.
    """
    if isinstance(exc, (sqlite3.Error, MemoryError, SemanticInferenceError)):
        return True
    if isinstance(exc, OSError):
        filename = str(getattr(exc, "filename", "") or "")
        return any(token in filename for token in ("sqlite", "model", "manifest"))
    if isinstance(exc, RuntimeError) and not isinstance(exc, SemanticMediaUnavailable):
        text = str(exc).lower()
        return any(token in text for token in ("encoder", "worker", "model store"))
    return False


class SemanticMediaUnavailable(RuntimeError):
    """A retained historical image is temporarily unavailable for projection."""


class SemanticSearchService(DisabledSemanticSearch):
    """Low-priority asynchronous incident indexer and text search service."""

    ATTRIBUTE_BANK_RETRY_SECONDS = 60.0

    def __init__(self, config: SemanticSearchConfig, index: SemanticIndex, model_dir: Path, manifest: dict[str, Any]) -> None:
        super().__init__(config, index)
        self.model_dir = model_dir
        self.manifest = manifest
        self.encoder: SemanticEncoder | None = None
        self._queue: queue.PriorityQueue[tuple[int, int, dict[str, Any] | None]] = (
            queue.PriorityQueue(config.worker_queue_size)
        )
        self._queue_sequence = itertools.count()
        self._live_queue_reserve = max(1, min(16, config.worker_queue_size // 4))
        self._thread: threading.Thread | None = None
        self._backfill_thread: threading.Thread | None = None
        self._backfill_running = False
        self._bootstrap_thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._storage_dir = Path()
        self._media_storage: MediaStorageRegistry | None = None
        self._error = ""
        self._indexed = 0
        self._skipped_missing = 0
        self._state = "stopped"
        self._initialization_attempts = 0
        self._next_retry_at = 0.0
        self._active_device = str(config.device)
        self._fallback_active = False
        self._encoder_lock = threading.RLock()
        self._lifecycle_lock = threading.Lock()
        self._event_revision_lock = threading.RLock()
        # Tokens are retained by queued/in-flight work, not by process lifetime.
        self._event_revisions: weakref.WeakValueDictionary[int, _SemanticEventRevision] = weakref.WeakValueDictionary()
        self._event_store: Any = None
        self._attribute_lock = threading.Lock()
        self._attribute_calibration_key: tuple[Any, ...] | None = None
        self._attribute_calibration: AttributeCalibration | None = None
        self._attribute_calibration_error = ""
        self._attribute_bank: AttributeBank | None = None
        self._attribute_bank_key: tuple[Any, ...] | None = None
        self._attribute_bank_retry_at = 0.0
        self._attribute_bank_failed_key: tuple[Any, ...] | None = None

    def start(self, event_store: Any, storage_dir: Path, media_storage: MediaStorageRegistry | None = None) -> None:
        with self._lifecycle_lock:
            if self._state in {"initializing", "recovering", "ready", "stopping"}:
                return
            # A stop during bootstrap has no worker available to consume the
            # sentinel. Never let that stale sentinel terminate the next
            # generation as soon as it starts.
            self._drain_queue()
            self._storage_dir = Path(storage_dir)
            self._media_storage = media_storage
            self._event_store = event_store
            self._stop.clear()
            self._state = "initializing"
            self._bootstrap_thread = threading.Thread(
                target=self._initialize,
                args=(event_store,),
                name="survng-semantic-loader",
                daemon=True,
            )
            self._bootstrap_thread.start()

    def _initialize(self, event_store: Any) -> None:
        # Here, not at construction: a replacement rejected before it starts
        # must not change the index the running service uses. First, so this
        # service's loads are for its own window.
        self.index.set_cache_window_days(self.config.search_cache_days)
        self.index.bind_thread_stop(self._stop.is_set)
        retry_seconds = SEMANTIC_WORKER_RETRY_INITIAL_SECONDS
        configured_device = str(self.config.device)
        target_device = configured_device
        configured_device_failures = 0
        identity: SemanticModelIdentity | None = None
        while not self._stop.is_set():
            try:
                # A package without its image encoder fails in the worker
                # constructor. Resolve only after the files exist so a test
                # double, or a retry once the files appear, still runs.
                if self.config.implementation == "ollama":
                    resolved = identity or self.index.resolve_ollama_identity(self.config)
                    identity = resolved
                    encoder = OllamaEmbeddingEncoder(self.config, resolved)
                    encoder.probe()
                elif self.config.implementation == "siglip2":
                    from .siglip2_search import (
                        Siglip2DownloadInterrupted,
                        ensure_siglip2_package,
                        siglip2_package_dir,
                    )

                    try:
                        package = ensure_siglip2_package(
                            siglip2_package_dir(self.config.siglip2_model_dir, self._storage_dir),
                            should_stop=self._stop.is_set,
                        )
                    except Siglip2DownloadInterrupted:
                        if self._stop.is_set():
                            return
                        raise
                    self.model_dir = package
                    self.manifest = load_semantic_manifest(package)
                    resolved = identity or self.index.resolve_siglip2_identity()
                    identity = resolved
                    encoder = IsolatedOpenVinoManifestEncoder(
                        self.model_dir,
                        self.manifest,
                        target_device,
                        resolved,
                    )
                else:
                    resolved = identity
                    if resolved is None:
                        try:
                            resolved = self.index.resolve_model_identity(
                                self.model_dir, self.manifest
                            )
                        except RuntimeError as exc:
                            if "artifact is missing" not in str(exc):
                                raise
                        else:
                            identity = resolved
                    encoder = IsolatedOpenVinoManifestEncoder(
                        self.model_dir,
                        self.manifest,
                        target_device,
                        resolved,
                    )
            except Exception as exc:
                reason = str(exc).strip() or "semantic inference worker exited during startup"
                download_failure = reason.startswith("SigLIP 2 ")
                if target_device == configured_device and not download_failure:
                    configured_device_failures += 1
                use_cpu_fallback = bool(
                    self.config.implementation != "ollama"
                    and not download_failure
                    and target_device == configured_device
                    and configured_device.strip().upper() != "CPU"
                    and configured_device_failures
                    >= SEMANTIC_WORKER_CONFIGURED_DEVICE_ATTEMPTS
                )
                wait_seconds = (
                    SEMANTIC_WORKER_FALLBACK_DELAY_SECONDS
                    if use_cpu_fallback
                    else retry_seconds
                )
                if use_cpu_fallback:
                    target_device = "CPU"
                with self._lifecycle_lock:
                    if self._stop.is_set() or self._state not in {"initializing", "recovering"}:
                        return
                    self._initialization_attempts += 1
                    self._error = reason
                    self._state = "recovering"
                    self._active_device = self._reported_device(target_device)
                    self._fallback_active = (
                        self.config.implementation != "ollama"
                        and (use_cpu_fallback or target_device != configured_device)
                    )
                    self._next_retry_at = time.monotonic() + wait_seconds
                    attempt = self._initialization_attempts
                if use_cpu_fallback:
                    LOGGER.warning(
                        "semantic search %s worker startup failed after %d attempts: %s; "
                        "falling back to CPU in %.0fs",
                        configured_device,
                        configured_device_failures,
                        reason,
                        wait_seconds,
                    )
                else:
                    LOGGER.warning(
                        "semantic search %s worker startup failed (attempt %d): %s; "
                        "retrying in %.0fs",
                        target_device,
                        attempt,
                        reason,
                        wait_seconds,
                    )
                if self._stop.wait(wait_seconds):
                    return
                if not use_cpu_fallback:
                    retry_seconds = min(
                        SEMANTIC_WORKER_RETRY_MAX_SECONDS,
                        retry_seconds * 2.0,
                    )
                continue
            break
        else:
            return

        if self._stop.is_set():
            encoder.close()
            return

        with self._lifecycle_lock:
            if self._stop.is_set() or self._state not in {"initializing", "recovering"}:
                should_close = True
            else:
                should_close = False
                self.encoder = encoder
                self._error = ""
                self._next_retry_at = 0.0
                self._active_device = self._reported_device(target_device)
                self._fallback_active = (
                    self.config.implementation != "ollama"
                    and target_device != configured_device
                )
                self._state = "ready"
                self._thread = threading.Thread(
                    target=self._run, name="survng-semantic", daemon=True
                )
                self._backfill_thread = threading.Thread(
                    target=self._run_backfill,
                    args=(event_store,),
                    name="survng-semantic-backfill",
                    daemon=True,
                )
                # Start while lifecycle publication is locked so close() can never
                # observe an assigned but not-yet-started thread and attempt to join it.
                self._thread.start()
                self._backfill_thread.start()
        if should_close:
            encoder.close()

    def _history_queue_has_capacity(self) -> bool:
        return (
            self._queue.qsize()
            < self.config.worker_queue_size - self._live_queue_reserve
        )

    def _run_backfill(self, event_store: Any) -> None:
        """Retry transient failures and periodically revisit quarantined media."""
        self.index.bind_thread_stop(self._stop.is_set)
        while not self._stop.is_set():
            try:
                self._set_backfill_running(True)
                try:
                    self._retry_quarantined_media(event_store)
                    self._backfill(event_store)
                finally:
                    self._set_backfill_running(False)
                encoder = self.encoder
                if encoder is not None:
                    self.index.warm_after_backfill(encoder.identity, self._stop)
                if encoder is None or not self.index.has_media_failures(encoder.identity):
                    return
                if self._stop.wait(SEMANTIC_MEDIA_QUARANTINE_RETRY_SECONDS):
                    return
            except Exception as exc:
                self._set_backfill_running(False)
                self._error = str(exc)
                LOGGER.warning("semantic historical indexing interrupted: %s", exc)
                if self._stop.wait(SEMANTIC_BACKFILL_RETRY_SECONDS):
                    return

    def _set_backfill_running(self, running: bool) -> None:
        with self._lifecycle_lock:
            self._backfill_running = running

    def _retry_quarantined_media(self, event_store: Any) -> None:
        encoder = self.encoder
        getter = getattr(event_store, "get", None)
        if encoder is None or not callable(getter):
            return
        for event_id in self.index.due_media_failures(encoder.identity):
            if self._stop.is_set():
                return
            try:
                event = getter(event_id)
                if event is None:
                    self.index.clear_media_failure(encoder.identity, event_id)
                    continue
                with self._event_revision_lock:
                    queued = self._revision_event(event, refresh=True)
                    revision = queued["_semantic_revision"]
                    if revision.pending:
                        continue
                    deadline = self.index.media_retry_at(encoder.identity, queued)
                    if deadline is not None and time.time() < deadline:
                        continue
                    revision.historical = True
                    revision.pending = True
                try:
                    self.index_event(queued)
                except SemanticMediaUnavailable as exc:
                    self.index.record_media_failure(encoder.identity, event_id, exc, event=queued)
                    continue
                finally:
                    revision.pending = False
            except Exception as exc:
                if _quarantine_failure_is_systemic(exc):
                    raise
                LOGGER.warning(
                    "semantic quarantine deferred event %s after %s",
                    event_id,
                    type(exc).__name__,
                )
                self.index.defer_media_failure(encoder.identity, event_id)
                continue
            if self.projection_current(queued) or not self._quarantine_retry_useful(queued):
                self.index.clear_media_failure(encoder.identity, event_id)
            else:
                self.index.defer_media_failure(encoder.identity, event_id)

    def _quarantine_retry_useful(self, event: dict[str, Any]) -> bool:
        """False when another retry cannot create or remove semantic evidence."""
        if semantic_event_searchable(event):
            return True
        return next(self._scene_observations(int(event.get("id") or 0)), None) is not None

    def _history_pending(self) -> bool:
        with self._event_revision_lock:
            return any(
                token.historical and token.pending
                for token in self._event_revisions.values()
            )

    def _wait_for_queued_history(self) -> None:
        """Let queued history finish before the cursor moves past it.

        Direct backfill calls used by tests have no worker thread. They keep
        the previous queue-and-return behavior.
        """
        worker = self._thread
        if worker is None or not worker.is_alive():
            return
        while not self._stop.is_set() and self._history_pending():
            self._stop.wait(0.05)

    def _finish_history_page(self, tokens: list[_SemanticEventRevision]) -> bool:
        self._wait_for_queued_history()
        if self._stop.is_set():
            return False
        if any(token.outcome == "failed" for token in tokens):
            raise RuntimeError("semantic historical indexing failed")
        return True

    def _backfill(self, event_store: Any) -> None:
        encoder = self.encoder
        if encoder is None:
            return
        identity = encoder.identity
        if not self.config.index_full_frame:
            self.index.delete_generation_source(identity, "full_frame")
        if not self.config.index_object_crops:
            self.index.delete_generation_source(identity, "object_crop")
        state = self.index.backfill_state(identity)
        if state.complete and state.head_created_at is not None and state.head_id is not None:
            head = self._backfill_newer(
                event_store,
                state.head_created_at,
                state.head_id,
            )
            if head is None:
                return
            if head != (state.head_created_at, state.head_id):
                self.index.save_backfill_state(identity, SemanticBackfillState(
                    before_created_at=state.before_created_at,
                    before_id=state.before_id,
                    head_created_at=head[0],
                    head_id=head[1],
                    complete=True,
                ))
            return
        before_created_at = state.before_created_at
        before_id = state.before_id
        head_created_at = state.head_created_at
        head_id = state.head_id
        if head_created_at is not None and head_id is not None:
            head = self._backfill_newer(
                event_store, head_created_at, head_id,
            )
            if head is None:
                return
            head_created_at, head_id = head
        while not self._stop.is_set():
            rows = event_store.recent_compact(
                self.config.backfill_batch_size,
                before_created_at,
                before_id,
            )
            if not rows:
                self.index.save_backfill_state(identity, SemanticBackfillState(
                    before_created_at=before_created_at,
                    before_id=before_id,
                    head_created_at=head_created_at,
                    head_id=head_id,
                    complete=True,
                ))
                return
            if head_created_at is None or head_id is None:
                head_created_at = str(rows[0].get("created_at") or "")
                head_id = int(rows[0].get("id") or 0)
            tokens = self._consume_backfill_rows(event_store, rows)
            if tokens is None or not self._finish_history_page(tokens):
                return
            last = rows[-1]
            before_created_at = str(last.get("created_at") or "")
            before_id = int(last.get("id") or 0)
            finished = len(rows) < self.config.backfill_batch_size
            self.index.save_backfill_state(identity, SemanticBackfillState(
                before_created_at=before_created_at,
                before_id=before_id,
                head_created_at=head_created_at,
                head_id=head_id,
                complete=finished,
            ))
            if finished:
                return

    def _backfill_newer(
        self,
        event_store: Any,
        after_created_at: str,
        after_id: int,
    ) -> tuple[str, int] | None:
        """Index incidents admitted after the saved head. Return the new head."""
        newest = (after_created_at, after_id)
        before_created_at: str | None = None
        before_id: int | None = None
        first_page = True
        since = getattr(event_store, "recent_compact_since", None)
        if not callable(since):
            raise RuntimeError("event store cannot page incidents newer than the semantic cursor")
        while not self._stop.is_set():
            rows = since(
                self.config.backfill_batch_size,
                after_created_at,
                after_id,
                before_created_at,
                before_id,
            )
            if not rows:
                return newest
            if first_page:
                newest = (str(rows[0].get("created_at") or ""), int(rows[0].get("id") or 0))
                first_page = False
            tokens = self._consume_backfill_rows(event_store, rows)
            if tokens is None or not self._finish_history_page(tokens):
                return None
            if len(rows) < self.config.backfill_batch_size:
                return newest
            last = rows[-1]
            before_created_at = str(last.get("created_at") or "")
            before_id = int(last.get("id") or 0)
        return None

    def _consume_backfill_rows(
        self,
        event_store: Any,
        rows: list[dict[str, Any]],
    ) -> list[_SemanticEventRevision] | None:
        tokens: list[_SemanticEventRevision] = []
        for event in reversed(rows):
            if self._stop.is_set():
                return None
            event_id = int(event.get("id") or 0)
            has_scene = getattr(event_store, "scene_has_search_observation", None)
            scene_present = has_scene(event_id) if callable(has_scene) else next(self._scene_observations(event_id), None) is not None
            if not semantic_event_searchable(event) and not scene_present:
                if event_id > 0 and self.index.has_event_evidence(event_id):
                    # Resolve current evidence before acting on a historical snapshot.
                    self.index_event(event)
                continue
            if self.encoder and self.projection_current(event):
                continue
            while not self._stop.is_set():
                if not self._history_queue_has_capacity():
                    self._stop.wait(0.1)
                    continue
                with self._event_revision_lock:
                    # A compact history row can lack the scene revision.
                    # Resolve it after waiting for space and share in-flight
                    # work with live submissions before advancing the cursor.
                    queued = self._revision_event(event)
                    revision = queued["_semantic_revision"]
                    if revision.pending:
                        revision.historical = True
                        tokens.append(revision)
                        break
                    if self.encoder:
                        deadline = self.index.media_retry_at(self.encoder.identity, queued)
                        if deadline is not None and time.time() < deadline:
                            break
                    revision.outcome = ""
                    revision.historical = True
                    revision.pending = True
                    try:
                        self._queue.put_nowait((1, next(self._queue_sequence), queued))
                    except queue.Full:
                        revision.pending = False
                        continue
                    tokens.append(revision)
                    break
            else:
                return None
        return tokens

    def _revision_event(self, event: dict[str, Any], *, refresh: bool = False) -> dict[str, Any]:
        """Return the revision token for the latest stored evidence.

        ``refresh`` is the caller contract for a store re-read. The read
        already happens whenever an event store is attached. In-flight work
        is cancelled only when the evidence identity changes.
        """
        del refresh
        with self._event_revision_lock:
            event_id = int(event.get("id") or 0)
            # Notifications and history pages can arrive out of order. The event
            # store owns the latest snapshot even after prior tokens expire.
            getter = getattr(self._event_store, "get", None)
            latest = getter(event_id) if callable(getter) else event
            if latest is None:
                latest = {"id": event_id}
            current = self._event_revisions.get(event_id)
            payload = {key: value for key, value in dict(latest).items() if key != "_semantic_revision"}
            identity = _semantic_evidence_identity(payload)
            if current is None or _semantic_evidence_identity(current.event) != identity:
                if current is not None:
                    current.valid = False
                current = _SemanticEventRevision(payload)
                self._event_revisions[event_id] = current
            else:
                current.event = payload
            return {**current.event, "_semantic_revision": current}

    def refresh_event(self, event: dict[str, Any]) -> bool:
        """Re-read stored evidence and replace an in-flight encode when it changed."""
        with self._event_revision_lock:
            event = self._revision_event(event, refresh=True)
            return self._queue_event_revision(event)

    def queue_event(self, event: dict[str, Any]) -> bool:
        with self._event_revision_lock:
            return self._queue_event_revision(self._revision_event(event))

    def semantic_searchable(self, event: dict[str, Any]) -> bool:
        return semantic_event_searchable(event) or next(self._scene_observations(int(event.get("id") or 0)), None) is not None

    def _queue_event_revision(self, event: dict[str, Any]) -> bool:
        if not event.get("id"):
            return False
        if not semantic_event_searchable(event):
            # A negative correction is complete without an encoder. Queued
            # work checks the same policy again before any image/model work.
            scene = next(self._scene_observations(int(event["id"])), None)
            self.index.delete_event(
                int(event["id"]),
                expected_event=event,
                include_observations=scene is None,
            )
            if scene is None:
                return True
        if self.encoder is None:
            return False
        revision = event["_semantic_revision"]
        if revision.pending:
            return True
        deadline = self.index.media_retry_at(self.encoder.identity, event)
        if deadline is not None:
            if time.time() < deadline:
                return False
            revision.historical = True
        try:
            revision.pending = True
            self._queue.put_nowait((0, next(self._queue_sequence), dict(event)))
            return True
        except queue.Full:
            revision.pending = False
            self._error = "index queue is full"
            return False

    def projection_pending(self, event: dict[str, Any]) -> bool:
        with self._event_revision_lock:
            token = self._event_revisions.get(int(event.get("id") or 0))
            return bool(token and token.valid and token.pending
                        and token.event.get("evidence_revision", 0) == event.get("evidence_revision", 0)
                        and token.event.get("scene_media_revision", 0) == event.get("scene_media_revision", 0)
                        and token.event.get("snapshot_path") == event.get("snapshot_path"))

    def _projection_plan_key(self, objects: list[dict[str, Any]]) -> str:
        plan = {
            "full_frame": self.config.index_full_frame,
            "object_crops": self.config.index_object_crops,
            "crops": [semantic_crop_source_key(index, item) for index, item, _
                      in semantic_object_crop_candidates(objects, self.config.max_object_crops_per_event)],
        }
        return hashlib.sha256(json.dumps(plan, sort_keys=True).encode()).hexdigest()

    def projection_current(self, event: dict[str, Any]) -> bool:
        encoder = self.encoder
        if encoder is None:
            return False
        event_id = int(event.get("id") or 0)
        if self.config.index_object_crops and self._scene_projection_missing(event_id, encoder.identity, event):
            return False
        objects = semantic_event_objects(event)
        if not semantic_event_searchable(event):
            return not self.index.event_indexed(event_id, encoder.identity)
        if self.config.index_full_frame and not self.index.event_source_indexed(
            event_id, encoder.identity, "full_frame", event=event
        ):
            return False
        if not self.config.index_object_crops:
            return True
        desired = {
            semantic_crop_source_key(index, item)
            for index, item, _ in semantic_object_crop_candidates(objects, self.config.max_object_crops_per_event)
        }
        receipt = self.index.projection_receipt(event, encoder.identity, self._projection_plan_key(objects))
        if receipt is not None:
            # Explicitly skipped crops are terminal for this image/revision and
            # plan. Missing files and failed inference never produce receipts.
            desired = set(receipt["indexed_crop_keys"])
        return (
            self.index.event_source_keys(event_id, encoder.identity, "object_crop", event=event) == desired
            and self.index.event_source_keys(event_id, encoder.identity, "object_crop") == desired
        )

    def _run(self) -> None:
        self.index.bind_thread_stop(self._stop.is_set)
        while not self._stop.is_set():
            try:
                priority, _sequence, event = self._queue.get(timeout=0.5)
            except queue.Empty:
                continue
            if event is None:
                break
            revision = event.get("_semantic_revision")
            try:
                self.index_event(event)
                self._error = ""
                if isinstance(revision, _SemanticEventRevision):
                    revision.outcome = "done"
                if self.encoder is not None and self.projection_current(event):
                    self.index.clear_media_failure(self.encoder.identity, int(event.get("id") or 0))
                if priority > 0 and self.config.implementation != "ollama":
                    self._stop.wait(self.config.backfill_pause_seconds)
            except Exception as exc:
                self._error = str(exc)
                if isinstance(revision, _SemanticEventRevision):
                    quarantined = bool(
                        revision.valid
                        and isinstance(exc, SemanticMediaUnavailable)
                        and self.encoder is not None
                        and self.index.record_media_failure(
                            self.encoder.identity, int(event.get("id") or 0), exc, event=event,
                        )
                    )
                    revision.outcome = "quarantined" if quarantined else "failed"
                LOGGER.warning("semantic indexing failed for event %s: %s", event.get("id"), exc)
            finally:
                if isinstance(revision, _SemanticEventRevision):
                    revision.pending = False

    def _scene_projection_missing(self, event_id: int, identity, event: dict[str, Any] | None = None) -> bool:
        """True when an indexable observation has no embedding for this generation.

        Already indexed events are decided from ids and paths. Payloads are read
        only for observations that are not in the index yet. Crops that clip to
        an empty image are terminal for the current scene-media revision.
        """
        skipped = self.index.skipped_observation_keys(
            event_id,
            identity,
            int((event or {}).get("scene_media_revision") or 0),
        )
        media = getattr(self._event_store, "scene_observation_media", None)
        payloads = getattr(self._event_store, "scene_observation_payloads", None)
        indexed = self.index.indexed_observation_keys(event_id, identity)
        if not callable(media) or not callable(payloads):
            return any(
                (str(observation["id"]), str(observation.get("snapshot_path") or "")) not in indexed
                and (str(observation["id"]), str(observation.get("snapshot_path") or "")) not in skipped
                for observation in self._scene_observations(event_id)
            )
        current_media = {(str(row["id"]), str(row.get("snapshot_path") or "")): row
                         for row in media(event_id)}
        if indexed - current_media.keys():
            return True
        missing = {key[0]: row for key, row in current_media.items() if key not in indexed and key not in skipped}
        if not missing:
            return False
        for observation in payloads(list(missing)):
            source = missing[str(observation["id"])]
            if self._indexable_scene_observation({**observation, **source}):
                return True
        return False

    @staticmethod
    def _indexable_scene_observation(observation: dict[str, Any]) -> bool:
        try:
            item = json.loads(observation["payload_json"])
        except (TypeError, ValueError):
            return False
        return bool(
            isinstance(item, dict) and item.get("label") and observation.get("snapshot_path")
            and (item.get("snapshot_visible") is not False or observation.get("gallery_image_id"))
            and semantic_object_bbox(item) is not None
        )

    def _scene_observations(self, event_id: int):
        getter = getattr(self._event_store, "scene_search_observations", None)
        if not callable(getter) or not self.config.index_object_crops:
            return
        after_id = ""
        while True:
            rows = getter(event_id=event_id, after_id=after_id, limit=100)
            for observation in rows:
                if self._indexable_scene_observation(observation):
                    yield observation
            if len(rows) < 100:
                break
            after_id = str(rows[-1]["id"])
        gallery = getattr(self._event_store, "classifier_gallery_observations", None)
        if callable(gallery):
            for observation in gallery(event_id):
                if self._indexable_scene_observation(observation):
                    yield observation

    def _index_scene_observations(self, event: dict[str, Any], *, historical: bool = False) -> int:
        """Retain independently addressable crops within the existing worker budget."""
        encoder = self.encoder
        if encoder is None:
            return 0
        event_id = int(event.get("id") or 0)
        identity = encoder.identity
        written = 0
        indexed = self.index.indexed_observation_keys(event_id, identity)
        observations = list(self._scene_observations(event_id))
        desired = {
            (str(observation["id"]), str(observation.get("snapshot_path") or ""))
            for observation in observations
        }
        skipped_keys: set[tuple[str, str]] = set()
        missing_media: SemanticMediaUnavailable | None = None
        completed = True
        pending: list[tuple[np.ndarray, SemanticEvidence, dict[str, Any]]] = []
        if self.config.implementation == "ollama":
            batch_limit = OLLAMA_IMAGE_BATCH_SIZE
        elif self.config.implementation == "siglip2":
            from .siglip2_search import SIGLIP2_IMAGE_BATCH_SIZE

            batch_limit = SIGLIP2_IMAGE_BATCH_SIZE
        else:
            batch_limit = 1

        def flush_pending() -> bool:
            nonlocal written, completed
            if not pending:
                return True
            batch = pending.copy()
            pending.clear()
            with self._encoder_lock:
                if self.encoder is not encoder:
                    completed = False
                    return False
                embeddings = encoder.encode_images([image for image, _evidence, _observation in batch])
            for (_image, evidence, observation), vector in zip(batch, embeddings, strict=True):
                count = self.index.upsert(
                    [evidence],
                    np.asarray(vector, dtype=np.float32).reshape(1, -1),
                    identity,
                    expected_observation=observation,
                )
                written += count
                self._indexed += count
            if self._stop.wait(self.config.backfill_pause_seconds):
                completed = False
                return False
            return True

        for observation in observations:
            if self._stop.is_set():
                completed = False
                break
            identity_key = (str(observation["id"]), str(observation.get("snapshot_path") or ""))
            if identity_key in indexed:
                continue
            indexed.add(identity_key)
            item = json.loads(observation["payload_json"])
            image_event = {"snapshot_path": observation["snapshot_path"], "objects": [item]}
            try:
                # Load only retained evidence. A missing frame never produces
                # a vector or a successful projection receipt.
                path = event_snapshot_path(self._storage_dir, image_event, self._media_storage)
            except (FileNotFoundError, PermissionError):
                self._skipped_missing += 1
                if historical and missing_media is None:
                    missing_media = SemanticMediaUnavailable(
                        f"semantic observation media is unavailable: {observation['id']}"
                    )
                continue
            frame = cv2.imread(str(path))
            if frame is None:
                self._skipped_missing += 1
                if historical and missing_media is None:
                    missing_media = SemanticMediaUnavailable(
                        f"semantic observation media is unreadable: {observation['id']}"
                    )
                continue
            height, width = frame.shape[:2]
            if observation.get("gallery_image_id") and (width, height) != (
                item.get("detection_frame_width"), item.get("detection_frame_height")
            ):
                skipped_keys.add(identity_key)
                continue
            x1, y1, x2, y2 = semantic_object_bbox(item)
            source_width = positive_dimension(item.get("detection_frame_width"), width)
            source_height = positive_dimension(item.get("detection_frame_height"), height)
            box = (max(0, round(x1 * width / source_width)), max(0, round(y1 * height / source_height)),
                   min(width, round(x2 * width / source_width)), min(height, round(y2 * height / source_height)))
            if box[2] <= box[0] or box[3] <= box[1]:
                skipped_keys.add(identity_key)
                continue
            evidence = SemanticEvidence(
                event_id, str(observation["camera_id"]),
                datetime.fromtimestamp(float(observation["captured_epoch"]), timezone.utc).isoformat(),
                "object_crop", f"scene:{observation['id']}", str(observation["snapshot_path"]),
                str(item["label"]), box, observation_id=str(observation["id"]),
            )
            pending.append((frame[box[1]:box[3], box[0]:box[2]], evidence, observation))
            if len(pending) >= batch_limit and not flush_pending():
                break
        else:
            flush_pending()
        if completed:
            desired -= skipped_keys
            self.index.reconcile_observation_keys(event, identity, desired)
            if skipped_keys:
                self.index.record_skipped_observations(event, identity, skipped_keys)
            # Finish healthy siblings, including a partially filled encoder
            # batch. Missing images stay in desired and never get a skip receipt.
            if missing_media is not None:
                raise missing_media
        return written

    def index_event(self, event: dict[str, Any]) -> int:
        try:
            written = self._index_current_event(event)
        except SemanticMediaUnavailable:
            # A missing historical cover says nothing about the independently
            # retained detector images. Index them, then keep the cover retry.
            self._index_scene_observations(event, historical=True)
            raise
        revision = event.get("_semantic_revision")
        # Both the live queue and historical backfill need a durable retry
        # when a retained scene image is missing. Direct tools remain best effort.
        return written + self._index_scene_observations(
            event,
            historical=isinstance(revision, _SemanticEventRevision) and (revision.pending or revision.historical),
        )

    def _index_current_event(self, event: dict[str, Any]) -> int:
        """Synchronously index one event for tooling and the worker loop.

        New evidence is generation-isolated and idempotent. Encoder use is
        serialized by the service.
        """
        event_id = int(event.get("id") or 0)
        if event_id <= 0:
            return 0
        event = event if "_semantic_revision" in event else self._revision_event(event)
        revision = event["_semantic_revision"]
        with self._event_revision_lock:
            if not revision.valid:
                return 0
            objects = semantic_event_objects(event)
            if not semantic_event_searchable(event):
                self.index.delete_event(event_id, expected_event=event)
                return 0
            if self.encoder is None:
                return 0
            if self.projection_current(event):
                return 0
            plan_key = self._projection_plan_key(objects)
            identity = self.encoder.identity
            full_frame_needed = self.config.index_full_frame and not self.index.event_source_indexed(
                event_id, identity, "full_frame", event=event
            )
            crop_candidates = semantic_object_crop_candidates(
                objects, self.config.max_object_crops_per_event
            )
            desired_crop_keys = {
                semantic_crop_source_key(index, item)
                for index, item, _coordinates in crop_candidates
            }
            existing_crop_keys = self.index.event_source_keys(
                event_id, identity, "object_crop", event=event
            )
            all_crop_keys = self.index.event_source_keys(event_id, identity, "object_crop")
            object_crops_needed = (
                self.config.index_object_crops
                and bool(desired_crop_keys - existing_crop_keys)
            )
            if not full_frame_needed and not object_crops_needed:
                if self.config.index_object_crops and all_crop_keys != desired_crop_keys:
                    self.index.upsert(
                        [], [], identity, expected_event=event,
                        reconcile_sources={"object_crop": desired_crop_keys},
                    )
                return 0
        try:
            path = event_snapshot_path(self._storage_dir, event, self._media_storage)
        except (FileNotFoundError, PermissionError):
            self._skipped_missing += 1
            if revision.historical:
                raise SemanticMediaUnavailable(
                    f"semantic event media is unavailable: {event_id}"
                )
            return 0
        frame = cv2.imread(str(path))
        if frame is None:
            self._skipped_missing += 1
            if revision.historical:
                raise SemanticMediaUnavailable(
                    f"semantic event media is unreadable: {event_id}"
                )
            return 0
        skipped_crops: dict[str, str] = {}
        indexed_crop_keys: set[str] = set(existing_crop_keys & desired_crop_keys)
        evidence: list[SemanticEvidence] = []
        images: list[np.ndarray] = []
        if full_frame_needed:
            evidence.append(SemanticEvidence(event_id, str(event.get("camera_id") or ""), str(event.get("created_at") or ""), "full_frame", "frame", str(event["snapshot_path"]), evidence_revision=int(event.get("evidence_revision") or 0)))
            images.append(frame)
        if object_crops_needed:
            height, width = frame.shape[:2]
            for index, item, coordinates in crop_candidates:
                source_key = semantic_crop_source_key(index, item)
                if source_key in existing_crop_keys:
                    continue
                source_width = positive_dimension(item.get("detection_frame_width"), width)
                source_height = positive_dimension(item.get("detection_frame_height"), height)
                x1, y1, x2, y2 = (
                    int(round(coordinates[0] * width / source_width)),
                    int(round(coordinates[1] * height / source_height)),
                    int(round(coordinates[2] * width / source_width)),
                    int(round(coordinates[3] * height / source_height)),
                )
                x1, y1, x2, y2 = max(0, x1), max(0, y1), min(width, x2), min(height, y2)
                if x2 <= x1 or y2 <= y1:
                    skipped_crops[source_key] = "empty_after_clipping"
                    continue
                indexed_crop_keys.add(source_key)
                label = str(item.get("label") or "").strip().lower()
                evidence.append(SemanticEvidence(event_id, str(event.get("camera_id") or ""), str(event.get("created_at") or ""), "object_crop", source_key, str(event["snapshot_path"]), label, (x1, y1, x2, y2), int(event.get("evidence_revision") or 0)))
                images.append(frame[y1:y2, x1:x2])
        embeddings = []
        if images:
            with self._encoder_lock:
                if self.encoder is None:
                    return 0
                embeddings = self.encoder.encode_images(images)
        with self._event_revision_lock:
            if not revision.valid:
                return 0
            written = self.index.upsert(
                evidence, embeddings, identity, expected_event=event,
                reconcile_sources=(
                    {"object_crop": indexed_crop_keys} if self.config.index_object_crops else {}
                ),
                projection_receipt={"plan_key": plan_key,
                    "indexed_crop_keys": sorted(indexed_crop_keys), "skipped_crops": skipped_crops},
            )
            self._indexed += written
            return written

    def _index_event(self, event: dict[str, Any]) -> int:
        """Backward-compatible internal alias for existing integrations."""
        return self.index_event(event)

    def _object_crop_from_event(
        self,
        event: dict[str, Any],
        object_index: int,
    ) -> np.ndarray:
        objects = semantic_event_objects(event)
        try:
            item = objects[int(object_index)]
        except (IndexError, TypeError, ValueError) as exc:
            raise ValueError("semantic object index is out of range") from exc
        if int(object_index) < 0:
            raise ValueError("semantic object index is out of range")
        coordinates = semantic_object_bbox(item)
        if coordinates is None:
            raise ValueError("selected semantic object has no valid crop")
        try:
            path = event_snapshot_path(
                self._storage_dir,
                event,
                self._media_storage,
            )
        except FileNotFoundError as exc:
            raise ValueError("event snapshot is unavailable") from exc
        frame = cv2.imread(str(path))
        if frame is None:
            raise ValueError("event snapshot is unavailable")
        height, width = frame.shape[:2]
        source_width = positive_dimension(item.get("detection_frame_width"), width)
        source_height = positive_dimension(item.get("detection_frame_height"), height)
        x1, y1, x2, y2 = (
            int(round(coordinates[0] * width / source_width)),
            int(round(coordinates[1] * height / source_height)),
            int(round(coordinates[2] * width / source_width)),
            int(round(coordinates[3] * height / source_height)),
        )
        x1, y1 = max(0, x1), max(0, y1)
        x2, y2 = min(width, x2), min(height, y2)
        if x2 <= x1 or y2 <= y1:
            raise ValueError("selected semantic object crop is empty")
        crop = frame[y1:y2, x1:x2]
        if crop.size == 0:
            raise ValueError("selected semantic object crop is empty")
        return crop

    def search_image(
        self,
        image: np.ndarray,
        **filters: Any,
    ) -> list[SemanticSearchHit]:
        if self.encoder is None:
            raise RuntimeError(self._error or "semantic search is unavailable")
        if not isinstance(image, np.ndarray) or image.size == 0:
            raise ValueError("semantic search image cannot be empty")
        plan = SemanticQueryPlan("visual", {"full": "visual"})
        timing: dict[str, float] = {}
        started = time.perf_counter()
        with self._encoder_lock:
            locked = time.perf_counter()
            if self.encoder is None:
                raise RuntimeError(self._error or "semantic search is unavailable")
            embedding = self.encoder.encode_images([image])
            identity = self.encoder.identity
        encoded = time.perf_counter()
        hits = self.index.search(
            embedding,
            identity,
            query_plan=plan,
            timing=timing,
            **filters,
        )
        self._count_search("image", _search_timing(started, locked, encoded, timing, 1))
        return hits

    def search_event_object(
        self,
        event: dict[str, Any],
        object_index: int,
        **filters: Any,
    ) -> list[SemanticSearchHit]:
        return self.search_image(
            self._object_crop_from_event(event, object_index),
            **filters,
        )

    def current_identity(self) -> SemanticModelIdentity | None:
        encoder = self.encoder
        return None if encoder is None else encoder.identity

    def encode_text_vectors(self, texts: Sequence[str]) -> tuple[SemanticModelIdentity, np.ndarray]:
        """Raw text embeddings (no templates) with the generation that made them."""
        with self._encoder_lock:
            if self.encoder is None:
                raise RuntimeError(self._error or "semantic search is unavailable")
            return self.encoder.identity, np.asarray(self.encoder.encode_text(list(texts)), dtype=np.float32)

    def search_text(
        self, query: str, attributes: Sequence[str] = (), **filters: Any,
    ) -> list[SemanticSearchHit]:
        if self.encoder is None:
            raise RuntimeError(self._error or "semantic search is unavailable")
        requested = tuple(dict.fromkeys(
            str(name).strip() for name in attributes or () if str(name).strip()
        ))
        text = str(query).strip()
        if not text and not requested:
            raise ValueError("semantic search query cannot be empty")
        plan = semantic_query_plan(text or ATTRIBUTE_ONLY_QUERY)
        timing: dict[str, float] = {}
        started = time.perf_counter()
        with self._encoder_lock:
            locked = time.perf_counter()
            if self.encoder is None:
                raise RuntimeError(self._error or "semantic search is unavailable")
            identity = self.encoder.identity
            attribute_query = self._attribute_query(requested, self.encoder)
            embedding = self.encoder.encode_text(list(plan.prompts.values()))
        encoded = time.perf_counter()
        hits = self.index.search(
            embedding,
            identity,
            query_plan=plan,
            timing=timing,
            attributes=attribute_query,
            **filters,
        )
        self._count_search(
            "text", _search_timing(started, locked, encoded, timing, len(plan.prompts)),
        )
        return hits

    def _attribute_calibration_path(self) -> Path:
        configured = str(self.config.attribute_calibration_path or "").strip()
        if configured:
            return Path(configured).expanduser()
        return self.index.database_path.parent / "semantic-attributes.json"

    def _current_attribute_calibration(self) -> tuple[AttributeCalibration | None, str]:
        """Parse the calibration file again only when it changes on disk."""
        path = self._attribute_calibration_path()
        try:
            stat = path.stat()
            # ctime and inode also change on chmod and on atomic replacement.
            key: tuple[Any, ...] | None = (
                str(path), stat.st_mtime_ns, stat.st_ctime_ns, stat.st_ino, stat.st_size,
            )
        except FileNotFoundError:
            key = None
        except OSError:
            # Not cached: an inaccessible path is checked again next time.
            return None, "calibration file is unreadable"
        with self._attribute_lock:
            if key is not None and key == self._attribute_calibration_key:
                return self._attribute_calibration, self._attribute_calibration_error
            if key is None:
                calibration, error = None, "no calibration file"
            else:
                try:
                    calibration, error = load_attribute_calibration(path), ""
                except AttributeCalibrationError as exc:
                    calibration, error = None, str(exc)
            self._attribute_calibration_key = key
            self._attribute_calibration = calibration
            self._attribute_calibration_error = error
            return calibration, error

    def _attribute_thresholds(
        self, identity: SemanticModelIdentity | None,
    ) -> tuple[str, str, AttributeCalibration | None, dict[str, float], list[str]]:
        """Resolve (state, detail, calibration, thresholds, stale) for status and search."""
        if not self.config.person_attributes:
            return "off", "Person attribute filters are turned off.", None, {}, []
        calibration, error = self._current_attribute_calibration()
        if calibration is None:
            state = "missing" if error == "no calibration file" else "invalid"
            return state, error, None, {}, []
        if identity is None:
            return "waiting", "Smart Search is not ready.", calibration, {}, []
        if calibration.generation != identity.generation:
            return (
                "model_mismatch",
                "The attribute calibration is for a different Smart Search model.",
                calibration, {}, [],
            )
        thresholds, stale = calibration.current_thresholds(DEFAULT_PERSON_ATTRIBUTES)
        if not thresholds:
            return "uncalibrated", "No attribute passed calibration.", calibration, {}, stale
        return "ready", "", calibration, thresholds, stale

    def _attribute_query(
        self, requested: Sequence[str], encoder: SemanticEncoder,
    ) -> SemanticAttributeQuery | None:
        """Bank for tagging hits and the validated attribute filter.

        Called with the encoder lock held. Without a usable calibration a
        plain search still runs untagged; a search that asked for attributes
        fails instead of silently ignoring them.
        """
        identity = encoder.identity
        state, detail, calibration, thresholds, _stale = self._attribute_thresholds(identity)
        if state != "ready" or calibration is None:
            if requested:
                raise SemanticAttributeError(detail or "Person attributes are unavailable.")
            return None
        unknown = [name for name in requested if name not in thresholds]
        if unknown:
            raise SemanticAttributeError(
                "Unknown or uncalibrated person attribute: " + ", ".join(unknown)
            )
        key = self._attribute_bank_cache_key(identity, calibration, thresholds)
        bank = self._attribute_bank if self._attribute_bank_key == key else None
        if bank is None:
            now = time.monotonic()
            if self._attribute_bank_failing(key, now):
                return self._attribute_bank_unavailable(requested)
            try:
                bank = build_attribute_bank(
                    encoder.encode_text,
                    identity.generation,
                    temperature=calibration.temperature,
                    thresholds=thresholds,
                )
            except Exception as exc:
                # Attribute prompts are an addition to search: a failure here
                # must not fail plain searches, and is retried with backoff
                # rather than on every search while holding the encoder lock.
                self._attribute_bank_retry_at = now + self.ATTRIBUTE_BANK_RETRY_SECONDS
                self._attribute_bank_failed_key = key
                LOGGER.warning(
                    "person attribute prompts could not be encoded (%s); retrying in %.0f s",
                    type(exc).__name__, self.ATTRIBUTE_BANK_RETRY_SECONDS,
                )
                return self._attribute_bank_unavailable(requested)
            self._attribute_bank = bank
            self._attribute_bank_key = key
            self._attribute_bank_failed_key = None
        return SemanticAttributeQuery(bank, tuple(requested), calibration.min_crop_height)

    @staticmethod
    def _attribute_bank_cache_key(
        identity: SemanticModelIdentity,
        calibration: AttributeCalibration,
        thresholds: Mapping[str, float],
    ) -> tuple[Any, ...]:
        return (identity.generation, calibration.temperature, tuple(sorted(thresholds.items())))

    def _attribute_bank_failing(self, key: tuple[Any, ...], now: float) -> bool:
        """Whether this exact bank failed to build and is still backing off.

        A changed calibration (another key) is tried at once, and a working
        cached bank is never reported as failing because a different key did.
        """
        return key == self._attribute_bank_failed_key and now < self._attribute_bank_retry_at

    def _attribute_bank_unavailable(self, requested: Sequence[str]) -> None:
        if requested:
            raise RuntimeError("Person attributes are temporarily unavailable.")
        return None

    def _attribute_status(self, identity: SemanticModelIdentity | None) -> dict[str, Any]:
        state, detail, calibration, thresholds, stale = self._attribute_thresholds(identity)
        if (
            state == "ready" and identity is not None and calibration is not None
            and self._attribute_bank_failing(
                self._attribute_bank_cache_key(identity, calibration, thresholds), time.monotonic(),
            )
        ):
            state, detail, thresholds = "error", "Person attribute prompts could not be encoded; retrying shortly.", {}
        return {
            "state": state,
            "detail": detail,
            "calibration_path": str(self._attribute_calibration_path()),
            "groups": attribute_catalog(DEFAULT_PERSON_ATTRIBUTES, thresholds),
            "stale": stale,
        }

    def _reported_device(self, target_device: str) -> str:
        if self.config.implementation == "ollama":
            return "ollama"
        return target_device

    def ready_worker_pid(self) -> int | None:
        with self._lifecycle_lock:
            return self.worker_pid if self._state == "ready" else None

    def status(self) -> dict[str, Any]:
        with self._lifecycle_lock:
            state = self._state
            backfill_active = self._backfill_running
        identity = self.encoder.identity if self.encoder else None
        retry_in_seconds = max(0.0, self._next_retry_at - time.monotonic())
        return {
            "enabled": True, "state": state,
            "backfill_active": backfill_active,
            "implementation": self.config.implementation,
            "model": (
                self.config.ollama_model if self.config.implementation == "ollama"
                else "siglip2-base-patch16-224" if self.config.implementation == "siglip2"
                else ""
            ),
            "device": self._active_device,
            "configured_device": self.config.device,
            "fallback_active": self._fallback_active,
            "generation": identity.generation if identity else "", "error": self._error,
            "initialization_attempts": self._initialization_attempts,
            "retry_in_seconds": round(retry_in_seconds, 1),
            "queue_depth": self._queue.qsize(), "indexed_since_start": self._indexed,
            "skipped_missing_since_start": self._skipped_missing,
            "worker_pid": getattr(self.encoder, "worker_pid", None),
            "search_cache": self.index.search_cache_status(identity),
            "attributes": self._attribute_status(identity),
            **self.index.coverage(identity),
        }

    def close(self) -> None:
        with self._lifecycle_lock:
            if self._state == "stopped":
                return
            self._stop.set()
            self._state = "stopping"
            bootstrap_thread = self._bootstrap_thread
            backfill_thread = self._backfill_thread
            worker_thread = self._thread
            encoder = self.encoder
        try:
            self._queue.put_nowait((-1, next(self._queue_sequence), None))
        except queue.Full:
            pass
        abort = getattr(encoder, "abort", None)
        if callable(abort):
            abort()
        for thread in (bootstrap_thread, backfill_thread, worker_thread):
            if thread and thread is not threading.current_thread():
                thread.join(timeout=5.0)
        alive = [
            thread.name
            for thread in (bootstrap_thread, backfill_thread, worker_thread)
            if thread is not None
            and thread is not threading.current_thread()
            and thread.is_alive()
        ]
        if alive:
            raise RuntimeError(
                "semantic search workers did not stop: " + ", ".join(alive)
            )
        with self._encoder_lock:
            if self.encoder:
                self.encoder.close()
            self.encoder = None
        with self._lifecycle_lock:
            self._state = "stopped"
            self._next_retry_at = 0.0
            self._bootstrap_thread = None
            self._backfill_thread = None
            self._thread = None

    def _drain_queue(self) -> None:
        while True:
            try:
                self._queue.get_nowait()
            except queue.Empty:
                return
            else:
                self._queue.task_done()
