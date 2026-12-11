"""Public web routes for the locally operated OAuth issuer."""

import asyncio
import hashlib
import hmac
import json
import logging
import re
import secrets
import time
from contextlib import asynccontextmanager
from urllib.parse import urlsplit

import uvicorn
from mcp.server.transport_security import RequestBodyLimitMiddleware
from starlette.applications import Starlette
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.requests import Request
from starlette.responses import (
    JSONResponse,
    PlainTextResponse,
    Response,
    StreamingResponse,
)

from .domain import RUN_NOTICE_STATES, Fault, require
from .projects_ui import LocalProjectPanel
from .store import Store
from .workspace_check import shutdown_checks
from .workspace_paths import relative_path

log = logging.getLogger(__name__)
EVENT_TOKEN = re.compile(r"gcb_events_[A-Za-z0-9_-]{43}\Z")
STREAM_SECONDS = 20
MCP_REQUEST_SECONDS = 55


class RunEvents:
    """Read-only stream. The extension key has the existing web owner's read scope."""

    def __init__(self, store):
        self.store = store

    def rotate(self, revoke=False):
        require(self.store.settings.web_owner, "config", "需要本机 OAuth 模式")
        token = None if revoke else "gcb_events_" + secrets.token_urlsafe(32)
        with self.store.tx() as db:
            db.execute("DELETE FROM event_key WHERE id=1")
            if token:
                db.execute(
                    "INSERT INTO event_key VALUES(1,?)",
                    (hashlib.sha256(token.encode()).digest(),),
                )
        return token

    def batch(self, token_hash, task, after):
        actor = self.store.settings.web_owner
        with self.store.tx(False) as db:
            key = db.execute("SELECT hash FROM event_key WHERE id=1").fetchone()
            require(
                actor and key and hmac.compare_digest(token_hash, key["hash"]),
                "unauthorized",
                "状态订阅密钥无效",
            )
            self.store.task(db, actor, task)
            try:
                self.store.task(db, actor, task, "private_history")
            except Fault:
                private = False
            else:
                private = True
            tail = (
                "ORDER BY e.seq DESC LIMIT 1"
                if after is None
                else "ORDER BY e.seq LIMIT 24"
            )
            rows = db.execute(
                f"""SELECT e.seq,e.at,r.id,r.state,r.error,r.action,r.report
                FROM events e JOIN runs r ON r.id=e.run AND r.task=e.task
                WHERE e.task=? AND e.seq>? AND (? OR r.private=0)
                AND e.kind=r.state AND e.kind IN (?,?,?,?) {tail}""",
                (task, after or 0, private, *RUN_NOTICE_STATES),
            ).fetchall()
            if after is None and not rows:
                after = db.execute(
                    "SELECT COALESCE(MAX(seq),0) FROM events WHERE task=?", (task,)
                ).fetchone()[0]
        return after, [self.payload(task, row) for row in rows]

    def payload(self, task, row):
        report = json.loads(row["report"] or "{}")
        files = []
        for entry in report.get("produced_files", [])[:12]:
            if path := relative_path(self.store.settings.workspace, entry.get("path")):
                files.append(path[:240])
        return {
            "seq": row["seq"],
            "at": row["at"],
            "task_id": task,
            "run_id": row["id"],
            "state": row["state"],
            "error": row["error"],
            "action": (row["action"] or "")[:300],
            "summary": (report.get("summary") or "")[:900],
            "files": files,
        }

    async def stream(self, token_hash, task, cursor, events):
        deadline = time.monotonic() + STREAM_SECONDS
        yield ": connected\n\n"
        while True:
            for event in events:
                cursor = event["seq"]
                data = json.dumps(event, ensure_ascii=False, separators=(",", ":"))
                yield f"id: {cursor}\nevent: run_state\ndata: {data}\n\n"
            if time.monotonic() >= deadline:
                return
            await asyncio.sleep(1)
            try:
                cursor, events = await asyncio.to_thread(
                    self.batch, token_hash, task, cursor
                )
            except Fault:
                return
            if not events:
                yield ": keep-alive\n\n"

    async def serve(self, request):
        scheme, _, token = request.headers.get("authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not EVENT_TOKEN.fullmatch(token):
            return Response(status_code=401, headers={"WWW-Authenticate": "Bearer"})
        task = request.query_params.get("task_id", "")
        after = request.headers.get("last-event-id")
        if not 0 < len(task) <= 128 or (
            after is not None and not re.fullmatch(r"[0-9]{1,18}", after)
        ):
            return Response(status_code=400)
        token_hash = hashlib.sha256(token.encode()).digest()
        try:
            cursor, events = await asyncio.to_thread(
                self.batch, token_hash, task, int(after) if after is not None else None
            )
        except Fault as exc:
            if exc.code == "unauthorized":
                return Response(status_code=401, headers={"WWW-Authenticate": "Bearer"})
            return Response(status_code=404)
        return StreamingResponse(
            self.stream(token_hash, task, cursor, events),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-store, no-transform",
                "X-Accel-Buffering": "no",
            },
        )


