from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from survng.app.events import EventStore


class OrphanEventReferenceRepairTest(unittest.TestCase):

    def test_motion_audit_orphan_links_are_nulled_on_store_init(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            store = EventStore(root)
            linked = store.add_event("gate", "object")
            related = store.add_event("gate", "object")
            with store._connect() as connection:
                connection.execute(
                    """
                    insert into motion_audits(
                        event_id, related_event_id, camera_id, snapshot_path,
                        created_at, mode, sensitivity, score, threshold, reason
                    ) values (?, ?, 'gate', '', ?, 'audit', 'balanced', 0.1, 0.5, 'test')
                    """,
                    (
                        linked["id"],
                        related["id"],
                        "2026-01-01T00:00:00+00:00",
                    ),
                )
                connection.execute(
                    "delete from events where id in (?, ?)",
                    (linked["id"], related["id"]),
                )

            EventStore(root)

            with store._connect() as connection:
                row = connection.execute(
                    "select event_id, related_event_id from motion_audits"
                ).fetchone()
                remaining_events = connection.execute(
                    "select count(*) from events"
                ).fetchone()[0]
            self.assertEqual(row[0], None)
            self.assertEqual(row[1], None)
            self.assertEqual(remaining_events, 0)


if __name__ == "__main__":
    unittest.main()
