from __future__ import annotations

import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from survng.app.main_database import ClosingDatabaseConnection, MainDatabaseConnection, connect_main_database


class MainDatabaseConnectionTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.path = Path(self.temporary.name) / "survng.sqlite3"
        self.write_lock = threading.RLock()
        with self._connect() as connection:
            connection.execute("create table values_table (value integer not null)")

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def _connect(self):
        return connect_main_database(
            self.path,
            timeout=0.01,
            write_lock=self.write_lock,
        )

    def test_writer_waits_for_shared_lock_without_blocking_reader(self) -> None:
        writer_started = threading.Event()
        writer_finished = threading.Event()

        def write() -> None:
            writer_started.set()
            with self._connect() as connection:
                connection.execute("insert into values_table(value) values (1)")
            writer_finished.set()

        with self.write_lock:
            worker = threading.Thread(target=write)
            worker.start()
            self.assertTrue(writer_started.wait(timeout=1.0))
            self.assertFalse(writer_finished.wait(timeout=0.05))
            with self._connect() as connection:
                self.assertEqual(
                    connection.execute("select count(*) from values_table").fetchone()[0],
                    0,
                )

        worker.join(timeout=1.0)
        self.assertFalse(worker.is_alive())
        self.assertTrue(writer_finished.is_set())

    def _promote_while_contended(self, read) -> list[tuple[int]]:
        """Read on a retained cursor, then write while another thread owns the lock."""
        with self._connect() as connection:
            connection.executemany(
                "insert into values_table(value) values (?)", [(1,), (2,), (3,)]
            )
        connection = self._connect()
        self.addCleanup(connection.close)
        cursor = connection.execute("select value from values_table order by value")
        read(cursor)
        owned = threading.Event()
        release = threading.Event()

        def hold() -> None:
            with self.write_lock:
                owned.set()
                release.wait(timeout=5.0)

        holder = threading.Thread(target=hold)
        holder.start()
        self.assertTrue(owned.wait(timeout=1.0))
        timer = threading.Timer(0.05, release.set)
        timer.start()
        try:
            connection.execute("insert into values_table(value) values (4)")
            connection.commit()
        finally:
            release.set()
            timer.cancel()
            holder.join(timeout=1.0)
        self.assertFalse(holder.is_alive())
        return connection.execute("select value from values_table order by value").fetchall()

    def test_exhausted_retained_cursor_waits_for_contended_writer(self) -> None:
        readers = {
            "iteration": lambda cursor: self.assertEqual(len(list(cursor)), 3),
            "for loop": lambda cursor: [row for row in cursor],
            "short fetchmany": lambda cursor: self.assertEqual(len(cursor.fetchmany(5)), 3),
            "fetchone to end": lambda cursor: [cursor.fetchone() for _ in range(4)],
        }
        for name, read in readers.items():
            with self.subTest(name), self._connect() as connection:
                connection.execute("delete from values_table")
            with self.subTest(name):
                self.assertEqual(
                    self._promote_while_contended(read),
                    [(1,), (2,), (3,), (4,)],
                )

    def test_iteration_still_calls_a_subclass_row_hook(self) -> None:
        with self._connect() as connection:
            connection.executemany("insert into values_table(value) values (?)", [(1,), (2,), (3,)])
        connection = self._connect()
        self.addCleanup(connection.close)
        fetched: list[int] = []

        class Counting(type(connection.cursor())):  # type: ignore[misc]
            def __next__(self):
                row = super().__next__()
                fetched.append(row[0])
                return row

        cursor = connection.cursor(Counting)
        self.assertEqual([row[0] for row in cursor.execute("select value from values_table order by value")], [1, 2, 3])
        self.assertEqual(fetched, [1, 2, 3])

    def test_live_retained_cursor_is_not_promoted_under_contention(self) -> None:
        readers = {
            "abandoned iteration": lambda cursor: next(iter(cursor)),
            "full fetchmany": lambda cursor: cursor.fetchmany(3),
            "fetchone": lambda cursor: cursor.fetchone(),
            "sizeless fetchmany": lambda cursor: cursor.fetchmany(0),
        }
        for name, read in readers.items():
            with self.subTest(name), self._connect() as connection:
                connection.execute("delete from values_table")
            with self.subTest(name):
                with self.assertRaisesRegex(sqlite3.OperationalError, "live reader"):
                    self._promote_while_contended(read)

    def test_select_and_owned_writer_prepare_without_authorizer_callbacks(self) -> None:
        # Each callback takes the GIL back from SQLite, which a busy detector
        # thread can delay by a whole switch interval.
        calls: list[int] = []
        authorize = MainDatabaseConnection._authorize

        def counted(connection, action, *arguments):
            calls.append(action)
            return authorize(connection, action, *arguments)

        with patch.object(MainDatabaseConnection, "_authorize", counted), self._connect() as connection:
            self.assertEqual(connection.execute("select count(*) from values_table").fetchone()[0], 0)
            self.assertEqual(calls, [])
            connection.execute("insert into values_table(value) values (1)")
            denied = len(calls)
            self.assertGreater(denied, 0)
            connection.execute("update values_table set value=value+1")
            self.assertEqual(len(calls), denied)

    def test_cached_write_needs_the_writer_again_after_a_select(self) -> None:
        connection = self._connect()
        insert = "insert into values_table(value) values (1)"
        try:
            connection.execute(insert)
            connection.commit()
            connection.execute("select * from values_table").fetchall()
            acquired: list[bool] = []

            def contend() -> None:
                acquired.append(self.write_lock.acquire(False))
                if acquired[0]:
                    self.write_lock.release()

            connection.execute(insert)
            other = threading.Thread(target=contend)
            other.start()
            other.join()
            self.assertEqual(acquired, [False])
            connection.commit()
            # Not a plain SELECT, so it is still checked.
            connection.execute("with added(value) as (values (3)) insert into values_table select value from added")
            self.assertTrue(connection.in_transaction)
            connection.rollback()
        finally:
            connection.close()

    def test_rollback_releases_shared_writer_lock(self) -> None:
        with self.assertRaises(sqlite3.OperationalError):
            with self._connect() as connection:
                connection.execute("insert into values_table(value) values (1)")
                connection.execute("insert into missing_table(value) values (2)")

        with self._connect() as connection:
            connection.execute("insert into values_table(value) values (3)")
            values = connection.execute("select value from values_table").fetchall()

        self.assertEqual(values, [(3,)])

    def test_main_connection_context_closes_after_commit(self) -> None:
        connection = self._connect()

        with connection:
            connection.execute("insert into values_table(value) values (1)")

        with self.assertRaisesRegex(sqlite3.ProgrammingError, "closed"):
            connection.execute("select 1")

    def test_owned_connection_context_closes_after_rollback(self) -> None:
        connection = sqlite3.connect(
            self.path,
            factory=ClosingDatabaseConnection,
        )

        with self.assertRaises(sqlite3.OperationalError):
            with connection:
                connection.execute("insert into values_table(value) values (1)")
                connection.execute("insert into missing_table(value) values (2)")

        with self.assertRaisesRegex(sqlite3.ProgrammingError, "closed"):
            connection.execute("select 1")
        with sqlite3.connect(self.path) as verification:
            self.assertEqual(
                verification.execute("select count(*) from values_table").fetchone()[0],
                0,
            )


if __name__ == "__main__":
    unittest.main()
