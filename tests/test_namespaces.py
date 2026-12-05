"""Namespaces: separate memories in one database, and per-token confinement."""

import hashlib
import json
import os
import sqlite3
import subprocess
from contextlib import closing

from conftest import SERVER_CMD
from raw_client import RawHTTPMCPClient
from test_phase5_http import _serve_http


def _text(result: dict) -> str:
    return "\n".join(b.get("text", "") for b in result.get("content", []) if b.get("type") == "text")


def _client(make_client, db, **env):
    client = make_client([*SERVER_CMD, str(db)], env={"MCP_EMBEDDINGS": "off", **env})
    client.initialize()
    return client


def test_same_key_in_different_namespaces_is_independent(make_client, tmp_path):
    db = tmp_path / "m.db"
    client = _client(make_client, db)
    client.call_tool("memory_set", {"key": "theme", "value": "global"})
    client.call_tool("memory_set", {"key": "theme", "value": "a-value", "namespace": "proj-a"})
    client.call_tool("memory_set", {"key": "theme", "value": "b-value", "namespace": "proj-b"})

    assert "theme = global" in _text(client.call_tool("memory_get", {"key": "theme"}))
    assert "theme = a-value" in _text(client.call_tool("memory_get", {"key": "theme", "namespace": "proj-a"}))
    assert "theme = b-value" in _text(client.call_tool("memory_get", {"key": "theme", "namespace": "proj-b"}))

    # Listings stay inside their namespace and show keys without the prefix.
    assert _text(client.call_tool("memory_list", {})).splitlines() == ["theme = global  (source: anonymous)"]
    assert _text(client.call_tool("memory_list", {"namespace": "proj-a"})).splitlines() == [
        "theme = a-value  (source: anonymous)"]

    client.call_tool("memory_delete", {"key": "theme", "namespace": "proj-a"})
    assert client.call_tool("memory_get", {"key": "theme", "namespace": "proj-a"}).get("isError") is True
    assert "theme = b-value" in _text(client.call_tool("memory_get", {"key": "theme", "namespace": "proj-b"}))
    history = _text(client.call_tool("memory_history", {"key": "theme", "namespace": "proj-a"}))
    assert "a-value" in history and "delete" in history and "b-value" not in history

    with closing(sqlite3.connect(db)) as conn:  # stored as ordinary keys
        assert sorted(r[0] for r in conn.execute("SELECT key FROM facts")) == ["proj-b::theme", "theme"]


def test_query_paging_and_default_namespace(make_client, tmp_path):
    db = tmp_path / "m.db"
    scoped = _client(make_client, db, MCP_NAMESPACE="team")
    for i in range(3):
        scoped.call_tool("memory_set", {"key": f"t/{i}", "value": '{"open": true}'})
    first = _text(scoped.call_tool("memory_list", {"limit": 2}))
    assert first.splitlines()[0].startswith("t/0 = ") and "pass after='t/1'" in first
    assert _text(scoped.call_tool("memory_list", {"limit": 2, "after": "t/1"})).startswith("t/2 = ")
    assert len(_text(scoped.call_tool("memory_query", {"path": "$.open", "equals": "true"})).splitlines()) == 3

    other = _client(make_client, db)
    assert "no facts" in _text(other.call_tool("memory_list", {}))
    assert "no JSON facts" in _text(other.call_tool("memory_query", {"path": "$.open"}))
    assert "t/0" in _text(other.call_tool("memory_list", {"namespace": "team"}))


def test_namespace_and_key_validation(make_client, tmp_path):
    client = _client(make_client, tmp_path / "m.db")
    sep = client.call_tool("memory_set", {"key": "a::b", "value": "x"})
    assert sep.get("isError") is True and "may not contain '::'" in _text(sep)
    bad = client.call_tool("memory_set", {"key": "k", "value": "x", "namespace": "has space"})
    assert bad.get("isError") is True and "namespace must be" in _text(bad)
    refused = subprocess.run([*SERVER_CMD, str(tmp_path / "x.db")], capture_output=True, text=True,
                             timeout=30, env={**os.environ, "MCP_NAMESPACE": "bad name"}, input="")
    assert refused.returncode == 2 and "MCP_NAMESPACE" in refused.stderr


def test_http_credential_is_confined_to_its_namespace(tmp_path):
    config = tmp_path / "clients.json"
    alice, admin = "a" * 43, "c" * 43
    config.write_text(json.dumps({
        "alice": {"token_sha256": hashlib.sha256(alice.encode()).hexdigest(),
                  "scopes": ["read", "write"], "namespace": "alice-space"},
        "admin": {"token_sha256": hashlib.sha256(admin.encode()).hexdigest(),
                  "scopes": ["read", "write"]},
    }))
    with _serve_http(tmp_path / "m.db", MCP_AUTH_CLIENTS_FILE=str(config)) as url:
        a, root = RawHTTPMCPClient(url, alice), RawHTTPMCPClient(url, admin)
        a.initialize()
        root.initialize()
        root.call_tool("memory_set", {"key": "secret", "value": "global-only"})
        assert not a.call_tool("memory_set", {"key": "note", "value": "mine"}).get("isError")
        # Alice sees only her namespace, without passing it.
        assert "note = mine" in _text(a.call_tool("memory_get", {"key": "note"}))
        assert a.call_tool("memory_get", {"key": "secret"}).get("isError") is True
        assert "secret" not in _text(a.call_tool("memory_list", {}))
        escape = a.call_tool("memory_get", {"key": "secret", "namespace": "other"})
        assert escape.get("isError") is True and "limited to namespace 'alice-space'" in _text(escape)
        # An unconfined credential can reach her namespace explicitly.
        assert "note = mine" in _text(root.call_tool("memory_get", {"key": "note", "namespace": "alice-space"}))
        a.close()
        root.close()


def test_credentials_reject_an_invalid_namespace(tmp_path):
    from mcp_memory_bridge.http_transport import Credentials

    config = tmp_path / "clients.json"
    config.write_text(json.dumps({"x": {"token_sha256": "0" * 64, "scopes": ["read"], "namespace": "no spaces"}}))
    try:
        Credentials(str(config), "")
    except ValueError as exc:
        assert "namespace must be" in str(exc)
    else:
        raise AssertionError("invalid namespace accepted")
