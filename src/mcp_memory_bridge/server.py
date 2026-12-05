"""
Shared-memory MCP server (Phase 2): SQLite-backed key/value facts with a
full audit trail, exposed over stdio via the official SDK (mcp 2.x).

## Conflict policy: LAST-WRITE-WINS, deliberately

Concurrent writes to the same key do not conflict-check; the last commit
wins and every intermediate write is preserved in `events`, so an
overwrite is always detectable and attributable after the fact (see
`memory_get`'s `include_events` flag). Rationale:

- With SQLite's busy_timeout (below), writers queue instead of erroring,
  so an explicit conflict check would have to be built *on top of* a lock
  that has already serialized the writes -- the lock, not the check,
  decides the winner. Rejecting at that point adds friction without
  adding information.
- What callers actually need to debug a shared store is attribution and
  history, not early rejection by default. The events table provides
  both, and callers who DO want to reject on conflict opt in per-call:
  `memory_set(..., expected_value=...)` performs compare-and-swap, and
  `memory_set(..., require_absent=True)` is create-only. Both are a
  single atomic SQL statement (conditional UPDATE / bare INSERT relying
  on the PK conflict), not a Python-level read-then-write -- a
  read-then-write would race exactly the way _SERVER_LOCK exists to
  prevent, just one layer up. A failed CAS attempt is still logged
  (action='cas_fail', see memory_history) so "who tried to overwrite
  this and lost" is as debuggable as an accepted write.

## Versions: CAS that also catches A -> B -> A

Value CAS cannot tell "still A" from "changed to B and back to A". Each
fact therefore has a version: the id of the latest 'set' event for its
key. Event ids come from the hash-chained log, are never reused, and are
kept by backup, restore, and replay, so versions need no extra column or
migration. memory_get reports it; memory_set(expected_version=...) and
memory_delete(expected_version=...) commit only if it is unchanged. The
check and the write run inside one BEGIN IMMEDIATE transaction, i.e.
while holding SQLite's write lock, so no other process can commit
between them. A fact with no surviving 'set' event (carried into the
baseline from a pre-audit database, or compacted) reports the baseline's
id. Every compaction appends a newer baseline, so versions never repeat
for a key; a constant such as 0 could, and a stale CAS would then pass.

Writes are attributed: every fact row carries source_client, and every
mutation appends to `events`. `busy_timeout` is set high (5s) so
near-simultaneous writers from different clients queue rather than
fail with "database is locked". WAL mode matters ACROSS server
processes (one per MCP client): readers there never block on another
process's write transaction. Within one process the server-wide lock
serializes database access. Write embeddings compute separately so reads
can proceed while a writer prepares its vector.

Run it (usually via your MCP host, not directly):
    mcp-memory-bridge [path/to/memory.db]
    python -m mcp_memory_bridge [path/to/memory.db]
"""

import argparse
import asyncio
import functools
import json
import os
import re
import sqlite3
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Annotated
from urllib.parse import quote, unquote

import anyio
import mcp_types
import numpy as np  # embeddings math (Phase 4A); trivial install, no heavy deps

# mcp 2.x note: FastMCP was renamed to MCPServer (mcp 1.x import fails).
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from mcp.server.mcpserver import Context, MCPServer, ResourceSecurity
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import WrapValidator

from . import __version__, audit, embeddings, http_transport, storage
from .telemetry import METRICS, debug_event

# Config via argv > env > defaults, so Claude Desktop / any launcher can
# configure this server without touching code. main() applies the argv
# override; importing this module never reads sys.argv.
DB_PATH = os.environ.get("MCP_MEMORY_DB", "memory.db")
BUSY_TIMEOUT_MS = int(os.environ.get("MCP_SQLITE_BUSY_TIMEOUT", "5000"))
SYNCHRONOUS = os.environ.get("MCP_SQLITE_SYNCHRONOUS", "NORMAL").upper()
DEFAULT_CLIENT_ID = os.environ.get("MCP_CLIENT_ID", "anonymous")
# Phase 4A: MCP_EMBEDDINGS=off forces a lean server; unset auto-detects the
# [semantic] extra (see embeddings._enabled_from_env).
EMBEDDINGS_ENABLED = embeddings.EMBEDDINGS_ENABLED
# Input limits: keys/values are TEXT in a shared store and nothing else
# bounds them, so without caps a single caller could bloat the db with a
# multi-MB value. Sized for facts, not documents (env-overridable).
MAX_KEY_LEN = int(os.environ.get("MCP_MAX_KEY_LEN", "256"))
MAX_VALUE_LEN = int(os.environ.get("MCP_MAX_VALUE_LEN", "16384"))
# Search queries are embedded and copied into the audit log, so they get the
# same kind of cap as keys and values.
MAX_QUERY_LEN = int(os.environ.get("MCP_MAX_QUERY_LEN", "1024"))
# memory_list / memory_history page size: default and hard ceiling. Without a
# bound, one call on a large store serializes the whole table into a reply.
DEFAULT_PAGE_SIZE = 100
MAX_PAGE_SIZE = int(os.environ.get("MCP_MAX_PAGE_SIZE", "1000"))
# Read logging: by default every memory_get appends an events row -- which
# makes each read a WRITE (write lock + WAL frames). Set MCP_LOG_READS=off
# for a truly read-only memory_get (it then completes even while another
# process holds the write lock, even at busy_timeout=0), at the cost of
# losing read attribution in the audit trail.
LOG_READS = os.environ.get("MCP_LOG_READS", "1") != "off"
# Read-only replica: serve a follower database (see replication.py). Any
# local write, including read logging, would fork its log from the
# leader's, so writes are refused and reads are never logged.
READ_ONLY = os.environ.get("MCP_READ_ONLY", "") == "1"
if READ_ONLY:
    LOG_READS = False


