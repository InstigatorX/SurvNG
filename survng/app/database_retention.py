"""Age out database rows that no incident or retained evidence depends on.

Live scene discovery stores a sample and an immutable activity decision for
every analysed frame, including empty ones, and motion qualification stores
an audit per trigger. Recording and snapshot retention expire media but never
these rows, so the database grew without bound.

Rules, each rechecked inside the deleting transaction:

* Event-linked rows are never removed here; they follow their event.
* Unreferenced ``pending`` decisions (almost all empty discovery frames) age
  out after ``empty_discovery_hours``; unreferenced unsupported/incomplete
  decisions after ``activity_days``. Supported decisions are kept: admission
  may still consume them.
* Acquired samples age out on the same two schedules (empty live-discovery
  frames vs. everything else) once nothing links them: an event, an episode,
  a candidate job, or a retained decision.
* Acquired observations age out after ``activity_days`` once no sample and no
  scene observation links them.
* Finished candidate jobs that never admitted an event age out after
  ``activity_days``.
* Motion audits not linked to an incident age out after
  ``motion_audit_days``; their images (in a motion-sample or snapshot
  directory) are deleted with them when no other row names the file in
  either its relative or absolute spelling.

Acquisition images are registered in ``scene_snapshot_assets`` and keep
following snapshot retention, so removing their rows never orphans a file.
Scans read one page at a time and deletes commit in small batches, so memory
stays bounded and live writers interleave.
"""
from __future__ import annotations

import logging
import sqlite3
import threading
import time
from datetime import datetime, time as clock_time, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Any, Callable, Iterator, Literal, Sequence

from .config import DatabaseRetentionConfig
from .incident_utils import event_snapshot_path
from .main_database import SLOW_TRANSACTION_MS, MainDatabaseConnection
from .retention_metrics import DatabaseRetentionTiming

LOGGER = logging.getLogger(__name__)

STARTUP_DELAY_SECONDS = 600.0
# Re-read the wall clock at least this often while waiting, so a clock step
# (NTP sync after boot, host suspend) cannot delay the daily run by hours.
MAX_WAIT_SECONDS = 900.0
# A run_at this soon after a run (a catch-up or policy-change run just before
# it) is skipped, so the job does not run twice in a row.
MIN_RUN_GAP_SECONDS = 3600.0
BATCH_ROWS = 500
# Each sample also rechecks its links and deletes dependent rows under
# the shared writer. Bound that work separately from the other stages.
SAMPLE_BATCH_ROWS = 250
SCAN_ROWS = 5000
# Acquisition eligibility may probe several separate indexes per row.
# Release the read snapshot sooner on sparse, cold or heavily linked pages.
ACQUISITION_SCAN_ROWS = 1000
# The time index lacks both event links. Limit table visits even when an
# entire run of old audits is linked and none qualify for deletion.
MOTION_AUDIT_SCAN_ROWS = 500
BATCH_PAUSE_SECONDS = 0.05
# Deleting batches hold the shared writer that live incidents also need. A
# batch that held it longer than this halves the next one, down to
# MIN_BATCH_ROWS; one well under it doubles it back toward its stage's limit.
# After every batch the job yields the writer as long as it held it, up to
# MAX_YIELD_SECONDS.
WRITE_HOLD_TARGET_SECONDS = 0.25
# Half the target: a doubled batch then stays under it if hold time
# grows no faster than rows, so sizes do not flip back and forth.
WRITE_HOLD_GROW_BELOW = 0.5
MIN_BATCH_ROWS = 10
# A stage's first batch after a start. Rows with random ids sit on separate
# pages, so on a cold cache a full batch can hold the writer for seconds.
FIRST_BATCH_ROWS = 50
# The yield is capped: a hold dominated by a slow commit or by waiting for
# another writer says little about how long the next batch will hold.
MAX_YIELD_SECONDS = 0.5
# Count dependent rows too. This is a pacing estimate, not a WAL frame
# count: leave room for several index pages per change before 8192 frames.
CHECKPOINT_CHANGES = 2048
CHECKPOINT_WAIT_SECONDS = 2.0
STEPS = (
    "candidate_jobs",
    "activity_decisions",
    "acquired_samples",
    "acquired_observations",
    "motion_audits",
)
# Columns whose value keeps an image file alive. Audit images live in the
# motion-sample directory or, for most triggers, the snapshot directory, so
# every table that can name a snapshot must be listed here.
IMAGE_OWNERS = (
    ("motion_audits", "snapshot_path"),
    ("events", "snapshot_path"),
    ("incidents", "snapshot_path"),
    ("incident_observations", "snapshot_path"),
    ("event_source_observations", "snapshot_path"),
    ("scene_observations", "snapshot_path"),
    ("scene_evidence_images", "snapshot_path"),
    ("acquired_samples", "snapshot_path"),
    ("acquired_observations", "snapshot_path"),
    ("scene_snapshot_assets", "snapshot_path"),
    ("semantic_embeddings", "image_path"),
    ("semantic_projection_receipts", "image_path"),
)
# Directories an audit image may be removed from.
AUDIT_IMAGE_ROLES = ("motion_audits", "snapshots")
AUDIT_IMAGE_DIRECTORIES = ("motion_samples", "snapshots")
# Queued files whose references are checked together. A path has at most five
# spellings, so one group fits one ``IN`` list per owner table; several owner
# columns have no index, and a per-file check scanned them once per file.
DRAIN_BATCH_FILES = BATCH_ROWS // 5
# Why a queued motion-sample file could not be removed. The file and its claim
# stay queued for the next run.
MOTION_FILE_FAILURE_REASONS = (
    "outside_audit_location",
    "missing_unresolved",
    "volume_unavailable",
    "volume_unknown",
    "absent_unconfirmed",
    "permission_denied",
    "invalid_path",
    "os_error",
    "runtime_error",
)


