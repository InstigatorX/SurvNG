"""Host-local recording leases shared by incident writers, playback and retention.

Byte ranges on a single permanent metadata inode avoid one file per segment.
A holder uses its own open file description, even on another thread of the
same process. A hash collision can only add a veto. Never replace the sidecar
while a manager is running. Storage I/O and SQLite writes stay separate.
"""
from __future__ import annotations

import errno
import fcntl
import hashlib
import os
import struct
import sys
import threading
import weakref
from pathlib import Path
from typing import TYPE_CHECKING, Iterable

if TYPE_CHECKING:
    from .media_storage import MediaStorageRegistry

# Linux struct flock on 64-bit hosts. On other POSIX hosts use a coarser
# shared/exclusive flock for the whole batch, never process-owned lockf.
_OFD = (sys.platform == "linux" and struct.calcsize("P") == 8
        and hasattr(fcntl, "F_OFD_SETLK") and os.uname().machine in {"x86_64", "aarch64"})
_FLOCK = struct.Struct("@hhqqi4x")
_guard = threading.RLock()
_live: weakref.WeakSet[RecordingLease] = weakref.WeakSet()


class RecordingLease:
    """Close the descriptor to release all its ranges, including on a crash."""

    def __init__(self, path: Path) -> None:
        with _guard:
            self._fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
            _live.add(self)

    def close(self) -> None:
        with _guard:
            self._close()

    def _close(self) -> None:
        if self._fd >= 0:
            fd, self._fd = self._fd, -1
            _live.discard(self)
            os.close(fd)

    def __del__(self) -> None:
        if getattr(self, "_fd", -1) >= 0:
            self.close()

    def __enter__(self) -> RecordingLease:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def acquire(self, key: str, exclusive: bool) -> bool:
        try:
            if _OFD:
                # struct flock uses signed off_t. Reserve the high bits.
                offset = int.from_bytes(hashlib.blake2b(os.fsencode(key), digest_size=8).digest(), "big") >> 2
                kind = fcntl.F_WRLCK if exclusive else fcntl.F_RDLCK
                fcntl.fcntl(self._fd, fcntl.F_OFD_SETLK, _FLOCK.pack(kind, os.SEEK_SET, offset, 1, 0))
            else:
                mode = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
                fcntl.flock(self._fd, mode | fcntl.LOCK_NB)
            return True
        except OSError as error:
            if error.errno in (errno.EAGAIN, errno.EACCES):
                return False
            raise


def _release_in_child() -> None:
    # CLOEXEC does not cover multiprocessing workers that fork without exec.
    # Close only the inherited descriptor. Unlocking would affect the parent.
    try:
        for lease in list(_live):
            lease._close()
    finally:
        _guard.release()


os.register_at_fork(before=_guard.acquire, after_in_parent=_guard.release, after_in_child=_release_in_child)


class RecordingLocks:
    """Nonblocking reservations for resolved, absolute paths in one installation."""

    def __init__(self, directory: Path | None) -> None:
        self.path = directory / ".recording-ownership.lock" if directory is not None else None

    def _acquire(
        self, paths: Iterable[str], *, exclusive: bool, partial: bool,
    ) -> tuple[RecordingLease | None, set[str]]:
        keys = set(paths)
        if not keys or self.path is None:
            return None, set()
        lease = RecordingLease(self.path)
        try:
            held = {key for key in keys if lease.acquire(key, exclusive)}
            if held and (partial or held == keys):
                return lease, held
        except BaseException:
            lease.close()
            raise
        lease.close()
        return None, set()

    def shared_available(self, paths: Iterable[str]) -> tuple[RecordingLease | None, set[str]]:
        return self._acquire(paths, exclusive=False, partial=True)

    def exclusive_available(self, paths: Iterable[str]) -> tuple[RecordingLease | None, set[str]]:
        return self._acquire(paths, exclusive=True, partial=True)

    def shared(self, paths: Iterable[str]) -> RecordingLease | None:
        return self._acquire(paths, exclusive=False, partial=False)[0]

    def exclusive(self, paths: Iterable[str]) -> RecordingLease | None:
        return self._acquire(paths, exclusive=True, partial=False)[0]


def recording_locks(
    storage_dir: Path, metadata_dir: Path, media_storage: MediaStorageRegistry | None,
) -> RecordingLocks:
    # The application binds one metadata database before it constructs the
    # store and recorder, even when the recording index is on another disk.
    if media_storage is not None:
        identity = media_storage.volume_gate(metadata_dir).store.path
        if identity is not None:
            return RecordingLocks(identity.parent)
        # A registry with required mounts but no external metadata anchor
        # must not create a lock file on a possibly displaced mount.
        if any(location.require_mount for location in media_storage.config.locations):
            return RecordingLocks(None)
    # Standalone stores and single-directory local installations.
    return RecordingLocks(storage_dir.resolve())
