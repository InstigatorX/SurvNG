"""Expected-volume identity for destructive media decisions.

A witness file on the location root is paired with a token stored off that
volume. Once an identity exists, a missing or mismatched witness preserves
every row. A mounted replacement disk is not enrolled by the delete path.
Historical paths with uncertain enrollment require verification before either
a placement or a cleanup can trust the visible disk.
"""

from __future__ import annotations

import contextvars
import logging
import os
import secrets
import sqlite3
import stat
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Literal

from .main_database import closing_connection_factory
from .schema_bootstrap import schema_bootstrap
from .schema_migrations import migrate_schema, preflight_schema
from .media_storage import MediaStorageRegistry, path_presence


LOGGER = logging.getLogger(__name__)
WITNESS_NAME = ".survng-volume"
VolumeVerdict = Literal["confirmed_absent", "present", "unavailable", "unknown"]

# Test hook. Runs after the segment stat and before the final witness read,
# while the location directory descriptor is still open.
before_final_witness: contextvars.ContextVar[Callable[[int], None] | None] = (
    contextvars.ContextVar("survng_before_final_witness", default=None)
)


class VolumeStoreUnavailable(OSError):
    """The off-volume identity database cannot be read. Preserve rows."""


@dataclass(frozen=True, slots=True)
class VolumeIdentity:
    root: str
    token: str
    external: bool
    # Provenance belongs to the store, not the identity being compared.
    history_verified: bool = field(default=False, compare=False)


def identity_db_path(anchor: Path, media_roots: list[Path]) -> Path | None:
    """Return an identity-database path that is not inside a media root.

    ``anchor`` is a directory, even when its name contains dots. None means every
    candidate sits on a media volume, so callers must not invent an identity
    there during an outage.
    """
    resolved = anchor.expanduser().resolve(strict=False)
    for root in media_roots:
        root_resolved = Path(root).expanduser().resolve(strict=False)
        try:
            resolved.relative_to(root_resolved)
        except ValueError:
            continue
        return None
    return resolved / "volume-identity.sqlite3"


def _abspath(path: Path | str) -> Path:
    return Path(os.path.abspath(path))


def _relative(path: Path, root: Path) -> str | None:
    try:
        relative = _abspath(path).relative_to(_abspath(root))
    except ValueError:
        return None
    text = relative.as_posix()
    if text.startswith("../") or text == ".." or text.startswith("/"):
        return None
    return text


def _open_dir(root: Path) -> int | None:
    try:
        return os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    except OSError:
        return None


def _read_witness(dir_fd: int) -> str | None:
    try:
        fd = os.open(WITNESS_NAME, os.O_RDONLY, dir_fd=dir_fd)
    except OSError:
        return None
    try:
        chunks: list[bytes] = []
        while True:
            block = os.read(fd, 128)
            if not block:
                break
            chunks.append(block)
            if sum(len(item) for item in chunks) > 128:
                return None
        text = b"".join(chunks).decode("ascii", errors="strict").strip()
    except (OSError, UnicodeError):
        return None
    finally:
        os.close(fd)
    return text or None


def _write_witness(dir_fd: int, token: str, *, overwrite: bool) -> bool:
    flags = os.O_WRONLY | os.O_CREAT | (os.O_TRUNC if overwrite else os.O_EXCL)
    try:
        fd = os.open(WITNESS_NAME, flags, 0o644, dir_fd=dir_fd)
    except OSError:
        return False
    try:
        os.write(fd, token.encode("ascii"))
    except OSError:
        return False
    finally:
        os.close(fd)
    return True


def _stat_fd(dir_fd: int, relative: str) -> Literal["present", "missing", "unknown"]:
    try:
        mode = os.stat(relative, dir_fd=dir_fd).st_mode
    except FileNotFoundError:
        return "missing"
    except OSError:
        return "unknown"
    return "present" if stat.S_ISREG(mode) else "missing"


def _mounted(root: Path) -> bool:
    # The registry checks the root itself as well as non-root ancestors.
    # Propagate probe errors so they cannot authorize local deletion.
    return MediaStorageRegistry._has_mounted_ancestor(root)


