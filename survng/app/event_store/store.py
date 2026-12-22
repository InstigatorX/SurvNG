from __future__ import annotations

import json
import logging
import math
import os
import sqlite3
import sys
import threading
import time
from collections import OrderedDict
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from itertools import islice
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator

from ..incident_utils import event_snapshot_path, media_path_aliases, portable_media_path, snapshot_deletion_claimed
from ..main_database import (
    MainDatabaseConnection,
    connect_main_database,
    create_index_logged,
    mark_startup_recovered,
    stamp_startup_recovery,
    startup_recovery_pending,
    scene_write_statements,
)
from ..media_storage import MediaStorageRegistry, path_presence
from ..recording_ownership import recording_locks
from ..retention_metrics import RetentionSample, RetentionTiming
from .recording_links import RecordingLinks
from ..volume_identity import VolumeGate, VolumeIdentityStore, identity_db_path
from ..object_motion import tracking_motion_promotions
from ..scene_identity import observation_identity
from ..schema_bootstrap import schema_bootstrap
from ..schema_migrations import MEDIA_FAILURE_TABLE, migrate_schema
from ..stationary_policy import policy_person_suppression
from ..perf_samples import SlowSiteTable, TimedLock
from .best_cover import EventStoreBestCoverMixin
from .calibration import EventStoreCalibrationMixin
from .jobs import EventStoreJobsMixin
from .evidence import EventStoreEvidenceMixin, EventSnapshotChangedError, TrackingEventEdit
from .motion_history import MotionHistory
from .motion_intelligence import EventStoreMotionIntelligenceMixin, _motion_qualification
from .gallery import EventStoreGalleryMixin
from .scenes import SCENE_INGEST_PROFILE_FIELDS, EventStoreSceneMixin
from .scene_acquisition import EventStoreSceneAcquisitionMixin
from .scene_admission import EventStoreSceneAdmissionMixin
from .scene_review import EventStoreSceneReviewMixin
from .object_classes import EventStoreObjectClassMixin
from .priority_rules import EventStorePriorityRuleMixin
from .scene_tracking import EventStoreSceneTrackingMixin
from .scene_repair import REPAIR_MAX_SIGHTINGS, EventStoreSceneRepairMixin
from .scene_context import EventStoreSceneContextMixin
from .incident_reviews import EventStoreIncidentReviewMixin

LOGGER = logging.getLogger(__name__)


# Probe the same B-tree leaves that the checkpoint will read or split.
# Even a new random ID needs a uniqueness lookup in each of these indexes.
# For earlier samples, also touch the actual rows that replay and media
# verification need. A count(*) on the ID index alone misses those pages.
# The counts are discarded. CROSS JOIN keeps the bounded key set outermost.
# For high fan-out sample links, use equal range bounds for a keyed seek.
# With skewed ANALYZE statistics, equality can scan or build a temporary
# index over every child before reaching the limit, even for missing IDs.
TRACKING_PAGES_SQL = """
with samples as materialized (select value as id from json_each(:samples)),
     observations as materialized (select value as id from json_each(:observations)),
     decisions as materialized (select value as id from json_each(:decisions))
select
    (select count(x.status) from samples s cross join acquired_samples x on x.id=s.id),
    (select count((select 1 from acquired_sample_observations x
                   where x.sample_id between s.id and s.id limit 1)) from samples s),
    (select count(*) from samples s cross join acquired_sample_episodes x on x.sample_id=s.id),
    (select count(*) from samples s cross join acquired_sample_events x on x.sample_id=s.id),
    (select count((select 1 from scene_activity_measurements x indexed by scene_measurement_sample
                   where x.sample_id between s.id and s.id limit 1)) from samples s),
    (select count(*) from samples s cross join scene_candidate_seeds x on x.sample_id=s.id),
    (select count(x.camera_id) from observations o cross join acquired_observations x on x.id=o.id),
    (select count(*) from observations o cross join acquired_sample_observations x on x.observation_id=o.id),
    (select count(x.object_id) from observations o cross join scene_observations x on x.id=o.id),
    (select count(*) from observations o cross join scene_observations x on x.source_observation_id=o.id),
    (select count(x.displayable) from observations o cross join scene_observation_zones x on x.observation_id=o.id),
    (select count(x.id) from observations o cross join scene_observation_decisions x on x.observation_id=o.id),
    (select count(*) from decisions d cross join scene_observation_decisions x on x.id=d.id),
    (select count(*) from decisions d cross join scene_retrospective_decisions x on x.decision_id=d.id)
"""

# An established decision can link many earlier samples again at every
# checkpoint. Probe both keys used by _link_scene_acquisitions, including
# missing links. Limit only the warm-up, never the writer's validation.
TRACKING_ADMISSION_PAGES_SQL = """
select count(s.id), count(e.sample_id)
from (
    select sample_id from scene_decision_samples
    where decision_id=(select decision_id from scene_event_establishment where event_id=:event_id)
    order by sample_id limit 2048
) k
left join acquired_samples s on s.id=k.sample_id
left join acquired_sample_events e on e.sample_id=k.sample_id and e.event_id=:event_id
"""

# The retained event can also generate sample IDs during acquisition. Warm
# their actual child rows, including observations omitted from the event JSON.
# Cap the child lookups independently of the number of requested samples.
TRACKING_CHILD_PAGES_SQL = """
with samples as materialized (select value as id from json_each(:samples)),
     linked as materialized (
         select a.observation_id as id from samples s
         cross join acquired_sample_observations a on a.sample_id between s.id and s.id limit 100
     )
select
    (select count(x.status) from samples s cross join acquired_samples x on x.id=s.id),
    (select count(o.payload_json) from linked l cross join acquired_observations o on o.id=l.id),
    (select count(payload_json) from (
        select m.payload_json from samples s
        cross join scene_activity_measurements m indexed by scene_measurement_sample
        on m.sample_id between s.id and s.id limit 100
    )),
    (select count(*) from json_each(:measurements) k cross join scene_activity_measurements x on x.id=k.value)
"""

# Limit the in-memory part of a retention report across concurrent callers.
# The original SQL remains available for large or nonstandard archives.
_SNAPSHOT_PLAN_SLOT = threading.Lock()
_SNAPSHOT_PLAN_BYTES = 160 * 1024 * 1024
_SNAPSHOT_PLAN_KEYS = 300_000
# Leave room for the event side of the merge and migration keys.
_SNAPSHOT_ASSET_THRESHOLD = _SNAPSHOT_PLAN_KEYS // 2
_SNAPSHOT_EVENT_THRESHOLD = _SNAPSHOT_PLAN_KEYS // 3


@dataclass(slots=True)
class _SnapshotCounts:
    files: int = 0
    size: int = 0
    unindexed: int = 0
    expired: int = 0
    expired_size: int = 0


_SNAPSHOT_PAGE_ROWS = 1024
_SNAPSHOT_PAGE_BYTES = 1024 * 1024


def _snapshot_rollup(
    connect: Callable[[], MainDatabaseConnection], cutoff: str, timing: RetentionSample,
) -> list[dict[str, Any]] | None:
    """Capture compact projections on one WAL snapshot, then merge off the reader.

    The event index already orders each path's winner first. An unfinished
    run of duplicates at a page boundary can be skipped. Assets have a
    unique path and are read sequentially by rowid. No partial merge is
    returned when either projection exceeds the in-memory budget.
    """
    # Retained pages and winners share one budget. Allow additional
    # headroom for decoding a page with wide Unicode strings.
    budget = _SNAPSHOT_PLAN_BYTES - 10 * _SNAPSHOT_PAGE_BYTES
    checked: set[str] = set()
    event_pages: list[bytes] = []
    asset_pages: list[bytes] = []

    def capture(pages: list[bytes], *, events: bool) -> bool:
        nonlocal budget
        # Limit each input before concatenation, even on SQLite versions
        # that allocate the full aggregate before checking the output size.
        # A JSON string escapes literal line feeds. They can separate rows
        # safely while we check for truncation before decoding any page.
        row_limit = _SNAPSHOT_PAGE_BYTES // _SNAPSHOT_PAGE_ROWS - 1
        edge = None
        while True:
            if events:
                sql = f"""
                    select cast(max(snapshot_path) as blob), count(*),
                           cast(group_concat(substr(cast(json_array(snapshot_path,created_at,id,camera_id,snapshot_size_bytes)
                               as blob),1,{row_limit}),char(10)) as blob)
                    from (select snapshot_path,created_at,id,camera_id,snapshot_size_bytes
                          from events where snapshot_path != '' {"and snapshot_path > ?" if edge is not None else ""}
                          order by snapshot_path,created_at desc,id desc limit ?)
                """
            else:
                sql = f"""
                    select max(rid), count(*),
                           cast(group_concat(substr(cast(json_array(snapshot_path,created_at,camera_id,snapshot_size_bytes)
                               as blob),1,{row_limit}),char(10)) as blob)
                    from (select rowid as rid,snapshot_path,created_at,camera_id,snapshot_size_bytes
                          from scene_snapshot_assets {"where rowid > ?" if edge is not None else ""}
                          order by rowid limit ?)
                """
            args = (_SNAPSHOT_PAGE_ROWS,) if edge is None else (edge, _SNAPSHOT_PAGE_ROWS)
            cursor = conn.execute(sql, args)
            cursor.row_factory = None
            last, count, data = cursor.fetchone()
            if not count:
                return True
            rows = data.split(b"\n")
            if len(rows) != count or any(len(row) >= row_limit for row in rows):
                return False
            data = b"[" + b",".join(rows) + b"]"
            budget -= sys.getsizeof(data) + 16
            if budget < 0:
                return False
            pages.append(data)
            if count < _SNAPSHOT_PAGE_ROWS:
                return True
            if events and last is not None:
                last = last.decode("utf-8")
            if last is None or (edge is not None and last <= edge):
                return False
            edge = last

    with timing.stage("reader_ms"), connect() as conn:
        if not conn.in_transaction:
            conn.execute("begin")
        # BLOBs use the database text encoding. Our page delimiters and
        # strict decoder are for UTF-8 only.
        if conn.execute("pragma encoding").fetchone()[0] != "UTF-8":
            return None
        category = sqlite3.SQLITE_LIMIT_LENGTH
        limit = conn.getlimit(category)
        conn.setlimit(category, min(limit, _SNAPSHOT_PAGE_BYTES))
        try:
            cursor = conn.execute("select typeof(snapshot_path), cast(snapshot_path as blob) from snapshot_size_migration")
            cursor.row_factory = None
            for kind, key in cursor:
                if key is None:
                    continue
                if kind != "text" or len(key) >= _SNAPSHOT_PAGE_BYTES // _SNAPSHOT_PAGE_ROWS:
                    return None
                path = key.decode("utf-8")
                budget -= sys.getsizeof(path) + 96
                if budget < 0 or len(checked) >= _SNAPSHOT_PLAN_KEYS:
                    return None
                checked.add(path)
            # Large histories can fit the packed pages but exhaust the same
            # budget when expanding event winners. Start directly with the
            # complete SQL plan instead of pinning two successive snapshots.
            # A large asset-only archive can still merge cheaply. Both
            # probes stop at the threshold and use covering indexes.
            if (conn.execute("select 1 from scene_snapshot_assets limit 1 offset ?",
                             (_SNAPSHOT_ASSET_THRESHOLD - 1,)).fetchone()
                    and conn.execute("select 1 from (select distinct snapshot_path from events "
                                     "where snapshot_path != '') limit 1 offset ?",
                                     (_SNAPSHOT_EVENT_THRESHOLD - 1,)).fetchone()):
                return None
            with timing.stage("events_ms"):
                if not capture(event_pages, events=True):
                    return None
            with timing.stage("assets_ms"):
                if not capture(asset_pages, events=False):
                    return None
        except UnicodeDecodeError:
            return None
        except sqlite3.DataError as error:
            if getattr(error, "sqlite_errorcode", None) != sqlite3.SQLITE_TOOBIG:
                raise
            return None
        except sqlite3.OperationalError as error:
            if str(error) != "JSON cannot hold BLOB values":
                raise
            return None
        finally:
            conn.setlimit(category, limit)

    with timing.stage("merge_ms"):
        return _merge_snapshot_pages(event_pages, asset_pages, checked, budget, cutoff)


def _merge_snapshot_pages(
    event_pages: list[bytes], asset_pages: list[bytes], checked: set[str], budget: int, cutoff: str,
) -> list[dict[str, Any]] | None:
    def unpack(pages: list[bytes]) -> Iterator[list[Any]]:
        nonlocal budget
        pages.reverse()
        while pages:
            page = pages.pop()
            budget += sys.getsizeof(page) + 16
            yield from json.loads(page.decode("utf-8"))

    events: dict[str, tuple[str, int, str, int]] = {}
    for path, created, event_id, camera, size in unpack(event_pages):
        if not isinstance(path, str):
            return None
        if (not isinstance(created, str) or not isinstance(camera, str)
                or not isinstance(size, int) or size < 0):
            return None
        previous = events.get(path)
        if previous is not None:
            if previous[:2] >= (created, event_id):
                continue
            budget += 240 + sys.getsizeof(path) + sys.getsizeof(previous[0]) + sys.getsizeof(previous[2])
        # Tuple, two integers and space for the dictionary slot in addition
        # to the actual (possibly non-ASCII) strings.
        budget -= 240 + sys.getsizeof(path) + sys.getsizeof(created) + sys.getsizeof(camera)
        if budget < 0 or len(events) + len(checked) >= _SNAPSHOT_PLAN_KEYS:
            return None
        events[path] = created, event_id, camera, size

    groups: dict[str, _SnapshotCounts] = {}

    def add(key: str, timestamp: str, owner: str, length: int) -> bool:
        nonlocal budget
        row = groups.get(owner)
        if row is None:
            # Include sorting and the output mapping for each camera.
            budget -= 1024 + sys.getsizeof(owner)
            if budget < 0 or len(groups) >= 4096:
                return False
            row = groups[owner] = _SnapshotCounts()
        if length < 0 or row.size + length > 2**63 - 1:
            return False  # Keep SQLite's integer sum semantics.
        row.files += 1
        row.size += length
        if length == 0 and key not in checked:
            row.unindexed += 1
        if timestamp < cutoff:
            row.expired += 1
            row.expired_size += length
        return True

    for path, created, camera, size in unpack(asset_pages):
        # The legacy text primary key still permits multiple NULLs. Let
        # SQLite group those and handle nonstandard imported values.
        if (not isinstance(path, str) or not isinstance(created, str)
                or not isinstance(camera, str) or not isinstance(size, int)):
            return None
        event = events.pop(path, None)
        if event is not None and (event[0], event[1]) >= (created, 0):
            created, _, camera, size = event
        if not add(path, created, camera, size):
            return None
    for path, (created, _, camera, size) in events.items():
        if not add(path, created, camera, size):
            return None
    return [
        dict(camera_id=camera, file_count=row.files, bytes=row.size,
             unindexed_files=row.unindexed, expired_files=row.expired, expired_bytes=row.expired_size)
        for camera, row in sorted(groups.items())
    ]


# Normal references can be probed by exact absolute or storage-relative path.
# Keep a sparse index of legacy spellings that require lexical normalization.
# Only an incident's own segment outlives its age limit. Tracking stores a
# sighting for every object in view, so protecting those segments too kept
# nearly all footage forever. They expire like any other recording.
_RECORDING_TABLES = ("events",)
_RECORDING_PATH_PAGE = 1024


def _recording_paths_sql(*, after: bool) -> str:
    # Uses the partial covering index, including at page boundaries.
    suffix = " AND recording_path > :edge" if after else ""
    return " UNION ".join(
        f"SELECT recording_path FROM {table} WHERE recording_path != ''{suffix}"
        for table in _RECORDING_TABLES
    ) + " ORDER BY recording_path"


