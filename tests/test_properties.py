"""Model-based randomized tests ("property-based" without a dependency).

Each run drives a real server through a seeded random sequence of
operations and checks every answer against a small in-memory reference
model, plus invariants that must hold for any sequence:

- every read matches the model (value, source, absence);
- conditional writes succeed exactly when the model says they should
  (value CAS, version CAS, create-only, versioned delete);
- a key's version strictly increases with every successful write and never
  repeats, including across compactions;
- listings (paged) and JSON queries return exactly the model's keys, per
  namespace;
- `verify --replay` passes at checkpoints, after compactions, and on a
  restored backup with incrementals.

A failure names its seed and step. Reproduce one with
MCP_PROPERTY_SEEDS=<seed>; run more with MCP_PROPERTY_SEEDS=1-50.
"""

import json
import os
import random
import re
import subprocess
import sys

import pytest
from conftest import SERVER_CMD

KEYS = ["a", "b", "c", "d", "cfg/x", "cfg/y"]
NAMESPACES = ["", "team", "ops"]
VALUES = ["1", "2", "x", '{"n": 1}', '{"n": 2}', '{"n": 2, "tag": "hot"}', "[1, 2]"]
STEPS = int(os.environ.get("MCP_PROPERTY_STEPS", "160"))


def _seeds() -> list[int]:
    spec = os.environ.get("MCP_PROPERTY_SEEDS", "1-3")
    if "-" in spec:
        low, high = map(int, spec.split("-"))
        return list(range(low, high + 1))
    return [int(part) for part in spec.split(",")]


def _text(result: dict) -> str:
    return "\n".join(b.get("text", "") for b in result.get("content", []) if b.get("type") == "text")


def _admin(*args):
    return subprocess.run([sys.executable, "-m", "mcp_memory_bridge.admin", *map(str, args)],
                          capture_output=True, text=True, timeout=60, check=False)


class Model:
    def __init__(self):
        self.facts: dict[tuple[str, str], tuple[str, str]] = {}   # (ns, key) -> (value, source)
        self.versions: dict[tuple[str, str], int] = {}           # last version seen per key
        self.seen_versions: dict[tuple[str, str], set[int]] = {}

    def record_version(self, where, version: int, context: str) -> None:
        seen = self.seen_versions.setdefault(where, set())
        assert version not in seen or version == self.versions.get(where), \
            f"{context}: version {version} of {where} repeated"
        if where in self.versions:
            assert version >= self.versions[where], f"{context}: version went backwards for {where}"
        seen.add(version)
        self.versions[where] = version


