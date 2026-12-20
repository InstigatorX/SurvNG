from __future__ import annotations

import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path

from survng.app.main_database import ClosingDatabaseConnection, connect_main_database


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

    def test_bulk_writer_finishes_prefetch_before_locks_and_reads_current_rows(self) -> None:
        owner = threading.Lock()
        ready = threading.Event()
        finished = threading.Event()
        errors = []

        def prefetch(conn):
            self.assertFalse(conn.execute("select value from values_table").fetchall())
            ready.set()

        def worker():
            try:
                with self._connect().bulk_writer(owner, prefetch) as conn:
                    self.assertTrue(owner.locked())
                    conn.execute("begin immediate")
                    conn.prepare_without_authorizer()
                    self.assertEqual(conn.execute("select value from values_table").fetchall(), [(5,)])
                    conn.execute("insert into values_table values(6)")
            except BaseException as exc:
                errors.append(exc)
            finally:
                finished.set()

        with owner, self.write_lock:
            thread = threading.Thread(target=worker)
            thread.start()
            self.addCleanup(thread.join, 3)
            self.assertTrue(ready.wait(2), errors)
            self.assertFalse(finished.is_set())
            with self._connect() as other:
                other.execute("insert into values_table values(5)")
        self.assertTrue(finished.wait(2))
        self.assertEqual(errors, [])
        with self._connect() as conn:
            self.assertEqual(conn.execute("select value from values_table order by value").fetchall(), [(5,), (6,)])

    def test_bulk_writer_rejects_a_retained_reader_and_closes_after_errors(self) -> None:
        owner = threading.Lock()
        cursors = []
        conn = self._connect()
        with self.assertRaisesRegex(RuntimeError, "reader"):
            with conn.bulk_writer(owner, lambda db: cursors.append(db.execute("select 1 union all select 2"))):
                self.fail("active reader was promoted")
        with self.assertRaises(sqlite3.ProgrammingError):
            conn.execute("select 1")
        self.assertFalse(owner.locked())

        def broken(conn):
            raise ValueError("prefetch failed")

        conn = self._connect()
        with self.assertRaisesRegex(ValueError, "prefetch failed"):
            with conn.bulk_writer(owner, broken):
                self.fail("unexpected writer")
        with self.assertRaises(sqlite3.ProgrammingError):
            conn.execute("select 1")
        self.assertFalse(owner.locked())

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

    def test_rollback_releases_shared_writer_lock(self) -> None:
        with self.assertRaises(sqlite3.OperationalError):
            with self._connect() as connection:
                connection.execute("insert into values_table(value) values (1)")
                connection.execute("insert into missing_table(value) values (2)")

        with self._connect() as connection:
            connection.execute("insert into values_table(value) values (3)")
            values = connection.execute("select value from values_table").fetchall()

        self.assertEqual(values, [(3,)])

    def _waited_for_the_writer(self, connection, sql: str) -> float:
        """Run ``sql`` while another thread holds the writer for 0.3 s; return how long it waited."""
        holding, release = threading.Event(), threading.Event()

        def hold() -> None:
            with self.write_lock:
                holding.set()
                release.wait(5)
        holder = threading.Thread(target=hold)
        holder.start()
        holding.wait(5)
        timer = threading.Timer(0.3, release.set)
        timer.start()
        started = time.perf_counter()
        connection.execute(sql)
        waited = time.perf_counter() - started
        connection.commit()
        holder.join()
        timer.join()
        return waited

    def test_a_write_after_preparing_without_the_authorizer_still_takes_the_writer(self) -> None:
        insert = "insert into values_table(value) values (1)"
        for end in ("commit", "rollback", "sql commit"):
            with self.subTest(end=end):
                connection = self._connect()
                try:
                    with self.assertRaises(RuntimeError):
                        connection.prepare_without_authorizer()
                    connection.execute("begin immediate")
                    connection.prepare_without_authorizer()
                    connection.execute(insert)
                    if end == "sql commit":
                        connection.execute("commit")
                    else:
                        getattr(connection, end)()
                    # The same statement text again: it was prepared unauthorized and
                    # must be authorized, and wait for the writer, once more.
                    self.assertGreaterEqual(self._waited_for_the_writer(connection, insert), 0.25)
                finally:
                    connection.close()

    def test_an_exception_after_preparing_without_the_authorizer_releases_the_writer(self) -> None:
        with self.assertRaises(RuntimeError):
            with self._connect() as connection:
                connection.execute("begin immediate")
                connection.prepare_without_authorizer()
                connection.execute("insert into values_table(value) values (1)")
                raise RuntimeError("boom")
        # Rolled back and closed: nothing written, the writer free, the connection unusable.
        with self.assertRaisesRegex(sqlite3.ProgrammingError, "closed"):
            connection.execute("select 1")
        self.assertTrue(self.write_lock.acquire(blocking=False))
        self.write_lock.release()
        with self._connect() as fresh:
            self.assertEqual(fresh.execute("select count(*) from values_table").fetchone()[0], 0)
            self.assertGreaterEqual(self._waited_for_the_writer(fresh, "insert into values_table(value) values (2)"),
                                    0.25)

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
