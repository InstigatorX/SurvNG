"""Owned face crops and their durable write and retirement records.

All capture writers use unique names and shared directory locks until their
metadata commits. Cleanup takes a nonblocking exclusive lock under SQLite's
writer reservation. It cannot race a live writer or a new database reference.
"""
from __future__ import annotations

import fcntl
import hashlib
import os
import re
import sqlite3
import stat
import uuid
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path

from .crop_schema import referenced

BATCH_SIZE = 32
_DIR_FLAGS = os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW
_CAMERA = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
_DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_CROP = re.compile(r"[0-9]+-[0-9a-f]{32}\.jpg")


def _digest(*parts: object) -> str:
    return hashlib.sha256(repr(parts).encode()).hexdigest()


@dataclass(frozen=True)
class Folder:
    path: Path
    fd: int
    identity: str


@contextmanager
def _open_folder(root: Path, camera: str, day: str, create: bool) -> Iterator[Folder]:
    """Pin each directory below the trusted database directory, refusing symlinks."""
    if not _CAMERA.fullmatch(camera) or not _DAY.fullmatch(day):
        raise ValueError("invalid crop directory")
    with ExitStack() as stack:
        fd = os.open(root.parent, _DIR_FLAGS)
        stack.callback(os.close, fd)
        parent = os.fstat(fd)
        chain = [parent.st_ino]
        for name in (root.name, camera, day):
            if create:
                try:
                    os.mkdir(name, mode=0o700, dir_fd=fd)
                except FileExistsError:
                    pass
                else:
                    os.fsync(fd)
            fd = os.open(name, _DIR_FLAGS, dir_fd=fd)
            stack.callback(os.close, fd)
            info = os.fstat(fd)
            if info.st_dev != parent.st_dev:
                raise OSError("crop path crosses a filesystem boundary")
            chain.append(info.st_ino)
        yield Folder(root / camera / day, fd, _digest(parent.st_dev, chain))


