"""storage.initialize on a database another process is still setting up."""

import sqlite3
import threading
import time

from mcp_memory_bridge import storage


def test_initialize_waits_for_a_writer_on_a_fresh_database(tmp_path):
    # Switching a database to WAL while another connection holds a write
    # reservation in rollback-journal mode fails at once with "database is
    # locked": SQLite skips busy_timeout for this pragma. On a fresh file
    # that happens when one server creates the schema while another starts.
    # initialize must wait for the writer instead of failing.
    path = tmp_path / "fresh.db"
    holder = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
    holder.execute("CREATE TABLE early(x)")
    holder.execute("BEGIN IMMEDIATE")
    holder.execute("INSERT INTO early VALUES (1)")
    releaser = threading.Timer(0.3, lambda: holder.execute("COMMIT"))
    releaser.start()

    conn = sqlite3.connect(path, timeout=5)
    try:
        start = time.monotonic()
        storage.initialize(conn)
        assert time.monotonic() - start >= 0.2  # it waited for the writer
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    finally:
        releaser.join()
        conn.close()
        holder.close()


def test_initialize_still_fails_when_the_writer_outlasts_busy_timeout(tmp_path):
    path = tmp_path / "held.db"
    holder = sqlite3.connect(path, isolation_level=None)
    holder.execute("CREATE TABLE early(x)")
    holder.execute("BEGIN IMMEDIATE")
    holder.execute("INSERT INTO early VALUES (1)")
    conn = sqlite3.connect(path, timeout=0.2)
    try:
        start = time.monotonic()
        try:
            storage.initialize(conn)
        except sqlite3.OperationalError as exc:
            assert "locked" in str(exc)
        else:
            raise AssertionError("initialize should give up after busy_timeout")
        assert time.monotonic() - start < 2
    finally:
        conn.close()
        holder.execute("ROLLBACK")
        holder.close()
