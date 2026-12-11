"""Local project management on the HTTP listener, isolated from the public MCP routes."""

import asyncio
import json
import secrets
import sqlite3
from importlib.resources import files
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.applications import Starlette
from starlette.datastructures import MutableHeaders
from starlette.exceptions import HTTPException
from starlette.responses import HTMLResponse, JSONResponse, Response
from starlette.routing import Route

from .codex import Codex, RpcError
from .codex_models import EFFORTS, list_codex_models
from .config import match_workspace
from .domain import OWNER, Fault
from .history import History
from .local_oauth import LocalIssuer
from .projects import Projects
from .rollout import codex_home, rollout_size
from .store import LAST_ACTIVITY
from .task_sessions import SessionUpdate
from .tasks import Tasks
from .worktree import MergeStrategy

LOOPBACK_PEERS = {"127.0.0.1", "::1"}
PROXY_HEADERS = {
    b"forwarded",
    b"proxy-connection",
    b"via",
    b"x-forwarded",
    b"x-real-ip",
    b"x-client-ip",
    b"x-original-forwarded-for",
    b"x-original-host",
    b"x-original-url",
    b"x-rewrite-url",
    b"cf-connecting-ip",
    b"true-client-ip",
}
PROXY_PREFIXES = (b"x-forwarded-", b"x-proxy-", b"tailscale-", b"x-tailscale-")
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
MAX_BODY = 256 * 1024


