"""Connection support for SurvNG's single shared SQLite writer."""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import sys
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, ExitStack, closing, contextmanager
from pathlib import Path
from types import TracebackType
from typing import Any, Literal, Self
from weakref import WeakSet

from .perf_samples import SCENE_WORK_FIELDS, SlowSiteTable, caller_site, tracking_writer_ms
from .runtime_metrics import LatencyHistogram

LOGGER = logging.getLogger(__name__)
MAX_DATABASE_METRIC_DOMAINS = 16
_DOMAIN_RE = re.compile(r"[a-z][a-z0-9_]{0,31}")

# Many SQLite calls release CPython's interpreter lock. Projecting scene
# evidence takes dozens of them. Under load another Python thread can run
# for an entire timeslice each time, while every other writer is waiting.
# The interval is interpreter-wide. Use it only for the statements of a
# scene write or repair, with one owner and no change to custom settings.
_SCENE_WRITE_INTERVAL_OWNER = threading.Lock()
_SCENE_WRITE_INTERVAL_US = 100
_INTERVAL_FAILURE_REPORTED = False


def _interval_failure(error: Exception) -> None:
    global _INTERVAL_FAILURE_REPORTED
    if not _INTERVAL_FAILURE_REPORTED:
        _INTERVAL_FAILURE_REPORTED = True
        LOGGER.warning("scene writer thread interval unavailable (%s)", type(error).__name__)


@contextmanager
def scene_write_statements() -> Iterator[None]:
    """Limit interpreter delays after writer acquisition and restore before commit."""
    if sys.implementation.name != "cpython" or not _SCENE_WRITE_INTERVAL_OWNER.acquire(False):
        yield
        return
    changed = False
    try:
        try:
            if getattr(sys, "_is_gil_enabled", lambda: True)() and sys.getswitchinterval() == 0.005:
                sys.setswitchinterval(_SCENE_WRITE_INTERVAL_US / 1_000_000)
                changed = True
        except Exception as error:
            _interval_failure(error)
        yield
    finally:
        try:
            # CPython reports whole microseconds as an inexact float. Leave
            # an interval selected concurrently by another owner untouched.
            if changed:
                for _ in range(2):
                    try:
                        if round(sys.getswitchinterval() * 1_000_000) == _SCENE_WRITE_INTERVAL_US:
                            sys.setswitchinterval(0.005)
                        break
                    except Exception as error:
                        # A transient reset failure must not leave all threads
                        # at the shorter interval. Check ownership again.
                        _interval_failure(error)
        finally:
            _SCENE_WRITE_INTERVAL_OWNER.release()


# SQLite reports BEGIN for both a deferred snapshot and an immediate writer.
# Only the former is allowed through the read authorizer without ownership.
_COMMENTS = re.compile(r"--[^\n]*|/\*.*?\*/", re.DOTALL)
_DEFERRED_BEGIN = re.compile(r"\s*begin(?:\s+deferred)?(?:\s+transaction)?\s*;?\s*", re.I)
_READ_ACTIONS = frozenset((
    sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION, sqlite3.SQLITE_RECURSIVE,
))
_READ_PRAGMAS = frozenset((
    "table_info", "table_xinfo", "table_list", "index_info", "index_xinfo", "index_list",
    "foreign_key_list", "foreign_key_check", "integrity_check", "quick_check",
    # Connection-local page budget, unlike the persistent default_cache_size.
    "cache_size",
))


class DatabaseMetrics:
    """Per-database transaction duration and outcome counters (fixed memory)."""

    def __init__(self, name: str) -> None:
        self.name = name
        self._lock = threading.Lock()
        self.transactions = LatencyHistogram()
        self.statements = LatencyHistogram()
        self.commits = LatencyHistogram()
        self.writer_waits = LatencyHistogram()
        self.writer_holds = LatencyHistogram()
        self._failed = 0
        self._busy = 0

    def record_transaction(self, duration_ms: float, error: BaseException | None) -> None:
        busy = isinstance(error, sqlite3.OperationalError) and _is_busy_error(error)
        with self._lock:
            if error is not None:
                self._failed += 1
            if busy:
                self._busy += 1
        self.transactions.record(duration_ms)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            failed, busy = self._failed, self._busy
        return {
            "transactions_failed": failed,
            "busy_errors": busy,
            "transaction_ms": self.transactions.snapshot(),
            "statements_ms": self.statements.snapshot(),
            "commit_ms": self.commits.snapshot(),
            "write_lock_wait_ms": self.writer_waits.snapshot(),
            "write_lock_hold_ms": self.writer_holds.snapshot(),
        }


def _is_busy_error(error: sqlite3.OperationalError) -> bool:
    # sqlite3 reports SQLITE_BUSY/SQLITE_LOCKED as "database is locked",
    # "database table is locked" or "database is busy".
    text = str(error).lower()
    return "locked" in text or "busy" in text


