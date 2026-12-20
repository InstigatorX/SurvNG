from __future__ import annotations

import math
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


SNAPSHOT_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp"}
SNAPSHOT_MEDIA_TYPES = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
}
DEFAULT_INCIDENT_GAP_SECONDS = 45


def display_confidence(item: dict[str, Any]) -> bool:
    """Hide below-threshold detections, without changing retained evidence or alert policy."""
    if item.get("confidence_eligible") is False:
        return False
    threshold = item.get("confidence_threshold")
    if threshold is None:
        return True  # Legacy evidence did not retain its confidence policy.
    try:
        score, threshold = float(item.get("confidence", 0)), float(threshold)
    except (TypeError, ValueError):
        return False
    return math.isfinite(score) and math.isfinite(threshold) and score >= threshold


def semantic_event_object(item: object) -> bool:
    """Whether the detection occupies a crop index in visual search."""
    return (isinstance(item, dict) and bool(str(item.get("label") or "").strip())
            and item.get("snapshot_visible") is not False)


def incident_subject(item: dict[str, Any]) -> bool:
    """Whether a detection is what an incident is about rather than a bystander.

    A bystander is excluded by zone or confidence policy, or was attributed as
    stationary scene context (a parked car beside the person who walked in).
    """
    return item.get("incident_eligible") is not False and item.get("activity_role") != "scene_context"


def media_path_aliases(
    storage_dir: Path, raw_path: str | Path, *, resolved_root: Path | None = None,
    linked_roots: tuple[tuple[Path, Path], ...] = (),
) -> tuple[str, ...]:
    """Match portable, configured and resolved spellings without filesystem I/O."""
    if not str(raw_path):
        return ()
    path = Path(os.path.normpath(str(raw_path)))
    root = Path(os.path.abspath(storage_dir))
    aliases = {str(path)}

    def add(absolute: Path) -> None:
        aliases.add(str(absolute))
        if absolute.is_relative_to(root):
            relative = absolute.relative_to(root)
            aliases.add(relative.as_posix())
            if resolved_root is not None and resolved_root != root:
                aliases.add(str(resolved_root / relative))
        elif resolved_root is not None and absolute.is_relative_to(resolved_root):
            relative = absolute.relative_to(resolved_root)
            aliases.update((relative.as_posix(), str(root / relative)))

    add(path if path.is_absolute() else root / path)
    if linked_roots:
        # External volumes only own their registered role directories. Never
        # use a volume-relative name as a storage-relative database key.
        for name in tuple(aliases):
            if not os.path.isabs(name):
                continue
            absolute = Path(name)
            for configured, resolved in linked_roots:
                if absolute.is_relative_to(configured):
                    add(resolved / absolute.relative_to(configured))
                elif absolute.is_relative_to(resolved):
                    add(configured / absolute.relative_to(resolved))
    return tuple(sorted(aliases))


def snapshot_deletion_claimed(
    connection: sqlite3.Connection, storage_dir: Path, raw_path: str | Path,
    *, resolved_root: Path | None = None,
    linked_roots: tuple[tuple[Path, Path], ...] = (),
) -> bool:
    """Check deletion ownership inside the adopting caller's write transaction."""
    aliases = media_path_aliases(
        storage_dir, raw_path, resolved_root=resolved_root, linked_roots=linked_roots,
    )
    return bool(aliases and connection.execute(
        f"select 1 from media_deletion_claims where path in ({','.join('?' for _ in aliases)})",
        aliases,
    ).fetchone() is not None)


def snapshot_media_type(path: Path) -> str:
    """Return a deterministic MIME type for every accepted evidence format."""
    return SNAPSHOT_MEDIA_TYPES.get(path.suffix.lower(), "application/octet-stream")


def stable_incident_key(camera_id: str, first_event_id: Any) -> str:
    return f"{camera_id}-{first_event_id}"


def stable_incident_id(camera_id: str, first_event_id: Any) -> str:
    return f"incident-{stable_incident_key(camera_id, first_event_id)}"


def event_epoch(event: dict[str, Any]) -> float:
    try:
        parsed = datetime.fromisoformat(str(event["created_at"]))
    except (KeyError, TypeError, ValueError):
        return 0.0
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def portable_media_path(storage_dir: Path, path_value: object) -> str:
    """Return a storage-root-relative database value when it can be verified safely."""
    raw_path = str(path_value or "").strip()
    if not raw_path:
        return ""
    path = Path(raw_path)
    if not path.is_absolute():
        return path.as_posix()

    storage_root = storage_dir.resolve()
    resolved = path.resolve(strict=False)
    try:
        return resolved.relative_to(storage_root).as_posix()
    except ValueError:
        pass

    return raw_path


def stored_media_path(
    storage_dir: Path,
    path_value: object,
    media_storage: MediaStorageRegistry | None = None,
    *,
    require_file: bool = True,
) -> Path:
    """Resolve a stored media reference without allowing escape from storage.

    ``require_file=False`` resolves a reference whose file may be gone, for a
    caller that confirms presence itself (for example through a volume check).
    """
    raw_path = str(path_value or "").strip()
    if not raw_path:
        raise FileNotFoundError("stored media is unavailable")

    storage_root = storage_dir.resolve()
    path = Path(raw_path)
    resolved = (path if path.is_absolute() else storage_root / path).resolve()
    try:
        resolved.relative_to(storage_root)
    except ValueError as exc:
        if media_storage is None or not media_storage.contains(resolved):
            raise PermissionError("stored media is outside configured media storage") from exc
    if require_file and not resolved.is_file():
        raise FileNotFoundError("stored media is unavailable")
    return resolved


def event_snapshot_path(
    storage_dir: Path,
    event: dict[str, Any],
    media_storage: MediaStorageRegistry | None = None,
    *,
    require_file: bool = True,
) -> Path:
    raw_path = str(event.get("snapshot_path") or "")
    if not raw_path:
        raise FileNotFoundError("event snapshot is unavailable")

    try:
        snapshot = stored_media_path(
            storage_dir, raw_path, media_storage, require_file=require_file,
        )
    except FileNotFoundError as exc:
        raise FileNotFoundError("event snapshot is unavailable") from exc
    except PermissionError as exc:
        raise PermissionError("event snapshot is outside storage directory") from exc

    if snapshot.suffix.lower() not in SNAPSHOT_SUFFIXES:
        raise PermissionError("event snapshot is not an image")
    return snapshot
from .media_storage import MediaStorageRegistry