_RECORDING_PROBE_PAGE = 500
_RECORDING_MATCH = " OR ".join(
    f"EXISTS (SELECT 1 FROM {table} WHERE recording_path != '' AND recording_path = probe.path)"
    for table in _RECORDING_TABLES
)
_RECORDING_ALIAS = """recording_path != '' AND (
    instr(recording_path, '//') OR substr(recording_path, -1) = '/'
    OR instr('/' || recording_path || '/', '/./')
    OR instr('/' || recording_path || '/', '/../')
    OR typeof(recording_path) != 'text'
)"""


# A dense expiry page can match every clip. Return one bounded array of
# positions instead of crossing into Python and decoding each path again.
# Only fixed ordinal literals enter the SQL. All paths stay bound values.
_RECORDING_PAGE_MATCHES = (
    "WITH probe(i,path) AS (VALUES "
    + ",".join(f"({i},?)" for i in range(_RECORDING_PROBE_PAGE))
    + f") SELECT json_group_array(i) FROM probe WHERE {_RECORDING_MATCH}"
)


# What a run that never got a tracking slot can report about an event.
_CAPACITY_SKIP_FIELDS = (
    "state", "capacity_wait_seconds", "capacity_wait_limit_seconds", "coverage_incomplete",
    "coverage_interruption", "scene_analysis_job",
)


# What the next run needs to continue the saved tracks.
_RESUMED_FIELDS = ("tracks", "scene_track_resume", "analyzed_from", "coverage_gaps")


def _keep_saved_tracks(objects: list[Any], tracking: dict[str, Any]) -> dict[str, Any]:
    """A capacity skip or a failed run must not replace earlier results."""
    state = tracking.get("state")
    if state not in {"skipped_capacity", "failed"}:
        return tracking
    saved = next((
        item["object_tracking"] for item in objects
        if isinstance(item, dict) and item.get("status") == "object_tracking"
        and isinstance(item.get("object_tracking"), dict)
    ), {})
    if not saved.get("tracks") and not saved.get("scene_track_resume"):
        return tracking
    if state == "failed":
        # Tracks the failed run still reports are newer than the saved ones.
        return {**tracking, **{
            key: saved[key] for key in _RESUMED_FIELDS if key in saved and not tracking.get(key)
        }}
    return {
        # The previous batch of sightings already has its own rows, and how the
        # earlier run ended does not describe this one.
        **{key: value for key, value in saved.items()
           if key not in {"scene_observations", "scene_samples", "completion_reason", "error"}},
        **{key: tracking[key] for key in _CAPACITY_SKIP_FIELDS if key in tracking},
    }


def _matching_recordings(conn: sqlite3.Connection, page: list[str]) -> Iterator[str]:
    if len(page) == _RECORDING_PROBE_PAGE:
        positions = conn.execute(_RECORDING_PAGE_MATCHES, page).fetchone()[0]
        for i in json.loads(positions):
            yield page[i]
    else:
        # Keep the small, frequently empty playback and deletion checks cheap.
        values = ",".join(["(?)"] * len(page))
        for (key,) in conn.execute(
            f"WITH probe(path) AS (VALUES {values}) SELECT path FROM probe WHERE {_RECORDING_MATCH}", page,
        ):
            yield key


# Is a snapshot still referenced by any durable row? The events index on
# snapshot_path is partial (snapshot_path != ''), so the events probe repeats
# that condition; otherwise SQLite cannot prove the partial index applies to a
# bound parameter and scans the whole events table.
SNAPSHOT_REFERENCE_SQL = """
    select exists(select 1 from events where snapshot_path = ? and snapshot_path != '')
        or exists(select 1 from scene_observations where snapshot_path = ?)
        or exists(select 1 from scene_evidence_images where snapshot_path = ?)
        or exists(select 1 from acquired_observations where snapshot_path = ?)
        or exists(select 1 from acquired_samples where snapshot_path = ?)
        or exists(select 1 from motion_audits where snapshot_path = ?)
        or exists(select 1 from event_cover_requirements where state='pending'
            and deadline_epoch > unixepoch() and json_extract(payload_json, '$.snapshot_path') = ?)
"""

# Telemetry summaries read a few fields of each event's objects_json (about
# 30 KB). SQLite parses each document once in C and caches the parse, so
# lookups at constant paths such as '$[3].label' are cheap; json_each() or
# per-item json_extract() would parse every document again. Only text that is
# canonical RFC 8259 JSON with a top-level array of at most
# _TELEMETRY_JSON_SLOTS items is read this way; every other row (malformed
# text, BLOBs, empty strings, NaN/Infinity, longer arrays) returns its raw text
# and is parsed in Python with the original rules. Known differences, which
# json.dumps() never produces: SQLite reads the first of duplicated object
# keys where Python keeps the last, and accepts integers longer than Python's
# 4300-digit limit (a label like that falls back to the original parse).
_TELEMETRY_JSON_SLOTS = 32
_TELEMETRY_SLOTTED_SQL = (
    "case when typeof(objects_json) = 'text' and json_valid(objects_json) "
    "and json_type(objects_json) = 'array' "
    f"then json_array_length(objects_json) <= {_TELEMETRY_JSON_SLOTS} else 0 end"
)


def _json_truthy_sql(path: str) -> str:
    """SQL for Python truthiness of the objects_json value at ``path``."""
    value = f"json_extract(objects_json, '{path}')"
    return (
        f"(case json_type(objects_json, '{path}')"
        " when 'true' then 1"
        f" when 'integer' then {value} != 0"
        f" when 'real' then {value} != 0"
        f" when 'text' then {value} != ''"
        f" when 'array' then json_array_length(objects_json, '{path}') > 0"
        f" when 'object' then json({value}) != '{{}}'"
        " else 0 end)"
    )


def _countable_label_slot_sql(index: int) -> str:
    """The JSON label of item ``index`` when the activity summary counts it."""
    item = f"$[{index}]"
    return (
        f"case when json_type(objects_json, '{item}') = 'object'"
        f" and {_json_truthy_sql(item + '.label')}"
        f" and coalesce(json_type(objects_json, '{item}.incident_eligible'), '') != 'false'"
        f" and not {_json_truthy_sql(item + '.status')}"
        f" then objects_json -> '{item}.label' end"
    )


def _tracking_slot_sql(index: int) -> str:
    """Item ``index``'s object_tracking JSON when it is a tracking status."""
    item = f"$[{index}]"
    return (
        f"case when json_type(objects_json, '{item}.status') = 'text'"
        f" and json_extract(objects_json, '{item}.status') = 'object_tracking'"
        f" and json_type(objects_json, '{item}.object_tracking') = 'object'"
        f" then objects_json -> '{item}.object_tracking' end"
    )


# One JSON array per event: each counted item's label, null for the others.
_COUNTABLE_LABELS_SQL = "json_array({})".format(
    ", ".join(_countable_label_slot_sql(index) for index in range(_TELEMETRY_JSON_SLOTS))
)
# coalesce() stops at the first matching item, as the Python rule does.
_FIRST_TRACKING_SQL = "coalesce({})".format(
    ", ".join(_tracking_slot_sql(index) for index in range(_TELEMETRY_JSON_SLOTS))
)


def _countable_object_labels(objects: Any) -> list[str]:
    """Labels of objects the activity summary counts (the original rule)."""
    if not isinstance(objects, list):
        return []
    return [
        str(item.get("label") or "unknown")
        for item in objects
        if isinstance(item, dict)
        and item.get("label")
        and item.get("incident_eligible") is not False
        and not item.get("status")
    ]


def _first_object_tracking(objects: Any) -> Any:
    if not isinstance(objects, list):
        return None
    return next((
        item.get("object_tracking")
        for item in objects
        if isinstance(item, dict)
        and item.get("status") == "object_tracking"
        and isinstance(item.get("object_tracking"), dict)
    ), None)


def _utc_now(now: datetime | None) -> datetime:
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    return current.astimezone(timezone.utc)


@dataclass(frozen=True, slots=True)
class TrackingCapacitySample:
    """One event's tracking attempt, as tracking_capacity_activity counts it."""

    created_at: str
    camera_id: str
    epoch: float
    wait_seconds: float
    skipped: bool