# The owner socket also attributes transactions from 250 ms up to this
# existing slow threshold. The two tables have independent capacity.
SUBSECOND_TRANSACTION_MS = 250.0
SLOW_TRANSACTION_MS = 1000.0
# A statement at least this slow inside a transaction has its call site kept.
SLOW_STATEMENT_MS = 100.0
# A slow read that never took the shared write lock blocks no other writer, so
# it is recorded for status but logged at DEBUG; holding the write lock this
# long is a WARNING.
def held_write_lock_too_long(_duration_ms: float, extra: dict[str, float]) -> bool:
    return extra.get("write_lock_ms", 0.0) >= SLOW_TRANSACTION_MS


SLOW_TRANSACTIONS = SlowSiteTable(
    "database transaction",
    SLOW_TRANSACTION_MS,
    warn_when=held_write_lock_too_long,
)
SUBSECOND_TRANSACTIONS = SlowSiteTable(
    "database transaction", SUBSECOND_TRANSACTION_MS, limit=16, log_interval_seconds=None,
)

# Fixed operation names only. Include fast holds and avoid eviction
# by unrelated sites in the bounded slow-transaction tables.
SCENE_WRITER_HOLDS = {
    name: LatencyHistogram() for name in ("update_object_tracking", "_scene_repair_apply")
}

# Startup recovery (repairing orphaned rows, backfills, re-queueing work a
# crashed process held) belongs to a process start, not to a store instance:
# a settings reload rebuilds every store over the same database, and repeating
# full-table repairs there held the shared write lock for seconds. A database
# counts as recovered by this process only when both hold:
#   - its file (path, device, inode) was registered after a recovery commit;
#   - it carries this process's token, written in that same transaction.
# A replaced file fails the first; a recreated file that reused the inode
# number fails the second.
_STARTUP_RECOVERED: set[tuple[str, str, int, int]] = set()
_STARTUP_RECOVERED_LOCK = threading.Lock()
_PROCESS_RECOVERY_TOKEN = uuid.uuid4().hex


def _database_identity(scope: str, path: Path) -> tuple[str, str, int, int] | None:
    try:
        stat = path.stat()
    except OSError:
        return None
    return (scope, str(path.resolve()), stat.st_dev, stat.st_ino)


_RECOVERY_PAGE_ROWS = 16_384
_RECOVERY_MAX_PAGES = 40
_RECOVERY_MAX_LINKS = 200_000


def startup_recovery_guard(scope: str, path: Path) -> Callable[[], None]:
    """Bind the interrupted-job reset, orphan check and recovery stamp to one file."""
    identity = _database_identity(scope, path)

    def check() -> None:
        if identity is None or identity != _database_identity(scope, path):
            raise RuntimeError("main database replaced during startup recovery")

    return check


def startup_event_links_intact(
    connect: Callable[[], sqlite3.Connection], path: Path, scope: Literal["event_store", "appearance_backfill"],
) -> bool:
    """Only a stable, complete check can skip the ordinary EXCEPT query.

    Never authorize a write from these pages. data_version is comparable
    only on one connection. This idle observer holds no snapshot. Each
    page uses its own timed reader and releases its read lock promptly.
    """
    check_file = startup_recovery_guard(scope, path)
    with closing(connect()) as observer:
        version = observer.execute("pragma main.data_version").fetchall()
        clean = bool(version) and not observer.in_transaction and _check_link_pages(connect, scope)
        stable = clean and version == observer.execute("pragma main.data_version").fetchall()
    check_file()
    return stable


