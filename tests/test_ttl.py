"""Expiring facts: hidden at expiry, purged as audited deletes, and rebuilt
exactly by replay, backup, and incremental restore."""

import sqlite3
import subprocess
import sys
import time
from contextlib import closing

from conftest import SERVER_CMD


def _text(result: dict) -> str:
    return "\n".join(b.get("text", "") for b in result.get("content", []) if b.get("type") == "text")


def _client(make_client, db, **env):
    client = make_client([*SERVER_CMD, str(db)], env={"MCP_EMBEDDINGS": "off", **env})
    client.initialize()
    return client


def _admin(*args):
    return subprocess.run([sys.executable, "-m", "mcp_memory_bridge.admin", *map(str, args)],
                          capture_output=True, text=True, timeout=30, check=False)


def _verified(db) -> None:
    result = _admin("verify", db, "--replay")
    assert result.returncode == 0, result.stdout + result.stderr


def test_expired_fact_is_hidden_then_purged_with_an_audited_delete(make_client, tmp_path):
    db = tmp_path / "m.db"
    client = _client(make_client, db)
    client.call_tool("memory_set", {"key": "temp", "value": "soon gone", "ttl_seconds": 1})
    client.call_tool("memory_set", {"key": "keep", "value": "stays"})
    shown = _text(client.call_tool("memory_get", {"key": "temp"}))
    assert "temp = soon gone" in shown and "expires: " in shown
    assert "expires" not in _text(client.call_tool("memory_get", {"key": "keep"}))
    _verified(db)  # an expiry pending in the live table replays exactly

    time.sleep(1.2)
    assert client.call_tool("memory_get", {"key": "temp"}).get("isError") is True
    assert "temp" not in _text(client.call_tool("memory_list", {}))
    with closing(sqlite3.connect(db)) as conn:  # hidden, not yet purged
        assert conn.execute("SELECT COUNT(*) FROM facts WHERE key='temp'").fetchone()[0] == 1
    _verified(db)

    client.call_tool("memory_set", {"key": "other", "value": "x"})  # any write purges
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM facts WHERE key='temp'").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM fact_expiry").fetchone()[0] == 0
    history = _text(client.call_tool("memory_history", {"key": "temp"}))
    assert "expire" in history and "system:ttl" in history and "delete: expired" in history
    _verified(db)


def test_ttl_interacts_correctly_with_rewrites_and_conditions(make_client, tmp_path):
    db = tmp_path / "m.db"
    client = _client(make_client, db)
    client.call_tool("memory_set", {"key": "k", "value": "v1", "ttl_seconds": 1})
    client.call_tool("memory_set", {"key": "k", "value": "v2"})  # rewrite without TTL keeps it
    client.call_tool("memory_set", {"key": "gone", "value": "old", "ttl_seconds": 1})
    time.sleep(1.2)
    assert "k = v2" in _text(client.call_tool("memory_get", {"key": "k"}))

    # An expired fact counts as absent for create-only and CAS.
    created = client.call_tool("memory_set", {"key": "gone", "value": "new", "require_absent": True})
    assert created.get("isError") is not True, _text(created)
    client.call_tool("memory_set", {"key": "cas", "value": "x", "ttl_seconds": 1})
    time.sleep(1.2)
    stale = client.call_tool("memory_set", {"key": "cas", "value": "y", "expected_value": "x"})
    assert stale.get("isError") is True and "actual is None" in _text(stale)

    invalid = client.call_tool("memory_set", {"key": "k", "value": "v", "ttl_seconds": 0})
    assert invalid.get("isError") is True and "ttl_seconds must be" in _text(invalid)
    _verified(db)


def test_expiries_survive_backup_and_incremental_restore(make_client, tmp_path):
    db, full, delta, restored = (tmp_path / n for n in ("m.db", "full.zip", "delta.zip", "r.db"))
    client = _client(make_client, db)
    client.call_tool("memory_set", {"key": "before", "value": "1", "ttl_seconds": 3600})
    assert _admin("backup", db, full).returncode == 0
    client.call_tool("memory_set", {"key": "after", "value": "2", "ttl_seconds": 7200})
    client.call_tool("memory_set", {"key": "before", "value": "1b"})  # clears its expiry
    assert _admin("incremental", db, delta, "--since", full).returncode == 0
    result = _admin("restore", full, restored, "--incremental", delta)
    assert result.returncode == 0, result.stderr
    _verified(restored)
    with closing(sqlite3.connect(db)) as live, closing(sqlite3.connect(restored)) as copy:
        query = "SELECT key, expires_at FROM fact_expiry ORDER BY key"
        assert live.execute(query).fetchall() == copy.execute(query).fetchall()
        assert [k for k, _ in copy.execute(query)] == ["after"]


def test_tampered_expiry_fails_replay(make_client, tmp_path):
    db = tmp_path / "m.db"
    client = _client(make_client, db)
    client.call_tool("memory_set", {"key": "k", "value": "v", "ttl_seconds": 3600})
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("UPDATE fact_expiry SET expires_at = '2999-01-01T00:00:00.000Z'")
    result = _admin("verify", db, "--replay")
    assert result.returncode != 0 and "expiries differ" in (result.stdout + result.stderr)
