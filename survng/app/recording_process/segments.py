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

LOGGER = logging.getLogger("survng.app.recorder")
STAGE = r"\.survng-[0-9a-f]{32}"
OUTPUT = "%09d.mp4"


# Keep the original v1 anchor readable in the first 128 bytes. Sparse
# adjustments follow as (first sequence affected, cumulative seconds).
_ADJUSTMENT = struct.Struct(">Qd")
# A private empty marker carries the sequence, provisional and corrected
# epochs, and duration. Create is atomic, with no partially written body.
_TIMING = struct.Struct(">Qddd")


# How often a new segment is looked for around its expected open time, and
# for how long after it. The clock below is only as precise as this: with
# half-second polls every observation was late by up to half a second.
CUT_POLL_SECONDS = 0.02
CUT_WATCH_SECONDS = 2.0
# The clock keeps each stream's labels within this of when its segments open,
# early or late, correcting at most every CLOCK_CORRECTION_SECONDS by up to
# CLOCK_MAX_STEP (more for long cuts, up to a CLOCK_MAX_RATE drift). Two
# streams of one camera labelled independently then stay within about twice
# this of each other, plus their difference in encoding and transport delay.
CLOCK_DEAD_BAND = 0.04
CLOCK_MAX_STEP = 0.25
# Late deliveries are followed only once the clock has this much history and
# every recent cut is late, and no faster than CLOCK_MAX_RATE, so a stall or
# a burst is not followed and a slow disk only by a fraction of its delay.
# With 10 s cuts labels settle within about 0.1 s of delivery; with much
# longer cuts, which are observed rarely, within a second or two.
CLOCK_LATE_SPAN = 240.0
CLOCK_RECENT_CUTS = 6
CLOCK_CORRECTION_SECONDS = 29.0
CLOCK_MAX_RATE = 0.002


# Deliveries that jump later than the cuts before by more than this, beyond the
# most a camera clock can drift meanwhile, and stay there for DELAY_CUTS, are
# delayed: that is no clock.
DELAY_JUMP_SECONDS = 1.0
DELAY_MAX_DRIFT = 0.002
DELAY_CUTS = 6
# Arriving this much earlier than the clock allows, a delayed stream is
# catching up. What is left of a delay below DELAY_LEAST_SECONDS is dropped.
DELAY_SLACK_SECONDS = 0.2
DELAY_LEAST_SECONDS = 0.5
# A delay that lasts this long is worth a new connection, if it is the stream's.
DELAY_PERSISTS_SECONDS = 300.0
# FFmpeg waiting for a late stream has read all it received. Held up by our own
# disk it stops reading, and unread video piles up in its socket.
DELAY_UNREAD_BYTES = 4096
DELAY_SLOW_PASS_SECONDS = 1.0  # a publisher this slow is late by itself
DELAY_LEAST_SAMPLES = 5
DELAY_STREAM_SHARE = 0.8


def socket_unread(pid: int) -> int | None:
    """The most bytes received but unread on one TCP connection of ``pid``, None if unknown."""
    try:
        inodes = set()
        for link in Path(f"/proc/{pid}/fd").iterdir():
            try:
                name = os.readlink(link)
            except OSError:
                continue
            if name.startswith("socket:["):
                inodes.add(name[8:-1])
        unread = []
        for table in ("tcp", "tcp6"):
            try:
                lines = Path(f"/proc/{pid}/net/{table}").read_text().splitlines()[1:]
            except FileNotFoundError:
                continue  # no IPv6
            for line in lines:
                fields = line.split()
                if fields[3] == "01" and fields[9] in inodes:
                    unread.append(int(fields[4].split(":")[1], 16))
        return max(unread, default=None)
    except (OSError, ValueError, IndexError):
        return None


