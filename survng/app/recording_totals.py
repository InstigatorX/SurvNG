"""Bounded recording-index reads for exact, reusable per-stream totals."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from itertools import islice
from typing import Any

from .schema_migrations import RECORDING_DAY_TRIGGERS

_DAY = 86400
_LIMIT = 16_384
_BATCH = 4
_Key = tuple[str, str, int]
_Entry = tuple[int, int, bytes | None]
_Cache = dict[_Key, _Entry]
_INDEX = "recordings_retention_totals"


def _identity(db: sqlite3.Connection) -> str | None:
    # Upgrades, externally replaced indexes or missing triggers must not
    # reuse any observations from an earlier database.
    objects = {row[0]: row[1] for row in db.execute(
        "select name, sql from sqlite_schema where name in "
        "('recordings_retention_totals','recordings_range','recording_total_days','schema_migrations') "
        "or (type='trigger' and name glob 'retention_days_*')"
    )}
    if not {_INDEX, "recordings_range", "recording_total_days", "schema_migrations"} <= objects.keys():
        return None
    for trigger in RECORDING_DAY_TRIGGERS:
        expected = trigger.replace("create trigger if not exists", "CREATE TRIGGER")
        if expected not in objects.values():
            return None
    row = db.execute(
        "select applied_at from schema_migrations where version=2 and database_name='recordings'"
    ).fetchone()
    # A dropped and recreated trigger may look identical after missing an
    # intervening update. The schema cookie changes even for identical DDL.
    cookie = db.execute("pragma main.schema_version").fetchone()[0]
    return f"{row[0]}:{cookie}" if row else None


def _bounds(db: sqlite3.Connection) -> list[sqlite3.Row] | None:
    base = f"select camera_id,source,end_epoch from recordings indexed by {_INDEX}"
    order = " order by camera_id,source,end_epoch limit 1"
    stream = db.execute(base + order).fetchone()
    result: list[sqlite3.Row] = []
    count = 0
    while stream is not None:
        camera, source, first = stream
        row = db.execute(
            f"""select :cam as camera_id, :src as source, :first as first,
                (select min(start_epoch) from recordings indexed by recordings_range
                 where camera_id=:cam and source=:src) as oldest,
                (select max(end_epoch) from recordings indexed by {_INDEX}
                 where camera_id=:cam and source=:src) as newest""",
            {"cam": camera, "src": source, "first": first},
        ).fetchone()
        # Fall back to a single covering scan for malformed or extremely
        # sparse archives. Never iterate an unbounded time range.
        if not (isinstance(first, (float, int)) and isinstance(row["newest"], (float, int))
                and 0 <= first <= row["newest"] < 10**11):
            return None
        count += int(row["newest"]) // _DAY - int(first) // _DAY + 1
        if count > _LIMIT:
            return None
        result.append(row)
        stream = db.execute(base + " where camera_id=? and source>?" + order, (camera, source)).fetchone()
        if stream is None:
            stream = db.execute(base + " where camera_id>?" + order, (camera,)).fetchone()
    return result


def _days(row: sqlite3.Row) -> range:
    return range(int(row["first"]) // _DAY, int(row["newest"]) // _DAY + 1)


def _revisions(db: sqlite3.Connection, bounds: list[sqlite3.Row]) -> dict[int, bytes]:
    ranges = [_days(row) for row in bounds]
    if not ranges:
        return {}
    first, last = min(r.start for r in ranges), max(r.stop for r in ranges)
    if last - first <= _LIMIT:
        return dict(db.execute(
            "select day, revision from recording_total_days where day>=? and day<?", (first, last),
        ))
    # A few isolated streams can span widely separated years.
    return {day: stamp for r in ranges for day, stamp in db.execute(
        "select day, revision from recording_total_days where day>=? and day<?", (r.start, r.stop),
    )}


def _read(db: sqlite3.Connection, key: _Key) -> _Entry:
    camera, source, day = key
    row = db.execute(
        f"""select count(*), coalesce(sum(size_bytes), 0),
                   (select revision from recording_total_days where day=?)
            from recordings indexed by {_INDEX}
            where camera_id=? and source=? and end_epoch>=? and end_epoch<?""",
        (day, camera, source, day * _DAY, (day + 1) * _DAY),
    ).fetchone()
    return row[0], row[1], row[2]


class RecordingTotals:
    """Keep only counts and byte sums. No recording paths or deletion decisions."""

    def __init__(self) -> None:
        self._last: tuple[str, _Cache] = ("", {})

    def prepare(
        self, connect: Callable[[], sqlite3.Connection], stopping: Callable[[], bool],
    ) -> tuple[str, _Cache] | None:
        if stopping():
            raise sqlite3.OperationalError("interrupted")
        with connect() as db:
            db.set_progress_handler(lambda: int(stopping()), 10_000)
            if not db.in_transaction:
                db.execute("begin")
            identity = _identity(db)
            if identity is None:
                return None
            bounds = _bounds(db)
            if not bounds:
                return None
            revisions = _revisions(db, bounds)
        previous, cached = self._last
        # A concurrent plan may finish first. Build a private result and
        # publish it only after the final snapshot has validated every key.
        work: _Cache = {}
        missing: list[_Key] = []
        for row in bounds:
            for day in _days(row):
                key = row["camera_id"], row["source"], day
                value = cached.get(key)
                if identity == previous and value and value[2] == revisions.get(day):
                    work[key] = value
                else:
                    missing.append(key)
        pending = iter(missing)
        while batch := list(islice(pending, _BATCH)):
            if stopping():
                raise sqlite3.OperationalError("interrupted")
            with connect() as db:
                db.set_progress_handler(lambda: int(stopping()), 10_000)
                if not db.in_transaction:
                    db.execute("begin")
                if _identity(db) != identity:
                    return None
                for key in batch:
                    work[key] = _read(db, key)
        return identity, work

    def finish(
        self, db: sqlite3.Connection, prepared: tuple[str, _Cache] | None,
    ) -> list[dict[str, Any]] | None:
        """Validate on the same snapshot as expiry, re-reading only changed days."""
        if prepared is None or _identity(db) != prepared[0]:
            return None
        bounds = _bounds(db)
        if bounds is None:
            return None
        revisions = _revisions(db, bounds)
        identity, work = prepared
        result = []
        for row in bounds:
            files = size = 0
            for day in _days(row):
                key = row["camera_id"], row["source"], day
                entry = work.get(key)
                if entry is None or entry[2] != revisions.get(day):
                    work[key] = entry = _read(db, key)
                files += entry[0]
                size += entry[1]
            result.append(dict(row, file_count=files, bytes=size))
        self._last = identity, work
        return result
