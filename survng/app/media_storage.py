"""Role-aware placement across independently managed media filesystems."""

from __future__ import annotations

import hashlib
import math
import os
import shutil
import stat
import threading
import time
from dataclasses import dataclass
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from .config import MediaStorageConfig, MediaStorageRole

if TYPE_CHECKING:
    from .volume_identity import VolumeGate

LocationState = Literal["online", "low_space", "unavailable", "not_mounted", "read_only", "full"]
PathPresence = Literal["present", "missing", "unknown"]


def path_presence(path: Path | str) -> PathPresence:
    """Classify whether a media path is a regular file, confirmed missing, or unknown.

    ``Path.is_file()`` collapses transient filesystem errors (ESTALE, EIO,
    permission failures) into False. Storage repair must not treat those as
    confirmed deletions.
    """
    try:
        mode = os.stat(path).st_mode
    except FileNotFoundError:
        return "missing"
    except OSError:
        return "unknown"
    return "present" if stat.S_ISREG(mode) else "missing"


@dataclass(frozen=True, slots=True)
class MediaLocationStatus:
    id: str
    name: str
    path: Path
    roles: tuple[MediaStorageRole, ...]
    state: LocationState
    total_bytes: int = 0
    free_bytes: int = 0
    usable_bytes: int = 0
    reserve_percent: float = 0.0
    priority: int = 100
    filesystem_id: str = ""
    error: str = ""

    @property
    def writable(self) -> bool:
        return self.state in {"online", "low_space"}

    @property
    def below_reserve(self) -> bool:
        return self.state in {"low_space", "full"}


@dataclass(frozen=True, slots=True)
class MediaStorageSnapshot:
    """One coherent health sample for every configured media location."""

    sampled_at: float
    locations: tuple[MediaLocationStatus, ...]
    shared_filesystems: tuple[tuple[str, ...], ...] = ()

    def status(self, location_id: str) -> MediaLocationStatus:
        for location in self.locations:
            if location.id == location_id:
                return location
        raise KeyError(location_id)