def _has_media_history(
    path: Path, root: Path, storage_dir: Path, fields: tuple[tuple[str, str], ...],
    *, unlocated_exports: bool = False,
) -> bool:
    """Inspect pre-bootstrap metadata without opening any store for recovery.

    Compare stored paths lexically. Resolving old paths through whatever disk
    happens to be present would let that disk influence the ownership check.
    """
    try:
        path.stat()
    except FileNotFoundError:
        return False
    with sqlite3.connect(
        path.absolute().as_uri() + "?mode=ro", uri=True, timeout=2,
        factory=closing_connection_factory("volume_identity"),
    ) as conn:
        conn.execute("begin")
        tables = {row[0] for row in conn.execute("select name from sqlite_master where type='table'")}
        relative = "." if storage_dir.is_relative_to(root) else os.path.relpath(root, storage_dir)
        for table, field in fields:
            if table not in tables:
                continue
            # Fields are static schema names. Keep the partial-index predicate
            # and stop on the first match, even for a large recording index.
            for prefix in (str(root), relative):
                if prefix == ".":
                    predicate = f"substr({field},1,1) != '/'"
                    args: tuple[str, ...] = ()
                else:
                    predicate = f"{field} >= ? and {field} < ?"
                    # "/" sorts immediately before "0" under SQLite BINARY.
                    args = (prefix + "/", prefix + "0")
                if conn.execute(
                    f"select 1 from {table} where {field} != '' and {predicate} limit 1", args,
                ).fetchone():
                    return True
        # Interrupted jobs can leave a manifest or partial before output_path
        # is durable. Their recovery searches every configured export root.
        if unlocated_exports and "media_exports" in tables:
            return conn.execute(
                "select 1 from media_exports where output_path='' and status != 'queued' limit 1"
            ).fetchone() is not None
    return False


_EVENT_PATHS = (
    ("media_deletion_claims", "path"), ("events", "snapshot_path"),
    ("scene_snapshot_assets", "snapshot_path"), ("scene_observations", "snapshot_path"),
    ("scene_evidence_images", "snapshot_path"), ("motion_audits", "snapshot_path"),
    ("acquired_samples", "snapshot_path"), ("acquired_observations", "snapshot_path"),
    ("events", "recording_path"), ("scene_observations", "recording_path"),
    ("acquired_observations", "recording_path"), ("acquired_samples", "recording_path"),
)


