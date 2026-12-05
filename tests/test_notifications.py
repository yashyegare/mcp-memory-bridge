"""Facts as resources, and change notifications across server processes."""

import json
import time

import pytest
from conftest import SERVER_CMD
from raw_client import MCPError, RawHTTPMCPClient
from test_phase5_http import TOKEN, _serve_http

UPDATED = "notifications/resources/updated"


def _client(make_client, db, **env):
    client = make_client([*SERVER_CMD, str(db)],
                         env={"MCP_EMBEDDINGS": "off", "MCP_WATCH_INTERVAL": "0.1", **env})
    client.initialize()
    return client


def _resource(client, uri) -> dict:
    return json.loads(client.read_resource(uri)["contents"][0]["text"])


def test_fact_resource_reads_and_respects_namespaces(make_client, tmp_path):
    client = _client(make_client, tmp_path / "m.db")
    client.call_tool("memory_set", {"key": "user/theme", "value": "dark", "ttl_seconds": 3600})
    client.call_tool("memory_set", {"key": "user/theme", "value": "team-dark", "namespace": "team"})

    fact = _resource(client, "memory://fact/user%2Ftheme")
    assert fact["key"] == "user/theme" and fact["value"] == "dark" and fact["namespace"] == ""
    assert fact["expires_at"] and fact["version"] > 0
    assert _resource(client, "memory://fact/team%3A%3Auser%2Ftheme")["value"] == "team-dark"
    with pytest.raises(MCPError):
        client.read_resource("memory://fact/missing")


def test_subscriber_is_notified_of_changes_from_another_process(make_client, tmp_path):
    db = tmp_path / "m.db"
    watcher, writer = _client(make_client, db), _client(make_client, db)
    writer.call_tool("memory_set", {"key": "status", "value": "draft"})
    uri = "memory://fact/status"
    watcher.subscribe(uri)

    writer.call_tool("memory_set", {"key": "status", "value": "final"})
    note = watcher.wait_for_notification(UPDATED, timeout=5)
    assert note["params"]["uri"] == uri
    assert _resource(watcher, uri)["value"] == "final"

    writer.call_tool("memory_delete", {"key": "status"})
    assert watcher.wait_for_notification(UPDATED, timeout=5)["params"]["uri"] == uri

    # Creating a fact that did not exist when subscribing also notifies.
    writer.call_tool("memory_set", {"key": "status", "value": "back"})
    assert watcher.wait_for_notification(UPDATED, timeout=5)["params"]["uri"] == uri

    watcher.unsubscribe(uri)
    writer.call_tool("memory_set", {"key": "status", "value": "quiet"})
    time.sleep(0.5)
    with pytest.raises(ConnectionError):
        watcher.wait_for_notification(UPDATED, timeout=0.5)


def test_expiry_notifies_without_any_write(make_client, tmp_path):
    client = _client(make_client, tmp_path / "m.db")
    client.call_tool("memory_set", {"key": "lease", "value": "held", "ttl_seconds": 1})
    client.subscribe("memory://fact/lease")
    assert client.wait_for_notification(UPDATED, timeout=5)["params"]["uri"] == "memory://fact/lease"


def test_unrelated_changes_do_not_notify(make_client, tmp_path):
    client = _client(make_client, tmp_path / "m.db")
    client.call_tool("memory_set", {"key": "watched", "value": "1"})
    client.subscribe("memory://fact/watched")
    client.call_tool("memory_set", {"key": "other", "value": "2"})
    with pytest.raises(ConnectionError):
        client.wait_for_notification(UPDATED, timeout=0.8)


def test_invalid_subscriptions_are_refused(make_client, tmp_path):
    client = _client(make_client, tmp_path / "m.db")
    with pytest.raises(MCPError):
        client.subscribe("file:///etc/passwd")
    with pytest.raises(MCPError):
        client.subscribe("memory://fact/bad%3A%3Aname%3A%3Ax")  # "::" inside the key


def test_http_transport_refuses_subscriptions(tmp_path):
    with _serve_http(tmp_path / "m.db", MCP_AUTH_TOKEN=TOKEN) as url:
        client = RawHTTPMCPClient(url, token=TOKEN)
        client.initialize()
        with pytest.raises(MCPError, match="stdio"):
            client._request("resources/subscribe", {"uri": "memory://fact/k"})
        client.close()
