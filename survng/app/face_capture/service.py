"""Background face capture: one recorded person event at a time, after the fact.

Runs only while ``detector.face_capture_enabled`` is on. It picks recent
recorded person events that have not been captured (newest first), waits until
their recordings have settled, and runs the two-pass capture with the isolated
inference workers at enrichment priority, so incident inference goes first: a
frame waits for capacity without submitting repeated requests. A failed event is
retried a few times, then left. Faces of events that retention
has removed are forgotten periodically.
"""
from __future__ import annotations

import logging
import sqlite3
import threading
import time
import urllib.parse
from collections.abc import Callable, Iterable, Iterator
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from itertools import batched
from pathlib import Path
from typing import Any

from . import pipeline
from .events import iter_person_events, person_events, plan_offsets, same_visit_events, stored_people
from .pipeline import (
    MAX_WINDOW_SECONDS,
    CaptureCancelled,
    CaptureProgress,
    CaptureSettings,
    capture_event,
    rows_for_window,
    event_window,
    main_stream_source,
    sub_stream_source,
)
from .groups import FaceGroups
from .store import CAPTURE_VERSION, ClosingConnection, FaceCaptureStore, SeedConflict

LOGGER = logging.getLogger(__name__)
# How often a capture pass looks for names queued elsewhere.
SYNC_CHECK_SECONDS = 60.0
# A moment this close to one another event of the visit decoded covers it.
COVER_TOLERANCE_SECONDS = 0.25

IDLE_SECONDS = 30.0
BETWEEN_EVENTS_SECONDS = 1.0
# One shared admission budget for both passes and all models in an event.
CAPTURE_WAIT_SECONDS = 60.0
# Include the active event. Keep the original two-event JPEG ceiling by
# reserving one full budget for the active event before starting any work.
MAX_CHECKPOINTS = 4
# Recordings of the event window are finalised and indexed by then.
SETTLE_SECONDS = 90.0
# A recording segment is indexed only once it closes: the event window (up to
# 30 s) plus one segment plus indexing slack must have passed.
SETTLE_SLACK_SECONDS = 60.0
MAX_ATTEMPTS = 3
CANDIDATE_BATCH = 200
# While a seed runs, every this-many-th capture is one of its events.
SEED_EVERY = 4
# After a full scan finds nothing to do, passes only look at newer events,
# with a full rescan this often (retries, capture version changes).
FULL_SCAN_SECONDS = 3600.0
PRUNE_INTERVAL_SECONDS = 6 * 3600.0
CROP_RETRY_SECONDS = 60.0
ERROR_LOG_INTERVAL_SECONDS = 300.0
# How long the People page's count of waiting events is reused: it polls.
BACKLOG_SECONDS = 60.0
# A deferred event (inference shed, worker timed out or unavailable) waits
# this long, doubling per deferral, so one event cannot hold the queue.
DEFER_BASE_SECONDS = IDLE_SECONDS
DEFER_MAX_SECONDS = 3600.0
MAX_TRACKED_DEFERRALS = 10_000
# An event whose inference keeps failing (a face-worker timeout restarts the
# worker recognition shares) counts as a failed attempt after this many
# deferrals in a row, about an hour of backoff. Shedding for incident work,
# preemption and capture models that did not load are not counted.
MAX_CONSECUTIVE_DEFERRALS = 8
# A failed event waits this long before its next attempt, so a passing cause
# (a segment not indexed yet, a decoder timing out under load) does not use
# up every attempt within a minute.
FAILURE_RETRY_SECONDS = 600.0


@dataclass
class _PausedCapture:
    inputs: tuple[Any, ...]
    progress: CaptureProgress
    seed_id: int | None