class VolumeIdentityStore:
    """Token store that must stay reachable when a media root is not."""

    def __init__(self, path: Path | None) -> None:
        self.path = path
        self._initialized = False
        self._schema_lock = threading.Lock()
        self._blocked: set[Path] = set()
        self._unverified: set[Path] = set()
        self._checked_empty: set[Path] = set()
        self._prior_mounts: set[Path] = set()
        self._imported: set[Path] = set()
        self._local_roots: dict[Path, os.stat_result] = {}

    def guard_history(self, registry: MediaStorageRegistry, database_dir: Path, index: Path) -> None:
        """A v1 token can have been enrolled after the files it appears to own."""
        for location_id, root in registry._roots.items():
            try:
                identity = self.get(root)
                if identity is not None:
                    if identity.history_verified:
                        continue
                    # The pre-migration recorder tracked mounted disks in the
                    # separate index. A v1 fallback store or today's mount
                    # requirement alone cannot supply that prior evidence.
                    if root in self._prior_mounts and registry._locations[location_id].require_mount:
                        self._confirm_history(identity)
                        continue
                storage = registry.storage_dir
                # In the default local layout, moving the media root also
                # moves both metadata directories. Pin the directory for this
                # process. Mounted media still require an off-volume anchor.
                if self.path is None and all(
                    folder.resolve().is_relative_to(root) for folder in (database_dir, index)
                ):
                    self._local_roots[root] = root.stat()
                    continue
                if not (
                    _has_media_history(database_dir / "survng.sqlite3", root, storage, _EVENT_PATHS)
                    or _has_media_history(
                        database_dir / "exports.sqlite3", root, storage, (("media_exports", "output_path"),),
                        unlocated_exports="exports" in registry._locations[location_id].roles,
                    )
                    or _has_media_history(index / "recordings.sqlite3", root, storage, (("recordings", "path"),))
                ):
                    if identity is None:
                        self._checked_empty.add(root)
                    else:
                        self._confirm_history(identity)
                    continue
            except (sqlite3.Error, OSError) as exc:
                LOGGER.error("Cannot inspect existing media records for %s: %s", root, exc)
                self._blocked.add(root)
                continue
            LOGGER.warning(
                "Historical media at %s has no verified identity. An older automatic enrollment "
                "may postdate these records. Placement and cleanup deferred. Verify the original "
                "volume before reconciliation (docs/storage.md)", root,
            )
            self._unverified.add(root)

    def _confirm_history(self, identity: VolumeIdentity) -> None:
        with self._connect() as conn:
            result = conn.execute(
                "update volume_identity set history_verified=1 where root=? and token=? and external=?",
                (identity.root, identity.token, int(identity.external)),
            )
            if result.rowcount != 1:
                raise VolumeStoreUnavailable("volume identity changed during verification")

    def needs_verification(self, root: Path) -> bool:
        return root in self._unverified

    def import_legacy(self, path: Path | None, roots: list[Path]) -> None:
        """Read pre-upgrade index tokens without modifying the old file."""
        if path is None or path == self.path or self.path is None:
            return
        try:
            try:
                path.stat()
                if self.path.exists() and self.path.samefile(path):
                    return
            except FileNotFoundError:
                return
            with sqlite3.connect(
                path.as_uri() + "?mode=ro", uri=True, timeout=5.0,
                factory=closing_connection_factory("volume_identity"),
            ) as legacy:
                version = preflight_schema(legacy, "volume_identity")
                for root in roots:
                    row = legacy.execute(
                        "SELECT token, external FROM volume_identity WHERE root = ?", (str(root),)
                    ).fetchone()
                    if row is None:
                        continue
                    token, external = row
                    self._insert(root, token, external=bool(external), history_verified=False)
                    current = self.get(root)
                    self._imported.add(root)
                    if current is None or (current.token, current.external) != (token, bool(external)):
                        self._blocked.add(root)
                        LOGGER.error("Conflicting media volume identities for %s; cleanup blocked", root)
                    elif version == 0 and external:
                        self._prior_mounts.add(root)
        except (OSError, sqlite3.Error) as error:
            LOGGER.error("Cannot verify volume identities in %s: %s", path, error)
            self._blocked.update(roots)

    def get(self, root: Path) -> VolumeIdentity | None:
        if root in self._blocked:
            raise VolumeStoreUnavailable("unresolved legacy volume identity")
        if self.path is None:
            original = self._local_roots.get(root)
            if original is not None and not os.path.samestat(original, root.stat()):
                raise VolumeStoreUnavailable("local media root changed")
            return None
        key = str(_abspath(root))
        try:
            with self._connect() as connection:
                row = connection.execute(
                    "SELECT root, token, external, history_verified FROM volume_identity WHERE root = ?",
                    (key,),
                ).fetchone()
        except sqlite3.Error as error:
            raise VolumeStoreUnavailable(str(error)) from error
        if row is None:
            return None
        return VolumeIdentity(str(row[0]), str(row[1]), bool(row[2]), row[3] == 1)

    def note_mounted(self, root: Path) -> None:
        """Remember a volume the first time this process sees it mounted.

        An identity that already exists is left alone, including when the
        witness is missing or belongs to a different disk.
        """
        try:
            if self.path is None or self.get(root) is not None:
                return
        except VolumeStoreUnavailable:
            return
        dir_fd = _open_dir(root)
        if dir_fd is None:
            return
        try:
            self.bind_volume(root, dir_fd, mounted=True)
        except OSError:
            return
        finally:
            os.close(dir_fd)

    def bind_volume(self, root: Path, dir_fd: int, *, mounted: bool) -> None:
        """Pair a first placement with the inspected root, never replacing a token."""
        if self.path is None or self.needs_verification(root) or _mounted(root) != mounted:
            return
        if not os.path.samestat(os.fstat(dir_fd), root.stat()):
            return
        current = _read_witness(dir_fd)
        token = current or secrets.token_hex(16)
        if current is None and not _write_witness(dir_fd, token, overwrite=False):
            return
        self._insert(root, token, external=mounted, history_verified=root in self._checked_empty)

    def reconcile(self, root: Path, *, require_mount: bool, replace_unverified: bool = False) -> bool:
        """Operator action after independent verification of the original disk.

        A mistaken automatic enrollment can only be retired explicitly,
        without copying the replacement token to a different disk.
        """
        if self.path is None:
            return False
        dir_fd = _open_dir(root)
        if dir_fd is None:
            return False
        try:
            mounted = _mounted(root)
            if require_mount and not mounted:
                return False
            existing = self.get(root)
            if replace_unverified:
                if (existing is None or existing.history_verified or root in self._imported
                        or not self.needs_verification(root)):
                    return False
                token = secrets.token_hex(16)
            else:
                if existing is not None:
                    if existing.external != mounted:
                        return False
                    if self.needs_verification(root) and _read_witness(dir_fd) != existing.token:
                        return False
                token = existing.token if existing is not None else secrets.token_hex(16)
            if not os.path.samestat(os.fstat(dir_fd), root.stat()) or _mounted(root) != mounted:
                return False
            if not _write_witness(dir_fd, token, overwrite=not replace_unverified):
                return False
            self._upsert(root, token, external=mounted)
            self._unverified.discard(root)
            return True
        except OSError:
            return False
        finally:
            os.close(dir_fd)

    def _connect(self) -> sqlite3.Connection:
        if self.path is None:
            raise VolumeStoreUnavailable("volume identity database is not configured")
        try:
            if not self._initialized:
                self.path.parent.mkdir(parents=True, exist_ok=True)
            connection = sqlite3.connect(
                self.path.absolute().as_uri() + ("?mode=rw" if self._initialized else "?mode=rwc"),
                uri=True, timeout=5.0, factory=closing_connection_factory("volume_identity"),
            )
        except OSError as error:
            raise VolumeStoreUnavailable(str(error)) from error
        try:
            if not self._initialized:
                with self._schema_lock:
                    if not self._initialized:
                        with schema_bootstrap(self.path):
                            self._initialize(connection)
                        self._initialized = True
            return connection
        except BaseException:
            connection.close()
            raise

    @staticmethod
    def _initialize(connection: sqlite3.Connection) -> None:
        preflight_schema(connection, "volume_identity")
        connection.execute(
            "CREATE TABLE IF NOT EXISTS volume_identity ("
            "root TEXT PRIMARY KEY, token TEXT NOT NULL, external INTEGER NOT NULL)"
        )
        migrate_schema(connection, "volume_identity")

    def _insert(self, root: Path, token: str, *, external: bool, history_verified: bool) -> None:
        key = str(_abspath(root))
        try:
            with self._connect() as connection:
                connection.execute(
                    "INSERT OR IGNORE INTO volume_identity (root, token, external, history_verified) VALUES (?, ?, ?, ?)",
                    (key, token, int(external), int(history_verified)),
                )
        except sqlite3.Error as error:
            raise VolumeStoreUnavailable(str(error)) from error

    def _upsert(self, root: Path, token: str, *, external: bool) -> None:
        key = str(_abspath(root))
        try:
            with self._connect() as connection:
                connection.execute(
                    """
                    INSERT INTO volume_identity (root, token, external, history_verified) VALUES (?, ?, ?, 1)
                    ON CONFLICT(root) DO UPDATE SET token = excluded.token, external = excluded.external, history_verified = 1
                    """,
                    (key, token, int(external)),
                )
        except sqlite3.Error as error:
            raise VolumeStoreUnavailable(str(error)) from error