def _refuse_on_replica() -> None:
    if READ_ONLY:
        raise ToolError("this server is a read-only replica (MCP_READ_ONLY=1); write to the leader")
# Phase 4C: HTTP transport. stdio stays the default (one server subprocess
# per client); MCP_TRANSPORT=http serves streamable-HTTP instead, so remote
# clients can share ONE server (and one store) over the network. The
# trust model behind the token requirement lives in README.md, Phase 4C.
TRANSPORT = os.environ.get("MCP_TRANSPORT", "stdio")
# Namespaces: one database, separate memories. A namespaced fact is stored
# under "<namespace>::<key>", so namespaces need no schema change and the
# audit log, replay, and backups treat them as ordinary keys. Keys may not
# contain "::". MCP_NAMESPACE sets this process's default; a per-client HTTP
# credential with a "namespace" is confined to it.
NAMESPACE_SEP = "::"
NAMESPACE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
DEFAULT_NAMESPACE = os.environ.get("MCP_NAMESPACE", "")
AUTH_CLIENTS_FILE = os.environ.get("MCP_AUTH_CLIENTS_FILE", "")
mcp = MCPServer("memory-server")

# One connection per server process. The SDK serves all sessions of this
# subprocess on one event loop, so a single connection with a busy timeout
# serializes writes correctly; WAL mode (below) keeps readers unblocked.
#
# THREADING BUG (found live, via MCP_DEBUG_LOG): the SDK dispatches tool
# calls onto different worker threads under load. python's sqlite3 forbids
# sharing a connection across threads by default, so any call landing on a
# thread other than the connection's creator crashed with ProgrammingError
# ("SQLite objects created in a thread can only be used in that same
# thread") -- and worse, it only failed SOMETIMES, because early low-traffic
# calls happened to land on the creating thread. Fix: check_same_thread=
# False + one lock serializing every tool call (python sqlite3 connections
# still need user-level serialization; this also matches SQLite's
# single-writer model, so it costs nothing in practice).
_conn: sqlite3.Connection | None = None
_SERVER_LOCK = threading.RLock()


# Optional free-text tool parameters. The SDK pre-parses any string argument
# whose annotation is not exactly `str`: '{"a": 1}' becomes a dict and
# "null" becomes None. With `str | None`, expected_value="null" silently
# turned a compare-and-swap into an unconditional write, namespace="null"
# wrote to the default namespace, and CAS on a JSON object value failed
# validation (found by tests/test_properties.py). Pydantic keeps Annotated
# metadata apart from the type, so this alias is still exactly `str` to the
# SDK, while the validator lets an explicit JSON null through as "not set",
# as hosts commonly send for unset optional arguments.
OptionalText = Annotated[str, WrapValidator(lambda value, handler: None if value is None else handler(value))]


def _timestamp(moment: datetime) -> str:
    """UTC timestamp, sortable as text, millisecond precision."""
    return moment.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _now() -> str:
    return _timestamp(datetime.now(timezone.utc))


# Longest accepted TTL; anything longer is "keep", not "expire".
MAX_TTL_SECONDS = 10 * 365 * 24 * 3600
TTL_CLIENT = "system:ttl"  # attribution for purges of expired facts


def _check_ttl(ttl_seconds: int | None) -> None:
    if ttl_seconds is not None and not 1 <= ttl_seconds <= MAX_TTL_SECONDS:
        raise ToolError(f"ttl_seconds must be 1..{MAX_TTL_SECONDS} (got {ttl_seconds})")


def _purge_expired(db: sqlite3.Connection, now: str) -> None:
    """Delete facts whose TTL has passed, each as an audited 'delete' event.
    Call only inside a write transaction (after BEGIN IMMEDIATE). Reads hide
    expired facts before this runs, so purging only reclaims space."""
    for (key,) in db.execute("SELECT key FROM fact_expiry WHERE expires_at <= ? ORDER BY key", (now,)).fetchall():
        db.execute("DELETE FROM facts WHERE key = ?", (key,))
        db.execute("DELETE FROM fact_embeddings WHERE key = ?", (key,))
        db.execute("DELETE FROM fact_expiry WHERE key = ?", (key,))
        _log(TTL_CLIENT, "delete", key, "expired", now)


# A fact is visible unless its expiry time has passed (the ? is "now").
_LIVE = "NOT EXISTS (SELECT 1 FROM fact_expiry x WHERE x.key = f.key AND x.expires_at <= ?)"


def _validate(key: str, value: str | None = None) -> None:
    """Enforce input size caps. ToolError so the message survives to the
    client (mcp 2.x flattens arbitrary exceptions -- see _tool_guard)."""
    if not key or len(key) > MAX_KEY_LEN:
        raise ToolError(f"key must be 1..{MAX_KEY_LEN} characters (got {len(key)})")
    if NAMESPACE_SEP in key:
        raise ToolError(f"keys may not contain {NAMESPACE_SEP!r}; pass namespace=... instead")
    if value is not None and len(value) > MAX_VALUE_LEN:
        raise ToolError(
            f"value exceeds {MAX_VALUE_LEN} characters (got {len(value)}); "
            "this store is for facts, not documents"
        )


def _page_size(limit: int | None) -> int:
    if limit is None:
        return DEFAULT_PAGE_SIZE
    if not 1 <= limit <= MAX_PAGE_SIZE:
        raise ToolError(f"limit must be 1..{MAX_PAGE_SIZE} (got {limit})")
    return limit


def _db() -> sqlite3.Connection:
    global _conn
    if _conn is None:
        # busy_timeout: how long a write waits for the lock before raising
        # "database is locked". 0ms = fail fast (for experiments), default
        # 5s = queue concurrent writers (the production setting).
        conn = sqlite3.connect(
            DB_PATH,
            timeout=BUSY_TIMEOUT_MS / 1000.0,
            check_same_thread=False,  # SDK dispatches calls across threads; _SERVER_LOCK serializes
        )
        try:
            storage.initialize(conn, SYNCHRONOUS)
        except BaseException:
            conn.close()
            raise
        _conn = conn
    return _conn