def register_local_routes(mcp, issuer, store):
    mcp.custom_route("/pair/{browser}", methods=["GET", "POST"])(issuer.consent)
    mcp.custom_route("/events", methods=["GET"])(RunEvents(store).serve)

    @mcp.custom_route("/", methods=["GET"])
    async def ready(request):
        return PlainTextResponse("HTTPS is ready.")

    @mcp.custom_route("/.well-known/oauth-protected-resource", methods=["GET"])
    async def discovery(request):
        return JSONResponse(
            {
                "resource": issuer.resource,
                "authorization_servers": [issuer.issuer + "/"],
                "scopes_supported": ["bridge"],
                "bearer_methods_supported": ["header"],
            }
        )


class WebEntry:
    """Validate the optional token resource and log only non-sensitive route labels."""

    def __init__(self, app, resource):
        self.app = app
        self.resource = resource

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        path = scope["path"]
        label = (
            path
            if path
            in {
                "/register",
                "/authorize",
                "/token",
                "/revoke",
                "/events",
                "/mcp",
                "/.well-known/oauth-protected-resource",
                "/.well-known/oauth-protected-resource/mcp",
                "/.well-known/oauth-authorization-server",
                "/",
            }
            else ("pair" if path.startswith("/pair/") else "other")
        )

        async def send_logged(message):
            if message["type"] == "http.response.start":
                log.info("HTTP %s %s %s", scope["method"], label, message["status"])
            await send(message)

        if path == "/token" and scope["method"] == "POST":
            request = Request(scope, receive)
            body = await request.body()
            form = await request.form()
            if any(value != self.resource for value in form.getlist("resource")):
                return await JSONResponse({"error": "invalid_target"}, 400)(
                    scope, receive, send_logged
                )

            original_receive = receive

            async def replay():
                nonlocal body
                if body is None:
                    return await original_receive()
                message = {"type": "http.request", "body": body, "more_body": False}
                body = None
                return message

            receive = replay
        return await self.app(scope, receive, send_logged)


class StatelessMCP:
    """A JSON-only stateless server has no standalone notification stream."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["path"].rstrip("/") != "/mcp":
            return await self.app(scope, receive, send)
        if scope["method"] in ("GET", "HEAD"):
            return await Response(status_code=405, headers={"Allow": "POST"})(
                scope, receive, send
            )
        started = False

        async def forward(message):
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        deadline = asyncio.timeout(MCP_REQUEST_SECONDS)
        try:
            async with deadline:
                await self.app(scope, receive, forward)
        except TimeoutError:
            if started or not deadline.expired():
                raise
            await JSONResponse({"error": "mcp_request_timeout"}, 504)(
                scope, receive, send
            )


def make_app(mcp, settings, *, store=None):
    store = store if store is not None else Store(settings)
    if not settings.oauth:
        return LocalProjectPanel(Starlette(), store)
    resource = settings.oauth["resource"]
    host = urlsplit(resource).hostname
    app = mcp.streamable_http_app()
    transport_lifespan = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(app):
        # A stateless MCP session ends after each POST. Jobs span sessions.
        try:
            async with transport_lifespan(app) as state:
                yield state
        finally:
            await shutdown_checks()

    app.router.lifespan_context = lifespan
    if settings.oauth.get("mode") == "local":
        # File attachments can be up to 4 MiB before base64 encoding.
        app = RequestBodyLimitMiddleware(WebEntry(app, resource), 8 * 1024 * 1024)
    public = TrustedHostMiddleware(
        StatelessMCP(app), allowed_hosts=[host, "127.0.0.1"], www_redirect=False
    )
    return LocalProjectPanel(public, store)


def run_http(mcp, store):
    # The panel has to see the transport peer before any forwarding headers
    # can change its address or scheme.
    uvicorn.run(
        make_app(mcp, store.settings, store=store),
        host="127.0.0.1",
        port=store.settings.port,
        proxy_headers=False,
        access_log=False,
        # Leave time for lifespan cleanup within the supervisor's five-second grace.
        timeout_graceful_shutdown=2,
    )
