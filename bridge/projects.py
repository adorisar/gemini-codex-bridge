"""Project groups catalogue tasks and sessions without changing execution bindings."""

import asyncio
import json
import re
import sqlite3
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from .agy_acp import AGY_PREFIX
from .domain import ACTIVE, DESKTOP_QUEUE, OWNER, Fault, require
from .memory import Memory
from .store import CAN_DELETE, LAST_ACTIVITY, uid
from .task_sessions import (
    SESSION_COLUMNS,
    TITLE_THREAD,
    codex_title,
    codex_titles,
    resolve_task_workspace,
    session_fields,
)

TASK_LIMIT = 12
SESSION_LIMIT = 18
MAX_KEY_DOCS = 12
MAX_MEMORY_ITEMS = 8
CONTEXT_MEMORY_BUDGET = 2400
SEARCH_MEMORY_BUDGET = 3600

IDENTIFIER = re.compile(r"[A-Za-z0-9_-]{1,128}")
KeyDocument = Annotated[str, StringConstraints(min_length=1, max_length=160)]

# Match Store.task's read and private-history rules. A session reference on its
# own never grants access to a task, a private run, or workspace memory.
VISIBLE_LINKS = """
WITH visible_links AS (
 SELECT l.* FROM project_links l
 WHERE (l.kind!='task' AND :workspace_owner)
 OR (l.kind='task' AND EXISTS (
   SELECT 1 FROM tasks t WHERE t.id=l.target_id AND (
     :local_owner OR t.owner=:actor OR EXISTS (
       SELECT 1 FROM grants g WHERE g.task=t.id AND g.actor=:actor AND g.permission='read'
     )
   )
 ))
)
"""
VISIBLE_RUN = """(r.private=0 OR :local_owner OR EXISTS (
 SELECT 1 FROM grants g WHERE g.task=r.task AND g.actor=:actor AND g.permission='private_history'
))"""
LINK_ORDER = "l.sort_order,l.created_at,l.id"
PROJECT_ORDER = "p.name COLLATE NOCASE,p.slug"
TASK_PROJECTS = """SELECT l.target_id,p.id,p.slug,p.name FROM project_links l
 JOIN projects p ON p.id=l.project WHERE l.kind='task'"""
RUN_SUMMARY = """substr(COALESCE(NULLIF(CASE WHEN json_valid(r.report)
    THEN json_extract(r.report,'$.summary') END,''),NULLIF(r.action,''),r.error,''),1,240)"""


