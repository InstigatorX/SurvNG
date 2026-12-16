"""Physical requirements of the face store's crop recovery journal."""
from __future__ import annotations

import sqlite3

JOURNAL = (
    "create table face_crop_deletions ("
    "crop_path text not null primary key, witness text not null, attempts integer not null default 0)"
)
# Every new filename ends in a random UUID and ".jpg". A different spelling
# of the directory (relative paths, mount aliases or extra slashes) must still
# veto removal. A coincidental suffix match can only preserve a file.
REFERENCE_KEY = "lower(substr(cast(crop_path as text),-36))"
INDEXES = (
    ("face_captures_crop", "face_captures", REFERENCE_KEY),
    ("face_crop_deletions_attempts", "face_crop_deletions", "attempts"),
)
CREATE_INDEXES = tuple(
    f"create index if not exists {name} on {table}({column})" for name, table, column in INDEXES
)


def referenced(conn: sqlite3.Connection, path: str) -> bool:
    return conn.execute(
        f"select 1 from face_captures indexed by face_captures_crop where {REFERENCE_KEY}=lower(substr(?,-36)) limit 1",
        (path,),
    ).fetchone() is not None


def validate(conn: sqlite3.Connection) -> None:
    """Fail closed on incompatible restored objects before processing any files."""
    from ..schema_migrations import SchemaMigrationError

    for table, expected in (
        ("face_crop_deletions", {"crop_path": ("text", 1, 1), "witness": ("text", 1, 0),
                                 "attempts": ("integer", 1, 0)}),
        ("face_captures", {"crop_witness": ("text", 1, 0)}),
    ):
        columns = {r[1]: (r[2].lower(), r[3], r[5]) for r in conn.execute(f"pragma main.table_info({table})")}
        if any(columns.get(key) != value for key, value in expected.items()):
            raise SchemaMigrationError(f"face: incompatible {table} crop journal")
    primary = []
    for _, name, unique, origin, _ in conn.execute("pragma main.index_list(face_crop_deletions)"):
        if not unique:
            continue
        keys = [(column, str(coll).upper()) for column, coll in conn.execute(
            "select name,coll from pragma_index_xinfo(?, 'main') where key=1", (name,))]
        if origin == "pk":
            primary = keys
        elif ("crop_path", "BINARY") not in keys:
            # Including the binary path is redundant with the primary key.
            # Other uniqueness policies can lose another claim on REPLACE.
            raise SchemaMigrationError("face: competing unique key on face_crop_deletions")
    if primary != [("crop_path", "BINARY")]:
        raise SchemaMigrationError("face: incompatible face_crop_deletions primary key")
    for name, table, column in INDEXES:
        obj = conn.execute(
            "select type,tbl_name,sql from main.sqlite_schema where name=? collate nocase", (name,)
        ).fetchone()
        if obj is None:
            continue  # The owner recreates a missing ordinary performance index.
        row = next((r for r in conn.execute(f"pragma main.index_list({table})") if r[1] == name), None)
        keys = [(r[2], r[4]) for r in conn.execute(f"pragma main.index_xinfo({name})") if r[5]]
        if column == REFERENCE_KEY:
            sql = "".join(str(obj[2]).lower().split())
            for quoted in ('"crop_path"', '[crop_path]', '`crop_path`'):
                sql = sql.replace(quoted, "crop_path")
            valid_key = keys == [(None, "BINARY")] and sql.endswith("(" + column.replace(" ", "") + ")")
        else:
            valid_key = keys == [(column, "BINARY")]
        if (tuple(obj[:2]) != ("index", table) or not row or row[2] or row[4] or not valid_key):
            raise SchemaMigrationError(f"face: incompatible index {name}")
