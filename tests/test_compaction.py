"""Event log compaction: one verified baseline replaces the history, the
chain stays anchored to the old head, and backups, incrementals, versions,
and expiries keep working across it."""

import json
import re
import sqlite3
import subprocess
import sys
from contextlib import closing

import pytest
from conftest import SERVER_CMD

from mcp_memory_bridge import audit, recovery


def _text(result: dict) -> str:
    return "\n".join(b.get("text", "") for b in result.get("content", []) if b.get("type") == "text")


def _client(make_client, db, **env):
    client = make_client([*SERVER_CMD, str(db)], env={"MCP_EMBEDDINGS": "off", **env})
    client.initialize()
    return client


def _admin(*args):
    return subprocess.run([sys.executable, "-m", "mcp_memory_bridge.admin", *map(str, args)],
                          capture_output=True, text=True, timeout=30, check=False)


def _ok(*args) -> str:
    result = _admin(*args)
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


def _version(client, key: str) -> int:
    return int(re.search(r"version: (\d+)", _text(client.call_tool("memory_get", {"key": key}))).group(1))


def _rows(db, query):
    with closing(sqlite3.connect(db)) as conn:
        return conn.execute(query).fetchall()


def test_compaction_keeps_state_identity_and_monotonic_versions(make_client, tmp_path):
    db = tmp_path / "m.db"
    client = _client(make_client, db)
    for i in range(20):
        client.call_tool("memory_set", {"key": "counter", "value": str(i)})
    client.call_tool("memory_set", {"key": "temp", "value": "t", "ttl_seconds": 3600})
    client.call_tool("memory_set", {"key": "gone", "value": "x"})
    client.call_tool("memory_delete", {"key": "gone"})
    before_facts = _rows(db, "SELECT * FROM facts ORDER BY key")
    before_expiry = _rows(db, "SELECT * FROM fact_expiry")
    store = json.loads(_ok("head", db))["store"]
    old_version = _version(client, "counter")

    out = _ok("compact", db)
    assert "removed=" in out
    assert _rows(db, "SELECT action FROM events") == [("baseline",)]
    assert _rows(db, "SELECT * FROM facts ORDER BY key") == before_facts
    assert _rows(db, "SELECT * FROM fact_expiry") == before_expiry
    _ok("verify", db, "--replay")
    assert json.loads(_ok("head", db))["store"] == store  # identity carried forward

    first = _version(client, "counter")
    assert first > old_version  # the baseline's id, newer than any compacted write
    client.call_tool("memory_set", {"key": "counter", "value": "after"})
    assert _version(client, "counter") > first
    _ok("verify", db, "--replay")

    # A version read before a second compaction never comes back after it.
    seen = _version(client, "counter")
    _ok("compact", db)
    assert _version(client, "counter") > seen
    stale = client.call_tool("memory_set", {"key": "counter", "value": "stale", "expected_version": seen})
    assert stale.get("isError") is True and "CAS failed" in _text(stale)
    assert "temp = t" in _text(client.call_tool("memory_get", {"key": "temp"}))


def test_incremental_continues_across_a_compaction(make_client, tmp_path):
    db, full, delta, restored = (tmp_path / n for n in ("m.db", "full.zip", "delta.zip", "r.db"))
    client = _client(make_client, db, MCP_LOG_READS="off")
    for i in range(5):
        client.call_tool("memory_set", {"key": f"k{i}", "value": str(i)})
    _ok("backup", db, full)          # taken at the head compaction will start from
    _ok("compact", db)
    client.call_tool("memory_set", {"key": "k1", "value": "changed", "ttl_seconds": 3600})
    client.call_tool("memory_delete", {"key": "k2"})
    _ok("incremental", db, delta, "--since", full)
    _ok("restore", full, restored, "--incremental", delta)
    _ok("verify", restored, "--replay")
    for table in ("facts", "fact_expiry", "events"):
        assert _rows(restored, f"SELECT * FROM {table} ORDER BY 1") == _rows(db, f"SELECT * FROM {table} ORDER BY 1")
    assert _ok("head", restored) == _ok("head", db)


def test_incremental_from_before_the_compacted_head_is_refused(make_client, tmp_path):
    db, full, delta = tmp_path / "m.db", tmp_path / "full.zip", tmp_path / "delta.zip"
    client = _client(make_client, db, MCP_LOG_READS="off")
    client.call_tool("memory_set", {"key": "a", "value": "1"})
    _ok("backup", db, full)
    client.call_tool("memory_set", {"key": "b", "value": "2"})  # then compacted away
    _ok("compact", db)
    client.call_tool("memory_set", {"key": "c", "value": "3"})
    result = _admin("incremental", db, delta, "--since", full)
    assert result.returncode == 1 and "predates the last compaction" in result.stderr


def _forged_compaction(db: sqlite3.Connection, facts: list) -> list:
    """A correctly hashed compaction record whose snapshot is wrong."""
    count, head = audit.verify(db)
    last = db.execute("SELECT MAX(id) FROM events").fetchone()[0]
    payload = audit.canonical({"compacted_from": {"count": count, "head": head, "last_id": last},
                               "store": audit.identity(db), "facts": facts, "embeddings": [], "expiries": []})
    event = (last + 1, "t", "attacker", "baseline", None, payload)
    return [*event, head, audit._digest(head, event, 2, None), 2, None]


def test_a_compaction_with_a_wrong_snapshot_is_rejected(make_client, tmp_path):
    db = tmp_path / "m.db"
    client = _client(make_client, db)
    client.call_tool("memory_set", {"key": "real", "value": "1"})
    client.close()
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        _, head = audit.verify(conn)
        last = conn.execute("SELECT MAX(id) FROM events").fetchone()[0]
        record = _forged_compaction(conn, [["forged", "x", "attacker", "t"]])
        with pytest.raises(ValueError, match="compaction snapshot differs"):
            recovery.apply_events(conn, [record], last, head)
        conn.rollback()
