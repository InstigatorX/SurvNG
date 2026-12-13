"""Publish FFmpeg sequence files in the recorder's date/hour layout."""

from __future__ import annotations

import fcntl
import logging
import math
import os
import re
import stat
import sqlite3
import subprocess
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

LOGGER = logging.getLogger("survng.app.recorder")
STAGE = r"\.survng-[0-9a-f]{32}"
OUTPUT = "%09d.mp4"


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
                anchor = contents[len(self.header):]
                self.anchor = float(anchor) if anchor else None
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
    ) -> bool:
        retry = False
        failure = None
        for directory in camera_dir.glob(".survng-*"):
            if directory == active or not re.fullmatch(STAGE, directory.name) or directory.is_symlink():
                continue
            try:
                if not verified(directory / "owner"):
                    retry = True
                    continue
                old = cls(directory, create=False)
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
                paths = old.recovered_tail()
                if paths:
                    queue(paths)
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
        if self.journal.exists():
            with self.journal.open("rb") as journal:
                journal.seek(max(0, journal.seek(0, os.SEEK_END) - 4096))
                if journal.tell():
                    journal.readline()
                for line in journal.readlines()[-64:]:
                    if not line.endswith(b"\n"):
                        continue
                    name, _, end = line.split(b",")
                    paths.add(self._destination(int(name.removesuffix(b".mp4")) + 1, float(end)))
        return sorted(path for path in paths if path.is_file())[-64:]

    def _destination(self, sequence: int, offset: float) -> Path:
        assert self.anchor is not None
        stamp = datetime.fromtimestamp(self.anchor + offset).astimezone()
        folder = self.directory.parent / stamp.strftime("%Y-%m-%d") / stamp.strftime("%H")
        return folder / f"{stamp:%Y%m%d-%H%M%S.%f%z}-{self.generation}-{sequence:09d}.mp4"

    def close(self) -> None:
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
            extra = set(self.directory.iterdir()) - {self.owner, self.journal}
            if not extra:
                break
            if attempt == 3 or any(not path.name.startswith(".nfs") for path in extra):
                raise OSError("unpublished recording remains")
            time.sleep(0.05)
        self.journal.unlink(missing_ok=True)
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
                name, _, end = line.split(b",")
                if name == expected:
                    offset = float(end)
                    if not math.isfinite(offset) or offset < 0:
                        raise ValueError("invalid segment timing")
                    self.cursor = journal.tell()
                    return offset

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
                data = str(anchor).encode()
                if os.pwrite(self.fd, data, len(self.header)) != len(data):
                    raise OSError("incomplete recording anchor")
                os.fsync(self.fd)
                self.anchor = anchor
            cursor = self.cursor
            offset = self._read_offset()
            try:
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
            self.published_paths.append(target)
            self.sequence += 1

    def _checkpoint_and_cleanup(self, queue: Callable[[list[Path]], None]) -> None:
        # The process has exited. Persist the work before removing the last
        # recovery evidence, even when the parent has yet to reap the writer.
        # Consume the shared tail only after commit so the normal stop path
        # cannot enqueue the same probes again after maintenance drains them.
        if self.published_paths:
            queue(list(self.published_paths))
            self.published_paths.clear()
        self.cleanup()

    def run(
        self, process: subprocess.Popen, stop: threading.Event, seconds: float,
        queue: Callable[[list[Path]], None], defer: Callable[[], None],
    ) -> None:
        last_error = -math.inf
        try:
            while True:
                exited = process.poll() is not None
                try:
                    self.publish()
                    if exited:
                        self._checkpoint_and_cleanup(queue)
                        return
                    # Check promptly for the first open, then sleep until
                    # near the expected next cut instead of polling at 10 Hz.
                    delay = 0.1 if self.anchor is None else min(
                        seconds, max(0.5, self.anchor + self.sequence * seconds - time.time() - 0.25)
                    )
                except (OSError, ValueError, OverflowError) as error:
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
                    self._checkpoint_and_cleanup(queue)
                    return
        except (OSError, ValueError, OverflowError, sqlite3.Error) as error:
            defer()
            LOGGER.error("Recording publication incomplete at shutdown (%s)", type(error).__name__)
        finally:
            self.close()
