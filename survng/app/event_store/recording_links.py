"""Validate newly offered recording links before taking the event writer.

The original sample and incident survive a failed attachment. An unverified
path is provenance only. It must not become a playable link by inheritance
when the scene is projected again. No per-deletion history is kept.
"""
from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from ..media_storage import MediaStorageRegistry
from ..recording_names import GENERATED_STEM, uncertain_recording_time, untrusted_recording_path
from ..recording_ownership import RecordingLocks
from ..volume_identity import VolumeGate


_OWNER_TABLES = {
    "event_id": "events", "scene_id": "scene_observations", "acquired_id": "acquired_observations",
}


def _recording_values(payload: Any) -> Iterator[str]:
    if isinstance(payload, str):
        if "recording_path" not in payload:
            return
        try:
            payload = json.loads(payload)
        except ValueError:
            return
    # The original objects and their IDs must remain intact. Materialize
    # neither new objects nor a sanitized replacement for the observation.
    pending = [payload]
    while pending:
        item = pending.pop()
        if isinstance(item, (list, tuple)):
            pending.extend(item)
        elif isinstance(item, dict):
            if item.get("recording_path"):
                yield str(item["recording_path"])
            pending.extend(v for v in item.values() if isinstance(v, (dict, list, tuple)))


class RecordingLinks:
    def __init__(self, storage: Path, registry: MediaStorageRegistry | None, locks: RecordingLocks) -> None:
        self.locks = locks
        self.configured = registry is not None
        self.storage = storage.absolute()
        self.real = storage.resolve()
        roots = registry.configured_roots_for("recordings") if registry else [self.storage / "recordings"]
        self.roots = tuple(p.resolve() for p in roots)

    def portable(self, value: object) -> str:
        """Format a reserved observation without media I/O inside the writer."""
        raw = str(value or "").strip()
        if not raw:
            return ""
        path = Path(raw)
        if path.is_absolute():
            for root in (self.storage, self.real):
                if path.is_relative_to(root):
                    return path.relative_to(root).as_posix()
        return path.as_posix()

    def _key(self, value: str) -> Path | None:
        if not value:
            return None
        path = Path(os.path.normpath(self.storage / value))
        if path.is_relative_to(self.storage):
            path = self.real / path.relative_to(self.storage)
        if any(path.is_relative_to(root) for root in self.roots):
            return path
        return None

    def within_storage(self, value: str) -> bool:
        return self._key(value) is not None

    @contextmanager
    def reserve(self, gate: VolumeGate, offered: str, objects: Any) -> Iterator[dict[str, str]]:
        refs = {self.portable(raw) for raw in (offered, *_recording_values(objects)) if raw}
        keys = {key for raw in refs if (key := self._key(raw)) is not None}
        if not keys:
            yield {}
            return
        # Do not admit an interior symlink alias that retention's lexical
        # reference query could not recognize. A configured root may be linked.
        verdicts = {str(k): "alias" for k in keys}
        canonical = set()
        for key in keys:
            try:
                if key.resolve(strict=False) == key:
                    canonical.add(str(key))
            except (OSError, RuntimeError, ValueError):
                verdicts[str(key)] = "unavailable"
        try:
            lease, held = self.locks.shared_available(canonical)
        except OSError:
            verdicts.update(dict.fromkeys(canonical, "unavailable"))
            yield verdicts
            return
        try:
            for key in canonical:
                try:
                    verdicts[key] = gate.verdict(key) if key in held else "busy"
                    if verdicts[key] == "present" and untrusted_recording_path(key):
                        verdicts[key] = "unverified"
                except OSError:
                    verdicts[key] = "unavailable"
            yield verdicts
        finally:
            if lease is not None:
                lease.close()

    def reason(
        self, conn: sqlite3.Connection, value: str, *,
        event_id: int | None = None, source_id: str | None = None,
    ) -> str:
        if not value:
            return ""
        if uncertain_recording_time(value):
            return "unverified"
        key = self._key(value)
        if key is None:
            # A standalone, unconfigured store also carries imported opaque
            # names. Never admit an escape or a removed configured volume.
            if self.configured or ".." in Path(value).parts or "\x00" in value:
                return "outside"
            return ""
        result = getattr(conn, "recording_verdicts", {}).get(str(key))
        if result is None:
            # Internal re-projection may inherit only a durable link from
            # its own parent event or original acquired observation.
            if event_id is not None and conn.execute(
                "SELECT 1 FROM events WHERE id=? AND recording_path=?", (event_id, value),
            ).fetchone():
                return ""
            if source_id is not None and conn.execute(
                "SELECT 1 FROM acquired_observations WHERE id=? AND recording_path=?", (source_id, value),
            ).fetchone():
                return ""
            return "unverified"
        return "" if result == "present" else result

    def retry(
        self, conn: sqlite3.Connection, owner: str, row_id: str | int, *, offered: str | None = None,
    ) -> bool:
        # Only a fresh verified offer for the same immutable publisher generation
        # may heal a temporary refusal. Never guess from a recycled legacy name.
        table = _OWNER_TABLES[owner]
        pending = conn.execute(
            f"SELECT attempted_path FROM recording_attachment_issues WHERE {owner}=? "
            "AND reason IN ('busy','unavailable','unknown')", (row_id,),
        ).fetchone()
        if not pending:
            return False
        path = pending[0]
        key = self._key(path)
        if (key is None or (offered is not None and self._key(offered) != key)
                or key.suffix != ".mp4" or not GENERATED_STEM.fullmatch(key.stem) or uncertain_recording_time(key)
                or getattr(conn, "recording_verdicts", {}).get(str(key)) != "present"):
            return False
        if conn.execute(
            f"UPDATE {table} SET recording_path=? WHERE id=? AND recording_path=''", (path, row_id),
        ).rowcount:
            self.record_issue(conn, owner, row_id, path, "")
            return True
        return False

    @staticmethod
    def retryable(conn: sqlite3.Connection, owner: str, row_ids: list[str]) -> set[str]:
        """Owners with a temporary refusal, so replays call ``retry`` only for those."""
        if not row_ids:
            return set()
        return {row[0] for row in conn.execute(
            f"SELECT {owner} FROM recording_attachment_issues "
            f"WHERE {owner} IN (SELECT value FROM json_each(?)) "
            "AND reason IN ('busy','unavailable','unknown')", (json.dumps(row_ids),),
        )}

    @staticmethod
    def restorable(conn: sqlite3.Connection, owner: str, row_ids: list[str], path: str) -> list[str]:
        """Owners whose only recorded refusal is this path as unverified.

        One indexed probe per owner, so a projection of unlinked rows that
        were never refused does no further work.
        """
        found: list[str] = []
        for offset in range(0, len(row_ids) if path else 0, 500):
            page = row_ids[offset:offset + 500]
            marks = ",".join("?" for _ in page)
            found.extend(row[0] for row in conn.execute(
                f"SELECT {owner} FROM recording_attachment_issues WHERE {owner} IN ({marks}) "
                "AND attempted_path=? AND reason='unverified'", (*page, path),
            ))
        return found

    def restore(self, conn: sqlite3.Connection, owner: str, row_id: str | int, path: str) -> bool:
        """Reattach the exact link an earlier projection refused as unverified.

        The caller has just accepted this path for the same owner, either
        through a fresh reservation or as its parent event's durable link.
        Only the recorded attempt is restored. Other refusals keep their rules.
        """
        if not path or uncertain_recording_time(path) or not conn.execute(
            f"SELECT 1 FROM recording_attachment_issues WHERE {owner}=? "
            "AND attempted_path=? AND reason='unverified'", (row_id, path),
        ).fetchone():
            return False
        if conn.execute(
            f"UPDATE {_OWNER_TABLES[owner]} SET recording_path=? WHERE id=? AND recording_path=''",
            (path, row_id),
        ).rowcount:
            self.record_issue(conn, owner, row_id, path, "")
            return True
        return False

    @staticmethod
    def record_issue(
        conn: sqlite3.Connection, owner: str, row_id: str | int, path: str, reason: str,
    ) -> None:
        if owner not in {"event_id", "acquired_id", "scene_id"}:
            raise ValueError("unknown recording owner")
        if reason:
            conn.execute(
                f"INSERT INTO recording_attachment_issues({owner}, attempted_path, reason) VALUES(?,?,?) "
                f"ON CONFLICT({owner}) DO UPDATE SET attempted_path=excluded.attempted_path, reason=excluded.reason",
                (row_id, path, reason),
            )
        elif path:
            conn.execute(f"DELETE FROM recording_attachment_issues WHERE {owner}=?", (row_id,))
