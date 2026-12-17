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
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from functools import cache
from io import BufferedReader
from itertools import islice
from pathlib import Path
from typing import NamedTuple

from .crop_schema import referenced

BATCH_SIZE = 32
DAY_ENTRY_LIMIT = 16_384
QUARANTINE = ".retiring"
_DIR_FLAGS = os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW
_CAMERA = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
_DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_CROP = re.compile(r"[0-9]+-[0-9a-f]{32}\.jpg")
# Releases before the recovery journal named crops by event, nanosecond clock
# and index. A name this long keeps the whole reference key (see crop_schema)
# inside the day folder and file name, whatever the spelling of the root.
_LEGACY_CROP = re.compile(r"[0-9]+-[0-9]{19}-[0-9]+\.jpg")
_LEGACY_LIMIT = 8 << 20


def _digest(*parts: object) -> str:
    return hashlib.sha256(repr(parts).encode()).hexdigest()


@dataclass(frozen=True)
class Folder:
    path: Path
    fd: int
    identity: str


class _Witness(NamedTuple):
    folder: str
    original: str
    moved: str
    content: str
    # A pending write has both a reserved empty inode and an expected payload.
    writing: str = ""


def _owned(info: os.stat_result) -> bool:
    return info.st_uid == os.geteuid() and not info.st_mode & 0o022


@contextmanager
def _open_folder(root: Path, camera: str, day: str, create: bool) -> Iterator[Folder]:
    """Pin each directory below the trusted database directory, refusing symlinks."""
    if not _CAMERA.fullmatch(camera) or not _DAY.fullmatch(day):
        raise ValueError("invalid crop directory")
    with ExitStack() as stack:
        fd = os.open(root.parent, _DIR_FLAGS)
        stack.callback(os.close, fd)
        parent = os.fstat(fd)
        if not _owned(parent):
            raise OSError("unsafe face database directory")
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
            if info.st_dev != parent.st_dev or not _owned(info):
                raise OSError("unsafe crop directory")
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


def _relocated(path: str, info: os.stat_result) -> str:
    # Moving a file changes ctime. Bind the other attributes to the original
    # path and verify the payload as well when resuming a moved claim.
    return _digest(path, info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)


def _single_file(info: os.stat_result) -> bool:
    return stat.S_ISREG(info.st_mode) and info.st_nlink == 1


def located(root: Path, path: str | Path) -> Path | None:
    """Map a stored spelling of the crop directory onto the trusted root.

    Earlier releases stored the configured spelling, which can be relative or
    pass through a symlink. Only the prefix above the camera folder is
    resolved. The camera, day and file names are kept as stored and are still
    opened without following links. Every release stored a normalized path.
    Refuse any other form: it would not share its reference key.
    """
    target = Path(path)
    if str(target) != str(path):
        return None
    stored = target.parent.parent.parent
    if stored != root:
        try:
            if stored.resolve(strict=True) != root:
                return None
        except (OSError, RuntimeError, ValueError):
            return None
    return root / target.parent.parent.name / target.parent.name / target.name


def servable(root: Path, path: Path) -> bool:
    """Only direct references are supported. Never resolve a symlink to a different crop."""
    if path.parent.parent.parent != root or path.suffix != ".jpg":
        return False
    try:
        with _open_folder(root, path.parent.parent.name, path.parent.name, False) as day:
            return _single_file(os.stat(path.name, dir_fd=day.fd, follow_symlinks=False))
    except (OSError, ValueError):
        return False


def _require_claim(conn: sqlite3.Connection, path: str, witness: str, attempts: int) -> None:
    # Restored triggers and column conflict policies can silently ignore or
    # alter an insert. A matching pre-existing claim can also change zero rows.
    row = conn.execute(
        "select witness,attempts from face_crop_deletions where crop_path collate binary=?", (path,)).fetchone()
    if row is None or tuple(row) != (witness, attempts):
        raise sqlite3.IntegrityError("missing or altered face crop cleanup claim")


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
        content = hashlib.sha256(data).hexdigest()
        reservation = ":".join(_Witness(
            directory.identity, _identity(path, empty), _relocated(path, empty),
            content, _digest(path, empty.st_dev, empty.st_ino, len(data)),
        ))
        conn.execute("insert into face_crop_deletions(crop_path,witness,attempts) values(?,?,0)", (path, reservation))
        _require_claim(conn, path, reservation, 0)
        conn.commit()
        with os.fdopen(fd, "wb", closefd=False) as output:
            output.write(data)
            output.flush()
            os.fsync(fd)
        info = os.fstat(fd)
        if not _single_file(info) or info.st_size != len(data):
            raise OSError("unexpected crop file after writing")
        return path, ":".join(_Witness(directory.identity, _identity(path, info), _relocated(path, info), content))
    finally:
        os.close(fd)


