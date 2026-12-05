"""Leader-to-follower replication over HTTP: bootstrap, incremental sync,
compaction, read-only serving, fork detection, and scope enforcement."""

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import urllib.error
import urllib.request
from contextlib import closing

import pytest
from conftest import SERVER_CMD
from raw_client import RawHTTPMCPClient
from test_phase5_http import _serve_http

REPLICA = "r" * 43
WRITER = "w" * 43
READER = "q" * 43


def _text(result: dict) -> str:
    return "\n".join(b.get("text", "") for b in result.get("content", []) if b.get("type") == "text")


def _credentials(path):
    entry = lambda token, scopes, **extra: {  # noqa: E731
        "token_sha256": hashlib.sha256(token.encode()).hexdigest(), "scopes": scopes, **extra}
    path.write_text(json.dumps({
        "replica": entry(REPLICA, ["read", "replicate"]),
        "writer": entry(WRITER, ["read", "write"]),
        "reader": entry(READER, ["read"]),
    }))
    return path


def _follow(url, database, token=REPLICA):
    return subprocess.run(
        [sys.executable, "-m", "mcp_memory_bridge.admin", "follow", url, str(database), "--once", "--batch", "3"],
        capture_output=True, text=True, timeout=60, env={**os.environ, "MCP_REPLICATION_TOKEN": token})


def _admin(*args):
    return subprocess.run([sys.executable, "-m", "mcp_memory_bridge.admin", *map(str, args)],
                          capture_output=True, text=True, timeout=30, check=False)


def _dump(db):
    with closing(sqlite3.connect(db)) as conn:
        return {table: conn.execute(f"SELECT * FROM {table} ORDER BY 1").fetchall()
                for table in ("events", "facts", "fact_expiry", "fact_embeddings")}


def test_follower_bootstraps_syncs_and_follows_compaction(tmp_path):
    leader_db, follower_db = tmp_path / "leader.db", tmp_path / "follower.db"
    with _serve_http(leader_db, MCP_AUTH_CLIENTS_FILE=str(_credentials(tmp_path / "c.json"))) as url:
        writer = RawHTTPMCPClient(url, WRITER)
        writer.initialize()
        writer.call_tool("memory_set", {"key": "a", "value": "1"})
        writer.call_tool("memory_set", {"key": "b", "value": "2", "namespace": "team"})

        first = _follow(url, follower_db)
        assert first.returncode == 0, first.stderr
        assert "bootstrapped" in first.stderr
        assert _dump(follower_db) == _dump(leader_db)

        # More history than one batch: sets, a TTL, a delete, a CAS failure.
        for i in range(7):
            writer.call_tool("memory_set", {"key": "a", "value": f"v{i}"})
        writer.call_tool("memory_set", {"key": "temp", "value": "t", "ttl_seconds": 3600})
        writer.call_tool("memory_delete", {"key": "b", "namespace": "team"})
        writer.call_tool("memory_set", {"key": "a", "value": "x", "expected_value": "wrong"})
        second = _follow(url, follower_db)
        assert second.returncode == 0, second.stderr
        assert "applied" in second.stderr
        assert _dump(follower_db) == _dump(leader_db)

        # The leader compacts while running; the follower applies it too.
        assert _admin("compact", leader_db).returncode == 0
        writer.call_tool("memory_set", {"key": "after", "value": "compaction"})
        third = _follow(url, follower_db)
        assert third.returncode == 0, third.stderr
        assert _dump(follower_db) == _dump(leader_db)
        assert _admin("verify", follower_db, "--replay").returncode == 0
        assert _admin("head", follower_db).stdout == _admin("head", leader_db).stdout
        writer.close()


def test_read_only_replica_serves_reads_without_changing_its_log(make_client, tmp_path):
    leader_db, follower_db = tmp_path / "leader.db", tmp_path / "follower.db"
    with _serve_http(leader_db, MCP_AUTH_CLIENTS_FILE=str(_credentials(tmp_path / "c.json"))) as url:
        writer = RawHTTPMCPClient(url, WRITER)
        writer.initialize()
        writer.call_tool("memory_set", {"key": "k", "value": "from leader"})
        assert _follow(url, follower_db).returncode == 0
        writer.close()
    before = _dump(follower_db)["events"]
    replica = make_client([*SERVER_CMD, str(follower_db)], env={"MCP_EMBEDDINGS": "off", "MCP_READ_ONLY": "1"})
    replica.initialize()
    assert "k = from leader" in _text(replica.call_tool("memory_get", {"key": "k"}))
    assert "k = from leader" in _text(replica.call_tool("memory_list", {}))
    for tool, args in (("memory_set", {"key": "k", "value": "local"}), ("memory_delete", {"key": "k"})):
        refused = replica.call_tool(tool, args)
        assert refused.get("isError") is True and "read-only replica" in _text(refused)
    assert _dump(follower_db)["events"] == before  # reads were not logged


def test_follower_stops_on_a_forked_log(tmp_path):
    leader_db, follower_db = tmp_path / "leader.db", tmp_path / "follower.db"
    with _serve_http(leader_db, MCP_AUTH_CLIENTS_FILE=str(_credentials(tmp_path / "c.json"))) as url:
        writer = RawHTTPMCPClient(url, WRITER)
        writer.initialize()
        writer.call_tool("memory_set", {"key": "k", "value": "1"})
        assert _follow(url, follower_db).returncode == 0
        # Someone writes to the follower directly: its log forks.
        from mcp_memory_bridge import audit
        with closing(sqlite3.connect(follower_db)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            audit.append(conn, "t", "intruder", "set", "k", "forked")
        writer.call_tool("memory_set", {"key": "k", "value": "2"})
        forked = _follow(url, follower_db)
        assert forked.returncode == 1
        assert "409" in forked.stderr and "not on the leader's chain" in forked.stderr
        writer.close()


def test_replication_endpoints_require_the_replicate_scope(tmp_path):
    with _serve_http(tmp_path / "leader.db", MCP_AUTH_CLIENTS_FILE=str(_credentials(tmp_path / "c.json"))) as url:
        base = url.removesuffix("/mcp")
        for token in (READER, WRITER):
            request = urllib.request.Request(f"{base}/replication/snapshot",
                                             headers={"Authorization": f"Bearer {token}"})
            with pytest.raises(urllib.error.HTTPError) as caught:
                urllib.request.urlopen(request, timeout=10)
            assert caught.value.code == 403
        request = urllib.request.Request(f"{base}/replication/events?after_id=1&head=x")
        with pytest.raises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(request, timeout=10)
        assert caught.value.code == 401


def test_namespace_bound_credentials_cannot_replicate(tmp_path):
    from mcp_memory_bridge.http_transport import Credentials

    config = tmp_path / "c.json"
    config.write_text(json.dumps({"x": {"token_sha256": "0" * 64, "scopes": ["read", "replicate"],
                                        "namespace": "team"}}))
    with pytest.raises(ValueError, match="cannot have the replicate scope"):
        Credentials(str(config), "")
