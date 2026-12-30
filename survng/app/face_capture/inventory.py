"""Small, read-only sample of existing crop files. Never infer deletion authority."""
from __future__ import annotations

import os
import sqlite3
import stat
from pathlib import Path

from ..schema_migrations import preflight_schema
from .crop_files import QUARANTINE
from .crop_schema import REFERENCE_KEY, referenced
from .store import FaceCaptureStore

_FLAGS = os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW


def crop_inventory(conn: sqlite3.Connection, *, limit: int = 256) -> dict[str, int | bool]:
    """Count at most ``limit`` directory entries, including folders, without following links.

    Uses a caller-owned read snapshot. The filesystem and SQLite
    cannot be sampled atomically. Even an unreferenced match is only a candidate.
    """
    if type(limit) is not int or not 1 <= limit <= 4096:
        raise ValueError("crop inventory requires a limit between 1 and 4096")
    if not conn.in_transaction:
        raise ValueError("crop inventory requires an existing read snapshot")
    db = Path(next(row[2] for row in conn.execute("pragma database_list") if row[1] == "main"))
    if db.name != FaceCaptureStore.DATABASE_NAME or not db.is_absolute():
        raise ValueError("crop inventory requires the face database")
    base = db.parent
    counters: dict[str, int | bool] = dict(
        visited=0, referenced=0, pending=0, unreferenced=0, unknown=0, truncated=False, uncertain=True,
    )
    version = preflight_schema(conn, "face")
    # Version 1 and some restored v2 copies lack the rebuildable path index.
    # Keep the sample read-only and bound metadata work in either case.
    indexed = version >= 2 and any(
        row[1] == "face_captures_crop" for row in conn.execute("pragma main.index_list(face_captures)")
    )
    sample = ([] if indexed else
              conn.execute(f"select {REFERENCE_KEY} from face_captures limit ?", (limit + 1,)).fetchall())
    known = {row[0] for row in sample[:limit]}

    def classify(path: str) -> str:
        if path[-36:].lower() in known or (indexed and referenced(conn, path)):
            return "referenced"
        if version >= 2 and conn.execute(
                "select 1 from face_crop_deletions where crop_path collate binary=?", (path,)).fetchone():
            return "pending"
        return "unknown" if len(sample) > limit else "unreferenced"

    def visit(parent: int, path: Path, depth: int) -> None:
        folder = os.open(path.name, _FLAGS, dir_fd=parent)
        try:
            if os.fstat(folder).st_dev != os.fstat(parent).st_dev:
                counters["unknown"] += 1
                return
            with os.scandir(folder) as entries:
                for entry in entries:
                    if counters["visited"] >= limit:
                        counters["truncated"] = True
                        return
                    counters["visited"] += 1
                    try:
                        info = entry.stat(follow_symlinks=False)
                        if stat.S_ISDIR(info.st_mode) and (depth < 2 or (depth == 2 and entry.name == QUARANTINE)):
                            visit(folder, path / entry.name, depth + 1)
                        elif (stat.S_ISREG(info.st_mode) and info.st_nlink == 1
                              and entry.name.endswith(".jpg")):
                            original = path.parent if depth == 3 else path
                            kind = classify(str(original / entry.name))
                            counters["unknown" if depth == 3 and kind != "pending" else kind] += 1
                        else:
                            counters["unknown"] += 1
                    except OSError:
                        counters["unknown"] += 1
                    if counters["truncated"]:
                        return
        finally:
            os.close(folder)

    fd = os.open(base, _FLAGS)
    try:
        visit(fd, base / "face-captures", 0)
    except OSError:
        counters["unknown"] += 1
    finally:
        os.close(fd)
    return counters
