"""Transactional change stamps for the optional semantic vector projection."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field

BLOCK_SHIFT = 9
BLOCK_ROWS = 1 << BLOCK_SHIFT


def _stamp(row_id: str) -> str:
    # Avoid a constraint violation even under an outer OR IGNORE/REPLACE.
    # Trigger writes inherit the outer statement's conflict policy.
    block = f"({row_id} >> {BLOCK_SHIFT})"
    return f"""
        UPDATE semantic_cache_blocks SET revision=randomblob(16) WHERE block={block};
        INSERT INTO semantic_cache_blocks(block, revision)
        SELECT {block}, randomblob(16)
        WHERE {block} IS NOT NULL AND NOT EXISTS (
            SELECT 1 FROM semantic_cache_blocks WHERE block={block}
        );"""


# With recursive_triggers off, REPLACE silently deletes a conflicting row.
# A rowid collision is covered by NEW.id after the write. The other UNIQUE
# key can evict a row in a completely different block. Mark it BEFORE the
# write, accepting a conservative false positive on IGNORE or an upsert.
_CONFLICT = """(SELECT id FROM semantic_embeddings
    WHERE event_id=NEW.event_id AND source_kind=NEW.source_kind
    AND source_key=NEW.source_key AND model_fingerprint=NEW.model_fingerprint
    AND preprocessing_fingerprint=NEW.preprocessing_fingerprint)"""
_TRIGGERS = {
    f"semantic_stamp_{name}": (
        f"CREATE TRIGGER semantic_stamp_{name} {when} ON semantic_embeddings BEGIN {body} END"
    )
    for name, when, body in (
        ("insert_conflict", "BEFORE INSERT", _stamp(_CONFLICT)),
        ("update_conflict", "BEFORE UPDATE OF event_id, source_kind, source_key, "
         "model_fingerprint, preprocessing_fingerprint", _stamp(_CONFLICT)),
        ("insert", "AFTER INSERT", _stamp("NEW.id")),
        ("update", "AFTER UPDATE", _stamp("OLD.id") + _stamp("NEW.id")),
        ("delete", "AFTER DELETE", _stamp("OLD.id")),
    )
}


def _installed(connection: sqlite3.Connection) -> dict[str, str]:
    return dict(connection.execute(
        "select name, sql from sqlite_master where type='trigger' and name glob 'semantic_stamp_*'"
    ))


def install_stamps(connection: sqlite3.Connection) -> bool:
    """Only the main store installs the supporting table. Standalone tools need none."""
    if not connection.execute(
        "select 1 from sqlite_master where type='table' and name='semantic_cache_blocks'"
    ).fetchone():
        return False
    if _installed(connection) != _TRIGGERS:
        # Install atomically, with no scan of historical rows. Untouched
        # blocks have an implicit initial stamp and revisions never expire.
        connection.execute("begin immediate")
        installed = _installed(connection)
        for name, sql in _TRIGGERS.items():
            if name not in installed:
                connection.execute(sql)
        if _installed(connection) != _TRIGGERS:
            raise sqlite3.DatabaseError("incompatible semantic change triggers")
    return True


@dataclass(frozen=True)
class Revisions:
    schema: int
    blocks: dict[int, bytes]

    def changed(self, current: Revisions) -> set[int]:
        if current.schema != self.schema or self.blocks.keys() - current.blocks.keys():
            raise sqlite3.DatabaseError("semantic change history interrupted")
        return {key for key, stamp in current.blocks.items() if self.blocks.get(key) != stamp}


def revisions(connection: sqlite3.Connection) -> Revisions:
    """Read in the same snapshot as the vectors being validated."""
    if _installed(connection) != _TRIGGERS:
        raise sqlite3.DatabaseError("semantic change triggers unavailable")
    return Revisions(
        connection.execute("pragma schema_version").fetchone()[0],
        dict(connection.execute("select block, revision from semantic_cache_blocks")),
    )


@dataclass
class VectorBlock:
    count: int = 0
    maximum: int = 0
    selected: list[int] = field(default_factory=list)

    def add(self, row_id: int, selected: bool) -> None:
        self.maximum = max(self.maximum, row_id) if self.count else row_id
        self.count += 1
        if selected:
            self.selected.append(row_id)


def generation_page(
    connection: sqlite3.Connection, generation: tuple[str, str], horizon: str,
    maximum_id: int, before: tuple[str, int] | None, limit: int,
) -> list[sqlite3.Row]:
    """Keyset pagination preserves unchanged rows even when other blocks move."""
    continuation = " and (captured_at, id) < (?, ?)" if before is not None else ""
    return connection.execute(
        "select id, captured_at, captured_at >= ? from semantic_embeddings "
        "indexed by idx_semantic_generation_search "
        f"where model_fingerprint=? and preprocessing_fingerprint=? and id<=?{continuation} "
        "order by captured_at desc, id desc limit ?",
        (horizon, *generation, maximum_id, *(before or ()), limit),
    ).fetchall()


def reload_block(
    connection: sqlite3.Connection, generation: tuple[str, str], horizon: str, block: int,
) -> tuple[VectorBlock, list[sqlite3.Row]]:
    """Read a changed block from scratch, including deletions and window moves."""
    start = block << BLOCK_SHIFT
    rows = connection.execute(
        "select id, captured_at, embedding_size, embedding_blob, captured_at >= ? "
        "from semantic_embeddings not indexed where id between ? and ? "
        "and model_fingerprint=? and preprocessing_fingerprint=? order by id",
        (horizon, start, start + BLOCK_ROWS - 1, *generation),
    ).fetchall()
    metadata = VectorBlock()
    for row in rows:
        metadata.add(row[0], row[4])
    return metadata, [row for row in rows if row[4]]