def _check_link_pages(connect: Callable[[], sqlite3.Connection], scope: str) -> bool:
    links = (
        [("motion_audits", "event_id", "event_id", "idx_motion_audits_event"),
         ("motion_audits", "related_event_id", "related_event_id", "idx_motion_audits_related_event")]
        if scope == "event_store" else
        [("appearance_backfill_jobs", "event_id", "updated_at", "idx_appearance_backfill_updated")]
    )
    sources = [*links, ("events", "id", "created_at", "idx_events_created_at")]
    with connect() as db:
        db.execute("begin")
        # Names alone do not prove that INDEXED BY is usable. Older or
        # imported databases may have different partial-index predicates.
        for table, key, sort, index in sources:
            definition = db.execute(
                "select i.partial, x.name, x.coll, s.sql from pragma_index_list(?) i "
                "join pragma_index_xinfo(i.name) x on x.seqno=0 "
                "join sqlite_schema s on s.name=i.name and s.type='index' where i.name=?", (table, index),
            ).fetchone()
            if not definition or definition[1] != sort or definition[2] != "BINARY":
                return False
            if definition[0]:
                predicate = " ".join((definition[3] or "").lower().split()).partition(" where ")[2]
                if key != sort or predicate != f"{key} is not null":
                    return False
        if db.execute("pragma encoding").fetchone()[0] != "UTF-8":
            return False
        if not db.execute(
            "select 1 from events indexed by idx_events_created_at limit 1 offset ?", (_RECOVERY_PAGE_ROWS,)
        ).fetchone():
            return False
        for table, key, sort, index in sources:
            if key != sort and db.execute(
                f"select 1 from {table} indexed by {index} where {sort} is null limit 1"
            ).fetchone():
                return False

    pending: set[int] = set()
    pages = 0
    for table, key, sort, index in sources:
        parents = table == "events"
        if parents and not pending:
            break
        audit = key == sort
        # Only integer IDs cross the JSON boundary. Never expose arbitrary
        # timestamp text to sqlite3's implicit decoder on a legacy store.
        edge_sql = (
            "null" if audit else
            "case when typeof(max(cursor_key))='text' and length(cast(max(cursor_key) as blob))<=128 "
            "then cast(max(cursor_key) as blob) end"
        )
        boundary = None
        while True:
            if pages >= _RECOVERY_MAX_PAGES:
                return False
            pages += 1
            # Re-read equal timestamps to avoid losing the end of a tie.
            # Duplicate audit links require only one membership check.
            where = f"where {sort} is not null" if audit else ""
            if boundary is not None:
                where = f"where {sort} {'>' if audit else '>='} ?"
            args = () if boundary is None else (boundary,)
            with connect() as db:
                packed, edge = db.execute(
                    f"select json_group_array(case when typeof(link)='integer' then link end), "
                    f"{edge_sql} from (select {key} as link, {sort} as cursor_key "
                    f"from {table} indexed by {index} {where} order by {sort} limit ?)",
                    (*args, _RECOVERY_PAGE_ROWS),
                ).fetchone()
            ids = json.loads(packed)
            if None in ids:
                return False
            if parents:
                pending.difference_update(ids)
                if not pending:
                    break
            else:
                pending.update(ids)
                if len(pending) > _RECOVERY_MAX_LINKS:
                    return False
            if len(ids) < _RECOVERY_PAGE_ROWS:
                break
            if audit:
                edge = ids[-1]
            elif edge is None:
                return False
            else:
                try:
                    edge = edge.decode("utf-8")
                except UnicodeDecodeError:
                    return False
            if edge == boundary:
                return False
            boundary = edge
    return not pending


def startup_recovery_pending(
    connection: sqlite3.Connection, scope: str, path: Path,
) -> bool:
    """True until this process recovered ``scope`` on this database file."""
    identity = _database_identity(scope, Path(path))
    with _STARTUP_RECOVERED_LOCK:
        registered = identity is not None and identity in _STARTUP_RECOVERED
        token = _PROCESS_RECOVERY_TOKEN
    if not registered:
        return True
    try:
        row = connection.execute(
            "select process_token from survng_startup_recovery where scope = ?", (scope,)
        ).fetchone()
    except sqlite3.OperationalError:  # table not created yet: never recovered
        return True
    return row is None or row[0] != token


def stamp_startup_recovery(connection: sqlite3.Connection, scope: str) -> None:
    """Record, inside the recovery transaction, that this process recovered ``scope``."""
    connection.execute(
        "create table if not exists survng_startup_recovery "
        "(scope text primary key, process_token text not null)"
    )
    connection.execute(
        "insert or replace into survng_startup_recovery(scope, process_token) values (?, ?)",
        (scope, _PROCESS_RECOVERY_TOKEN),
    )


def mark_startup_recovered(scope: str, path: Path) -> None:
    """Register the file once the transaction holding the stamp has committed."""
    identity = _database_identity(scope, Path(path))
    if identity is not None:
        with _STARTUP_RECOVERED_LOCK:
            _STARTUP_RECOVERED.add(identity)


def forget_startup_recovery() -> None:
    """Behave as a new process would (tests simulate restarts with this)."""
    global _PROCESS_RECOVERY_TOKEN
    with _STARTUP_RECOVERED_LOCK:
        _STARTUP_RECOVERED.clear()
        _PROCESS_RECOVERY_TOKEN = uuid.uuid4().hex



def create_index_logged(connection: sqlite3.Connection, name: str, sql: str) -> None:
    """Run ``create index if not exists``, logging a first-time build.

    Building an index reads its whole table while holding the write lock.
    Stores create their indexes while the manager is constructed, before any
    camera starts, and the statement is a no-op afterwards; on a large
    database the first start after an upgrade is still slow, so say why.
    """
    exists = connection.execute(
        "select 1 from sqlite_master where type = 'index' and name = ?", (name,)
    ).fetchone()
    if exists:
        return
    LOGGER.info("Building database index %s once; this reads its whole table", name)
    started = time.perf_counter()
    connection.execute(sql)
    elapsed = time.perf_counter() - started
    # A build on an empty or small table is instant; only a slow one is worth
    # a warning (and the journal).
    LOGGER.log(
        logging.WARNING if elapsed >= 1.0 else logging.INFO,
        "Built database index %s in %.1f s", name, elapsed,
    )