@contextmanager
def folder(root: Path, camera: str, day: str, *, create: bool) -> Iterator[Folder]:
    with _open_folder(root, camera, day, create) as directory:
        # Never wait on a write in progress while holding SQLite's writer lock.
        fcntl.flock(directory.fd, fcntl.LOCK_SH if create else fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield directory


def _identity(path: str, info: os.stat_result) -> str:
    return _digest(path, info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _single_file(info: os.stat_result) -> bool:
    return stat.S_ISREG(info.st_mode) and info.st_nlink == 1


def stage(conn: sqlite3.Connection, directory: Folder, event_id: int, data: bytes) -> tuple[str, str]:
    """Reserve an empty inode, commit its cleanup claim, then write any image bytes."""
    name = f"{int(event_id)}-{uuid.uuid4().hex}.jpg"
    path = str(directory.path / name)
    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory.fd)
    try:
        empty = os.fstat(fd)
        # An interruption may leave the inode either empty or fully written.
        # Match the latter by inode, expected size and JPEG digest. A partial or
        # changed file stays uncertain rather than authorizing a different file.
        reservation = ":".join((
            directory.identity, _identity(path, empty),
            _digest(path, empty.st_dev, empty.st_ino, len(data)), hashlib.sha256(data).hexdigest(),
        ))
        conn.execute("insert into face_crop_deletions(crop_path,witness,attempts) values(?,?,0)", (path, reservation))
        conn.commit()
        with os.fdopen(fd, "wb", closefd=False) as output:
            output.write(data)
            output.flush()
            os.fsync(fd)
        info = os.fstat(fd)
        if not _single_file(info) or info.st_size != len(data):
            raise OSError("unexpected crop file after writing")
        return path, directory.identity + ":" + _identity(path, info)
    finally:
        os.close(fd)


def _unchanged(directory: Folder, name: str, witness: str) -> bool:
    # A pinned directory could have moved away from the configured location.
    day = directory.path
    with _open_folder(day.parent.parent, day.parent.name, day.name, False) as current:
        if current.identity != directory.identity:
            return False
        info = os.stat(name, dir_fd=current.fd, follow_symlinks=False)
        return (_single_file(info)
                and directory.identity + ":" + _identity(str(day / name), info) == witness)


def publish(conn: sqlite3.Connection, directory: Folder, path: str, witness: str) -> None:
    """Transfer a staged claim to the capture row in the same transaction."""
    if not _unchanged(directory, Path(path).name, witness):
        raise OSError("face crop changed before commit")
    if conn.execute("delete from face_crop_deletions where crop_path=?", (path,)).rowcount != 1:
        raise sqlite3.IntegrityError("lost face crop reservation")


def retire(conn: sqlite3.Connection, events: list[int]) -> int:
    marks = ",".join("?" * len(events))
    # A negative attempt count holds unverified legacy names out of the
    # automatic queue. Never infer permission from a path alone.
    return conn.execute(
        "insert into face_crop_deletions(crop_path,witness,attempts) "
        "select crop_path,crop_witness,case when crop_witness='' then -1 else 0 end "
        f"from face_captures where event_id in ({marks}) "
        "on conflict(crop_path) do update set attempts=0 where attempts>0", events,
    ).rowcount


def _remove(root: Path, path: str, witness: str, sync: Callable[[Folder], None]) -> bool:
    """True only after verified deletion or a missing leaf in its original folder."""
    target = Path(path)
    if (str(target) != path or target.parent.parent.parent != root or not _CROP.fullmatch(target.name)
            or not _CAMERA.fullmatch(target.parent.parent.name) or not _DAY.fullmatch(target.parent.name)):
        return False
    parts = witness.split(":")
    with folder(root, target.parent.parent.name, target.parent.name, create=False) as directory:
        if parts[0] != directory.identity or len(parts) not in (2, 4):
            return False
        try:
            info = os.stat(target.name, dir_fd=directory.fd, follow_symlinks=False)
        except FileNotFoundError:
            sync(directory)
            return True
        if not _single_file(info):
            return False
        fingerprint = _identity(path, info)
        if fingerprint != parts[1]:
            if len(parts) != 4 or _digest(path, info.st_dev, info.st_ino, info.st_size) != parts[2]:
                return False
            # Recovery of an interrupted capture, before metadata was published.
            fd = os.open(target.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory.fd)
            with os.fdopen(fd, "rb") as source:
                if (_identity(path, os.fstat(fd)) != fingerprint
                        or hashlib.file_digest(source, "sha256").hexdigest() != parts[3]):
                    return False
        if not _unchanged(directory, target.name, directory.identity + ":" + fingerprint):
            return False
        sync(directory)
        os.unlink(target.name, dir_fd=directory.fd)
        return True


def retry(conn: sqlite3.Connection, root: Path, *, fresh_only: bool = False) -> tuple[int, int]:
    """Process one bounded page, rotating blocked entries behind their peers."""
    predicate = "attempts=0" if fresh_only else "attempts>=0"
    query = f"select crop_path,witness from face_crop_deletions where {predicate} order by attempts limit ?"
    if not conn.execute(query, (1,)).fetchone():
        return 0, 0
    conn.execute("begin immediate")
    rows = conn.execute(query, (BATCH_SIZE,)).fetchall()
    removed = 0
    with ExitStack() as stack:
        dirty = set()

        def sync(directory: Folder) -> None:
            # Flush each parent once before acknowledging the batch in SQLite.
            # A separate open file description keeps no directory lock alive.
            if directory.identity not in dirty:
                fd = os.open(".", _DIR_FLAGS, dir_fd=directory.fd)
                stack.callback(os.close, fd)
                stack.callback(os.fsync, fd)
                dirty.add(directory.identity)

        for path, witness in rows:
            done = False
            if isinstance(path, str) and isinstance(witness, str) and not referenced(conn, path):
                try:
                    done = _remove(root, path, witness, sync)
                except OSError:
                    # Includes a concurrent writer, offline storage and permission errors.
                    # Keep the durable claim. The caller reports a rate-limited warning.
                    done = False
            if done:
                conn.execute("delete from face_crop_deletions where crop_path=?", (path,))
                removed += 1
            else:
                conn.execute("update face_crop_deletions set attempts=attempts+1 where crop_path=?", (path,))
    return removed, len(rows) - removed
