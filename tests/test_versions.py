"""Fact versions: expected_version CAS on memory_set and memory_delete,
including the A -> B -> A case value CAS cannot see, a cross-process race,
and versions surviving backup, incremental restore, and replay."""

import re
import sqlite3
import subprocess
import sys
import threading
from contextlib import closing

from conftest import SERVER_CMD


def _text(result: dict) -> str:
    return "\n".join(b.get("text", "") for b in result.get("content", []) if b.get("type") == "text")


def _client(make_client, db, **env):
    client = make_client([*SERVER_CMD, str(db)], env={"MCP_EMBEDDINGS": "off", **env})
    client.initialize()
    return client


def _version(client, key: str) -> int:
    text = _text(client.call_tool("memory_get", {"key": key}))
    match = re.search(r"version: (\d+)\)", text)
    assert match, text
    return int(match.group(1))


def _set_version(result: dict) -> int:
    assert result.get("isError") is not True, _text(result)
    match = re.search(r"version (\d+)\)$", _text(result))
    assert match, _text(result)
    return int(match.group(1))


def _admin(*args):
    return subprocess.run([sys.executable, "-m", "mcp_memory_bridge.admin", *map(str, args)],
                          capture_output=True, text=True, timeout=30, check=False)


def test_set_reports_the_version_get_returns(make_client, tmp_path):
    client = _client(make_client, tmp_path / "m.db")
    first = _set_version(client.call_tool("memory_set", {"key": "k", "value": "a"}))
    assert _version(client, "k") == first
    second = _set_version(client.call_tool("memory_set", {"key": "k", "value": "b"}))
    assert second > first
    assert _version(client, "k") == second


def test_expected_version_catches_a_b_a_that_value_cas_misses(make_client, tmp_path):
    db = tmp_path / "m.db"
    alice = _client(make_client, db)
    bob = _client(make_client, db)
    alice.call_tool("memory_set", {"key": "k", "value": "A"})
    seen = _version(alice, "k")

    bob.call_tool("memory_set", {"key": "k", "value": "B", "client_id": "bob"})
    bob.call_tool("memory_set", {"key": "k", "value": "A", "client_id": "bob"})

    stale = alice.call_tool("memory_set", {"key": "k", "value": "alice", "expected_version": seen})
    assert stale.get("isError") is True
    assert f"expected version {seen}, current version is" in _text(stale)
    assert "k = A" in _text(alice.call_tool("memory_get", {"key": "k"}))  # unchanged

    # The same write guarded by value would have gone through:
    by_value = alice.call_tool("memory_set", {"key": "k", "value": "alice", "expected_value": "A"})
    assert by_value.get("isError") is not True


def test_expected_version_success_and_cas_fail_logging(make_client, tmp_path):
    client = _client(make_client, tmp_path / "m.db")
    client.call_tool("memory_set", {"key": "k", "value": "v1"})
    current = _version(client, "k")
    new = _set_version(client.call_tool(
        "memory_set", {"key": "k", "value": "v2", "expected_version": current}))
    assert new > current and _version(client, "k") == new

    missing = client.call_tool("memory_set", {"key": "nope", "value": "x", "expected_version": 1})
    assert missing.get("isError") is True
    assert "expected version 1, key does not exist" in _text(missing)
    history = _text(client.call_tool("memory_history", {"key": "nope"}))
    assert "cas_fail" in history


def test_delete_with_expected_version(make_client, tmp_path):
    client = _client(make_client, tmp_path / "m.db")
    client.call_tool("memory_set", {"key": "k", "value": "v1"})
    old = _version(client, "k")
    client.call_tool("memory_set", {"key": "k", "value": "v2"})

    stale = client.call_tool("memory_delete", {"key": "k", "expected_version": old})
    assert stale.get("isError") is True and "CAS failed" in _text(stale)
    assert "k = v2" in _text(client.call_tool("memory_get", {"key": "k"}))
    assert "delete: expected version" in _text(client.call_tool("memory_history", {"key": "k"}))

    done = client.call_tool("memory_delete", {"key": "k", "expected_version": _version(client, "k")})
    assert done.get("isError") is not True and "deleted 'k'" in _text(done)
    assert client.call_tool("memory_get", {"key": "k"}).get("isError") is True


def test_conditions_are_mutually_exclusive_and_versions_non_negative(make_client, tmp_path):
    client = _client(make_client, tmp_path / "m.db")
    both = client.call_tool(
        "memory_set", {"key": "k", "value": "v", "expected_value": "x", "expected_version": 1})
    assert both.get("isError") is True
    assert "expected_value and expected_version are mutually exclusive" in _text(both)
    negative = client.call_tool("memory_delete", {"key": "k", "expected_version": -1})
    assert negative.get("isError") is True and "must be >= 0" in _text(negative)


def test_concurrent_version_cas_across_processes_has_one_winner(make_client, tmp_path):
    db = tmp_path / "m.db"
    seed = _client(make_client, db)
    seed.call_tool("memory_set", {"key": "counter", "value": "0"})
    seen = _version(seed, "counter")
    racers = [_client(make_client, db) for _ in range(4)]
    barrier = threading.Barrier(len(racers))
    results: list[dict] = [{}] * len(racers)

    def race(index: int) -> None:
        barrier.wait()
        results[index] = racers[index].call_tool(
            "memory_set",
            {"key": "counter", "value": f"racer-{index}", "expected_version": seen},
        )

    threads = [threading.Thread(target=race, args=(i,)) for i in range(len(racers))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    winners = [r for r in results if r.get("isError") is not True]
    assert len(winners) == 1, [_text(r) for r in results]
    losers = [r for r in results if r.get("isError") is True]
    assert all("CAS failed" in _text(r) for r in losers)


def test_versions_survive_backup_incremental_restore_and_replay(make_client, tmp_path):
    db, full, delta, restored = (tmp_path / n for n in ("m.db", "full.zip", "delta.zip", "r.db"))
    live = _client(make_client, db)
    live.call_tool("memory_set", {"key": "a", "value": "1"})
    assert _admin("backup", db, full).returncode == 0
    live.call_tool("memory_set", {"key": "b", "value": "2"})
    expected_b = _set_version(live.call_tool(
        "memory_set", {"key": "b", "value": "3", "expected_version": _version(live, "b")}))
    expected_a = _version(live, "a")
    assert _admin("incremental", db, delta, "--since", full).returncode == 0
    result = _admin("restore", full, restored, "--incremental", delta)
    assert result.returncode == 0, result.stderr
    assert _admin("verify", restored, "--replay").returncode == 0

    reader = _client(make_client, restored, MCP_LOG_READS="off")
    assert _version(reader, "a") == expected_a
    assert _version(reader, "b") == expected_b


def test_fact_without_set_event_reports_the_baseline_id(make_client, tmp_path):
    db = tmp_path / "m.db"
    client = _client(make_client, db)
    client.call_tool("memory_set", {"key": "seed", "value": "x"})  # creates the schema
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("INSERT INTO facts VALUES ('orphan', 'v', 'import', 't')")
        baseline = conn.execute("SELECT MAX(id) FROM events WHERE action = 'baseline'").fetchone()[0]
    assert _version(client, "orphan") == baseline
    new = _set_version(client.call_tool(
        "memory_set", {"key": "orphan", "value": "w", "expected_version": baseline}))
    assert new > baseline
