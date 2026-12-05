"""Leader-to-follower replication of the hash-chained event log.

The leader (an HTTP-mode server) serves two authenticated endpoints:

    GET /replication/snapshot           a verified full backup (ZIP)
    GET /replication/events?after_id=N&head=H[&limit=L]
                                         events after N, if H is the hash
                                         of event N on the leader's chain

A follower bootstraps from the snapshot, then repeatedly asks for the events
after its own head and applies them with recovery.apply_events: every event
must name its predecessor's hash, compactions are accepted only when they
match the follower's replayed state, and live tables are rebuilt by replay.
A follower therefore never trusts the leader's tables, only its log, and it
stops on any fork instead of silently diverging.

This is single-leader, asynchronous replication: followers are read-only
copies that lag by up to one poll interval. There is no automatic failover;
docs/REPLICATION.md describes how leader election (Raft) would extend it.
"""

import json
import os
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from . import audit, recovery, storage

MAX_BATCH = 1000


class ReplicationError(Exception):
    """The follower cannot continue from its current position."""


# --------------------------------------------------------------------------
# Leader side
# --------------------------------------------------------------------------

def events_after(db_path: str, after_id: int, head: str, limit: int) -> tuple[int, dict]:
    """Events after a follower's position, as (HTTP status, JSON body)."""
    if not 1 <= limit <= MAX_BATCH:
        return 400, {"error": f"limit must be 1..{MAX_BATCH}"}
    with closing(recovery.read_only(Path(db_path))) as db:
        db.execute("BEGIN")  # one snapshot: the records and the reported head agree
        row = db.execute("SELECT event_hash FROM events WHERE id = ?", (after_id,)).fetchone()
        if row is None or row[0] != head:
            baseline = db.execute(
                "SELECT value FROM events WHERE action='baseline' AND format_version=2").fetchone()
            anchor = audit.compaction_anchor(baseline[0]) if baseline else None
            at_anchor = anchor is not None and anchor["last_id"] == after_id and anchor["head"] == head
            if not at_anchor:
                return 409, {"error": "follower position is not on the leader's chain "
                                      "(diverged, or behind a compaction); rebuild the follower"}
        records = []
        for event in db.execute(f"SELECT {audit.RECORD_FIELDS} FROM events WHERE id > ? ORDER BY id LIMIT ?",
                                (after_id, limit)):
            record = list(event)
            record[-1] = audit.encode_vector(record[-1])
            records.append(record)
        last = db.execute("SELECT id, event_hash FROM events ORDER BY id DESC LIMIT 1").fetchone()
    return 200, {"records": records, "leader_last_id": last[0], "leader_head": last[1]}


def snapshot_bytes(db_path: str) -> bytes:
    """A verified full backup of the leader, for bootstrapping a follower."""
    with TemporaryDirectory() as temp:
        archive = Path(temp) / "snapshot.zip"
        recovery.backup(Path(db_path), archive)
        return archive.read_bytes()


# --------------------------------------------------------------------------
# Follower side
# --------------------------------------------------------------------------

def _get(url: str, token: str, timeout: float = 30.0) -> tuple[int, bytes]:
    request = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def _reason(body: bytes) -> str:
    """The leader's error message, or a short excerpt of the response."""
    try:
        return str(json.loads(body)["error"])
    except (ValueError, KeyError, TypeError):
        return body[:200].decode("utf-8", "replace")


def _base(leader: str) -> str:
    """Accept the leader's MCP URL or its origin."""
    parsed = urllib.parse.urlsplit(leader)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ReplicationError("leader must be an http(s) URL")
    return f"{parsed.scheme}://{parsed.netloc}"


def bootstrap(leader: str, token: str, database: Path) -> None:
    status, body = _get(f"{_base(leader)}/replication/snapshot", token, timeout=300)
    if status != 200:
        raise ReplicationError(f"snapshot request failed with HTTP {status}: {_reason(body)}")
    with TemporaryDirectory(dir=database.parent) as temp:
        archive = Path(temp) / "snapshot.zip"
        archive.write_bytes(body)
        recovery.restore(archive, database)  # verifies checksum, chain, and replay


def _position(db: sqlite3.Connection) -> tuple[int, str]:
    row = db.execute("SELECT id, event_hash FROM events ORDER BY id DESC LIMIT 1").fetchone()
    if row is None:
        raise ReplicationError("follower database has no events")
    return row[0], row[1]


def sync_once(leader: str, token: str, database: Path, batch: int = 500) -> int:
    """Pull and apply everything the leader has. Returns events applied."""
    applied = 0
    with closing(sqlite3.connect(database, timeout=30)) as db:
        storage.initialize(db)
        while True:
            last, head = _position(db)
            query = urllib.parse.urlencode({"after_id": last, "head": head, "limit": batch})
            status, body = _get(f"{_base(leader)}/replication/events?{query}", token)
            if status != 200:
                raise ReplicationError(f"events request failed with HTTP {status}: {_reason(body)}")
            reply = json.loads(body)
            records = reply["records"]
            if not records:
                return applied
            with db:
                db.execute("BEGIN IMMEDIATE")
                if _position(db) != (last, head):
                    raise ReplicationError("follower database changed during sync; it must not take writes")
                recovery.apply_events(db, records, last, head)
            applied += len(records)


def follow(leader: str, token: str, database: Path, interval: float, once: bool, batch: int) -> int:
    if not database.exists():
        bootstrap(leader, token, database)
        print(f"bootstrapped {database} from {_base(leader)}", file=sys.stderr)
    while True:
        applied = sync_once(leader, token, database, batch)
        if applied:
            print(f"applied {applied} events", file=sys.stderr)
        if once:
            return applied
        time.sleep(interval)


def token_from_env() -> str:
    token = os.environ.get("MCP_REPLICATION_TOKEN", "")
    if not token:
        raise ReplicationError("set MCP_REPLICATION_TOKEN to a leader credential with the replicate scope")
    return token
