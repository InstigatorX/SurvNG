"""Publish FFmpeg sequence files in the recorder's date/hour layout."""

from __future__ import annotations

import errno
import fcntl
import logging
import math
import os
import re
import stat
import sqlite3
import statistics
import struct
import subprocess
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable
from datetime import datetime
from itertools import islice
from pathlib import Path

from ..packet_report import CLOCK_LAG_SECONDS, CUT_GAP_SECONDS, PacketReport, delivery_delay
from ..recording_names import segment_name, write_clock_fault

LOGGER = logging.getLogger("survng.app.recorder")
STAGE = r"\.survng-[0-9a-f]{32}"
OUTPUT = "%09d.mp4"
# Until then an earlier packet corrects the start at once. Later the clock moves
# in small steps, of which each costs a write, and none for less than this.
START_REFINE_SECONDS = 60.0
CLOCK_TOLERANCE_SECONDS = 0.02


# v2 keeps the original anchor layout and adds a one-cut media start
# override to the cumulative clock shift. v1 leases remain recoverable.
_V1_ADJUSTMENT = struct.Struct(">Qd")
_ADJUSTMENT = struct.Struct(">Qdd")
# A private empty marker carries the sequence, provisional and corrected
# epochs, and duration. Create is atomic, with no partially written body.
_TIMING = struct.Struct(">Qddd")


# Deliveries that jump later than the cuts before by more than this, beyond the
# most a camera clock can drift meanwhile, and stay there for DELAY_CUTS, are
# delayed: that is no clock.
DELAY_JUMP_SECONDS = 1.0
DELAY_MAX_DRIFT = 0.002
DELAY_CUTS = 6
# While one is held, cuts are expected at the drift measured before it. It is
# over when a cut arrives within DELAY_OVER_SECONDS of that, plus what the
# measurement can be wrong by after so long: a wrong hold cannot last.
DELAY_OVER_SECONDS = 1.0  # the clock follows no less
DELAY_DRIFT_ERROR = 0.00005
DELAY_DRIFT_ERROR_SECONDS = 1.5
DELAY_HISTORY_SECONDS = 300.0  # one point of the drift history per this long
DELAY_HISTORY_LEAST = 1800.0  # use individual cuts for shorter histories
# Jitter alone fits some slope to any history, so the measured drift is reduced
# by this many of its standard errors, and by more when few points say how large
# those are. More than DELAY_LIKELY_DRIFT, which no camera crystal has, must
# also add up to more than DELAY_JUMP_SECONDS.
DELAY_DRIFT_DOUBT = 1.0
DELAY_DRIFT_DOUBT_FEW = 15.0
DELAY_LIKELY_DRIFT = 0.00005


