"""Ownership and integrity checks for the optional transcript search projection."""

from __future__ import annotations

import re
import sqlite3


_TABLE = "speech_segments_fts"
_CREATE = (
    "create virtual table if not exists speech_segments_fts using fts5("
    "text, content='speech_segments', content_rowid='id')"
)
_UPDATE_BODY = """begin
            insert into speech_segments_fts (speech_segments_fts, rowid, text)
                values ('delete', old.id, old.text);
            insert into speech_segments_fts (rowid, text) values (new.id, new.text);
        end"""
# These statements form part of the v2 checksum. Upgrade the update trigger
# in the same transaction without invalidating existing receipts.
_V2_TRIGGERS = {
    "speech_segments_ai": """create trigger speech_segments_ai after insert on speech_segments begin
            insert into speech_segments_fts (rowid, text) values (new.id, new.text);
        end""",
    "speech_segments_ad": """create trigger speech_segments_ad after delete on speech_segments begin
            insert into speech_segments_fts (speech_segments_fts, rowid, text)
                values ('delete', old.id, old.text);
        end""",
    "speech_segments_au": f"create trigger speech_segments_au after update of text on speech_segments {_UPDATE_BODY}",
}
DISABLE = tuple(f"drop trigger if exists {name}" for name in _V2_TRIGGERS)
# Without rank=1 even integrity-check can succeed on an empty external index.
_CHECK = "insert into speech_segments_fts(speech_segments_fts, rank) values('integrity-check', 1)"
REPAIR = (
    _CREATE,
    *DISABLE,
    *_V2_TRIGGERS.values(),
    "insert into speech_segments_fts(speech_segments_fts) values('rebuild')",
    _CHECK,
)
# UPDATE OF id misses writes through rowid, _rowid_ or oid. Compare actual
# values, irrespective of the source column's declared collation.
_TRIGGERS = {
    **_V2_TRIGGERS,
    "speech_segments_au": (
        "create trigger speech_segments_au after update on speech_segments "
        "when old.id is not new.id or old.text collate binary is not new.text "
        f"{_UPDATE_BODY}"
    ),
}


def install_update_trigger(conn: sqlite3.Connection) -> None:
    """Replace the owned text-only v2 trigger under the repair transaction."""
    conn.execute("drop trigger speech_segments_au")
    conn.execute(_TRIGGERS["speech_segments_au"])


def _tokens(ddl: str) -> list[str]:
    # Keep quoted strings as single tokens. Never remove whitespace from a
    # quoted external content name or confuse an identifier with SQL syntax.
    parts = re.findall(r"""'[^']*'|"[^"]*"|\[[^\]]*\]|`[^`]*`|\w+|\S""", ddl.lower())
    return [t[1:-1] if t[0] in '"[`' else t for t in parts]


def _is_projection(ddl: str) -> bool:
    # sqlite_schema omits IF NOT EXISTS. Permit quoted names and either
    # ordering of the two external-content options.
    tokens = [t[1:-1] if t.startswith("'") else t for t in _tokens(ddl)]
    return tokens in (
        _tokens("create virtual table speech_segments_fts using fts5(text,content=speech_segments,content_rowid=id)"),
        _tokens("create virtual table speech_segments_fts using fts5(text,content_rowid=id,content=speech_segments)"),
    )


def _replaceable(ddl: str) -> bool:
    # A reserved trigger on the correct table may still belong to another
    # application. Accept stale FTS writes and inert placeholders only.
    if "--" in ddl or "/*" in ddl:
        return False
    tokens = _tokens(ddl)
    if "begin" not in tokens or tokens[-2:] != [";", "end"]:
        return False
    start = tokens.index("begin") + 1
    for end in range(start, len(tokens)):
        if tokens[end] != ";":
            continue
        sql = tokens[start:end]
        start = end + 1
        if sql[:1] == ["select"] and len(sql) == 2 and (sql[1].isdigit() or sql[1] == "null"):
            continue
        if sql[:3] not in (["insert", "into", _TABLE], ["delete", "from", _TABLE]) and (
            sql[:2] != ["update", _TABLE]
        ):
            return False
    return True


def conflict(conn: sqlite3.Connection) -> str | None:
    """Check ownership before bootstrap, migration, repair or disabling triggers."""
    columns = conn.execute("pragma main.table_info(speech_segments)").fetchall()
    if columns:
        # The projection requires a unique integer rowid alias. A separate
        # PK index means WITHOUT ROWID or a non-alias such as INTEGER PK DESC.
        keys = [(row[1], row[2].upper()) for row in columns if row[5]]
        if keys != [("id", "INTEGER")] or any(
            row[3] == "pk" for row in conn.execute("pragma main.index_list(speech_segments)")
        ):
            return "speech_segments.id"
    for kind, name, owner, sql in conn.execute(
        "select type, lower(name), lower(tbl_name), sql from main.sqlite_schema "
        "where lower(name) in (?, ?, ?, ?)", (_TABLE, *_TRIGGERS),
    ):
        if name == _TABLE:
            if kind != "table" or not _is_projection(sql):
                return name
        elif kind != "trigger" or owner != "speech_segments" or not _replaceable(sql):
            return name
    return None


def verify_and_upgrade(conn: sqlite3.Connection) -> bool:
    """Upgrade an intact v2 projection in place. Return False if it needs a rebuild."""
    if not conn.execute(
        "select 1 from main.sqlite_schema where type='table' and name=? collate nocase", (_TABLE,),
    ).fetchone():
        return False
    triggers = dict(conn.execute(
        "select lower(name), sql from main.sqlite_schema where type='trigger' and lower(tbl_name)='speech_segments'"
    ))
    original = _tokens(triggers.get("speech_segments_au", "")) == _tokens(_V2_TRIGGERS["speech_segments_au"])
    expected = _V2_TRIGGERS if original else _TRIGGERS
    if any(_tokens(triggers.get(name, "")) != _tokens(sql) for name, sql in expected.items()):
        return False
    try:
        conn.execute(_CHECK)
    except sqlite3.DatabaseError as error:
        if getattr(error, "sqlite_errorcode", None) != sqlite3.SQLITE_CORRUPT_VTAB or not conn.in_transaction:
            raise
        return False
    if original:
        install_update_trigger(conn)
    return True