def _failure_reason(error: Exception) -> str:
    if isinstance(error, PermissionError):
        return "permission_denied"
    if isinstance(error, ValueError):
        return "invalid_path"
    if isinstance(error, OSError):
        return "os_error"
    return "runtime_error"


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat()


def next_daily_run(now: float, run_at: str, tz: tzinfo | None = None) -> float:
    """Epoch of the first ``HH:MM`` wall-clock time in ``tz`` strictly after ``now``.

    ``tz=None`` uses the host's local time. On a daylight-saving change a
    time that does not exist resolves one hour later and a repeated time to
    its first occurrence, so the job runs once that day either way.
    """
    hour, minute = (int(part) for part in run_at.split(":"))
    today = datetime.fromtimestamp(now, tz).date()
    for offset in range(3):
        candidate = datetime.combine(
            today + timedelta(days=offset), clock_time(hour, minute), tzinfo=tz,
        ).timestamp()
        if candidate > now:
            return candidate
    raise AssertionError("no run time within three days")  # unreachable


def _chunks(items: Sequence[Any], size: int) -> Iterator[Sequence[Any]]:
    for offset in range(0, len(items), size):
        yield items[offset:offset + size]


def _marks(items: Sequence[Any]) -> str:
    return ",".join("?" for _ in items)


def _path_spellings(storage_dir: Path, raw: str) -> set[str]:
    """Every way a row may name this file: as stored, relative, absolute."""
    spellings = {raw}
    for root in dict.fromkeys((storage_dir, storage_dir.expanduser().resolve(strict=False))):
        path = Path(raw)
        absolute = path if path.is_absolute() else root / path
        spellings.add(str(absolute))
        try:
            spellings.add(str(absolute.relative_to(root)))
        except ValueError:
            pass
    return spellings


def _audit_image_location(storage_dir: Path, path: Path, media_storage: Any) -> bool:
    """True when ``path`` is in a directory audit images may be removed from."""
    if media_storage is None:
        resolved = path.resolve(strict=False)
        root = storage_dir.resolve(strict=False)
        for directory in AUDIT_IMAGE_DIRECTORIES:
            try:
                resolved.relative_to(root / directory)
            except ValueError:
                continue
            return True
        return False
    return any(
        media_storage.location_id_for(path, role=role) is not None
        for role in AUDIT_IMAGE_ROLES
    )


class _Stopped(Exception):
    """Shutdown requested mid-run; committed batches stay committed."""