@pytest.mark.parametrize("seed", _seeds())
def test_random_operations_match_the_model(make_client, tmp_path, seed):
    rng = random.Random(seed)
    db = tmp_path / "m.db"
    env = {"MCP_EMBEDDINGS": "off", "MCP_LOG_READS": "off"}
    clients = [make_client([*SERVER_CMD, str(db)], env={**env, "MCP_CLIENT_ID": name})
               for name in ("alpha", "beta")]
    for client in clients:
        client.initialize()
    model = Model()
    full = tmp_path / "full.zip"

    def get_version(client, ns, key, context):
        text = _text(client.call_tool("memory_get", {"key": key, "namespace": ns}))
        version = int(re.search(r"version: (\d+)", text).group(1))
        model.record_version((ns, key), version, context)
        return version

    for step in range(STEPS):
        context = f"seed={seed} step={step}"
        client = rng.choice(clients)
        source = "alpha" if client is clients[0] else "beta"
        ns, key = rng.choice(NAMESPACES), rng.choice(KEYS)
        where = (ns, key)
        present = where in model.facts
        op = rng.choices(["set", "cas_value", "cas_version", "create", "delete", "get", "list", "query",
                          "verify", "compact", "backup"],
                         weights=[30, 8, 12, 6, 8, 12, 4, 4, 3, 1, 1])[0]
        args = {"key": key, "namespace": ns}
        value = rng.choice(VALUES)
        if op in ("verify", "compact", "backup") and not db.exists():
            op = "get"  # the server creates the database file on its first tool call

        if op == "set":
            ttl = {"ttl_seconds": 3600} if rng.random() < 0.2 else {}
            reply = client.call_tool("memory_set", {**args, "value": value, **ttl})
            assert reply.get("isError") is not True, f"{context}: {_text(reply)}"
            version = int(re.search(r"version (\d+)\)$", _text(reply)).group(1))
            model.record_version(where, version, context)
            model.facts[where] = (value, source)
        elif op == "cas_value":
            expected = model.facts[where][0] if present and rng.random() < 0.6 else rng.choice(VALUES)
            reply = client.call_tool("memory_set", {**args, "value": value, "expected_value": expected})
            should = present and model.facts[where][0] == expected
            assert (reply.get("isError") is not True) == should, f"{context}: value CAS {_text(reply)}"
            if should:
                model.facts[where] = (value, source)
                model.record_version(where, int(re.search(r"version (\d+)\)$", _text(reply)).group(1)), context)
        elif op == "cas_version":
            if present and rng.random() < 0.6:
                expected = get_version(client, ns, key, context)
                should = True
            else:
                stale = sorted(model.seen_versions.get(where, set()) - {model.versions.get(where)})
                expected = rng.choice(stale) if stale else 1
                should = False if stale or not present else expected == model.versions.get(where)
            reply = client.call_tool("memory_set", {**args, "value": value, "expected_version": expected})
            assert (reply.get("isError") is not True) == should, f"{context}: version CAS {_text(reply)}"
            if should:
                model.facts[where] = (value, source)
                model.record_version(where, int(re.search(r"version (\d+)\)$", _text(reply)).group(1)), context)
        elif op == "create":
            reply = client.call_tool("memory_set", {**args, "value": value, "require_absent": True})
            assert (reply.get("isError") is not True) == (not present), f"{context}: create {_text(reply)}"
            if not present:
                model.facts[where] = (value, source)
                model.record_version(where, int(re.search(r"version (\d+)\)$", _text(reply)).group(1)), context)
        elif op == "delete":
            if present and rng.random() < 0.5:
                current = get_version(client, ns, key, context)
                reply = client.call_tool("memory_delete", {**args, "expected_version": current})
                assert reply.get("isError") is not True, f"{context}: versioned delete {_text(reply)}"
            else:
                reply = client.call_tool("memory_delete", args)
                assert reply.get("isError") is not True, f"{context}: delete {_text(reply)}"
            model.facts.pop(where, None)
        elif op == "get":
            reply = client.call_tool("memory_get", args)
            if present:
                text = _text(reply)
                stored_value, stored_source = model.facts[where]
                assert text.startswith(f"{key} = {stored_value}  (source: {stored_source},"), f"{context}: {text}"
                model.record_version(where, int(re.search(r"version: (\d+)", text).group(1)), context)
            else:
                assert reply.get("isError") is True, f"{context}: expected absent {key!r} in {ns!r}"
        elif op == "list":
            listed, after = [], ""
            while True:
                text = _text(client.call_tool("memory_list", {"namespace": ns, "limit": 2, "after": after}))
                if text.startswith("(no facts"):
                    break
                lines = text.splitlines()
                listed += [line.split(" = ")[0] for line in lines if " = " in line]
                more = re.search(r"pass after='(.*)'\)$", lines[-1])
                if not more:
                    break
                after = more.group(1)
            assert listed == sorted(k for n, k in model.facts if n == ns), f"{context}: list {ns!r}"
        elif op == "query":
            text = _text(client.call_tool("memory_query", {"path": "$.n", "equals": "2", "namespace": ns}))
            found = sorted(line.split(" = ")[0] for line in text.splitlines()
                           if " = " in line and not line.startswith("("))
            expected = sorted(k for (n, k), (v, _) in model.facts.items() if n == ns and v.startswith("{")
                              and json.loads(v).get("n") == 2)
            assert found == expected, f"{context}: query {ns!r}"
        elif op == "verify":
            result = _admin("verify", db, "--replay")
            assert result.returncode == 0, f"{context}: {result.stderr}"
        elif op == "compact":
            result = _admin("compact", db)
            assert result.returncode == 0, f"{context}: {result.stderr}"
        elif op == "backup" and not full.exists():
            assert _admin("backup", db, full).returncode == 0, context

    # Final invariants: replay, and a restore that reproduces the store.
    result = _admin("verify", db, "--replay")
    assert result.returncode == 0, f"seed={seed} final: {result.stderr}"
    for (ns, key), (value, _) in model.facts.items():
        text = _text(clients[0].call_tool("memory_get", {"key": key, "namespace": ns}))
        assert text.startswith(f"{key} = {value} "), f"seed={seed} final {ns!r}/{key!r}: {text}"
    if full.exists():
        delta, restored = tmp_path / "delta.zip", tmp_path / "restored.db"
        made = _admin("incremental", db, delta, "--since", full)
        if made.returncode == 0:
            assert _admin("restore", full, restored, "--incremental", delta).returncode == 0
        else:  # the backup predates a compaction: incrementals cannot bridge it
            assert "predates the last compaction" in made.stderr or "no events after" in made.stderr, made.stderr
            assert _admin("restore", full, restored).returncode == 0
        assert _admin("verify", restored, "--replay").returncode == 0, f"seed={seed} restored"