_METRICS: dict[str, DatabaseMetrics] = {}
_METRICS_LOCK = threading.Lock()
_METRIC_FAILURES = 0


def database_metrics(name: str) -> DatabaseMetrics:
    """Return the process-wide metrics for one static database domain name."""
    metrics = _METRICS.get(name)
    if metrics is not None:
        return metrics
    if not _DOMAIN_RE.fullmatch(name):
        raise ValueError(f"invalid database metric domain: {name!r}")
    with _METRICS_LOCK:
        metrics = _METRICS.get(name)
        if metrics is None:
            if len(_METRICS) >= MAX_DATABASE_METRIC_DOMAINS:
                raise ValueError("too many database metric domains")
            metrics = _METRICS[name] = DatabaseMetrics(name)
        return metrics


def database_metrics_snapshot(*, include_subsecond: bool = False) -> dict[str, Any]:
    with _METRICS_LOCK:
        domains = dict(_METRICS)
    snapshot = {
        "metric_failures": _METRIC_FAILURES,
        "domains": {name: metrics.snapshot() for name, metrics in sorted(domains.items())},
        "slow_transactions": SLOW_TRANSACTIONS.snapshot(),
    }
    if include_subsecond:
        snapshot["subsecond_transactions"] = SUBSECOND_TRANSACTIONS.snapshot()
        snapshot["scene_writer_holds"] = {name: h.snapshot() for name, h in SCENE_WRITER_HOLDS.items()}
    return snapshot


def _metric_failure(error: Exception) -> None:
    global _METRIC_FAILURES
    _METRIC_FAILURES += 1
    if _METRIC_FAILURES == 1:
        LOGGER.warning("database metric recording failed (%s)", type(error).__name__)


def _writer_thread_cpu() -> float | None:
    try:
        return time.thread_time()
    except Exception as error:
        _metric_failure(error)
        return None


def _record_transaction_safely(
    domain: str,
    started: float | None,
    error: BaseException | None,
    site: str | None = None,
    timings_ms: dict[str, float] | None = None,
    slowest_site: str = "",
) -> None:
    """Metrics never raise into, or replace an exception of, a transaction."""
    if started is None:
        return
    try:
        duration_ms = (time.perf_counter() - started) * 1000.0
        metrics = database_metrics(domain)
        metrics.record_transaction(duration_ms, error)
        if timings_ms:
            if domain == "main" and site and timings_ms.get("write_lock_ms", 0.0) > 0.0:
                operation = site.rpartition(" ")[2]
                scene_holds = SCENE_WRITER_HOLDS.get(operation)
                if scene_holds is not None:
                    scene_holds.record(timings_ms["write_lock_ms"])
                if operation == "update_object_tracking" and error is None:
                    held = tracking_writer_ms.get()
                    if held is not None:
                        tracking_writer_ms.set(held + timings_ms["write_lock_ms"])
            for field, histogram in (
                ("statements_ms", metrics.statements),
                ("commit_ms", metrics.commits),
                ("write_lock_ms", metrics.writer_holds),
                ("write_lock_wait_ms", metrics.writer_waits),
            ):
                if timings_ms.get(field, 0.0) > 0.0:
                    histogram.record(timings_ms[field])
        if site is not None and duration_ms >= SLOW_TRANSACTION_MS:
            SLOW_TRANSACTIONS.record(
                f"{domain} {site}", duration_ms, slowest_site=slowest_site,
                **(timings_ms or {"write_lock_ms": 0.0}),
            )
        elif site is not None and duration_ms >= SUBSECOND_TRANSACTION_MS:
            # Keep bounded work counts and phase totals for subsecond saves.
            # Detailed acquisition profiles remain limited to slow transactions.
            timings = timings_ms or {"write_lock_ms": 0.0}
            SUBSECOND_TRANSACTIONS.record(
                f"{domain} {site}", duration_ms, slowest_site=slowest_site,
                **{name: timings[name] for name in (
                    "write_lock_ms", "write_lock_wait_ms", "statements_ms", "slowest_statement_ms", "commit_ms",
                    "statement_calls", "scene_project_ms", "sample_load_ms", "alert_refresh_ms", *SCENE_WORK_FIELDS,
                ) if name in timings},
            )
    except Exception as metric_error:
        _metric_failure(metric_error)


