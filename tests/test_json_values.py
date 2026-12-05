"""JSON values: validation on write and field queries with memory_query."""

import sys

from conftest import SERVER_CMD


def _text(result: dict) -> str:
    return "\n".join(b.get("text", "") for b in result.get("content", []) if b.get("type") == "text")


def _client(make_client, tmp_path):
    client = make_client([*SERVER_CMD, str(tmp_path / "m.db")], env={"MCP_EMBEDDINGS": "off"})
    client.initialize()
    return client


def _keys(result: dict) -> list[str]:
    assert result.get("isError") is not True, _text(result)
    return [line.split(" = ")[0] for line in _text(result).splitlines() if " = " in line]


def test_json_value_flag_rejects_invalid_json(make_client, tmp_path):
    client = _client(make_client, tmp_path)
    bad = client.call_tool("memory_set", {"key": "k", "value": "{not json", "json_value": True})
    assert bad.get("isError") is True and "not valid JSON" in _text(bad)
    assert client.call_tool("memory_get", {"key": "k"}).get("isError") is True
    ok = client.call_tool("memory_set", {"key": "k", "value": '{"a": 1}', "json_value": True})
    assert ok.get("isError") is not True


def test_query_by_field_with_typed_equality(make_client, tmp_path):
    client = _client(make_client, tmp_path)
    facts = {
        "task/1": '{"status": "open", "priority": 2, "done": false}',
        "task/2": '{"status": "closed", "priority": 1, "done": true}',
        "task/3": '{"status": "open", "priority": "2"}',
        "task/4": '{"priority": 1}',
        "note/plain": "not json at all",
        "note/array": "[1, 2, 3]",
    }
    for key, value in facts.items():
        client.call_tool("memory_set", {"key": key, "value": value})

    assert _keys(client.call_tool("memory_query", {"path": "$.status", "equals": '"open"'})) == ["task/1", "task/3"]
    # Number 2 and string "2" are different JSON values.
    assert _keys(client.call_tool("memory_query", {"path": "$.priority", "equals": "2"})) == ["task/1"]
    assert _keys(client.call_tool("memory_query", {"path": "$.priority", "equals": '"2"'})) == ["task/3"]
    # true must not match the number 1.
    assert _keys(client.call_tool("memory_query", {"path": "$.done", "equals": "true"})) == ["task/2"]
    assert _keys(client.call_tool("memory_query", {"path": "$.priority", "equals": "1"})) == ["task/2", "task/4"]
    # Without equals: facts where the field exists; non-JSON values are skipped.
    assert _keys(client.call_tool("memory_query", {"path": "$.status"})) == ["task/1", "task/2", "task/3"]
    assert _keys(client.call_tool("memory_query", {"path": "$[1]", "equals": "2"})) == ["note/array"]
    assert _keys(client.call_tool("memory_query", {"path": "$.status", "prefix": "task/2"})) == ["task/2"]


def test_query_pages_and_validates_input(make_client, tmp_path):
    client = _client(make_client, tmp_path)
    for i in range(3):
        client.call_tool("memory_set", {"key": f"j/{i}", "value": '{"x": 1}'})
    first = _text(client.call_tool("memory_query", {"path": "$.x", "limit": 2}))
    assert "pass after='j/1'" in first
    assert _keys(client.call_tool("memory_query", {"path": "$.x", "limit": 2, "after": "j/1"})) == ["j/2"]

    no_dollar = client.call_tool("memory_query", {"path": "x"})
    assert no_dollar.get("isError") is True and "starting with '$'" in _text(no_dollar)
    bad_equals = client.call_tool("memory_query", {"path": "$.x", "equals": "open"})
    assert bad_equals.get("isError") is True and "equals is not valid JSON" in _text(bad_equals)
    bad_path = client.call_tool("memory_query", {"path": "$.[", "equals": "1"})
    assert bad_path.get("isError") is True and "invalid JSON path" in _text(bad_path)
    empty = client.call_tool("memory_query", {"path": "$.missing"})
    assert "no JSON facts match" in _text(empty)


if __name__ == "__main__":
    sys.exit("run with pytest")


def test_json_looking_text_arguments_are_not_reinterpreted(make_client, tmp_path):
    # Regression: the SDK pre-parses string arguments typed `str | None`, so
    # '{"n": 2}' arrived as a dict and "null" as None. Found by the
    # randomized model test.
    client = _client(make_client, tmp_path)
    client.call_tool("memory_set", {"key": "obj", "value": '{"n": 2}'})
    cas = client.call_tool("memory_set", {"key": "obj", "value": "[1]", "expected_value": '{"n": 2}'})
    assert cas.get("isError") is not True, _text(cas)
    array_cas = client.call_tool("memory_set", {"key": "obj", "value": "z", "expected_value": "[1]"})
    assert array_cas.get("isError") is not True, _text(array_cas)

    # expected_value="null" is a real expectation, not "no condition".
    client.call_tool("memory_set", {"key": "k", "value": "actual"})
    guarded = client.call_tool("memory_set", {"key": "k", "value": "clobber", "expected_value": "null"})
    assert guarded.get("isError") is True and "CAS failed" in _text(guarded)
    assert "k = actual" in _text(client.call_tool("memory_get", {"key": "k"}))

    # A namespace named "null" is its own namespace.
    client.call_tool("memory_set", {"key": "k", "value": "in-null", "namespace": "null"})
    assert "k = actual" in _text(client.call_tool("memory_get", {"key": "k"}))
    assert "k = in-null" in _text(client.call_tool("memory_get", {"key": "k", "namespace": "null"}))

    # equals can match objects and arrays.
    client.call_tool("memory_set", {"key": "doc", "value": '{"meta": {"a": 1}, "tags": ["x"]}'})
    assert _keys(client.call_tool("memory_query", {"path": "$.meta", "equals": '{"a":1}'})) == ["doc"]
    assert _keys(client.call_tool("memory_query", {"path": "$.tags", "equals": '["x"]'})) == ["doc"]


def test_explicit_null_for_optional_text_arguments_means_not_set(make_client, tmp_path):
    # Hosts often send null for unset optional arguments; that must keep
    # working alongside the exact-`str` annotation that stops pre-parsing.
    client = _client(make_client, tmp_path)
    unset = {"client_id": None, "expected_value": None, "namespace": None}
    result = client.call_tool("memory_set", {"key": "k", "value": "v", **unset})
    assert result.get("isError") is not True, _text(result)
    assert "k = v" in _text(client.call_tool("memory_get", {"key": "k", "client_id": None, "namespace": None}))
    found = client.call_tool("memory_query", {"path": "$.a", "equals": None, "namespace": None})
    assert found.get("isError") is not True, _text(found)
