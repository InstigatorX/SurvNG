"""Small, read-only sample of existing crop files. Never infer deletion authority."""
from __future__ import annotations

import os
import sqlite3
import stat
from pathlib import Path

from ..schema_migrations import preflight_schema
from .crop_schema import referenced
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
    # Before v2 there was no path index. Never scan a large capture table
    # to establish a negative result. Remaining references are unknown.
    legacy = ([] if version >= 2 else
              conn.execute("select crop_path from face_captures limit ?", (limit + 1,)).fetchall())
    known = {row[0] for row in legacy}

    def classify(path: str) -> str:
        if version < 2:
            if path in known:
                return "referenced"
            return "unknown" if len(legacy) > limit else "unreferenced"
        if referenced(conn, path):
            return "referenced"
        if conn.execute("select 1 from face_crop_deletions where crop_path=?", (path,)).fetchone():
            return "pending"
        return "unreferenced"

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
                        if stat.S_ISDIR(info.st_mode) and depth < 2:
                            visit(folder, path / entry.name, depth + 1)
                        elif (stat.S_ISREG(info.st_mode) and info.st_nlink == 1
                              and entry.name.endswith(".jpg")):
                            counters[classify(str(path / entry.name))] += 1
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
