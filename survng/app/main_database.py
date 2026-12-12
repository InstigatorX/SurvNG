"""Connection support for SurvNG's single shared SQLite writer."""

from __future__ import annotations

import logging
import re
import sqlite3
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import TracebackType
from typing import Any, Literal, Self

from .perf_samples import SlowSiteTable, caller_site
from .runtime_metrics import LatencyHistogram

LOGGER = logging.getLogger(__name__)
MAX_DATABASE_METRIC_DOMAINS = 16
_DOMAIN_RE = re.compile(r"[a-z][a-z0-9_]{0,31}")

# SQLite's authorizer reports both deferred and immediate transactions as
# BEGIN. Allow the read-snapshot form alone. Any later mutation is separately
# authorized by SQLite, including writes through CTEs, triggers and cursors.
_DEFERRED_BEGIN = re.compile(r"\s*begin(?:\s+deferred)?(?:\s+transaction)?\s*;?\s*", re.I)
_READ_ACTIONS = frozenset((
    sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION, sqlite3.SQLITE_RECURSIVE,
))
_READ_PRAGMAS = frozenset((
    "table_info", "table_xinfo", "table_list", "index_info", "index_xinfo", "index_list",
    "foreign_key_list", "foreign_key_check", "integrity_check", "quick_check",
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
        }


def _is_busy_error(error: sqlite3.OperationalError) -> bool:
    # sqlite3 reports SQLITE_BUSY/SQLITE_LOCKED as "database is locked",
    # "database table is locked" or "database is busy".
    text = str(error).lower()
    return "locked" in text or "busy" in text


# Transactions slower than this are attributed to their call site (diagnostic).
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


def database_metrics_snapshot() -> dict[str, Any]:
    with _METRICS_LOCK:
        domains = dict(_METRICS)
    return {
        "metric_failures": _METRIC_FAILURES,
        "domains": {name: metrics.snapshot() for name, metrics in sorted(domains.items())},
        "slow_transactions": SLOW_TRANSACTIONS.snapshot(),
    }


def _record_transaction_safely(
    domain: str,
    started: float | None,
    error: BaseException | None,
    site: str | None = None,
    timings_ms: dict[str, float] | None = None,
    slowest_site: str = "",
) -> None:
    """Metrics never raise into, or replace an exception of, a transaction."""
    global _METRIC_FAILURES
    if started is None:
        return
    try:
        duration_ms = (time.perf_counter() - started) * 1000.0
        metrics = database_metrics(domain)
        metrics.record_transaction(duration_ms, error)
        if timings_ms:
            metrics.statements.record(timings_ms["statements_ms"])
            if timings_ms["commit_ms"] > 0:
                metrics.commits.record(timings_ms["commit_ms"])
            if "write_lock_wait_ms" in timings_ms:
                metrics.writer_waits.record(timings_ms["write_lock_wait_ms"])
        if site is not None and duration_ms >= SLOW_TRANSACTION_MS:
            SLOW_TRANSACTIONS.record(
                f"{domain} {site}", duration_ms, slowest_site=slowest_site,
                **(timings_ms or {"write_lock_ms": 0.0}),
            )
    except Exception as metric_error:
        _METRIC_FAILURES += 1
        if _METRIC_FAILURES == 1:
            LOGGER.warning(
                "database metric recording failed (%s)", type(metric_error).__name__
            )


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
    # The EMA worker owns its persistent connection across multiple batches.
    close_on_exit = True
    _statements_ms = 0.0
    # Explicit commit time, plus context exit for a pending commit.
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
        return {"write_lock_ms": self._write_lock_held_ms, "statements_ms": self._statements_ms,
                "commit_ms": self._commit_ms}, ""

    def _timed(self, call: Any, *arguments: Any) -> Any:
        started = time.perf_counter()
        try:
            return call(*arguments)
        finally:
            self._statements_ms += (time.perf_counter() - started) * 1000.0

    def _execute(self, call: Any, sql: str, parameters: Any) -> sqlite3.Cursor:
        return self._timed(call, sql, parameters)

    def _batch(self, call: Any, *args: Any, transaction: bool = False) -> sqlite3.Cursor:
        return self._timed(call, *args)

    def cursor(self, factory: Any = _MeasuredCursor) -> Any:
        return super().cursor(_MeasuredCursor if factory is None else factory)

    def execute(self, sql: str, parameters: Any = (), /) -> sqlite3.Cursor:
        return self.cursor().execute(sql, parameters)

    def executemany(self, sql: str, parameters: Any, /) -> sqlite3.Cursor:
        return self.cursor().executemany(sql, parameters)

    def executescript(self, sql_script: str, /) -> sqlite3.Cursor:
        return self.cursor().executescript(sql_script)

    def commit(self) -> None:
        started = time.perf_counter()
        try:
            super().commit()
        finally:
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


class MainDatabaseConnection(ClosingDatabaseConnection):
    """Serialize only write transactions while preserving concurrent WAL reads."""

    metrics_domain = "main"
    _write_lock: threading.RLock | None = None
    _writer_lock_held = False
    _write_lock_acquired_at = 0.0
    _write_lock_wait_ms = 0.0
    _pending_sql = ""
    _needs_writer = False
    _needs_transaction = False
    # Where a slow transaction's time went (diagnostic): inside SQLite
    # statements, in COMMIT (fsync, WAL checkpoint), or neither (Python work
    # between statements, row fetching, or waiting for the GIL).
    _statements_ms = 0.0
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
        if self._write_lock_acquired_at:
            timings["write_lock_wait_ms"] = self._write_lock_wait_ms
        if self._profile_label:
            timings["statement_calls"] = self._statement_calls
            timings[f"{self._profile_label}_calls"] = self._profile_calls
            timings[f"{self._profile_label}_ms"] = self._profile_ms
        if self._phase_ms is not None:
            timings.update(self._phase_ms)
        return timings, self._slowest_statement_site

    def set_write_lock(self, write_lock: threading.RLock) -> None:
        self._write_lock = write_lock
        self.set_authorizer(self._authorize_read)

    def _authorize_read(
        self, action: int, name: str | None, argument: str | None,
        database: str | None, source: str | None,
    ) -> int:
        """Refuse writes at prepare time. Never wait on a lock inside SQLite."""
        if action in _READ_ACTIONS:
            return sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_TRANSACTION:
            if name != "BEGIN" or _DEFERRED_BEGIN.fullmatch(self._pending_sql):
                return sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_PRAGMA and name:
            if name.lower() in _READ_PRAGMAS or (
                argument is None and name.lower() not in {"wal_checkpoint", "optimize", "incremental_vacuum"}
            ):
                return sqlite3.SQLITE_OK
        self._needs_writer = True
        # Python's legacy sqlite3 transaction handling skips implicit BEGIN
        # for DML introduced by WITH. Give it the same rollback as ordinary DML.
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
        started = time.perf_counter()
        self._write_lock.acquire()
        self._writer_lock_held = True
        self._write_lock_acquired_at = time.perf_counter()
        self._write_lock_wait_ms += (self._write_lock_acquired_at - started) * 1000.0
        self.set_authorizer(None)

    def _release_write_lock(self, *, closed: bool = False) -> None:
        if self._writer_lock_held:
            # Reinstalling the authorizer invalidates prepared statements, so
            # another transaction cannot reuse an already-authorized write.
            if not closed:
                self.set_authorizer(self._authorize_read)
            self._writer_lock_held = False
            self._write_lock_held_ms += (
                time.perf_counter() - self._write_lock_acquired_at
            ) * 1000.0
            assert self._write_lock is not None
            self._write_lock.release()

    def _execute(self, call: Any, sql: str, parameters: Any) -> sqlite3.Cursor:
        if self._writer_lock_held:
            return self._batch(call, sql, parameters)

        self._needs_writer = False
        self._pending_sql = sql
        try:
            return self._timed(call, sql, parameters)
        except sqlite3.DatabaseError as error:
            if not self._needs_writer or error.sqlite_errorcode != sqlite3.SQLITE_AUTH:
                raise
        finally:
            self._pending_sql = ""
        # The attempted prepare belongs to the same profiled SQL call.
        if self._profile_label:
            self._statement_calls -= 1
        return self._batch(call, sql, parameters, transaction=self._needs_transaction)

    def _batch(self, call: Any, *args: Any, transaction: bool = False) -> sqlite3.Cursor:
        # Batches can consume generators or commit earlier script statements.
        # Acquire up front so no part of a batch can ever be replayed.
        self._acquire_writer()
        try:
            if transaction and not self.in_transaction:
                sqlite3.Connection.execute(self, "BEGIN")
            return self._timed(call, *args)
        finally:
            # Scripts, pragmas, DDL, and SQL COMMIT/ROLLBACK can all finish
            # without a transaction. Re-arm before the next prepare.
            if not self.in_transaction:
                self._release_write_lock()

    def commit(self) -> None:
        super().commit()
        self._release_write_lock()

    def rollback(self) -> None:
        super().rollback()
        self._release_write_lock()

    def close(self) -> None:
        try:
            super().close()
        finally:
            self._release_write_lock(closed=True)


# The busy handler is installed by sqlite3.connect(timeout=...) in seconds.
# Keep the short telemetry/speech and EMA worker budgets. FULL is the deployed
# writer setting for main (NORMAL used to affect bootstrap connections alone).
_TIMEOUTS = {
    "jobs": 10.0, "recording_index": 10.0, "exports": 10.0, "face": 10.0,
    "volume_identity": 5.0, "speech": 2.0, "telemetry": 2.0, "ema": 2.0,
}


def _configure(connection: ClosingDatabaseConnection) -> None:
    try:
        sqlite3.Connection.execute(connection, "pragma foreign_keys=on")
        if connection.metrics_domain in {"speech", "telemetry"}:
            sqlite3.Connection.execute(connection, "pragma synchronous=normal")
        else:
            sqlite3.Connection.execute(connection, "pragma synchronous=full")
    except BaseException:
        connection.close()
        raise


def connect_database(
    path: str | Path, domain: str, *, uri: bool = False, timeout: float | None = None,
) -> ClosingDatabaseConnection:
    """Open a single-owner store. Main writes must use connect_main_database."""
    default_timeout = _TIMEOUTS[domain]
    connection = sqlite3.connect(
        path, uri=uri, timeout=default_timeout if timeout is None else timeout,
        factory=closing_connection_factory(domain),
    )
    _configure(connection)
    connection.row_factory = sqlite3.Row
    return connection


def connect_main_database(
    database_path: Path,
    *,
    timeout: float,
    write_lock: threading.RLock,
) -> MainDatabaseConnection:
    connection = sqlite3.connect(
        database_path,
        timeout=timeout,
        factory=MainDatabaseConnection,
    )
    _configure(connection)
    connection.set_write_lock(write_lock)
    return connection