class _MeasuredCursor(sqlite3.Cursor):
    connection: ClosingDatabaseConnection

    def execute(self, sql: str, parameters: Any = (), /) -> Self:
        self.connection._execute(super().execute, sql, parameters)
        return self

    def executemany(self, sql: str, parameters: Any, /) -> Self:
        self.connection._batch(super().executemany, sql, parameters, transaction=True)
        return self

    def executescript(self, sql_script: str, /) -> Self:
        self.connection._batch(super().executescript, sql_script)
        return self


class ClosingDatabaseConnection(sqlite3.Connection):
    """A transaction context that also owns and closes its connection."""

    metrics_domain = "other"
    _transaction_started: float | None = None
    _transaction_site: str | None = None
    # Milliseconds this connection held the shared write lock (main only).
    _write_lock_held_ms = 0.0
    # The EMA writer owns a single connection across multiple batch contexts.
    close_on_exit = True
    _statements_ms = 0.0
    _commit_ms = 0.0

    def __enter__(self) -> "ClosingDatabaseConnection":
        result = super().__enter__()
        self._statements_ms = self._commit_ms = 0.0
        self._transaction_site = caller_site(1)
        self._transaction_started = time.perf_counter()
        return result

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> Literal[False]:
        error = exc_value if isinstance(exc_value, BaseException) else None
        try:
            # sqlite3's own __exit__ commits (or rolls back) without calling
            # the Python-level commit(), so its cost is measured here.
            committing = exc_type is None and self.in_transaction
            exit_started = time.perf_counter()
            try:
                return super().__exit__(exc_type, exc_value, traceback)
            finally:
                if committing:
                    self._commit_ms += (time.perf_counter() - exit_started) * 1000.0
                if self.close_on_exit:
                    self.close()
        except BaseException as exit_error:
            error = exit_error
            raise
        finally:
            _record_transaction_safely(
                self.metrics_domain,
                self._transaction_started,
                error,
                self._transaction_site,
                *self._transaction_timings(),
            )

    def _transaction_timings(self) -> tuple[dict[str, float], str]:
        return {
            "write_lock_ms": self._write_lock_held_ms,
            "statements_ms": self._statements_ms,
            "commit_ms": self._commit_ms,
        }, ""

    def _timed(self, call: Any, *args: Any) -> Any:
        started = time.perf_counter()
        try:
            return call(*args)
        finally:
            self._statements_ms += (time.perf_counter() - started) * 1000.0

    def _execute(self, call: Any, sql: str, parameters: Any) -> None:
        self._timed(call, sql, parameters)

    def _batch(self, call: Any, *args: Any, transaction: bool = False) -> None:
        self._timed(call, *args)

    def cursor(self, factory: Any = None) -> Any:
        return super().cursor(_MeasuredCursor if factory is None else factory)

    def execute(self, sql: str, parameters: Any = (), /) -> sqlite3.Cursor:
        return self.cursor().execute(sql, parameters)

    def executemany(self, sql: str, parameters: Any, /) -> sqlite3.Cursor:
        return self.cursor().executemany(sql, parameters)

    def executescript(self, sql_script: str, /) -> sqlite3.Cursor:
        return self.cursor().executescript(sql_script)

    def commit(self) -> None:
        committing = self.in_transaction
        started = time.perf_counter()
        try:
            super().commit()
        finally:
            if committing:
                self._commit_ms += (time.perf_counter() - started) * 1000.0


_FACTORIES: dict[str, type[ClosingDatabaseConnection]] = {}


def closing_connection_factory(domain: str) -> type[ClosingDatabaseConnection]:
    """A ``sqlite3.connect`` factory whose transactions report under ``domain``."""
    factory = _FACTORIES.get(domain)
    if factory is None:
        database_metrics(domain)  # validates the static name and bounds the set
        factory = _FACTORIES.setdefault(
            domain,
            type(
                f"ClosingDatabaseConnection_{domain}",
                (ClosingDatabaseConnection,),
                {"metrics_domain": domain, "__module__": __name__},
            ),
        )
    return factory


_EXHAUSTED = object()