def tracking_capacity_series(
    samples: Iterable[TrackingCapacitySample],
    *,
    hours: int,
    bucket_minutes: int,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Bucket samples already limited to the window's events into a series."""
    current = _utc_now(now)
    bounded_hours = max(1, min(int(hours), 24 * 31))
    bucket_seconds = max(60, min(int(bucket_minutes), 60) * 60)
    start = current - timedelta(hours=bounded_hours)
    buckets: dict[int, list[float]] = {}
    for sample in samples:
        bucket_epoch = int(sample.epoch // bucket_seconds) * bucket_seconds
        # attempts, waited, skipped, wait total, wait max
        bucket = buckets.setdefault(bucket_epoch, [0, 0, 0, 0.0, 0.0])
        bucket[0] += 1
        bucket[1] += int(sample.wait_seconds >= 0.01)
        bucket[2] += int(sample.skipped)
        bucket[3] += sample.wait_seconds
        bucket[4] = max(bucket[4], sample.wait_seconds)
    first_bucket = int(start.timestamp() // bucket_seconds) * bucket_seconds
    last_bucket = int(current.timestamp() // bucket_seconds) * bucket_seconds
    result: list[dict[str, Any]] = []
    for bucket_epoch in range(first_bucket, last_bucket + 1, bucket_seconds):
        attempts, waited, skipped, wait_total, wait_max = buckets.get(
            bucket_epoch, [0, 0, 0, 0.0, 0.0]
        )
        result.append({
            "sampled_at": datetime.fromtimestamp(bucket_epoch, timezone.utc).isoformat(),
            "attempts": int(attempts),
            "waited": int(waited),
            "skipped": int(skipped),
            "wait_seconds_average": round(float(wait_total) / max(1, int(waited)), 3),
            "wait_seconds_max": round(float(wait_max), 3),
        })
    return result


class EventStore(
    EventStoreGalleryMixin,
    EventStoreSceneReviewMixin,
    EventStoreSceneAdmissionMixin,
    EventStoreSceneAcquisitionMixin,
    EventStoreSceneMixin,
    EventStoreSceneTrackingMixin,
    EventStoreSceneRepairMixin,
    EventStoreEvidenceMixin,
    EventStoreBestCoverMixin,
    EventStoreJobsMixin,
    EventStoreCalibrationMixin,
    EventStoreMotionIntelligenceMixin,
    EventStoreSceneContextMixin,
    EventStoreIncidentReviewMixin,
    EventStoreObjectClassMixin,
    EventStorePriorityRuleMixin,
):
    SNAPSHOT_SIZE_WRITE_BATCH = 50
    SNAPSHOT_REFERENCE_WRITE_BATCH = 50
    SNAPSHOT_SIZE_BACKFILL_CURSOR_KEY = "snapshot_size_backfill_cursor"
    SNAPSHOT_SIZE_BACKFILL_WORK_KEY = "snapshot_size_backfill_sweep_work"
    SNAPSHOT_SIZE_IDLE_SCAN_SECONDS = 3600.0
    COMPACT_COLUMNS = (
        "id, camera_id, kind, snapshot_path, recording_path, objects_json, created_at, evidence_revision"
    )
    # Compact rows still carry objects_json, and callers read whole days across
    # every camera, so an uncapped window can materialize enough of the table to
    # exhaust the recorder it shares a process with.
    MAX_COMPACT_WINDOW_ROWS = 50_000
    def __init__(
        self,
        storage_dir: Path,
        database_dir: Path | None = None,
        media_storage: MediaStorageRegistry | None = None,
        database_write_lock: threading.RLock | None = None,
        zone_alert_rules: Callable[[str], dict[str, bool]] | None = None,
    ) -> None:
        self.storage_dir = storage_dir
        # Capture both roots before any writer runs. All claim and adoption
        # probes compare lexical paths only, even for symlinked storage.
        self._snapshot_configured_root = Path(os.path.abspath(storage_dir))
        self._snapshot_storage_root = storage_dir.resolve(strict=False)
        self._snapshot_linked_roots = media_storage.linked_roots_for("snapshots") if media_storage else ()
        self.media_storage = media_storage
        self.snapshot_rollup_timing = RetentionTiming()
        self._zone_alert_rules = zone_alert_rules
        self.db_path = (database_dir or storage_dir) / "survng.sqlite3"
        self.jobs_db_path = self.db_path.parent / "detection-jobs.sqlite3"
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        if media_storage is not None:
            media_storage.volume_gate(self.db_path.parent)
        self._recordings = RecordingLinks(
            storage_dir, media_storage, recording_locks(storage_dir, self.db_path.parent, media_storage)
        )
        # Set to the recorder's lookup, which knows what cleanup has deleted.
        self.deleted_recordings: Callable[[set[str]], set[str]] | None = None
        self._deleted_recordings_check_after = 0.0
        # Long holds are attributed to the acquiring call site (diagnostic):
        # every camera's event writes queue behind this lock.
        self._lock = TimedLock(
            threading.Lock(),
            slow_holds=SlowSiteTable("event store lock hold", 1000.0),
        )
        self._database_write_lock = database_write_lock or threading.RLock()
        # SQLite permits a single writer.  Camera event/refinement workers share
        # the jobs ledger, so serialize their short local transactions instead
        # of making them contend through SQLite's busy timeout.
        self._jobs_lock = TimedLock(
            threading.RLock(),
            slow_holds=SlowSiteTable("detection jobs lock hold", 1000.0),
        )
        self._jobs_maintenance_lock = threading.Lock()
        self._next_detection_job_prune_monotonic = 0.0
        self._snapshot_size_scan_idle_until = 0.0
        self._motion_history = MotionHistory(self._database_write_lock)
        self._scene_notification_cache = OrderedDict()
        self._scene_notification_cache_lock = threading.Lock()
        self._scene_notification_cache_bytes = 0
        # Subject joins made and refused since start, counted inside scene writes.
        self._scene_association_counts: dict[str, int] = {}
        self._scene_refused_pairs: set[tuple[str, str, str]] = set()
        # Queued alert rebuilds passed over until a monotonic time, after their incident failed.
        self._scene_alert_drain_passed: dict[int, float] = {}
        self._scene_alert_drain_next_log = 0.0
        # Whether scene_regrouping_pins has rows (None: not checked yet), and
        # the repair's gauges, refreshed by its worker.
        self._scene_regrouping_pins_present: bool | None = None
        self._scene_repair_gauges: dict[str, int] = {}
        # The repair worker's settings (scene_repair_enabled, scene_repair_max_sightings);
        # None until the worker first sets the switch.
        self._scene_repair_enabled: bool | None = None
        self._scene_repair_max_sightings = REPAIR_MAX_SIGHTINGS
        # Whether object_classifier_ignored exists, once found (created after the scene tables).
        self._scene_classifier_marks_table = False
        with schema_bootstrap(self.db_path):
            self._initialize_event_database()
        with schema_bootstrap(self.jobs_db_path):
            self._init_jobs_db()

    def _initialize_event_database(self) -> None:
        self._init_db()
        self._init_scene_context_db()
        self._init_evidence_db()
        self._init_scene_acquisition_db()
        self._init_gallery_db()
        self._init_incident_priority_rules()
        self._init_scene_db()
        self._init_incident_review_db()
        self._init_object_class_db()
        with self._connect() as conn:
            self._init_scene_tracking_schema(conn)
        self._init_best_cover_db()
        with self._connect() as conn:
            conn.execute(MEDIA_FAILURE_TABLE)
            migrate_schema(conn, "main")
            for table in _RECORDING_TABLES:
                index = f"{table}_recording_aliases"
                create_index_logged(
                    conn, index,
                    f"CREATE INDEX IF NOT EXISTS {index} ON {table}(recording_path) "
                    f"WHERE {_RECORDING_ALIAS}",
                )
            # Only the protection probe read these.
            for table in ("scene_observations", "acquired_observations"):
                conn.execute(f"DROP INDEX IF EXISTS {table}_recording_aliases")
        self._recover_snapshot_deletion_claims()

    def lock_wait_status(self) -> dict[str, dict[str, int | float | None]]:
        """Contended waits on the in-process serialization locks."""
        return {"events": self._lock.snapshot(), "jobs": self._jobs_lock.snapshot()}

    def lock_histograms(self) -> dict[str, dict[str, object]]:
        """Wait/hold histograms and slow-hold call sites for both store locks."""
        return {"events": self._lock.histograms(), "jobs": self._jobs_lock.histograms()}

    def _connect(self) -> MainDatabaseConnection:
        conn = connect_main_database(
            self.db_path, timeout=10.0, write_lock=self._database_write_lock, enable_foreign_keys=True,
        )
        conn.row_factory = sqlite3.Row
        return conn

    def _portable_recording(self, path: str) -> str:
        try:
            return portable_media_path(self.storage_dir, path)
        except (OSError, RuntimeError, ValueError):
            # Let reservation classify an unresolvable link. The incident
            # itself must survive a broken mount or symlink loop.
            return self._recordings.portable(path)

    @contextmanager
    def _recording_write(
        self, path: str, objects: Any, *, prefetch: Callable[[MainDatabaseConnection], None] | None = None,
        defer_close: bool = False,
    ) -> Iterator[MainDatabaseConnection]:
        # Reserve before the probe, and keep ownership through SQLite commit
        # or rollback. Never take the event mutex while waiting for storage.
        with self._recordings.reserve(self._snapshot_gate(), path, objects) as verdicts:
            with ExitStack() as scope:
                if prefetch is None and not defer_close:
                    scope.enter_context(self._lock)
                    conn = scope.enter_context(self._connect())
                else:
                    conn = scope.enter_context(self._connect().bulk_writer(self._lock, prefetch))
                conn.recording_verdicts = verdicts
                yield conn

    def protected_recording_paths(self) -> set[str]:
        """Return the continuous segments that incidents link as their own."""
        # A long reader pins the WAL. The next tracking writer then inherits
        # the entire checkpoint. Transfer compact pages with one SQLite call
        # per page and normalize paths only after releasing the snapshot.
        pages: list[bytes] = []
        rows = None
        with self._connect() as conn:
            conn.execute("BEGIN")
            edge = None
            while True:
                query = _recording_paths_sql(after=edge is not None)
                try:
                    count, last, packed = conn.execute(
                        "SELECT count(*), max(recording_path), group_concat(CASE "
                        "WHEN typeof(recording_path)='text' AND length(cast(recording_path AS blob))<=1024 "
                        "AND instr(recording_path,char(0))=0 THEN recording_path END, char(0)) "
                        f"FROM ({query} LIMIT :size)",
                        {"edge": edge, "size": _RECORDING_PATH_PAGE},
                    ).fetchone()
                except sqlite3.DataError as error:
                    if getattr(error, "sqlite_errorcode", None) != sqlite3.SQLITE_TOOBIG:
                        raise
                    packed = None
                else:
                    if not count:
                        break
                if packed is None or packed.count("\x00") != count - 1:
                    # A legacy, wide or binary key cannot be packed. Read all
                    # original spellings again on this same snapshot.
                    pages.clear()
                    rows = conn.execute(_recording_paths_sql(after=False)).fetchall()
                    break
                # A single wide character need not widen the entire retained page.
                pages.append(packed.encode("utf-8"))
                if count < _RECORDING_PATH_PAGE:
                    break
                edge = last
        paths = ((str(row[0] or "") for row in rows) if rows is not None
                 else (path for page in pages for path in page.decode("utf-8").split("\x00")))
        return self._recording_keys(paths, *self._recording_roots())

    def _recording_roots(self) -> tuple[str, str]:
        root = os.path.normpath(os.path.abspath(os.path.expanduser(str(self.storage_dir))))
        return root, os.path.realpath(root)

    def protected_recording_subset(self, candidates: set[str]) -> set[str] | None:
        """Check one WAL snapshot, returning None to require a full protection read."""
        if not candidates:
            return set()
        root, real = self._recording_roots()
        if os.sep != "/" or self.storage_dir == Path(".") or root == "/" or real == "/":
            # Home expansion under the working directory is not invertible.
            return None
        # Sort before opening the read snapshot. Adjacent probes then reuse
        # index pages even for a large expiry set spanning many cameras.
        ordered = sorted(candidates)
        prefix = root + "/"
        real_prefix = real + "/"
        # A probe returns the input spelling. For canonical absolute paths
        # without a root alias we can reconstruct the key directly instead
        # of joining and normalizing every hit inside the WAL snapshot.
        canonical = root == real and all(
            path.startswith("/") and os.path.normpath(path) == path for path in ordered
        )
        legacy: set[str] = set()
        with self._connect() as conn:
            conn.execute("BEGIN")
            for table in _RECORDING_TABLES:
                # A legacy store with many aliases is cheaper to normalize
                # once per selection than to rescan on each candidate page.
                aliases = conn.execute(
                    f"SELECT recording_path FROM {table} "
                    f"INDEXED BY {table}_recording_aliases WHERE {_RECORDING_ALIAS} LIMIT 129"
                ).fetchall()
                if len(aliases) > 128:
                    return None
                legacy.update(str(row[0]) for row in aliases)
            protected = self._recording_keys(legacy, root, real)

            def probe(keys: list[str]) -> None:
                # One reference is enough. DISTINCT over matching index
                # ranges visited every observation of a heavily used clip.
                for offset in range(0, len(keys), _RECORDING_PROBE_PAGE):
                    page = keys[offset:offset + _RECORDING_PROBE_PAGE]
                    rows = _matching_recordings(conn, page)
                    if canonical:
                        protected.update(key if key.startswith("/") else prefix + key for key in rows)
                    else:
                        protected.update(self._recording_keys(rows, root, real))

            for offset in range(0, len(ordered), _RECORDING_PROBE_PAGE):
                page = ordered[offset:offset + _RECORDING_PROBE_PAGE]
                relative = [path[len(prefix):] for path in page if path.startswith(prefix)]
                if root == real:
                    # Try the portable spelling first. A hit already protects
                    # the absolute key, so probe only the remaining paths.
                    probe(relative)
                    probe([path for path in page if path not in protected])
                else:
                    # A configured root can itself be a symlink. Retain all
                    # spellings, including overlapping root prefixes.
                    keys = set(page)
                    keys.update(relative)
                    for path in page:
                        if path.startswith(real_prefix):
                            suffix = path[len(real_prefix):]
                            keys.update((suffix, os.path.join(root, suffix)))
                    probe(sorted(keys))
        return protected & candidates

    def _recording_keys(
        self, paths: Iterable[str], configured_root: str, resolved_root: str,
    ) -> set[str]:
        protected: set[str] = set()
        # The recording index stores paths under the resolved media root.
        # Incidents store a storage-relative reference, and lexical abspath()
        # turns that back into the configured path without following a
        # symlinked storage_dir. Retention then treats the real segment as
        # unprotected and deletes it. One realpath() of the storage root
        # covers every row; resolving each recording would stat the media
        # tree, including on NFS. Extra keys can only prevent deletion.
        configured_prefix = configured_root + os.sep
        root_is_cwd = self.storage_dir == Path(".")
        for raw_path in paths:
            if not raw_path:
                continue
            if root_is_cwd:
                # With no directory prefix, "./~/clip" is home-relative.
                raw_path = os.path.expanduser(str(Path(raw_path)))
            lexical = os.path.normpath(os.path.join(configured_root, raw_path))
            protected.add(lexical)
            if resolved_root != configured_root and (
                lexical == configured_root or lexical.startswith(configured_prefix)
            ):
                suffix = lexical[len(configured_root):].lstrip(os.sep)
                protected.add(os.path.normpath(os.path.join(resolved_root, suffix)))
        return protected

    def mark_deleted_recordings(self, incidents: Iterable[dict[str, Any] | None]) -> None:
        """Correct ``recording_available`` for footage that no longer exists.

        A sighting keeps its link after cleanup deletes the recording. Call this
        with no connection open: it also reads the recording index. It never
        raises: a caller may already have committed what it is about to report.
        """
        if self.deleted_recordings is None or time.monotonic() < self._deleted_recordings_check_after:
            return
        sightings: dict[str, list[dict[str, Any]]] = {}
        try:
            for incident in incidents:
                # A published incident repeats its objects.
                for name in ("scene_objects", "covered_live_subjects", "objects"):
                    for subject in (incident or {}).get(name) or ():
                        for sighting in subject.get("observations") or ():
                            if sighting.get("recording_available"):
                                sightings.setdefault(sighting["id"], []).append(sighting)
            gone = self._sightings_without_footage(list(sightings)) if sightings else ()
        except Exception:
            # Incidents and alerts do not wait for a store that just failed.
            self._deleted_recordings_check_after = time.monotonic() + 60.0
            LOGGER.exception("Could not check which recordings were deleted; showing saved links for a minute")
            return
        for observation_id in gone:
            for sighting in sightings[observation_id]:
                sighting["recording_available"] = False

    def _sightings_without_footage(self, observation_ids: list[str]) -> list[str]:
        with self._connect() as conn:
            links = conn.execute(
                "select id,recording_path from scene_observations where id in (select value from json_each(?))",
                (json.dumps(observation_ids),),
            ).fetchall()
        # The index has new paths after storage moved. An old link outside the
        # current recording folders says nothing about the file.
        links = [row for row in links if self._recordings.within_storage(str(row[1]))]
        root, real = os.path.normpath(self._recordings.storage), str(self._recordings.real)
        keys = {path: self._recording_keys([path], root, real) for path in {str(row[1]) for row in links}}
        deleted = self.deleted_recordings(set().union(*keys.values()))
        return [str(row[0]) for row in links if keys[str(row[1])] <= deleted]

    @staticmethod
    def _metadata_value(conn: sqlite3.Connection, key: str) -> str:
        row = conn.execute(
            "select value from survng_metadata where key = ?",
            (key,),
        ).fetchone()
        return str(row[0]) if row is not None else ""

    @staticmethod
    def _set_metadata_value(conn: sqlite3.Connection, key: str, value: str) -> None:
        conn.execute(
            """
            insert into survng_metadata (key, value) values (?, ?)
            on conflict(key) do update set value = excluded.value
            """,
            (key, value),
        )

    @staticmethod
    def _qualification_from_objects(objects_json: str) -> dict[str, Any] | None:
        try:
            objects = json.loads(objects_json or "[]")
        except (json.JSONDecodeError, TypeError):
            return None
        return _motion_qualification(objects)

    def _backfill_motion_audits(
        self,
        conn: sqlite3.Connection,
        *,
        after_event_id: int = 0,
    ) -> None:
        rows = conn.execute(
            """
            select id, camera_id, snapshot_path, created_at, objects_json
            from events
            where id > ?
              and objects_json like '%motion_qualification%'
              and id not in (select event_id from motion_audits where event_id is not null)
            order by id asc
            """,
            (max(0, int(after_event_id)),),
        ).fetchall()
        inserts: list[tuple[Any, ...]] = []
        for row in rows:
            qualification = self._qualification_from_objects(str(row["objects_json"] or ""))
            if not qualification:
                continue
            visual_backup = qualification.get("trigger_source") == "visual_backup"
            if not qualification.get("would_suppress") and not visual_backup:
                continue
            try:
                objects = json.loads(str(row["objects_json"] or "[]"))
            except (json.JSONDecodeError, TypeError):
                objects = []
            object_detected = any(
                isinstance(item, dict)
                and item.get("label")
                and item.get("incident_eligible") is not False
                for item in objects
            ) if isinstance(objects, list) else False
            raw_features = qualification.get("features")
            features = dict(raw_features) if isinstance(raw_features, dict) else {}
            reason = str(qualification.get("reason") or "rejected")
            category = "qualification"
            if visual_backup:
                features["visual_backup_original_reason"] = reason
                reason = "visual_backup_trigger"
                category = "visual_backup"
            inserts.append((
                int(row["id"]),
                str(row["camera_id"]),
                str(row["snapshot_path"] or ""),
                str(row["created_at"]),
                str(qualification.get("mode") or "audit"),
                str(qualification.get("sensitivity") or "balanced"),
                float(qualification.get("score") or 0.0),
                float(qualification.get("threshold") or 0.0),
                reason,
                int(object_detected),
                max(1, int(qualification.get("trigger_count") or 1)),
                json.dumps(features, separators=(",", ":")),
                category,
            ))
        if inserts:
            conn.executemany(
                """
                insert or ignore into motion_audits (
                    event_id, camera_id, snapshot_path, created_at, mode,
                    sensitivity, score, threshold, reason, object_detected,
                    trigger_count, features_json, category
                ) values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                inserts,
            )


    def add_event(
        self,
        camera_id: str,
        kind: str,
        topic: str = "",
        message: str = "",
        snapshot_path: str = "",
        recording_path: str = "",
        objects_json: str = "[]",
        created_at: str | None = None,
        detection_intent_id: str | None = None,
        route_origin_camera_id: str | None = None,
        route_origin_event_id: int | None = None,
    ) -> dict[str, Any]:
        if created_at is None:
            created_at = datetime.now(timezone.utc).isoformat()
        snapshot_path = portable_media_path(self.storage_dir, snapshot_path)
        snapshot_size_bytes = self._snapshot_file_size(snapshot_path)
        recording_path = self._portable_recording(recording_path)
        route_origin_camera = str(route_origin_camera_id or "").strip()
        route_origin_event = int(route_origin_event_id or 0)
        route_admission = bool(route_origin_camera and route_origin_event > 0)
        discarded_snapshot_path = ""
        duplicate_route_admission: dict[str, Any] | None = None
        created = False
        canonical_detection_intent_id = str(detection_intent_id or "")
        with self._recording_write(recording_path, objects_json, defer_close=True) as conn, ExitStack() as writing:
            offered_recording = recording_path
            reason = self._recordings.reason(conn, offered_recording)
            if reason:
                recording_path = ""
            conn.profile_lookup("episode_lookup", phases=SCENE_INGEST_PROFILE_FIELDS)
            if snapshot_path:
                conn.execute("begin immediate")
                conn.prepare_without_authorizer()
                if self._snapshot_deletion_claimed(conn, snapshot_path):
                    snapshot_path = ""
                    snapshot_size_bytes = 0
            # A route admission is the authoritative identity for a routed
            # occurrence.  Resolve it before checking the intent ID: a
            # coalesced camera-primary batch can carry the route job's stable
            # ID while selecting a later camera timestamp for its event.
            if route_admission:
                admitted = conn.execute(
                    "select admission.event_id, event.detection_intent_id "
                    "from route_incident_admissions as admission "
                    "join events as event on event.id = admission.event_id "
                    "where admission.origin_camera_id = ? "
                    "and admission.origin_event_id = ? "
                    "and admission.target_camera_id = ?",
                    (route_origin_camera, route_origin_event, camera_id),
                ).fetchone()
                if admitted is not None:
                    event_id = int(admitted["event_id"])
                    canonical_detection_intent_id = str(
                        admitted["detection_intent_id"] or ""
                    )
                    duplicate_route_admission = {
                        "id": int(admitted["event_id"]),
                        "camera_id": camera_id,
                        "kind": kind,
                        "topic": topic,
                        "message": message,
                        "snapshot_path": snapshot_path,
                        "snapshot_size_bytes": snapshot_size_bytes,
                        "recording_path": recording_path,
                        "objects_json": objects_json,
                        "created_at": created_at,
                        "detection_intent_id": detection_intent_id,
                        "canonical_detection_intent_id": (
                            canonical_detection_intent_id
                        ),
                        "created": False,
                        "route_admission_created": False,
                    }
            if duplicate_route_admission is None:
                # A duplicate route without a snapshot can stay read-only.
                # Otherwise own the writer before preparing the event insert.
                if not conn.in_transaction:
                    conn.execute("begin immediate")
                    conn.prepare_without_authorizer()
                writing.enter_context(scene_write_statements())
                cursor = conn.execute(
                    """
                    insert or ignore into events (
                        camera_id, kind, topic, message, snapshot_path, snapshot_size_bytes,
                        recording_path, objects_json, created_at, detection_intent_id
                    )
                    values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        camera_id,
                        kind,
                        topic,
                        message,
                        snapshot_path,
                        snapshot_size_bytes,
                        recording_path,
                        objects_json,
                        created_at,
                        detection_intent_id,
                    ),
                )
                created = bool(cursor.rowcount)
                if created:
                    event_id = cursor.lastrowid
                elif detection_intent_id:
                    row = conn.execute(
                        "select * from events where detection_intent_id = ?",
                        (detection_intent_id,),
                    ).fetchone()
                    if row is None:
                        raise RuntimeError("detection intent event insert was not recoverable")
                    if (
                        str(row["camera_id"]) != camera_id
                        or str(row["kind"]) != kind
                        or str(row["topic"]) != topic
                        or str(row["message"]) != message
                        or str(row["created_at"]) != created_at
                    ):
                        raise RuntimeError(
                            "detection intent identity collision with different occurrence"
                        )
                    event_id = int(row["id"])
                    if (recording_path and not route_admission and not row["recording_path"]
                            and self._recordings.retry(conn, "event_id", event_id, offered=recording_path)):
                        self._finish_evidence_commit(conn, event_id, row, reason="recording_attached")
                else:
                    raise RuntimeError("event insert failed")
                route_admission_created = False
                if route_admission:
                    admission = conn.execute(
                        "insert or ignore into route_incident_admissions "
                        "(origin_camera_id, origin_event_id, target_camera_id, "
                        "event_id, admitted_at) values (?, ?, ?, ?, ?)",
                        (
                            route_origin_camera,
                            route_origin_event,
                            camera_id,
                            event_id,
                            datetime.now(timezone.utc).isoformat(),
                        ),
                    )
                    route_admission_created = bool(admission.rowcount)
                    if not route_admission_created:
                        admitted = conn.execute(
                            "select event_id from route_incident_admissions "
                            "where origin_camera_id = ? and origin_event_id = ? "
                            "and target_camera_id = ?",
                            (route_origin_camera, route_origin_event, camera_id),
                        ).fetchone()
                        if admitted is None:
                            raise RuntimeError(
                                "route target admission conflict was not recoverable"
                            )
                        admitted_event_id = int(admitted["event_id"])
                        if created and admitted_event_id != int(event_id):
                            conn.execute("delete from events where id = ?", (event_id,))
                            discarded_snapshot_path = snapshot_path
                        event_id = admitted_event_id
                        created = False
                        canonical = conn.execute(
                            "select detection_intent_id from events where id = ?",
                            (event_id,),
                        ).fetchone()
                        canonical_detection_intent_id = str(
                            canonical["detection_intent_id"] or ""
                        ) if canonical is not None else ""
            if created and duplicate_route_admission is None:
                if reason:
                    self._recordings.record_issue(conn, "event_id", int(event_id), offered_recording, reason)
                self._admit_event_evidence(conn, int(event_id))
            revision_row = conn.execute(
                "select evidence_revision, recording_path from events where id=?", (event_id,),
            ).fetchone()
            evidence_revision = int(revision_row["evidence_revision"]) if revision_row else 0
            recording_path = str(revision_row["recording_path"] or "") if revision_row else ""
            if duplicate_route_admission is not None:
                duplicate_route_admission["recording_path"] = recording_path
                duplicate_route_admission["evidence_revision"] = evidence_revision
        if duplicate_route_admission is not None:
            self._delete_snapshot_if_unreferenced(snapshot_path)
            return duplicate_route_admission
        if discarded_snapshot_path:
            self._delete_snapshot_if_unreferenced(discarded_snapshot_path)
        return {
            "id": event_id,
            "camera_id": camera_id,
            "kind": kind,
            "topic": topic,
            "message": message,
            "snapshot_path": snapshot_path,
            "snapshot_size_bytes": snapshot_size_bytes,
            "recording_path": recording_path,
            "objects_json": objects_json,
            "created_at": created_at,
            "detection_intent_id": detection_intent_id,
            "canonical_detection_intent_id": canonical_detection_intent_id,
            "created": created,
            "route_admission_created": route_admission_created,
            "evidence_revision": evidence_revision,
        }

    def route_target_admitted(
        self,
        origin_camera_id: str,
        origin_event_id: int,
        target_camera_id: str,
    ) -> bool:
        """Whether an origin occurrence already produced this target incident."""
        with self._connect() as conn:
            row = conn.execute(
                "select 1 from route_incident_admissions "
                "where origin_camera_id = ? and origin_event_id = ? "
                "and target_camera_id = ?",
                (
                    str(origin_camera_id),
                    int(origin_event_id),
                    str(target_camera_id),
                ),
            ).fetchone()
        return row is not None

    def telemetry_activity(
        self,
        *,
        hours: int = 24,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Aggregate bounded event/object history into UTC hourly buckets."""
        bounded_hours = max(1, min(int(hours), 168))
        current = now or datetime.now(timezone.utc)
        if current.tzinfo is None:
            current = current.replace(tzinfo=timezone.utc)
        current = current.astimezone(timezone.utc)
        current_hour = current.replace(minute=0, second=0, microsecond=0)
        first_hour = current_hour - timedelta(hours=bounded_hours - 1)
        one_hour_ago = current - timedelta(hours=1)
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                select id, camera_id, created_at,
                       case when slotted then {_COUNTABLE_LABELS_SQL} end as labels,
                       case when slotted then null else objects_json end as raw_objects
                from (
                    select id, camera_id, created_at, objects_json,
                           {_TELEMETRY_SLOTTED_SQL} as slotted
                    from events
                    where created_at >= ?
                )
                order by created_at, id
                """,
                (first_hour.isoformat(),),
            ).fetchall()

        def empty_counts() -> dict[str, Any]:
            return {"events": 0, "object_incidents": 0, "objects": 0, "labels": {}}

        def add_counts(target: dict[str, Any], detected: list[str]) -> None:
            target["events"] += 1
            if detected:
                target["object_incidents"] += 1
            target["objects"] += len(detected)
            labels = target["labels"]
            for label in detected:
                labels[label] = int(labels.get(label, 0)) + 1

        hourly = [
            {"started_at": (first_hour + timedelta(hours=index)).isoformat(), **empty_counts()}
            for index in range(bounded_hours)
        ]

        def empty_hourly() -> list[dict[str, Any]]:
            return [
                {"started_at": item["started_at"], **empty_counts()}
                for item in hourly
            ]

        overall_24h = empty_counts()
        overall_1h = empty_counts()
        cameras: dict[str, dict[str, Any]] = {}
        for row in rows:
            try:
                created_at = datetime.fromisoformat(str(row["created_at"]).replace("Z", "+00:00"))
                if created_at.tzinfo is None:
                    created_at = created_at.replace(tzinfo=timezone.utc)
                created_at = created_at.astimezone(timezone.utc)
            except (TypeError, ValueError):
                continue
            bucket_index = int((created_at.replace(minute=0, second=0, microsecond=0) - first_hour).total_seconds() // 3600)
            if bucket_index < 0 or bucket_index >= bounded_hours:
                continue
            detected: list[str] | None = None
            raw_objects = row["raw_objects"]
            if row["labels"] is not None:
                try:
                    detected = [
                        str(label or "unknown")
                        for label in json.loads(row["labels"])
                        if label is not None
                    ]
                except ValueError:
                    # A label Python cannot load (an integer past its digit
                    # limit): count this event exactly as the original parse.
                    with self._connect() as conn:
                        raw_row = conn.execute(
                            "select objects_json from events where id = ?", (row["id"],)
                        ).fetchone()
                    raw_objects = raw_row["objects_json"] if raw_row is not None else None
            if detected is None:
                try:
                    objects = json.loads(str(raw_objects or "[]"))
                except (TypeError, ValueError):
                    objects = []
                detected = _countable_object_labels(objects)
            camera_id = str(row["camera_id"])
            camera = cameras.setdefault(
                camera_id,
                {"last_24h": empty_counts(), "last_hour": empty_counts(), "hourly": empty_hourly()},
            )
            add_counts(hourly[bucket_index], detected)
            add_counts(camera["hourly"][bucket_index], detected)
            add_counts(overall_24h, detected)
            add_counts(camera["last_24h"], detected)
            if created_at >= one_hour_ago:
                add_counts(overall_1h, detected)
                add_counts(camera["last_hour"], detected)

        return {
            "hours": bounded_hours,
            "started_at": first_hour.isoformat(),
            "last_hour": overall_1h,
            "last_24h": overall_24h,
            "hourly": hourly,
            "by_camera": cameras,
        }




    def tracking_capacity_activity(
        self,
        *,
        hours: int,
        bucket_minutes: int,
        camera_id: str = "",
        now: datetime | None = None,
    ) -> list[dict[str, Any]]:
        current = _utc_now(now)
        start = current - timedelta(hours=max(1, min(int(hours), 24 * 31)))
        samples = self.tracking_capacity_samples(
            since=start.isoformat(), camera_id=camera_id
        )
        return tracking_capacity_series(
            samples, hours=hours, bucket_minutes=bucket_minutes, now=current
        )

    def tracking_capacity_samples(
        self, *, since: str, camera_id: str = ""
    ) -> list[TrackingCapacitySample]:
        """Tracking attempts of events whose created_at text is ``>= since``."""
        # Few events carry tracking; matching the key's text in SQLite skips
        # building and parsing a week of other events' JSON (about 30 KB each).
        # Every row the loop below keeps contains it.
        # SQLite returns only the first tracking status, not the document.
        camera_filter = " and camera_id = ?" if camera_id else ""
        query = f"""
            select camera_id, created_at, slotted,
                   case when slotted then {_FIRST_TRACKING_SQL} end as tracking_json,
                   case when slotted then null else objects_json end as raw_objects
            from (
                select id, camera_id, created_at, objects_json,
                       {_TELEMETRY_SLOTTED_SQL} as slotted
                from events
                where created_at >= ?
                and instr(objects_json, '"object_tracking"') > 0{camera_filter}
            )
            order by created_at, id
        """
        parameters: list[Any] = [since]
        if camera_id:
            parameters.append(camera_id)
        with self._connect() as conn:
            rows = conn.execute(query, parameters).fetchall()
        samples: list[TrackingCapacitySample] = []
        for row in rows:
            try:
                created = datetime.fromisoformat(str(row["created_at"]).replace("Z", "+00:00"))
                if row["slotted"]:
                    tracking_json = row["tracking_json"]
                    tracking = json.loads(tracking_json) if tracking_json else None
                else:
                    tracking = _first_object_tracking(
                        json.loads(str(row["raw_objects"] or "[]"))
                    )
            except (TypeError, ValueError, json.JSONDecodeError):
                continue
            if created.tzinfo is None:
                created = created.replace(tzinfo=timezone.utc)
            created = created.astimezone(timezone.utc)
            if not tracking:
                continue
            samples.append(TrackingCapacitySample(
                created_at=str(row["created_at"]),
                camera_id=str(row["camera_id"]),
                epoch=created.timestamp(),
                wait_seconds=max(
                    0.0, float(tracking.get("capacity_wait_seconds") or 0.0)
                ),
                skipped=tracking.get("state") == "skipped_capacity",
            ))
        return samples

    def recent(self, limit: int = 100) -> list[dict[str, Any]]:
        bounded_limit = max(1, min(int(limit), 10000))
        with self._connect() as conn:
            rows = conn.execute(
                "select * from events order by id desc limit ?",
                (bounded_limit,),
            ).fetchall()
        return self._event_views(rows)

    def recent_object_events(self, limit: int = 400) -> list[dict[str, Any]]:
        """Newest object events, bounded for the property view's short highlight window."""
        bounded_limit = max(1, min(int(limit), 1000))
        with self._connect() as conn:
            rows = conn.execute(
                """
                select id, camera_id, objects_json, created_at
                from events
                where kind = 'object'
                order by id desc
                limit ?
                """,
                (bounded_limit,),
            ).fetchall()
        return [dict(row) for row in rows]

    def recent_compact(
        self,
        limit: int = 500,
        before_created_at: str | None = None,
        before_id: int | None = None,
        camera_id: str = "",
    ) -> list[dict[str, Any]]:
        bounded_limit = max(1, min(int(limit), 10000))
        with self._connect() as conn:
            camera_clause = " and camera_id = ?" if camera_id else ""
            if before_created_at is None or before_id is None:
                rows = conn.execute(
                    f"select {self.COMPACT_COLUMNS} from events where 1 = 1{camera_clause} order by created_at desc, id desc limit ?",
                    ((camera_id,) if camera_id else ()) + (bounded_limit,),
                ).fetchall()
            else:
                rows = conn.execute(
                    f"""
                    select {self.COMPACT_COLUMNS} from events
                    where (created_at < ? or (created_at = ? and id < ?)){camera_clause}
                    order by created_at desc, id desc
                    limit ?
                    """,
                    (before_created_at, before_created_at, int(before_id))
                    + ((camera_id,) if camera_id else ())
                    + (bounded_limit,),
                ).fetchall()
        return self._event_views(rows)

    def recent_compact_since(
        self,
        limit: int,
        after_created_at: str,
        after_id: int,
        before_created_at: str | None = None,
        before_id: int | None = None,
    ) -> list[dict[str, Any]]:
        """Return compact events strictly newer than a saved semantic head."""
        bounded_limit = max(1, min(int(limit), 10000))
        # Keep the lower bound usable by the timestamp index even when
        # there is nothing newer. The id breaks ties at both page edges.
        clauses = ["(created_at, id) > (?, ?)"]
        parameters: list[Any] = [after_created_at, int(after_id)]
        if before_created_at is not None and before_id is not None:
            clauses.append("(created_at, id) < (?, ?)")
            parameters.extend([before_created_at, int(before_id)])
        parameters.append(bounded_limit)
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                select {self.COMPACT_COLUMNS} from events
                where {' and '.join(clauses)}
                order by created_at desc, id desc
                limit ?
                """,
                parameters,
            ).fetchall()
        return self._event_views(rows)

    def between_compact(
        self,
        start_at: str,
        end_at: str,
        camera_id: str = "",
    ) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                select {self.COMPACT_COLUMNS} from events
                where created_at >= ? and created_at < ?
                    {"and camera_id = ?" if camera_id else ""}
                order by created_at desc, id desc
                limit ?
                """,
                (start_at, end_at)
                + ((camera_id,) if camera_id else ())
                + (self.MAX_COMPACT_WINDOW_ROWS,),
            ).fetchall()
        if len(rows) >= self.MAX_COMPACT_WINDOW_ROWS:
            LOGGER.warning(
                "event window %s..%s%s reached the %d row cap; the oldest events "
                "in the window were omitted",
                start_at,
                end_at,
                f" for {camera_id}" if camera_id else "",
                self.MAX_COMPACT_WINDOW_ROWS,
            )
        return self._event_views(rows)

    def page_between(
        self,
        start_at: str,
        end_at: str,
        *,
        limit: int = 500,
        before_created_at: str | None = None,
        before_id: int | None = None,
        camera_ids: tuple[str, ...] = (),
        require_snapshot: bool = False,
    ) -> list[dict[str, Any]]:
        """Return a stable newest-first event page inside a half-open time range."""
        bounded_limit = max(1, min(int(limit), 5000))
        normalized_cameras = tuple(dict.fromkeys(
            str(camera_id).strip()
            for camera_id in camera_ids
            if str(camera_id).strip()
        ))
        clauses = ["created_at >= ?", "created_at < ?"]
        parameters: list[Any] = [start_at, end_at]
        if before_created_at is not None and before_id is not None:
            clauses.append("(created_at < ? or (created_at = ? and id < ?))")
            parameters.extend([
                before_created_at,
                before_created_at,
                int(before_id),
            ])
        if normalized_cameras:
            placeholders = ",".join("?" for _ in normalized_cameras)
            clauses.append(f"camera_id in ({placeholders})")
            parameters.extend(normalized_cameras)
        if require_snapshot:
            clauses.append("snapshot_path != ''")
        parameters.append(bounded_limit)
        query = f"""
            select * from events
            where {' and '.join(clauses)}
            order by created_at desc, id desc
            limit ?
        """
        with self._connect() as conn:
            rows = conn.execute(query, parameters).fetchall()
        return self._event_views(rows)

    def get_many(self, event_ids: list[int]) -> list[dict[str, Any]]:
        unique_ids = sorted({int(event_id) for event_id in event_ids if int(event_id) > 0})
        if not unique_ids:
            return []
        events: list[dict[str, Any]] = []
        with self._connect() as conn:
            for offset in range(0, len(unique_ids), 500):
                chunk = unique_ids[offset:offset + 500]
                placeholders = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"select * from events where id in ({placeholders})",
                    chunk,
                ).fetchall()
                events.extend(dict(row) for row in rows)
        return self._event_views(events)

    def between(self, start_at: str, end_at: str, limit: int = 50000) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                select * from events
                where created_at >= ? and created_at < ?
                order by created_at desc, id desc
                limit ?
                """,
                (start_at, end_at, max(1, min(int(limit), 200000))),
            ).fetchall()
        return self._event_views(rows)

    def get(self, event_id: int) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "select * from events where id = ?",
                (event_id,),
            ).fetchone()
        return self._event_views([row])[0] if row is not None else None

    def update_objects(self, event_id: int, objects_json: str, *, expected_revision: int | None = None) -> dict[str, Any] | None:
        with self._recording_write("", objects_json) as conn:
            conn.execute("begin immediate")
            before = conn.execute("select * from events where id=?", (event_id,)).fetchone()
            if before is None:
                return None
            self._check_evidence_revision(before, expected_revision)
            conn.execute("update events set objects_json=? where id=?", (objects_json, event_id))
            row = self._finish_evidence_commit(conn, event_id, before, reason="objects_updated")
        return dict(row) if row is not None else None

    def finish_pending_look(
        self,
        event_id: int,
        *,
        expected_revision: int | None = None,
    ) -> dict[str, Any] | None:
        """Refinement ended without video. Keep the image and settle admission.

        The provisional snapshot and detections stay. Pending coverage and
        face_evidence_pending are only the signal that refinement is still
        running, so a finished failure removes them and admission runs again.
        """
        with self._lock, self._connect() as conn:
            conn.execute("begin immediate")
            before = conn.execute("select * from events where id=?", (event_id,)).fetchone()
            if before is None:
                return None
            self._check_evidence_revision(before, expected_revision)
            try:
                objects = json.loads(before["objects_json"] or "[]")
            except (TypeError, ValueError):
                return dict(before)
            if not isinstance(objects, list):
                return dict(before)
            changed = False
            settled: list[Any] = []
            for item in objects:
                if not isinstance(item, dict):
                    settled.append(item)
                    continue
                if item.get("status") == "face_evidence_pending":
                    changed = True
                    continue
                coverage = item.get("coverage") if item.get("status") == "scene_observations" else None
                if isinstance(coverage, dict) and coverage.get("state") == "pending":
                    item = {**item, "coverage": {**coverage, "state": "unavailable"}}
                    changed = True
                settled.append(item)
            if not changed:
                pending = conn.execute(
                    "select 1 from scene_event_establishment x "
                    "join scene_activity_decisions d on d.id=x.decision_id "
                    "where x.event_id=? and d.verdict='pending'",
                    (event_id,),
                ).fetchone()
                if pending is None:
                    return dict(before)
            conn.execute(
                "update events set objects_json=? where id=?",
                (json.dumps(settled, separators=(",", ":")), event_id),
            )
            row = self._finish_evidence_commit(conn, event_id, before, reason="objects_updated")
        return dict(row) if row is not None else None

    def finish_failed_speech_looks(self, camera_id: str, *, limit: int = 100) -> int:
        """Recover failed refinements without losing admission across databases.

        Failure/expiry is durable in the jobs ledger. Commit the event first,
        then acknowledge the job; replay between those commits is idempotent.
        """
        finished = 0
        for job in self.failed_speech_looks(camera_id, limit=limit):
            self.finish_pending_look(int(job["event_id"]))
            with self._connect() as conn:
                pending = conn.execute(
                    "select 1 from scene_event_establishment x "
                    "join scene_activity_decisions d on d.id=x.decision_id "
                    "where x.event_id=? and d.verdict='pending'",
                    (job["event_id"],),
                ).fetchone()
            if pending is not None:
                # A separately queued confirmation still owns admission. Keep
                # the obligation so its completion can trigger another replay.
                continue
            self.finish_speech_look_job(str(job["id"]))
            finished += 1
        return finished

    def replace_detected_objects(
        self,
        event_id: int,
        detected_objects_json: str,
        *,
        expected_snapshot_path: str,
        expected_revision: int | None = None,
    ) -> dict[str, Any] | None:
        """Replace detections only while their source snapshot is still current."""
        try:
            detected_objects = json.loads(detected_objects_json or "[]")
        except (TypeError, ValueError):
            detected_objects = []
        if not isinstance(detected_objects, list):
            detected_objects = []
        detected_objects = [item for item in detected_objects if isinstance(item, dict)]
        with self._lock, self._connect() as conn:
            conn.execute("begin immediate")
            row = conn.execute(
                "select * from events where id = ?",
                (event_id,),
            ).fetchone()
            if row is None:
                return None
            self._check_evidence_revision(row, expected_revision)
            try:
                existing = json.loads(str(row["objects_json"] or "[]"))
            except (TypeError, ValueError):
                existing = []
            preserved = [
                item
                for item in existing
                if isinstance(item, dict)
                and item.get("status") in {"motion_qualification", "object_tracking"}
            ] if isinstance(existing, list) else []
            objects_json = json.dumps([*detected_objects, *preserved], separators=(",", ":"))
            updated_count = conn.execute(
                "update events set objects_json = ? where id = ? and snapshot_path = ?",
                (objects_json, event_id, expected_snapshot_path),
            )
            if updated_count.rowcount == 0:
                raise EventSnapshotChangedError("event snapshot changed during detection")
            updated = self._finish_evidence_commit(conn, event_id, row, reason="manual_detection")
        return dict(updated) if updated is not None else None

    def refine_event_evidence(
        self,
        event_id: int,
        *,
        snapshot_path: str,
        recording_path: str,
        objects_json: str,
        expected_revision: int | None = None,
    ) -> dict[str, Any] | None:
        """Atomically replace delayed evidence without losing tracking state."""
        try:
            replacement = json.loads(objects_json or "[]")
        except (TypeError, ValueError):
            replacement = []
        if not isinstance(replacement, list):
            replacement = []
        replacement = [item for item in replacement if isinstance(item, dict)]
        portable_snapshot = portable_media_path(self.storage_dir, snapshot_path)
        snapshot_size_bytes = self._snapshot_file_size(portable_snapshot)
        portable_recording = self._portable_recording(recording_path)
        replaced_snapshot = ""
        kept_cover = False
        with self._recording_write(portable_recording, replacement, defer_close=True) as conn, ExitStack() as writing:
            conn.profile_lookup("episode_lookup", phases=SCENE_INGEST_PROFILE_FIELDS)
            conn.execute("begin immediate")
            conn.prepare_without_authorizer()
            if portable_snapshot:
                if self._snapshot_deletion_claimed(conn, portable_snapshot):
                    return None
            row = conn.execute(
                "select * from events where id = ?",
                (event_id,),
            ).fetchone()
            if row is None:
                return None
            self._check_evidence_revision(row, expected_revision)
            replaced_snapshot = str(row["snapshot_path"] or "")
            try:
                existing = json.loads(str(row["objects_json"] or "[]"))
            except (TypeError, ValueError):
                existing = []
            if portable_snapshot and portable_snapshot != replaced_snapshot:
                previous_area = self._cover_frame_area(existing if isinstance(existing, list) else [])
                replacement_area = self._cover_frame_area(replacement)
                if previous_area and replacement_area and replacement_area < previous_area:
                    # Do not install smaller pixels over an already improved cover.
                    return None
                # A frame with nothing drawn on it does not replace a picture
                # of the subject. Its evidence is still recorded; whatever it
                # holds was not seen on the picture that stays.
                kept_cover = bool(
                    replaced_snapshot
                    and self._cover_shows_detection(existing)
                    and not self._cover_shows_detection(replacement)
                    and not self._snapshot_deletion_claimed(conn, replaced_snapshot)
                )
                if kept_cover:
                    for item in replacement:
                        if item.get("label") and item.get("snapshot_visible") is not False:
                            item["snapshot_visible"] = False
                            item.pop("mask_polygon", None)
            preserved = [
                item
                for item in existing
                if isinstance(item, dict) and (
                    item.get("status") == "object_tracking"
                    # The kept picture keeps the detections drawn on it.
                    or (kept_cover and item.get("label") and item.get("snapshot_visible") is not False)
                )
            ] if isinstance(existing, list) else []
            merged_json = json.dumps([*replacement, *preserved], separators=(",", ":"))
            writing.enter_context(scene_write_statements())
            reason = self._recordings.reason(conn, portable_recording)
            self._recordings.record_issue(conn, "event_id", event_id, portable_recording, reason)
            if reason:
                portable_recording = ""
            conn.execute(
                """
                update events
                set snapshot_path = ?, snapshot_size_bytes = ?, recording_path = ?, objects_json = ?
                where id = ?
                """,
                (
                    (portable_snapshot if not kept_cover else "") or str(row["snapshot_path"] or ""),
                    snapshot_size_bytes if portable_snapshot and not kept_cover else int(row["snapshot_size_bytes"] or 0),
                    portable_recording or str(row["recording_path"] or ""),
                    merged_json,
                    event_id,
                ),
            )
            updated = self._finish_evidence_commit(
                conn, event_id, row, reason="evidence_refined", zone_alert_objects=replacement,
                cover_satisfied=bool(portable_snapshot and not kept_cover and any(item.get("label") and item.get("frame_source") == "recorded_main" and item.get("snapshot_visible") is not False and item.get("incident_eligible") is not False for item in replacement)),
            )
        if kept_cover:
            self._delete_snapshot_if_unreferenced(portable_snapshot)
            return {**dict(updated), "cover_kept": True} if updated is not None else None
        if replaced_snapshot and replaced_snapshot != portable_snapshot:
            self._delete_snapshot_if_unreferenced(replaced_snapshot)
        return dict(updated) if updated is not None else None

    def promote_tracking_cover(
        self,
        event_id: int,
        *,
        snapshot_path: str,
        captured_at: float,
        frame_width: int,
        frame_height: int,
        tracked_objects: list[dict[str, Any]],
        cover_metrics: dict[str, Any],
        expected_revision: int | None = None,
        scene_analysis_job: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Replace only presentation evidence with a better tracked frame.

        Detection/admission facts remain intact. Boxes are refreshed for the
        promoted frame, and objects not visible there are explicitly excluded
        from image annotations and crop-based indexing.
        """
        portable_snapshot = portable_media_path(self.storage_dir, snapshot_path)
        if not portable_snapshot or frame_width <= 0 or frame_height <= 0:
            return None
        snapshot_size_bytes = self._snapshot_file_size(portable_snapshot)
        candidates = {
            str(item.get("track_id")): item
            for item in tracked_objects
            if isinstance(item, dict)
            and item.get("track_id") is not None
            and isinstance(item.get("box"), dict)
            and item.get("snapshot_visible") is not False
        }
        if not candidates:
            self._delete_snapshot_if_unreferenced(portable_snapshot)
            return None
        replaced_snapshot = ""
        matched = 0
        updated = None
        with self._lock, self._connect() as conn:
            conn.execute("begin immediate")
            valid_lease = scene_analysis_job is None or self._scene_tracking_lease_valid(
                conn, event_id, {"scene_analysis_job": scene_analysis_job}
            )
            demand = self.is_demand_scene_tracking(scene_analysis_job, conn=conn)
            if self._snapshot_deletion_claimed(conn, portable_snapshot):
                return None
            row = conn.execute(
                "select * from events where id = ?",
                (event_id,),
            ).fetchone()
            if row is not None and valid_lease:
                self._check_evidence_revision(row, expected_revision)
                try:
                    objects = json.loads(str(row["objects_json"] or "[]"))
                except (TypeError, ValueError):
                    objects = []
                if not isinstance(objects, list):
                    objects = []
                if frame_width * frame_height < self._cover_frame_area(objects):
                    objects = []
                elif self._best_cover_blocks_tracking_cover(objects, frame_width, frame_height, cover_metrics):
                    # The whole-episode pass already chose this cover; tracking
                    # replaces it only under the same materially-better rule.
                    objects = []
                for item in objects:
                    if not isinstance(item, dict) or not item.get("label"):
                        continue
                    candidate = candidates.get(str(item.get("track_id")))
                    if candidate is None:
                        item["snapshot_visible"] = False
                        item.pop("mask_polygon", None)
                        continue
                    item.pop("mask_polygon", None)
                    if candidate.get("mask_polygon") is not None:
                        item["mask_polygon"] = candidate["mask_polygon"]
                    item["box"] = dict(candidate["box"])
                    item["detection_frame_width"] = int(frame_width)
                    item["detection_frame_height"] = int(frame_height)
                    item["snapshot_visible"] = True
                    item["snapshot_source"] = "object_tracking"
                    item["snapshot_captured_at"] = datetime.fromtimestamp(
                        captured_at,
                        timezone.utc,
                    ).isoformat()
                    item["snapshot_detection_confidence"] = float(
                        candidate.get("confidence") or 0.0
                    )
                    if item.get("snapshot_primary_subject") is True:
                        for key, value in cover_metrics.items():
                            if key.startswith("snapshot_"):
                                item[key] = value
                    matched += 1
                if matched > 0:
                    replaced_snapshot = str(row["snapshot_path"] or "")
                    conn.execute(
                        """
                        update events
                        set snapshot_path = ?, snapshot_size_bytes = ?, objects_json = ?
                        where id = ?
                        """,
                        (
                            portable_snapshot,
                            snapshot_size_bytes,
                            json.dumps(objects, separators=(",", ":")),
                            event_id,
                        ),
                    )
                    updated = self._finish_evidence_commit(conn, event_id, row, reason="tracking_cover",
                        cover_satisfied=bool(cover_metrics.get("recorded_cover_requirement_satisfied")),
                        notify=not demand, activity=not demand, retrospective=demand)
        if updated is None:
            self._delete_snapshot_if_unreferenced(portable_snapshot)
            return None
        if replaced_snapshot and replaced_snapshot != portable_snapshot:
            self._delete_snapshot_if_unreferenced(replaced_snapshot)
        return dict(updated) if updated is not None else None

    def promote_refinement_cover(
        self,
        event_id: int,
        *,
        snapshot_path: str,
        recording_path: str,
        captured_at: float,
        frame_width: int,
        frame_height: int,
        cover_objects: list[dict[str, Any]],
        source: str,
        timestamp_exact: bool,
        expected_revision: int | None = None,
        diagnostics: dict[str, Any] | None = None,
        requirement_lease_owner: str | None = None,
    ) -> dict[str, Any] | None:
        """Promote verified main evidence without changing admission facts.

        Fast detection, causal motion correlation, and cover selection answer
        different questions.  A main-stream object may fail to *explain* an
        EMA region (notably when main/sub geometry is untrusted) while still
        being a materially better view of the already admitted provisional
        subject.  This transaction updates presentation coordinates only.

        Matching is deliberately conservative: one provisional subject and
        one temporally confirmed same-label subject, close in time, with
        materially more subject pixels. This is compatibility evidence, not
        identity proof. Ambiguous same-label scenes remain on the original
        cover and can later be promoted by tracked identity.
        """
        def decline(reason: str):
            if diagnostics is not None:
                diagnostics["reason"] = reason
            return None

        if (
            frame_width <= 0
            or frame_height <= 0
            or not math.isfinite(float(captured_at))
        ):
            return decline("invalid_frame_geometry_or_time")
        portable_snapshot = portable_media_path(self.storage_dir, snapshot_path)
        if not portable_snapshot:
            return decline("snapshot_unavailable")
        portable_recording = self._portable_recording(recording_path)

        def valid_box(item: dict[str, Any]) -> tuple[float, float, float, float] | None:
            box = item.get("box")
            if not isinstance(box, dict):
                return None
            try:
                x1 = float(box["x1"])
                y1 = float(box["y1"])
                x2 = float(box["x2"])
                y2 = float(box["y2"])
            except (KeyError, TypeError, ValueError, OverflowError):
                return None
            if not all(math.isfinite(value) for value in (x1, y1, x2, y2)):
                return None
            if x2 <= x1 or y2 <= y1:
                return None
            return x1, y1, x2, y2

        candidates = [
            item
            for item in cover_objects
            if isinstance(item, dict)
            and item.get("label")
            and not item.get("auxiliary_detection")
            and item.get("temporal_consensus") is True
            and item.get("confidence_eligible") is not False
            and item.get("zone_eligible") is not False
            and valid_box(item) is not None
        ]
        if not candidates:
            return decline("no_confirmed_cover_candidate")

        replaced_snapshot = ""
        snapshot_size_bytes = self._snapshot_file_size(portable_snapshot)
        with self._recording_write(portable_recording, cover_objects) as conn:
            conn.execute("begin immediate")
            if self._snapshot_deletion_claimed(conn, portable_snapshot):
                return decline("snapshot_deletion_claimed")
            row = conn.execute(
                "select * from events where id = ?",
                (event_id,),
            ).fetchone()
            if row is None:
                return decline("event_unavailable")
            # The requirement lease fences cover-only work. Losing it (another
            # worker reclaimed it, or the deadline passed while the attempt
            # ran) is an expected outcome, so it declines without writing.
            lease_problem = self._cover_requirement_lease_problem(
                conn, event_id, requirement_lease_owner
            )
            if lease_problem is not None:
                return decline(lease_problem)
            self._check_evidence_revision(row, expected_revision)
            try:
                objects = json.loads(str(row["objects_json"] or "[]"))
            except (TypeError, ValueError):
                objects = []
            if not isinstance(objects, list):
                return decline("invalid_event_objects")
            provisional = [
                item
                for item in objects
                if isinstance(item, dict)
                and item.get("label")
                and item.get("incident_eligible") is not False
                and item.get("provisional_detection") is True
            ]
            if len(provisional) != 1:
                return decline("ambiguous_or_missing_provisional_subject")
            existing = provisional[0]
            existing_label = str(existing.get("label") or "").strip().lower()
            compatible = [
                item
                for item in candidates
                if str(item.get("label") or "").strip().lower() == existing_label
            ]
            if not existing_label or len(compatible) != 1:
                return decline("ambiguous_same_label_subjects" if len(compatible) > 1 else "no_same_label_subject")
            candidate = compatible[0]
            # Preserve temporal ambiguity above; visibility only selects drawable geometry.
            if candidate.get("snapshot_visible") is False:
                return decline("off_frame_candidate")
            existing_box = valid_box(existing)
            candidate_box = valid_box(candidate)
            if existing_box is None or candidate_box is None:
                return decline("invalid_subject_geometry")
            try:
                existing_width = int(existing.get("detection_frame_width") or 0)
                existing_height = int(existing.get("detection_frame_height") or 0)
                existing_captured_at = float(existing.get("frame_captured_at_epoch"))
            except (TypeError, ValueError, OverflowError):
                return decline("missing_source_geometry_or_time")
            if (
                existing_width <= 0
                or existing_height <= 0
                or not math.isfinite(existing_captured_at)
            ):
                return decline("source_time_or_geometry_incompatible")
            existing_subject_pixels = (
                (existing_box[2] - existing_box[0])
                * (existing_box[3] - existing_box[1])
            )
            candidate_subject_pixels = (
                (candidate_box[2] - candidate_box[0])
                * (candidate_box[3] - candidate_box[1])
            )
            existing_clearance = min(
                existing_box[0] / existing_width,
                existing_box[1] / existing_height,
                (existing_width - existing_box[2]) / existing_width,
                (existing_height - existing_box[3]) / existing_height,
            )
            # A subject already inside the frame is a same-moment refinement.
            # A subject cut off by the frame can be replaced by a later view.
            if existing_clearance >= 0.01 and abs(float(captured_at) - existing_captured_at) > 15.0:
                return decline("source_time_or_geometry_incompatible")
            if existing_clearance < 0.01 and float(captured_at) + 0.05 < existing_captured_at:
                return decline("source_time_or_geometry_incompatible")
            candidate_clearance = min(
                candidate_box[0] / frame_width,
                candidate_box[1] / frame_height,
                (frame_width - candidate_box[2]) / frame_width,
                (frame_height - candidate_box[3]) / frame_height,
            )
            # A subject already fully in frame must be a larger, sharper main-stream
            # view from the same moment. A subject cut off by the frame can be
            # replaced later by any fully framed view with more subject pixels.
            opening_subject_clipped = existing_clearance < 0.01
            if opening_subject_clipped:
                insufficient = (
                    candidate_subject_pixels <= existing_subject_pixels
                    or candidate_clearance < 0.01
                )
            else:
                insufficient = (
                    frame_width * frame_height <= existing_width * existing_height
                    or candidate_subject_pixels < max(64.0, existing_subject_pixels * 1.5)
                    or candidate_clearance < 0.005
                )
            if insufficient:
                return decline("insufficient_resolution_or_subject_quality")

            for item in objects:
                if not isinstance(item, dict) or not item.get("label"):
                    continue
                if item is not existing:
                    item["snapshot_visible"] = False
                    item.pop("mask_polygon", None)
                    continue
                item.pop("mask_polygon", None)
                if candidate.get("mask_polygon") is not None:
                    item["mask_polygon"] = candidate["mask_polygon"]
                item["box"] = dict(candidate["box"])
                item["detection_frame_width"] = int(frame_width)
                item["detection_frame_height"] = int(frame_height)
                item["snapshot_visible"] = True
                item["snapshot_source"] = str(source or "recorded_refinement")
                item["snapshot_captured_at"] = datetime.fromtimestamp(
                    float(captured_at),
                    timezone.utc,
                ).isoformat()
                item["snapshot_detection_confidence"] = float(
                    candidate.get("confidence") or 0.0
                )
                item["snapshot_presentation_only"] = True
                item["snapshot_timestamp_exact"] = bool(timestamp_exact)
                item.pop("snapshot_frame_reference", None)
                item.pop("snapshot_timestamp_uncertainty_seconds", None)
                if isinstance(candidate.get("frame_reference"), dict):
                    item["snapshot_frame_reference"] = dict(candidate["frame_reference"])
                if candidate.get("frame_timestamp_uncertainty_seconds") is not None:
                    item["snapshot_timestamp_uncertainty_seconds"] = candidate["frame_timestamp_uncertainty_seconds"]
                for key in (
                    "snapshot_quality_score",
                    "snapshot_sharpness_score",
                    "snapshot_exposure_score",
                    "snapshot_contrast_score",
                    "snapshot_edge_detail_score",
                    "snapshot_primary_subject",
                    "snapshot_edge_clearance_ratio",
                    "snapshot_subject_area_ratio",
                ):
                    if key in candidate:
                        item[key] = candidate[key]
            objects = [
                item
                for item in objects
                if not (
                    isinstance(item, dict)
                    and item.get("status") == "cover_promotion"
                )
            ]
            objects.append({
                "status": "cover_promotion",
                "cover_promotion": {
                    "source": str(source or "recorded_refinement"),
                    "captured_at": datetime.fromtimestamp(
                        float(captured_at),
                        timezone.utc,
                    ).isoformat(),
                    "timestamp_exact": bool(timestamp_exact),
                    "frame_reference": candidate.get("frame_reference"),
                    "timestamp_uncertainty_seconds": candidate.get("frame_timestamp_uncertainty_seconds"),
                    "reason": "compatible_recorded_refinement",
                    "admission_preserved": True,
                },
            })
            replaced_snapshot = str(row["snapshot_path"] or "")
            reason = self._recordings.reason(conn, portable_recording)
            self._recordings.record_issue(conn, "event_id", event_id, portable_recording, reason)
            if reason:
                portable_recording = ""
            conn.execute(
                """
                update events
                set snapshot_path = ?, snapshot_size_bytes = ?, recording_path = ?, objects_json = ?
                where id = ?
                """,
                (
                    portable_snapshot,
                    snapshot_size_bytes,
                    portable_recording or str(row["recording_path"] or ""),
                    json.dumps(objects, separators=(",", ":")),
                    event_id,
                ),
            )
            updated = self._finish_evidence_commit(conn, event_id, row, reason="recorded_cover", cover_satisfied=(source == "recorded_main"))
        if replaced_snapshot and replaced_snapshot != portable_snapshot:
            self._delete_snapshot_if_unreferenced(replaced_snapshot)
        if diagnostics is not None:
            diagnostics["reason"] = "compatible_recorded_refinement"
        return dict(updated) if updated is not None else None

    def _snapshot_file_size(self, raw_path: str) -> int:
        """Return an incident snapshot's size without allowing arbitrary paths."""
        if not raw_path:
            return 0
        try:
            path = event_snapshot_path(
                self.storage_dir,
                {"snapshot_path": raw_path},
                self.media_storage,
            )
            if self.media_storage is None:
                path.relative_to((self.storage_dir / "snapshots").resolve())
            elif self.media_storage.location_id_for(path, role="snapshots") is None:
                return 0
            return max(0, int(path.stat().st_size))
        except (FileNotFoundError, PermissionError, OSError, RuntimeError, ValueError):
            return 0

    def migrate_snapshot_sizes(
        self,
        *,
        limit: int = 250,
        write_batch_size: int | None = None,
    ) -> int:
        """Index one bounded legacy cohort outside ordinary retention planning.

        This is intentionally an explicit, low-priority migration operation:
        retention status reads must never perform media filesystem I/O or take
        an SQLite writer lock merely because an older row has no stored size.
        Once a full pass finds nothing, scans pause for the idle interval.
        """
        if time.monotonic() < self._snapshot_size_scan_idle_until:
            return 0
        page_size = max(1, min(250, int(limit)))
        checked_cutoff = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
        with self._connect() as conn:
            try:
                cursor_id = max(
                    0,
                    int(
                        self._metadata_value(
                            conn,
                            self.SNAPSHOT_SIZE_BACKFILL_CURSOR_KEY,
                        )
                        or 0
                    ),
                )
            except ValueError:
                cursor_id = 0
            # Older persisted cursors have no sweep flag. Conservatively finish
            # that pass before deciding that a complete sweep can idle.
            had_work = cursor_id > 0 and self._metadata_value(
                conn, self.SNAPSHOT_SIZE_BACKFILL_WORK_KEY,
            ) != "0"
            rows = conn.execute(
                """
                select e.id as cursor_id, e.snapshot_path, m.checked_at from events e
                left join snapshot_size_migration m on m.snapshot_path=e.snapshot_path
                where e.id > ? and e.snapshot_path != '' and e.snapshot_size_bytes <= 0
                order by e.id asc limit ?
                """,
                (cursor_id, page_size + 1),
            ).fetchall()
        more = len(rows) > page_size
        rows = rows[:page_size]
        # Filter only after reading the bounded page. Filtering checked paths
        # in SQL would still scan an unbounded number of missing-file rows.
        checked_paths = list(dict.fromkeys(
            str(row["snapshot_path"]) for row in rows
            if not row["checked_at"] or row["checked_at"] <= checked_cutoff
        ))
        had_work = had_work or bool(checked_paths)
        next_cursor_id = int(rows[-1]["cursor_id"]) if more else 0
        updates = [
            (size, path) for path in checked_paths
            if (size := self._snapshot_file_size(path)) > 0
        ]
        batch_size = max(
            1,
            min(
                250,
                int(write_batch_size or self.SNAPSHOT_SIZE_WRITE_BATCH),
            ),
        )
        for offset in range(0, len(updates), batch_size):
            batch = updates[offset : offset + batch_size]
            with self._lock, self._connect() as conn:
                conn.executemany(
                    "update events set snapshot_size_bytes = ? where snapshot_path = ?",
                    batch,
                )
        with self._lock, self._connect() as conn:
            conn.executemany(
                "insert or replace into snapshot_size_migration "
                "(snapshot_path, checked_at) values (?, ?)",
                ((path, datetime.now(timezone.utc).isoformat()) for path in checked_paths),
            )
            self._set_metadata_value(conn, self.SNAPSHOT_SIZE_BACKFILL_CURSOR_KEY, str(next_cursor_id))
            self._set_metadata_value(conn, self.SNAPSHOT_SIZE_BACKFILL_WORK_KEY, "1" if more and had_work else "0")
        if not more and not had_work:
            self._snapshot_size_scan_idle_until = time.monotonic() + self.SNAPSHOT_SIZE_IDLE_SCAN_SECONDS
        return len(updates)

    @staticmethod
    def _latest_snapshot_refs_cte() -> str:
        """Build SQL that yields one latest row per snapshot_path.

        Event rows are deduplicated first (aligned with
        ``idx_events_snapshot_retention_covering``), then merged with
        ``scene_snapshot_assets`` (already unique by path). A second narrow
        ranking picks the newer of the two sources. This avoids window-sorting
        the full events∪assets bag when many events share a path or when assets
        only add one extra row per path.
        """
        return """
            with event_latest as (
                select id, camera_id, snapshot_path, snapshot_size_bytes, created_at
                from (
                    select id, camera_id, snapshot_path, snapshot_size_bytes, created_at,
                           row_number() over (
                               partition by snapshot_path
                               order by created_at desc, id desc
                           ) as event_rank
                    from events
                    where snapshot_path != ''
                )
                where event_rank = 1
            ),
            ranked as (
                select id, camera_id, snapshot_path, snapshot_size_bytes, created_at,
                       row_number() over (
                           partition by snapshot_path
                           order by created_at desc, id desc
                       ) as snapshot_rank
                from (
                    select id, camera_id, snapshot_path, snapshot_size_bytes, created_at
                    from event_latest
                    union all
                    select 0, camera_id, snapshot_path, snapshot_size_bytes, created_at
                    from scene_snapshot_assets
                )
            )
        """

    def snapshot_retention_plan(self, cutoff_epoch: float) -> dict[str, Any]:
        """Report database-indexed incident snapshot use and age expiry.

        Planning is a pure database read.  In WAL mode it can safely run beside
        incident writers, so it must not acquire the EventStore writer mutex.
        """
        cutoff = datetime.fromtimestamp(float(cutoff_epoch), timezone.utc).isoformat()
        with self.snapshot_rollup_timing.run() as timing:
            cameras = None
            if _SNAPSHOT_PLAN_SLOT.acquire(blocking=False):
                try:
                    cameras = _snapshot_rollup(self._connect, cutoff, timing)
                except (UnicodeDecodeError, json.JSONDecodeError):
                    # Some imported paths group correctly in SQLite despite
                    # containing non-UTF-8 text or a non-JSON numeric value.
                    cameras = None
                finally:
                    _SNAPSHOT_PLAN_SLOT.release()
            if cameras is None:
                # A large or nonstandard archive gets a complete new SQL read.
                # No value from a discarded projection crosses into this snapshot.
                with timing.stage("fallback_ms"), self._connect() as conn:
                    cameras = conn.execute(
                        self._latest_snapshot_refs_cte()
                        + """
                select camera_id,
                       count(*) as file_count,
                       coalesce(sum(snapshot_size_bytes), 0) as bytes,
                       coalesce(sum(case when snapshot_size_bytes <= 0
                                         and sized.snapshot_path is null
                                         then 1 else 0 end), 0)
                           as unindexed_files,
                       coalesce(sum(case when created_at < ?
                                         then 1 else 0 end), 0) as expired_files,
                       coalesce(sum(case when created_at < ?
                                         then snapshot_size_bytes else 0 end), 0)
                           as expired_bytes
                from ranked
                left join snapshot_size_migration as sized
                  on sized.snapshot_path = ranked.snapshot_path
                where snapshot_rank = 1
                group by camera_id order by camera_id
                    """,
                        (cutoff, cutoff),
                    ).fetchall()
        file_count = sum(int(row["file_count"] or 0) for row in cameras)
        total_bytes = sum(int(row["bytes"] or 0) for row in cameras)
        unindexed_files = sum(int(row["unindexed_files"] or 0) for row in cameras)
        expired_files = sum(int(row["expired_files"] or 0) for row in cameras)
        expired_bytes = sum(int(row["expired_bytes"] or 0) for row in cameras)
        return {
            "file_count": file_count,
            "bytes": total_bytes,
            "unindexed_files": unindexed_files,
            "expired_files": expired_files,
            "expired_bytes": expired_bytes,
            "per_camera": [
                {
                    "camera_id": str(row["camera_id"]),
                    "file_count": int(row["file_count"] or 0),
                    "bytes": int(row["bytes"] or 0),
                }
                for row in cameras
            ],
        }

    def _snapshot_aliases(self, path: str) -> tuple[str, ...]:
        return media_path_aliases(
            self._snapshot_configured_root, path, resolved_root=self._snapshot_storage_root,
            linked_roots=self._snapshot_linked_roots,
        )

    def _snapshot_deletion_claimed(self, conn: sqlite3.Connection, path: str) -> bool:
        return snapshot_deletion_claimed(
            conn, self._snapshot_configured_root, path, resolved_root=self._snapshot_storage_root,
            linked_roots=self._snapshot_linked_roots,
        )

    def _snapshot_link_targets(self, raw_path: str) -> tuple[str, ...]:
        """Independent owner keys for a configured symlink, physical path first."""
        configured, root = self._snapshot_configured_root, self._snapshot_storage_root
        if self._snapshot_linked_roots:
            absolute = configured / raw_path
            for source, target in self._snapshot_linked_roots:
                if source.parent == configured and target.parent == root:
                    continue  # The primary root also supports portable keys below.
                if absolute.is_relative_to(source):
                    return (str(target / absolute.relative_to(source)),)
        # A legacy absolute spelling can follow a different primary volume
        # after restart, including on stores without a media registry.
        if configured != root and os.path.isabs(raw_path):
            path = Path(raw_path)
            if path.is_relative_to(configured):
                relative = path.relative_to(configured)
                return str(root / relative), relative.as_posix()
        return ()

    def _snapshot_link_has_owner(self, conn: sqlite3.Connection, raw_path: str) -> bool:
        # A configured name alone can protect a file, but cannot establish
        # that an event or asset belongs to the link's current target.
        targets = self._snapshot_link_targets(raw_path)
        return not targets or any(
            conn.execute(
                "select 1 from events where snapshot_path=? and snapshot_path!='' "
                "union all select 1 from scene_snapshot_assets where snapshot_path=? limit 1",
                (target, target),
            ).fetchone() is not None
            for target in targets
        )

    def _snapshot_path_for_retention(self, raw_path: str) -> Path:
        """Resolve a snapshot retention path even when its file is gone."""
        path = Path(raw_path)
        configured = self._snapshot_configured_root
        root = self._snapshot_storage_root
        absolute = path if path.is_absolute() else configured / path
        expected = absolute
        # Check registered role directories before the storage root. Probe
        # through the configured spelling to reject a retargeted symlink or
        # redirected image, including when the database stores the real path.
        for source, target in (*self._snapshot_linked_roots, (configured, root)):
            if source == target:
                continue
            if absolute.is_relative_to(source):
                expected = target / absolute.relative_to(source)
                break
            if absolute.is_relative_to(target):
                absolute = source / absolute.relative_to(target)
                break
        resolved = absolute.resolve(strict=False)
        if str(path) != raw_path or expected != resolved:
            raise PermissionError("snapshot path changed")
        if resolved.suffix.lower() not in {".jpg", ".jpeg", ".png", ".webp"}:
            raise PermissionError("snapshot is not an image")
        if self.media_storage is None:
            resolved.relative_to(root / "snapshots")
        elif self.media_storage.location_id_for(resolved, role="snapshots") is None:
            raise PermissionError("snapshot is outside configured snapshot storage")
        return resolved

    def _clear_snapshot_references(
        self,
        conn: sqlite3.Connection,
        paths: list[str],
    ) -> None:
        if not paths:
            return
        # Startup recovery can encounter two old claims on the same file.
        # Retire all of its owners together, notifying each scene event once.
        groups = dict.fromkeys(self._snapshot_aliases(path) for path in paths if path)
        paths = [path for names in groups for path in names]
        self._expire_acquired_snapshots(conn, paths)
        conn.executemany(
            "insert or ignore into scene_expired_snapshots values(?)", ((path,) for path in paths),
        )
        for names in groups:
            slots = ",".join("?" for _ in names)
            scene_ids = [row[0] for row in conn.execute(
                "select distinct p.incident_id from scene_observations o join scene_episodes p on p.id=o.episode_id "
                f"where o.snapshot_path in ({slots})", names,
            )]
            scene_event_ids = [int(row[0]) for row in conn.execute(
                f"select distinct event_id from scene_observations where snapshot_path in ({slots})", names,
            )]
            gallery_events = [r[0] for r in conn.execute(
                f"select distinct event_id from scene_evidence_images where snapshot_path in ({slots})", names,
            )]
            scene_event_ids = list(set(scene_event_ids + gallery_events))
            for event_id in gallery_events:
                incident_id = self._gallery_incident(conn, event_id)
                if incident_id and incident_id not in scene_ids:
                    scene_ids.append(incident_id)
            conn.execute(
                f"update scene_evidence_images set snapshot_path='',state='expired' where snapshot_path in ({slots})",
                names,
            )
            conn.execute(f"update scene_observations set snapshot_path='' where snapshot_path in ({slots})", names)
            conn.execute(f"delete from scene_snapshot_assets where snapshot_path in ({slots})", names)
            for event_id in scene_event_ids:
                conn.execute(
                    "update events set scene_media_revision=scene_media_revision+1 where id=?",
                    (event_id,),
                )
                current = conn.execute(
                    "select * from events where id=?", (event_id,),
                ).fetchone()
                if current is not None:
                    self._evidence_outbox(
                        conn, current, "gallery_updated" if event_id in gallery_events else "evidence_updated",
                        reason="scene_snapshot_expired", notify=event_id not in gallery_events,
                    )
            # Match the partial index predicate explicitly in both probes.
            # Otherwise SQLite scans all events twice per expired image.
            before_rows = conn.execute(
                f"select * from events where snapshot_path in ({slots}) and snapshot_path!='' order by id", names,
            ).fetchall()
            conn.execute(
                "update events set snapshot_path='',snapshot_size_bytes=0 "
                f"where snapshot_path in ({slots}) and snapshot_path!=''", names,
            )
            for before in before_rows:
                self._finish_evidence_commit(conn, int(before["id"]), before, reason="snapshot_expired")
            for incident_id in scene_ids:
                self._scene_changed(conn, incident_id, notify=False)
        conn.executemany(
            "update motion_audits set snapshot_path = '' where snapshot_path = ?",
            ((path,) for path in paths),
        )

    def _snapshot_gate(self) -> VolumeGate:
        gate = getattr(self, "_snapshot_volume_gate", None)
        if gate is not None:
            return gate
        if self.media_storage is not None:
            return self.media_storage.volume_gate(self.db_path.parent)
        store = VolumeIdentityStore(identity_db_path(self.db_path.parent, []))
        gate = VolumeGate(store, fallback_root=self._snapshot_storage_root)
        self._snapshot_volume_gate = gate
        return gate

    def _snapshot_verdict(self, path: Path) -> str:
        return self._snapshot_gate().verdict(path, presence=path_presence)

    def _recover_snapshot_deletion_claims(self) -> None:
        """Finish or release snapshot deletion claims left by a process crash.

        Once per process: during a settings reload the previous store's
        snapshot retention may hold a live claim on a file it is deleting.
        """
        with self._lock, self._connect() as conn:
            if not startup_recovery_pending(conn, "snapshot_claims", self.db_path):
                return
            rows = conn.execute(
                "select path from media_deletion_claims where role = 'snapshot'"
            ).fetchall()
            missing: list[str] = []
            releasable: list[str] = []
            for row in rows:
                raw_path = str(row["path"] or "")
                if not self._snapshot_link_has_owner(conn, raw_path):
                    continue
                try:
                    path = self._snapshot_path_for_retention(raw_path)
                except (OSError, RuntimeError, ValueError, PermissionError):
                    # A malformed claim must never authorize a reference wipe.
                    continue
                # Path.exists() is false for both a deleted file and a transient
                # stat failure (ESTALE, EIO, EACCES). Only a confirmed absence
                # on a readable location may drop incident snapshot links.
                verdict = self._snapshot_verdict(path)
                if verdict not in {"present", "confirmed_absent"}:
                    continue
                releasable.append(raw_path)
                if verdict == "confirmed_absent":
                    missing.append(raw_path)
            self._clear_snapshot_references(conn, missing)
            conn.executemany(
                "delete from media_deletion_claims where path = ? and role = 'snapshot'",
                ((path,) for path in releasable),
            )
            stamp_startup_recovery(conn, "snapshot_claims")
        mark_startup_recovered("snapshot_claims", self.db_path)

    def _eligible_snapshot(
        self,
        conn: sqlite3.Connection,
        path: str,
        cutoff: str,
        *,
        stale_before: str | None = None,
    ) -> sqlite3.Row | None:
        """Only the winning spelling of a file may become a deletion claim."""
        aliases = self._snapshot_aliases(path)
        if path not in aliases or not self._snapshot_link_has_owner(conn, path):
            return None
        # Probe each spelling separately so the partial covering index can
        # deliver the newest event without sorting every use of a shared image.
        params = {f"alias_{i}": name for i, name in enumerate(aliases)}
        slots = ",".join(f":{key}" for key in params)
        event_probes = " union all ".join(
            "select id, snapshot_path, snapshot_size_bytes, created_at from events "
            f"where snapshot_path=:{key} and snapshot_path!=''"
            for key in params
        )
        return conn.execute(
            f"""
            select snapshot_path, snapshot_size_bytes from (
                {event_probes}
                union all
                select 0, snapshot_path, snapshot_size_bytes, created_at from scene_snapshot_assets
                where snapshot_path in ({slots})
                order by created_at desc, id desc, snapshot_path limit 1
            )
            where snapshot_path=:path and created_at < :cutoff
              and not exists (
                select 1 from event_cover_requirements where state='pending'
                and deadline_epoch>unixepoch() and json_extract(payload_json,'$.snapshot_path') in ({slots})
              )
              and not exists (
                select 1 from media_deletion_claims where path in ({slots})
                and (:stale is null or role!='snapshot' or claimed_at>=:stale)
              )
            """,
            {**params, "path": path, "cutoff": cutoff, "stale": stale_before},
        ).fetchone()

    def _snapshot_retention_candidates(self, cutoff: str, limit: int) -> list[sqlite3.Row]:
        # Discover paths and check their winners in one WAL snapshot. Each
        # winner is checked again when the writer takes the deletion claim.
        with self._connect() as conn:
            if not conn.in_transaction:
                conn.execute("begin")
            # Seek both time indexes first. With many old events, use the
            # partial covering index to exclude already cleared history without
            # visiting each event's large payload.
            large = conn.execute(
                "select 1 from scene_snapshot_assets where created_at < ? union all "
                "select 1 from events where created_at < ? limit 1 offset ?",
                (cutoff, cutoff, _SNAPSHOT_PAGE_ROWS),
            ).fetchone()
            event_source = "events where created_at < :cutoff"
            if large:
                event_source = (
                    "events indexed by idx_events_snapshot_retention_covering "
                    "where snapshot_path!='' and created_at < :cutoff"
                )
            # Count the bounded input before grouping. If it overflowed, a
            # partial group could contain the wrong winner, so discard all of
            # those keys and use the complete covering scan instead.
            prefix = conn.execute(
                f"""
                with expired as materialized (
                    select snapshot_path, created_at from scene_snapshot_assets where created_at < :cutoff
                    union all
                    select snapshot_path, created_at from {event_source}
                    limit :probe
                )
                select snapshot_path, (select count(*) from expired) from expired
                group by snapshot_path order by max(created_at), snapshot_path
                """,
                {"cutoff": cutoff, "probe": _SNAPSHOT_PAGE_ROWS + 1},
            ).fetchall()
            if not prefix or limit <= 0:
                return []
            keys: Iterable[sqlite3.Row] = prefix
            if prefix[0][1] > _SNAPSHOT_PAGE_ROWS:
                keys = conn.execute(
                    self._latest_snapshot_refs_cte() + """
                    select snapshot_path from ranked
                    where snapshot_rank=1 and created_at < :cutoff
                    order by created_at, snapshot_path
                    """,
                    {"cutoff": cutoff},
                )
            # Apply the limit after alias and ownership checks. A protected
            # old spelling must not indefinitely block the next eligible file.
            stale_before = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
            selected = []
            for key in keys:
                path = key[0]
                if not isinstance(path, str) or not path:
                    continue
                latest = self._eligible_snapshot(conn, path, cutoff, stale_before=stale_before)
                if latest is not None:
                    selected.append(latest)
                    if len(selected) >= limit:
                        break
            return selected

    def _releasable_snapshot_claims(self, conn: sqlite3.Connection) -> list[tuple[str, str]]:
        # An expired lease is not proof of ownership. Probe outside the
        # writer lock and release only the same lease that we inspected.
        stale_before = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
        stale = conn.execute(
            "select path, claimed_at from media_deletion_claims where role='snapshot' and claimed_at < ?",
            (stale_before,),
        ).fetchall()
        releasable = []
        for raw, stamp in stale:
            if not self._snapshot_link_has_owner(conn, raw):
                continue
            try:
                path = self._snapshot_path_for_retention(raw)
                if self._snapshot_verdict(path) in {"present", "confirmed_absent"}:
                    releasable.append((raw, stamp))
            except (OSError, RuntimeError, ValueError):
                continue
        return releasable

    def apply_snapshot_retention(self, cutoff_epoch: float, limit: int) -> dict[str, Any]:
        """Delete age-expired incident images and clear every stale reference."""
        cutoff = datetime.fromtimestamp(float(cutoff_epoch), timezone.utc).isoformat()
        bounded_limit = max(1, min(2000, int(limit)))
        candidates = self._snapshot_retention_candidates(cutoff, bounded_limit)
        rows: list[sqlite3.Row] = []
        leases: list[tuple[str, str]] = []
        # Bound each atomic recheck/claim transaction, yielding to event writers
        # between batches. A candidate can have gained a new reference since
        # discovery, so never claim based only on the read-only snapshot.
        for offset in range(0, max(1, len(candidates)), self.SNAPSHOT_REFERENCE_WRITE_BATCH):
            # Acquire only after the filesystem probes, hold through commit.
            with ExitStack() as locks, self._connect() as conn:
                releasable = self._releasable_snapshot_claims(conn) if offset == 0 else []
                locks.enter_context(self._lock)
                conn.execute("begin immediate")
                if releasable:
                    conn.executemany(
                        "delete from media_deletion_claims where role='snapshot' and path=? and claimed_at=?",
                        releasable,
                    )
                claimed_at = datetime.now(timezone.utc).isoformat()
                for candidate in candidates[offset : offset + self.SNAPSHOT_REFERENCE_WRITE_BATCH]:
                    path = str(candidate["snapshot_path"])
                    latest = self._eligible_snapshot(conn, path, cutoff)
                    if latest is None:
                        continue
                    # Recovery must still know the physical owner if a crash
                    # leaves only this lease after clearing the references.
                    if targets := self._snapshot_link_targets(path):
                        path = targets[0]
                    claimed = conn.execute(
                        "insert or ignore into media_deletion_claims (path,role,claimed_at) values (?,'snapshot',?)",
                        (path, claimed_at),
                    )
                    if claimed.rowcount:
                        rows.append(latest)
                        leases.append((path, claimed_at))
        removed: list[str] = []
        deleted_files = 0
        missing_files = 0
        deleted_bytes = 0
        failed_files = 0
        for row in rows:
            raw_path = str(row["snapshot_path"] or "")
            path: Path | None = None
            try:
                path = self._snapshot_path_for_retention(raw_path)
                verdict = self._snapshot_verdict(path)
                if verdict not in {"present", "confirmed_absent"}:
                    failed_files += 1
                    continue
                if verdict == "confirmed_absent":
                    missing_files += 1
                    removed.append(raw_path)
                    continue
                actual_size = max(
                    int(row["snapshot_size_bytes"] or 0), int(path.stat().st_size)
                )
                self._snapshot_gate().unlink(path)
                deleted_files += 1
                deleted_bytes += actual_size
                removed.append(raw_path)
            except FileNotFoundError:
                if path is not None and self._snapshot_verdict(path) == "confirmed_absent":
                    missing_files += 1
                    removed.append(raw_path)
                else:
                    failed_files += 1
            except (PermissionError, OSError, RuntimeError, ValueError):
                failed_files += 1
        for offset in range(0, len(removed), self.SNAPSHOT_REFERENCE_WRITE_BATCH):
            batch = removed[offset : offset + self.SNAPSHOT_REFERENCE_WRITE_BATCH]
            with self._lock, self._connect() as conn:
                self._clear_snapshot_references(conn, batch)
        self._release_snapshot_claims(leases)
        return {
            "selected_files": len(rows),
            "deleted_files": deleted_files,
            "missing_files": missing_files,
            "deleted_bytes": deleted_bytes,
            "failed_files": failed_files,
            "batch_saturated": len(rows) >= bounded_limit,
        }

    def _release_snapshot_claims(self, leases: list[tuple[str, str]]) -> None:
        if leases:
            with self._lock, self._connect() as conn:
                conn.executemany(
                    "delete from media_deletion_claims where path=? and role='snapshot' and claimed_at=?",
                    leases,
                )

    def _delete_snapshot_if_unreferenced(self, raw_path: str) -> None:
        """Remove a replaced snapshot only after every durable reference moved."""
        # A replacement has no retained owner to establish a configured
        # symlink's target. Only a direct path can authorize this unlink.
        if raw_path and self._snapshot_link_targets(raw_path):
            return
        portable = portable_media_path(self.storage_dir, raw_path)
        if not portable:
            return
        aliases = self._snapshot_aliases(portable)
        # Every probe must be an index search. Claim before releasing the
        # writer so another event cannot adopt the image during the unlink.
        with self._lock, self._connect() as conn:
            conn.execute("begin immediate")
            if self._snapshot_deletion_claimed(conn, portable):
                return
            for name in aliases:
                if conn.execute(SNAPSHOT_REFERENCE_SQL, (name,) * 7).fetchone()[0]:
                    return
                if conn.execute("select 1 from scene_snapshot_assets where snapshot_path=?", (name,)).fetchone():
                    return
            claimed_at = datetime.now(timezone.utc).isoformat()
            conn.execute(
                "insert into media_deletion_claims(path,role,claimed_at) values (?,'snapshot',?)",
                (portable, claimed_at),
            )
        try:
            path = self._snapshot_path_for_retention(str(raw_path))
            if str(path) in aliases and path.is_file():
                self._snapshot_gate().unlink(path, missing_ok=True)
        except (FileNotFoundError, PermissionError, OSError, RuntimeError, ValueError):
            return
        finally:
            self._release_snapshot_claims([(portable, claimed_at)])

    def _prefetch_tracking_pages(self, conn, event_id, tracking):
        """Warm the next batch and return the untrusted event inputs for preparation."""
        job = tracking.get("scene_analysis_job")
        samples = tracking.get("scene_samples")
        if not isinstance(job, dict):
            return
        owner = conn.execute(
            "select e.camera_id,e.created_at,e.objects_json,e.id,e.snapshot_path,e.recording_path "
            "from scene_analysis_jobs j "
            "join events e on e.id=j.event_id where j.episode_id=? and j.event_id=? "
            "and j.lease_owner=? and j.state='running'",
            (job.get("episode_id"), event_id, job.get("lease_owner")),
        ).fetchall()
        if not owner:
            return
        self._prepare_explained_subjects(conn, job.get("episode_id"), event_id, tracking)
        conn.execute(TRACKING_ADMISSION_PAGES_SQL, {"event_id": event_id}).fetchall()
        items = tracking.get("scene_observations")
        # Progress saves also replay evidence from the retained event.
        # Warm those indexes in the same bounded probe as the new frames.
        keys, observations, before = self._tracking_replay_keys(owner[0])
        retained_keys = keys.copy()
        if not samples and not items:
            samples = self._prepare_tracking_context(conn, job.get("episode_id"))
            items = list(islice((obs for sample in samples for obs in sample["observations"]), 100))
        if isinstance(samples, list):
            keys.extend(s["id"] for s in samples[:100] if isinstance(s, dict) and isinstance(s.get("id"), str))
        decisions = []
        for item in items[:100] if isinstance(items, list) else ():
            if not isinstance(item, dict) or not item.get("label") or "captured_at_epoch" not in item:
                continue
            try:
                observation = observation_identity(owner[0][0], item["captured_at_epoch"], item)
                decision = self._scene_decision_row(observation, item)
            except (TypeError, ValueError, OverflowError):
                # Leave malformed input to normal validation after checking
                # the current lease. The lease can expire during this read.
                continue
            observations.append(observation)
            if decision:
                decisions.append(decision[0])
        if keys or observations:
            conn.execute(TRACKING_PAGES_SQL, {
                "samples": json.dumps(keys), "observations": json.dumps(observations), "decisions": json.dumps(decisions),
            }).fetchall()
        return owner[0]["objects_json"], before, owner[0], retained_keys

    def update_object_tracking(
        self,
        event_id: int,
        tracking: dict[str, Any],
        tracked_objects: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any] | None:
        """Atomically replace tracking metadata without losing concurrent event data.

        A run that failed or found no free slot keeps the tracks already saved.
        """
        # The session owns this payload. Encode the growing replay history
        # before reserving media or taking either writer lock. Event objects
        # and their policy still have to be merged from the current row.
        zone_policy = tracking.get("establishment_zone_policy")
        saved_tracking = tracking
        if isinstance(zone_policy, dict):
            saved_tracking = {key: value for key, value in tracking.items() if key != "establishment_zone_policy"}
        tracking_json = json.dumps(
            {"status": "object_tracking", "object_tracking": saved_tracking}, separators=(",", ":"),
        )

        def merge(raw):
            try:
                objects = json.loads(str(raw or "[]"))
            except (TypeError, ValueError):
                objects = []
            if not isinstance(objects, list):
                objects = []
            had_tracking = any(
                isinstance(item, dict) and item.get("status") == "object_tracking"
                for item in objects
            )
            kept_tracking = _keep_saved_tracks(objects, saved_tracking)
            objects = [
                item
                for item in objects
                if not (isinstance(item, dict) and item.get("status") == "object_tracking")
            ]
            snapshot_assignments = tracking.get("snapshot_track_assignments")
            assignment_objects = (snapshot_assignments if isinstance(snapshot_assignments, list)
                                  else tracked_objects if not had_tracking else None)
            if assignment_objects:
                assignments = {
                    (
                        str(item.get("label") or ""),
                        json.dumps(item.get("box"), sort_keys=True, separators=(",", ":")),
                    ): item
                    for item in assignment_objects
                    if item.get("track_id") is not None
                }
                for item in objects:
                    if not isinstance(item, dict) or not item.get("label"):
                        continue
                    assigned = assignments.get((
                        str(item.get("label") or ""),
                        json.dumps(item.get("box"), sort_keys=True, separators=(",", ":")),
                    ))
                    if assigned is not None:
                        item["track_id"] = assigned["track_id"]
                        item["track_state"] = assigned.get("track_state")
                        item["track_observations"] = assigned.get("track_observations")
            # Whole-session movement can restore a subject that refinement
            # demoted on about a second of samples. Commit that with the
            # tracking metadata so eligibility and evidence stay consistent.
            # The event's own snapshot decides whether a still person may be
            # promoted; one recorded before the setting keeps suppressing.
            recorded_policy = next(
                (
                    item["motion_qualification"]["establishment_zone_policy"]
                    for item in objects
                    if isinstance(item, dict)
                    and item.get("status") == "motion_qualification"
                    and isinstance(item.get("motion_qualification"), dict)
                    and isinstance(item["motion_qualification"].get("establishment_zone_policy"), dict)
                ),
                zone_policy,
            )
            for index, fields in tracking_motion_promotions(
                objects, tracking, person_suppression=policy_person_suppression(recorded_policy),
            ).items():
                objects[index].update(fields)
            if isinstance(zone_policy, dict):
                stamped = False
                for item in objects:
                    if not isinstance(item, dict) or item.get("status") != "motion_qualification":
                        continue
                    stamped = True
                    qualification = item.get("motion_qualification")
                    if not isinstance(qualification, dict):
                        qualification = {}
                        item["motion_qualification"] = qualification
                    # A snapshot taken when the event was established stays with
                    # that episode. Tracking fills one in only when it is absent.
                    if not isinstance(qualification.get("establishment_zone_policy"), dict):
                        qualification["establishment_zone_policy"] = zone_policy
                if not stamped:
                    objects.append({
                        "status": "motion_qualification",
                        "motion_qualification": {"establishment_zone_policy": zone_policy},
                    })
            encoded = [json.dumps(item, separators=(",", ":")) for item in objects]
            encoded.append(tracking_json if kept_tracking is saved_tracking else json.dumps(
                {"status": "object_tracking", "object_tracking": kept_tracking}, separators=(",", ":"),
            ))
            return "[" + ",".join(encoded) + "]"

        prepared = None

        def prefetch(conn):
            nonlocal prepared
            prior = self._prefetch_tracking_pages(conn, event_id, saved_tracking)
            if prior is not None and isinstance(prior[0], str):
                original, before, row, retained_keys = prior
                try:
                    edit = TrackingEventEdit.prepare(original, merge(original), before)
                    acquisition = self._prepare_tracking_acquisition(row, edit.after)
                    prepared = edit._replace(acquisition=acquisition)
                except (TypeError, ValueError, ArithmeticError, KeyError, AttributeError):
                    # An obsolete event or lease must not reject this request.
                    # Run the normal validation on the current row below.
                    return
                if acquisition.encoded:
                    retained = (r[0] for r in acquisition.requests
                                if isinstance(r[0], str) and r[0] not in acquisition.frames)
                    ids = (r[0] for frame in acquisition.encoded.values() if frame for r in frame.measurements)
                    samples = list(dict.fromkeys([*retained_keys, *islice(retained, 100)]))[:100]
                    measurements = list(islice(ids, 100))
                    if samples or measurements:
                        conn.execute(TRACKING_CHILD_PAGES_SQL, {
                            "samples": json.dumps(samples), "measurements": json.dumps(measurements),
                        }).fetchall()

        with self._recording_write("", [tracking, tracked_objects], prefetch=prefetch) as conn, ExitStack() as writing:
            conn.profile_lookup("episode_lookup", phases=SCENE_INGEST_PROFILE_FIELDS)
            conn.execute("begin immediate")
            # The authorizer gates writer acquisition. Once owned, avoid
            # a Python callback for every column in each prepared statement.
            conn.prepare_without_authorizer()
            if isinstance(tracking.get("scene_analysis_job"), dict):
                writing.enter_context(scene_write_statements())
            row = conn.execute(
                "select * from events where id = ?",
                (event_id,),
            ).fetchone()
            if row is None:
                return None
            if not self._scene_tracking_lease_valid(conn, event_id, tracking):
                return dict(row)
            # Progress can change the JSON without moving evidence_revision.
            # Only the exact input authorizes reuse of the prepared merge.
            if prepared is not None and prepared.original == row["objects_json"]:
                objects_json = prepared.updated
            else:
                prepared = None
                objects_json = merge(row["objects_json"])
            conn.execute(
                "update events set objects_json = ? where id = ?",
                (objects_json, event_id),
            )
            updated = self._finish_evidence_commit(conn, event_id, row, reason="tracking_updated", tracking_edit=prepared)
        return dict(updated) if updated is not None else None

    def for_camera_range(
        self,
        camera_id: str,
        start_at: str,
        end_at: str,
        limit: int = 1000,
    ) -> list[dict[str, Any]]:
        bounded_limit = max(1, min(int(limit), 200000))
        with self._connect() as conn:
            rows = conn.execute(
                """
                select * from events
                where camera_id = ?
                    and created_at >= ?
                    and created_at < ?
                order by created_at asc
                limit ?
                """,
                (camera_id, start_at, end_at, bounded_limit),
            ).fetchall()
        return self._event_views(rows)

    def recent_for_camera_range(
        self,
        camera_id: str,
        start_at: str,
        end_at: str,
        limit: int = 1000,
    ) -> list[dict[str, Any]]:
        """Return the newest camera events without scanning unrelated cameras."""
        bounded_limit = max(1, min(int(limit), 200000))
        with self._connect() as conn:
            rows = conn.execute(
                """
                select * from events
                where camera_id = ?
                    and created_at >= ?
                    and created_at < ?
                order by created_at desc, id desc
                limit ?
                """,
                (camera_id, start_at, end_at, bounded_limit),
            ).fetchall()
        return self._event_views(rows)