def _client_id(ctx: Context, claimed: str | None = None, write: bool = False) -> str:
    if TRANSPORT == "http" and AUTH_CLIENTS_FILE:
        request = ctx.request_context.request
        user = request.scope.get("user") if request is not None else None
        if not isinstance(user, AuthenticatedUser):
            raise ToolError("authenticated client identity unavailable")
        required = "write" if write else "read"
        if required not in user.scopes:
            raise ToolError(f"credential requires {required} scope")
        return user.access_token.client_id
    return claimed or DEFAULT_CLIENT_ID


def _bound_namespace(ctx: Context) -> str | None:
    """The namespace a per-client HTTP credential is confined to, if any."""
    if TRANSPORT == "http" and AUTH_CLIENTS_FILE:
        request = ctx.request_context.request
        user = request.scope.get("user") if request is not None else None
        if isinstance(user, AuthenticatedUser):
            for scope in user.scopes:
                if scope.startswith("namespace:"):
                    return scope.removeprefix("namespace:")
    return None


def _namespace(ctx: Context, requested: str | None) -> str:
    bound = _bound_namespace(ctx)
    if bound is not None:
        if requested not in (None, bound):
            raise ToolError(f"this credential is limited to namespace {bound!r}")
        return bound
    namespace = DEFAULT_NAMESPACE if requested is None else requested
    if namespace and not NAMESPACE_RE.fullmatch(namespace):
        raise ToolError("namespace must be 1-64 letters, digits, '.', '_' or '-', starting with a letter or digit")
    return namespace


def _physical(namespace: str, key: str) -> str:
    return f"{namespace}{NAMESPACE_SEP}{key}" if namespace else key


def _logical(namespace: str, physical: str) -> str:
    return physical[len(namespace) + len(NAMESPACE_SEP):] if namespace else physical


def _in_namespace(namespace: str, column: str = "key") -> tuple[str, tuple]:
    """SQL condition selecting exactly one namespace's facts."""
    if namespace:
        return f"{column} LIKE ? ESCAPE '\\'", (_like_prefix(namespace + NAMESPACE_SEP),)
    return f"instr({column}, '{NAMESPACE_SEP}') = 0", ()


def _log(client_id: str, action: str, key: str | None, value: str | None,
         timestamp: str | None = None, embedding: bytes | None = None) -> None:
    audit.append(_db(), timestamp or _now(), client_id, action, key, value, embedding)