def _unchanged(directory: Folder, name: str, identity: str) -> bool:
    # A pinned directory could have moved away from the configured location.
    day = directory.path
    with _open_folder(day.parent.parent, day.parent.name, day.name, False) as current:
        if current.identity != directory.identity:
            return False
        info = os.stat(name, dir_fd=current.fd, follow_symlinks=False)
        return _single_file(info) and _owned(info) and _identity(str(day / name), info) == identity


def publish(conn: sqlite3.Connection, directory: Folder, path: str, witness: str) -> None:
    """Transfer a staged claim to the capture row in the same transaction."""
    claim = _Witness(*witness.split(":"))
    if directory.identity != claim.folder or not _unchanged(directory, Path(path).name, claim.original):
        raise OSError("face crop changed before commit")
    if conn.execute("delete from face_crop_deletions where crop_path collate binary=?", (path,)).rowcount != 1:
        raise sqlite3.IntegrityError("lost face crop reservation")


def verify_claims(conn: sqlite3.Connection, claims: list[sqlite3.Row]) -> None:
    """Check the same claims before retiring references and after all trigger effects."""
    for claim in claims:
        _require_claim(conn, *claim)


def retire(conn: sqlite3.Connection, events: list[int]) -> list[sqlite3.Row]:
    """Delete the selected references only once every original crop has a claim."""
    marks = ",".join("?" * len(events))
    # A negative attempt count holds unverified legacy names out of the
    # automatic queue. Never infer permission from a path alone. See adopt.
    claims = conn.execute(
        "select crop_path,crop_witness,case when crop_witness='' then -1 else 0 end "
        f"from face_captures where event_id in ({marks})", events,
    ).fetchall()
    conn.executemany(
        "insert into face_crop_deletions(crop_path,witness,attempts) values(?,?,?) "
        "on conflict(crop_path collate binary) do update set attempts=0 where attempts>0", claims,
    )
    verify_claims(conn, claims)
    if conn.execute(f"delete from face_captures where event_id in ({marks})", events).rowcount != len(claims):
        raise sqlite3.IntegrityError("incomplete face crop retirement")
    return claims


def _leaf(parent: int, name: str) -> os.stat_result | None:
    try:
        return os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return None


def _matches(path: str, claim: _Witness, source: BufferedReader, *, moved: bool) -> bool:
    """Check a pinned file, accounting for a ctime change.

    A rename changes ctime, and so does a metadata-only change in place such
    as repeating the ownership step of the install guide. Either way the same
    inode, size and mtime authorize removal only together with the payload.
    """
    info = os.fstat(source.fileno())
    if not _single_file(info) or not _owned(info):
        return False
    if not moved and _identity(path, info) == claim.original:
        return True
    if _relocated(path, info) == claim.moved:
        if claim.writing:  # Only the empty reservation has this identity.
            return info.st_size == 0
    elif not claim.writing or _digest(path, info.st_dev, info.st_ino, info.st_size) != claim.writing:
        return False
    # A resumed relocation, a ctime change or an interrupted write requires
    # the original JPEG.
    source.seek(0)
    return hashlib.file_digest(source, "sha256").hexdigest() == claim.content


def _remove(day: Folder, private: int, target: Path, claim: _Witness) -> bool:
    """Move the public name out of reach before unlinking the verified inode."""
    name, path = target.name, str(target)
    original, parked = _leaf(day.fd, name), _leaf(private, name)
    present = original or parked
    if present is None:
        return True
    if (original and parked) or not _single_file(present):
        return False
    parent = day.fd if original else private
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    with os.fdopen(fd, "rb") as source:
        if original:
            if not _matches(path, claim, source, moved=False):
                return False
            if not _unchanged(day, name, _identity(path, os.fstat(fd))):
                return False
            # Only the owning service can write this private directory. Its
            # writers hold the same exclusive day lock. Never replace a peer.
            os.rename(name, name, src_dir_fd=day.fd, dst_dir_fd=private)
        if not _matches(path, claim, source, moved=True):
            return False
        parked = os.stat(name, dir_fd=private, follow_symlinks=False)
        if not os.path.samestat(os.fstat(fd), parked) or _leaf(day.fd, name) is not None:
            # A different inode moved at the last moment. Retain both the
            # private file and its journal record for manual reconciliation.
            return False
        os.unlink(name, dir_fd=private)
        return True


def _legacy_witness(day: Folder, target: Path) -> str | None:
    """Describe the file a held legacy claim names. Empty when nothing is left."""
    name, path = target.name, str(target)
    present = _leaf(day.fd, name)
    if present is None:
        # Earlier releases treated a missing crop as already removed.
        return ""
    if not _single_file(present):
        return None
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=day.fd)
    try:
        source = os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)  # A failed wrapper does not take ownership.
        raise
    with source:
        info = os.fstat(fd)
        # Earlier releases only wrote JPEG crops here. Leave anything else held.
        if (not _single_file(info) or not _owned(info) or info.st_size > _LEGACY_LIMIT
                or source.read(2) != b"\xff\xd8"):
            return None
        source.seek(0)
        content = hashlib.file_digest(source, "sha256").hexdigest()
        identity = _identity(path, os.fstat(fd))
        if identity != _identity(path, info) or not _unchanged(day, name, identity):
            return None
        return ":".join(_Witness(day.identity, identity, _relocated(path, info), content))


