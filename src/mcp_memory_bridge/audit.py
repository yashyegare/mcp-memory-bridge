"""Versioned audit records, legacy baselines, and deterministic state replay."""

import base64
import hashlib
import json
import secrets
import sqlite3
from datetime import datetime, timezone

GENESIS = "0" * 64
EVENT_FIELDS = "id, timestamp, client_id, action, key, value"
RECORD_FIELDS = EVENT_FIELDS + ", prev_hash, event_hash, format_version, embedding"
FACT_FIELDS = "key, value, source_client, updated_at"
# Expiring facts (TTL). An 'expire' event, logged in the same transaction as
# its 'set', records when the fact expires; purging an expired fact is an
# ordinary 'delete' event. Replay therefore rebuilds this table exactly.
EXPIRY_DDL = """
    CREATE TABLE IF NOT EXISTS fact_expiry (
        key        TEXT PRIMARY KEY,   -- mirrors facts.key
        expires_at TEXT NOT NULL       -- same UTC format as event timestamps
    );
    CREATE INDEX IF NOT EXISTS fact_expiry_at ON fact_expiry(expires_at);
"""


def canonical(value) -> str:
    return json.dumps(value, ensure_ascii=True, separators=(",", ":"), sort_keys=True)


def encode_vector(vector: bytes | None) -> str | None:
    return base64.b64encode(vector).decode("ascii") if vector is not None else None


def decode_vector(vector: str | None) -> bytes | None:
    return base64.b64decode(vector, validate=True) if vector is not None else None


def _digest(previous: str, event: tuple, version: int = 1, embedding: bytes | None = None) -> str:
    payload = [f"mcp-memory-events-v{version}", previous, *event]
    if version == 2:
        payload.append(encode_vector(embedding))
    return hashlib.sha256(canonical(payload).encode("ascii")).hexdigest()


def _has_table(db: sqlite3.Connection, name: str) -> bool:
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def snapshot(db: sqlite3.Connection) -> dict:
    expiries = (db.execute("SELECT key, expires_at FROM fact_expiry ORDER BY key").fetchall()
                if _has_table(db, "fact_expiry") else [])
    return {
        "facts": [list(row) for row in db.execute(f"SELECT {FACT_FIELDS} FROM facts ORDER BY key")],
        "embeddings": [[key, encode_vector(vector)] for key, vector in
                       db.execute("SELECT key, embedding FROM fact_embeddings ORDER BY key")],
        "expiries": [list(row) for row in expiries],
    }


def migrate(db: sqlite3.Connection) -> None:
    """Seal legacy history and capture its current state once under the writer lock."""
    columns = {row[1] for row in db.execute("PRAGMA table_info(events)")}
    if "format_version" in columns:
        return
    with db:
        db.execute("BEGIN IMMEDIATE")
        columns = {row[1] for row in db.execute("PRAGMA table_info(events)")}
        if "format_version" in columns:
            return
        if not {"prev_hash", "event_hash"} <= columns:
            db.execute("ALTER TABLE events ADD COLUMN prev_hash TEXT")
            db.execute("ALTER TABLE events ADD COLUMN event_hash TEXT")
            previous = GENESIS
            for row in db.execute(f"SELECT {EVENT_FIELDS} FROM events ORDER BY id"):
                digest = _digest(previous, tuple(row))
                db.execute("UPDATE events SET prev_hash=?, event_hash=? WHERE id=?",
                           (previous, digest, row[0]))
                previous = digest
        else:
            verify(db)
        db.execute("ALTER TABLE events ADD COLUMN format_version INTEGER NOT NULL DEFAULT 1")
        db.execute("ALTER TABLE events ADD COLUMN embedding BLOB")
        append(db, datetime.now(timezone.utc).isoformat(), "server", "baseline", None,
               canonical({"store_nonce": secrets.token_hex(16), **snapshot(db)}))
        db.execute("""
            CREATE TRIGGER events_require_v2 BEFORE INSERT ON events
            WHEN NEW.format_version != 2 OR NEW.prev_hash IS NULL OR NEW.event_hash IS NULL
            BEGIN SELECT RAISE(ABORT, 'version 2 audit record required'); END
        """)


