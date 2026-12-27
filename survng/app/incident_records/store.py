"""The incident records file: ``incident-records.sqlite3`` (domain "records").

Upserts write only what is derived from the shadow run. The owner's mark
(Done/Keep, ``mark`` and ``marked_t``) is written only by ``set_mark`` and
``done_to``, never by an upsert, so a rebuild never loses it. Nothing is
deleted except by ``prune``.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Iterable

from ..main_database import connect_database
from ..schema_bootstrap import schema_bootstrap
from ..schema_migrations import migrate_schema, preflight_schema

FILE_NAME = "incident-records.sqlite3"
PICTURE_DIR = "incident-records-pictures"
MARKS = ("done", "keep")


def _json(value: Any) -> str:
    return json.dumps(value, separators=(",", ":"), sort_keys=True)


class RecordStore:
    def __init__(self, database_dir: Path | str) -> None:
        self.path = Path(database_dir) / FILE_NAME
        self.picture_dir = Path(database_dir) / PICTURE_DIR
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        with schema_bootstrap(self.path), self._lock, self._connect() as conn:
            preflight_schema(conn, "records")
            conn.execute("pragma journal_mode=wal")
        conn.close()
        conn = self._connect()
        try:
            migrate_schema(conn, "records")
        finally:
            conn.close()

    def _connect(self) -> sqlite3.Connection:
        return connect_database(self.path, "records")

    def _write(self, fn) -> Any:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("begin immediate")
                try:
                    result = fn(conn)
                    conn.commit()
                except BaseException:
                    conn.rollback()
                    raise
            finally:
                conn.close()
        return result

    def rows(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        conn = self._connect()
        try:
            return conn.execute(sql, params).fetchall()
        finally:
            conn.close()

    # ------------------------------------------------------------ derived
    def upsert(self, projected: Iterable[dict[str, Any]], *, gaps: Iterable[dict[str, Any]] = (),
               staying: Iterable[dict[str, Any]] = ()) -> int:
        """Write projected records; returns how many incidents changed. Marks are untouched."""
        batches = list(projected)
        gaps = list(gaps)
        staying = list(staying)

        def apply(conn: sqlite3.Connection) -> int:
            changed = 0
            now = time.time()
            for batch in batches:
                for incident in batch["incidents"]:
                    changed += self._upsert_incident(conn, incident, now)
                for part in batch["stretches"]:
                    conn.execute(
                        "insert into record_stretches values (?,?,?,?,?,?,?,?,?,?,?,?,?,?) on conflict(id) do update set "
                        "incident_id=excluded.incident_id, camera=excluded.camera, start_t=excluded.start_t, "
                        "end_t=excluded.end_t, state=excluded.state, kinds_json=excluded.kinds_json, "
                        "start_facts_json=excluded.start_facts_json, end_facts_json=excluded.end_facts_json, "
                        "zones_json=excluded.zones_json, fact_line=excluded.fact_line, flags_json=excluded.flags_json, "
                        "presses=excluded.presses, follow_on=excluded.follow_on",
                        (part["id"], part["incident_id"], part["camera"], part["start_t"], part["end_t"], part["state"],
                         _json(part["kinds"]), _json(part["start_facts"]), _json(part["end_facts"]),
                         _json(part["zones"]), part["fact_line"], _json(part["flags"]), part["presses"],
                         int(part["follow_on"])),
                    )
                for picture in batch["pictures"]:
                    # kept_path is the records' own link and survives every upsert.
                    conn.execute(
                        "insert into record_pictures (id, stretch_id, incident_id, camera, n, role, t, width, height, "
                        "light, path, detections_json) values (?,?,?,?,?,?,?,?,?,?,?,?) on conflict(id) do update set "
                        "stretch_id=excluded.stretch_id, incident_id=excluded.incident_id, camera=excluded.camera, "
                        "n=excluded.n, role=excluded.role, t=excluded.t, width=excluded.width, height=excluded.height, "
                        "light=excluded.light, path=coalesce(excluded.path, record_pictures.path), "
                        "detections_json=excluded.detections_json",
                        (picture["id"], picture["stretch_id"], picture["incident_id"], picture["camera"], picture["n"],
                         picture["role"], picture["t"], picture["width"], picture["height"], picture["light"],
                         picture["path"], _json(picture["detections"])),
                    )
                for sound in batch["sounds"]:
                    conn.execute(
                        "insert into record_sounds values (?,?,?,?) on conflict(incident_id, n) do update set "
                        "t=excluded.t, causes_json=excluded.causes_json",
                        (sound["incident_id"], sound["n"], sound["t"], _json(sound["causes"])),
                    )
                ids = {incident["id"] for incident in batch["incidents"]}
                for incident_id in ids:
                    # Spans are derived: replace this incident's set while the
                    # shadow run still holds it (only then is it projected).
                    conn.execute("delete from record_keep_spans where incident_id=?", (incident_id,))
                for span in batch["keep_spans"]:
                    conn.execute(
                        "insert or replace into record_keep_spans values (?,?,?,?,?)",
                        (span["incident_id"], span["camera"], span["start_t"], span["end_t"], span["why"]),
                    )
            before = conn.total_changes
            for gap in gaps:
                conn.execute(
                    "insert into record_gaps values (?,?,?,?) on conflict(camera, start_t) do update set "
                    "end_t=excluded.end_t, reason=excluded.reason "
                    "where record_gaps.end_t is not excluded.end_t or record_gaps.reason != excluded.reason",
                    (gap["camera"], gap["start_t"], gap["end_t"], gap["reason"]),
                )
            for row in staying:
                conn.execute(
                    "insert into record_staying values (?,?,?,?) on conflict(camera, kind, start_t) do update set "
                    "end_t=excluded.end_t where record_staying.end_t is not excluded.end_t",
                    (row["camera"], row["kind"], row["start_t"], row["end_t"]),
                )
            if changed or conn.total_changes != before:
                self._bump(conn)
            return changed

        return self._write(apply)

    @staticmethod
    def _upsert_incident(conn: sqlite3.Connection, incident: dict[str, Any], now: float) -> int:
        values = (
            incident.get("follow_on_of"), int(bool(incident.get("movement"))), incident["start_t"], incident["end_t"],
            incident["state"], _json(incident["cameras"]), _json(incident["kinds"]), incident.get("cover_picture_id"),
            int(incident.get("last_sound_n") or 0), int(incident.get("presses") or 0),
        )
        row = conn.execute(
            "select follow_on_of, movement, start_t, end_t, state, cameras_json, kinds_json, cover_picture_id, "
            "last_sound_n, presses from record_incidents where id=?", (incident["id"],),
        ).fetchone()
        if row is not None and tuple(row) == values:
            return 0
        conn.execute(
            "insert into record_incidents (id, follow_on_of, movement, start_t, end_t, state, cameras_json, kinds_json, "
            "cover_picture_id, last_sound_n, presses, revision, updated_t) values (?,?,?,?,?,?,?,?,?,?,?,1,?) "
            "on conflict(id) do update set follow_on_of=excluded.follow_on_of, movement=excluded.movement, "
            "start_t=excluded.start_t, end_t=excluded.end_t, state=excluded.state, cameras_json=excluded.cameras_json, "
            "kinds_json=excluded.kinds_json, cover_picture_id=excluded.cover_picture_id, "
            "last_sound_n=excluded.last_sound_n, presses=excluded.presses, revision=record_incidents.revision+1, "
            "updated_t=excluded.updated_t",
            (incident["id"], *values, now),
        )
        return 1

    @staticmethod
    def _bump(conn: sqlite3.Connection) -> None:
        conn.execute(
            "insert into record_state(key, value) values ('revision', '1') "
            "on conflict(key) do update set value=cast(cast(value as integer)+1 as text)"
        )

    def revision(self) -> int:
        rows = self.rows("select value from record_state where key='revision'")
        return int(rows[0]["value"]) if rows else 0

    def state(self, key: str) -> Any:
        rows = self.rows("select value from record_state where key=?", (key,))
        return json.loads(rows[0]["value"]) if rows else None

    # ------------------------------------------------------------- marks
    @staticmethod
    def root_of(conn: sqlite3.Connection, incident_id: str) -> str | None:
        row = conn.execute("select id, follow_on_of from record_incidents where id=?", (incident_id,)).fetchone()
        if row is None:
            return None
        return row["follow_on_of"] or row["id"]

    def set_mark(self, incident_id: str, mark: str) -> dict[str, Any] | None:
        """Done, Keep or clear (''), on the first incident: it covers its follow-ons."""
        if mark not in ("", *MARKS):
            raise ValueError("mark must be done, keep or empty")

        def apply(conn: sqlite3.Connection) -> dict[str, Any] | None:
            root = self.root_of(conn, incident_id)
            if root is None:
                return None
            now = time.time()
            conn.execute("update record_incidents set mark=?, marked_t=? where id=?", (mark, now if mark else None, root))
            self._bump(conn)
            return {"id": root, "mark": mark, "marked_t": now if mark else None}

        result = self._write(apply)
        if result is not None and mark == "keep":
            self.link_pictures(result["id"])
        return result

    def done_to(self, t: float) -> int:
        """Mark every unmarked first incident that started before ``t`` Done; returns how many."""
        def apply(conn: sqlite3.Connection) -> int:
            now = time.time()
            changed = conn.execute(
                "update record_incidents set mark='done', marked_t=? where follow_on_of is null and movement=0 "
                "and mark='' and start_t < ?", (now, float(t)),
            ).rowcount
            previous = conn.execute("select value from record_state where key='done_to_t'").fetchone()
            value = max(float(t), float(json.loads(previous[0])) if previous else float(t))
            conn.execute(
                "insert into record_state(key, value) values ('done_to_t', ?) "
                "on conflict(key) do update set value=excluded.value", (_json(value),),
            )
            self._bump(conn)
            return int(changed or 0)

        return self._write(apply)

    def link_pictures(self, root_id: str) -> int:
        """Hard-link (or copy) a Kept incident's pictures into the records folder, so the
        shadow run's picture prune cannot take them."""
        rows = self.rows(
            "select p.id, p.path, p.kept_path from record_pictures p join record_incidents i on i.id=p.incident_id "
            "where (i.id=? or i.follow_on_of=?) and p.path is not null", (root_id, root_id),
        )
        self.picture_dir.mkdir(parents=True, exist_ok=True)
        linked = []
        for row in rows:
            if row["kept_path"] and Path(row["kept_path"]).is_file():
                continue
            source = Path(row["path"])
            if not source.is_file():
                continue
            target = self.picture_dir / f"{int(row['id'])}.jpg"
            try:
                if target.exists():
                    target.unlink()
                try:
                    os.link(source, target)
                except OSError:
                    shutil.copy2(source, target)
            except OSError:
                continue
            linked.append((str(target), int(row["id"])))
        if linked:
            self._write(lambda conn: conn.executemany("update record_pictures set kept_path=? where id=?", linked))
        return len(linked)

    # ---------------------------------------------------------- retention
    def prune(self, before_t: float, *, kept_stays: bool = True) -> int:
        """Remove records that started before ``before_t``, except Kept ones (and their
        follow-ons) while ``kept_stays``. Kept picture links go with their record."""
        def apply(conn: sqlite3.Connection) -> tuple[int, list[str]]:
            keep_clause = "and coalesce(r.mark, '') != 'keep'" if kept_stays else ""
            doomed = [row[0] for row in conn.execute(
                "select i.id from record_incidents i left join record_incidents r on r.id=coalesce(i.follow_on_of, i.id) "
                f"where i.start_t < ? {keep_clause}", (before_t,),
            )]
            links: list[str] = []
            for incident_id in doomed:
                links += [row[0] for row in conn.execute(
                    "select kept_path from record_pictures where incident_id=? and kept_path is not null", (incident_id,))]
                for table in ("record_pictures", "record_stretches", "record_sounds", "record_keep_spans"):
                    conn.execute(f"delete from {table} where incident_id=?", (incident_id,))
                conn.execute("delete from record_incidents where id=?", (incident_id,))
            conn.execute("delete from record_gaps where start_t < ?", (before_t,))
            conn.execute("delete from record_staying where start_t < ?", (before_t,))
            if doomed:
                self._bump(conn)
            return len(doomed), links

        removed, links = self._write(apply)
        for link in links:
            Path(link).unlink(missing_ok=True)
        return removed