def adopt(conn: sqlite3.Connection, root: Path, after: bytes = b"") -> bytes:
    """Give held legacy claims the evidence that the automatic queue requires.

    Releases before the journal stored only a path, so a retired legacy crop
    is held. A path alone still authorizes nothing. This records a witness
    only for an unreferenced, single-link JPEG that the service owns, under
    the legacy name form, inside pinned crop folders that only the service
    can write. The claim commits before the normal verified removal runs.
    Other entries stay held. Process one bounded page and return the encoded
    path to resume after, or nothing once the held entries have been walked.
    """
    held = "attempts<0 and witness='' and typeof(crop_path)='text'"
    if not conn.execute(f"select 1 from face_crop_deletions where {held} limit 1").fetchone():
        return b""
    conn.execute("begin immediate")
    # Read and resume by bytes. A damaged row that is not valid text must
    # neither stop this page nor every later one.
    rows = [bytes(path) for (path,) in conn.execute(
        f"select cast(crop_path as blob) from face_crop_deletions where {held} "
        "and crop_path collate binary>cast(? as text) order by crop_path collate binary limit ?",
        (after, BATCH_SIZE))]
    with ExitStack() as stack:
        @cache
        def locked_day(path: Path) -> Folder:
            return stack.enter_context(folder(root, path.parent.name, path.name, create=False))

        for encoded in rows:
            try:
                path = encoded.decode()
            except UnicodeDecodeError:
                continue
            target = located(root, path)
            if (target is None or not _LEGACY_CROP.fullmatch(target.name)
                    or referenced(conn, path) or referenced(conn, str(target))):
                continue
            try:
                witness = _legacy_witness(locked_day(target.parent), target)
            except (OSError, ValueError):
                continue
            if witness is None:
                continue
            if witness:
                change = conn.execute(
                    "update face_crop_deletions set witness=?,attempts=0 "
                    "where crop_path collate binary=? and witness='' and attempts<0", (witness, path))
            else:
                change = conn.execute(
                    "delete from face_crop_deletions "
                    "where crop_path collate binary=? and witness='' and attempts<0", (path,))
            if change.rowcount != 1:
                raise sqlite3.IntegrityError("incomplete face crop cleanup update")
    return rows[-1] if len(rows) == BATCH_SIZE else b""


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
        @cache
        def locked_day(path: Path) -> Folder:
            return stack.enter_context(folder(root, path.parent.name, path.name, create=False))

        @cache
        def quarantine(day: Folder) -> int | None:
            # All servable references are direct and checked by the indexed
            # suffix veto. Also preserve a tampered day on observing a symlink.
            with os.scandir(day.fd) as entries:
                if any(entry.is_symlink() for entry in islice(entries, DAY_ENTRY_LIMIT)):
                    return None
            try:
                os.mkdir(QUARANTINE, mode=0o700, dir_fd=day.fd)
            except FileExistsError:
                pass
            private = os.open(QUARANTINE, _DIR_FLAGS, dir_fd=day.fd)
            stack.callback(os.close, private)
            info = os.fstat(private)
            if not _owned(info) or info.st_mode & 0o077 or info.st_dev != os.fstat(day.fd).st_dev:
                return None
            # Flush both parents once, before acknowledging claims in SQLite.
            stack.callback(os.fsync, day.fd)
            stack.callback(os.fsync, private)
            return private

        def attempt(path: str, witness: str) -> bool:
            if not isinstance(path, str) or not isinstance(witness, str) or referenced(conn, path):
                return False
            target, parts = located(root, path), witness.split(":")
            if target is None or len(parts) != len(_Witness._fields) or referenced(conn, str(target)):
                return False
            # Only an adopted legacy claim may use another spelling of the root.
            if not _LEGACY_CROP.fullmatch(target.name) and (str(target) != path or not _CROP.fullmatch(target.name)):
                return False
            if not _CAMERA.fullmatch(target.parent.parent.name) or not _DAY.fullmatch(target.parent.name):
                return False
            claim = _Witness(*parts)
            day = locked_day(target.parent)
            if day.identity != claim.folder:
                return False
            private = quarantine(day)
            return private is not None and _remove(day, private, target, claim)

        for path, witness in rows:
            try:
                done = attempt(path, witness)
            except OSError:
                # Keep the durable claim. The caller rate-limits warnings.
                done = False
            if done:
                change = conn.execute("delete from face_crop_deletions where crop_path collate binary=?", (path,))
                removed += 1
            else:
                change = conn.execute(
                    "update face_crop_deletions set attempts=attempts+1 where crop_path collate binary=?", (path,))
            if change.rowcount != 1:
                raise sqlite3.IntegrityError("incomplete face crop cleanup update")
    return removed, len(rows) - removed