class _MainCursor(_MeasuredCursor):
    """Track readers that can hold SQLite locks even outside BEGIN.

    A cursor stops counting as a reader once its rows are known to be
    exhausted: SQLite has reset the statement and released its snapshot.
    Iteration delegates to SQLite's native iterator and adds no per-row
    Python call. ``fetchone`` cannot tell that it returned the last row, so
    a retained cursor read that way should be closed before promoting a
    contended reader.
    """

    connection: MainDatabaseConnection

    def execute(self, sql: str, parameters: Any = (), /) -> Self:
        super().execute(sql, parameters)
        if self.description is not None:
            self.connection._readers.add(self)
        else:
            self.connection._readers.discard(self)
        return self

    def __iter__(self) -> Iterator[Any]:  # type: ignore[override]
        # Through self, so a subclass that measures each row is still called.
        yield from iter(self.__next__, _EXHAUSTED)
        # Reached only when SQLite reported the end of the result set. An
        # abandoned iteration leaves the cursor registered as a live reader.
        self.connection._readers.discard(self)

    def fetchone(self) -> Any:
        row = super().fetchone()
        if row is None:
            self.connection._readers.discard(self)
        return row

    def fetchmany(self, size: int | None = None) -> list[Any]:
        if size is None:
            size = self.arraysize
        rows = super().fetchmany(size)
        # A size below one says nothing about the rows that remain.
        if size > 0 and len(rows) < size:
            self.connection._readers.discard(self)
        return rows

    def fetchall(self) -> list[Any]:
        rows = super().fetchall()
        self.connection._readers.discard(self)
        return rows

    def close(self) -> None:
        super().close()
        self.connection._readers.discard(self)


