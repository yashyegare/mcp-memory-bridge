"""Reloadable HTTP credentials, transport protection, and operational endpoints."""

import hashlib
import hmac
import json
import logging
import os
import re
import sqlite3
import sys
import threading
import time
from pathlib import Path

import anyio
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from mcp.server.auth.provider import AccessToken
from mcp.server.transport_security import TransportSecurityMiddleware, TransportSecuritySettings
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response

LOGGER = logging.getLogger("memory.auth")
NAMESPACE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")  # same rule as server.NAMESPACE_RE


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate credential configuration key")
        result[key] = value
    return result


class Credentials:
    """Check the configuration on every request so revocations apply immediately.

    The file is re-parsed only when its (mtime_ns, size, inode) changes; an
    unchanged file reuses the last validated result. A stat failure still
    fails closed, exactly like a read failure did before."""
    def __init__(self, path: str, shared_token: str):
        self.path = path
        self._cache_lock = threading.Lock()
        self._cache_stamp: tuple | None = None
        self._cache: list[tuple[str, str | None, list[str]]] = []
        self.shared_digest = hashlib.sha256(shared_token.encode("utf-8")).hexdigest()
        if bool(path) == bool(shared_token):
            raise ValueError("HTTP requires exactly one of MCP_AUTH_TOKEN or MCP_AUTH_CLIENTS_FILE")
        if shared_token and not re.fullmatch(r"[A-Za-z0-9._~+/=-]+", shared_token):
            raise ValueError("invalid shared bearer-token characters")
        self.load()  # Fail closed at startup too.

    def load(self) -> list[tuple[str, str | None, list[str]]]:
        if not self.path:
            return [(self.shared_digest, None, ["read", "write"])]
        info = os.stat(self.path)
        stamp = (info.st_mtime_ns, info.st_size, info.st_ino)
        # A file edited within the last couple of seconds may share an mtime
        # with its previous contents on filesystems with coarse timestamps,
        # so recent edits are always re-parsed ("racy git" rule).
        settled = time.time_ns() - info.st_mtime_ns > 2_000_000_000
        with self._cache_lock:
            if settled and stamp == self._cache_stamp:
                return self._cache
        credentials = self._parse()
        with self._cache_lock:
            self._cache_stamp, self._cache = stamp, credentials
        return credentials

    def _parse(self) -> list[tuple[str, str | None, list[str]]]:
        clients = json.loads(Path(self.path).read_text(encoding="utf-8"), object_pairs_hook=_unique_object)
        if not isinstance(clients, dict):
            raise ValueError("expected an object mapping client IDs to credentials")
        credentials = []
        seen = set()
        for client_id, entry in clients.items():
            if not re.fullmatch(r"[a-zA-Z0-9._-]{1,64}", client_id):
                raise ValueError("invalid client ID")
            if isinstance(entry, str):
                # Compatibility with the original per-client configuration.
                if not re.fullmatch(r"[A-Za-z0-9._~+/=-]{32,}", entry):
                    raise ValueError("legacy tokens need at least 32 bearer-token characters")
                digest, scopes = hashlib.sha256(entry.encode("ascii")).hexdigest(), ["read", "write"]
            elif isinstance(entry, dict) and set(entry) in ({"token_sha256", "scopes"},
                                                            {"token_sha256", "scopes", "namespace"}):
                digest, scopes = entry["token_sha256"], entry["scopes"]
            else:
                raise ValueError("expected token_sha256 and scopes (and optionally namespace)")
            if not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest):
                raise ValueError("token_sha256 must be a lowercase SHA-256 digest")
            # read is required; write and replicate are optional. replicate
            # streams the whole event log, every namespace included.
            if (not isinstance(scopes, list) or len(set(scopes)) != len(scopes) or "read" not in scopes
                    or not set(scopes) <= {"read", "write", "replicate"}):
                raise ValueError("scopes must grant read, optionally with write and replicate")
            if digest in seen:
                raise ValueError("each client must have a unique token hash")
            seen.add(digest)
            namespace = entry.get("namespace") if isinstance(entry, dict) else None
            if namespace is not None:
                # Confinement travels with the identity as a scope string, so
                # the tools can enforce it without another lookup.
                if not isinstance(namespace, str) or not NAMESPACE_RE.fullmatch(namespace):
                    raise ValueError("namespace must be 1-64 letters, digits, '.', '_' or '-'")
                if "replicate" in scopes:
                    raise ValueError("a namespace-bound credential cannot have the replicate scope")
                scopes = [*scopes, f"namespace:{namespace}"]
            credentials.append((digest, client_id, scopes))
        return credentials

    def authenticate(self, headers: list[bytes]):
        credentials = self.load()
        if len(headers) != 1 or not headers[0].startswith(b"Bearer "):
            return None
        digest = hashlib.sha256(headers[0][7:]).hexdigest()
        matches = [(client_id, scopes) for expected, client_id, scopes in credentials
                   if hmac.compare_digest(digest, expected)]
        return matches[0] if matches else None