def _tool_guard(fn):
    """Record full tool latency and preserve actionable SQLite errors."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        start = time.perf_counter()
        error = None
        try:
            ctx = kwargs.get("ctx")
            if ctx is not None:
                _client_id(ctx)
            return fn(*args, **kwargs)
        except sqlite3.OperationalError as exc:
            error = exc
            if "locked" in str(exc) or "busy" in str(exc):
                raise ToolError(
                    f"database is locked (busy_timeout={BUSY_TIMEOUT_MS}ms): {exc}. "
                    "Another client holds the write lock; retry with backoff."
                ) from None
            raise
        except BaseException as exc:
            error = exc
            raise
        finally:
            METRICS.observe("tool", time.perf_counter() - start)
            if error:
                METRICS.add("tool_failures_total")
            debug_event(fn.__name__, start, error)
    return wrapper


def _db_guard(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        start = time.perf_counter()
        with _SERVER_LOCK:
            METRICS.observe("lock_wait", time.perf_counter() - start)
            return fn(*args, **kwargs)
    return wrapper


# Value and version read by ONE statement, so they come from the same
# snapshot: two separate reads could pair a value with a newer write's
# version, and a CAS on that version would overwrite a change the caller
# never saw.
_FACT_WITH_VERSION = (
    "SELECT f.value, f.source_client, f.updated_at, "
    "COALESCE((SELECT MAX(e.id) FROM events e WHERE e.key = f.key AND e.action = 'set'), "
    "         (SELECT MAX(b.id) FROM events b WHERE b.key IS NULL AND b.action = 'baseline'), 0) AS version, "
    "(SELECT x.expires_at FROM fact_expiry x WHERE x.key = f.key) AS expires_at "
    f"FROM facts f WHERE f.key = ? AND {_LIVE}"
)


def _check_json(text: str, what: str) -> None:
    try:
        json.loads(text)
    except ValueError as exc:
        raise ToolError(f"{what} is not valid JSON: {exc}") from None


def _like_prefix(prefix: str) -> str:
    # Escape LIKE wildcards in the prefix, and tell SQLite which escape
    # character we used: without ESCAPE '\', "\%" is just backslash-percent
    # (a literal backslash followed by a wildcard), so a prefix containing
    # % or _ would silently match more than the caller asked for.
    return prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def _page(rows: list, page: int, line, cursor=lambda r: r["key"]) -> str:
    more = len(rows) > page
    rows = rows[:page]
    out = "\n".join(line(r) for r in rows)
    if more:
        out += f"\n(more results: pass after={cursor(rows[-1])!r})"
    return out


def _check_version(expected_version: int | None) -> None:
    if expected_version is not None and expected_version < 0:
        raise ToolError(f"expected_version must be >= 0 (got {expected_version})")


def _current_version(db: sqlite3.Connection, key: str) -> int | None:
    row = db.execute(_FACT_WITH_VERSION, (key, _now())).fetchone()
    return None if row is None else row["version"]


def _version_mismatch(expected: int, current: int | None) -> str:
    actual = "key does not exist" if current is None else f"current version is {current}"
    return f"expected version {expected}, {actual}"


@_db_guard
def _guarded_set(
    key: str,
    value: str,
    cid: str,
    embedding: bytes | None,
    expected_value: str | None = None,
    require_absent: bool = False,
    expected_version: int | None = None,
    shown: str | None = None,
    ttl_seconds: int | None = None,
) -> int:
    shown = key if shown is None else shown
    _check_conditions(expected_value, require_absent, expected_version)
    _check_ttl(ttl_seconds)
    db = _db()

    moment = datetime.now(timezone.utc)
    timestamp = _timestamp(moment)
    cas_failure: str | None = None
    version: int | None = None
    with db:  # transaction: fact update + event insert (+ embedding) commit together
        # Take the write lock BEFORE reading anything: with the lock held no
        # other process can commit, so every check below and the write are
        # one atomic step across processes, not just within this one. (A
        # deferred transaction that read first could also fail to upgrade
        # to a write lock without honoring busy_timeout.)
        db.execute("BEGIN IMMEDIATE")
        # Expired facts go first, so they behave as absent: create-only can
        # recreate them and CAS against them fails.
        _purge_expired(db, timestamp)
        if expected_version is not None:
            current = _current_version(db, key)
            if current != expected_version:
                cas_failure = _version_mismatch(expected_version, current)
            else:
                db.execute(
                    "UPDATE facts SET value=?, source_client=?, updated_at=? WHERE key=?",
                    (value, cid, timestamp, key),
                )
        elif require_absent:
            # Atomic create-only: the PK conflict IS the failure signal.
            # A "check it doesn't exist, then INSERT" would race under
            # concurrent writers -- this can't, since it's one statement.
            try:
                db.execute(
                    "INSERT INTO facts (key, value, source_client, updated_at) VALUES (?, ?, ?, ?)",
                    (key, value, cid, timestamp),
                )
            except sqlite3.IntegrityError:
                current = db.execute("SELECT value FROM facts WHERE key = ?", (key,)).fetchone()
                cas_failure = f"key already exists (current value: {current['value'] if current else '<unknown>'})"
        elif expected_value is not None:
            # Compare-and-swap as ONE conditional UPDATE: the match check
            # and the write happen in the same statement, so there's no
            # window between "read current value" and "write new value"
            # for another writer to land in. A Python-level read-then-
            # write here would reintroduce the exact race _SERVER_LOCK
            # exists to prevent, one layer up, and only within this
            # process -- it wouldn't protect against another server
            # process (another MCP client) writing between the two steps.
            cur = db.execute(
                "UPDATE facts SET value=?, source_client=?, updated_at=? "
                "WHERE key=? AND value=?",
                (value, cid, timestamp, key, expected_value),
            )
            if cur.rowcount == 0:
                current = db.execute("SELECT value FROM facts WHERE key = ?", (key,)).fetchone()
                actual = current["value"] if current else None
                cas_failure = f"expected {expected_value!r}, actual is {actual!r}"
        else:
            db.execute(
                "INSERT INTO facts (key, value, source_client, updated_at) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, "
                "source_client=excluded.source_client, updated_at=excluded.updated_at",
                (key, value, cid, timestamp),
            )

        if cas_failure is None:
            if embedding is not None:
                db.execute(
                    "INSERT INTO fact_embeddings (key, embedding) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET embedding=excluded.embedding",
                    (key, embedding),
                )
            else:
                db.execute("DELETE FROM fact_embeddings WHERE key=?", (key,))
            version = audit.append(db, timestamp, cid, "set", key, value, embedding)
            if ttl_seconds is None:
                db.execute("DELETE FROM fact_expiry WHERE key = ?", (key,))
            else:
                expires_at = _timestamp(moment + timedelta(seconds=ttl_seconds))
                db.execute(
                    "INSERT INTO fact_expiry (key, expires_at) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET expires_at = excluded.expires_at",
                    (key, expires_at),
                )
                _log(cid, "expire", key, expires_at, timestamp)
        else:
            _log(cid, "cas_fail", key, cas_failure)

    _note_local_change()  # even a failed CAS may have purged expired facts
    if cas_failure is not None:
        raise ToolError(f"CAS failed for {shown!r}: {cas_failure}")
    return version


def _check_conditions(expected_value: str | None, require_absent: bool,
                      expected_version: int | None) -> None:
    given = [name for name, on in (("expected_value", expected_value is not None),
                                   ("require_absent", require_absent),
                                   ("expected_version", expected_version is not None)) if on]
    if len(given) > 1:
        raise ToolError(f"{' and '.join(given)} are mutually exclusive")
    _check_version(expected_version)


@mcp.tool()
@_tool_guard
def memory_set(
    key: str,
    value: str,
    ctx: Context,
    client_id: OptionalText = None,
    expected_value: OptionalText = None,
    require_absent: bool = False,
    expected_version: int | None = None,
    json_value: bool = False,
    namespace: OptionalText = None,
    ttl_seconds: int | None = None,
) -> str:
    """Store a fact. Default is last-write-wins (unconditional overwrite).

    For optimistic concurrency, pass expected_value: the write only
    commits if the key's CURRENT value equals expected_value exactly
    (compare-and-swap) -- otherwise it's rejected with the actual current
    value in the error, so the caller can re-read and retry instead of
    silently clobbering someone else's write.

    Pass require_absent=True instead to only succeed if the key does not
    exist yet (create-only).

    Pass expected_version (the version memory_get reported) for the
    strictest check: the write only commits if nobody has written the key
    since you read it, even if they wrote the same value back. Use this
    for read-modify-write. The reply gives the new version.

    expected_value, require_absent and expected_version are mutually
    exclusive.

    json_value=True rejects the write unless value is valid JSON, so the
    fact can be searched by field with memory_query. namespace selects a
    separate memory in the same database (default: the server's).
    ttl_seconds makes the fact expire: after that many seconds it is hidden
    and later purged (logged as a delete). A write without ttl_seconds keeps
    the fact indefinitely. Every attempt is logged -- successful writes as 'set', failed CAS/
    create-only attempts as 'cas_fail' -- so see memory_history to debug
    who tried to write what, and who lost."""
    # Prepare the vector before entering the serialized database phase.
    _refuse_on_replica()
    cid = _client_id(ctx, client_id, write=True)
    _validate(key, value)
    ns = _namespace(ctx, namespace)
    _check_conditions(expected_value, require_absent, expected_version)
    _check_ttl(ttl_seconds)
    if json_value:
        _check_json(value, "value")
    # Model work is serialized by its own lock and does not block DB reads.
    embedding = embeddings._embed([f"{key}: {value}"])[0].tobytes() if EMBEDDINGS_ENABLED else None
    version = _guarded_set(_physical(ns, key), value, cid, embedding, expected_value,
                           require_absent, expected_version, shown=key, ttl_seconds=ttl_seconds)
    return f"set {key!r} (from {cid}, version {version})"


@mcp.tool()
@_tool_guard
@_db_guard
def memory_get(
    key: str, ctx: Context, include_events: bool = False, client_id: OptionalText = None,
    namespace: OptionalText = None,
) -> str:
    """Fetch a fact by exact key, with its version (pass that to memory_set
    or memory_delete as expected_version for a safe read-modify-write).
    With include_events=True, appends the key's full write history from the
    events log. client_id attributes the logged read (ignored when the HTTP
    server assigns identities)."""
    cid = _client_id(ctx, client_id)
    _validate(key)
    stored = _physical(_namespace(ctx, namespace), key)
    row = _db().execute(_FACT_WITH_VERSION, (stored, _now())).fetchone()
    if LOG_READS:
        # Reads are logged -- which makes them WRITES: they take the write
        # lock and can block behind another process's transaction (or fail
        # at busy_timeout=0). MCP_LOG_READS=off gives a genuinely read-only
        # get, giving up read attribution. See README design notes.
        with _db():
            _log(cid, "get", stored, None)
    if row is None:
        # ToolError => isError=true with this message intact (mcp 2.x drops
        # the message of arbitrary exceptions; anticipated errors survive).
        raise ToolError(f"no fact for key {key!r}")
    expiry = f", expires: {row['expires_at']}" if row["expires_at"] else ""
    out = (f"{key} = {row['value']}  (source: {row['source_client']}, "
           f"updated: {row['updated_at']}, version: {row['version']}{expiry})")
    if include_events:
        rows = _db().execute(
            "SELECT timestamp, client_id, action, value FROM events "
            "WHERE key = ? AND action IN ('set', 'expire', 'delete', 'cas_fail') ORDER BY id",
            (stored,),
        ).fetchall()
        out += "\nevents:\n" + "\n".join(
            f"  {r['timestamp']} {r['client_id']} {r['action']}: {r['value']}" for r in rows
        )
    return out


@mcp.tool()
@_tool_guard
@_db_guard
def memory_list(
    ctx: Context, prefix: str = "", limit: int | None = None, after: str = "",
    namespace: OptionalText = None,
) -> str:
    """List facts whose key starts with `prefix` (all facts if empty), in key
    order, at most `limit` per call (default 100). When more remain, the
    reply ends with a line naming the `after` value for the next page."""
    page = _page_size(limit)
    ns = _namespace(ctx, namespace)
    scope, scope_args = _in_namespace(ns)
    rows = _db().execute(
        "SELECT key, value, source_client, updated_at FROM facts f "
        f"WHERE {scope} AND key LIKE ? ESCAPE '\\' AND key > ? AND {_LIVE} ORDER BY key LIMIT ?",
        (*scope_args, _like_prefix(_physical(ns, prefix)), _physical(ns, after) if after else "",
         _now(), page + 1),
    ).fetchall()
    if not rows:
        return f"(no facts matching prefix {prefix!r})"
    return _page(rows, page, lambda r: f"{_logical(ns, r['key'])} = {r['value']}  (source: {r['source_client']})",
                 lambda r: _logical(ns, r["key"]))


@mcp.tool()
@_tool_guard
@_db_guard
def memory_query(
    ctx: Context,
    path: str,
    equals: OptionalText = None,
    prefix: str = "",
    limit: int | None = None,
    after: str = "",
    namespace: OptionalText = None,
) -> str:
    """Find JSON facts by field. path is a SQLite JSON path such as
    '$.status' or '$.tags[0]'. With equals (a JSON literal: '"open"', '3',
    'true', 'null'), returns facts whose field has that exact value and JSON
    type; without it, returns facts where the field exists. Facts whose value
    is not valid JSON are skipped. Paged like memory_list."""
    page = _page_size(limit)
    ns = _namespace(ctx, namespace)
    scope, scope_args = _in_namespace(ns)
    if not path.startswith("$"):
        raise ToolError("path must be a JSON path starting with '$', e.g. '$.status'")
    if equals is not None:
        _check_json(equals, "equals")
    try:
        rows = _db().execute(
            # CASE guarantees the JSON functions only see valid JSON; SQLite
            # does not promise to evaluate AND terms in written order.
            "SELECT key, value, source_client FROM ("
            "  SELECT key, value, source_client,"
            "    CASE WHEN json_valid(value) THEN json_type(value, ?) END AS jtype,"
            "    CASE WHEN json_valid(value) THEN json_extract(value, ?) END AS jvalue"
            f"  FROM facts f WHERE {scope} AND key LIKE ? ESCAPE '\\' AND key > ? AND {_LIVE}"
            ") WHERE jtype IS NOT NULL "
            "AND (? IS NULL OR (jtype = json_type(?) AND jvalue IS json_extract(?, '$'))) "
            "ORDER BY key LIMIT ?",
            (path, path, *scope_args, _like_prefix(_physical(ns, prefix)),
             _physical(ns, after) if after else "", _now(), equals, equals, equals, page + 1),
        ).fetchall()
    except sqlite3.OperationalError as exc:
        if "JSON path" in str(exc) or "json" in str(exc).lower():
            raise ToolError(f"invalid JSON path {path!r}: {exc}") from None
        raise
    if not rows:
        return f"(no JSON facts match {path}" + (f" = {equals}" if equals is not None else "") + ")"
    return _page(rows, page, lambda r: f"{_logical(ns, r['key'])} = {r['value']}  (source: {r['source_client']})",
                 lambda r: _logical(ns, r["key"]))


@mcp.tool()
@_tool_guard
def memory_search(query: str, ctx: Context, top_k: int = 3, namespace: OptionalText = None) -> str:
    """Find facts by MEANING, not key: embeds the query and returns the
    top_k most similar facts by cosine similarity. Works with different
    words than were stored (e.g. query 'appearance preference' finds
    key 'user/theme')."""
    if not EMBEDDINGS_ENABLED:
        raise ToolError(
            "semantic search is disabled on this server (MCP_EMBEDDINGS=off); "
            "use memory_list with a key prefix instead"
        )
    if not query or len(query) > MAX_QUERY_LEN:
        raise ToolError(f"query must be 1..{MAX_QUERY_LEN} characters (got {len(query)})")
    cid = _client_id(ctx)
    ns = _namespace(ctx, namespace)
    # Embed before taking _SERVER_LOCK, as memory_set does: model work has
    # its own lock, so other tools' database access isn't stuck behind it.
    query_vec = embeddings._embed([query])[0]
    return _guarded_search(query, query_vec, cid, top_k, ns)


class _VectorIndex:
    """All searchable facts as one float32 matrix, rebuilt only when the
    store changes. Searching is then one matrix-vector product instead of
    reading every BLOB from SQLite and scoring rows in a Python loop.

    Staleness is detected with two counters: PRAGMA data_version changes
    whenever ANOTHER connection (another server process, the admin tool, a
    replication follower) commits, and _local_changes counts this process's
    own fact changes, which data_version does not report. Namespace and
    expiry are filtered per query with vectorized masks, so an expiry that
    passes without any write still takes effect immediately."""

    def __init__(self) -> None:
        self.stamp: tuple | None = None
        self.keys: list[str] = []
        self.values: list[str] = []
        self.sources: list[str] = []
        self.namespace_codes: dict[str, int] = {}
        self.namespace_of = np.zeros(0, dtype=np.int32)    # row -> namespace code
        self.expiring: list[tuple[int, str]] = []           # (row, expires_at), usually few
        self.matrix = np.zeros((0, 0), dtype="float32")

    def refresh(self, db: sqlite3.Connection) -> None:
        stamp = (db.execute("PRAGMA data_version").fetchone()[0], _local_changes)
        if stamp == self.stamp:
            return
        rows = db.execute(
            "SELECT f.key, f.value, f.source_client, x.expires_at, e.embedding "
            "FROM facts f JOIN fact_embeddings e ON e.key = f.key "
            "LEFT JOIN fact_expiry x ON x.key = f.key ORDER BY f.key"
        ).fetchall()
        self.keys = [r["key"] for r in rows]
        self.values = [r["value"] for r in rows]
        self.sources = [r["source_client"] for r in rows]
        self.namespace_codes = {}
        self.namespace_of = np.array(
            [self.namespace_codes.setdefault(_split_stored(k)[0], len(self.namespace_codes)) for k in self.keys],
            dtype=np.int32)
        self.expiring = [(i, r["expires_at"]) for i, r in enumerate(rows) if r["expires_at"]]
        self.matrix = (np.frombuffer(b"".join(r["embedding"] for r in rows), dtype="float32")
                       .reshape(len(rows), -1) if rows else np.zeros((0, 0), dtype="float32"))
        self.stamp = stamp

    def search(self, query_vec, namespace: str, now: str, top_k: int) -> list[tuple[float, int]]:
        if not self.keys:
            return []
        code = self.namespace_codes.get(namespace)
        if code is None:
            return []
        visible = self.namespace_of == code
        for row, expires_at in self.expiring:
            if expires_at <= now:
                visible[row] = False
        candidates = np.flatnonzero(visible)
        if candidates.size == 0:
            return []
        # Score every row in place (no copy of the matrix), then rank only the
        # visible ones. Vectors are normalized, so the dot product is cosine.
        scores = (self.matrix @ np.asarray(query_vec, dtype="float32"))[candidates]
        k = min(max(1, top_k), candidates.size)
        best = np.argpartition(-scores, k - 1)[:k] if k < candidates.size else np.arange(candidates.size)
        best = best[np.lexsort((candidates[best], -scores[best]))]  # by score, then key order
        return [(float(scores[i]), int(candidates[i])) for i in best]


_local_changes = 0  # bumped after this process commits a fact change
_vector_index = _VectorIndex()


def _note_local_change() -> None:
    global _local_changes
    _local_changes += 1


@_db_guard
def _guarded_search(query: str, query_vec, cid: str, top_k: int, ns: str = "") -> str:
    _vector_index.refresh(_db())
    top = _vector_index.search(query_vec, ns, _now(), top_k)
    if not top:
        return "(no searchable facts stored yet)"
    index = _vector_index
    best_score, best = top[0]
    if not READ_ONLY:
        with _db():
            _log(cid, "search", index.keys[best], f"query={query!r} score={best_score:.3f}")
    lines = [
        f"{_logical(ns, index.keys[i])} = {index.values[i]}  (cosine {score:.3f}, source: {index.sources[i]})"
        for score, i in top
    ]
    return "\n".join(lines)


@mcp.tool()
@_tool_guard
@_db_guard
def memory_history(
    key: str, ctx: Context, include_reads: bool = False, limit: int | None = None,
    namespace: OptionalText = None,
) -> str:
    """Full audit trail for one key: every set/delete/cas_fail event in
    order, with attribution -- who wrote what (and who tried and lost a
    CAS/create-only race), when. include_reads=True also shows every get
    and every semantic-search hit on this key (verbose). Returns the most
    recent `limit` events (default 100), oldest first."""
    _validate(key)
    page = _page_size(limit)
    stored = _physical(_namespace(ctx, namespace), key)
    actions = (
        "('set', 'expire', 'get', 'delete', 'search', 'cas_fail')"
        if include_reads
        else "('set', 'expire', 'delete', 'cas_fail')"
    )
    rows = _db().execute(
        f"SELECT timestamp, client_id, action, value FROM events "
        f"WHERE key = ? AND action IN {actions} ORDER BY id DESC LIMIT ?",
        (stored, page + 1),
    ).fetchall()
    if not rows:
        return f"(no recorded history for key {key!r})"
    more = len(rows) > page
    rows = rows[:page][::-1]
    prefix = f"(showing the latest {page} events; raise limit for more)\n" if more else ""
    return prefix + "\n".join(f"{r['timestamp']} {r['client_id']:>14} {r['action']:>6}: {r['value']}" for r in rows)


@mcp.tool()
@_tool_guard
@_db_guard
def memory_delete(
    key: str, ctx: Context, client_id: OptionalText = None, expected_version: int | None = None,
    namespace: OptionalText = None,
) -> str:
    """Delete a fact by key. No-op if the key doesn't exist (still logged).
    With expected_version, deletes only if the fact still has that version
    (as memory_get reported); otherwise the attempt is logged as cas_fail
    and rejected."""
    _refuse_on_replica()
    cid = _client_id(ctx, client_id, write=True)
    _validate(key)
    _check_version(expected_version)
    shown, key = key, _physical(_namespace(ctx, namespace), key)
    db = _db()
    cas_failure: str | None = None
    with db:
        db.execute("BEGIN IMMEDIATE")  # write lock first: see _guarded_set
        _purge_expired(db, _now())
        if expected_version is not None:
            current = _current_version(db, key)
            if current != expected_version:
                cas_failure = _version_mismatch(expected_version, current)
        if cas_failure is None:
            cur = db.execute("DELETE FROM facts WHERE key = ?", (key,))
            db.execute("DELETE FROM fact_embeddings WHERE key = ?", (key,))  # keep vectors in sync
            db.execute("DELETE FROM fact_expiry WHERE key = ?", (key,))
            _log(cid, "delete", key, None)
        else:
            _log(cid, "cas_fail", key, f"delete: {cas_failure}")
    _note_local_change()
    if cas_failure is not None:
        raise ToolError(f"CAS failed for {shown!r}: {cas_failure}")
    if cur.rowcount == 0:
        return f"nothing to delete for {shown!r} (logged from {cid})"
    return f"deleted {shown!r} (from {cid})"


# ---------------------------------------------------------------------- #
# Facts as resources, with change notifications                          #
# ---------------------------------------------------------------------- #
# Each fact is the resource memory://fact/<stored key, percent-encoded>,
# where a namespaced key is stored as "<namespace>::<key>". A client that
# subscribes gets notifications/resources/updated when the fact changes,
# is deleted, or expires, whichever server process made the change: a
# watcher task polls the subscribed keys every MCP_WATCH_INTERVAL seconds.
# It compares value, source, update time, and expiry rather than the
# version, so a compaction (which renumbers versions) is not a change.
# Notifications need a server-to-client channel, which stdio has; the HTTP
# transport runs in JSON-response mode without one, so it refuses
# subscriptions instead of accepting ones it could never notify.

RESOURCE_PREFIX = "memory://fact/"
WATCH_INTERVAL = float(os.environ.get("MCP_WATCH_INTERVAL", "0.5"))
_subscribers: dict[str, dict[int, object]] = {}   # uri -> {id(connection): session}
_fingerprints: dict[str, tuple | None] = {}       # uri -> last seen state
_watch_task: asyncio.Task | None = None


def fact_uri(stored_key: str) -> str:
    return RESOURCE_PREFIX + quote(stored_key, safe="")


def _split_stored(stored: str) -> tuple[str, str]:
    namespace, sep, key = stored.partition(NAMESPACE_SEP)
    return (namespace, key) if sep else ("", stored)


def _check_resource_access(stored: str, request) -> tuple[str, str]:
    """Validate a stored key from a URI and apply namespace confinement."""
    namespace, key = _split_stored(stored)
    _validate(key)
    if namespace and not NAMESPACE_RE.fullmatch(namespace):
        raise ToolError("invalid namespace in resource URI")
    if TRANSPORT == "http" and AUTH_CLIENTS_FILE:
        user = request.scope.get("user") if request is not None else None
        if not isinstance(user, AuthenticatedUser):
            raise ToolError("authenticated client identity unavailable")
        bound = next((s.removeprefix("namespace:") for s in user.scopes if s.startswith("namespace:")), None)
        if bound is not None and namespace != bound:
            raise ToolError(f"this credential is limited to namespace {bound!r}")
    return namespace, key


def _fingerprint(stored: str) -> tuple | None:
    with _SERVER_LOCK:
        row = _db().execute(_FACT_WITH_VERSION, (stored, _now())).fetchone()
    return None if row is None else (row["value"], row["source_client"], row["updated_at"], row["expires_at"])


@mcp.resource(
    "memory://fact/{key}",
    name="fact",
    description="One fact as JSON. key is the stored key, percent-encoded "
                "('<namespace>::<key>' for a namespaced fact). Subscribe for change notifications.",
    mime_type="application/json",
    security=ResourceSecurity(exempt_params={"key"}),  # keys are not filesystem paths
)
def fact_resource(key: str, ctx: Context) -> str:
    namespace, logical = _check_resource_access(key, ctx.request_context.request)
    with _SERVER_LOCK:
        row = _db().execute(_FACT_WITH_VERSION, (key, _now())).fetchone()
    if row is None:
        raise ValueError(f"no fact for key {logical!r}" + (f" in namespace {namespace!r}" if namespace else ""))
    return json.dumps({
        "key": logical, "namespace": namespace, "value": row["value"], "source": row["source_client"],
        "updated_at": row["updated_at"], "version": row["version"], "expires_at": row["expires_at"],
    })


async def _watch() -> None:
    while _subscribers:
        await anyio.sleep(WATCH_INTERVAL)
        for uri in list(_subscribers):
            stored = unquote(uri.removeprefix(RESOURCE_PREFIX))
            try:
                current = await anyio.to_thread.run_sync(_fingerprint, stored)
            except sqlite3.Error:
                continue  # transient (e.g. locked); try again next tick
            if current == _fingerprints.get(uri):
                continue
            _fingerprints[uri] = current
            for session_id, session in list(_subscribers.get(uri, {}).items()):
                try:
                    await session.send_resource_updated(uri)
                except Exception:  # session closed: forget it
                    _subscribers.get(uri, {}).pop(session_id, None)
            if not _subscribers.get(uri):
                _subscribers.pop(uri, None)
                _fingerprints.pop(uri, None)


def _uri_key(uri: str) -> str:
    if not uri.startswith(RESOURCE_PREFIX):
        raise ToolError(f"only {RESOURCE_PREFIX}<key> resources can be subscribed to")
    return unquote(uri.removeprefix(RESOURCE_PREFIX))


def _connection_id(ctx) -> int:
    """The SDK builds a new ServerSession for every request, wrapping the
    long-lived client connection; subscriptions belong to the connection.
    (The kept session sends notifications on that connection's standalone
    channel, not on the finished request's.)"""
    return id(getattr(ctx.session, "_connection", ctx.session))


async def _on_subscribe(ctx, params: mcp_types.SubscribeRequestParams) -> mcp_types.EmptyResult:
    global _watch_task
    if TRANSPORT == "http":
        raise ToolError("resource subscriptions need the stdio transport; HTTP runs without a push channel")
    uri = str(params.uri)
    stored = _uri_key(uri)
    _check_resource_access(stored, ctx.request)
    if uri not in _subscribers:
        _fingerprints[uri] = await anyio.to_thread.run_sync(_fingerprint, stored)
    _subscribers.setdefault(uri, {})[_connection_id(ctx)] = ctx.session
    if _watch_task is None or _watch_task.done():
        _watch_task = asyncio.get_running_loop().create_task(_watch())
    return mcp_types.EmptyResult()


async def _on_unsubscribe(ctx, params: mcp_types.UnsubscribeRequestParams) -> mcp_types.EmptyResult:
    uri = str(params.uri)
    sessions = _subscribers.get(uri, {})
    sessions.pop(_connection_id(ctx), None)
    if not sessions:
        _subscribers.pop(uri, None)
        _fingerprints.pop(uri, None)
    return mcp_types.EmptyResult()


mcp._lowlevel_server.add_request_handler("resources/subscribe", mcp_types.SubscribeRequestParams, _on_subscribe)
mcp._lowlevel_server.add_request_handler("resources/unsubscribe", mcp_types.UnsubscribeRequestParams, _on_unsubscribe)


# Demo-only tool for the Phase 3 lock experiment: holds the SQLite write
# lock open for N seconds, so another client's write deterministically
# collides with it. Enable with MCP_ENABLE_DEMO_TOOLS=1; not registered
# otherwise so the production tool surface stays the memory tools only.
if os.environ.get("MCP_ENABLE_DEMO_TOOLS") == "1":

    @mcp.tool()
    @_tool_guard
    @_db_guard
    def lock_hold(ctx: Context, seconds: float = 2.0) -> str:
        """[demo] Hold the SQLite write lock for `seconds`, then commit."""
        _refuse_on_replica()
        cid = _client_id(ctx, write=True)
        with _db():
            _log(cid, "demo-lock-hold", None, None)
            time.sleep(seconds)
        return f"held the write lock for {seconds}s (client {cid!r})"


def _operational_state() -> dict:
    with _SERVER_LOCK:
        db = _db()
        count = db.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        return {"chain_length": count, "sqlite_synchronous": db.execute("PRAGMA synchronous").fetchone()[0]}


def main(argv: list[str] | None = None) -> None:
    global DB_PATH
    parser = argparse.ArgumentParser(
        prog="mcp-memory-bridge",
        description="Shared SQLite-backed memory server for MCP clients (stdio or HTTP).",
        epilog="Configuration is read from MCP_* environment variables; see the README.",
    )
    parser.add_argument("database", nargs="?", help="SQLite file to share (default: $MCP_MEMORY_DB or memory.db)")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    args = parser.parse_args(argv)
    if args.database:
        DB_PATH = args.database
    if DEFAULT_NAMESPACE and not NAMESPACE_RE.fullmatch(DEFAULT_NAMESPACE):
        print("refusing to start: MCP_NAMESPACE must be 1-64 letters, digits, '.', '_' or '-'",
              file=sys.stderr)
        sys.exit(2)
    if SYNCHRONOUS not in ("NORMAL", "FULL"):
        print("MCP_SQLITE_SYNCHRONOUS must be NORMAL or FULL", file=sys.stderr)
        sys.exit(2)
    # Avoid stray print()s: stdout is the protocol channel (stdio mode).
    print(
        f"memory server: db={os.path.abspath(DB_PATH)} busy_timeout={BUSY_TIMEOUT_MS}ms "
        f"client_id={DEFAULT_CLIENT_ID!r} transport={TRANSPORT}",
        file=sys.stderr,
    )
    embeddings._maybe_preload_model()
    if TRANSPORT == "http":
        http_transport.run(mcp, _operational_state, METRICS, database=DB_PATH)
    else:
        mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