class MainDatabaseConnection(ClosingDatabaseConnection):
    """Serialize only write transactions while preserving concurrent WAL reads."""

    metrics_domain = "main"
    recording_verdicts: dict[str, str]
    _write_lock: threading.RLock | None = None
    _writer_lock_held = False
    _write_lock_acquired_at = 0.0
    _writer_cpu_started: float | None = None
    _write_lock_wait_ms = 0.0
    _readers: WeakSet[_MainCursor]
    _pending_sql = ""
    _needs_writer = False
    _needs_transaction = False
    # Where a slow transaction's time went (diagnostic): inside SQLite
    # statements, in COMMIT (fsync, WAL checkpoint), or neither (Python work
    # between statements, row fetching, or waiting for the GIL).
    _slowest_statement_ms = 0.0
    _slowest_statement_site = ""

    _profile_label = ""
    _profile_calls = 0
    _profile_ms = 0.0
    _statement_calls = 0

    _phase_ms: dict[str, float] | None = None

    def profile_phases(self, *fields: str) -> None:
        """Attribute this transaction to the operation inside a shared write helper."""
        self._transaction_site = caller_site(0)
        self._phase_ms = dict.fromkeys(fields, 0.0)

    @contextmanager
    def time_phase(self, field: str, *, sql_field: str | None = None) -> Iterator[None]:
        timings = self._phase_ms
        if timings is None or field not in timings:
            yield
            return
        statements_before = self._statements_ms
        started = time.perf_counter()
        try:
            yield
        finally:
            timings[field] += (time.perf_counter() - started) * 1000.0
            if sql_field is not None:
                timings[sql_field] += self._statements_ms - statements_before

    def count_phase_items(self, field: str, count: int) -> None:
        if self._phase_ms is not None and field in self._phase_ms:
            self._phase_ms[field] += count

    def profile_lookup(self, label: str, *, phases: tuple[str, ...] = ()) -> None:
        """Count SQL calls from this point and measure the named lookup through fetch."""
        if phases:
            self._phase_ms = dict.fromkeys(phases, 0.0)
        self._profile_label = label
        self._profile_calls = self._statement_calls = 0
        self._profile_ms = 0.0

    def profiled_fetchall(self, label: str, sql: str, parameters: Any) -> list[Any]:
        if self._profile_label != label:
            return self.execute(sql, parameters).fetchall()
        started = time.perf_counter()
        try:
            return self.execute(sql, parameters).fetchall()
        finally:
            self._profile_calls += 1
            self._profile_ms += (time.perf_counter() - started) * 1000.0

    def _timed(self, call: Any, *arguments: Any) -> Any:
        started = time.perf_counter()
        try:
            return call(*arguments)
        finally:
            elapsed = (time.perf_counter() - started) * 1000.0
            self._statements_ms += elapsed
            if self._profile_label:
                self._statement_calls += 1
            if elapsed > self._slowest_statement_ms:
                self._slowest_statement_ms = elapsed
                if elapsed >= SLOW_STATEMENT_MS:
                    self._slowest_statement_site = caller_site(0)

    def _transaction_timings(self) -> tuple[dict[str, float], str]:
        timings = {
            "write_lock_ms": self._write_lock_held_ms,
            "statements_ms": self._statements_ms,
            "slowest_statement_ms": self._slowest_statement_ms,
            "commit_ms": self._commit_ms,
        }
        # A zero must replace the preceding wait in the per-site last sample.
        timings["write_lock_wait_ms"] = self._write_lock_wait_ms
        if self._profile_label:
            timings["statement_calls"] = self._statement_calls
            timings[f"{self._profile_label}_calls"] = self._profile_calls
            timings[f"{self._profile_label}_ms"] = self._profile_ms
        if self._phase_ms is not None:
            timings.update(self._phase_ms)
        return timings, self._slowest_statement_site

    def set_write_lock(self, write_lock: threading.RLock) -> None:
        if self._write_lock is None:
            self._readers = WeakSet()
        self._write_lock = write_lock
        self.set_authorizer(self._authorize)

    @contextmanager
    def bulk_writer(
        self, owner: AbstractContextManager[Any], prefetch: Callable[[Self], None] | None = None,
    ) -> Iterator[Self]:
        """Commit under both locks and dispose of a clean connection after release.

        Optional prefetch must consume every read in autocommit. No row, cursor
        or snapshot from this phase can authorize a write. SQLite rechecks the
        page cache on the next transaction. Repeat all checks under the writer.
        """
        with ExitStack() as disposal, ExitStack() as stack:
            try:
                if prefetch is not None:
                    # Repeated index lookups evict each other at the 2 MiB default.
                    # Allocated on demand, released at the end of this one write.
                    self.execute("pragma main.cache_size=-32768").fetchall()
                    prefetch(self)
                if self._readers or self.in_transaction or self._writer_lock_held:
                    raise RuntimeError("bulk prefetch left a reader or transaction open")
                self._slowest_statement_ms = 0.0
                self._slowest_statement_site = ""
                stack.enter_context(owner)
                stack.enter_context(self)
            except BaseException:
                self.close()
                raise
            yield self
            # sqlite3 closes the statement cache one entry at a time, which
            # can wait for the interpreter many times after a successful
            # COMMIT. Finish the transaction under both locks. With no live
            # reader, the connection can then be disposed after both locks
            # have been released. Errors and retained cursors keep the usual
            # rollback/close path inside the owner scope.
            if self._writer_lock_held and not self._readers and self.close_on_exit:
                self.commit()
                if not self.in_transaction:
                    disposal.callback(self.close)
                    self.close_on_exit = False

    def prepare_without_authorizer(self) -> None:
        """Until this connection releases the writer, prepare statements without the authorizer.

        While the writer is held the authorizer allows every action, but
        SQLite still calls it for each table and column a statement names,
        and every call takes the interpreter lock: with other Python threads
        busy, each can wait milliseconds while the writer is held. Releasing
        the writer installs it again, which also expires the statements
        prepared meanwhile, so none of them is reused unauthorized.
        """
        if not self._writer_lock_held or not self.in_transaction:
            raise RuntimeError("prepare_without_authorizer needs a write transaction")
        self.set_authorizer(None)

    def cursor(self, factory: Any = None) -> Any:
        if factory is not None and factory is not sqlite3.Cursor and not issubclass(factory, _MainCursor):
            raise TypeError("main database cursors must preserve writer ownership")
        return super().cursor(_MainCursor if factory in (None, sqlite3.Cursor) else factory)

    def blobopen(
        self, table: str, column: str, row: int, /, *, readonly: bool = False, name: str = "main",
    ) -> sqlite3.Blob:
        # Incremental writes bypass the authorizer and UPDATE triggers.
        # Even a read handle could pin a snapshot outside our cursor tracking.
        raise sqlite3.NotSupportedError("use SQL for main database BLOBs instead of incremental BLOB handles")

    def _authorize(
        self, action: int, name: str | None, argument: str | None,
        database: str | None, source: str | None,
    ) -> int:
        """Deny an unowned write while preparing it. Never wait inside SQLite."""
        if self._writer_lock_held or action in _READ_ACTIONS:
            return sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_TRANSACTION:
            if name != "BEGIN" or _DEFERRED_BEGIN.fullmatch(_COMMENTS.sub(" ", self._pending_sql)):
                return sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_PRAGMA and name:
            if name.lower() in _READ_PRAGMAS or (
                argument is None and name.lower() not in {"wal_checkpoint", "optimize", "incremental_vacuum"}
            ):
                return sqlite3.SQLITE_OK
        self._needs_writer = True
        # Python's legacy transaction control skips implicit BEGIN when
        # DML starts with WITH. Give these statements the same rollback
        # boundary as normal DML. A schema operation owns its own boundary.
        self._needs_transaction = (
            action in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE)
            and name not in ("sqlite_master", "sqlite_temp_master")
        )
        return sqlite3.SQLITE_DENY

    def _acquire_writer(self) -> None:
        if self._writer_lock_held:
            return
        if self._write_lock is None:
            raise RuntimeError("main database connection has no write lock")
        if not self._write_lock.acquire(False):
            # The writer might itself be waiting for this snapshot to end.
            # Never release and replay a read on a different snapshot.
            if self.in_transaction or self._readers:
                raise sqlite3.OperationalError("database is busy: cannot promote a live reader")
            started = time.perf_counter()
            self._write_lock.acquire()
            self._write_lock_wait_ms += (time.perf_counter() - started) * 1000.0
        self._writer_lock_held = True
        self._write_lock_acquired_at = time.perf_counter()
        if self._phase_ms is not None and "writer_cpu_ms" in self._phase_ms:
            self._writer_cpu_started = _writer_thread_cpu()

    def _release_write_lock(self, *, closed: bool = False) -> None:
        if not self._writer_lock_held or (not closed and self.in_transaction):
            return
        try:
            # Force cached write statements to be authorized again when a
            # later transaction uses the same SQL on this connection.
            if not closed:
                self.set_authorizer(self._authorize)
        finally:
            self._writer_lock_held = False
            self._write_lock_held_ms += (
                time.perf_counter() - self._write_lock_acquired_at
            ) * 1000.0
            assert self._write_lock is not None
            self._write_lock.release()
            started, self._writer_cpu_started = self._writer_cpu_started, None
            if started is not None and self._phase_ms is not None and "writer_cpu_ms" in self._phase_ms:
                # Include SQLite on this thread, excluding time waiting to run.
                finished = _writer_thread_cpu()
                if finished is not None:
                    self._phase_ms["writer_cpu_ms"] += (finished - started) * 1000.0

    def _execute(self, call: Any, sql: str, parameters: Any) -> None:
        if self._writer_lock_held:
            self._batch(call, sql, parameters)
            return
        self._needs_writer = False
        self._pending_sql = sql
        try:
            self._timed(call, sql, parameters)
            return
        except sqlite3.DatabaseError as error:
            if not self._needs_writer or error.sqlite_errorcode != sqlite3.SQLITE_AUTH:
                raise
        finally:
            self._pending_sql = ""
        # Only preparation was denied. No parameters were consumed or
        # statements run. Attribute both preparations to one SQL call.
        if self._profile_label:
            self._statement_calls -= 1
        self._batch(call, sql, parameters, transaction=self._needs_transaction)

    def _batch(self, call: Any, *args: Any, transaction: bool = False) -> None:
        # Acquire before executing any part of a script or consuming a
        # generator. Neither operation can safely be replayed.
        self._acquire_writer()
        try:
            if transaction and not self.in_transaction:
                sqlite3.Connection.execute(self, "BEGIN")
            self._timed(call, *args)
        finally:
            self._release_write_lock()

    def commit(self) -> None:
        try:
            super().commit()
        finally:
            self._release_write_lock()

    def rollback(self) -> None:
        try:
            super().rollback()
        finally:
            self._release_write_lock()

    def close(self) -> None:
        try:
            # sqlite3_close_v2 can defer releasing a read snapshot until its
            # statement dies. A cancelled task's traceback can retain that
            # statement indefinitely. Closing each cursor mutates the set.
            if self._write_lock is not None and self._readers:
                for cursor in tuple(self._readers):
                    cursor.close()
        finally:
            super().close()
            self._release_write_lock(closed=True)