class VolumeGate:
    """Final same-mount check used immediately before a destructive decision."""

    def __init__(
        self,
        store: VolumeIdentityStore,
        *,
        media_storage: MediaStorageRegistry | None = None,
        fallback_root: Path | None = None,
    ) -> None:
        self.store = store
        self.media_storage = media_storage
        self.fallback_root = fallback_root

    @classmethod
    def for_registry(
        cls, registry: MediaStorageRegistry, recording_index_dir: Path, database_dir: Path,
    ) -> VolumeGate:
        # Keep identity with durable metadata so rebuilding the recording
        # index does not forget a disk. Import v2.1 tokens before enrollment.
        roots = list(registry._roots.values())
        index = recording_index_dir.expanduser().resolve(strict=False)
        index_db = identity_db_path(index, roots)
        store = VolumeIdentityStore(identity_db_path(database_dir, roots) or index_db)
        store.import_legacy(index_db, roots)
        if index.suffix:
            # Older releases interpreted a dotted index directory as a file.
            store.import_legacy(identity_db_path(index.parent, roots), roots)
        store.guard_history(registry, database_dir.expanduser(), index)
        gate = cls(store, media_storage=registry)
        for location_id, root in registry._roots.items():
            location = registry._locations[location_id]
            if store.path is None and location.require_mount:
                LOGGER.error(
                    "Cannot verify required mount %s. Set database_dir or recording_index_dir "
                    "outside the media roots to enable verified media access", root,
                )
            if location.enabled:
                gate.enroll(root, placement=False)
        return gate

    def enroll(self, root: Path, *, placement: bool = True) -> bool:
        """Verify every placement, including a previously local directory.

        At startup an empty mountpoint must stay eligible for a late mount.
        Once we place local media, bind that disk too so a later mount
        cannot inherit its references. Never enroll from a lookup.
        """
        dir_fd = _open_dir(root)
        if dir_fd is None:
            return False
        try:
            identity = self.store.get(root)
            if self.store.needs_verification(root):
                return False
            mounted = _mounted(root)
            if not mounted and self._require_mount(root):
                return False
            if identity is None and (mounted or (placement and self.store.path is not None)):
                self.store.bind_volume(root, dir_fd, mounted=mounted)
                identity = self.store.get(root)
                if identity is None:
                    return False
            if identity is not None:
                if identity.external != mounted or _read_witness(dir_fd) != identity.token:
                    return False
            return os.path.samestat(os.fstat(dir_fd), root.stat())
        except OSError:
            # A transient outage must not prevent the other disks starting.
            return False
        finally:
            os.close(dir_fd)

    def verdict(
        self,
        path: Path | str,
        *,
        presence: Callable[[Path | str], str] | None = None,
    ) -> VolumeVerdict:
        return self._check(Path(path), presence=presence, remove=False)

    def unlink(self, path: Path, *, missing_ok: bool = False) -> None:
        """Remove relative to the verified root, even if its mount changes."""
        verdict = self._check(path, presence=None, remove=True)
        if verdict == "confirmed_absent":
            if missing_ok:
                return
            raise FileNotFoundError(str(path))
        if verdict != "present":
            raise VolumeStoreUnavailable(f"cannot remove media: {verdict}")

    def _check(
        self, file_path: Path, *, presence: Callable[[Path | str], str] | None, remove: bool,
    ) -> VolumeVerdict:
        root = self.root_for(file_path)
        if root is None:
            if self.media_storage is None and not remove:
                return self._local_verdict(file_path, presence or path_presence)
            return "unavailable"
        try:
            identity = self.store.get(root)
            if self.store.needs_verification(root):
                return "unavailable"
            if self.media_storage is not None:
                mounted = _mounted(root)
                if not mounted and self._require_mount(root):
                    return "unavailable"
                if mounted != (identity.external if identity is not None else False):
                    return "unavailable"
        except OSError:
            return "unavailable"
        relative = _relative(file_path, root)
        checker = presence or path_presence
        if relative is None:
            if self.media_storage is None and not remove:
                return self._local_verdict(file_path, checker)
            return "unavailable"
        if identity is None:
            try:
                if not root.is_dir():
                    return "unavailable"
            except OSError:
                return "unavailable"
            verdict = self._local_verdict(file_path, checker)
            if remove and verdict == "present":
                file_path.unlink()
            return verdict
        dir_fd = _open_dir(root)
        if dir_fd is None:
            return "unavailable"
        try:
            verdict = _fd_verdict(dir_fd, relative, identity.token)
            # A swap after opening root leaves the old descriptor valid. Do
            # not classify the new path using the displaced disk's contents.
            try:
                if not os.path.samestat(os.fstat(dir_fd), root.stat()):
                    return "unavailable"
            except OSError:
                return "unavailable"
            if remove and verdict == "present":
                os.unlink(relative, dir_fd=dir_fd)
            return verdict
        finally:
            os.close(dir_fd)

    def root_for(self, path: Path) -> Path | None:
        if self.media_storage is not None:
            for role in ("recordings", "snapshots", "motion_audits", "clips", "exports"):
                location_id = self.media_storage.location_id_for(path, role)
                if location_id is not None:
                    return self.media_storage._roots[location_id]
            location_id = self.media_storage.location_id_for(path)
            if location_id is not None:
                return self.media_storage._roots[location_id]
        if self.fallback_root is not None:
            try:
                _abspath(path).relative_to(_abspath(self.fallback_root))
            except ValueError:
                return None
            return self.fallback_root
        return None

    def _require_mount(self, root: Path) -> bool:
        if self.media_storage is None:
            return False
        # Match the registry's resolved roots (what root_for returns), not the
        # configured string: "~" or a symlinked path would never compare
        # equal and silently drop the mount requirement.
        root_abs = _abspath(root)
        for location_id, location in self.media_storage._locations.items():
            if _abspath(self.media_storage._roots[location_id]) == root_abs:
                return bool(location.require_mount)
        return False

    @staticmethod
    def _local_verdict(path: Path, presence: Callable[[Path | str], str]) -> VolumeVerdict:
        presence_value = presence(path)
        if presence_value == "present":
            return "present"
        if presence_value == "missing":
            return "confirmed_absent"
        return "unknown"


def _fd_verdict(dir_fd: int, relative: str, token: str) -> VolumeVerdict:
    if _read_witness(dir_fd) != token:
        return "unavailable"
    presence = _stat_fd(dir_fd, relative)
    hook = before_final_witness.get()
    if hook is not None:
        hook(dir_fd)
    if _read_witness(dir_fd) != token:
        return "unavailable"
    if presence == "missing":
        return "confirmed_absent"
    if presence == "present":
        return "present"
    return "unknown"