class DatabaseRetention:
    """Daily background pruning of unreferenced working data."""

    def __init__(
        self,
        events: Any,
        config: Callable[[], DatabaseRetentionConfig],
        *,
        clock: Callable[[], float] = time.time,
        pause_seconds: float = BATCH_PAUSE_SECONDS,
        startup_delay_seconds: float = STARTUP_DELAY_SECONDS,
        tz: tzinfo | None = None,
        request_checkpoint: Callable[[], threading.Event | None] | None = None,
        checkpoint_timing: DatabaseRetentionTiming | None = None,
    ) -> None:
        self._events = events
        self._config = config
        self._clock = clock
        self._pause_seconds = pause_seconds
        self._request_checkpoint = request_checkpoint
        self._checkpoint_timing = checkpoint_timing or DatabaseRetentionTiming()
        self._changes_since_request = 0
        # Rows per deleting batch, by stage; adapts to how long batches hold the writer.
        self._batch_rows: dict[str, int] = {}
        self._startup_delay_seconds = startup_delay_seconds
        # ``run_at`` is read in this zone; None means the host's local time.
        self._tz = tz
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None
        self._status_lock = threading.Lock()
        self._running = False
        self._status: dict[str, Any] = {"runs": 0, "last_run": None, "next_run_at": None}
        # Queued motion-sample files that failed in the current run; reset by
        # each run_once.
        self._motion_failures: dict[str, tuple[str, str]] = {}

    # ------------------------------------------------------------- lifecycle
    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._loop, name="survng-database-retention", daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=30.0)
        self._thread = None

    def reschedule(self) -> None:
        """Re-plan after a config change: a policy change runs after the
        startup delay; a change of ``run_at`` alone moves the next run."""
        self._wake.set()

    def status(self) -> dict[str, Any]:
        config = self._config()
        with self._status_lock:
            return {
                "enabled": bool(config.enabled),
                "dry_run": bool(config.dry_run),
                "running": self._running,
                "current_checkpoint_timing": self._checkpoint_timing.snapshot(),
                "late_checkpoint": self._checkpoint_timing.late_pass(),
                "policy": {
                    "empty_discovery_hours": float(config.empty_discovery_hours),
                    "activity_days": int(config.activity_days),
                    "motion_audit_days": int(config.motion_audit_days),
                    "interval_hours": float(config.interval_hours),
                    "run_at": str(config.run_at),
                },
                **dict(self._status),
            }

    def _policy(self) -> dict[str, Any]:
        """The pruning policy apart from when it runs."""
        return self._config().model_dump(exclude={"run_at"})

    def _loop(self) -> None:
        due = self._first_due()
        policy = self._policy()
        # The loop's own last run, so a new run_at just after it is skipped.
        last_run_end: float | None = None
        while True:
            with self._status_lock:
                self._status["next_run_at"] = _iso(due)
            woken = self._wake.wait(min(max(0.0, due - self._clock()), MAX_WAIT_SECONDS))
            self._wake.clear()
            if self._stop.is_set():
                return
            if woken:
                current = self._policy()
                if current != policy:
                    # A policy change (such as leaving dry run) runs soon.
                    policy = current
                    due = self._clock() + self._startup_delay_seconds
                else:
                    # Only run_at changed: keep to the new time instead of
                    # running at a busy time of day.
                    # A catch-up or policy run already due soon is kept.
                    now = self._clock()
                    earliest = now if last_run_end is None else max(now, last_run_end + MIN_RUN_GAP_SECONDS)
                    scheduled = next_daily_run(earliest, self._config().run_at, self._tz)
                    due = min(due, scheduled) if due - now <= self._startup_delay_seconds else scheduled
                continue
            if self._clock() < due:
                continue
            if self._config().enabled:
                try:
                    self.run_once(honor_config=True)
                except Exception as error:  # keep the loop alive; report it
                    LOGGER.exception("database retention run failed")
                    with self._status_lock:
                        self._running = False
                        self._status["last_error"] = type(error).__name__
            last_run_end = self._clock()
            due = next_daily_run(last_run_end + MIN_RUN_GAP_SECONDS, self._config().run_at, self._tz)

    def _first_due(self) -> float:
        """Next ``run_at``, or a catch-up run soon if the last one is overdue.

        Restarts do not start a run by themselves: only a missing or stale
        completed-run record does (the service was down at ``run_at``).
        """
        now = self._clock()
        config = self._config()
        scheduled = next_daily_run(now, config.run_at, self._tz)
        try:
            last = self._last_completed_run()
        except sqlite3.Error as error:
            LOGGER.warning(
                "database retention could not read its last run (%s); catching up",
                type(error).__name__,
            )
            last = None
        if last is None or now - last >= float(config.interval_hours) * 3600.0:
            return min(scheduled, now + self._startup_delay_seconds)
        return scheduled

    def _ensure_run_state(self, conn: sqlite3.Connection) -> None:
        conn.execute(
            "create table if not exists database_retention_runs ("
            "id integer primary key check (id = 1), last_completed_epoch real not null)"
        )

    def _last_completed_run(self) -> float | None:
        with self._events._connect() as conn:
            if conn.execute(
                "select 1 from sqlite_master where type = 'table' and name = 'database_retention_runs'"
            ).fetchone() is None:
                return None  # no run has completed with this build yet
            row = conn.execute(
                "select last_completed_epoch from database_retention_runs where id = 1"
            ).fetchone()
        return None if row is None else float(row[0])

    def _record_completed_run(self, started_epoch: float) -> None:
        with self._events._lock, self._events._connect() as conn:
            conn.execute("begin immediate")
            self._ensure_run_state(conn)
            conn.execute(
                "insert into database_retention_runs(id, last_completed_epoch) values (1, ?) "
                "on conflict(id) do update set last_completed_epoch = excluded.last_completed_epoch",
                (started_epoch,),
            )

    # ------------------------------------------------------------------ run
    def run_once(self, *, dry_run: bool | None = None, honor_config: bool = False) -> dict[str, Any]:
        config = self._config()
        dry = bool(config.dry_run if dry_run is None else dry_run)
        self._honor_config = honor_config
        self._changes_since_request = 0
        now = self._clock()
        cutoffs = {
            "empty": now - float(config.empty_discovery_hours) * 3600.0,
            "activity": now - float(config.activity_days) * 86400.0,
            "audit": now - float(config.motion_audit_days) * 86400.0,
        }
        started = time.monotonic()
        with self._status_lock:
            self._checkpoint_timing.start_run()
            self._running = True
        result: dict[str, Any] = {
            "started_at": _iso(now),
            "dry_run": dry,
            "steps": {name: {"eligible": 0, "deleted": 0} for name in STEPS},
            "motion_sample_files_deleted": 0,
            "motion_sample_files_missing": 0,
            "motion_sample_files_failed": 0,
            "motion_sample_file_failures": {},
        }
        # Files that failed this run, with the reason and error text. Later
        # drains in the same run skip them, so each is checked and counted
        # once; the next run retries them.
        self._motion_failures = {}
        steps = result["steps"]
        try:
            self._ensure_deletion_work()
            if not dry:
                self._drain_motion_deletions(result)
            self._candidate_jobs(steps["candidate_jobs"], cutoffs, dry)
            referenced = self._referenced_decisions()
            self._activity_decisions(steps["activity_decisions"], cutoffs, referenced, dry)
            self._acquired_samples(steps["acquired_samples"], cutoffs, dry)
            self._acquired_observations(steps["acquired_observations"], cutoffs, dry)
            self._motion_audits(result, cutoffs, dry)
        except _Stopped:
            result["interrupted"] = True
        finally:
            result["duration_seconds"] = round(time.monotonic() - started, 1)
            with self._status_lock:
                result["checkpoint_timing"] = self._checkpoint_timing.snapshot(finish=True)
                self._running = False
                self._status["runs"] = int(self._status.get("runs") or 0) + 1
                self._status["last_run"] = result
                self._status.pop("last_error", None)
            self._log_motion_failures()
        if not result.get("interrupted"):
            # Startup uses this to tell a missed daily run from a recent one.
            # The run itself succeeded: a busy database here costs at most an
            # extra catch-up run after the next restart, not a failed run.
            try:
                self._record_completed_run(now)
            except sqlite3.Error as error:
                LOGGER.warning(
                    "database retention could not record its completed run (%s)", type(error).__name__,
                )
        LOGGER.info(
            "database retention %s: %s", "dry run" if dry else "run", result["steps"],
        )
        return result

    # ---------------------------------------------------------------- rules
    @staticmethod
    def _decision_expires(verdict: str, created: float, cutoffs: dict[str, float]) -> bool:
        if verdict == "pending":
            return created < cutoffs["empty"]
        if verdict in {"unsupported", "incomplete"}:
            return created < cutoffs["activity"]
        return False

    # ---------------------------------------------------------------- steps
    def _candidate_jobs(self, step: dict[str, int], cutoffs: dict[str, float], dry: bool) -> None:
        due = (
            "state in ('complete','incomplete') and updated_at < ? and not exists("
            "select 1 from scene_candidate_admissions a where a.candidate_id=scene_candidate_jobs.id)"
        )
        cutoff = cutoffs["activity"]

        def delete(conn: sqlite3.Connection, batch: Sequence[str]) -> int:
            final = [str(row[0]) for row in conn.execute(
                f"select id from scene_candidate_jobs where id in ({_marks(batch)}) and {due}",
                (*batch, cutoff),
            )]
            if not final:
                return 0
            conn.execute(
                f"delete from scene_candidate_seeds where candidate_id in ({_marks(final)})", final,
            )
            return conn.execute(
                f"delete from scene_candidate_jobs where id in ({_marks(final)})", final,
            ).rowcount

        # Small table (tens of thousands): one keyed page loop is enough.
        last_id = ""
        while True:
            self._check_stop()
            with self._events._connect() as conn:
                rows = conn.execute(
                    f"select id from scene_candidate_jobs where id > ? and {due} order by id limit ?",
                    (last_id, cutoff, SCAN_ROWS),
                ).fetchall()
            if not rows:
                return
            last_id = str(rows[-1][0])
            ids = [str(row[0]) for row in rows]
            step["eligible"] += len(ids)
            if not dry:
                self._write_batches("candidate_jobs", step, ids, BATCH_ROWS, delete, durable=False)

    def _referenced_decisions(self) -> set[str]:
        """Preselect decisions already named by an event or candidate."""
        # The set already deduplicates. Avoid also building a SQLite temp tree.
        with self._events._connect() as conn:
            return {str(row[0]) for row in conn.execute(
                "select decision_id from scene_event_establishment "
                "union all select decision_id from scene_candidate_admissions "
                "union all select decision_id from scene_candidate_jobs where decision_id is not null"
            )}

    def _activity_decisions(
        self, step: dict[str, int], cutoffs: dict[str, float], referenced: set[str], dry: bool,
    ) -> None:
        recheck = (
            "verdict in ('pending','unsupported','incomplete') and not exists("
            "select 1 from scene_activity_admissions a where a.decision_id=scene_activity_decisions.id) "
            "and not exists(select 1 from scene_candidate_jobs j where j.decision_id=scene_activity_decisions.id)"
        )
        newest = max(cutoffs["empty"], cutoffs["activity"])

        def warm(conn: MainDatabaseConnection, batch: Sequence[str]) -> None:
            conn.execute(
                "select count(*) from scene_activity_decisions d "
                "join scene_decision_samples s on s.decision_id=d.id "
                f"join scene_decision_samples r on r.sample_id=s.sample_id where d.id in ({_marks(batch)})", batch,
            ).fetchone()

        last_rowid = 0
        # Decisions are appended in time order: page by rowid and stop at the
        # newest cutoff. Establishment and candidate admissions also hold
        # foreign keys. Candidate jobs have no such constraint, so recheck
        # their current decision inside the deleting transaction.
        while True:
            self._check_stop()
            with self._events._connect() as conn:
                rows = conn.execute(
                    "select rowid, id, verdict, created_at from scene_activity_decisions "
                    "where rowid > ? order by rowid limit ?",
                    (last_rowid, SCAN_ROWS),
                ).fetchall()
            if not rows:
                return
            last_rowid = int(rows[-1][0])
            ids = [
                str(row[1]) for row in rows
                if self._decision_expires(str(row[2]), float(row[3]), cutoffs)
                and str(row[1]) not in referenced
            ]
            step["eligible"] += len(ids)
            if not dry:
                self._write_batches("activity_decisions", step, ids, BATCH_ROWS, lambda conn, batch: conn.execute(
                    f"delete from scene_activity_decisions where id in ({_marks(batch)}) "
                    f"and {recheck}",
                    batch,
                ).rowcount, durable=False, warm=warm)
            if float(rows[-1][3]) >= newest:
                return

    def _acquisition_cameras(
        self, table: Literal["acquired_samples", "acquired_observations"],
    ) -> list[str]:
        # Seek to each new camera prefix in the time index. DISTINCT walks
        # every retained row without statistics. Include retired cameras in one snapshot.
        cameras = []
        with self._events._connect() as conn:
            conn.execute("begin")
            key = conn.execute(f"select min(camera_id) from {table}").fetchone()[0]
            while key is not None:
                self._check_stop()
                cameras.append(str(key))
                key = conn.execute(
                    f"select min(camera_id) from {table} where camera_id > ?", (key,),
                ).fetchone()[0]
        return cameras

    def _acquired_samples(
        self, step: dict[str, int], cutoffs: dict[str, float], dry: bool,
    ) -> None:
        unlinked = (
            "not exists(select 1 from scene_decision_samples d where d.sample_id=s.id) "
            "and not exists(select 1 from acquired_sample_events e where e.sample_id=s.id) "
            "and not exists(select 1 from acquired_sample_episodes p where p.sample_id=s.id) "
            "and not exists(select 1 from scene_candidate_seeds c where c.sample_id=s.id)"
        )
        empty = "not exists(select 1 from acquired_sample_observations o where o.sample_id=s.id)"
        # Empty live-discovery frames expire on the short schedule, everything
        # else on the activity schedule.
        due = (
            f"(s.captured_epoch < ? or (s.captured_epoch < ? and s.source='live_discovery' "
            f"and s.status='complete' and {empty}))"
        )
        due_args = (cutoffs["activity"], cutoffs["empty"])
        newest = max(cutoffs["empty"], cutoffs["activity"])

        def delete_sample_batch(conn: MainDatabaseConnection, batch: Sequence[str]) -> int:
            conn.profile_phases(
                "sample_recheck_ms", "delete_measurements_ms",
                "delete_sample_observations_ms", "delete_samples_ms",
            )
            with conn.time_phase("sample_recheck_ms"):
                final = [str(row[0]) for row in conn.execute(
                    f"select s.id from acquired_samples s where s.id in ({_marks(batch)}) "
                    f"and {due} and {unlinked}",
                    (*batch, *due_args),
                )]
            if not final:
                return 0
            marks = _marks(final)
            with conn.time_phase("delete_measurements_ms"):
                conn.execute(f"delete from scene_activity_measurements where sample_id in ({marks})", final)
            with conn.time_phase("delete_sample_observations_ms"):
                conn.execute(f"delete from acquired_sample_observations where sample_id in ({marks})", final)
            with conn.time_phase("delete_samples_ms"):
                return conn.execute(f"delete from acquired_samples where id in ({marks})", final).rowcount

        def warm(conn: MainDatabaseConnection, batch: Sequence[str]) -> None:
            conn.execute(
                f"select count(*) from acquired_samples s where s.id in ({_marks(batch)}) and {due} and {unlinked}",
                (*batch, *due_args),
            ).fetchone()
            conn.execute(
                "select count(*) from acquired_sample_observations a join acquired_sample_observations b "
                f"on b.observation_id=a.observation_id where a.sample_id in ({_marks(batch)})", batch,
            ).fetchone()

        # Use row-value cursors matching the time/id indexes here and below.
        # An equivalent OR predicate with bound parameters can rescan every
        # preceding page when a dry run or retained links keep the rows.
        page_size = min(SCAN_ROWS, ACQUISITION_SCAN_ROWS)
        cameras = self._acquisition_cameras("acquired_samples")
        for camera_id in cameras:
            last_epoch, last_id = -1.0, ""
            while True:
                self._check_stop()
                with self._events._connect() as conn:
                    rows = conn.execute(
                        # SQLite evaluates both sides of a projected AND. A
                        # CASE guard stops at the first retained link without
                        # dropping the row needed to advance the page cursor.
                        f"select s.id, s.captured_epoch, case when {unlinked} and {due} "
                        "then 1 else 0 end as prunable "
                        "from acquired_samples s where s.camera_id=? and s.captured_epoch < ? "
                        "and (s.captured_epoch, s.id) > (?, ?) "
                        "order by s.captured_epoch, s.id limit ?",
                        (*due_args, camera_id, newest, last_epoch, last_id, page_size),
                    ).fetchall()
                if not rows:
                    break
                last_epoch, last_id = float(rows[-1][1]), str(rows[-1][0])
                ids = [str(row[0]) for row in rows if row[2]]
                step["eligible"] += len(ids)
                if not dry:
                    self._write_batches("acquired_samples", step, ids, min(SAMPLE_BATCH_ROWS, BATCH_ROWS),
                                        delete_sample_batch, durable=False, warm=warm)

    def _acquired_observations(
        self, step: dict[str, int], cutoffs: dict[str, float], dry: bool,
    ) -> None:
        unlinked = (
            "not exists(select 1 from acquired_sample_observations a where a.observation_id=o.id) "
            "and not exists(select 1 from scene_observations s where s.source_observation_id=o.id)"
        )
        cutoff = cutoffs["activity"]

        def warm(conn: MainDatabaseConnection, batch: Sequence[str]) -> None:
            conn.execute(
                f"select count(*) from acquired_observations o where o.id in ({_marks(batch)}) "
                f"and o.captured_epoch < ? and {unlinked}", (*batch, cutoff),
            ).fetchone()

        page_size = min(SCAN_ROWS, ACQUISITION_SCAN_ROWS)
        cameras = self._acquisition_cameras("acquired_observations")
        # In a dry run, samples are not removed, so observations they still
        # link are not counted here; a real run frees those in the same pass.
        for camera_id in cameras:
            last_epoch, last_id = -1.0, ""
            while True:
                self._check_stop()
                with self._events._connect() as conn:
                    rows = conn.execute(
                        f"select o.id, o.captured_epoch, case when {unlinked} then 1 else 0 end as prunable "
                        "from acquired_observations o where o.camera_id=? and o.captured_epoch < ? "
                        "and (o.captured_epoch, o.id) > (?, ?) "
                        "order by o.captured_epoch, o.id limit ?",
                        (camera_id, cutoff, last_epoch, last_id, page_size),
                    ).fetchall()
                if not rows:
                    break
                last_epoch, last_id = float(rows[-1][1]), str(rows[-1][0])
                ids = [str(row[0]) for row in rows if row[2]]
                step["eligible"] += len(ids)
                if not dry:
                    self._write_batches("acquired_observations", step, ids, BATCH_ROWS, lambda conn, batch: conn.execute(
                        f"delete from acquired_observations as o where o.id in ({_marks(batch)}) "
                        f"and o.captured_epoch < ? and {unlinked}",
                        (*batch, cutoff),
                    ).rowcount, durable=False, warm=warm)

    def _motion_audits(self, result: dict[str, Any], cutoffs: dict[str, float], dry: bool) -> None:
        step = result["steps"]["motion_audits"]
        cutoff = _iso(cutoffs["audit"])
        unlinked = "coalesce(event_id,0)=0 and coalesce(related_event_id,0)=0"
        select = (
            f"select id, created_at, case when {unlinked} then 1 else 0 end as prunable "
            "from motion_audits indexed by idx_motion_audits_created_at "
        )
        page_size = min(SCAN_ROWS, MOTION_AUDIT_SCAN_ROWS)
        pending: list[int] = []
        last_created, last_id = "", 0
        while True:
            self._check_stop()
            with self._events._connect() as conn:
                # SQLite may seek only by timestamp for a tuple comparison
                # with an INTEGER PRIMARY KEY, rescanning a large tie on every
                # page. Finish the tie by ID, then fill from strictly later
                # timestamps in the same read snapshot. Pin the composite index
                # for the tie so ANALYZE cannot turn it into a rowid-only scan.
                conn.execute("begin")
                rows = conn.execute(
                    f"{select}where created_at = ? and id > ? and created_at < ? "
                    "order by created_at, id limit ?",
                    (last_created, last_id, cutoff, page_size),
                ).fetchall()
                if len(rows) < page_size:
                    rows.extend(conn.execute(
                        f"{select}where created_at > ? and created_at < ? "
                        "order by created_at, id limit ?",
                        (last_created, cutoff, page_size - len(rows)),
                    ).fetchall())
            if rows:
                last_created, last_id = str(rows[-1][1]), int(rows[-1][0])
                eligible = [int(row[0]) for row in rows if row[2]]
                step["eligible"] += len(eligible)
                if dry:
                    continue
                # Keep the original deletion groups. Flushing every sparse
                # page would repeatedly drain the queue for just a few files.
                pending.extend(eligible)
                if len(pending) < SCAN_ROWS:
                    continue
            elif not pending:
                return
            ids, pending = pending[:SCAN_ROWS], pending[SCAN_ROWS:]
            for group in _chunks(ids, BATCH_ROWS):

                def delete(conn: sqlite3.Connection, batch: Sequence[int]) -> int:
                    marks = _marks(batch)
                    owned = [str(row[0]) for row in conn.execute(
                        f"select snapshot_path from motion_audits where id in ({marks}) "
                        f"and created_at < ? and {unlinked} and snapshot_path != ''",
                        (*batch, cutoff),
                    )]
                    claimed_at = _iso(self._clock())
                    conn.execute(
                        "create table if not exists media_deletion_work ("
                        "path text primary key, role text not null, created_at text not null)"
                    )
                    for raw in dict.fromkeys(owned):
                        conn.execute(
                            "insert or ignore into media_deletion_work (path, role, created_at) "
                            "values (?, 'motion_audit', ?)",
                            (raw, claimed_at),
                        )
                        conn.execute(
                            "insert or ignore into media_deletion_claims (path, role, claimed_at) "
                            "values (?, 'motion_audit', ?)",
                            (raw, claimed_at),
                        )
                    return conn.execute(
                        f"delete from motion_audits where id in ({marks}) "
                        f"and created_at < ? and {unlinked}",
                        (*batch, cutoff),
                    ).rowcount

                # The group's files are drained together once its rows are gone.
                self._write_batches("motion_audits", step, group, BATCH_ROWS, delete)
                self._drain_motion_deletions(result)
            if not rows:
                return

    # -------------------------------------------------------------- helpers
    def _ensure_deletion_work(self) -> None:
        with self._events._connect() as conn:
            conn.execute(
                "create table if not exists media_deletion_work ("
                "path text primary key, role text not null, created_at text not null)"
            )

    def _motion_verdict(self, path: Path) -> str:
        return self._events._snapshot_gate().verdict(path)

    def _release_motion_work(self, raw: str) -> None:
        with self._events._lock, self._events._connect() as conn:
            conn.execute("begin immediate")
            conn.execute(
                "delete from media_deletion_work where path = ? and role = 'motion_audit'",
                (raw,),
            )
            conn.execute(
                "delete from media_deletion_claims where path = ? and role = 'motion_audit'",
                (raw,),
            )

    def _drain_motion_deletions(self, result: dict[str, Any]) -> None:
        """Unlink files whose audit row is already gone, while the claim is held.

        The claim is inserted in the same transaction as the row delete. Writers
        that consult media_deletion_claims cannot adopt the path between the
        owner check and unlink. Unavailable storage leaves both rows in place.

        References are checked for a group of files at a time, once before the
        volume checks and again just before unlinking; a file named by any row
        at either check is released without being removed. A file that fails
        is skipped by later drains in the same run.
        """
        self._ensure_deletion_work()
        with self._events._connect() as conn:
            queued = [
                str(row[0])
                for row in conn.execute(
                    "select path from media_deletion_work where role = 'motion_audit'"
                )
            ]
        queued = [raw for raw in queued if raw not in self._motion_failures]
        if not queued:
            return
        storage_dir = Path(self._events.storage_dir)
        media_storage = getattr(self._events, "media_storage", None)
        for group in _chunks(queued, DRAIN_BATCH_FILES):
            spellings = {raw: _path_spellings(storage_dir, raw) for raw in group}
            named = self._named_image_paths(set().union(*spellings.values()))
            removable: list[tuple[str, Path, str]] = []
            for raw in group:
                if spellings[raw] & named:
                    self._release_motion_work(raw)
                    continue
                path: Path | None = None
                try:
                    # The volume check below decides presence, so a file that
                    # is already gone still resolves and can be confirmed absent.
                    path = event_snapshot_path(
                        storage_dir, {"snapshot_path": raw}, media_storage, require_file=False,
                    )
                    if not _audit_image_location(storage_dir, path, media_storage):
                        self._motion_failed(result, raw, "outside_audit_location", str(path))
                        continue
                    verdict = self._motion_verdict(path)
                except FileNotFoundError:
                    if path is None:
                        self._motion_failed(
                            result, raw, "missing_unresolved",
                            "the stored path could not be resolved to a file",
                        )
                        continue
                    if self._motion_verdict(path) != "confirmed_absent":
                        self._motion_failed(
                            result, raw, "absent_unconfirmed",
                            f"{path} vanished but its volume could not confirm the absence",
                        )
                        continue
                    verdict = "confirmed_absent"
                except (OSError, RuntimeError, ValueError) as error:
                    self._motion_failed(
                        result, raw, _failure_reason(error), f"{type(error).__name__}: {error}",
                    )
                    continue
                if verdict not in {"present", "confirmed_absent"}:
                    reason = "volume_unknown" if verdict == "unknown" else "volume_unavailable"
                    self._motion_failed(result, raw, reason, f"verdict {verdict} for {path}")
                    continue
                removable.append((raw, path, verdict))
            if not removable:
                continue
            # Recheck immediately before unlinking: a row may have named one
            # of these files while the volume checks ran. Unlink the whole
            # group before any release transaction so no database work widens
            # the gap between this check and each unlink. Each unlink follows
            # its own final volume check, which reads only the filesystem and
            # the identity store, so a volume swapped in since the first check
            # is never written to. Work left by a crash in between is released
            # next run once the volume confirms the file is gone.
            named = self._named_image_paths(
                set().union(*(spellings[raw] for raw, _path, _verdict in removable))
            )
            settled: list[tuple[str, Path, str]] = []
            for raw, path, verdict in removable:
                if spellings[raw] & named:
                    settled.append((raw, path, "named"))
                    continue
                try:
                    if verdict == "present":
                        verdict = self._motion_verdict(path)
                        if verdict not in {"present", "confirmed_absent"}:
                            self._motion_failed(
                                result, raw,
                                "volume_unknown" if verdict == "unknown" else "volume_unavailable",
                                f"verdict {verdict} for {path} just before unlinking",
                            )
                            continue
                    if verdict == "present":
                        self._events._snapshot_gate().unlink(path)
                except FileNotFoundError:
                    verdict = "vanished"
                except (OSError, RuntimeError, ValueError) as error:
                    self._motion_failed(
                        result, raw, _failure_reason(error), f"{type(error).__name__}: {error}",
                    )
                    continue
                settled.append((raw, path, verdict))
            for raw, path, outcome in settled:
                if outcome == "vanished":
                    if self._motion_verdict(path) != "confirmed_absent":
                        self._motion_failed(
                            result, raw, "absent_unconfirmed",
                            f"{path} vanished but its volume could not confirm the absence",
                        )
                        continue
                    outcome = "confirmed_absent"
                self._release_motion_work(raw)
                if outcome == "present":
                    result["motion_sample_files_deleted"] += 1
                elif outcome == "confirmed_absent":
                    result["motion_sample_files_missing"] += 1

    def _motion_failed(self, result: dict[str, Any], raw: str, reason: str, detail: str) -> None:
        """Count a file that stays queued, once per run, and keep why for the log."""
        self._motion_failures[raw] = (reason, detail)
        result["motion_sample_files_failed"] += 1
        reasons = result.setdefault("motion_sample_file_failures", {})
        reasons[reason] = int(reasons.get(reason, 0)) + 1

    def _log_motion_failures(self) -> None:
        """Report this run's queued files that could not be removed, once per run."""
        failures = self._motion_failures
        if not failures:
            return
        by_reason: dict[str, list[str]] = {}
        for raw, (reason, detail) in failures.items():
            by_reason.setdefault(reason, []).append(f"{raw} ({detail})")
        LOGGER.warning(
            "database retention could not remove %d queued motion-sample files; "
            "they stay queued for the next run: %s",
            len(failures),
            "; ".join(
                f"{reason}={len(items)}, e.g. {items[0]}"
                for reason, items in sorted(by_reason.items())
            ),
        )

    def _named_image_paths(self, values: set[str]) -> set[str]:
        """The subset of ``values`` that any image-owning row still names."""
        named: set[str] = set()
        ordered = sorted(values)
        with self._events._connect() as conn:
            # A reference may move between owners in a single commit. Each
            # pass needs a consistent view, independent of the volume checks.
            conn.execute("begin")
            for table, column in IMAGE_OWNERS:
                columns = {str(row[1]) for row in conn.execute(f"pragma table_info('{table}')")}
                if column not in columns:
                    continue
                ranges = ("",)
                if table == "semantic_embeddings" and "observation_id" in columns:
                    keys = [row[2] for row in conn.execute("pragma index_info('idx_semantic_observation')")]
                    if keys[:2] == ["observation_id", "image_path"]:
                        # Event covers have no observation. Seek their paths
                        # directly instead of scanning that entire prefix.
                        # Include all other keys, also on nullable older stores.
                        ranges = (" = ''", " > ''", " < ''", " is null")
                # ``!= ''`` lets partial snapshot indexes serve the lookup.
                for chunk in _chunks(ordered, BATCH_ROWS):
                    query = (
                        f"select {column} from {table} where {column} != '' "
                        f"and {column} in ({_marks(chunk)})"
                    )
                    for bound in ranges:
                        clause = f" and observation_id{bound}" if bound else ""
                        named.update(str(row[0]) for row in conn.execute(query + clause, tuple(chunk)))
        return named

    def _write_batches(
        self,
        stage: str,
        step: dict[str, int],
        ids: Sequence[Any],
        limit: int,
        operation: Callable[[MainDatabaseConnection, Sequence[Any]], int],
        *,
        durable: bool = True,
        warm: Callable[[MainDatabaseConnection, Sequence[Any]], None] | None = None,
    ) -> None:
        """Delete ``ids`` in batches sized to keep each writer hold short.

        ``warm`` reads the pages a batch will change before the writer is
        taken, so the delete does not wait for the disk while holding it.
        """
        key = stage
        offset = 0
        while offset < len(ids):
            rows = min(limit, self._batch_rows.get(key, FIRST_BATCH_ROWS))
            batch = ids[offset:offset + rows]
            offset += len(batch)
            if warm is not None:
                self._check_stop()
                with self._events._connect() as conn:
                    warm(conn, batch)
            held = self._write(step, lambda conn, batch=batch: operation(conn, batch), durable=durable, stage=stage)
            if held > WRITE_HOLD_TARGET_SECONDS:
                rows = max(MIN_BATCH_ROWS, rows // 2)
            elif held < WRITE_HOLD_TARGET_SECONDS * WRITE_HOLD_GROW_BELOW:
                rows = min(limit, rows * 2)
            self._batch_rows[key] = rows

    def _write(
        self, step: dict[str, int], operation: Callable[[MainDatabaseConnection], int], *, durable: bool = True,
        stage: str = "",
    ) -> float:
        """Run one deleting transaction; returns how long it held the writer.

        NORMAL avoids the usual commit sync but can still checkpoint. A power
        cut can bring deleted rows back for the next run. Rows that decide
        whether a file is deleted must stay durable.
        """
        self._check_stop()
        held = 0.0
        try:
            with self._events._lock:
                started = time.monotonic()
                try:
                    with self._events._connect() as conn:
                        if not durable:
                            conn.execute("pragma synchronous=normal")
                        conn.execute("begin immediate")
                        deleted = max(0, int(operation(conn) or 0))
                        changes = conn.total_changes
                finally:
                    held = time.monotonic() - started
        except sqlite3.IntegrityError:
            # A row gained a foreign-key reference after it was selected;
            # skip this batch, the next run reconsiders it.
            step["skipped_batches"] = int(step.get("skipped_batches", 0)) + 1
        else:
            step["deleted"] += deleted
            self._changes_since_request += changes
            if stage:
                self._checkpoint_timing.batch(
                    stage, changes, self._changes_since_request, conn._commit_ms,
                    conn._write_lock_held_ms, conn._statements_ms, SLOW_TRANSACTION_MS,
                )
        # Yield the writer as long as it was held (capped), so live work
        # waiting behind the job gets its turn.
        pause = max(self._pause_seconds, min(held, MAX_YIELD_SECONDS)) if self._pause_seconds else 0.0
        if pause:
            self._stop.wait(pause)
        if self._changes_since_request >= CHECKPOINT_CHANGES:
            self._checkpoint_between_batches()
        return held

    def _checkpoint_between_batches(self) -> None:
        """Let the worker catch up outside both locks and the batch sizing timer."""
        if self._request_checkpoint is None:
            return
        self._check_stop()
        done = self._request_checkpoint()
        if done is None:
            self._checkpoint_timing.request("declined", 0.0)
            return  # Worker unavailable or backing off. Retry after the next batch.
        self._changes_since_request = 0
        started = time.monotonic()
        deadline = started + CHECKPOINT_WAIT_SECONDS
        outcome = "interrupted"
        try:
            while not done.is_set():
                self._check_stop()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    outcome = "timeout"
                    return
                done.wait(min(remaining, 0.1))
            outcome = "signalled"
        finally:
            self._checkpoint_timing.request(outcome, started, done)

    def _check_stop(self) -> None:
        if self._stop.is_set():
            raise _Stopped()
        if getattr(self, "_honor_config", False) and not self._config().enabled:
            raise _Stopped()