_TIMEOUTS = {
    "jobs": 10.0, "recording_index": 10.0, "exports": 10.0, "face": 10.0,
    "volume_identity": 5.0, "speech": 2.0, "telemetry": 2.0, "ema": 2.0,
}


def connect_database(
    path: Path, domain: str, *, mode: Literal["ro", "rw", "rwc"] | None = None,
    timeout: float | None = None,
) -> ClosingDatabaseConnection:
    """Open a store with its own writer. Main connections require the shared lock."""
    default_timeout = _TIMEOUTS[domain]
    # sqlite3.connect sets the busy handler from timeout, in seconds.
    connection = sqlite3.connect(
        path if mode is None else path.absolute().as_uri() + "?mode=" + mode,
        uri=mode is not None, timeout=default_timeout if timeout is None else timeout,
        factory=closing_connection_factory(domain),
    )
    try:
        if domain != "volume_identity":
            connection.row_factory = sqlite3.Row
        if domain == "telemetry":
            connection.execute("pragma foreign_keys=on")
        if domain in {"speech", "telemetry"}:
            connection.execute("pragma synchronous=normal")
        elif domain in {"jobs", "ema"}:
            connection.execute("pragma synchronous=full")
        return connection
    except BaseException:
        connection.close()
        raise


def connect_main_database(
    database_path: Path,
    *,
    timeout: float,
    write_lock: threading.RLock,
    enable_foreign_keys: bool = False,
) -> MainDatabaseConnection:
    connection = sqlite3.connect(
        database_path,
        timeout=timeout,
        factory=MainDatabaseConnection,
    )
    try:
        # Retain the existing owner policy. The storage reconciler uses
        # SQLite's default. Other main owners explicitly enable enforcement.
        if enable_foreign_keys:
            sqlite3.Connection.execute(connection, "pragma foreign_keys=on")
        connection.set_write_lock(write_lock)
        return connection
    except BaseException:
        connection.close()
        raise