def authenticated_app(app, credentials: Credentials, security, metrics):
    protection = TransportSecurityMiddleware(security)

    async def middleware(scope, receive, send):
        if scope["type"] != "http":
            await app(scope, receive, send)
            return
        start = time.perf_counter()
        try:
            headers = [v for k, v in scope.get("headers", []) if k.lower() == b"authorization"]
            try:
                if credentials.path:
                    principal = await anyio.to_thread.run_sync(credentials.authenticate, headers)
                else:
                    principal = credentials.authenticate(headers)
            except (OSError, ValueError):
                metrics.add("auth_config_failures_total")
                LOGGER.warning("HTTP authentication configuration unavailable")
                await JSONResponse({"error": "authentication configuration unavailable"}, status_code=503)(
                    scope, receive, send)
                return
            if principal is None:
                metrics.add("auth_failures_total")
                LOGGER.warning("HTTP authentication rejected")
                await JSONResponse({
                    "jsonrpc": "2.0", "id": None,
                    "error": {"code": -32001, "message": "Unauthorized: missing or invalid bearer token"},
                }, status_code=401, headers={"WWW-Authenticate": "Bearer"})(scope, receive, send)
                return
            client_id, scopes = principal
            if client_id is not None:
                user = AuthenticatedUser(AccessToken(token="", client_id=client_id, scopes=scopes))
                scope = {**scope, "user": user}
            # Custom operational routes receive the same Host/Origin protection.
            rejected = await protection.validate_request(Request(scope))
            if rejected:
                await rejected(scope, receive, send)
                return
            await app(scope, receive, send)
        finally:
            metrics.observe("http_request", time.perf_counter() - start)
    return middleware


def _may_replicate(request: Request) -> bool:
    """Shared-token servers trust every caller fully; per-client credentials
    need the replicate scope."""
    user = request.scope.get("user")
    if user is None:
        return not os.environ.get("MCP_AUTH_CLIENTS_FILE", "")
    return isinstance(user, AuthenticatedUser) and "replicate" in user.scopes


def run(mcp, state, metrics, database: str | None = None) -> None:
    try:
        credentials = Credentials(os.environ.get("MCP_AUTH_CLIENTS_FILE", ""), os.environ.get("MCP_AUTH_TOKEN", ""))
    except (OSError, ValueError):
        print("refusing to start: configure exactly one valid MCP_AUTH_TOKEN or MCP_AUTH_CLIENTS_FILE",
              file=sys.stderr)
        sys.exit(2)
    import uvicorn

    @mcp.custom_route("/healthz", methods=["GET"])
    async def health(request):
        try:
            await anyio.to_thread.run_sync(state)
            return JSONResponse({"status": "ok"})
        except (sqlite3.Error, ValueError):
            return JSONResponse({"status": "unavailable"}, status_code=503)

    @mcp.custom_route("/metrics", methods=["GET"])
    async def exposition(request):
        try:
            values = await anyio.to_thread.run_sync(state)
        except (sqlite3.Error, ValueError):
            return PlainTextResponse("database unavailable\n", status_code=503)
        return PlainTextResponse(metrics.render(values), media_type="text/plain; version=0.0.4")

    if database is not None:
        from . import replication

        @mcp.custom_route("/replication/snapshot", methods=["GET"])
        async def replication_snapshot(request):
            if not _may_replicate(request):
                return JSONResponse({"error": "credential lacks the replicate scope"}, status_code=403)
            body = await anyio.to_thread.run_sync(replication.snapshot_bytes, database)
            return Response(body, media_type="application/zip")

        @mcp.custom_route("/replication/events", methods=["GET"])
        async def replication_events(request):
            if not _may_replicate(request):
                return JSONResponse({"error": "credential lacks the replicate scope"}, status_code=403)
            try:
                after_id = int(request.query_params["after_id"])
                head = request.query_params["head"]
                limit = int(request.query_params.get("limit", "500"))
            except (KeyError, ValueError):
                return JSONResponse({"error": "after_id and head are required"}, status_code=400)
            status, body = await anyio.to_thread.run_sync(
                replication.events_after, database, after_id, head, limit)
            return JSONResponse(body, status_code=status)

    public_hosts = [h.strip() for h in os.environ.get("MCP_ALLOWED_HOSTS", "").split(",") if h.strip()]
    security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=["127.0.0.1:*", "localhost:*", "[::1]:*", *public_hosts],
        allowed_origins=["http://127.0.0.1:*", "http://localhost:*", "http://[::1]:*",
                         *[f"https://{h}" for h in public_hosts]],
    )
    app = mcp.streamable_http_app(json_response=True, transport_security=security)
    uvicorn.run(authenticated_app(app, credentials, security, metrics),
                host=os.environ.get("MCP_HTTP_HOST", "127.0.0.1"),
                port=int(os.environ.get("MCP_HTTP_PORT", "8000")), log_level="warning")
