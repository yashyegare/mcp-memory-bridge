# Changelog

## 0.2.0

### Added
- **Namespaces.** Every tool takes `namespace`; `MCP_NAMESPACE` sets a
  default, and a per-client HTTP credential can be confined to one.
- **Expiring facts.** `memory_set(ttl_seconds=...)`. Expiry and purge are
  audit events, so replay, backups, and followers reproduce them exactly.
- **JSON values.** `memory_set(json_value=True)` validates JSON;
  `memory_query(path, equals)` finds facts by field with type-exact matching.
- **Change notifications.** Facts are `memory://fact/...` resources;
  `resources/subscribe` delivers `notifications/resources/updated` for
  changes from any process, deletions, and expiries (stdio).
- **Compaction.** `mcp-memory-admin compact` replaces the history with one
  baseline that stays chained to the old head; backups, incrementals, and
  followers apply it.
- **Replication.** Leader endpoints plus `mcp-memory-admin follow` for
  read-only followers that verify every event against the hash chain;
  `MCP_READ_ONLY=1` serves them. New `replicate` credential scope.
  `docs/REPLICATION.md` describes the path to Raft.
- **Faster semantic search.** A cached vector matrix makes warm queries about
  50x faster with exact results (`tools/bench_search.py`).
- **Model-based randomized tests** (`tests/test_properties.py`).
- Demo GIF rendered from a real session (`tools/make_demo_gif.py`).

### Fixed
- Optional text arguments such as `expected_value="null"` or a JSON object
  string were reinterpreted by the SDK, turning a guarded write into an
  unconditional one. See docs/NOTES.md, section 5. An explicit JSON null
  for these arguments still means "not set".

### Changed
- A fact with no surviving `set` event reports the baseline's ID as its
  version instead of 0, so versions never repeat across compactions.
- Every write starts with `BEGIN IMMEDIATE`.
- Keys may no longer contain `::`, which now separates a namespace from its
  key. Existing facts with such keys are untouched but are only reachable
  through the namespace their prefix names.
- Credential scopes may now be listed in any order and may include
  `replicate`; `read` is still required.

## 0.1.0

First packaged release: installable `mcp-memory-bridge` and
`mcp-memory-admin` commands, version-based compare-and-swap, and the WAL
startup retry fix.
