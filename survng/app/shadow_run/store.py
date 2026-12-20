"""The shadow run's own SQLite file and its per-stage hourly ledger.

The shadow run never writes to the main database. Everything it records goes
to ``<database_dir>/shadow-run.sqlite3``, so it adds no load to the main
single writer, and deleting that one file removes it completely.

Every write is one short transaction. The time spent waiting for the write
lock and the time it is held are measured here and reported in the ledger as
the ``store_lock_wait`` and ``store_write`` stages.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from collections import defaultdict
from pathlib import Path
from typing import Any, Iterable

from ..main_database import connect_database
from ..schema_bootstrap import schema_bootstrap
from ..schema_migrations import migrate_schema, preflight_schema

FILE_NAME = "shadow-run.sqlite3"


def _safe(value: Any) -> str:
    return "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in str(value))[:120]


def write_picture_files(records: list[dict[str, Any]], picture_dir: Path, ledger: "Ledger | None" = None) -> int:
    """Write each chosen picture's file (atomic rename); records keep only the path.

    Returns how many could not be written.
    """
    failed = 0
    for record in records:
        if record.get("type") != "picture" or "payload" not in record:
            continue
        payload = record.pop("payload")
        if not isinstance(payload, (bytes, bytearray)):
            continue
        started = time.monotonic()
        day = time.strftime("%Y-%m-%d", time.localtime(float(record["t"])))
        folder = Path(picture_dir) / day
        name = f"{_safe(record['stretch_id'])}-{record['key']}-{int(record['seq'])}.jpg"
        try:
            folder.mkdir(parents=True, exist_ok=True)
            tmp = folder / f".{name}.tmp"
            tmp.write_bytes(payload)
            os.replace(tmp, folder / name)
        except OSError:
            failed += 1
            if ledger is not None:
                ledger.add("picture", count=0, failed=1)
            continue
        record["path"] = str(folder / name)
        record["bytes"] = len(payload)
        if ledger is not None:
            ledger.add("picture", t=float(record["t"]), seconds=time.monotonic() - started)
            ledger.add("picture_bytes", t=float(record["t"]), count=len(payload))
    return failed


def _json(value: Any) -> str:
    return json.dumps(value, separators=(",", ":"), sort_keys=True, default=str)


class Ledger:
    """Per-stage, per-hour counts. Updated in memory, flushed with writes."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._pending: dict[tuple[int, str], list[float]] = defaultdict(lambda: [0, 0.0, 0, 0])
        self._totals: dict[str, list[float]] = defaultdict(lambda: [0, 0.0, 0, 0])

    def add(self, stage: str, *, t: float | None = None, count: int = 1, seconds: float = 0.0,
            shed: int = 0, failed: int = 0) -> None:
        hour = int((time.time() if t is None else t) // 3600)
        with self._lock:
            for row in (self._pending[(hour, stage)], self._totals[stage]):
                row[0] += count
                row[1] += seconds
                row[2] += shed
                row[3] += failed

    def take(self) -> dict[tuple[int, str], list[float]]:
        with self._lock:
            pending, self._pending = dict(self._pending), defaultdict(lambda: [0, 0.0, 0, 0])
        return pending

    def restore(self, pending: dict[tuple[int, str], list[float]]) -> None:
        with self._lock:
            for key, values in pending.items():
                row = self._pending[key]
                for index, value in enumerate(values):
                    row[index] += value

    def totals(self) -> dict[str, dict[str, float]]:
        with self._lock:
            return {
                stage: {"count": int(v[0]), "seconds": round(v[1], 3), "shed": int(v[2]), "failed": int(v[3])}
                for stage, v in self._totals.items()
            }


class ShadowStore:
    def __init__(self, database_dir: Path | str, ledger: Ledger | None = None) -> None:
        self.path = Path(database_dir) / FILE_NAME
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.ledger = ledger or Ledger()
        self._lock = threading.RLock()
        with schema_bootstrap(self.path), self._lock, self._connect() as conn:
            preflight_schema(conn, "shadow")
            conn.execute("pragma journal_mode=wal")
        conn.close()
        conn = self._connect()
        try:
            migrate_schema(conn, "shadow")
        finally:
            conn.close()

    def _connect(self) -> sqlite3.Connection:
        return connect_database(self.path, "shadow")

    # ----------------------------------------------------------- writes
    def _write(self, fn) -> Any:
        """Run ``fn(conn)`` in one immediate transaction; measure lock wait and hold.

        The lock wait counts every wait the writer really incurs: for the
        in-process writer lock and for SQLite's write lock.
        """
        asked = time.monotonic()
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("begin immediate")
                got = time.monotonic()
                try:
                    result = fn(conn)
                    conn.commit()
                except BaseException:
                    conn.rollback()
                    raise
                done = time.monotonic()
            finally:
                conn.close()
        self.ledger.add("store_lock_wait", seconds=got - asked)
        self.ledger.add("store_write", seconds=done - got)
        return result

    def write(self, records: Iterable[dict[str, Any]]) -> None:
        records = list(records)
        pending = self.ledger.take()

        def apply(conn: sqlite3.Connection) -> None:
            for record in records:
                self._apply(conn, record)
            for (hour, stage), (count, seconds, shed, failed) in pending.items():
                conn.execute(
                    "insert into shadow_ledger(hour, stage, count, seconds, shed, failed) values (?,?,?,?,?,?) "
                    "on conflict(hour, stage) do update set count=count+excluded.count, "
                    "seconds=seconds+excluded.seconds, shed=shed+excluded.shed, failed=failed+excluded.failed",
                    (hour, stage, int(count), float(seconds), int(shed), int(failed)),
                )
            conn.execute(
                "insert into shadow_state(key, value) values ('last_ledger_t', ?) "
                "on conflict(key) do update set value=excluded.value",
                (_json(time.time()),),
            )

        try:
            self._write(apply)
        except BaseException:
            self.ledger.restore(pending)
            raise
        for record in records:
            replaced = record.pop("_replaced_path", None)
            if replaced:
                Path(replaced).unlink(missing_ok=True)

    @staticmethod
    def _apply(conn: sqlite3.Connection, record: dict[str, Any]) -> None:
        kind = record.get("type")
        if kind == "look":
            conn.execute(
                "insert into shadow_looks (camera, t, seq, stream, status, outcome, source, width, height, light, "
                "motion, late, crop, stretch_id, detections_json, role, present_json) "
                "values (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (record["camera"], record["t"], record["seq"], record["stream"], record["status"],
                 record.get("outcome", ""), record["source"], record["width"], record["height"],
                 record["light"], int(record["motion"]), int(record["late"]), int(record["crop"]),
                 record.get("stretch_id"), _json(record["detections"]), record.get("role") or "",
                 _json({"kinds": record.get("present") or [], "at_spot": int(record.get("at_spot") or 0),
                        "weak_refused": bool(record.get("weak_refused")),
                        "still": bool(record.get("still")),
                        "spot_boxes": record.get("spot_boxes") or []})),
            )
        elif kind == "picture":
            old = conn.execute(
                "select path from shadow_pictures where stretch_id=? and key=?", (record["stretch_id"], record["key"]),
            ).fetchone()
            if old is not None and not record.get("replace"):
                # Written once; only Last (and an overwritten Middle) is replaced.
                if record.get("path") and record.get("path") != old[0]:
                    record["_replaced_path"] = record["path"]  # the unused new file goes
                return
            conn.execute(
                "insert into shadow_pictures (stretch_id, camera, slot, key, reason, t, seq, source, width, height, "
                "light, detections_json, path, bytes, written_t) values (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
                "on conflict(stretch_id, key) do update set slot=excluded.slot, reason=excluded.reason, "
                "t=excluded.t, seq=excluded.seq, source=excluded.source, width=excluded.width, "
                "height=excluded.height, light=excluded.light, detections_json=excluded.detections_json, "
                "path=excluded.path, bytes=excluded.bytes, written_t=excluded.written_t",
                (record["stretch_id"], record["camera"], record["slot"], record["key"], record.get("reason") or "",
                 record["t"], record["seq"], record.get("source") or "", int(record.get("width") or 0),
                 int(record.get("height") or 0), record.get("light") or "", _json(record.get("detections") or []),
                 record.get("path"), int(record.get("bytes") or 0), time.time()),
            )
            if old is not None and old[0] and old[0] != record.get("path"):
                record["_replaced_path"] = old[0]
        elif kind == "trigger":
            conn.execute("insert into shadow_triggers values (?,?,?,?)",
                         (record["camera"], record["t"], record.get("source") or "", int(bool(record.get("absorbed")))))
        elif kind == "doorbell":
            conn.execute("insert into shadow_doorbells values (?,?,?)", (record["camera"], record["t"], record["verdict"]))
        elif kind == "stretch":
            conn.execute(
                "insert into shadow_stretches values (?,?,?,?,?,?,?,?,?,?,?,?,?,?) on conflict(id) do update set "
                "incident_id=excluded.incident_id, opened_t=excluded.opened_t, closed_t=excluded.closed_t, "
                "last_presence_t=excluded.last_presence_t, movement=excluded.movement, end_reason=excluded.end_reason, "
                "would_describe=excluded.would_describe, zone_not_checked=excluded.zone_not_checked, "
                "fact_line=excluded.fact_line, record_json=excluded.record_json",
                (record["id"], record["camera"], record.get("incident_id"), record["opened_t"], record.get("closed_t"),
                 record.get("last_presence_t"), int(bool(record.get("movement"))), int(bool(record.get("follow_on"))),
                 record.get("chain_id") or record["id"], record.get("end_reason"),
                 None if record.get("would_describe") is None else int(bool(record["would_describe"])),
                 int(bool(record.get("zone_not_checked"))), record.get("fact_line") or "", _json(record)),
            )
        elif kind == "incident":
            conn.execute(
                "insert into shadow_incidents values (?,?,?,?,?,?) on conflict(id) do update set "
                "closed_t=excluded.closed_t, cameras_json=excluded.cameras_json, stretches=excluded.stretches, "
                "follow_ons=excluded.follow_ons",
                (record["id"], record["start_t"], record.get("closed_t"), _json(record.get("cameras") or []),
                 int(record.get("stretches") or 0), int(record.get("follow_ons") or 0)),
            )
        elif kind == "sound":
            conn.execute("insert into shadow_sounds values (?,?,?)",
                         (record["t"], record["incident"], _json(record.get("causes") or [])))
        elif kind == "spot":
            conn.execute("insert into shadow_spot_events values (?,?,?,?,?)",
                         (record["camera"], record["t"], record["event"], record.get("fact"), _json(record.get("spot") or {})))
        elif kind == "window":
            conn.execute("insert into shadow_windows values (?,?,?)", (record["camera"], record["t"], record["outcome"]))

    # ------------------------------------------------------------ gaps
    def open_gap(self, camera: str, start_t: float, reason: str, end_t: float | None = None) -> int:
        def apply(conn: sqlite3.Connection) -> int:
            cursor = conn.execute(
                "insert into shadow_gaps(camera, start_t, end_t, reason) values (?,?,?,?)",
                (camera, start_t, end_t, reason),
            )
            return int(cursor.lastrowid or 0)
        return self._write(apply)

    def close_gap(self, gap_id: int, end_t: float) -> None:
        self._write(lambda conn: conn.execute("update shadow_gaps set end_t=? where id=? and end_t is null", (end_t, gap_id)))

    # ------------------------------------------------------------- state
    def save_state(self, key: str, value: Any) -> None:
        self._write(lambda conn: conn.execute(
            "insert into shadow_state(key, value) values (?, ?) on conflict(key) do update set value=excluded.value",
            (key, _json(value)),
        ))

    def load_state(self, key: str) -> Any:
        with self._connect() as conn:
            row = conn.execute("select value from shadow_state where key=?", (key,)).fetchone()
        conn.close()
        return json.loads(row[0]) if row else None

    def interrupt_open(self, t: float) -> int:
        """Close shadow stretches and incidents a stop or crash left open."""
        def apply(conn: sqlite3.Connection) -> int:
            changed = conn.execute(
                "update shadow_stretches set closed_t=?, end_reason='interrupted' where closed_t is null", (t,),
            ).rowcount
            conn.execute("update shadow_incidents set closed_t=? where closed_t is null", (t,))
            conn.execute("update shadow_gaps set end_t=? where end_t is null", (t,))
            return int(changed or 0)
        return self._write(apply)

    def prune(self, before_t: float) -> None:
        def apply(conn: sqlite3.Connection) -> None:
            for table, column in (
                ("shadow_looks", "t"), ("shadow_triggers", "t"), ("shadow_doorbells", "t"),
                ("shadow_stretches", "opened_t"), ("shadow_incidents", "start_t"), ("shadow_sounds", "t"),
                ("shadow_spot_events", "t"), ("shadow_windows", "t"), ("shadow_gaps", "start_t"),
            ):
                conn.execute(f"delete from {table} where {column} < ?", (before_t,))
            conn.execute("delete from shadow_ledger where hour < ?", (int(before_t // 3600),))
        self._write(apply)

    def prune_pictures(self, before_t: float, max_bytes: int) -> tuple[int, int]:
        """Delete pictures older than ``before_t``, then the oldest beyond ``max_bytes``."""
        def apply(conn: sqlite3.Connection) -> list[str]:
            doomed = [row[0] for row in conn.execute("select path from shadow_pictures where t < ?", (before_t,))]
            conn.execute("delete from shadow_pictures where t < ?", (before_t,))
            total = conn.execute("select coalesce(sum(bytes), 0) from shadow_pictures").fetchone()[0]
            if total > max_bytes:
                for row_id, path, size in conn.execute("select id, path, bytes from shadow_pictures order by t").fetchall():
                    if total <= max_bytes:
                        break
                    conn.execute("delete from shadow_pictures where id=?", (row_id,))
                    doomed.append(path)
                    total -= size
            return [path for path in doomed if path]

        paths = self._write(apply)
        freed = 0
        for path in paths:
            try:
                freed += Path(path).stat().st_size
                Path(path).unlink()
            except OSError:
                pass
        return len(paths), freed

    def picture(self, picture_id: int) -> sqlite3.Row | None:
        rows = self.rows("select * from shadow_pictures where id=?", (int(picture_id),))
        return rows[0] if rows else None

    def set_verdict(self, pair_key: str, verdict: str, note: str, members: list[str] | None = None) -> None:
        """The owner's mark on a pair, remembered by the pair's member incidents.

        A pair's members change as incidents close or join, so a verdict
        follows any pair that still shares a member with it. Setting (or
        clearing) a verdict replaces every older verdict that shares a member:
        when two judged pairs merge, the owner's latest mark on the merged
        pair is the one kept.
        """
        wanted = set(members or ())

        def apply(conn: sqlite3.Connection) -> None:
            for row in conn.execute("select pair_key, members_json from shadow_verdicts").fetchall():
                if row[0] == pair_key or wanted & set(json.loads(row[1] or "[]")):
                    conn.execute("delete from shadow_verdicts where pair_key=?", (row[0],))
            if verdict != "clear":
                conn.execute(
                    "insert into shadow_verdicts (pair_key, verdict, note, updated_t, members_json) values (?,?,?,?,?)",
                    (pair_key, verdict, note, time.time(), _json(sorted(wanted))),
                )

        self._write(apply)

    def verdicts(self) -> list[dict[str, Any]]:
        return [
            {"pair_key": row["pair_key"], "verdict": row["verdict"], "note": row["note"],
             "updated_t": row["updated_t"], "members": json.loads(row["members_json"] or "[]")}
            for row in self.rows("select * from shadow_verdicts order by updated_t desc")
        ]

    def save_report(self, day: str, report: dict[str, Any]) -> None:
        self._write(lambda conn: conn.execute(
            "insert into shadow_reports values (?,?,?) on conflict(day) do update set "
            "written_t=excluded.written_t, report_json=excluded.report_json",
            (day, time.time(), _json(report)),
        ))

    # ------------------------------------------------------------ reads
    def rows(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        """A read on its own connection. The file is in WAL mode, so readers
        never wait for the writer's lock and the writer never waits for them."""
        conn = self._connect()
        try:
            return conn.execute(sql, params).fetchall()
        finally:
            conn.close()