class SegmentClock:
    """Keep cut names on this host's clock, never on remote file times.

    ``follow`` uses the packets' measured arrival. Without it, ``observe``
    bounds drift by the earliest deliveries, to about a second.
    """

    def __init__(self) -> None:
        self.shift = 0.0
        self.samples: deque[tuple[float, float]] = deque()
        self.changed = 0.0
        self.held = 0.0  # how late deliveries are now, beyond the clock
        self.step = 0.0  # cumulative abrupt increases in delivery time
        self.floor = 0.0
        self.floor_at = 0.0
        self.level: tuple[float, float] | None = None  # (elapsed, error) of the earliest recent cut
        self.late: deque[float] = deque(maxlen=DELAY_CUTS)  # errors since a jump, then while held
        self.history: deque[tuple[float, float]] = deque(maxlen=72)  # levels without a delay
        self.drift = 0.0  # the drift a second measured before the delay
        self.followed = 0.0
        self.delay = 0.0

    def follow(self, late: float, elapsed: float, *, discontinuity: bool = False) -> float:
        """``late``: how much later the stream's zero arrives than first measured."""
        interval, self.followed = elapsed - self.followed, elapsed
        self.delay = delivery_delay(late - self.shift, self.delay)
        late -= self.delay
        if discontinuity and late < self.shift - CUT_GAP_SECONDS:
            # A measured timestamp gap is a new media origin, even after
            # startup. Rate limiting it would shift every following cut.
            self.shift = late
            self.changed = elapsed
        elif elapsed < START_REFINE_SECONDS:
            # The start was measured from one second of packets, up to 80 ms
            # late. The next few seconds nearly always hold an earlier one.
            self.shift = min(self.shift, max(self.shift - CUT_GAP_SECONDS, late))
        elif elapsed - self.changed >= 59 and abs(late - self.shift) >= CLOCK_TOLERANCE_SECONDS:
            step = min(0.25, max(0.05, interval / 1200))
            self.shift += max(-step, min(step, late - self.shift))
            self.changed = elapsed
        return self.shift

    def _measured_drift(self) -> float:
        """The drift the history shows beyond its jitter; none if it is short or unclear."""
        points = list(self.history)
        early = len(points) < 3 or points[-1][0] - points[0][0] < DELAY_HISTORY_LEAST
        if early:
            # Only trust a short trend when the drift is clear even in the
            # individual cuts. Exclude the five late cuts already sampled.
            points = list(self.samples)[:1 - DELAY_CUTS]
            if len(points) < 12 or points[-1][0] - points[0][0] < DELAY_HISTORY_SECONDS:
                return 0.0
        count = len(points)
        span = points[-1][0] - points[0][0]
        times = [at for at, _error in points]
        slope, start = statistics.linear_regression(times, [error for _at, error in points])
        scatter = math.sqrt(sum((error - start - slope * at) ** 2 for at, error in points) / (count - 2))
        if early:
            if abs(slope) <= DELAY_MAX_DRIFT and abs(slope) * span > max(0.1, 8 * scatter):
                return slope
            return 0.0
        doubt = (DELAY_DRIFT_DOUBT + DELAY_DRIFT_DOUBT_FEW / (count - 2)) * scatter / (
            statistics.pstdev(times) * math.sqrt(count))
        most = DELAY_MAX_DRIFT if abs(slope) * span > DELAY_JUMP_SECONDS else DELAY_LIKELY_DRIFT
        return math.copysign(min(most, max(0.0, abs(slope) - doubt)), slope)

    def _undelayed(self, elapsed: float, error: float) -> float:
        """This cut's error without the delay, which it may first start or end."""
        if self.level is None:
            return error
        since = elapsed - self.level[0]
        if not self.held:
            if error - self.level[1] <= DELAY_JUMP_SECONDS + DELAY_MAX_DRIFT * since:
                self.late.clear()
                return error
            self.late.append(error)
            if len(self.late) < DELAY_CUTS:
                return error
            self.drift = self._measured_drift()
            self.floor_at, self.floor = self.level
            self.step = min(self.late) - self.floor
            # The cuts since the jump were late by it too.
            for index in range(1, min(DELAY_CUTS, len(self.samples) + 1)):
                at, _error = self.samples[-index]
                self.samples[-index] = (at, self.level[1] + self.drift * (at - self.level[0]))
        else:
            previous = min(self.late)
            self.late.append(error)
            # Hold only abrupt increases. A slow camera can accumulate
            # seconds of drift even if startup polling hid its rate.
            increase = min(self.late) - previous
            if increase > DELAY_JUMP_SECONDS:
                self.step += increase
        # A draining queue cannot undo the gradual drift already observed.
        # Keep following a measured fast clock in the other direction.
        expected = self.level[1] + self.drift * since
        if self.drift >= 0:
            if min(self.late) - self.step > self.floor:
                self.floor_at, self.floor = elapsed, min(self.late) - self.step
            expected = max(expected, self.floor)
        doubt = min(DELAY_DRIFT_ERROR_SECONDS, DELAY_DRIFT_ERROR * since)
        # When polling hid the initial drift, allow for it while a queue
        # drains. Count only a continuous decline so recurring fluctuations
        # cannot build up enough tolerance to release a real backlog.
        rise = self.floor - self.level[1]
        if error >= self.floor + self.step - CLOCK_LAG_SECONDS:
            self.floor_at = elapsed
        elif not self.drift and rise > DELAY_OVER_SECONDS:
            rate = min(DELAY_MAX_DRIFT, rise / (self.floor_at - self.level[0]))
            doubt = max(doubt, rate * (elapsed - self.floor_at))
        if error <= expected + DELAY_OVER_SECONDS + doubt:
            self.held = 0.0
            self.late.clear()
            # The next cuts are compared with this one, not with expectations.
            for index in range(1, min(DELAY_CUTS, len(self.samples) + 1)):
                self.samples[-index] = (self.samples[-index][0], error)
            return error
        self.held = min(self.late) - expected
        return expected

    def observe(self, offset: float, elapsed: float) -> float:
        # A burst drained by a single poll is one clock observation. Delayed
        # publication can only move the observation later. Require multiple
        # independent cuts. Correct up to 50 ms per minute, or a proportional
        # step for cameras with cuts longer than a minute.
        if self.samples and elapsed - self.samples[-1][0] < 1:
            return self.shift
        if self.samples and elapsed - self.samples[-1][0] > 600:
            self.samples.clear()
        self.samples.append((elapsed, self._undelayed(elapsed, elapsed - offset)))
        while len(self.samples) > 6 and self.samples[0][0] < elapsed - 600:
            self.samples.popleft()
        if not self.late:
            self.level = min(list(self.samples)[-DELAY_CUTS:], key=lambda sample: sample[1])
            if not self.history or elapsed - self.history[-1][0] >= DELAY_HISTORY_SECONDS:
                self.history.append(self.level)
        if elapsed - self.changed >= 59 and len(self.samples) >= 6:
            errors = sorted(error - self.shift for _, error in self.samples)
            span = elapsed - self.samples[0][0]
            step = min(0.25, max(0.05, span / (len(self.samples) - 1) / 1200))
            if errors[2] < -0.05:
                self.shift -= min(step, -errors[2])
                self.changed = elapsed
            elif span >= 480 and errors[0] > 1.0:
                # A slow media clock and a small delay look alike. Only
                # follow a persistent lag, leaving room for publisher jitter.
                self.shift += step
                self.changed = elapsed
        return self.shift