class MediaStorageRegistry:
    """Resolve media locations and make stable, bounded placement decisions.

    At least one configured location is required. Single-disk and multi-disk
    installs share the same placement and health path.
    """

    ROLE_DIRECTORIES: dict[MediaStorageRole, str] = {
        "recordings": "recordings",
        "snapshots": "snapshots",
        "motion_audits": "motion_samples",
        "clips": "event_clips",
        "exports": "exports",
    }

    def __init__(self, storage_dir: Path, config: MediaStorageConfig) -> None:
        self.storage_dir = storage_dir.expanduser().resolve(strict=False)
        self.config = config
        self._lock = threading.RLock()
        self._assignments: dict[tuple[str, str], str] = {}
        self._pressure_callback: Callable[[], None] | None = None
        configured = list(config.locations)
        if not configured:
            raise ValueError("media_storage.locations requires at least one location")
        self._locations = {item.id: item for item in configured}
        self._roots = {
            item.id: Path(item.path).expanduser().resolve(strict=False)
            for item in configured
        }

        self._volume_gate: VolumeGate | None = None

    def configure_volume_identity(self, *, database_dir: Path, recording_index_dir: Path) -> None:
        """Bind all roles before any store can recover pending deletions."""
        from .volume_identity import VolumeGate

        with self._lock:
            if self._volume_gate is not None:
                raise RuntimeError("media volume identity already configured")
            self._volume_gate = VolumeGate.for_registry(self, recording_index_dir, database_dir)

    def volume_gate(self, default_dir: Path | None = None) -> VolumeGate:
        """A standalone registry has no manager and never enrolls on lookup."""
        from .volume_identity import VolumeGate, VolumeIdentityStore, identity_db_path

        with self._lock:
            if self._volume_gate is None:
                path = identity_db_path(default_dir or self.storage_dir, list(self._roots.values()))
                store = VolumeIdentityStore(path)
                metadata = default_dir or self.storage_dir
                store.guard_history(self, metadata, metadata)
                self._volume_gate = VolumeGate(store, media_storage=self)
            return self._volume_gate

    @property
    def location_ids(self) -> tuple[str, ...]:
        return tuple(self._locations)

    def status(
        self,
        location_id: str,
        *,
        snapshot: MediaStorageSnapshot | None = None,
    ) -> MediaLocationStatus:
        if snapshot is not None:
            return snapshot.status(location_id)
        location = self._locations[location_id]
        path = self._roots[location_id]
        base = dict(
            id=location.id,
            name=location.name or location.id,
            path=path,
            roles=tuple(location.roles),
            reserve_percent=location.reserve_percent,
            priority=location.priority,
        )
        if not location.enabled:
            return MediaLocationStatus(**base, state="unavailable", error="disabled")
        try:
            if location.require_mount and not self._has_mounted_ancestor(path):
                return MediaLocationStatus(
                    **base,
                    state="not_mounted",
                    error="required mount is absent",
                )
        except OSError as error:
            return MediaLocationStatus(**base, state="unavailable", error=str(error))
        if not path.is_dir():
            return MediaLocationStatus(**base, state="unavailable", error="directory does not exist")
        if not os.access(path, os.W_OK | os.X_OK):
            return MediaLocationStatus(**base, state="read_only", error="directory is not writable")
        try:
            filesystem_id = f"device:{path.stat().st_dev}"
            usage = shutil.disk_usage(path)
        except OSError as error:
            return MediaLocationStatus(**base, state="unavailable", error=str(error))
        reserve = round(usage.total * location.reserve_percent / 100.0)
        usable = max(0, usage.free - reserve)
        return MediaLocationStatus(
            **base,
            state="full" if usage.free <= 0 else "low_space" if usable == 0 else "online",
            error=(
                "filesystem reports no available space"
                if usage.free <= 0 else ""
            ),
            total_bytes=usage.total,
            free_bytes=usage.free,
            usable_bytes=usable,
            filesystem_id=filesystem_id,
        )

    @staticmethod
    def _has_mounted_ancestor(path: Path) -> bool:
        """Return whether *path* resides below a non-root mountpoint.

        Media roots are normally directories such as ``/mnt/media/SurvNG``
        beneath the actual NFS or block-device mount. Requiring that exact
        directory to be a mountpoint rejects that safe and common layout.
        Walking parents also preserves the fail-closed behavior: if the
        external mount disappears, only the filesystem root remains and the
        configured location is rejected rather than written through.
        """
        current = path.resolve(strict=False)
        filesystem_root = Path(current.anchor)
        # ismount() alone hides failed stat calls as False. Check the
        # device boundary explicitly so I/O failures reach the caller.
        while True:
            try:
                device = current.stat().st_dev
                break
            except FileNotFoundError:
                if current == filesystem_root:
                    raise
                current = current.parent
        while current != filesystem_root:
            parent_device = current.parent.stat().st_dev
            if device != parent_device or os.path.ismount(current):
                return True
            current = current.parent
            device = parent_device
        return False

    def health_snapshot(self) -> MediaStorageSnapshot:
        """Sample each location once and report roots sharing one filesystem."""
        locations = tuple(self.status(location_id) for location_id in self.location_ids)
        by_filesystem: dict[str, list[str]] = {}
        for location in locations:
            if location.filesystem_id:
                by_filesystem.setdefault(location.filesystem_id, []).append(location.id)
        shared = tuple(
            tuple(sorted(location_ids))
            for _filesystem_id, location_ids in sorted(by_filesystem.items())
            if len(location_ids) > 1
        )
        return MediaStorageSnapshot(
            sampled_at=time.time(),
            locations=locations,
            shared_filesystems=shared,
        )

    def statuses(
        self,
        *,
        snapshot: MediaStorageSnapshot | None = None,
    ) -> list[MediaLocationStatus]:
        sampled = snapshot or self.health_snapshot()
        return list(sampled.locations)

    def configured_roots_for(self, role: MediaStorageRole) -> list[Path]:
        """Return configured role roots without probing their filesystems."""
        directory = self.ROLE_DIRECTORIES[role]
        return [
            self._roots[location_id] / directory
            for location_id, location in self._locations.items()
            if role in location.roles
        ]

    def linked_roots_for(self, role: MediaStorageRole) -> tuple[tuple[Path, Path], ...]:
        """Pair each configured symlink spelling with its resolved role directory."""
        directory = self.ROLE_DIRECTORIES[role]
        pairs = []
        for location_id, location in self._locations.items():
            if role not in location.roles:
                continue
            configured = Path(location.path).expanduser().absolute()
            root = self._roots[location_id]
            if configured != root:
                pairs.append((configured / directory, root / directory))
        return tuple(pairs)

    def roots_for(
        self,
        role: MediaStorageRole,
        *,
        writable_only: bool = False,
        snapshot: MediaStorageSnapshot | None = None,
    ) -> list[Path]:
        if not writable_only:
            return self.configured_roots_for(role)
        statuses = [
            item
            for item in self.statuses(snapshot=snapshot)
            if role in item.roles
        ]
        statuses = [item for item in statuses if item.writable]
        directory = self.ROLE_DIRECTORIES[role]
        return [item.path / directory for item in statuses]

    def set_pressure_callback(self, callback: Callable[[], None] | None) -> None:
        """Register the shared retention worker's nonblocking wakeup."""
        with self._lock:
            self._pressure_callback = callback

    def choose(
        self, role: MediaStorageRole, assignment_key: str, *, excluded: frozenset[str] = frozenset(),
    ) -> MediaLocationStatus:
        cache_key = (role, assignment_key)
        snapshot = self.health_snapshot()
        with self._lock:
            pressure_callback = self._pressure_callback
        # Notification must not do cleanup or acquire the registry lock: writes
        # continue while the one retention worker reclaims eligible footage.
        if pressure_callback is not None and any(item.below_reserve for item in snapshot.locations):
            pressure_callback()
        with self._lock:
            previous = self._assignments.get(cache_key)
            if previous is not None and previous not in excluded:
                status = self.status(previous, snapshot=snapshot)
                if role in status.roles and status.writable:
                    return status
            candidates = [
                item for item in self.statuses(snapshot=snapshot)
                if role in item.roles and item.writable and item.id not in excluded
            ]
            if not candidates:
                details = "; ".join(
                    f"{item.name}: {'unverified volume' if item.id in excluded else item.error or item.state}"
                    for item in self.statuses(snapshot=snapshot)
                    if role in item.roles
                )
                suffix = f" ({details})" if details else ""
                raise OSError(f"no writable media location supports {role}{suffix}")
            if self.config.placement == "priority":
                selected = max(candidates, key=lambda item: (item.priority, item.free_bytes, item.id))
            else:
                def balanced_score(item: MediaLocationStatus) -> tuple[float, int, str]:
                    digest = hashlib.sha256(
                        f"{role}:{assignment_key}:{item.id}".encode()
                    ).digest()
                    unit = (int.from_bytes(digest[:8], "big") + 1) / (2**64 + 1)
                    weight = max(
                        1.0,
                        item.free_bytes * max(1, item.priority) / 100.0,
                    )
                    return (weight / -math.log(unit), item.priority, item.id)

                selected = max(
                    candidates,
                    key=balanced_score,
                )
            self._assignments[cache_key] = selected.id
            return selected

    def directory(
        self,
        role: MediaStorageRole,
        assignment_key: str,
        *relative: str,
        create: bool = True,
    ) -> Path:
        excluded: frozenset[str] = frozenset()
        while True:
            selected = self.choose(role, assignment_key, excluded=excluded)
            if not create:
                break
            root_stat = selected.path.stat()
            if self.volume_gate().enroll(selected.path):
                break
            # Verify outside the registry lock. An unverified sticky target
            # must not prevent another healthy location accepting the write.
            excluded = excluded | {selected.id}
        directory = selected.path / self.ROLE_DIRECTORIES[role]
        if relative:
            directory = directory.joinpath(*relative)
        if create:
            directory.mkdir(parents=True, exist_ok=True)
            if not os.path.samestat(root_stat, selected.path.stat()):
                raise OSError("media location changed during placement")
        return directory

    def contains(self, path: Path, role: MediaStorageRole | None = None) -> bool:
        resolved = path.expanduser().resolve(strict=False)
        for location_id, location in self._locations.items():
            if role is not None and role not in location.roles:
                continue
            root = self._roots[location_id]
            if role is not None:
                root /= self.ROLE_DIRECTORIES[role]
            try:
                resolved.relative_to(root.resolve(strict=False))
            except ValueError:
                continue
            return True
        return False

    def location_id_for(self, path: Path, role: MediaStorageRole | None = None) -> str | None:
        resolved = path.expanduser().resolve(strict=False)
        for location_id, location in self._locations.items():
            if role is not None and role not in location.roles:
                continue
            root = self._roots[location_id]
            if role is not None:
                root /= self.ROLE_DIRECTORIES[role]
            try:
                resolved.relative_to(root.resolve(strict=False))
            except ValueError:
                continue
            return location_id
        return None

    def payload(
        self,
        *,
        snapshot: MediaStorageSnapshot | None = None,
    ) -> dict[str, object]:
        sampled = snapshot or self.health_snapshot()
        return {
            "placement": self.config.placement,
            "sampled_at": sampled.sampled_at,
            "shared_filesystems": [list(group) for group in sampled.shared_filesystems],
            "locations": [
                {
                    "id": item.id,
                    "name": item.name,
                    "path": str(item.path),
                    "roles": list(item.roles),
                    "state": item.state,
                    "writable": item.writable,
                    "below_reserve": item.below_reserve,
                    "total_bytes": item.total_bytes,
                    "free_bytes": item.free_bytes,
                    "usable_bytes": item.usable_bytes,
                    "reserve_percent": item.reserve_percent,
                    "priority": item.priority,
                    "filesystem_id": item.filesystem_id,
                    "error": item.error,
                }
                for item in sampled.locations
            ],
        }