def append(db: sqlite3.Connection, timestamp: str, client_id: str, action: str,
           key: str | None, value: str | None, embedding: bytes | None = None) -> int:
    """The caller owns commit and rollback of fact, vector, and event together.
    Returns the new event's id."""
    if not db.in_transaction:
        db.execute("BEGIN IMMEDIATE")
    tail = db.execute("SELECT event_hash FROM events ORDER BY id DESC LIMIT 1").fetchone()
    previous = tail[0] if tail else GENESIS
    sequence = db.execute("SELECT seq FROM sqlite_sequence WHERE name='events'").fetchone()
    event_id = sequence[0] + 1 if sequence else 1
    event = (event_id, timestamp, client_id, action, key, value)
    db.execute(f"INSERT INTO events ({RECORD_FIELDS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
               (*event, previous, _digest(previous, event, 2, embedding), 2, embedding))
    return event_id


def _is_digest(value) -> bool:
    return isinstance(value, str) and len(value) == 64 and all(c in "0123456789abcdef" for c in value)


def compaction_anchor(payload: str | None) -> dict | None:
    """The pre-compaction head a compaction baseline continues from, if any."""
    try:
        state = json.loads(payload) if payload else None
    except ValueError:
        return None
    anchor = state.get("compacted_from") if isinstance(state, dict) else None
    if anchor is None:
        return None
    if (not isinstance(anchor, dict) or set(anchor) != {"count", "head", "last_id"}
            or not _is_digest(anchor["head"])
            or any(type(anchor[k]) is not int or anchor[k] < 1 for k in ("count", "last_id"))):
        raise ValueError("invalid compaction anchor")
    return anchor


def verify(db: sqlite3.Connection, expected_head: str | None = None,
           replay: bool = False) -> tuple[int, str]:
    """Caller must hold a read snapshot. Verify hashes and optionally all live state.

    A compacted log starts with a baseline whose compacted_from names the
    head it replaced; the chain is checked from that head instead of from
    GENESIS. Proving that head belongs to an earlier chain needs evidence
    from before compaction, such as a checkpoint or backup taken then."""
    columns = {row[1] for row in db.execute("PRAGMA table_info(events)")}
    if not {"prev_hash", "event_hash"} <= columns:
        raise ValueError("audit chain missing; open the database with the upgraded server first")
    versioned = "format_version" in columns
    fields = RECORD_FIELDS if versioned else EVENT_FIELDS + ", prev_hash, event_hash"
    previous = GENESIS
    count = 0
    for row in db.execute(f"SELECT {fields} FROM events ORDER BY id"):
        event = tuple(row[:6])
        version, vector = (row[8], row[9]) if versioned else (1, None)
        if count == 0 and versioned and version == 2 and event[3] == "baseline":
            anchor = compaction_anchor(event[5])
            if anchor is not None:
                previous = anchor["head"]
        if version not in (1, 2):
            raise ValueError(f"unknown audit version at event {event[0]}")
        digest = _digest(previous, event, version, vector)
        if row[6] != previous or row[7] != digest:
            raise ValueError(f"audit chain mismatch at event {event[0]}")
        previous = digest
        count += 1
    if expected_head is not None and previous != expected_head:
        raise ValueError(f"audit head mismatch: expected {expected_head}, found {previous}")
    if replay:
        facts, vectors, expiries = replay_state(db)
        actual = snapshot(db)
        if actual["facts"] != [list(facts[key]) for key in sorted(facts)]:
            raise ValueError("facts differ from audit replay")
        if actual["embeddings"] != [[key, encode_vector(vectors[key])] for key in sorted(vectors)]:
            raise ValueError("embeddings differ from audit replay")
        if actual["expiries"] != [[key, expiries[key]] for key in sorted(expiries)]:
            raise ValueError("fact expiries differ from audit replay")
    return count, previous