class SegmentClock:
    """Bound drift by the earliest deliveries, never by remote file times.

    A sudden lasting delay is held apart from the clock: labels stay on the
    media clock however long it lasts, and only drift around it is corrected.
    """

    def __init__(self) -> None:
        self.shift = 0.0
        self.samples: deque[tuple[float, float]] = deque()
        self.changed = 0.0
        self.held = 0.0  # how late deliveries are now, beyond the clock
        self.prompt = 0.0  # the usual error beyond the clock, before the delay
        self.start = math.inf  # the error before it, while labels that started late are walked back
        self.level: tuple[float, float] | None = None  # (elapsed, error) of the earliest recent cut
        self.late: list[float] = []  # errors of the cuts since a jump

    def _undelayed(self, elapsed: float, error: float) -> float:
        """This cut's error without the delay held, which it may first start, raise or release."""
        error -= self.held
        if self.level is None:
            return error
        if self.held:
            if self.shift <= self.start:
                self.start = math.inf
            early = min(self.shift, self.start) - error
            if self.level[1] - error > DELAY_JUMP_SECONDS:
                early += self.prompt  # cleared at once: back to the usual error
            if early > DELAY_SLACK_SECONDS:
                # Nothing arrives before it was filmed, so the delay is now
                # shorter. Deliveries catching up are not a fast camera clock.
                released = early if self.held - early >= DELAY_LEAST_SECONDS else self.held
                self.held -= released
                error += released
                self.changed = elapsed
        jump = error - self.level[1]
        if jump <= DELAY_JUMP_SECONDS + DELAY_MAX_DRIFT * (elapsed - self.level[0]):
            self.late.clear()
            return error
        self.late.append(error)
        if len(self.late) >= DELAY_CUTS:
            jump = min(self.late) - self.level[1]
            if not self.held:
                self.prompt = max(0.0, self.level[1] - self.shift)
                self.start = self.level[1] if self.level[1] < self.shift - DELAY_SLACK_SECONDS else math.inf
            self.held += jump
            error -= jump
            # The cuts since the jump were late by it too.
            for index in range(1, min(DELAY_CUTS, len(self.samples) + 1)):
                at, value = self.samples[-index]
                self.samples[-index] = (at, value - jump)
            self.late.clear()
        return error

    def observe(self, offset: float, elapsed: float) -> float:
        # A burst drained by a single poll is one clock observation. Delayed
        # publication can only move the observation later. Require multiple
        # independent cuts. Correct both ways, up to CLOCK_MAX_STEP a minute:
        # early by the third-earliest error, late only by the earliest.
        if self.samples and elapsed - self.samples[-1][0] < 1:
            return self.shift
        if self.samples and elapsed - self.samples[-1][0] > 600:
            self.samples.clear()
        self.samples.append((elapsed, self._undelayed(elapsed, elapsed - offset)))
        while len(self.samples) > 6 and self.samples[0][0] < elapsed - 600:
            self.samples.popleft()
        if not self.late:
            self.level = min(list(self.samples)[-DELAY_CUTS:], key=lambda sample: sample[1])
        if elapsed - self.changed >= CLOCK_CORRECTION_SECONDS and len(self.samples) >= 6:
            # Judge by the latest cuts: under a steady drift, older samples
            # describe the clock as it was minutes ago.
            recent = [error - self.shift for _, error in list(self.samples)[-CLOCK_RECENT_CUTS:]]
            # Long cuts are observed rarely: allow a step proportional to
            # the time since the previous cut, up to a 0.2% rate.
            step = max(CLOCK_MAX_STEP, (elapsed - self.samples[-2][0]) * CLOCK_MAX_RATE)
            errors = sorted(recent)
            span = elapsed - self.samples[0][0]
            if self.held and self.start == math.inf:
                # Early deliveries now can be the delay shrinking: correct no
                # faster than a clock drifts, and leave the rest to the delay.
                step = min(step, max(CLOCK_CORRECTION_SECONDS, elapsed - self.samples[-2][0]) * CLOCK_MAX_RATE)
            if errors[2] < -CLOCK_DEAD_BAND:
                self.shift -= min(step, -errors[2])
                self.changed = elapsed
            elif span >= CLOCK_LATE_SPAN and errors[0] > CLOCK_DEAD_BAND:
                # A slow media clock and a small delay look alike. Follow
                # only a lag every recent cut shows, never one stall or burst,
                # and only as fast as a clock can plausibly drift: a slow disk
                # for minutes is then followed by a fraction of its delay.
                since = max(CLOCK_CORRECTION_SECONDS, elapsed - self.samples[-2][0])
                self.shift += min(errors[0], CLOCK_MAX_RATE * since)
                self.start = math.inf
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
        self.header = f"SurvNG segments v1 {self.generation}\n".encode()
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
        # Called with the delay held (0 once it is over), and whether it has
        # lasted and is the stream's own: once per cut, on the publisher thread.
        self.delayed: Callable[[float, bool], None] | None = None
        self.delay_reported = 0.0
        self.delay_since = 0.0
        self.delay_sampled = -math.inf
        self.delay_samples: deque[bool] = deque(maxlen=60)
        self.started: float | None = None
        self.adjustments: deque[tuple[int, float]] = deque(maxlen=66)
        self.last_offset: float | None = None
        self.previous_offset: float | None = None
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
                if not contents.startswith(self.header):
                    raise ValueError("unknown recorder lease")
                anchor = contents[len(self.header):].strip()
                self.anchor = float(anchor) if anchor else None
                # One record at most per cut. Only the last 64 published
                # names can be pending. A partial write preceded any link.
                size = max(0, os.fstat(self.fd).st_size - 128)
                end = size - size % _ADJUSTMENT.size
                begin = max(0, end - 66 * _ADJUSTMENT.size)
                data = os.pread(self.fd, end - begin, 128 + begin)
                if len(data) != end - begin:
                    raise OSError("incomplete recording clock")
                for seq, shift in _ADJUSTMENT.iter_unpack(data):
                    if not math.isfinite(shift) or (self.adjustments and seq <= self.adjustments[-1][0]):
                        raise ValueError("invalid recording clock")
                    self.adjustments.append((seq, shift))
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

    def _epoch(self, sequence: int, offset: float) -> float:
        assert self.anchor is not None
        shift = next((value for cut, value in reversed(self.adjustments) if cut <= sequence), 0.0)
        return self.anchor + offset + shift

    def _calibrate(self, offset: float) -> None:
        if self.started is None or not self.sequence:
            return
        if self.sequence == self.calibrated:
            return  # a retry after link must derive exactly the same name
        shift = self.clock.observe(offset, time.monotonic() - self.started)
        if shift == (self.adjustments[-1][1] if self.adjustments else 0.0):
            self.calibrated = self.sequence
            return
        data = _ADJUSTMENT.pack(self.sequence, shift)
        pos = os.fstat(self.fd).st_size
        try:
            if os.pwrite(self.fd, data, pos) != len(data):
                raise OSError("incomplete recording clock")
            os.fsync(self.fd)
        except OSError:
            os.ftruncate(self.fd, pos)
            raise
        self.adjustments.append((self.sequence, shift))
        self.calibrated = self.sequence

    def _destination(self, sequence: int, offset: float) -> Path:
        return self._named_path(sequence, self._epoch(sequence, offset))

    def _named_path(self, sequence: int, epoch: float) -> Path:
        stamp = datetime.fromtimestamp(epoch).astimezone()
        folder = self.directory.parent / stamp.strftime("%Y-%m-%d") / stamp.strftime("%H")
        return folder / f"{stamp:%Y%m%d-%H%M%S.%f%z}-{self.generation}-{sequence:09d}.mp4"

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

    def publish(self) -> None:
        while True:
            staged = self.directory / f"{self.sequence:09d}.mp4"
            try:
                info = staged.lstat()
            except FileNotFoundError:
                return
            if not stat.S_ISREG(info.st_mode) or not os.path.samestat(os.fstat(self.fd), self.owner.lstat()):
                raise OSError("recording staging identity changed")
            if self.anchor is None:
                # Capture the first file's observed open time once. Later
                # clock changes and disk stalls cannot reset this timeline.
                # The recorder and a remote filesystem may have different
                # clocks. Only use mtime after an unobserved startup crash.
                anchor = info.st_mtime if self.recovering else time.time()
                if not self.recovering:
                    self.started = time.monotonic()
                data = str(anchor).encode().ljust(128 - len(self.header))
                if os.pwrite(self.fd, data, len(self.header)) != len(data):
                    raise OSError("incomplete recording anchor")
                os.fsync(self.fd)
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
            self.previous_offset, self.last_offset = self.last_offset, offset
            self.published_paths.append(target)
            self.sequence += 1

    def _watch_delay(self, pid: int, published: bool, took: float) -> None:
        """Report a held delay, and tell a late stream from our own slow disk."""
        held = self.clock.held
        now = time.monotonic()
        if held:
            if not self.delay_reported:
                self.delay_since = now
                self.delay_samples.clear()
            if took > DELAY_SLOW_PASS_SECONDS:
                self.delay_samples.append(False)
            elif now - self.delay_sampled >= 1.0:
                # Late, but has FFmpeg anything left to read?
                self.delay_sampled = now
                unread = socket_unread(pid)
                self.delay_samples.append(unread is not None and unread <= DELAY_UNREAD_BYTES)
        if not published or not (held or self.delay_reported):
            return
        self.delay_reported = held
        streams_own = bool(
            held >= DELAY_JUMP_SECONDS and now - self.delay_since >= DELAY_PERSISTS_SECONDS
            and len(self.delay_samples) >= DELAY_LEAST_SAMPLES
            and sum(self.delay_samples) >= DELAY_STREAM_SHARE * len(self.delay_samples)
        )
        if self.delayed is not None:
            self.delayed(held, streams_own)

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
                exited = process.poll() is not None
                try:
                    before, began = self.sequence, time.monotonic()
                    self.publish()
                    if not exited:
                        self._watch_delay(process.pid, self.sequence != before, time.monotonic() - began)
                    if exited:
                        if not self._checkpoint_and_cleanup(queue):
                            defer()
                        return
                    # Watch closely for the first open and around each expected
                    # cut, and sleep between: an open is timed only as well as
                    # it is observed.
                    if self.started is None:
                        delay = 0.1
                    else:
                        # Expect the next cut on the segment schedule. Once cuts
                        # have fallen behind it (keyframes further apart than
                        # a segment), expect one as long after the last as the
                        # last was after the one before.
                        expected = self.sequence * seconds
                        predicted = (self.last_offset is not None and self.previous_offset is not None
                                     and self.last_offset >= expected)
                        if predicted:
                            expected = self.last_offset + max(0.5, self.last_offset - self.previous_offset)
                        due = self.started + expected + self.clock.shift
                        # Long segments need enough lead to observe an early
                        # close across several successive clock samples.
                        lead = max(0.25, 0.003 * seconds)
                        until = due - lead - time.monotonic()
                        late = until + self.clock.held
                        if until > 0:
                            # A predicted cut can come sooner: keep checking.
                            delay = min(0.5 if predicted else seconds, until)
                        elif -until <= lead + CUT_WATCH_SECONDS or 0 <= -late <= lead + CUT_WATCH_SECONDS:
                            delay = CUT_POLL_SECONDS
                        elif late > 0:
                            # Delayed, but the delay can clear at any cut.
                            delay = min(0.5, late)
                        else:
                            # A late or stalled camera: no need to spin.
                            delay = 0.5
                except (OSError, ValueError, OverflowError, sqlite3.Error) as error:
                    if exited:
                        raise
                    if time.monotonic() - last_error >= 60:
                        LOGGER.error("Recording publication deferred at cut %d (%s)", self.sequence, type(error).__name__)
                        last_error = time.monotonic()
                    delay = 1.0
                if stop.wait(delay):
                    # The owner may signal shutdown just before SIGTERM.
                    try:
                        process.wait(timeout=11)
                    except subprocess.TimeoutExpired:
                        defer()
                        LOGGER.error("Recorder still running at publisher shutdown")
                        return
                    self.publish()
                    if not self._checkpoint_and_cleanup(queue):
                        defer()
                    return
        except (OSError, ValueError, OverflowError, sqlite3.Error) as error:
            defer()
            LOGGER.error("Recording publication incomplete at shutdown (%s)", type(error).__name__)
        finally:
            self.close()