class TaskArchive(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    archived: bool
    archive_codex: bool = False


class Pin(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    pinned: bool


class CodexDefaults(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    default_codex_model: str
    default_codex_reasoning_effort: str


class BatchArchive(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    mode: Literal["completed", "stale"]
    stale_days: int = Field(default=3, ge=1)
    project_id: str | None = None


class WorktreeMerge(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    strategy: MergeStrategy = "no-ff"
    cleanup: bool = True
    commit_message: str | None = None
    auto_commit: bool = True


class WorktreeRemove(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    force: bool = False


def panel_path(path):
    return any(
        path == root or path.startswith(root + "/") for root in ("/ui", "/api/ui")
    )


def error_response(code, message, status):
    return JSONResponse({"error": code, "message": message}, status)


async def project_error(request, exc):
    code = {"unavailable": 404, "conflict": 409, "busy": 409}.get(exc.code, 422)
    return error_response(exc.code, exc.action, code)


async def invalid_input(request, exc):
    field = exc.errors(include_input=False)[0]
    path = ".".join(str(part) for part in field["loc"])
    return error_response("invalid", f"{path} {field['msg']}".strip(), 422)


async def http_error(request, exc):
    return error_response("request", exc.detail, exc.status_code)


async def storage_error(request, exc):
    return error_response("storage_unavailable", "面板数据暂不可用，请重试", 503)


async def payload(request):
    media = request.headers.get("content-type", "").split(";", 1)[0].strip()
    if media.lower() != "application/json":
        raise HTTPException(415, "需要 JSON 请求")
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_BODY:
            raise HTTPException(413, "请求内容超出大小限制")
        body.extend(chunk)
    try:
        data = json.loads(body)
    except (ValueError, RecursionError) as exc:
        raise HTTPException(400, "JSON 格式无效") from exc
    if not isinstance(data, dict):
        raise HTTPException(422, "需要 JSON 对象")
    return data


class LocalProjectPanel:
    def __init__(self, app, store):
        self.public = app
        self.store = store
        self.projects = Projects(store)
        self.tasks = Tasks(store)
        self.history = History(store)
        self.issuer = (
            LocalIssuer(store.settings)
            if store.settings.oauth.get("mode") == "local"
            else None
        )
        self.discovery_slots = asyncio.Semaphore(2)
        port = store.settings.port
        self.local_hosts = {
            b"127.0.0.1",
            b"[::1]",
            f"127.0.0.1:{port}".encode(),
            f"[::1]:{port}".encode(),
        }
        self.local = Starlette(
            routes=[
                Route("/ui", self.page),
                Route(
                    "/api/ui/settings/codex",
                    self.codex_settings,
                    methods=["GET", "PATCH"],
                ),
                Route("/api/ui/oauth/pending", self.oauth_pending),
                Route("/api/ui/oauth/approve", self.oauth_approve, methods=["POST"]),
                Route("/api/ui/projects", self.project_list, methods=["GET", "POST"]),
                Route(
                    "/api/ui/projects/{project}",
                    self.project,
                    methods=["GET", "PUT", "PATCH", "DELETE"],
                ),
                Route("/api/ui/projects/{project}/prompts", self.prompts),
                Route(
                    "/api/ui/projects/{project}/links",
                    self.links,
                    methods=["GET", "POST"],
                ),
                Route(
                    "/api/ui/projects/{project}/links/batch",
                    self.link_batch,
                    methods=["POST"],
                ),
                Route(
                    "/api/ui/projects/{project}/links/{link}",
                    self.link,
                    methods=["PUT", "PATCH", "DELETE"],
                ),
                Route("/api/ui/discovery/{kind}", self.discovery),
                Route(
                    "/api/ui/workspaces",
                    self.workspaces,
                    methods=["GET", "POST", "DELETE"],
                ),
                Route(
                    "/api/ui/workspaces/mode", self.workspace_mode, methods=["PATCH"]
                ),
                Route("/api/ui/tasks", self.task_list),
                Route(
                    "/api/ui/tasks/batch-archive", self.batch_archive, methods=["POST"]
                ),
                Route("/api/ui/tasks/{task_id}", self.delete_task, methods=["DELETE"]),
                Route("/api/ui/tasks/{task_id}/pin", self.pin, methods=["POST"]),
                Route("/api/ui/projects/{project_id}/pin", self.pin, methods=["POST"]),
                Route(
                    "/api/ui/tasks/{task_id}/archive",
                    self.archive_task,
                    methods=["POST"],
                ),
                Route(
                    "/api/ui/tasks/{task_id}/archive-thread",
                    self.archive_thread,
                    methods=["POST"],
                ),
                Route("/api/ui/tasks/{task_id}/prompts", self.task_prompts),
                Route(
                    "/api/ui/tasks/{task_id}/session",
                    self.task_session,
                    methods=["PATCH"],
                ),
                Route(
                    "/api/ui/tasks/{task_id}/desktop-queue",
                    self.desktop_queue,
                    methods=["POST"],
                ),
                Route(
                    "/api/ui/tasks/{task_id}/worktree/merge",
                    self.merge_worktree,
                    methods=["POST"],
                ),
                Route(
                    "/api/ui/tasks/{task_id}/worktree/remove",
                    self.remove_worktree,
                    methods=["POST"],
                ),
            ],
            exception_handlers={
                Fault: project_error,
                ValidationError: invalid_input,
                HTTPException: http_error,
                sqlite3.DatabaseError: storage_error,
            },
        )

    def direct(self, scope):
        peer = scope.get("client")
        if not peer or peer[0] not in LOOPBACK_PEERS or scope.get("scheme") != "http":
            return False
        headers = [
            (name.lower().replace(b"_", b"-"), value)
            for name, value in scope["headers"]
        ]
        if any(
            name in PROXY_HEADERS or name.startswith(PROXY_PREFIXES)
            for name, _ in headers
        ):
            return False
        hosts = [value for name, value in headers if name == b"host"]
        if len(hosts) != 1 or hosts[0] not in self.local_hosts:
            return False
        origins = [value for name, value in headers if name == b"origin"]
        fetch_sites = [value for name, value in headers if name == b"sec-fetch-site"]
        if scope["path"].startswith("/api/") and any(
            value not in (b"same-origin", b"none") for value in fetch_sites
        ):
            return False
        local_origin = [b"http://" + hosts[0]]
        if scope["method"] not in SAFE_METHODS:
            return origins == local_origin
        return not origins or origins == local_origin

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not panel_path(scope["path"]):
            return await self.public(scope, receive, send)

        async def send_local(message):
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers["Cache-Control"] = "no-store"
                headers["Referrer-Policy"] = "no-referrer"
                headers["X-Content-Type-Options"] = "nosniff"
                headers["X-Frame-Options"] = "DENY"
            await send(message)

        if not self.direct(scope):
            response = error_response(
                "local_only", "请从 Mac 回环地址直接打开面板", 403
            )
            return await response(scope, receive, send_local)
        return await self.local(scope, receive, send_local)

    def page(self, request):
        nonce = secrets.token_urlsafe(18)
        html = files("bridge").joinpath("projects_ui.html").read_text(encoding="utf-8")
        csp = (
            f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; "
            "connect-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'"
        )
        return HTMLResponse(
            html.replace("__CSP_NONCE__", nonce),
            headers={"Content-Security-Policy": csp},
        )

    async def codex_settings(self, request):
        if request.method == "PATCH":
            fields = CodexDefaults.model_validate(await payload(request))
            defaults = await asyncio.to_thread(
                self.store.set_codex_defaults,
                fields.default_codex_model,
                fields.default_codex_reasoning_effort,
            )
        else:
            defaults = await asyncio.to_thread(self.store.codex_defaults)
        models = await asyncio.to_thread(list_codex_models, codex_home())
        if defaults["model"] not in models:
            models.append(defaults["model"])
        return JSONResponse(
            {
                "default_codex_model": defaults["model"],
                "default_codex_reasoning_effort": defaults["reasoning_effort"],
                "available_models": models,
                "available_efforts": EFFORTS,
            }
        )

    def oauth_pending(self, request):
        return JSONResponse(
            {
                "oauth_mode": self.store.settings.oauth.get("mode"),
                "pending": self.issuer.list_pending() if self.issuer else [],
            }
        )

    async def oauth_approve(self, request):
        if self.issuer is None:
            raise HTTPException(400, "当前未启用本机 OAuth 配对。")
        reference = (await payload(request)).get("reference")
        if not isinstance(reference, str) or not reference.strip():
            raise HTTPException(400, "请输入配对编号。")
        reference = reference.strip().upper()
        try:
            await asyncio.to_thread(self.issuer.approve, reference)
        except ValueError as exc:
            raise Fault("unavailable", str(exc)) from exc
        return JSONResponse(
            {
                "ok": True,
                "reference": reference,
                "message": "已批准本次连接，请回到配对页继续。",
            }
        )

    async def project_list(self, request):
        if request.method in SAFE_METHODS:
            return JSONResponse(
                {"projects": await asyncio.to_thread(self.projects.list, OWNER)}
            )
        fields = await payload(request)
        if set(fields) == {"task_id"}:
            project, created = await asyncio.to_thread(
                self.projects.create_for_task, OWNER, fields["task_id"]
            )
            return JSONResponse(project, 201 if created else 200)
        return JSONResponse(
            await asyncio.to_thread(self.projects.create, OWNER, fields), 201
        )

    async def project(self, request):
        key = request.path_params["project"]
        if request.method in SAFE_METHODS:
            return JSONResponse(await asyncio.to_thread(self.project_detail, key))
        if request.method == "DELETE":
            await asyncio.to_thread(self.projects.delete, OWNER, key)
            return Response(status_code=204)
        fields = await payload(request)
        return JSONResponse(
            await asyncio.to_thread(self.projects.update, OWNER, key, fields)
        )

    def prompts(self, request):
        return JSONResponse(
            self.projects.prompts(OWNER, request.path_params["project"])
        )

    async def links(self, request):
        key = request.path_params["project"]
        if request.method in SAFE_METHODS:
            detail = await asyncio.to_thread(self.projects.detail, OWNER, key)
            return JSONResponse({"links": detail["links"]})
        fields = await payload(request)
        (created,) = await asyncio.to_thread(
            self.projects.add_links, OWNER, key, [fields]
        )
        return JSONResponse(created, 201)

    async def link_batch(self, request):
        data = await payload(request)
        project = request.path_params["project"]
        if set(data) == {"task_id"}:
            created = await asyncio.to_thread(
                self.projects.add_task, OWNER, project, data["task_id"]
            )
            return JSONResponse({"links": created}, 201)
        if set(data) != {"links"} or not isinstance(data["links"], list):
            raise HTTPException(422, "需要绑定清单")
        created = await asyncio.to_thread(
            self.projects.add_links,
            OWNER,
            project,
            data["links"],
            skip_existing=True,
        )
        return JSONResponse({"links": created}, 201)

    async def link(self, request):
        key, ident = request.path_params["project"], request.path_params["link"]
        if request.method == "DELETE":
            await asyncio.to_thread(self.projects.delete_link, OWNER, key, ident)
            return Response(status_code=204)
        fields = await payload(request)
        return JSONResponse(
            await asyncio.to_thread(
                self.projects.update_link, OWNER, key, ident, fields
            )
        )

    def workspace_candidates(self, threads, entries):
        roots = tuple(Path(entry["path"]) for entry in entries)
        candidates = {}
        for thread in threads:
            if not isinstance(thread, dict):
                continue
            cwd = thread.get("cwd")
            if match_workspace(roots, cwd) is not None:
                continue
            try:
                path = self.store.validate_custom_workspace(cwd)
            except Fault:
                continue
            # The recorded CWD must match the canonical path when binding the thread.
            if path == Path(cwd) and ".." not in Path(cwd).parts:
                candidates[str(path)] = None
        return list(candidates)

    async def workspace_mode(self, request):
        data = await payload(request)
        if set(data) != {"path", "mode"}:
            raise HTTPException(422, "需要工作区路径和读写模式")
        return JSONResponse(
            await asyncio.to_thread(
                self.store.set_workspace_mode, data["path"], data["mode"]
            )
        )

    async def workspaces(self, request):
        if request.method == "POST" or request.method == "DELETE":
            data = await payload(request)
            if set(data) != {"path"}:
                raise HTTPException(422, "需要一个工作区路径")
            if request.method == "POST":
                row = await asyncio.to_thread(self.store.add_workspace, data["path"])
                return JSONResponse(row, 201)
            await asyncio.to_thread(self.store.remove_workspace, data["path"])
            return Response(status_code=204)

        threads = []
        result = {}
        try:
            async with asyncio.timeout(5), self.discovery_slots:
                async with Codex(self.store.settings, store=self.store) as api:
                    page = await api.thread_index_page()
                    if not isinstance(page.get("data"), list):
                        raise Fault("protocol", "Codex 线程列表格式无效")
                    threads = page["data"]
        except (Fault, OSError, RpcError, TimeoutError):
            result["candidates_error"] = "暂时无法读取 Codex 近期目录"
        entries = await asyncio.to_thread(self.store.workspace_entries)
        result["workspaces"] = entries
        result["candidates"] = await asyncio.to_thread(
            self.workspace_candidates, threads, entries
        )
        return JSONResponse(result)

    @staticmethod
    def add_context_size(task):
        size = None
        health = None
        if task["executor"] == "codex" and task["thread_id"]:
            size = rollout_size(task["thread_id"])
        if size is not None:
            health = "ok"
            if size >= 80 * 2**20:
                health = "heavy"
            elif size >= 30 * 2**20:
                health = "warn"
        task.update(
            codex_rollout_bytes=size,
            codex_rollout_mb=round(size / 2**20, 1) if size is not None else None,
            context_health=health,
        )

    def project_detail(self, key):
        project = self.projects.detail(OWNER, key)
        for task in project["tasks"]:
            self.add_context_size(task)
        return project

    def task_rows(self):
        tasks = self.tasks.desktop_queue_tasks()
        memberships = self.projects.task_memberships(OWNER)
        for task in tasks:
            self.add_context_size(task)
            task["projects"] = memberships.get(task["task_id"], [])
        return tasks

    async def task_list(self, request):
        return JSONResponse({"tasks": await asyncio.to_thread(self.task_rows)})

    def task_prompts(self, request):
        return JSONResponse(
            self.projects.task_prompts(
                OWNER,
                request.path_params["task_id"],
                project=request.query_params.get("project"),
            )
        )

    def write(self, operation, *args):
        with self.store.tx() as db:
            return operation(db, *args)

    async def archive_task(self, request):
        fields = TaskArchive.model_validate(await payload(request))
        task = request.path_params["task_id"]
        result = await asyncio.to_thread(
            self.write, self.store.set_task_archived, task, fields.archived
        )
        if fields.archived and fields.archive_codex:
            result["codex_archived"] = bool(
                await self.tasks.archive_nonprivate_thread(OWNER, task)
            )
        return JSONResponse(result)

    async def pin(self, request):
        fields = Pin.model_validate(await payload(request))
        if "project_id" in request.path_params:
            operation, target = (
                self.store.set_project_pinned,
                request.path_params["project_id"],
            )
        else:
            operation, target = (
                self.store.set_task_pinned,
                request.path_params["task_id"],
            )
        return JSONResponse(
            await asyncio.to_thread(self.write, operation, target, fields.pinned)
        )

    async def delete_task(self, request):
        await asyncio.to_thread(
            self.write, self.store.delete_draft_task, request.path_params["task_id"]
        )
        return Response(status_code=204)

    def archive_matching(self, db, fields):
        ids = [
            row[0]
            for row in db.execute(
                f"""SELECT t.id FROM tasks t WHERE t.archived=0 AND t.worktree_state NOT IN ('active','conflict')
                AND NOT EXISTS (SELECT 1 FROM runs WHERE task=t.id AND state NOT IN ('completed','failed','cancelled'))
                AND (:project_id IS NULL OR EXISTS (SELECT 1 FROM project_links
                     WHERE project=:project_id AND kind='task' AND target_id=t.id))
                AND ((:mode='completed' AND t.phase='complete') OR
                     (:mode='stale' AND julianday({LAST_ACTIVITY}) < julianday('now') - :stale_days))
                ORDER BY t.rowid""",
                fields.model_dump(),
            )
        ]
        for task in ids:
            self.store.set_task_archived(db, task, True)
        return {"archived_count": len(ids), "task_ids": ids}

    async def batch_archive(self, request):
        fields = BatchArchive.model_validate(await payload(request))
        return JSONResponse(
            await asyncio.to_thread(self.write, self.archive_matching, fields)
        )

    async def archive_thread(self, request):
        try:
            result = await self.tasks.archive_task_thread(
                OWNER, request.path_params["task_id"]
            )
        except (RpcError, OSError):
            return error_response(
                "executor_unavailable", "归档失败，请检查 Codex 会话后重试", 503
            )
        return JSONResponse(result)

    async def task_session(self, request):
        fields = SessionUpdate.model_validate(await payload(request))
        return JSONResponse(
            await asyncio.to_thread(
                self.tasks.update_session,
                OWNER,
                request.path_params["task_id"],
                **fields.model_dump(),
            )
        )

    async def desktop_queue(self, request):
        data = await payload(request)
        if set(data) != {"enabled"}:
            raise HTTPException(422, "需要 desktop_queue 开关状态")
        return JSONResponse(
            await asyncio.to_thread(
                self.tasks.set_desktop_queue,
                request.path_params["task_id"],
                data["enabled"],
            )
        )

    async def merge_worktree(self, request):
        fields = WorktreeMerge.model_validate(await payload(request))
        return JSONResponse(
            await asyncio.to_thread(
                self.tasks.merge_worktree,
                OWNER,
                request.path_params["task_id"],
                **fields.model_dump(),
            )
        )

    async def remove_worktree(self, request):
        fields = WorktreeRemove.model_validate(await payload(request))
        return JSONResponse(
            await asyncio.to_thread(
                self.tasks.remove_worktree,
                OWNER,
                request.path_params["task_id"],
                **fields.model_dump(),
            )
        )

    async def discovery(self, request):
        kind = request.path_params["kind"]
        q = request.query_params.get("q", "")[:160].strip()
        if kind == "task":
            rows = await asyncio.to_thread(self.tasks.find, OWNER, q)
            return JSONResponse(
                {
                    "items": [
                        {
                            "target_id": row["id"],
                            "label": row["name"],
                            "kind": kind,
                            "phase": row["phase"],
                        }
                        for row in rows
                    ]
                }
            )
        if kind not in ("codex", "agy"):
            raise HTTPException(404, "未知的发现类别")
        try:
            async with self.discovery_slots:
                if kind == "codex":
                    rows = (await self.history.list_threads(OWNER, 100))["threads"]
                    key = "thread_id"
                else:
                    rows = (await self.tasks.list_agy_sessions(OWNER, 100))["sessions"]
                    key = "session_id"
        except (Fault, RpcError, OSError):
            return error_response(
                "executor_unavailable", "暂时无法发现会话，请检查本机执行器", 503
            )
        term = q.casefold()
        return JSONResponse(
            {
                "items": [
                    {
                        "target_id": row[key],
                        "label": row["title"],
                        "kind": kind,
                        "task_id": row.get("task_id"),
                    }
                    for row in rows
                    if not term
                    or term in row[key].casefold()
                    or term in row["title"].casefold()
                ]
            }
        )