class SegmentPublisher:
    """One private namespace per FFmpeg process, including overlapping starts.

    FFmpeg's segment muxer supports strftime OR sequence numbers. The latter
    never reuse a path when multiple cuts run in one second. Publish by linking
    the file while open, so fragmented readers keep seeing the same inode and
    path through close. Never replace an existing destination.
    """

    def __init__(self, directory: Path, *, create: bool) -> None:
        self.directory = directory
        self.generation = directory.name.removeprefix(".survng-")
        self.journal = directory / "cuts.csv"
        self.owner = directory / "owner"
        self.recovering = not create
        self.header = f"SurvNG segments v2 {self.generation}\n".encode()
        self.published_paths: deque[Path] = deque(maxlen=64)
        self.correct: Callable[[Path, float, float], None] | None = None
        self.segment_seconds: float | None = None
        self.closed_starts: deque[tuple[Path, float]] = deque(maxlen=2)
        self.timing_ready = threading.Event()
        self.timing_lock = threading.Lock()
        self.draining = False
        self.first_pending_sequence = 0
        self.inbox = directory / "timing-inbox"
        self.batch = directory / "timing-batch"
        self.checkpoint = directory / "tail-queued"
        self.last_closed: tuple[int, float, float, float] | None = None
        self.clock = SegmentClock()
        # Called with the delay held, once per cut while there is one, and with
        # 0 when it is over. Runs on the publisher thread.
        self.delayed: Callable[[float], None] | None = None
        self.delay_reported = 0.0
        # Monotonic time at which the stream's own clock read zero.
        self.started: float | None = None
        # When each packet arrived.
        self.report: PacketReport | None = None
        # The first file's start came from the report, not from its appearance.
        self.start_measured = False
        self.uncertain_start = False
        self.unanchored = False
        self.clock_health: dict[str, str] = {}
        self.clock_fault: Callable[[str, int], None] | None = None
        self.persist_clock: Callable[[str, int], None] | None = None
        self._fault_lock = threading.Lock()
        self.wake = threading.Event()
        self.stderr_reader: threading.Thread | None = None
        self._untimed_from: int | None = None
        self._fault_pending = False
        self._published_offsets: deque[tuple[int, float]] = deque(maxlen=64)
        self.first_seen: tuple[float, float] | None = None
        self.adjustments: deque[tuple[int, float, float]] = deque(maxlen=66)
        self.last_offset: float | None = None
        self.calibrated = -1
        self.next_timing_warning = -math.inf
        if create:
            directory.mkdir(mode=0o700)
        flags = os.O_RDWR | os.O_NOFOLLOW | (os.O_CREAT | os.O_EXCL if create else 0)
        self.fd = os.open(self.owner, flags, 0o600)
        try:
            # Inherited by FFmpeg. A surviving writer or publisher prevents
            # a second recorder from adopting an in-flight generation.
            fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if create:
                # Refuse unsupported filesystems before starting a writer.
                probe = directory / "probe"
                os.link(self.owner, probe)
                probe.unlink()
                if os.write(self.fd, self.header) != len(self.header):
                    raise OSError("incomplete recorder lease")
                self.anchor: float | None = None
            else:
                contents = os.read(self.fd, 128)
                legacy = f"SurvNG segments v1 {self.generation}\n".encode()
                layout = _V1_ADJUSTMENT if contents.startswith(legacy) else _ADJUSTMENT
                if not contents.startswith((self.header, legacy)):
                    raise ValueError("unknown recorder lease")
                anchor = contents[len(self.header):].strip()
                # The lease and the first link must reconstruct the same
                # provenance even across a crash between link and unlink.
                if anchor.startswith(b"unanchored "):
                    # A recovered v1 lease may itself have been interrupted
                    # between publishing its first link and unlinking it.
                    self.unanchored = True
                    anchor = anchor.removeprefix(b"unanchored ")
                elif layout is _ADJUSTMENT and anchor.startswith(b"approximate "):
                    self.uncertain_start = True
                    anchor = anchor.removeprefix(b"approximate ")
                self.anchor = float(anchor) if anchor else None
                # One record at most per cut. Only the last 64 published
                # names can be pending. A partial write preceded any link.
                size = max(0, os.fstat(self.fd).st_size - 128)
                end = size - size % layout.size
                begin = max(0, end - 66 * layout.size)
                data = os.pread(self.fd, end - begin, 128 + begin)
                if len(data) != end - begin:
                    raise OSError("incomplete recording clock")
                for seq, shift, *start in layout.iter_unpack(data):
                    override = start[0] if start else 0.0
                    if (not math.isfinite(shift) or not math.isfinite(override) or override < 0
                            or (self.adjustments and seq <= self.adjustments[-1][0])):
                        raise ValueError("invalid recording clock")
                    self.adjustments.append((seq, shift, override))
        except BaseException:
            os.close(self.fd)
            if create:
                self.owner.unlink()
                directory.rmdir()
            raise
        self.sequence = 0
        self.cursor = 0

    @classmethod
    def start(cls, camera_dir: Path) -> SegmentPublisher:
        return cls(camera_dir / f".survng-{uuid.uuid4().hex}", create=True)

    @classmethod
    def recover(
        cls,
        camera_dir: Path,
        *,
        verified: Callable[[Path], bool],
        queue: Callable[[list[Path]], None],
        active: Path | None = None,
        correct: Callable[[Path, float, float], None] | None = None,
        segment_seconds: float | None = None,
        drain: bool = True,
        restore_clock: Callable[[Path, str], None] | None = None,
    ) -> bool:
        retry = False
        failure: Exception | None = None
        for directory in camera_dir.glob(".survng-*"):
            if directory == active or not re.fullmatch(STAGE, directory.name) or directory.is_symlink():
                continue
            try:
                if not verified(directory / "owner"):
                    retry = True
                    continue
                old = cls(directory, create=False)
                old.correct = correct
                old.segment_seconds = segment_seconds
            except BlockingIOError:
                retry = True
                continue
            except FileNotFoundError:
                continue
            except (OSError, ValueError, sqlite3.Error) as error:
                failure = error
                continue
            try:
                if restore_clock is not None:
                    restore_clock(camera_dir, old.generation)
                pending = sorted(path for path in directory.iterdir() if re.fullmatch(r"[0-9]{9,10}\.mp4", path.name))
                if pending:
                    old.sequence = int(pending[0].stem)
                    if old.sequence:
                        # Seek near the tail rather than replaying months of
                        # old cuts. Each FFmpeg CSV record fits in 256 bytes.
                        old.cursor = max(0, old.journal.stat().st_size - (len(pending) + 2) * 256)
                    old.publish()
                queued = old._checkpointed()
                if pending or not queued:
                    paths = old.recovered_tail()
                    if paths:
                        queue(paths)
                    old._stage_last_cut()
                if old._has_timings():
                    if not queued:
                        old.checkpoint.touch(mode=0o600, exist_ok=False)
                    if drain:
                        old.timing_ready.set()
                        old.drain_timings()
                    if old._has_timings():
                        retry = True
                        continue
                old.cleanup()
            except (OSError, ValueError, OverflowError, sqlite3.Error) as error:
                failure = error
            finally:
                old.close()
        if failure is not None:
            raise failure
        return retry

    def recovered_tail(self) -> list[Path]:
        # A crash can leave already published files outside the index. The
        # journal is append-only. Only inspect its tail, even on long runs.
        if self.anchor is None:
            return []
        paths = set(self.published_paths)
        paths.add(self._destination(0, 0.0))
        for sequence, offset in self._tail_offsets():
            paths.add(self._destination(sequence, offset))
        return sorted(path for path in paths if path.is_file())[-64:]

    def _tail_offsets(self) -> list[tuple[int, float]]:
        offsets = []
        if self.journal.exists():
            previous = None
            last = None
            with self.journal.open("rb") as journal:
                journal.seek(max(0, journal.seek(0, os.SEEK_END) - 4096))
                if journal.tell():
                    journal.readline()
                for line in journal.readlines()[-65:]:
                    if not line.endswith(b"\n"):
                        continue
                    name, start, end = line.split(b",")
                    seq = int(name.removesuffix(b".mp4"))
                    last = (seq, previous[1], float(start), float(end)) if previous and seq == previous[0] else None
                    previous = seq + 1, float(end)
                    offsets.append(previous)
            self.last_closed = last
        return offsets

    def _stage_last_cut(self) -> None:
        # Publishing a successor already staged its predecessor's timing.
        # Only the last closed cut can still need a marker. In particular
        # do not replay acknowledged corrections on every recovery.
        last = self.last_closed
        if last and (
            (self.recovering and not self._destination(last[0] + 1, last[3]).is_file())
            or (not self.recovering and last[0] == self.sequence - 1)
        ):
            self._correct_start(*last)

    def _correct_start(self, sequence: int, provisional: float, start: float, end: float) -> None:
        # The current CSV line is unavailable until the muxer closes the
        # file. Preserve the public hard link and correct the index, including
        # on replay. Avoid another index write for ordinary frame rounding.
        if self.correct is None:
            return
        provisional = self._provisional(sequence, provisional)
        # A zero first CSV end still closes the first file. Its marker is
        # only a request to probe that file, never a measured video span.
        probe_only = sequence == 0 and provisional == start == end == 0
        if not probe_only and (not math.isfinite(start) or not math.isfinite(end) or not 0 <= start < end):
            # A reset or truncated final cut can lack a usable video span.
            # Keep its provisional start for the normal final media probe.
            now = time.monotonic()
            if now >= self.next_timing_warning:
                LOGGER.warning("No usable closed video interval at cut %d", sequence)
                self.next_timing_warning = now + 60
            return
        # The muxer's first CSV start can be zero even when audio precedes
        # the first video keyframe. Queue one closed-file probe per generation.
        # A late keyframe can lengthen a cut even if it started on time.
        # Retain proof of closure for the bounded video probe in that case.
        if (sequence and abs(start - provisional) <= 0.1
                and (self.segment_seconds is None or end - start <= self.segment_seconds + 0.1)):
            return
        path = self._destination(sequence, provisional)
        epoch = self._epoch(sequence, start)
        if self.closed_starts and self.closed_starts[-1] == (path, epoch):
            return
        # Never wait for an index write before publishing the next file.
        # Keep the work beyond the bounded tail, even across process exit.
        work = _TIMING.pack(sequence, self._epoch(sequence, provisional), epoch, end - start)
        with self.timing_lock:
            self._ensure_inbox()
            marker = self.inbox / ("timing-" + work.hex())
            try:
                marker.touch(mode=0o600, exist_ok=False)
            except FileExistsError:
                if not stat.S_ISREG(marker.lstat().st_mode):
                    raise OSError("unexpected recording timing marker")
            self.closed_starts.append((path, epoch))
            if not self.draining and not self.timing_ready.is_set():
                self.first_pending_sequence = sequence
            self.timing_ready.set()

    def _checkpointed(self) -> bool:
        try:
            info = self.checkpoint.lstat()
        except FileNotFoundError:
            return False
        if not stat.S_ISREG(info.st_mode) or info.st_size:
            raise OSError("invalid recording tail checkpoint")
        return True

    @staticmethod
    def _timing_directory(path: Path) -> bool:
        try:
            info = path.lstat()
        except FileNotFoundError:
            return False
        if not stat.S_ISDIR(info.st_mode):
            raise OSError("invalid recording timing directory")
        return True

    def _ensure_inbox(self) -> None:
        if not self._timing_directory(self.inbox):
            self.inbox.mkdir(mode=0o700)

    def _has_timings(self) -> bool:
        return self._timing_directory(self.batch) or self._timing_directory(self.inbox)

    def settled_sequence_limit(self) -> int:
        """Exclusive upper bound for retention, excluding the final two probes."""
        if not self.timing_lock.acquire(blocking=False):
            return 0
        try:
            if self.fd < 0:
                return 0
            # Each successor is published only after staging its predecessor's
            # correction. Later cuts cannot change this closed prefix.
            limit = max(0, self.sequence - 2)
            if self.draining or self.timing_ready.is_set():
                limit = min(limit, self.first_pending_sequence)
            return limit
        finally:
            self.timing_lock.release()

    def drain_timings(self, limit: int = 16) -> None:
        """Process a bounded slice of a frozen batch, rotating failures behind it."""
        if not self.timing_ready.is_set():
            return
        with self.timing_lock:
            if self.fd < 0 or self.draining:
                return
            # The publisher may exit during a slow database call. Retain the
            # generation lease without making publication or exit wait for it.
            lease = os.dup(self.fd)
            self.draining = True
            self.timing_ready.clear()
        try:
            if not os.path.samestat(os.fstat(lease), self.owner.lstat()):
                raise OSError("recording staging identity changed")
            with self.timing_lock:
                if not self._timing_directory(self.batch):
                    if not self._timing_directory(self.inbox):
                        return
                    self.inbox.rename(self.batch)
            self._drain_batch(limit)
            if self._has_timings():
                self.timing_ready.set()
        except BaseException:
            self.timing_ready.set()
            raise
        finally:
            with self.timing_lock:
                self.draining = False
                os.close(lease)

    def _drain_batch(self, limit: int) -> None:
        # Snapshot only a bounded prefix before mutating the directory.
        # Failed and newly published cuts wait in the next inbox. Even an
        # entire batch of bad markers cannot hide those later in this one.
        with os.scandir(self.batch) as entries:
            names = [entry.name for entry in islice(entries, limit)]
        failure: Exception | None = None
        deadline = time.monotonic() + 0.25
        for i, name in enumerate(names):
            if self.fd < 0 or (i and time.monotonic() >= deadline):
                break
            marker = self.batch / name
            try:
                info = marker.lstat()
                if not re.fullmatch(r"timing-[a-f0-9]{64}", name) or not stat.S_ISREG(info.st_mode) or info.st_size:
                    raise ValueError("unexpected recording timing marker")
                if self.correct is None:
                    raise OSError("unavailable recording timing correction")
                seq, opened, start, duration = _TIMING.unpack(bytes.fromhex(name[7:]))
                probe_only = seq == 0 and opened == start and opened > 0 and duration == 0
                if (
                    seq >= 10**10 or not all(math.isfinite(x) for x in (opened, start, duration))
                    or (duration <= 0 and not probe_only)
                ):
                    raise ValueError("invalid recording timing marker")
                self.correct(self._named_path(seq, opened), start, duration)
                marker.unlink()
            except (OSError, ValueError, OverflowError, sqlite3.Error) as error:
                failure = error
                with self.timing_lock:
                    self._ensure_inbox()
                    marker.rename(self.inbox / name)
        try:
            self.batch.rmdir()
        except OSError as error:
            if error.errno not in (errno.ENOTEMPTY, errno.EEXIST):
                raise
        if failure is not None:
            raise failure

    def _provisional(self, sequence: int, previous_end: float) -> float:
        # A keyframe override belongs to exactly one cut. Only the clock
        # shift carries into subsequent cuts.
        return next((start for cut, _, start in reversed(self.adjustments) if cut == sequence and start), previous_end)

    def _epoch(self, sequence: int, offset: float) -> float:
        assert self.anchor is not None
        shift = next((value for cut, value, _ in reversed(self.adjustments) if cut <= sequence), 0.0)
        return self.anchor + offset + shift

    def invalidate_clock(self, offset: float | None, *, first_warning_cut: int | None = None) -> None:
        """Withdraw the damaged cut and descendants until a new writer anchors.

        The packet list can trail publication. Locate the last known good
        DTS in the muxer timeline. Without usable DTS, start with the cut
        open at the first sustained video warning, never a later rollover.
        """
        with self._fault_lock:
            if offset is not None:
                first = next((seq for seq, start in reversed(list(self._published_offsets))
                              if start <= offset), 0)
            else:
                first = first_warning_cut if first_warning_cut is not None else 0
            if self._untimed_from is not None and first >= self._untimed_from:
                return
            self._untimed_from = first
            self._fault_pending = True
            if self.clock_fault is not None:
                self.clock_fault(self.generation, first)
            self.wake.set()
        LOGGER.warning("Recorder clock invalid from cut %d until the next generation", first)

    def _persist_fault(self) -> None:
        # Only the publisher touches the volume and SQLite. The independent
        # drains can report a lower cutoff even during a stalled flush.
        while self._fault_pending:
            with self._fault_lock:
                first = self._untimed_from
            assert first is not None
            write_clock_fault(self.directory.parent, self.generation, first)
            if self.persist_clock is not None:
                self.persist_clock(self.generation, first)
            with self._fault_lock:
                self._fault_pending = first != self._untimed_from

    def _drain_reports(self) -> None:
        # A last burst may still be buffered in either pipe after wait().
        # Do not discard the lease before the last possible clock report.
        deadline = time.monotonic() + 1.0
        if self.report is not None:
            self.report.join(timeout=1.0)
        if self.stderr_reader is not None:
            self.stderr_reader.join(timeout=max(0.0, deadline - time.monotonic()))
        if ((self.report is not None and self.report.reading is True)
                or (self.stderr_reader is not None and self.stderr_reader.is_alive())):
            # FFmpeg has exited, but it may have opened more cuts since
            # the last publication. Only its final cut was still open.
            last = max(0, self.sequence - 1)
            for path in self.directory.iterdir():
                if re.fullmatch(r"[0-9]{9,10}\.mp4", path.name):
                    last = max(last, int(path.stem))
            self.invalidate_clock(None, first_warning_cut=last)
            self.clock_health["clock_warning"] = "incomplete_reports"
            self._persist_fault()
            raise OSError("incomplete final recording timestamp reports")

    def _calibrate(self, offset: float) -> None:
        if self.started is None or not self.sequence:
            return
        if self.sequence == self.calibrated:
            return  # a retry after link must derive exactly the same name
        elapsed = time.monotonic() - self.started
        measured = None
        if self.report is not None and self.start_measured:
            measured = self.report.recording_cut(offset, self.last_offset or 0.0)
        override = 0.0
        if measured is None:
            shift = self.clock.observe(offset, elapsed)
            delay = self.clock.held
        else:
            zero, keyframe, discontinuity = measured
            if keyframe != offset:
                override = keyframe
            shift = self.clock.follow(zero - self.started, elapsed, discontinuity=discontinuity)
            # Packet timing has already removed its share of the backlog.
            # Only add it back for health, never for naming a cut.
            delay = self.report.cut_delay + self.clock.delay if self.delayed is not None else 0.0
            if delay <= CLOCK_LAG_SECONDS:
                delay = 0.0
        if self.delayed is not None and (delay or self.delay_reported):
            self.delayed(delay)
            self.delay_reported = delay
        if not override and shift == (self.adjustments[-1][1] if self.adjustments else 0.0):
            self.calibrated = self.sequence
            return
        data = _ADJUSTMENT.pack(self.sequence, shift, override)
        pos = os.fstat(self.fd).st_size
        # Cut one may already have a record undoing the first file's
        # origin. Keep the lease strictly ordered, one record per cut.
        replaces = bool(self.adjustments) and self.adjustments[-1][0] == self.sequence
        try:
            if os.pwrite(self.fd, data, pos - replaces * len(data)) != len(data):
                raise OSError("incomplete recording clock")
            os.fsync(self.fd)
        except OSError:
            os.ftruncate(self.fd, pos)
            raise
        if replaces:
            self.adjustments.pop()
        self.adjustments.append((self.sequence, shift, override))
        self.calibrated = self.sequence

    def _destination(self, sequence: int, offset: float) -> Path:
        return self._named_path(sequence, self._epoch(sequence, self._provisional(sequence, offset)))

    def _named_path(self, sequence: int, epoch: float) -> Path:
        stamp = datetime.fromtimestamp(epoch).astimezone()
        folder = self.directory.parent / stamp.strftime("%Y-%m-%d") / stamp.strftime("%H")
        return folder / segment_name(
            stamp, self.generation, sequence, uncertain_start=self.uncertain_start,
            unanchored=self.unanchored,
        )

    def close(self) -> None:
        with self.timing_lock:
            if self.fd >= 0:
                os.close(self.fd)
                self.fd = -1

    def cleanup(self) -> None:
        # Leave the journal and lease for recovery if publication was interrupted.
        if not os.path.samestat(os.fstat(self.fd), self.owner.lstat()):
            raise OSError("recording staging identity changed")
        # Never remove NFS's private names. A just-closed writer can leave
        # one briefly visible. Defer with the lease and journal if it persists.
        for attempt in range(4):
            extra = set(self.directory.iterdir()) - {self.owner, self.journal, self.checkpoint}
            if not extra:
                break
            if attempt == 3 or any(not path.name.startswith(".nfs") for path in extra):
                raise OSError("unpublished recording remains")
            time.sleep(0.05)
        self.journal.unlink(missing_ok=True)
        self.checkpoint.unlink(missing_ok=True)
        # Close before unlink so the lease does not become a .nfs file itself.
        self.close()
        self.owner.unlink(missing_ok=True)
        self.directory.rmdir()

    def _read_offset(self) -> float:
        # The CSV end time of the preceding cut is available when the next
        # file opens. Use actual media time, not sequence * segment_seconds:
        # a keyframe can be late, and delayed writes may arrive as a burst.
        if not self.sequence:
            return 0.0
        with self.journal.open("rb") as journal:
            journal.seek(self.cursor)
            if self.recovering and self.cursor:
                journal.seek(self.cursor - 1)
                if journal.read(1) != b"\n":
                    journal.readline(256)
            expected = f"{self.sequence - 1:09d}.mp4".encode()
            while True:
                line = journal.readline(256)
                if not line.endswith(b"\n"):
                    raise OSError("incomplete segment timing")
                name, start, end = line.split(b",")
                if name == expected:
                    offset = float(end)
                    if not math.isfinite(offset) or offset < 0:
                        raise ValueError("invalid segment timing")
                    if self.sequence == 1:
                        # With no successor the final-index checkpoint already
                        # probes cut zero. With a successor retain the work
                        # before the cut can fall off the bounded replay tail.
                        self._correct_start(0, 0.0, 0.0, offset)
                    elif self.last_offset is not None:
                        self._correct_start(self.sequence - 1, self.last_offset, float(start), offset)
                    self.cursor = journal.tell()
                    return offset
                if self.recovering and name == f"{self.sequence - 2:09d}.mp4".encode():
                    self.last_offset = float(end)

    def _first_start(self, info: os.stat_result, final: bool) -> tuple[float, float] | None:
        """Epoch of the stream's zero, and the first file's start after it.

        FFmpeg examines the stream for seconds before it opens the first file,
        so that moment is late by a different amount after every start. The
        packet report shows when the video really arrived. ``None`` while that
        is still settling. File times are only a hint for browsing.
        """
        if self.recovering:
            # A crash before the anchor was written. The recorder and a remote
            # filesystem may have different clocks, so stay with file times.
            # The lease was last written just before the recorder started; the
            # file itself may have been growing for a whole segment since.
            self.unanchored = True
            return min(info.st_mtime, os.fstat(self.fd).st_mtime), 0.0
        if self.first_seen is None:
            self.first_seen = time.monotonic(), time.time()
        seen, seen_epoch = self.first_seen
        if self.report is not None:
            start = self.report.recording_start(seen=seen, final=final)
            if start is None:
                return None
            if start:
                self.started, origin = start
                self.start_measured = True
                self.uncertain_start = self.report.uncertain_start is True
                if self.uncertain_start:
                    source_dir = self.directory.parent
                    LOGGER.warning(
                        "Recorder %s/%s started across an unresolved clock gap; first cut time is approximate",
                        source_dir.parent.name, source_dir.name,
                    )
                return self.started + time.time() - time.monotonic(), origin
        LOGGER.warning("No packet clock for this recording generation. Using the local clock estimate")
        self.clock_health["clock_warning"] = "local_estimate"
        self.started = seen
        return seen_epoch, 0.0

    def publish(self, *, final: bool = False) -> None:
        self._persist_fault()
        while True:
            staged = self.directory / f"{self.sequence:09d}.mp4"
            try:
                info = staged.lstat()
            except FileNotFoundError:
                return
            if not stat.S_ISREG(info.st_mode) or not os.path.samestat(os.fstat(self.fd), self.owner.lstat()):
                raise OSError("recording staging identity changed")
            if self.anchor is None:
                # Settle the first file's start once. Later clock changes and
                # disk stalls cannot reset this timeline.
                start = self._first_start(info, final)
                if start is None:
                    return
                anchor, origin = start
                # Only cut zero is named after its first packet: its name is
                # also the origin for seeking inside it. One write, so that a
                # crash leaves either all of this or no start at all.
                adjustments = ((0, origin, 0.0), (1, 0.0, 0.0)) if origin >= 0.001 else ()
                provenance = b"approximate " if self.uncertain_start else b""
                if self.unanchored:
                    provenance = b"unanchored "
                data = (provenance + str(anchor).encode()).ljust(128 - len(self.header))
                data += b"".join(_ADJUSTMENT.pack(*adjustment) for adjustment in adjustments)
                try:
                    if os.pwrite(self.fd, data, len(self.header)) != len(data):
                        raise OSError("incomplete recording anchor")
                    os.fsync(self.fd)
                except OSError:
                    os.ftruncate(self.fd, len(self.header))
                    raise
                self.adjustments.extend(adjustments)
                self.anchor = anchor
            cursor = self.cursor
            offset = self._read_offset()
            try:
                self._calibrate(offset)
                target = self._destination(self.sequence, offset)
                target.parent.mkdir(parents=True, exist_ok=True)
                try:
                    os.link(staged, target, follow_symlinks=False)
                except FileExistsError:
                    # A crash after link and before unlink is idempotent.
                    if not os.path.samestat(info, target.lstat()):
                        raise
                staged.unlink()
            except BaseException:
                self.cursor = cursor
                raise
            self.last_offset = offset
            self._published_offsets.append((self.sequence, self._provisional(self.sequence, offset)))
            self.published_paths.append(target)
            self.sequence += 1

    def _checkpoint_and_cleanup(self, queue: Callable[[list[Path]], None]) -> bool:
        # The process has exited. Persist the work before removing the last
        # recovery evidence, even when the parent has yet to reap the writer.
        # Consume the shared tail only after commit so the normal stop path
        # cannot enqueue the same probes again after maintenance drains them.
        if self.published_paths:
            queue(list(self.published_paths))
            self.published_paths.clear()
            self._tail_offsets()
            self._stage_last_cut()
        with self.timing_lock:
            if self.draining or self.timing_ready.is_set():
                # Defer all database corrections to maintenance. Recovery
                # resumes this batch without re-enqueuing completed probes.
                self.checkpoint.touch(mode=0o600, exist_ok=False)
                return False
        self.cleanup()
        return True

    def run(
        self, process: subprocess.Popen, stop: threading.Event, seconds: float,
        queue: Callable[[list[Path]], None], defer: Callable[[], None],
    ) -> None:
        self.segment_seconds = seconds
        last_error = -math.inf
        try:
            while True:
                self.wake.clear()
                exited = process.poll() is not None
                try:
                    if exited:
                        self._drain_reports()
                    self.publish(final=exited)
                    if exited:
                        if not self._checkpoint_and_cleanup(queue):
                            defer()
                        return
                    # Check promptly for the first open, then sleep until
                    # near the expected next cut instead of polling at 10 Hz.
                    if self.started is None:
                        delay = 0.1
                    else:
                        due = self.started + self.sequence * seconds + self.clock.shift
                        # Long segments need enough lead to observe an early
                        # close across several successive clock samples.
                        lead = max(0.25, 0.003 * seconds)
                        delay = min(seconds, max(0.5, due - time.monotonic() - lead))
                except (OSError, ValueError, OverflowError, sqlite3.Error) as error:
                    if exited:
                        raise
                    if time.monotonic() - last_error >= 60:
                        LOGGER.error("Recording publication deferred at cut %d (%s)", self.sequence, type(error).__name__)
                        last_error = time.monotonic()
                    delay = 1.0
                if not stop.is_set():
                    self.wake.wait(delay)
                if stop.is_set():
                    # The owner may signal shutdown just before SIGTERM.
                    try:
                        process.wait(timeout=11)
                    except subprocess.TimeoutExpired:
                        defer()
                        LOGGER.error("Recorder still running at publisher shutdown")
                        return
                    self._drain_reports()
                    self.publish(final=True)
                    if not self._checkpoint_and_cleanup(queue):
                        defer()
                    return
        except (OSError, ValueError, OverflowError, sqlite3.Error) as error:
            defer()
            LOGGER.error("Recording publication incomplete at shutdown (%s)", type(error).__name__)
        finally:
            self.close()
