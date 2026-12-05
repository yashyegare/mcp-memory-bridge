# mcp-memory-bridge

[![tests](https://github.com/yashyegare/mcp-memory-bridge/actions/workflows/tests.yml/badge.svg)](https://github.com/yashyegare/mcp-memory-bridge/actions/workflows/tests.yml)

**Shared memory for your AI tools.** Point Claude Desktop, Cursor, or any other
MCP client at the same SQLite file and they all read and write the same facts,
with a record of who wrote what, optional checks so one client can't silently
undo another's change, and backups you can verify.

- **One store, many clients.** Every client that uses the same database file
  sees the same memory, over stdio or authenticated HTTP.
- **Know who changed what.** Every write is attributed and kept in a
  tamper-evident audit log, so an overwrite is never a mystery.
- **Safe concurrent writes.** Last-write-wins by default; opt in to
  compare-and-swap by value or by version when a change must not be lost.
- **Organized memory.** Namespaces keep projects or users apart in one
  database, facts can expire on their own (TTL), and JSON facts can be
  queried by field.
- **Live updates.** Subscribe to a fact and get notified when any client
  changes it.
- **Recoverable.** Signed checkpoints, online full and incremental backups,
  restores that are verified before they are published, and log compaction
  that keeps the chain provable.
- **Replicated.** Read-only followers stream and verify the leader's
  hash-chained event log.
- **Optional semantic search.** Find facts by meaning with a local embedding
  model, no vector database or API key.
- **Ready to run as a service.** HTTP mode has per-client tokens stored as
  hashes, read and write scopes, and revocation that applies immediately,
  plus authenticated health and metrics endpoints, redacted debug logs, and
  a non-root Docker image.

The repository also includes a hand-written MCP client (no SDK) for
exercising the protocol over stdio and HTTP.

## Quick start

You need [uv](https://docs.astral.sh/uv/); the server runs on Python
3.11–3.13. Add this to
`claude_desktop_config.json` (or your MCP host's equivalent) and restart the
host:

```json
{
  "mcpServers": {
    "memory": {
      "command": "uvx",
      "args": [
        "--from", "git+https://github.com/yashyegare/mcp-memory-bridge",
        "mcp-memory-bridge", "/absolute/path/to/memory.db"
      ],
      "env": { "MCP_CLIENT_ID": "claude-desktop" }
    }
  }
}
```

Give each other client the same database path and its own `MCP_CLIENT_ID`.
Then ask your assistant to remember something, and ask another client about
it.

### What it looks like

![Two MCP clients sharing one memory: a namespaced fact, a change notification, a rejected stale write, a JSON query, and the audit history](docs/demo.gif)

The animation is rendered from a real session against the server
(`python tools/make_demo_gif.py` regenerates it). Claude Desktop subscribes to
a fact; Cursor updates it with `expected_version`; Claude Desktop is notified,
and its own update, based on the version it saw before, is rejected instead of
silently overwriting Cursor's change. The same exchange as text:

```text
>>> [claude-desktop] memory_set(key='project/db', value='postgres')
set 'project/db' (from claude-desktop, version 2)
>>> [cursor] memory_get(key='project/db')
project/db = postgres  (source: claude-desktop, updated: 2026-12-05T17:15:23.328Z, version: 2)
>>> [cursor] memory_set(key='project/db', value='sqlite', expected_version=2)
set 'project/db' (from cursor, version 4)
>>> [claude-desktop] memory_set(key='project/db', value='mysql', expected_version=2)
CAS failed for 'project/db': expected version 2, current version is 4
>>> [claude-desktop] memory_history(key='project/db')
2026-12-05T17:15:23.328Z claude-desktop    set: postgres
2026-12-05T17:15:23.332Z         cursor    set: sqlite
2026-12-05T17:15:23.333Z claude-desktop cas_fail: expected version 2, current version is 4
```

## Tools

| Tool | What it does |
|---|---|
| `memory_set` | Store a fact. Last-write-wins, or conditional with `expected_value`, `expected_version`, or `require_absent` (create-only). `ttl_seconds` makes it expire; `json_value` requires valid JSON. Replies with the new version. |
| `memory_get` | Read a fact with its source, timestamp, version, and expiry; `include_events` adds its write history. |
| `memory_list` | List facts by key prefix, paged (`limit`, then `after=<last key>`). |
| `memory_query` | Find JSON facts by field, e.g. `path='$.status', equals='"open"'` (type-exact; paged). |
| `memory_delete` | Delete a fact, optionally only if it still has `expected_version`. |
| `memory_history` | Who wrote, expired, deleted, or lost a CAS race on a key, and when; `include_reads` adds reads and search hits. |
| `memory_search` | Find facts by meaning (needs the `[semantic]` extra). |

Every tool takes an optional `namespace` (default: the server's
`MCP_NAMESPACE`, or none). Namespaced facts are invisible to other namespaces,
and a per-client HTTP token can be confined to one. Each fact is also the
resource `memory://fact/<percent-encoded key>` (namespaced keys as
`<namespace>::<key>`); `resources/subscribe` to it to receive
`notifications/resources/updated` when any client changes, deletes, or expires
it (stdio transport).

## How it works

**Two transport modes share one store.**

```
stdio mode — each client spawns its own server subprocess:

 ┌──────────────┐   ┌──────────────┐   ┌───────────────┐
 │ Claude       │   │ Cursor /     │   │ raw_client.py │
 │ Desktop      │   │ any MCP host │   │ (hand-rolled, │
 │ (MCP client) │   │ (MCP client) │   │  no SDK)      │
 └──────┬───────┘   └──────┬───────┘   └──────┬────────┘
        │  stdio           │  stdio           │  stdio
        ▼                  ▼                  ▼
 ┌─────────────────────────────────────────────────────┐
 │ mcp-memory-bridge — one subprocess per client,      │
 │ all pointing at the same store                      │
 └──────────────────────────┬──────────────────────────┘
                            ▼
              ┌──────────────────────────┐
              │ SQLite (WAL): facts +    │
              │ events audit trail +     │
              │ fact_embeddings          │
              └──────────────────────────┘

```

HTTP mode serves multiple client sessions from one running server.

```text
 MCP clients ──HTTP──► mcp-memory-bridge ──► shared SQLite database
                        bearer authentication
                        localhost by default
```

Stdio clients each launch a server process and share the same database path.
HTTP clients connect to a single running server. A TLS proxy can expose the HTTP
transport for remote use.

## Install options

The package is not on PyPI yet, so install it from GitHub.

```sh
# Run without installing anything permanently (uv):
uvx --from git+https://github.com/yashyegare/mcp-memory-bridge mcp-memory-bridge ~/mcp-memory.db

# Or install the commands with pipx (or pip):
pipx install git+https://github.com/yashyegare/mcp-memory-bridge
```

That gives you two commands: `mcp-memory-bridge` (the server) and
`mcp-memory-admin` (verify, back up, restore). This is the lean install:
memory, recovery, and HTTP tools, with no ML stack. For semantic search, add
the `semantic` extra (it pulls in PyTorch, roughly 2 GB):

```sh
pipx install "mcp-memory-bridge[semantic] @ git+https://github.com/yashyegare/mcp-memory-bridge"
```

Semantic search switches on automatically when the extra is installed. Set
`MCP_EMBEDDINGS=off` to force lean mode, or `MCP_EMBEDDINGS=1` to require it.

With `pipx install`, a host config uses `"command": "mcp-memory-bridge"` and
passes just the database path in `args`. `python -m mcp_memory_bridge <db>`
also works. Configs that still run `server/memory_server.py` from a checkout
keep working through a compatibility launcher.

### Try it from Python

The hand-written client in `client/raw_client.py` drives the server directly.
From a checkout, with the package installed:

```python
import sys
sys.path.insert(0, "client")
from raw_client import RawMCPClient

client = RawMCPClient([sys.executable, "-m", "mcp_memory_bridge", "local-demo.db"])
client.initialize()
print([tool["name"] for tool in client.list_tools()])
print(client.call_tool("memory_set", {"key": "demo/theme", "value": "dark"})["content"][0]["text"])
print(client.call_tool("memory_get", {"key": "demo/theme"})["content"][0]["text"])
client.close()
```

The get response should contain `demo/theme = dark`. To see two clients
share memory, create a second `RawMCPClient` with the same database path and
call `memory_get` from it.

### Develop and run the tests

```sh
git clone https://github.com/yashyegare/mcp-memory-bridge.git
cd mcp-memory-bridge
python -m venv venv
venv/bin/pip install -c requirements.txt -e ".[semantic,dev]"   # Windows: venv\Scripts\pip
venv/bin/python -m pytest
```

`requirements.txt` pins the exact versions CI tests against and is used as a
constraints file. The test suite also runs from a plain checkout without the
editable install. The first embedding operation downloads the model if it is
not already in the local cache. For the protocol-only echo/add smoke test, run
`python client/raw_client.py`.

### Docker

Build the lean image from the repository root

```sh
docker build -t mcp-memory-bridge .
```

An MCP host can launch it with this configuration

```json
{
  "command": "docker",
  "args": [
    "run", "--rm", "-i",
    "-v", "mcp-memory-data:/data",
    "mcp-memory-bridge"
  ]
}
```

The named volume persists the database and WAL files. The image runs as UID/GID
10001. Bind-mounted directories need write access for that identity. CI tests
both the MCP handshake and storage under the non-root user.

In the remaining examples, `python` refers to an environment with the package
installed, and the tool scripts run from the repository root.

## HTTP transport and authentication

HTTP mode serves multiple client sessions from one process. For a local
PowerShell demo, generate a shared token, copy it for the client, and start
the server

```powershell
$env:MCP_TRANSPORT = "http"
$env:MCP_EMBEDDINGS = "off"
$env:MCP_HTTP_HOST = "127.0.0.1"
$env:MCP_HTTP_PORT = "8000"
$env:MCP_AUTH_CLIENTS_FILE = ""
$env:MCP_AUTH_TOKEN = python -c "import secrets; print(secrets.token_urlsafe(32))"
$env:MCP_AUTH_TOKEN
mcp-memory-bridge local-http.db
```

Keep that terminal running. In a second terminal at the repository root, open
`python` and run

```python
import getpass
import sys
sys.path.insert(0, "client")
from raw_client import RawHTTPMCPClient

client = RawHTTPMCPClient(
    "http://127.0.0.1:8000/mcp",
    token=getpass.getpass("Paste the server token: ")
)
client.initialize()
print([tool["name"] for tool in client.list_tools()])
print(client.call_tool("memory_set", {
    "key": "demo/http",
    "value": "shared over HTTP"
})["content"][0]["text"])
print(client.call_tool("memory_get", {
    "key": "demo/http"
})["content"][0]["text"])
client.close()
```

Stop the HTTP server with Ctrl+C. The bearer token authenticates the caller.
`Mcp-Session-Id` identifies its MCP session. The raw HTTP client preserves that
session header, distinguishes HTTP failures from MCP errors, and uses the SDK
server's JSON response mode.

For server-assigned client identities, configure `MCP_AUTH_CLIENTS_FILE`
instead of `MCP_AUTH_TOKEN`. It accepts token hashes and read or read/write
scopes, and reloads on each request so revocation applies to existing sessions.
Shared-token HTTP and stdio use caller-supplied attribution. Configuration
examples and rotation steps are in [HTTP credentials](docs/AUTH.md).

HTTP serves authenticated `/healthz` and `/metrics` endpoints. The server
retains Host and Origin checks. Set `MCP_ALLOWED_HOSTS` to the hostname used
by a remote proxy, and terminate TLS at that proxy.

## Deployment notes

The latest code was verified locally and in CI. Earlier development included
a lean GCP VM deployment reached through a tunnel. Provider-specific steps from
that experiment are retained in [deployment notes](docs/DEPLOY.md). Check
current provider requirements and pricing when following those historical notes.

Before upgrading an existing database, stop older server processes and take a
pre-upgrade backup. Follow the [migration and recovery procedure](docs/RECOVERY.md).
The code under `deploy/` provides a systemd service and installation script.

## Configuration

Per client, via env — Claude Desktop's `mcpServers.env` works the same way.

| Variable | Meaning |
|---|---|
| db argument / `MCP_MEMORY_DB` | which SQLite file to share (default `memory.db`) |
| `MCP_CLIENT_ID` | attribution for this client's writes and log entries |
| `MCP_SQLITE_BUSY_TIMEOUT` | ms a write waits for the lock (default 5000; `0` = fail fast) |
| `MCP_SQLITE_SYNCHRONOUS` | `NORMAL` (default) or `FULL`, applied to every server connection |
| `MCP_EMBEDDINGS` | unset = semantic search if the `[semantic]` extra is installed; `off` = lean server; `1` = require it |
| `MCP_PRELOAD_MODEL` | `1` = start loading the embedding model in a background thread |
| `MCP_LOG_READS` | `off` = `memory_get` becomes truly read-only (see design notes) |
| `MCP_NAMESPACE` | default namespace for this server's tools (default: none) |
| `MCP_READ_ONLY` | `1` = serve a replication follower: writes refused, reads never logged |
| `MCP_WATCH_INTERVAL` | seconds between checks for subscribed facts (default 0.5) |
| `MCP_REPLICATION_TOKEN` | for `mcp-memory-admin follow`: a leader credential with the `replicate` scope |
| `MCP_MAX_KEY_LEN` / `MCP_MAX_VALUE_LEN` | input caps (defaults 256 / 16384 chars) |
| `MCP_MAX_QUERY_LEN` | `memory_search` query cap (default 1024 chars) |
| `MCP_MAX_PAGE_SIZE` | largest `limit` accepted by `memory_list` / `memory_history` (default 1000; default page 100) |
| `MCP_TRANSPORT` | `stdio` (default, one subprocess per client) or `http` |
| `MCP_HTTP_HOST` / `MCP_HTTP_PORT` | bind address for the HTTP transport (default localhost:8000) |
| `MCP_AUTH_TOKEN` | shared HTTP bearer token, with caller-supplied attribution |
| `MCP_AUTH_CLIENTS_FILE` | path to reloadable client token hashes, scopes (`read`, `write`, `replicate`), and optional namespace. Set exactly one HTTP credential option |
| `MCP_ALLOWED_HOSTS` | comma-separated public hostnames (e.g. a Tailscale Funnel host) allowed past the SDK's DNS-rebinding `Host` check |
| `MCP_ENABLE_DEMO_TOOLS` | `1` = add `lock_hold(seconds)` demo tool for contention demos |
| `MCP_DEBUG_LOG` | path for JSON timing and outcome records with fact contents redacted |

## Audit verification and recovery

```sh
mcp-memory-admin verify memory.db --replay
mcp-memory-admin head memory.db
mcp-memory-admin keygen /secure/checkpoint.key
mcp-memory-admin checkpoint memory.db /secure/heads/snapshot.json --key-file /secure/checkpoint.key
mcp-memory-admin backup memory.db full.zip --key-file /secure/checkpoint.key
mcp-memory-admin incremental memory.db delta.zip --since full.zip --key-file /secure/checkpoint.key
mcp-memory-admin restore full.zip recovered.db --incremental delta.zip --key-file /secure/checkpoint.key --expected-head <trusted-head>
mcp-memory-admin compact memory.db   # then take a new full backup
```

Versioned audit events commit with facts and vectors. Replay checks every fact's
value, source, timestamp, and embedding against the baseline and subsequent
events. HMAC authenticated checkpoints detect a rewritten or truncated snapshot
when the key and latest checkpoint are protected independently from the database
owner. The first access after upgrade seals the current legacy state as a
baseline. Stop older servers and take a pre-upgrade backup before migrating.

Full backups use SQLite's online backup API. Incrementals contain subsequent
events and changed vectors. Restore verifies checksums, hashes, replay, and
authenticated heads before publishing to a new path. The retention command
plans which complete generations to keep. Detailed upgrade steps, key custody,
recovery commands, and durability limits are in [Recovery](docs/RECOVERY.md).

`compact` replaces the whole event history with one baseline of the current
state, after a full replay check. The baseline chains from the old head and
records it, so a backup or checkpoint taken at that head still proves
continuity, and incrementals and followers apply the compaction like any
other event. History before it is gone, so take a backup first.

## Replication

A leader in HTTP mode can feed read-only followers:

```sh
export MCP_REPLICATION_TOKEN=...   # credential with scopes ["read", "replicate"]
mcp-memory-admin follow http://leader:8000/mcp follower.db   # keeps syncing
MCP_READ_ONLY=1 mcp-memory-bridge follower.db                # serve reads
```

The follower bootstraps from a verified snapshot, then pulls the events after
its own head and applies them only if each one continues its hash chain, so
it never copies the leader's tables and stops on any fork. Replication is
single-leader and asynchronous. [Replication](docs/REPLICATION.md) covers the
protocol, its guarantees and limits, and how it would extend to Raft leader
election.

## Tests and benchmarks

The suite includes 106 tests covering real subprocess and HTTP MCP
traffic, legacy migration, replay tampering, signed checkpoints, incremental
recovery, compaction, replication, change notifications, namespaces, TTLs,
credential reload, scopes, and forced process termination. The hung-server
regression test confirms that a silent server produces a bounded client
timeout. The semantic lifecycle and latency tests load the real embedding
model.

`tests/test_properties.py` is a model-based randomized test: seeded random
sequences of writes, conditional writes, deletes, TTLs, namespaces, JSON
queries, compactions, and backups, each checked against a reference model,
with replay verified throughout. CI runs 3 seeds; a sweep of 40 seeds (10,000
operations) ran clean, and its first run found a real bug (see
[docs/NOTES.md](docs/NOTES.md), section 5).

```sh
python -m pytest tests/ -q
MCP_PROPERTY_SEEDS=1-40 MCP_PROPERTY_STEPS=250 python -m pytest tests/test_properties.py
python tools/crash_consistency.py --rounds 10
python tools/bench_concurrency.py --clients 8 --writes 200 --synchronous FULL
python tools/bench_mixed_http.py --clients 4 --operations 100
python tools/bench_search.py --sizes 1000 5000 20000 50000
```

The concurrency benchmark reports throughput, p50, p99, and failures after
warmup. The mixed HTTP benchmark measures embedded writes alongside unlogged
reads in one process. Measurements and reproduction commands are published in
[Scaling the store](docs/SCALING.md).

## Operations

HTTP serves authenticated `GET /healthz` and `GET /metrics`. Readiness checks
database access. Metrics expose HTTP duration sums and counts, tool durations,
server lock wait, authentication failures, chain length, and the active SQLite
sync mode. Fact contents and credentials are omitted. Failed authentication
attempts are logged to stderr. `MCP_DEBUG_LOG` records JSON timing and outcome
metadata.

The Docker image runs as UID/GID 10001. Make bind-mounted data directories
writable by that identity, or mount a Docker-managed volume at `/data`.
The server code is split into storage, audit, recovery, replication,
checkpoints, embeddings, HTTP transport, and telemetry modules.

## Design decisions

- **SQLite, not a graph DB or JSON file.** The point is experiencing real
  concurrency semantics: transactions, busy handling, WAL. A JSON file has
  none of that; a graph DB adds infrastructure this project doesn't need.
- **Last-write-wins, audit trail as the safety net.** Writes are attributed
  and every mutation lands in `events`, so an overwrite is always detectable
  and attributable after the fact. Callers who want rejection opt in per
  call: compare-and-swap by value (`expected_value=...`) or create-only
  (`require_absent=True`), each a single atomic SQL statement, or by
  version (`expected_version=...`).
- **Versions come from the audit log.** A fact's version is the id of its
  latest `set` event. Event ids are never reused and are kept by backup,
  incremental restore, and replay, so versions need no extra column or
  migration, and a value that changes A→B→A still gets a new version,
  which value CAS cannot detect. The version check and the write run in one
  `BEGIN IMMEDIATE` transaction, holding SQLite's write lock, so another
  process cannot commit between them. `memory_get` reads value and version
  in one statement, so they always describe the same write.
- **What WAL does and does not buy here.** The concurrency that matters is
  *across* processes, and there WAL genuinely lets a reader proceed during
  another process's write transaction. Two honest caveats: (1) *within* one
  process, `_SERVER_LOCK` serializes database access while write embeddings compute
  under a separate model lock; (2) by default `memory_get` logs an
  event row, so **reads are writes** — they take the write lock and can
  queue behind another client. `MCP_LOG_READS=off` restores a genuinely
  read-only get at the cost of read attribution.
- **Identity follows the transport.** Stdio and shared-token HTTP accept
  caller-supplied labels. Per-client HTTP assigns identity at authentication
  with read or read/write access to the shared store, optionally confined to
  one namespace.
- **Features are events, so replay stays exact.** Namespaces are key
  prefixes (`<namespace>::<key>`), so they need no schema change. An expiry
  is an `expire` event written with its `set`, and purging an expired fact
  is an ordinary `delete` event. Compaction is a new baseline event. Replay,
  backups, and followers therefore reproduce all of it from the log alone.
- **Input caps.** Keys and values are length-capped (defaults 256 / 16384)
  because a shared TEXT store with no limits is one `memory_set` away from
  a bloated database.
- **Semantic search without a vector DB.** Embeddings live in a plain SQLite
  table; each server process keeps them in one cached matrix, rebuilt only
  when the store changes, and scores a query with one matrix-vector product
  (about 50x faster than scanning rows; exact results). Measurements and the
  path to sqlite-vec or HNSW are in [Scaling the store](docs/SCALING.md).
- **Known trade-offs.** stdio keeps one server per client (the HTTP
  transport removes that limit when needed); values are plain TEXT;
  `memory_list` uses a prefix `LIKE` query, and write transactions serialize
  across processes. Value CAS (`expected_value`) cannot see an A→B→A
  change; use `expected_version` when that matters.

## Debugging

The debugging stories — stale spawned servers, the cross-thread SQLite
crash, the stderr wedge (twice), the WAL switch that ignored `busy_timeout`,
the JSON argument the SDK turned into a dict, and the import-order env
footgun — live in
[docs/NOTES.md](docs/NOTES.md), each with symptom, diagnosis, fix, and what
it generalizes to.

Quick tips: a `_recv()` timeout usually means the server is waiting on a
message you sent wrong, or it crashed (the client's `ConnectionError`
includes the drained stderr tail). A stray `print()` in server code
corrupts stdio framing — stdout is the protocol channel; logs go to stderr.

## Verification

The current version passed 106 tests locally and in the Python 3.11–3.13 CI
matrix. A local recovery drill on November 10, 2026 exercised two clients,
a rejected CAS, signed full and incremental backups, restore, replay, and
rejection of tampered data, corrupt archives, and an incorrect checkpoint key.

Published benchmarks include 1, 4, 8, and 16 clients in NORMAL and FULL sync
modes. The mixed HTTP workload measured lower read latency alongside higher
write-tail latency after moving write embeddings outside the database lock.
See [measurements and reproduction commands](docs/SCALING.md).

How the project was built, with the recorded experiments behind its design
(including a live race between Claude Desktop and a scripted client), is in
[How it was built](docs/JOURNEY.md).

## Project layout

```
src/mcp_memory_bridge/
  server.py            # SQLite-backed shared memory server (mcp-memory-bridge)
  admin.py             # verify, checkpoint, back up, restore (mcp-memory-admin)
  audit.py             # versioned hash chain and replay
  checkpoints.py       # authenticated external checkpoints
  recovery.py          # online full backups, event incrementals, apply_events
  replication.py       # leader endpoints and the read-only follower
  storage.py           # schema and SQLite connection configuration
  embeddings.py        # lazy embedding model and its lock
  http_transport.py    # authentication, reload, operational endpoints
  telemetry.py         # process counters and redacted debug records
client/
  raw_client.py        # hand-rolled MCP clients: stdio + HTTP, handshake, tools/*
server/
  test_server.py       # trivial SDK server (echo, add) — Phase 1 target
  memory_server.py     # compatibility launcher for older configs
tools/
  memory_admin.py      # compatibility launcher for mcp-memory-admin
  crash_consistency.py # repeated forced termination and recovery checks
  bench_concurrency.py # stdio write throughput and latency
  bench_mixed_http.py  # embedded writes and unlogged HTTP reads
  stress_concurrent.py # multi-client write race harness
  live_hammer.py       # timed hammer for the live Claude Desktop race
  lock_demo.py         # deterministic lock-contention demo
  inspect_memory.py    # pretty-print the store / history / search log
  bench_search.py      # semantic search: old scan vs cached vector index
  make_demo_gif.py     # renders docs/demo.gif from a real session
tests/                 # integration tests: real subprocesses, real wire protocol
deploy/                # systemd unit + one-shot VM setup script
docs/NOTES.md          # the debugging stories: what broke and why
docs/JOURNEY.md        # how it was built: phases and recorded experiments
docs/REPLICATION.md    # follower protocol, guarantees, and the path to Raft
```

## License

MIT — see [LICENSE](LICENSE).
