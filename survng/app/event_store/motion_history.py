"""A disposable per-row index for motion history.

Only the original time indexes determine membership and order. Projecting a
row is background work. A missing, invalidated or unfinished projection uses
the original JSON in the very same read snapshot.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any

_Connect = Callable[[], sqlite3.Connection]
_Source = tuple[str, Callable[[sqlite3.Row], Any]]

EVENTS = "events"
AUDITS = "motion_audits"
# Never reinterpret rows written by another version of the counter rules.
_VERSION = 3  # Attribute active visual follow-ups to EMA in cached motion reports.
_LOG = logging.getLogger(__name__)
_BATCH = 256
_READ_SECONDS = 0.1
_FIELDS = {
    EVENTS: ("camera_id", "objects_json"),
    AUDITS: ("camera_id", "mode", "reason", "event_id", "object_detected", "features_json", "category"),
}
_TABLE = (
    "CREATE TABLE motion_report_rows (source text not null, item integer not null, "
    "ticket blob, generation text, contribution text, primary key(source, item)) without rowid"
)
_SCHEMA = {
    "motion_report_rows": _TABLE,
    "motion_report_pending": (
        "CREATE INDEX motion_report_pending on motion_report_rows(source, item) where ticket is not null"
    ),
}


def _triggers(source: str) -> dict[str, str]:
    # Delete before inserting. A trigger inherits the outer conflict policy,
    # including OR IGNORE and REPLACE. Rowid aliases can move an existing key.
    fields = ["id", "rowid", "_rowid_", "oid", *_FIELDS[source]]
    if source == EVENTS:
        fields.append("kind")
    remove = f"delete from motion_report_rows where source='{source}' and item="
    queue = (
        f"{remove}new.id; insert into motion_report_rows(source,item,ticket) "
        f"values('{source}', new.id, randomblob(16));"
    )
    triggers = {}
    for op, action, body in (
        ("insert", "insert", queue),
        ("delete", "delete", f"{remove}old.id;"),
        ("update", "update of " + ",".join(fields), f"{remove}old.id; {queue}"),
    ):
        name = f"motion_report_{source}_{op}"
        triggers[name] = f"CREATE TRIGGER {name} after {action} on {source} begin {body} end"
    return triggers


_SCHEMA.update(_triggers(EVENTS))
_SCHEMA.update(_triggers(AUDITS))


def _installed(db: sqlite3.Connection) -> list[tuple[str, str]]:
    # Identifier matching in SQLite is case-insensitive. Keep duplicate names
    # visible too (a trigger can have the same name as a table).
    return [(row[0], row[1]) for row in db.execute(
        "select name, sql from main.sqlite_schema where lower(name) glob 'motion_report_*'"
    )]


def _generation(db: sqlite3.Connection) -> str | None:
    # Include the schema cookie. A dropped and identically recreated trigger
    # may have missed writes. Ignore old results and rebuild in small batches.
    installed = _installed(db)
    if len(installed) != len(_SCHEMA) or dict(installed) != _SCHEMA:
        return None
    return f"{_VERSION}:{db.execute('pragma main.schema_version').fetchone()[0]}"


def install(db: sqlite3.Connection) -> None:
    """Create only empty structures before startup recovery and semantic warmup."""
    if not db.in_transaction:
        db.execute("begin immediate")
    existing = _installed(db)
    if any(name not in _SCHEMA or sql != _SCHEMA[name] for name, sql in existing):
        raise sqlite3.DatabaseError("unexpected motion report index definition")
    for name, sql in _SCHEMA.items():
        if (name, sql) not in existing:
            db.execute(sql)
    if _generation(db) is None:
        raise sqlite3.DatabaseError("incomplete motion report index")


def _columns(source: str, *, cached: bool) -> str:
    columns = []
    for name in _FIELDS[source]:
        expr = f"s.{name}"
        if name == "objects_json":
            # Preserve the historical LIKE gate, including its treatment of
            # escaped keys. Never touch the overflow pages on a cache hit.
            expr = f"case when s.kind='motion' and {expr} like '%motion_qualification%' then {expr} end"
        if cached:
            expr = f"case when r.item is null then {expr} end"
        columns.append(f"{expr} as {name}")
    return ", ".join(columns)


def rows(
    db: sqlite3.Connection, source: str, since: str, camera_id: str,
) -> Iterator[sqlite3.Row]:
    db.execute("begin")
    generation = _generation(db)
    cached = generation is not None
    contribution = "r.contribution" if cached else "null as contribution"
    join = (
        f"left join motion_report_rows r on r.source='{source}' and r.item=s.id "
        "and r.generation=? and r.contribution is not null" if cached else ""
    )
    camera = " and s.camera_id=?" if camera_id else ""
    args = ((generation,) if cached else ()) + ((since, camera_id) if camera_id else (since,))
    yield from db.execute(
        f"select {contribution}, {_columns(source, cached=cached)} from {source} s {join} "
        f"where s.created_at>=?{camera}", args,
    )


class MotionHistory:
    """One bounded maintenance tick per source. No startup payload scan."""

    def __init__(self, write_lock: threading.RLock) -> None:
        self._write_lock = write_lock
        self._warned: set[str] = set()
        self._current = ""
        self._after: dict[str, tuple[str, int] | None] = {}

    @contextmanager
    def _writer(
        self, connect: _Connect, stopping: Callable[[], bool],
    ) -> Iterator[sqlite3.Connection | None]:
        # Never queue behind a camera writer. The main connection re-enters
        # this lock for its own transaction and retains it through commit.
        with connect() as db:
            if stopping() or not self._write_lock.acquire(blocking=False):
                yield None
                return
            try:
                # Other processes do not share this lock. A busy database must
                # release it promptly. The maintenance owner reports the error
                # and retries the uncommitted tickets on its next pass.
                db.execute("pragma busy_timeout=0")
                yield db
            finally:
                self._write_lock.release()

    def _seed(
        self, connect: _Connect, source: str, since: str, generation: str, stopping: Callable[[], bool],
    ) -> None:
        # Older data can always fall back to its original payload. Walk the
        # seven-day panel once, newest first, using only the covering indexes.
        if source in self._after and self._after[source] is None:
            return
        after = self._after.get(source)
        # The event time index has an implicit ascending rowid tie-breaker.
        order, compare = ("asc", ">") if source == EVENTS else ("desc", "<")
        seek = f"and created_at<=? and (created_at<? or id{compare}?)" if after else ""
        args = (since, after[0], *after) if after else (since,)
        with connect() as db:
            page = db.execute(
                f"select created_at,id,r.item,r.generation from {source} s "
                f"left join motion_report_rows r on r.source='{source}' and r.item=s.id "
                f"where created_at>=? {seek} "
                f"order by created_at desc,id {order} limit ?", (*args, _BATCH),
            ).fetchall()
        absent = [
            (source, row["id"], generation) for row in page
            if row["item"] is None or row["generation"] not in (None, generation)
        ]
        if absent:
            with self._writer(connect, stopping) as writer:
                if writer is None:
                    return
                writer.executemany(
                    "insert into motion_report_rows(source,item,ticket) values(?,?,randomblob(16)) "
                    "on conflict(source,item) do update set ticket=excluded.ticket, "
                    "generation=null, contribution=null where generation!=?",
                    absent,
                )
        self._after[source] = (page[-1]["created_at"], page[-1]["id"]) if len(page) == _BATCH else None

    def prepare(
        self, connect: _Connect, sources: tuple[_Source, ...], now: datetime, stopping: Callable[[], bool],
    ) -> int:
        with connect() as db:
            generation = _generation(db)
            if generation == self._current and all(
                source in self._after and self._after[source] is None for source, _ in sources
            ):
                # Once seeded, one read-only probe covers both queues.
                pending = db.execute(
                    "select 1 from motion_report_rows indexed by motion_report_pending "
                    "where ticket is not null limit 1"
                ).fetchone()
                if pending is None:
                    return 0
        if generation is None:
            # No schema changes after workers have warmed their own caches.
            raise sqlite3.DatabaseError("motion report index unavailable")
        if generation != self._current:
            self._after.clear()
            self._current = generation
        since = (now - timedelta(days=7)).astimezone(timezone.utc).isoformat()
        written = 0
        for source, project in sources:
            if stopping():
                break
            self._seed(connect, source, since, generation, stopping)
            if stopping():
                break
            batch: list[tuple[str | None, str, str, int, bytes]] = []
            orphans: list[tuple[str, int, bytes]] = []
            with connect() as db:
                deadline = time.monotonic() + _READ_SECONDS
                for row in db.execute(
                    f"select r.item, r.ticket, s.id, {_columns(source, cached=False)} "
                    "from motion_report_rows r indexed by motion_report_pending "
                    f"left join {source} s on s.id=r.item "
                    "where r.source=? and r.ticket is not null order by r.item limit ?",
                    (source, _BATCH),
                ):
                    if stopping():
                        return written
                    if (batch or orphans) and time.monotonic() >= deadline:
                        break
                    key = (source, row["item"], row["ticket"])
                    if row["id"] is None:
                        # Deleted between the initial index scan and claim.
                        orphans.append(key)
                        continue
                    try:
                        payload = json.dumps(project(row), separators=(",", ":"))
                    except (ValueError, TypeError, OverflowError, RecursionError):
                        # SQL NULL keeps the original read path until this row
                        # is edited. JSON null means a known non-contributor.
                        payload = None
                        if source not in self._warned:
                            _LOG.warning("Using raw motion history for unprojectable %s rows", source)
                            self._warned.add(source)
                    batch.append((payload, generation, *key))
            if batch or orphans:
                # Parsing never holds the writer. A concurrent edit, deletion
                # or replacement changes the ticket or removes the row.
                with self._writer(connect, stopping) as writer:
                    if writer is None:
                        return written
                    if orphans:
                        writer.executemany(
                            "delete from motion_report_rows where source=? and item=? and ticket=?", orphans,
                        )
                    written += writer.executemany(
                        "update motion_report_rows set contribution=?,generation=?,ticket=null "
                        "where source=? and item=? and ticket=?",
                        batch,
                    ).rowcount
        return written