class FaceCaptureService:
    def __init__(
        self,
        *,
        config: Callable[[], Any],
        events_db_path: Path,
        inference: Callable[[], Any],
        recording_rows: Callable[..., list[dict[str, Any]]],
        recording_time_uncertain: Callable[[Path], bool] = lambda _: False,
        on_identities: Callable[[int, str, float], None] | None = None,
        on_sync_queued: Callable[[], None] | None = None,
    ) -> None:
        self._config = config
        # Told (event id, camera, event time) once an event's faces are
        # grouped, so names reach incidents and scene identities.
        self._on_identities = on_identities
        # Called now and then so names queued elsewhere (the offline seed, a
        # failed hand-off) are recorded without waiting for a restart.
        self._on_sync_queued = on_sync_queued
        self._last_sync_check: float | None = None
        self._events_db_path = Path(events_db_path)
        self._create_lock = threading.Lock()
        self._store: FaceCaptureStore | None = None
        self._groups: FaceGroups | None = None
        self._inference = inference
        self._recording_rows = recording_rows
        self._recording_time_uncertain = recording_time_uncertain
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None
        # None: the first check is due. A 0.0 start compared against
        # time.monotonic() skipped pruning until the host had been up 6 h.
        self._last_prune: float | None = None
        self._last_crop_retry: float | None = None
        self._last_error_log = 0.0
        # event id -> (deferrals, monotonic time it may be tried again); failed
        # events are held here too, with no deferrals counted.
        self._deferred: dict[int, tuple[int, float]] = {}
        # FIFO among interrupted events. A capture removes its checkpoint
        # while running and rejoins at the tail if it yields again.
        self._paused: dict[int, _PausedCapture] | None = None
        self._capacity_cursor: int | None = None
        self._since_seed = 0  # captures since the last seed event
        # Every event at or below this id is finished for good (done or out
        # of attempts) as of the last full scan.
        self._scan_floor = 0
        self._full_scan_due = 0.0
        # (seed id, event id last taken from it): the next seed pass resumes
        # there instead of re-reading every finished event above it.
        self._seed_cursor: tuple[int, int] | None = None
        self.processed = 0
        self.failed = 0
        self.last_event_id: int | None = None
        self.last_error = ""
        self._backlog_lock = threading.Lock()
        self._backlog: tuple[float, dict[str, Any]] | None = None

    # Lifecycle -----------------------------------------------------------

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            if not self._stop.is_set():
                return
            # A previous stop timed out: let that pass finish first, so two
            # threads never capture into the same store.
            self._thread.join(30.0)
            if self._thread.is_alive():
                LOGGER.warning("face capture did not stop in time; not starting another")
                return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="face-capture", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 30.0) -> None:
        self._stop.set()
        self._wake.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout)
            if thread.is_alive():
                return  # still finishing; start() waits for it
        self._thread = None
        self._clear_checkpoints()

    def _clear_checkpoints(self) -> None:
        for event_id in self._paused or ():
            if self._deferred.get(event_id, (0, 0.0))[0] == 0:
                self._deferred.pop(event_id, None)
        self._paused = None
        self._capacity_cursor = None

    def wake(self) -> None:
        self._wake.set()

    def _run(self) -> None:
        try:
            while not self._stop.is_set():
                self._wake.clear()
                started = time.monotonic()
                worked = False
                try:
                    worked = self.run_once()
                except Exception as exc:  # the loop must survive one bad event
                    self._log_error(f"face capture pass failed: {exc}")
                if self._stop.is_set():
                    break
                delay = BETWEEN_EVENTS_SECONDS if worked else IDLE_SECONDS
                now = time.monotonic()
                # A retry can become due during the scan itself. Ignore old
                # holds already considered by this scan (including gone events).
                due = min((until for _, until in self._deferred.values() if until > started),
                          default=now + delay)
                self._wake.wait(max(0.0, min(delay, due - now)))
        finally:
            self._clear_checkpoints()

    def _log_error(self, message: str) -> None:
        self.last_error = message
        now = time.monotonic()
        if now - self._last_error_log >= ERROR_LOG_INTERVAL_SECONDS:
            self._last_error_log = now
            LOGGER.warning("%s", message)

    # Work ----------------------------------------------------------------

    @property
    def store(self) -> FaceCaptureStore:
        """Created on first use, so a disabled capture leaves nothing on disk.

        Under a lock: requests, event refreshes and the capture thread reach it,
        and two stores would each hold their own write lock.
        """
        if self._store is None:
            with self._create_lock:
                if self._store is None:
                    self._store = FaceCaptureStore(self._events_db_path.parent)
        return self._store

    @property
    def groups(self) -> FaceGroups:
        if self._groups is None:
            store = self.store
            with self._create_lock:
                if self._groups is None:
                    self._groups = FaceGroups(store)
        return self._groups

    def has_store(self) -> bool:
        """Whether faces were ever captured here (the store exists on disk)."""
        return self._store is not None or (self._events_db_path.parent / FaceCaptureStore.DATABASE_NAME).exists()

    def _group(self, event_id: int | None) -> set[int] | None:
        """Group new faces by person; the events grouped, or None when it failed
        (the faces wait for the next pass)."""
        grouped: set[int] = set()
        try:
            self.groups.assign(event_id, float(self._config().detector.face_group_threshold), grouped)
        except Exception as exc:
            self._log_error(f"grouping faces failed: {exc}")
            return None
        return grouped

    def _check_sync_queue(self) -> None:
        now = time.monotonic()
        if self._on_sync_queued is None or (
            self._last_sync_check is not None and now - self._last_sync_check < SYNC_CHECK_SECONDS
        ):
            return
        self._last_sync_check = now
        try:
            if self.store.identity_sync_pending():
                self._on_sync_queued()
        except Exception:
            LOGGER.exception("could not check queued face name syncs")

    def _hand_off(self, event_ids: Iterable[int]) -> None:
        """Tell the manager about events whose faces were grouped (names changed)."""
        event_ids = list(event_ids)
        if self._on_identities is None or not event_ids:
            return
        try:
            places = self.store.event_places(event_ids)
        except Exception:
            # The names are stored; the name sync records them later.
            LOGGER.exception("face capture could not look up events to publish their names; queued")
            self.store.queue_identity_sync(event_ids)
            return
        for event_id, (camera_id, epoch) in sorted(places.items()):
            try:
                self._on_identities(event_id, camera_id, epoch)
            except Exception:
                # The faces are stored and grouped; only the hand-off failed.
                LOGGER.exception("face capture could not publish the names of event %s", event_id)

    def enabled(self) -> bool:
        return bool(self._config().detector.face_capture_enabled)

    def next_event(
        self, now: datetime | None = None, *, before_id: int | None = None,
    ) -> tuple[int, str, float, dict[str, Any]] | None:
        config = self._config().detector
        now = now or datetime.now(timezone.utc)
        since = (now - timedelta(hours=float(config.face_capture_backfill_hours))).isoformat()
        segment = float(getattr(self._config(), "recording_segment_seconds", 0.0) or 0.0)
        settle = max(SETTLE_SECONDS, segment + SETTLE_SLACK_SECONDS)
        until = (now - timedelta(seconds=settle)).isoformat()
        # The window is anchored to the event epoch, which can be later than
        # created_at: its recordings must have settled too.
        settled_epoch = now.timestamp() - settle - MAX_WINDOW_SECONDS
        waiting = time.monotonic()
        # Passes stay full scans until one reaches the end of the window: a
        # full scan that returns a newer candidate first has not yet reached
        # older events (e.g. confirmed after a newer one was scanned).
        if self.store.take_dependents_reset():
            # Events below the floor were reset to be captured again.
            self._full_scan_due = 0.0
        floor = self._scan_floor if waiting < self._full_scan_due else 0
        pending: int | None = None  # lowest id that may still need work
        newest = 0
        partial = before_id is not None
        # Page back through the backfill window, so events older than the
        # newest batch are still reached once that batch is captured.
        while True:
            with self._events_connection() as connection:
                # The floor is applied in SQL too, so an incremental pass does
                # not read and parse every event of the backfill window.
                candidates = person_events(
                    connection, since=since, until=until, limit=CANDIDATE_BATCH, before_id=before_id,
                    after_id=floor or None,
                )
            seen = self.store.attempts(event_id for event_id, *_ in candidates)
            reached_floor = False
            for candidate in candidates:
                if candidate[0] <= floor:
                    reached_floor = True
                    break
                newest = max(newest, candidate[0])
                verdict = self._judge(candidate, seen.get(candidate[0]), waiting, settled_epoch)
                if verdict == "take":
                    return candidate
                if verdict == "wait":
                    pending = candidate[0] if pending is None else min(pending, candidate[0])
            if reached_floor or len(candidates) < CANDIDATE_BATCH:
                if partial:
                    return None  # this rotation says nothing about newer events
                self._scan_floor = pending - 1 if pending is not None else max(floor, newest)
                if floor == 0:
                    self._full_scan_due = waiting + FULL_SCAN_SECONDS
                return None
            before_id = candidates[-1][0]

    @staticmethod
    def _finished(previous: tuple[str, int, int] | None) -> bool:
        if previous is None:
            return False
        state, attempts, version = previous
        return version >= CAPTURE_VERSION and (state != "failed" or attempts >= MAX_ATTEMPTS)

    def _judge(
        self, candidate: tuple[int, str, float, dict[str, Any]], previous: tuple[str, int, int] | None,
        waiting: float, settled_epoch: float,
    ) -> str:
        """take (capture it now), wait (may need work later) or skip (finished)."""
        deferred = self._deferred.get(candidate[0])
        if (deferred is not None and deferred[1] > waiting) or candidate[2] > settled_epoch:
            return "wait"
        if self._finished(previous):
            return "skip"
        if previous is None or previous[2] < CAPTURE_VERSION:
            return "take"  # attempts restart with the new version
        if deferred is None:
            # No hold in memory (this service started after the failure,
            # e.g. a manager reload): space the retry from the stored
            # failure time instead of retrying at once.
            failed_at = self.store.failed_at(candidate[0])
            wait = 0.0 if failed_at is None else failed_at + FAILURE_RETRY_SECONDS - time.time()
            if wait > 0:
                self._hold(candidate[0], 0, wait)
                return "wait"
        return "take"

    def _settle(self, now: datetime) -> tuple[float, float]:
        """(latest created_at epoch, latest event epoch) whose recordings have settled."""
        segment = float(getattr(self._config(), "recording_segment_seconds", 0.0) or 0.0)
        settle = max(SETTLE_SECONDS, segment + SETTLE_SLACK_SECONDS)
        return now.timestamp() - settle, now.timestamp() - settle - MAX_WINDOW_SECONDS

    def seed_events(
        self, start_epoch: float, end_epoch: float, cameras: list[str] | None, before_id: int | None = None,
    ) -> Iterator[tuple[int, str, float, dict[str, Any]]]:
        """Recorded person events created in a range, newest first, paged
        (only ids below ``before_id`` when given)."""
        since = datetime.fromtimestamp(start_epoch, timezone.utc).isoformat()
        until = datetime.fromtimestamp(end_epoch, timezone.utc).isoformat()
        while True:
            with self._events_connection() as connection:
                page = person_events(
                    connection, since=since, until=until, cameras=cameras or None,
                    limit=CANDIDATE_BATCH, before_id=before_id,
                )
            yield from page
            if len(page) < CANDIDATE_BATCH:
                return
            before_id = page[-1][0]

    def count_seed_events(self, start_epoch: float, end_epoch: float, cameras: list[str] | None) -> int:
        """How many person events in the range still need capturing."""
        return sum(1 for _ in self._unfinished_events(start_epoch, end_epoch, cameras))

    def _unfinished_events(self, start: float, end: float, cameras: list[str] | None) -> Iterator[float]:
        """Yield pending event epochs, looking up attempts only for this page."""
        since = datetime.fromtimestamp(start, timezone.utc).isoformat()
        until = datetime.fromtimestamp(end, timezone.utc).isoformat()
        with self._events_connection() as connection:
            events = iter_person_events(connection, since=since, until=until, cameras=cameras)
            for page in batched(events, CANDIDATE_BATCH):
                seen = self.store.attempts(event_id for event_id, *_ in page)
                for event_id, _, epoch, _ in page:
                    if not self._finished(seen.get(event_id)):
                        yield epoch

    def next_seed_event(
        self, seed: dict[str, Any], now: datetime | None = None,
    ) -> tuple[tuple[int, str, float, dict[str, Any]] | None, bool]:
        """(the seed's next event to capture, whether any of its events may still need work)."""
        now = now or datetime.now(timezone.utc)
        latest_created, settled_epoch = self._settle(now)
        end = min(float(seed["end_epoch"]), latest_created)
        waiting = time.monotonic()
        pending = False
        batch: list[tuple[int, str, float, dict[str, Any]]] = []

        def decide() -> tuple[int, str, float, dict[str, Any]] | None:
            nonlocal pending
            seen = self.store.attempts(c[0] for c in batch)
            for candidate in batch:
                verdict = self._judge(candidate, seen.get(candidate[0]), waiting, settled_epoch)
                if verdict == "take":
                    return candidate
                pending = pending or verdict == "wait"
            return None

        def scan(below: int | None) -> tuple[int, str, float, dict[str, Any]] | None:
            nonlocal batch
            batch = []
            for candidate in self.seed_events(
                float(seed["start_epoch"]), end, seed.get("cameras") or None, before_id=below,
            ):
                batch.append(candidate)
                if len(batch) >= CANDIDATE_BATCH:
                    if (chosen := decide()) is not None:
                        return chosen
                    batch = []
            return decide() if batch else None

        # Events above the last one taken were finished or left waiting: a pass
        # resumes at that event, and only a pass that finds nothing there
        # rescans the whole range (retries due, events confirmed late), so a
        # long seed does not re-read every finished event once per capture.
        cursor = self._seed_cursor
        chosen = scan(cursor[1] + 1) if cursor is not None and cursor[0] == seed["id"] else None
        if chosen is None:
            pending = False  # a resumed scan says nothing about events above it
            chosen = scan(None)
        if chosen is not None:
            self._seed_cursor = (int(seed["id"]), chosen[0])
            return chosen, True
        self._seed_cursor = None
        return None, pending or float(seed["end_epoch"]) > latest_created

    def _take_checkpoint(self, event_id: int) -> _PausedCapture | None:
        if self._paused is None:
            return None
        paused = self._paused.pop(event_id, None)
        if not self._paused:
            self._paused = None
        return paused

    def _can_admit(self, event_id: int | None = None) -> bool:
        # A resumed event reuses its slot. When a large event grows past the
        # spare budget, resume it first, preserving every other checkpoint.
        others = [saved for key, saved in (self._paused or {}).items() if key != event_id]
        return (len(others) < MAX_CHECKPOINTS
                and sum(saved.progress.jpeg_bytes for saved in others) <= pipeline.MAX_CANDIDATE_BYTES)

    def _resume_candidate(self, now: datetime, seed: dict[str, Any] | None):
        """Give a due checkpoint a turn even if newer events keep arriving."""
        if self._paused is None:
            return None
        waiting = time.monotonic()
        latest, settled = self._settle(now)
        hours = float(self._config().detector.face_capture_backfill_hours)
        seen = self.store.attempts(self._paused)
        with self._events_connection() as conn:
            for event_id, paused in tuple(self._paused.items()):
                if paused.seed_id is None:
                    start, end, cameras = now.timestamp() - hours * 3600, latest, None
                elif seed is not None and paused.seed_id == seed["id"]:
                    start, end = float(seed["start_epoch"]), min(float(seed["end_epoch"]), latest)
                    cameras = seed.get("cameras") or None
                else:
                    # A cancelled seed cannot donate work to a later seed.
                    self._take_checkpoint(event_id)
                    self._deferred.pop(event_id, None)
                    continue
                rows = person_events(
                    conn, event_id=event_id, cameras=cameras,
                    since=datetime.fromtimestamp(start, timezone.utc).isoformat(),
                    until=datetime.fromtimestamp(end, timezone.utc).isoformat(),
                )
                previous = seen.get(event_id)
                if rows and not self._finished(previous):
                    verdict = self._judge(rows[0], previous, waiting, settled)
                    if verdict == "take":
                        if self._can_admit(event_id):
                            return rows[0]
                        continue
                    if verdict == "wait":
                        continue
                self._take_checkpoint(event_id)
                self._deferred.pop(event_id, None)
        return None

    def run_once(self, now: datetime | None = None) -> bool:
        """Capture one event if one is due; True when an event was captured.

        New events come first, but while a seed runs every ``SEED_EVERY``th
        capture is one of its events, so a busy day cannot starve it. A
        deferred or failed capture returns False. A capacity yield also wakes
        the loop to give another event a turn during the hold.
        """
        if not self.enabled():
            self._clear_checkpoints()
            return False
        # A previous prune may already have removed the last event. Retry its
        # files independently of discovery, even when no further events arrive.
        stamp = time.monotonic()
        if self._last_crop_retry is None or stamp - self._last_crop_retry >= CROP_RETRY_SECONDS:
            self._last_crop_retry = stamp
            if self._store is not None:  # first open already tries one batch
                self._store.retry_crop_deletions()
        self._prune_if_due()
        self._check_sync_queue()
        # Faces stored before grouping, by the offline seed, or left by a
        # failed grouping: their events' names reach incidents now.
        self._hand_off(self._group(None) or ())
        seed = self.store.active_seed()
        running = seed if seed is not None and seed["state"] == "running" else None
        candidate = None
        from_seed = False
        cursor, self._capacity_cursor = self._capacity_cursor, None
        if running is not None and self._since_seed >= SEED_EVERY - 1 and self._can_admit():
            candidate, more = self._seed_turn(running, now)
            from_seed = candidate is not None
        if candidate is None and cursor is not None and self._can_admit():
            # Long waits can outlast the preceding event's hold. Continue
            # down the queue even if no frame received an answer this turn.
            candidate = self.next_event(now, before_id=cursor)
        if candidate is None:
            candidate = self._resume_candidate(now or datetime.now(timezone.utc), running)
            if candidate is None and not self._can_admit():
                return False
        if candidate is None:
            candidate = self.next_event(now)
        if candidate is None and running is not None and not from_seed:
            candidate, more = self._seed_turn(running, now)
            from_seed = candidate is not None
        if candidate is None:
            return False
        if (self._paused and candidate[0] in self._paused and running
                and self._paused[candidate[0]].seed_id == running["id"]):
            from_seed = True
        self._since_seed = 0 if from_seed else self._since_seed + 1
        failed = self.failed
        seed_id = int(running["id"]) if from_seed and running is not None else None
        kept = self.capture(*candidate, seed_id)
        self._count_toward_seed(seed, candidate, kept, failed)
        return kept is not None and self.failed == failed

    def _seed_turn(self, seed: dict[str, Any], now: datetime | None):
        candidate, more = self.next_seed_event(seed, now)
        if candidate is None and not more:
            try:
                self.store.set_seed_state(seed["id"], "done")
            except SeedConflict:
                pass  # paused or cancelled during this pass; resume rescans it
        return candidate, more

    def _count_toward_seed(self, seed, candidate, kept, failed_before) -> None:
        """An event in the active seed's range and cameras counts toward it when
        it finishes (captured, or out of attempts), however it was picked: the
        regular catch-up often reaches a seed's newest events first."""
        if seed is None:
            return
        event_id, camera_id, epoch = candidate[0], candidate[1], float(candidate[2])
        if seed.get("cameras") and camera_id not in seed["cameras"]:
            return
        # The range is by creation time; the event's epoch is within a minute of it.
        if not float(seed["start_epoch"]) - 60.0 <= epoch <= float(seed["end_epoch"]) + 60.0:
            return
        after = self.store.attempts([event_id]).get(event_id)
        if after is None or after[2] != CAPTURE_VERSION:
            return
        if after[0] == "done" and kept is not None:
            self.store.seed_progress(seed["id"], faces=kept)
        elif after[0] == "failed" and after[1] >= MAX_ATTEMPTS and self.failed != failed_before:
            self.store.seed_progress(seed["id"], failed=True)

    def capture(self, event_id: int, camera_id: str, epoch: float, qualification: dict[str, Any],
                seed_id: int | None = None) -> int | None:
        """Capture one event; the number of faces kept, or None when deferred."""
        from ..evidence_work import EvidenceWorkPreempted, admission_budget, cancellable_evidence_work
        from ..inference_runtime.types import InferenceShed, InferenceUnavailable
        from ..recording_frame_runs import FrameSequenceChanged
        from ..recording_media import mp4_video_dimensions

        app_config = self._config()
        config = deepcopy(app_config.detector)
        inference = self._inference()
        generation = getattr(inference, "face_capture_generation", None)
        started = time.monotonic()
        self.last_event_id = event_id
        progress = CaptureProgress()
        inputs = None
        budget = None

        def stopped() -> bool:
            # In-memory only. The store checks this under its publication lock.
            return (self._stop.is_set() or self._config().detector != config
                    or getattr(inference, "face_capture_generation", None) != generation)

        def cancelled(*, final: bool = False) -> bool:
            if stopped():
                return True
            if seed_id is not None and (final or self._wake.is_set()):
                seed = self.store.active_seed()
                return seed is None or seed["state"] != "running" or seed["id"] != seed_id
            return False

        def rows(source: str, start: float, end: float) -> list[dict[str, Any]]:
            return list(self._recording_rows(camera_id, start, end, source, discover_missing=False))

        ffmpeg = str(app_config.ffmpeg_path or "ffmpeg")
        ffprobe = str(Path(ffmpeg).with_name("ffprobe")) if "/" in ffmpeg else "ffprobe"
        hardware = str(app_config.hardware_acceleration or "")
        # Models that did not load hold up every event alike: nothing is held
        # or counted against this one, and the next pass checks again.
        unavailable = getattr(inference, "face_capture_unavailable", None)
        reason = unavailable() if callable(unavailable) else ""
        if reason:
            self._log_error(f"face capture waiting: {reason}")
            return None
        if not self._can_admit(event_id):
            return None
        paused = self._take_checkpoint(event_id)
        try:
            # Inside the try: an event whose lookups fail is recorded as a
            # failed attempt instead of being picked again on every pass.
            plan = plan_offsets(config, qualification, epoch, camera_id)
            settings = CaptureSettings.from_config(config)
            # The main stream's size from any segment of the window, so the
            # sub-stream and stored boxes are in main-stream pixels even when
            # no segment covers the epoch itself.
            low, high = event_window(plan, settings.margin_seconds)
            # One recording-index lookup per source for the whole event; it
            # reaches past the window by the moment radius, as pass two does.
            reach = settings.moment_radius_seconds + 1.0
            recording_generations = {}
            window_rows = rows_for_window(
                rows, epoch + low - reach, epoch + high + reach, generations=recording_generations,
            )
            # Freeze both sources before any metadata or first-pass work.
            # Even an empty or missing segment can change moment selection.
            main_rows = window_rows("main", epoch + low - reach, epoch + high + reach)
            live_rows = window_rows("live", epoch + low, epoch + high)
            main_size = None
            for row in window_rows("main", epoch + low, epoch + high):
                if cancelled():
                    return None
                main_size = mp4_video_dimensions(Path(row["path"]))
                if main_size:
                    break
            with self._events_connection() as connection:
                stored = stored_people(connection, event_id, epoch, main_size)
                visit_events = same_visit_events(connection, event_id)
            # Moments other events of the visit decoded. Overlapping events
            # pick the same moments from the same sub-stream frames, so a
            # moment within the tolerance of one of them decodes the same
            # window again; a nearby but different moment does not count.
            decoded = self.store.decoded_moments(
                camera_id, visit_events, epoch + low - COVER_TOLERANCE_SECONDS, epoch + high + COVER_TOLERANCE_SECONDS,
            )
            covered_by: set[int] = set()

            def covered(moment: float) -> bool:
                # The visit's other event holds those faces; its incident (the
                # same one, as a rule) shows their names.
                sources = {other for other, at in decoded if abs(at - (epoch + moment)) <= COVER_TOLERANCE_SECONDS}
                covered_by.update(sources)
                return bool(sources)
            # Resume only while the plan, models, recording index, and visit
            # coverage still describe the same settled evidence.
            inputs = (camera_id, epoch, tuple(plan), settings, config, generation, ffmpeg, hardware,
                      main_size, stored, decoded, main_rows, live_rows, recording_generations)
            if paused is not None and paused.seed_id in (None, seed_id) and paused.inputs == inputs:
                progress = paused.progress
            del paused
            with cancellable_evidence_work(
                stopped, poll=cancelled, source="face_capture", admission_wait=CAPTURE_WAIT_SECONDS,
            ):
                budget = admission_budget()
                result = capture_event(
                    plan_offsets=plan,
                    main_frames=main_stream_source(window_rows, epoch, ffmpeg, ffprobe, hardware),
                    sub_frames=sub_stream_source(window_rows, epoch, ffmpeg),
                    find_faces=lambda crop: inference.capture_faces(crop, embed=False),
                    main_size=main_size,
                    stored_people=stored,
                    detect_people=lambda frame: _people(inference, config, frame),
                    capture_faces=lambda crop: inference.capture_faces(crop),
                    settings=settings,
                    cancelled=cancelled,
                    covered=covered,
                    progress=progress,
                    recording_generations=recording_generations,
                )
            if cancelled(final=True):
                return None
        except CaptureCancelled:
            return None
        except FrameSequenceChanged:
            # Do not commit a mixture of generations. The next pass will
            # refresh the index, dimensions and all inference inputs.
            if not cancelled(final=True):
                self._defer(event_id, counted=False)
                self._wake.set()
            return None
        except (EvidenceWorkPreempted, InferenceShed):
            # Incident work kept coming first: retried soon, never counted.
            if not cancelled(final=True):
                if inputs is not None and progress.has_work:
                    if self._paused is None:
                        self._paused = {}
                    self._paused[event_id] = _PausedCapture(inputs, progress, seed_id)
                if budget is not None and budget.remaining < CAPTURE_WAIT_SECONDS:
                    # We already waited on device notifications. Rotate to a
                    # peer without adding a second full backoff to this wait.
                    self._hold(event_id, self._deferred.get(event_id, (0, 0.0))[0], BETWEEN_EVENTS_SECONDS)
                    self._capacity_cursor = event_id
                else:
                    self._defer(event_id, counted=False)
                # Revisit the queue before this event becomes eligible again.
                self._wake.set()
            return None
        except InferenceUnavailable as exc:
            if self._stop.is_set():
                return None
            if self._deferred.get(event_id, (0, 0.0))[0] + 1 >= MAX_CONSECUTIVE_DEFERRALS:
                self._fail(event_id, camera_id, epoch, f"deferred {MAX_CONSECUTIVE_DEFERRALS} times: {exc}")
                return None
            self._defer(event_id)
            return None
        except Exception as exc:
            if self._stop.is_set():
                return None
            return self._fail(event_id, camera_id, epoch, str(exc))
        self._deferred.pop(event_id, None)
        if not result.faces and any(error.startswith("main stream") for error in result.errors):
            # Main-stream decoding or the face models failed and nothing was
            # kept: an attempt to retry, not an event with no faces.
            return self._fail(event_id, camera_id, epoch, "; ".join(result.errors))
        all_covered = result.covered_moments > 0 and not result.moments
        if not result.faces and not result.main_frames and not all_covered:
            # No main-stream recording of the window (not indexed yet, or
            # missing): an attempt to retry, not an event with no faces. An
            # event whose moments were all covered by the visit's other
            # events decoded nothing and is done.
            return self._fail(event_id, camera_id, epoch, "no main-stream frames in the event window")

        def publication_cancelled() -> bool:
            # A clock fault withdraws the cut in memory before its marker
            # reaches the recording volume. This runs under the face writer.
            if any(self._recording_time_uncertain(path) is True for path in result.recording_generations):
                raise FrameSequenceChanged("recorder withdrew a clock before face publication")
            return stopped()

        try:
            kept = self.store.record(
                event_id=event_id, camera_id=camera_id, event_epoch=epoch, result=result,
                embedding_model=Path(config.face_capture_embedding_model_path).stem,
                seconds=time.monotonic() - started, covered_by=covered_by,
                seed_id=seed_id, cancelled=publication_cancelled,
            )
        except CaptureCancelled:
            return None
        except FrameSequenceChanged:
            if not cancelled(final=True):
                self._defer(event_id, counted=False)
                self._wake.set()
            return None
        except Exception as exc:  # cv2 and encoding errors too: an attempt, not a crashed pass
            return self._fail(event_id, camera_id, epoch, f"storing faces failed: {exc}")
        self.processed += 1
        if self._group(event_id) is not None:
            # Even with no faces: a recapture can take names away.
            self._hand_off([event_id])
        return kept

    def _fail(self, event_id: int, camera_id: str, epoch: float, error: str) -> int:
        self._hold(event_id, 0, FAILURE_RETRY_SECONDS)
        self.failed += 1
        self.store.record_failure(event_id=event_id, camera_id=camera_id, event_epoch=epoch, error=error)
        self._log_error(f"face capture failed for event {event_id} on {camera_id}: {error}")
        return 0

    def _defer(self, event_id: int, *, counted: bool = True) -> None:
        count = self._deferred.get(event_id, (0, 0.0))[0]
        delay = min(DEFER_MAX_SECONDS, DEFER_BASE_SECONDS * (2 ** min(count, 16)))
        self._hold(event_id, count + 1 if counted else count, delay)

    def _hold(self, event_id: int, count: int, delay: float) -> None:
        if event_id not in self._deferred and len(self._deferred) >= MAX_TRACKED_DEFERRALS:
            self._deferred.clear()
        self._deferred[event_id] = (count, time.monotonic() + delay)

    def _events_connection(self) -> sqlite3.Connection:
        # Quoted: a '?', '#' or '%' in the path would otherwise be read as URI syntax.
        return sqlite3.connect(
            f"file:{urllib.parse.quote(str(self._events_db_path))}?mode=ro",
            uri=True, timeout=10.0, factory=ClosingConnection,
        )

    def _prune_if_due(self) -> None:
        now = time.monotonic()
        if self._last_prune is not None and now - self._last_prune < PRUNE_INTERVAL_SECONDS:
            return
        self._last_prune = now
        captured = self.store.captured_event_ids()
        if not captured:
            return
        existing: set[int] = set()
        with self._events_connection() as connection:
            for start in range(0, len(captured), 500):
                chunk = captured[start:start + 500]
                existing.update(int(row[0]) for row in connection.execute(
                    f"select id from events where id in ({','.join('?' * len(chunk))})", chunk))
        gone = [event_id for event_id in captured if event_id not in existing]
        if gone:
            removed = self.store.forget_events(gone)
            LOGGER.info("face capture forgot %d events removed from the event store", removed)

    def backlog(self, now: datetime | None = None) -> dict[str, Any]:
        """How many person events are due and still to be searched, and the oldest one's time.

        Only events the catch-up window reaches: older ones are never searched.
        """
        with self._backlog_lock:
            if self._backlog is not None and time.monotonic() - self._backlog[0] < BACKLOG_SECONDS:
                return self._backlog[1]
            now = now or datetime.now(timezone.utc)
            since = now - timedelta(hours=float(self._config().detector.face_capture_backfill_hours))
            latest_created, settled_epoch = self._settle(now)
            count = 0
            oldest = None
            for epoch in self._unfinished_events(since.timestamp(), latest_created, None):
                if epoch <= settled_epoch:
                    count += 1
                    oldest = epoch if oldest is None else min(oldest, epoch)
            result = {"events": count, "oldest_epoch": oldest}
            self._backlog = (time.monotonic(), result)
            return result

    def status(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled(),
            "running": self._thread is not None and self._thread.is_alive(),
            "processed": self.processed,
            "failed": self.failed,
            "last_event_id": self.last_event_id,
            "last_error": self.last_error,
            "seeds": self._store.seeds(10) if self._store is not None else [],
            **(self._store.summary() if self._store is not None else {"events": {}, "faces": 0}),
        }


def _people(inference: Any, config: Any, frame: Any) -> list[tuple[float, float, float, float]]:
    from ..inference_runtime.types import InferenceUnavailable
    from ..motion_pipeline.object_detection import _box

    objects = inference.detect_enrichment(
        frame, confidence_threshold=float(config.event_candidate_confidence_threshold),
    )
    for item in objects:
        if isinstance(item, dict) and item.get("status") == "detector_unavailable":
            raise InferenceUnavailable(str(item.get("error") or "person detection unavailable"))
    return [
        box for item in objects
        if isinstance(item, dict) and str(item.get("label") or "").lower() == "person"
        and (box := _box(item)) is not None
    ]