def replay_state(db: sqlite3.Connection) -> tuple[dict, dict, dict]:
    """Reconstruct state after the sealed baseline, preserving exact timestamps."""
    baseline = db.execute("SELECT id, value FROM events WHERE action='baseline' AND format_version=2 ORDER BY id").fetchall()
    if len(baseline) != 1:
        raise ValueError("replay requires exactly one sealed baseline; upgrade the database first")
    start, payload = baseline[0]
    state = json.loads(payload)
    if not isinstance(state, dict) or not isinstance(state.get("facts"), list) or not isinstance(state.get("embeddings"), list):
        raise ValueError("invalid audit baseline")
    if any(not isinstance(row, list) or len(row) != 4 or
           any(not isinstance(value, str) for value in row) for row in state["facts"]):
        raise ValueError("invalid fact in audit baseline")
    if any(not isinstance(row, list) or len(row) != 2 or
           any(not isinstance(value, str) for value in row) for row in state["embeddings"]):
        raise ValueError("invalid vector in audit baseline")
    raw_expiries = state.get("expiries", [])  # absent in baselines sealed before TTL support
    if not isinstance(raw_expiries, list) or any(
            not isinstance(row, list) or len(row) != 2 or
            any(not isinstance(value, str) for value in row) for row in raw_expiries):
        raise ValueError("invalid expiry in audit baseline")
    facts = {row[0]: tuple(row) for row in state["facts"]}
    vectors = {key: decode_vector(vector) for key, vector in state["embeddings"]}
    expiries = {key: when for key, when in raw_expiries}
    if (len(facts) != len(state["facts"]) or len(vectors) != len(state["embeddings"])
            or len(expiries) != len(raw_expiries)):
        raise ValueError("duplicate keys in audit baseline")
    for row in db.execute(f"SELECT {RECORD_FIELDS} FROM events WHERE id>=? ORDER BY id", (start,)):
        event_id, timestamp, client, action, key, value, _, _, version, vector = row
        if version != 2:
            raise ValueError(f"non-replayable audit version at event {event_id}")
        if action == "set":
            if not isinstance(key, str) or not isinstance(value, str):
                raise ValueError(f"invalid set at event {event_id}")
            facts[key] = (key, value, client, timestamp)
            vectors.pop(key, None)
            expiries.pop(key, None)  # a write without a TTL clears any expiry
            if vector is not None:
                vectors[key] = vector
        elif action == "expire":
            if not isinstance(key, str) or not isinstance(value, str) or key not in facts:
                raise ValueError(f"invalid expire at event {event_id}")
            expiries[key] = value
        elif action == "delete":
            if not isinstance(key, str):
                raise ValueError(f"invalid delete at event {event_id}")
            facts.pop(key, None)
            vectors.pop(key, None)
            expiries.pop(key, None)
        elif action not in ("baseline", "get", "search", "cas_fail", "demo-lock-hold"):
            raise ValueError(f"unknown audit action at event {event_id}")
    return facts, vectors, expiries


def identity(db: sqlite3.Connection) -> str:
    """The store's permanent identity: the hash of its first sealed baseline.
    Compaction replaces that baseline, so a compaction baseline carries the
    identity forward in its "store" field."""
    row = db.execute("SELECT event_hash, value FROM events WHERE action='baseline' AND format_version=2").fetchone()
    if row is None:
        raise ValueError("database has no sealed baseline")
    state = json.loads(row[1])
    if isinstance(state, dict) and "store" in state:
        if not _is_digest(state["store"]):
            raise ValueError("invalid store identity in baseline")
        return state["store"]
    return row[0]


def compact(db: sqlite3.Connection, timestamp: str, client_id: str = "admin") -> tuple[int, int]:
    """Replace the whole event history with one baseline holding the current
    state. The caller holds BEGIN IMMEDIATE and commits. The new baseline
    chains from the old head and records it in compacted_from, so the
    compacted log can still be tied to checkpoints and backups taken at that
    head. Returns (events removed, new baseline id)."""
    count, head = verify(db, replay=True)
    last_id = db.execute("SELECT MAX(id) FROM events").fetchone()[0]
    payload = canonical({"compacted_from": {"count": count, "head": head, "last_id": last_id},
                         "store": identity(db), **snapshot(db)})
    baseline_id = append(db, timestamp, client_id, "baseline", None, payload)
    removed = db.execute("DELETE FROM events WHERE id < ?", (baseline_id,)).rowcount
    return removed, baseline_id
