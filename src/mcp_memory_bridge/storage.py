"""SQLite schema and connection initialization."""

import sqlite3
import time

from . import audit


def _enable_wal(conn: sqlite3.Connection) -> None:
    """Switch to WAL, retrying while another process holds the database.

    Converting a new database file to WAL needs an exclusive lock, and when
    several processes open the same fresh file at once SQLite returns
    "database is locked" for this pragma immediately, without honoring
    busy_timeout. Retry with backoff for up to the connection's busy_timeout.
    WAL mode is persistent, so this only matters on first use of a file."""
    timeout_s = conn.execute("PRAGMA busy_timeout").fetchone()[0] / 1000.0
    deadline = time.monotonic() + timeout_s
    delay = 0.005
    while True:
        try:
            conn.execute("PRAGMA journal_mode=WAL")  # readers don't block the writer
            return
        except sqlite3.OperationalError as exc:
            busy = "locked" in str(exc) or "busy" in str(exc)
            if not busy or time.monotonic() >= deadline:
                raise
            time.sleep(delay)
            delay = min(delay * 2, 0.1)


def initialize(conn: sqlite3.Connection, synchronous: str = "NORMAL") -> None:
    if synchronous not in ("NORMAL", "FULL"):
        raise ValueError("MCP_SQLITE_SYNCHRONOUS must be NORMAL or FULL")
    conn.row_factory = sqlite3.Row
    _enable_wal(conn)
    conn.execute(f"PRAGMA synchronous={synchronous}")
    conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS facts (
                key           TEXT PRIMARY KEY,
                value         TEXT NOT NULL,
                source_client TEXT NOT NULL,
                updated_at    TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS events (
                id        INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT NOT NULL,
                client_id TEXT NOT NULL,
                action    TEXT NOT NULL,   -- 'set' | 'get' | 'delete' | 'search'
                key       TEXT,
                value     TEXT
            );

            CREATE TABLE IF NOT EXISTS fact_embeddings (
                key       TEXT PRIMARY KEY,   -- mirrors facts.key
                embedding BLOB NOT NULL       -- normalized float32 vector (384 dims)
            );
            """ + audit.EXPIRY_DDL
    )
    audit.migrate(conn)
    # Fact versions are looked up as the latest 'set' event per key, and
    # history reads filter by key too; this index serves both. Creating it
    # changes no rows, so the audit chain and checkpoints are unaffected.
    conn.execute("CREATE INDEX IF NOT EXISTS events_key_action_id ON events(key, action, id)")
    conn.commit()