class ProjectFields(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    slug: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$")
    name: str = Field(min_length=1, max_length=120)
    description: str = Field(default="", max_length=800)
    memory_tag: str = Field(default="", max_length=120)
    key_docs: list[KeyDocument] = Field(default_factory=list, max_length=MAX_KEY_DOCS)


def web_url(value):
    if "\\" in value or any(c.isspace() or not c.isprintable() for c in value):
        return False
    try:
        url = urlsplit(value)
        port = url.port
    except ValueError:
        return False
    return bool(
        url.scheme in ("http", "https")
        and url.hostname
        and url.username is None
        and url.password is None
        and port != 0
    )


class LinkFields(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    kind: Literal["task", "codex", "agy", "gemini"]
    target_id: str = Field(default="", max_length=2048)
    label: str = Field(default="", max_length=120)
    role: str = Field(default="", max_length=80)
    url: str = Field(default="", max_length=2048)
    sort_order: int = Field(default=0, ge=-(2**31), lt=2**31, strict=True)

    @model_validator(mode="after")
    def validate_target(self):
        if (self.url or self.kind == "gemini") and not web_url(self.url):
            raise ValueError("会话链接须为有效的 HTTP 或 HTTPS 地址")
        if self.kind == "gemini":
            self.target_id = self.target_id or self.url
        elif self.kind == "agy":
            if not 0 < len(self.target_id) <= 512 or not self.target_id.isprintable():
                raise ValueError("Antigravity 会话 ID 无效")
        elif not IDENTIFIER.fullmatch(self.target_id):
            raise ValueError("任务或 Codex 线程 ID 无效")
        if not self.target_id.isprintable():
            raise ValueError("会话 ID 无效")
        return self


def compact(value, limit):
    if not isinstance(value, str):
        return ""
    clean = value[: limit * 4].encode("utf-8", "replace").decode()
    return " ".join(clean.split())[:limit]


def within_budget(items, limit, budget):
    result = []
    size = 2
    truncated = False
    for item in items:
        if len(result) >= limit:
            return result, True
        cost = len(json.dumps(item, ensure_ascii=False)) + (2 if result else 0)
        if size + cost > budget:
            truncated = True
            continue
        result.append(item)
        size += cost
    return result, truncated


def memory_items(records):
    seen = set()
    for row in records[:128]:
        if (
            not isinstance(row, dict)
            or row.get("superseded")
            or row.get("status") == "superseded"
        ):
            continue
        summary = compact(row.get("summary"), 240)
        key = "document_id" if row.get("document_id") else "id"
        ident = row.get(key)
        if (
            not summary
            or not isinstance(ident, str)
            or not 0 < len(ident) <= 128
            or not ident.isprintable()
            or (key, ident) in seen
        ):
            continue
        seen.add((key, ident))
        item = {key: ident, "summary": summary}
        if source := compact(row.get("source") or row.get("origin"), 64):
            item["source"] = source
        yield item


def project_view(row):
    return {
        **dict(row),
        "pinned": bool(row["pinned"]),
        "key_docs": json.loads(row["key_docs"]),
    }


def recommended_step(tasks):
    for state, instruction in (
        ("waiting_input", "请本机所有者处理待答问题或审批"),
        ("uncertain", "核对原会话状态与是否结束"),
        ("waiting_quota", "额度恢复后再确认是否继续"),
        ("waiting_memory", "核对定稿所依赖的记忆"),
    ):
        for task in tasks:
            run = task["latest_run"]
            if run and run["state"] == state:
                return f"先用 get_run('{run['id']}') 查看详情。{instruction}。"
    for task in tasks:
        if task["phase"] == "review" and task["latest_run"]:
            return f"用 get_run('{task['latest_run']['id']}') 核对产出和验证结果，再决定验收。"
    if tasks:
        return "先用 get_task 核对当前任务和计划。已有运行时先检查 get_run。"
    return "先确认要接续的会话和任务。"


class Projects:
    def __init__(self, store):
        self.store = store
        self.memory = Memory(store)
        self.memory_slots = asyncio.Semaphore(2)

    def _scope(self, actor, **fields):
        return {
            "actor": actor,
            "workspace_owner": self.store.settings.is_workspace_owner(actor),
            "local_owner": actor == OWNER,
            **fields,
        }

    @staticmethod
    def _owner(actor):
        require(actor == OWNER, "unavailable", "请在本机管理项目绑定")

    @staticmethod
    def _project(db, reference):
        row = db.execute(
            """SELECT * FROM projects WHERE id=? OR slug=?
               ORDER BY (id=?) DESC LIMIT 1""",
            (reference, reference, reference),
        ).fetchone()
        require(row, "unavailable", "项目不可访问")
        return row

    def _visible(self, db, actor, reference):
        row = self._project(db, reference)
        scope = self._scope(actor, project=row["id"])
        if not scope["workspace_owner"]:
            require(
                db.execute(
                    VISIBLE_LINKS
                    + " SELECT 1 FROM visible_links WHERE project=:project LIMIT 1",
                    scope,
                ).fetchone(),
                "unavailable",
                "项目不可访问",
            )
        return row, scope

    def list(self, actor):
        with self.store.tx(False) as db:
            return [
                {**dict(row), "pinned": bool(row["pinned"])}
                for row in db.execute(
                    VISIBLE_LINKS
                    + f"""SELECT p.id,p.slug,p.name,p.pinned,COALESCE(l.total,0) AS link_count,
                         (SELECT COUNT(*) FROM visible_links v JOIN runs r ON r.task=v.target_id
                          WHERE v.project=p.id AND v.kind='task' AND r.state IN {ACTIVE}
                            AND {VISIBLE_RUN}) AS active_run_count
                        FROM projects p LEFT JOIN
                         (SELECT project,COUNT(*) AS total FROM visible_links GROUP BY project) l
                         ON l.project=p.id
                        WHERE :workspace_owner OR l.total>0
                        ORDER BY {PROJECT_ORDER}""",
                    self._scope(actor),
                )
            ]

    def task_memberships(self, actor):
        self._owner(actor)
        memberships = {}
        with self.store.tx(False) as db:
            for row in db.execute(TASK_PROJECTS + f" ORDER BY {PROJECT_ORDER}"):
                memberships.setdefault(row["target_id"], []).append(
                    {"slug": row["slug"], "name": row["name"]}
                )
        return memberships

    def _create(self, db, fields):
        values = ProjectFields.model_validate(fields).model_dump()
        values["key_docs"] = json.dumps(values["key_docs"], ensure_ascii=False)
        key = uid()
        db.execute(
            """INSERT INTO projects(id,slug,name,description,memory_tag,key_docs)
               VALUES(:id,:slug,:name,:description,:memory_tag,:key_docs)""",
            {"id": key, **values},
        )
        return project_view(self._project(db, key))

    def create(self, actor, fields):
        self._owner(actor)
        try:
            with self.store.tx() as db:
                return self._create(db, fields)
        except sqlite3.IntegrityError as exc:
            raise Fault("conflict", "项目 slug 已存在") from exc

    def _task_to_attach(self, db, task_id):
        require(
            isinstance(task_id, str) and IDENTIFIER.fullmatch(task_id),
            "invalid",
            "任务 ID 无效",
        )
        return self.store.task(db, OWNER, task_id)

    def create_for_task(self, actor, task_id):
        self._owner(actor)
        with self.store.tx() as db:
            task = self._task_to_attach(db, task_id)
            existing = db.execute(
                TASK_PROJECTS + " AND l.target_id=? ORDER BY l.created_at,l.id LIMIT 1",
                (task_id,),
            ).fetchone()
            if existing:
                return project_view(self._project(db, existing["id"])), False
            slug = "task-" + task_id.lower()[:59]
            if db.execute("SELECT 1 FROM projects WHERE slug=?", (slug,)).fetchone():
                slug = "task-" + uid()
            project = self._create(db, {"slug": slug, "name": task["name"][:120]})
            self._attach_task(db, project["id"], task)
            return project, True

    def update(self, actor, reference, fields):
        self._owner(actor)
        try:
            with self.store.tx() as db:
                row = self._project(db, reference)
                previous = project_view(row)
                values = ProjectFields.model_validate(
                    {**{k: previous[k] for k in ProjectFields.model_fields}, **fields}
                ).model_dump()
                values["key_docs"] = json.dumps(values["key_docs"], ensure_ascii=False)
                db.execute(
                    """UPDATE projects SET slug=:slug,name=:name,description=:description,
                       memory_tag=:memory_tag,key_docs=:key_docs,
                       updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE id=:id""",
                    {"id": row["id"], **values},
                )
                return project_view(self._project(db, row["id"]))
        except sqlite3.IntegrityError as exc:
            raise Fault("conflict", "项目 slug 已存在") from exc

    def delete(self, actor, reference):
        self._owner(actor)
        with self.store.tx() as db:
            row = self._project(db, reference)
            db.execute("DELETE FROM projects WHERE id=?", (row["id"],))

    @staticmethod
    def _link(db, project, ident):
        row = db.execute(
            "SELECT * FROM project_links WHERE project=? AND id=?", (project, ident)
        ).fetchone()
        require(row, "unavailable", "项目绑定不可访问")
        return row

    @staticmethod
    def _touch(db, project):
        db.execute(
            "UPDATE projects SET updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE id=?",
            (project,),
        )

    def _insert_link(self, db, project, item, *, skip_existing):
        if item.kind == "task":
            self.store.task(db, OWNER, item.target_id)
        key = uid()
        conflict = (
            " ON CONFLICT(project,kind,target_id) DO NOTHING" if skip_existing else ""
        )
        inserted = db.execute(
            """INSERT INTO project_links(id,project,kind,target_id,label,role,url,sort_order)
               VALUES(:id,:project,:kind,:target_id,:label,:role,:url,:sort_order)"""
            + conflict,
            {"id": key, "project": project, **item.model_dump()},
        ).rowcount
        return dict(self._link(db, project, key)) if inserted else None

    def _attach_task(self, db, project, task):
        targets = [("task", task["id"])]
        binding = db.execute(
            "SELECT thread FROM bindings WHERE task=? AND version=?",
            (task["id"], task["binding"]),
        ).fetchone()
        if binding:
            executor, thread = task["executor"], binding["thread"]
            targets.append(
                (
                    executor,
                    thread.removeprefix(AGY_PREFIX) if executor == "agy" else thread,
                )
            )
        created = []
        for kind, target in targets:
            item = LinkFields(kind=kind, target_id=target)
            if link := self._insert_link(db, project, item, skip_existing=True):
                created.append(link)
        created.extend(self._attach_children(db, project, task["id"]))
        if created:
            self._touch(db, project)
        return created

    def _attach_children(self, db, project, parent):
        children = db.execute(
            "SELECT id FROM tasks WHERE parent_task=? ORDER BY rowid", (parent,)
        ).fetchall()
        created = []
        for child in children:
            item = LinkFields(kind="task", target_id=child["id"])
            if link := self._insert_link(db, project, item, skip_existing=True):
                created.append(link)
        return created

    def attach_session(
        self, db, actor, task_id, parent_task_id, project=None, workspace=None
    ):
        """Add task memberships as part of a task write transaction."""
        project_ids = {
            row["id"]
            for row in db.execute(
                TASK_PROJECTS + " AND l.target_id=?", (parent_task_id,)
            )
        }
        if project:
            require(
                isinstance(project, str) and IDENTIFIER.fullmatch(project),
                "invalid",
                "项目标识无效",
            )
            row, _ = self._visible(db, actor, project)
            project_ids.add(row["id"])
        if not project_ids and workspace:
            candidates = [
                row["project"]
                for row in db.execute(
                    """SELECT DISTINCT l.project
                       FROM project_links l
                       JOIN tasks t ON t.id = l.target_id
                       WHERE l.kind = 'task' AND t.workspace = ?""",
                    (workspace,),
                )
            ]
            if len(candidates) == 1:
                try:
                    row, _ = self._visible(db, actor, candidates[0])
                except Fault:
                    row = None
                if row:
                    project_ids.add(row["id"])
        for project_id in sorted(project_ids):
            item = LinkFields(kind="task", target_id=task_id)
            if self._insert_link(db, project_id, item, skip_existing=True):
                self._touch(db, project_id)

    def add_task(self, actor, reference, task_id):
        self._owner(actor)
        with self.store.tx() as db:
            project = self._project(db, reference)["id"]
            return self._attach_task(db, project, self._task_to_attach(db, task_id))

    def add_links(self, actor, reference, fields, *, skip_existing=False):
        self._owner(actor)
        require(1 <= len(fields) <= 100, "invalid", "一次可新增 1 至 100 项绑定")
        items = [LinkFields.model_validate(item) for item in fields]
        try:
            with self.store.tx() as db:
                row = self._project(db, reference)
                created = []
                for item in items:
                    link = self._insert_link(
                        db, row["id"], item, skip_existing=skip_existing
                    )
                    if link:
                        created.append(link)
                if created:
                    for link in created:
                        if link["kind"] == "task":
                            self._attach_children(db, row["id"], link["target_id"])
                    self._touch(db, row["id"])
                return created
        except sqlite3.IntegrityError as exc:
            raise Fault("conflict", "项目已绑定该目标") from exc

    def update_link(self, actor, reference, ident, fields):
        self._owner(actor)
        try:
            with self.store.tx() as db:
                project = self._project(db, reference)["id"]
                previous = self._link(db, project, ident)
                item = LinkFields.model_validate(
                    {**{k: previous[k] for k in LinkFields.model_fields}, **fields}
                )
                if item.kind == "task":
                    self.store.task(db, OWNER, item.target_id)
                db.execute(
                    """UPDATE project_links SET kind=:kind,target_id=:target_id,label=:label,
                       role=:role,url=:url,sort_order=:sort_order WHERE id=:id AND project=:project""",
                    {"id": ident, "project": project, **item.model_dump()},
                )
                if item.kind == "task" and (
                    previous["kind"] != item.kind
                    or previous["target_id"] != item.target_id
                ):
                    self._attach_children(db, project, item.target_id)
                self._touch(db, project)
                return dict(self._link(db, project, ident))
        except sqlite3.IntegrityError as exc:
            raise Fault("conflict", "项目已绑定该目标") from exc

    def delete_link(self, actor, reference, ident):
        self._owner(actor)
        with self.store.tx() as db:
            project = self._project(db, reference)["id"]
            self._link(db, project, ident)
            db.execute(
                "DELETE FROM project_links WHERE project=? AND id=?", (project, ident)
            )
            self._touch(db, project)

    @staticmethod
    def _tasks(db, scope, limit, *, lifecycle=False):
        extra = (
            f"t.archived,t.archived_at,t.pinned,{CAN_DELETE} AS can_delete,{LAST_ACTIVITY} AS last_activity_at,"
            if lifecycle
            else ""
        )
        rows = db.execute(
            VISIBLE_LINKS
            + f"""SELECT t.id AS task_id,t.name,t.executor,t.phase,t.plan AS plan_version,
                    {extra}{SESSION_COLUMNS},{TITLE_THREAD},
                    r.id AS run_id,r.state AS run_state,
                    {RUN_SUMMARY} AS summary
                 FROM visible_links l JOIN tasks t ON t.id=l.target_id
                 LEFT JOIN bindings b ON b.task=t.id AND b.version=t.binding
                 LEFT JOIN runs r ON r.id=(
                     SELECT r.id FROM runs r WHERE r.task=t.id AND {VISIBLE_RUN}
                     ORDER BY r.rowid DESC LIMIT 1
                 )
                 WHERE l.project=:project AND l.kind='task' ORDER BY {LINK_ORDER} LIMIT :limit""",
            {**scope, "limit": limit},
        ).fetchall()
        titles = codex_titles(row["title_thread"] for row in rows)
        return [
            {
                "task_id": row["task_id"],
                "name": compact(row["name"], 120),
                "executor": row["executor"],
                "phase": row["phase"],
                "thread_id": row["title_thread"],
                **session_fields(row, titles.get(row["title_thread"], "")),
                **(
                    {
                        "archived": bool(row["archived"]),
                        "archived_at": row["archived_at"],
                        "pinned": bool(row["pinned"]),
                        "can_delete": bool(row["can_delete"]),
                        "last_activity_at": row["last_activity_at"],
                    }
                    if lifecycle
                    else {}
                ),
                "plan_version": row["plan_version"],
                "latest_run": {
                    "id": row["run_id"],
                    "state": row["run_state"],
                    "summary": compact(row["summary"], 240),
                }
                if row["run_id"]
                else None,
            }
            for row in rows
        ]

    def detail(self, actor, reference):
        self._owner(actor)
        with self.store.tx(False) as db:
            row = self._project(db, reference)
            links = [
                dict(link)
                for link in db.execute(
                    f"SELECT * FROM project_links l WHERE project=? ORDER BY {LINK_ORDER}",
                    (row["id"],),
                )
            ]
            tasks = self._tasks(
                db, self._scope(actor, project=row["id"]), -1, lifecycle=True
            )
            return {**project_view(row), "links": links, "tasks": tasks}

    def _context(self, actor, reference):
        with self.store.tx(False) as db:
            row, scope = self._visible(db, actor, reference)
            tasks, tasks_cut = within_budget(
                self._tasks(db, scope, TASK_LIMIT + 1), TASK_LIMIT, 4000
            )
            links, links_cut = within_budget(
                (
                    dict(link)
                    for link in db.execute(
                        VISIBLE_LINKS
                        + f"""SELECT kind,target_id,label,role,url FROM visible_links l
                         WHERE l.project=:project AND l.kind!='task'
                         ORDER BY {LINK_ORDER} LIMIT :limit""",
                        {**scope, "limit": SESSION_LIMIT + 1},
                    )
                ),
                SESSION_LIMIT,
                3600,
            )
            owner = scope["workspace_owner"]
            docs, docs_cut = within_budget(
                json.loads(row["key_docs"]) if owner else (), MAX_KEY_DOCS, 1500
            )
            return {
                "id": row["id"],
                "slug": row["slug"],
                "name": row["name"],
                "description": compact(row["description"], 360) if owner else "",
                "memory_tag": row["memory_tag"] if owner else "",
                "key_docs": docs,
                "tasks": tasks,
                "links": links,
                "truncated": {
                    "tasks": tasks_cut,
                    "links": links_cut,
                    "key_docs": docs_cut,
                },
                "recommended_next_step": recommended_step(tasks),
            }

    def prompts(self, actor, reference):
        context = self._context(actor, reference)
        ids = "、".join(task["task_id"] for task in context["tasks"]) or "暂无"
        docs = "、".join(context["key_docs"]) or "暂无"
        command = f"get_project_context('{context['slug']}')"
        references = f"关联 task_id：{ids}\n关键文档：{docs}"
        term = context["memory_tag"] or context["name"]
        return {
            "gemini": (
                f"接棒项目「{context['name']}」。先调用 {command}，核对任务、计划版本与最新轮次。\n"
                f"{references}\n汇报当前进展与待确认事项，等待我确认后再派发。"
            ),
            "codex_agy": (
                f"接续项目「{context['name']}」。先读取 {command}，以当前定稿、运行记录和本地证据为准。\n"
                f"{references}\n外部记忆检索词：{term}\n"
                "把记忆作为背景，遇到冲突时核对原文。先说明接续点与验证方式。"
            ),
        }

    def task_prompts(self, actor, task_id, *, project=None):
        self._owner(actor)
        with self.store.tx(False) as db:
            task = self.store.task(db, actor, task_id)
            if project is not None:
                project = self._project(db, project)["id"]
            group = db.execute(
                f"""SELECT p.* FROM project_links l JOIN projects p ON p.id=l.project
                    WHERE l.kind='task' AND l.target_id=:task AND (:project IS NULL OR p.id=:project)
                    ORDER BY {PROJECT_ORDER} LIMIT 1""",
                {"task": task_id, "project": project},
            ).fetchone()
            require(project is None or group, "unavailable", "任务未归入该项目")

            binding = db.execute(
                "SELECT executor,thread FROM bindings WHERE task=? AND version=?",
                (task_id, task["binding"]),
            ).fetchone()
            codex_thread = (
                binding["thread"]
                if binding and binding["executor"] == "codex"
                else None
            )
            workspace = resolve_task_workspace(
                self.store, db, task["workspace"], codex_thread
            )
            agy_label = ""
            if group and binding and binding["executor"] == "agy":
                label = db.execute(
                    "SELECT label FROM project_links WHERE project=? AND kind='agy' AND target_id=?",
                    (group["id"], binding["thread"].removeprefix(AGY_PREFIX)),
                ).fetchone()
                agy_label = compact(label["label"], 160) if label else ""
            run = db.execute(
                f"""SELECT r.id,r.state,{RUN_SUMMARY} AS summary
                    FROM runs r WHERE r.task=? ORDER BY r.rowid DESC LIMIT 1""",
                (task_id,),
            ).fetchone()
            queue = False
            if task["executor"] == "codex":
                defaults = [
                    row["actor"]
                    for row in db.execute(
                        "SELECT actor FROM desktop_queue_defaults WHERE task=?",
                        (task_id,),
                    )
                ]
                grants = {
                    row["actor"]
                    for row in db.execute(
                        "SELECT actor FROM grants WHERE task=? AND permission=?",
                        (task_id, DESKTOP_QUEUE),
                    )
                }
                queue = not grants.isdisjoint(
                    self.store.desktop_queue_actors(task, defaults)
                )
            children = db.execute(
                "SELECT id,name,session_name FROM tasks WHERE parent_task=? ORDER BY rowid",
                (task_id,),
            ).fetchall()

        name = compact(task["name"], 160)
        session_name = compact(task["session_name"], 160)
        heading = f"任务「{session_name or name}」"
        if group:
            heading = f"项目「{group['name']}」- {heading}"
        lines = [f"task_id：{task_id}", f"工作区：{workspace}"]
        if task["worktree_path"]:
            lines.append(
                f"Worktree：{task['worktree_path']}（分支：{task['worktree_branch']}）"
            )
        if codex_thread:
            title = codex_title(codex_thread) or session_name or name
            address = (
                f"codex://threads/{codex_thread}"
                if IDENTIFIER.fullmatch(codex_thread)
                else codex_thread
            )
            lines.append(f"Codex 会话：{title}（{address}）")
        elif binding:
            title = agy_label or session_name or name
            lines.append(
                f"AGY 会话：{title}（{binding['thread'].removeprefix(AGY_PREFIX)}）"
            )
        else:
            lines.append("执行器会话：未绑定")
        version = f"v{task['plan']}" if task["plan"] else "暂无"
        lines.append(f"最新 Plan：{version}")
        lookup = f"先调用 get_task({task_id!r}) 核对任务和计划。"
        if run:
            lines.append(f"最近 Run：{run['id']}（{run['state']}）")
            if summary := compact(run["summary"], 240):
                lines.append(f"Run 摘要：{summary}")
            lookup += f"再调用 get_run({run['id']!r}) 核对执行状态。"
        else:
            lines.append("最近 Run：暂无")
        lines.append(f"desktop_queue：{'已开启' if queue else '已关闭'}")
        lines.append("子 Agent：" + ("" if children else "暂无"))
        lines.extend(
            f"- {compact(child['session_name'] or child['name'], 160)}（task_id：{child['id']}）"
            for child in children
        )
        if group:
            docs = "、".join(project_view(group)["key_docs"]) or "暂无"
            lines.extend(
                [f"memory_tag：{group['memory_tag'] or '暂无'}", f"关键文档：{docs}"]
            )
        context = "\n".join(lines)
        return {
            "gemini_handoff": (
                f"接棒{heading}。{lookup}\n{context}\n"
                "汇报该任务的当前进展和待确认事项，等待我确认后再派发。"
            ),
            "executor_handoff": (
                f"接续{heading}。以当前定稿、运行记录和本地证据为准。\n{context}\n"
                "先说明该任务的接续点和验证方式。"
            ),
        }

    @staticmethod
    def _memory_anchor(db, scope):
        row = db.execute(
            VISIBLE_LINKS
            + f"""SELECT t.id FROM visible_links l JOIN tasks t ON t.id=l.target_id
                 WHERE l.project=:project AND l.kind='task' AND (
                     :local_owner OR t.owner=:actor OR EXISTS (
                       SELECT 1 FROM grants g WHERE g.task=t.id AND g.actor=:actor
                       AND g.permission='memory'
                     )
                 ) ORDER BY {LINK_ORDER} LIMIT 1""",
            scope,
        ).fetchone()
        return row[0] if row else None

    async def search_memory(
        self, actor, reference, query, limit, *, budget=SEARCH_MEMORY_BUDGET
    ):
        require(type(limit) is int and limit >= 0, "invalid", "记忆条数须为非负整数")
        with self.store.tx(False) as db:
            row, scope = self._visible(db, actor, reference)
            project, seed = row["id"], row["memory_tag"] or row["name"]
            anchor = self._memory_anchor(db, scope)
        result = {
            "project_id": project,
            "memory_status": "unavailable",
            "memory_task_id": anchor,
            "memory": [],
        }
        if not limit:
            return {**result, "memory_status": "disabled"}
        if not self.store.settings.memory_server:
            return result
        if actor != OWNER and anchor is None:
            return {**result, "memory_status": "not_authorized"}
        term = " ".join(filter(None, (seed, compact(query, 512))))
        try:
            async with self.memory_slots:
                response = await self.memory.call(
                    actor, anchor, "recall", {"query": term}
                )
        except (Fault, OSError, ValueError):
            return result
        if not isinstance(response, dict) or not isinstance(
            response.get("records"), list
        ):
            return result
        with self.store.tx(False) as db:
            current, scope = self._visible(db, actor, project)
            if (
                current["id"] != project
                or (current["memory_tag"] or current["name"]) != seed
                or self._memory_anchor(db, scope) != anchor
            ):
                return {**result, "memory_task_id": None}
        items, cut = within_budget(
            memory_items(response["records"]), min(limit, MAX_MEMORY_ITEMS), budget
        )
        return {
            **result,
            "memory_status": "ok",
            "memory": items,
            "memory_truncated": cut,
        }

    async def get_context(
        self, actor, reference, include_memory=True, memory_query=None, memory_limit=5
    ):
        if not include_memory:
            return {
                **self._context(actor, reference),
                "memory_status": "disabled",
                "memory": [],
            }
        memory = await self.search_memory(
            actor, reference, memory_query, memory_limit, budget=CONTEXT_MEMORY_BUDGET
        )
        key = memory.pop("project_id")
        context = self._context(actor, key)
        require(context["id"] == key, "unavailable", "项目不可访问")
        return {**context, **memory}
