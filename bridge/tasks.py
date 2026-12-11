import asyncio
import json
import logging
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import assets, plans, worktree
from .agy_acp import AGY_PREFIX, AgyAcp, binding_ref
from .attachments import Attachments
from .codex import Codex
from .codex_models import normalize_codex_model, normalize_reasoning_effort
from .config import paths_overlap
from .domain import ACTIVE, DESKTOP_QUEUE, FINISHED, OWNER, PERMISSIONS, Fault, require
from .projects import IDENTIFIER, VISIBLE_RUN, Projects
from .result_files import discovery
from .store import CAN_DELETE, LAST_ACTIVITY, Store, uid
from .task_sessions import (
    SESSION_COLUMNS,
    TITLE_THREAD,
    codex_title,
    codex_titles,
    resolve_task_workspace,
    session_fields,
    session_text,
)

READABLE = """(:local_owner OR t.owner=:actor OR EXISTS (
    SELECT 1 FROM grants g WHERE g.task=t.id AND g.actor=:actor AND g.permission='read'
))"""
WORKTREE_COLUMNS = "t.worktree_path,t.worktree_branch,t.worktree_base,t.worktree_state"


class Tasks:
    def __init__(self, store):
        self.store = store

    def create(
        self,
        actor,
        name,
        key,
        executor="codex",
        workspace=None,
        parent_task_id=None,
        session_role="main",
        session_name=None,
        source_chat=None,
        project=None,
        use_worktree=False,
        base_branch=None,
        auto_archive: bool = False,
        *,
        parent_task=None,
        model: str | None = None,
        reasoning_effort: str | None = None,
    ):
        model = normalize_codex_model(model) if model is not None else ""
        reasoning_effort = (
            normalize_reasoning_effort(reasoning_effort)
            if reasoning_effort is not None
            else ""
        )
        if parent_task is not None:
            require(
                parent_task_id is None or parent_task_id == parent_task,
                "invalid",
                "父任务 ID 不一致",
            )
            parent_task_id = parent_task
        require(0 < len(name.strip()) <= 160, "invalid", "请填写简短的任务名")
        require(executor in ("codex", "agy"), "invalid", "执行器须为 codex 或 agy")
        require(session_role in ("main", "subagent"), "invalid", "会话角色无效")
        require(type(auto_archive) is bool, "invalid", "auto_archive 须为布尔值")
        require(type(use_worktree) is bool, "invalid", "use_worktree 须为布尔值")
        require(
            use_worktree or base_branch is None,
            "invalid",
            "请启用 use_worktree 后指定基线分支",
        )
        session_name = session_text(session_name) if session_name is not None else ""
        source_chat = session_text(source_chat) if source_chat is not None else ""
        require(
            self.store.settings.is_workspace_owner(actor)
            or actor in self.store.settings.oauth.get("creators", []),
            "unavailable",
            "该身份没有在此工作区创建任务的权限",
        )
        created_tree = None
        try:
            with self.store.tx() as db:
                workspace = (
                    str(self.store.resolve_workspace_arg(workspace, db=db))
                    if workspace not in (None, "")
                    else ""
                )

                def create():
                    self.store.settings.require_executor(executor)
                    task_workspace = workspace
                    if parent_task_id:
                        parent = self._parent(db, actor, parent_task_id)
                        binding = db.execute(
                            "SELECT thread FROM bindings WHERE task=? AND version=? AND executor='codex'",
                            (parent["id"], parent["binding"]),
                        ).fetchone()
                        parent_workspace = resolve_task_workspace(
                            self.store,
                            db,
                            parent["workspace"],
                            binding["thread"] if binding else None,
                        )
                        require(
                            not task_workspace or task_workspace == parent_workspace,
                            "workspace_mismatch",
                            "子任务须使用父任务的工作区",
                        )
                        task_workspace = parent_workspace
                    elif not task_workspace and project:
                        proj = db.execute(
                            "SELECT id FROM projects WHERE id=? OR slug=? ORDER BY (id=?) DESC LIMIT 1",
                            (project, project, project),
                        ).fetchone()
                        if proj:
                            rows = db.execute(
                                """SELECT t.workspace, b.thread
                                   FROM project_links l
                                   JOIN tasks t ON t.id = l.target_id
                                   LEFT JOIN bindings b
                                     ON b.task = t.id AND b.version = t.binding AND b.executor = 'codex'
                                   WHERE l.project = ? AND l.kind = 'task'
                                   ORDER BY t.rowid DESC""",
                                (proj["id"],),
                            ).fetchall()
                            for row in rows:
                                inferred = resolve_task_workspace(
                                    self.store, db, row["workspace"], row["thread"]
                                )
                                if inferred:
                                    task_workspace = inferred
                                    break
                    task = uid()
                    if use_worktree:
                        task_workspace = task_workspace or str(
                            self.store.settings.workspace
                        )
                    db.execute(
                        """INSERT INTO tasks(id,name,owner,executor,workspace,parent_task,
                           session_role,session_name,source_chat,auto_archive,model,reasoning_effort)
                           VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (
                            task,
                            name.strip(),
                            actor,
                            executor,
                            task_workspace,
                            parent_task_id or "",
                            session_role,
                            session_name,
                            source_chat,
                            auto_archive,
                            model,
                            reasoning_effort,
                        ),
                    )
                    if parent_task_id or project or task_workspace:
                        Projects(self.store).attach_session(
                            db,
                            actor,
                            task,
                            parent_task_id,
                            project,
                            workspace=task_workspace,
                        )
                    self.store.event(db, task, None, "created")
                    if (
                        parent_task_id
                        and session_role == "subagent"
                        and actor == self.store.settings.web_owner
                    ):
                        self.grant_private_history(db, task, actor)
                    self._grant_default_desktop_queue(db, task, actor, executor)
                    if use_worktree:
                        nonlocal created_tree
                        repo = Path(task_workspace)
                        self.store.require_writable_worktree(
                            db, repo, worktree.checkout_path(repo, task[:8])
                        )
                        created_tree = worktree.create_worktree(
                            repo, task[:8], base_branch=base_branch
                        )
                        self.store.validate_custom_workspace(created_tree.path)
                        db.execute(
                            """UPDATE tasks SET worktree_path=?,worktree_branch=?,worktree_base=?,
                               worktree_state='active' WHERE id=?""",
                            (
                                str(created_tree.path),
                                created_tree.branch,
                                created_tree.base,
                                task,
                            ),
                        )
                    return {"task_id": task}

                payload = name if executor == "codex" else [name, executor]
                if workspace:
                    payload = [name, executor, workspace]
                metadata = {
                    "parent_task_id": parent_task_id,
                    "session_role": session_role if session_role != "main" else None,
                    "session_name": session_name,
                    "source_chat": source_chat,
                    "project": project,
                    "auto_archive": auto_archive,
                    "model": model,
                    "reasoning_effort": reasoning_effort,
                }
                if metadata := {
                    field: value for field, value in metadata.items() if value
                }:
                    payload = [payload, metadata]
                if use_worktree:
                    payload = [
                        payload,
                        {"use_worktree": True, "base_branch": base_branch},
                    ]
                return self.store.once(db, actor, key, "create", payload, create)
        except BaseException:
            if created_tree:
                worktree.remove_worktree(created_tree)
            raise

    def _parent(self, db, actor, parent_id):
        require(
            isinstance(parent_id, str) and IDENTIFIER.fullmatch(parent_id),
            "invalid",
            "父任务 ID 无效",
        )
        parent = self.store.task(db, actor, parent_id)
        require(not parent["parent_task"], "conflict", "父任务须为顶层任务")
        return parent

    def update_session(
        self,
        actor,
        task,
        session_name=None,
        source_chat=None,
        session_role=None,
        parent_task_id=None,
    ):
        require(session_role in (None, "main", "subagent"), "invalid", "会话角色无效")
        updates = {
            "session_name": session_text(session_name)
            if session_name is not None
            else None,
            "source_chat": session_text(source_chat)
            if source_chat is not None
            else None,
            "session_role": session_role,
            "parent_task": parent_task_id,
        }
        scope = {"task": task, "actor": actor, "local_owner": actor == OWNER}
        with self.store.tx() as db:
            row = self.store.task(db, actor, task, "plan")
            if parent_task_id and parent_task_id != row["parent_task"]:
                require(parent_task_id != task, "conflict", "任务不能归属自身")
                self._parent(db, actor, parent_task_id)
                require(
                    not db.execute(
                        "SELECT 1 FROM tasks WHERE parent_task=? LIMIT 1", (task,)
                    ).fetchone(),
                    "conflict",
                    "已有子会话的任务须保留在顶层",
                )
                Projects(self.store).attach_session(db, actor, task, parent_task_id)
            changes = {
                field: value
                for field, value in updates.items()
                if value is not None and row[field] != value
            }
            if changes:
                db.execute(
                    "UPDATE tasks SET "
                    + ",".join(f"{field}=:{field}" for field in changes)
                    + " WHERE id=:task",
                    {**changes, "task": task},
                )
                self.store.event(db, task, None, "session_updated")
            row = db.execute(
                f"""SELECT {SESSION_COLUMNS},{TITLE_THREAD} FROM tasks t
                    LEFT JOIN bindings b ON b.task=t.id AND b.version=t.binding WHERE t.id=:task""",
                scope,
            ).fetchone()
        return {
            "task_id": task,
            **session_fields(row, codex_title(row["title_thread"])),
        }

    def find(self, actor, name):
        with self.store.tx(False) as db:
            rows = db.execute(
                f"""SELECT t.id,t.name,t.phase,t.executor,t.auto_archive,t.archived,t.workspace,b.thread,{WORKTREE_COLUMNS},
                {SESSION_COLUMNS},{TITLE_THREAD} FROM tasks t
                LEFT JOIN bindings b ON b.task=t.id AND b.version=t.binding AND b.executor='codex'
                WHERE (instr(lower(t.name),lower(:name))>0 OR instr(lower(t.session_name),lower(:name))>0)
                AND {READABLE} ORDER BY t.rowid DESC LIMIT 50""",
                {"name": name, "actor": actor, "local_owner": actor == OWNER},
            )
            result = [
                {
                    "id": row["id"],
                    "name": row["name"],
                    "phase": row["phase"],
                    "executor": row["executor"],
                    "auto_archive": bool(row["auto_archive"]),
                    "archived": bool(row["archived"]),
                    "workspace": resolve_task_workspace(
                        self.store, db, row["workspace"], row["thread"]
                    ),
                    "worktree": worktree.task_worktree(row),
                    **session_fields(row, ""),
                    "title_thread": row["title_thread"],
                }
                for row in rows
            ]
        titles = codex_titles(task["title_thread"] for task in result)
        for task in result:
            task["codex_title"] = titles.get(task.pop("title_thread"), "")
        return result

    def get(self, actor, task):
        with self.store.tx(False) as db:
            row = self.store.read_target(db, actor, task)
            task = row["id"]
            plan = db.execute(
                "SELECT * FROM plans WHERE task=? AND version=?",
                (task, row["plan"]),
            ).fetchone()
            notes = db.execute(
                "SELECT revision,body FROM checkpoints WHERE task=? ORDER BY revision DESC LIMIT 10",
                (task,),
            )
            runs = db.execute(
                "SELECT id,plan,binding,state,error,executor,delivery FROM runs WHERE task=? ORDER BY rowid DESC LIMIT 10",
                (task,),
            )
            scope = {"task": task, "actor": actor, "local_owner": actor == OWNER}
            binding = db.execute(
                f"SELECT b.thread,b.private,{TITLE_THREAD} FROM bindings b WHERE task=:task AND version=:version",
                {**scope, "version": row["binding"]},
            ).fetchone()
            children = db.execute(
                f"""SELECT t.id,t.name,t.phase,t.executor,{SESSION_COLUMNS},{TITLE_THREAD}
                    FROM tasks t LEFT JOIN bindings b ON b.task=t.id AND b.version=t.binding
                    WHERE t.parent_task=:task AND {READABLE} ORDER BY t.rowid""",
                scope,
            ).fetchall()
            codex_thread = (
                binding["thread"] if row["executor"] == "codex" and binding else None
            )
            result = {
                "task_id": task,
                "name": row["name"],
                "auto_archive": bool(row["auto_archive"]),
                "archived": bool(row["archived"]),
                "executor": row["executor"],
                "workspace": resolve_task_workspace(
                    self.store, db, row["workspace"], codex_thread
                ),
                "worktree": worktree.task_worktree(row),
                "desktop_history": {
                    "tool": "read_codex_history",
                    "include_other_turns": True,
                    "note": "Desktop turn progress is in history. The runs and phase fields describe only the bridge task.",
                }
                if row["executor"] == "codex" and binding and binding["private"]
                else None,
                "result_files": discovery(self.store, db, actor, task),
                "revision": row["revision"],
                "binding_version": row["binding"],
                "phase": row["phase"],
                "plan": plans.view(plan) if plan else None,
                "attachments": Attachments(self.store).listing(db, actor, task),
                "checkpoints": [dict(r) for r in notes],
                "runs": [dict(r) for r in runs],
            }
        thread = binding["title_thread"] if binding else None
        titles = codex_titles([thread, *(child["title_thread"] for child in children)])
        result.update(session_fields(row, titles.get(thread, "")))
        result["children"] = [
            {
                "task_id": child["id"],
                "name": child["name"],
                "phase": child["phase"],
                "executor": child["executor"],
                **session_fields(child, titles.get(child["title_thread"], "")),
            }
            for child in children
        ]
        return result

    def collect_subagent_results(self, actor, parent_task_id, offset=0):
        require(type(offset) is int and 0 <= offset < 2**63, "invalid", "分页位置无效")
        scope = {
            "actor": actor,
            "local_owner": actor == OWNER,
            "parent": parent_task_id,
            "offset": offset,
        }
        with self.store.tx(False) as db:
            parent = self.store.task(db, actor, parent_task_id)
            rows = db.execute(
                f"""WITH children AS (
                        SELECT t.rowid AS position,t.id AS task_id,t.name,t.phase,t.archived,t.auto_archive,
                               t.worktree_branch,t.worktree_state,r.id AS latest_run_id,r.state AS latest_run_status
                        FROM tasks t LEFT JOIN runs r ON r.rowid=(
                            SELECT rowid FROM runs WHERE task=t.id ORDER BY rowid DESC LIMIT 1)
                            AND {VISIBLE_RUN}
                        WHERE t.parent_task=:parent AND t.session_role='subagent' AND {READABLE}
                    ), counts AS (
                        SELECT count(*) AS total,count(*) FILTER (WHERE latest_run_status='completed') AS completed,
                               count(*) FILTER (WHERE latest_run_status IN {ACTIVE}) AS running FROM children
                    ), page AS (SELECT * FROM children ORDER BY position LIMIT 50 OFFSET :offset)
                    SELECT counts.*,page.*,r.report FROM counts LEFT JOIN page ON 1
                    LEFT JOIN runs r ON r.id=page.latest_run_id ORDER BY page.position""",
                scope,
            ).fetchall()
        totals = {key: rows[0][key] for key in ("total", "completed", "running")}
        children = []
        for row in rows:
            if row["task_id"] is None:
                break
            child = {
                key: row[key]
                for key in row.keys()
                if key not in totals and key not in ("position", "report")
            }
            report = json.loads(row["report"] or "{}")
            paths = dict.fromkeys(report.get("files", []))
            paths.update(
                (item["path"], None)
                for item in report.get("produced_files", [])
                if "path" in item
            )
            child.update(
                archived=bool(row["archived"]),
                auto_archive=bool(row["auto_archive"]),
                summary=" ".join(report.get("summary", "").split())[:400],
                changed_files=[path[:256] for path in list(paths)[:20]],
            )
            children.append(child)
        return {
            "parent_task_id": parent_task_id,
            "parent_name": parent["name"],
            **totals,
            "subagents": children,
            **({"next_offset": offset + 50} if offset + 50 < totals["total"] else {}),
        }

    def worktree_status(self, actor, task):
        with self.store.tx(False) as db:
            row = self.store.task(db, actor, task)
            if not row["worktree_path"]:
                return None
            return worktree.worktree_status(
                worktree.Worktree.from_task(row), row["worktree_state"]
            )

    def _worktree_target(self, db, actor, task):
        row = self.store.task(db, actor, task, "execute")
        require(row["worktree_path"], "unavailable", "任务没有受管 worktree")
        require(
            all(
                run["state"] in FINISHED
                for run in db.execute("SELECT state FROM runs WHERE task=?", (task,))
            ),
            "busy",
            "请先结束或取消此任务尚未完成的执行",
        )
        return row

    @staticmethod
    def _recorded_merge(db, task):
        event = db.execute(
            """SELECT detail FROM events WHERE task=? AND kind IN ('worktree_merged','worktree_cleanup')
               ORDER BY seq DESC LIMIT 1""",
            (task,),
        ).fetchone()
        if event:
            result = json.loads(event["detail"])
            result.setdefault("auto_committed", False)
            return result

    def commit_worktree(self, actor, task, message=None):
        with self.store.tx() as db:
            row = self._worktree_target(db, actor, task)
            tree = worktree.Worktree.from_task(row)
            self.store.require_writable_workspace(tree.repo, db=db, recursive=True)
            self.store.require_writable_workspace(tree.path, db=db, recursive=True)
            require(
                row["worktree_state"] in worktree.LIVE_STATES,
                "unavailable",
                "任务的 worktree 已结束",
            )
            self._require_idle_workspace(db, tree.repo, tree.path)
            result = worktree.commit_worktree(tree, message)
            if result["committed"]:
                self.store.event(
                    db, task, None, "worktree_committed", json.dumps(result)
                )
            return result

    def merge_worktree(
        self,
        actor,
        task,
        strategy="no-ff",
        cleanup=True,
        commit_message=None,
        auto_commit: bool = True,
    ):
        require(type(cleanup) is bool, "invalid", "cleanup 须为布尔值")
        require(type(auto_commit) is bool, "invalid", "auto_commit 须为布尔值")
        with self.store.tx() as db:
            row = self._worktree_target(db, actor, task)
            tree = worktree.Worktree.from_task(row)
            if row["worktree_state"] == "merged":
                result = self._recorded_merge(db, task)
            else:
                require(
                    row["worktree_state"] in worktree.LIVE_STATES,
                    "unavailable",
                    "任务的 worktree 已清理",
                )
                self.store.require_writable_worktree(db, tree.repo, tree.path)
                self._require_idle_workspace(db, tree.repo, tree.path)
                result = worktree.merge_worktree(
                    tree,
                    strategy,
                    cleanup=False,
                    commit_message=commit_message,
                    auto_commit=auto_commit,
                )
                state = result["state"]
                db.execute(
                    "UPDATE tasks SET worktree_state=? WHERE id=?", (state, task)
                )
                self.store.event(
                    db, task, None, f"worktree_{state}", json.dumps(result)
                )
        if not cleanup or result["state"] != "merged" or result["cleaned_up"]:
            return result

        # Keep the merge receipt even if deleting the linked checkout fails.
        with self.store.tx() as db:
            row = self._worktree_target(db, actor, task)
            result = self._recorded_merge(db, task)
            if row["worktree_state"] == "removed" or result["cleaned_up"]:
                return result
            self.store.require_writable_worktree(db, tree.repo, tree.path)
            updated = worktree.cleanup_merged_worktree(tree, result)
            if updated != result:
                self.store.event(
                    db, task, None, "worktree_cleanup", json.dumps(updated)
                )
            archive = updated["cleaned_up"] and row["auto_archive"]
            if archive:
                self.store.set_task_archived(db, task, True)
        if archive and row["executor"] == "codex" and row["binding"]:
            # The synchronous merge API can also be called from an event loop.
            # Run the optional RPC outside both the caller's loop and the DB lock.
            with ThreadPoolExecutor(max_workers=1) as rpc:
                rpc.submit(
                    asyncio.run,
                    self.archive_nonprivate_thread(actor, task, row["binding"]),
                ).result()
        return updated

    def _require_idle_workspace(self, db, *roots):
        for run in db.execute(
            f"""SELECT t.workspace,t.worktree_path,r.thread,r.executor
                FROM runs r JOIN tasks t ON t.id=r.task WHERE r.state IN {ACTIVE}"""
        ):
            workspace = run["worktree_path"] or resolve_task_workspace(
                self.store,
                db,
                run["workspace"],
                run["thread"] if run["executor"] == "codex" else None,
            )
            require(
                not any(paths_overlap(root, Path(workspace)) for root in roots),
                "busy",
                "目标工作区有活跃执行，请等待完成后重试",
            )

    def remove_worktree(self, actor, task, force=False):
        require(type(force) is bool, "invalid", "force 须为布尔值")
        with self.store.tx() as db:
            row = self._worktree_target(db, actor, task)
            tree = worktree.Worktree.from_task(row)
            if row["worktree_state"] == "removed":
                return tree.info("removed")
            self.store.require_writable_worktree(db, tree.repo, tree.path)
            merge = None if force else self._recorded_merge(db, task)
            self._require_idle_workspace(db, tree.path)
            result = worktree.remove_worktree(tree, force, merge=merge)
            db.execute("UPDATE tasks SET worktree_state='removed' WHERE id=?", (task,))
            self.store.event(db, task, None, "worktree_removed", json.dumps(result))
            return result

    def checkpoints(self, actor, task, before=None):
        with self.store.tx(False) as db:
            self.store.task(db, actor, task)
            rows = db.execute(
                """SELECT revision,body FROM checkpoints WHERE task=?
                    AND (? IS NULL OR revision<?) ORDER BY revision DESC LIMIT 21""",
                (task, before, before),
            ).fetchall()
            return {
                "items": [dict(r) for r in rows[:20]],
                "next_before": rows[19]["revision"] if len(rows) > 20 else None,
            }

    def plan(self, actor, task, version):
        with self.store.tx(False) as db:
            self.store.task(db, actor, task)
            row = db.execute(
                "SELECT * FROM plans WHERE task=? AND version=?",
                (task, version),
            ).fetchone()
            require(row, "unavailable", "找不到计划版本")
            return plans.view(row)

    def save(
        self,
        actor,
        task,
        revision,
        body,
        key,
        *,
        plan,
        required_memory=(),
        asset_plan=None,
    ):
        records = plans.dependencies(required_memory)
        media = assets.manifest(asset_plan)
        require(0 < len(body.strip()) <= 100_000, "invalid", "内容为空或过长")
        operation = "save_plan" if plan else "save_checkpoint"
        with self.store.tx() as db:
            row = self.store.task(db, actor, task, "plan")
            assets.check_inputs(self.store, db, actor, task, media)

            def save():
                require(
                    row["revision"] == revision,
                    "stale_revision",
                    "请读取最新任务并合并修改",
                )
                version = row["plan"] + int(plan)
                if plan:
                    plans.save(db, task, version, body, records, media)
                else:
                    db.execute(
                        "INSERT INTO checkpoints VALUES(?,?,?)",
                        (task, revision + 1, body),
                    )
                db.execute(
                    """UPDATE tasks SET revision=revision+1,plan=?,
                    phase=CASE WHEN ? AND phase IN ('complete','review') THEN 'planning' ELSE phase END
                    WHERE id=?""",
                    (version, plan, task),
                )
                self.store.event(db, task, None, operation)
                return {"revision": revision + 1, "plan_version": version}

            return self.store.once(
                db,
                actor,
                key,
                operation,
                [task, revision, body, records] + ([media] if media else []),
                save,
            )

    def grant(self, task, actor, permissions):
        permissions = set(permissions)
        require(
            actor
            and permissions <= PERMISSIONS
            and (actor != OWNER or permissions <= {DESKTOP_QUEUE}),
            "invalid",
            "权限配置无效",
        )
        with self.store.tx() as db:
            self.store.task(db, OWNER, task)
            db.execute("DELETE FROM grants WHERE task=? AND actor=?", (task, actor))
            db.executemany(
                "INSERT INTO grants VALUES(?,?,?)",
                [
                    (task, actor, perm)
                    for perm in permissions
                    | ({"read"} if permissions and actor != OWNER else set())
                ],
            )
            self._grant_changed(db, task, actor)

    def grant_private_history(self, db, task, actor):
        added = db.executemany(
            "INSERT OR IGNORE INTO grants(task,actor,permission) VALUES(?,?,?)",
            [(task, actor, perm) for perm in ("read", "history", "private_history")],
        )
        if added.rowcount:
            self._grant_changed(db, task, actor)

    def _grant_changed(self, db, task, actor):
        db.execute(
            """INSERT INTO grant_versions VALUES(?,?,1) ON CONFLICT(task,actor)
                      DO UPDATE SET generation=generation+1""",
            (task, actor),
        )
        self.store.event(db, task, None, "grant_changed", actor)

    def _grant_default_desktop_queue(
        self, db, task, actor, executor, *, opted_out=False
    ):
        settings = self.store.settings
        if (
            executor != "codex"
            or opted_out
            or not settings.default_desktop_queue
            or not settings.codex_desktop_cli
            or not settings.is_workspace_owner(actor)
        ):
            return
        remembered = db.execute(
            "INSERT OR IGNORE INTO desktop_queue_defaults(task,actor) VALUES(?,?)",
            (task, actor),
        )
        if (
            remembered.rowcount
            and db.execute(
                "INSERT OR IGNORE INTO grants VALUES(?,?,?)",
                (task, actor, DESKTOP_QUEUE),
            ).rowcount
        ):
            self._grant_changed(db, task, actor)

    def desktop_queue_tasks(self):
        with self.store.tx(False) as db:
            granted = {
                (row["task"], row["actor"])
                for row in db.execute(
                    "SELECT task,actor FROM grants WHERE permission=?", (DESKTOP_QUEUE,)
                )
            }
            defaults = defaultdict(set)
            for row in db.execute("SELECT task,actor FROM desktop_queue_defaults"):
                defaults[row["task"]].add(row["actor"])
            rows = db.execute(
                f"""SELECT t.id AS task_id,t.name,t.executor,t.phase,t.owner,t.auto_archive,b.thread AS thread_id,
                       {SESSION_COLUMNS},{WORKTREE_COLUMNS},t.archived,t.archived_at,t.pinned,
                       {CAN_DELETE} AS can_delete,{LAST_ACTIVITY} AS last_activity_at
                   FROM tasks t LEFT JOIN bindings b ON b.task=t.id AND b.version=t.binding
                   ORDER BY t.rowid DESC"""
            ).fetchall()
            tasks = []
            for row in rows:
                task = dict(row)
                for field in ("auto_archive", "archived", "pinned", "can_delete"):
                    task[field] = bool(row[field])
                task["worktree"] = worktree.task_worktree(row)
                for field in ("path", "branch", "base", "state"):
                    task.pop(f"worktree_{field}")
                task_id = task["task_id"]
                actors = self.store.desktop_queue_actors(
                    task, defaults.get(task_id, ())
                )
                task.pop("owner")
                task["desktop_queue_owner"] = next(iter(actors), None)
                task["desktop_queue_actors"] = actors
                task["desktop_queue"] = any(
                    (task_id, actor) in granted for actor in actors
                )
                tasks.append(task)
        titles = codex_titles(
            task["thread_id"] for task in tasks if task["executor"] == "codex"
        )
        for task in tasks:
            task["parent_task_id"] = task.pop("parent_task")
            task["codex_title"] = (
                titles.get(task["thread_id"], "") if task["executor"] == "codex" else ""
            )
        return tasks

    def set_desktop_queue(self, task, enabled):
        require(type(enabled) is bool, "invalid", "enabled 须为布尔值")
        with self.store.tx() as db:
            row = self.store.task(db, OWNER, task)
            require(
                row["executor"] == "codex",
                "executor_mismatch",
                "桌面投递需要 Codex 任务",
            )
            defaults = [
                record["actor"]
                for record in db.execute(
                    "SELECT actor FROM desktop_queue_defaults WHERE task=?", (task,)
                )
            ]
            actors = self.store.desktop_queue_actors(row, defaults)
            require(actors, "conflict", "无法确定此任务的配对所有者")
            db.execute(
                "UPDATE tasks SET desktop_queue_opt_out=? WHERE id=?",
                (not enabled, task),
            )
            statement = (
                "INSERT OR IGNORE INTO grants VALUES(?,?,?)"
                if enabled
                else "DELETE FROM grants WHERE task=? AND actor=? AND permission=?"
            )
            for actor in actors:
                if db.execute(statement, (task, actor, DESKTOP_QUEUE)).rowcount:
                    self._grant_changed(db, task, actor)
        return {
            "task_id": task,
            "desktop_queue_owner": actors[0],
            "desktop_queue_actors": actors,
            "desktop_queue": enabled,
        }

    async def list_agy_sessions(self, actor, limit):
        require(
            self.store.settings.is_workspace_owner(actor),
            "unavailable",
            "仅本机所有者可发现 Antigravity 会话",
        )
        require(1 <= limit <= 100, "invalid", "数量须在 1 到 100 之间")
        async with AgyAcp(self.store.settings, store=self.store) as api:
            sessions = await api.recent_sessions(limit)
        with self.store.tx(False) as db:
            for entry in sessions:
                row = db.execute(
                    """SELECT b.task FROM bindings b JOIN tasks t ON t.id=b.task AND t.binding=b.version
                       WHERE b.thread=? AND b.executor='agy'""",
                    (binding_ref(entry["session_id"]),),
                ).fetchone()
                entry["bound"] = row is not None
                if row:
                    try:
                        self.store.task(db, actor, row["task"])
                    except Fault:
                        pass
                    else:
                        entry["task_id"] = row["task"]
        return {"sessions": sessions}

    def _binding_target(self, db, actor, task, executor):
        require(
            self.store.settings.is_workspace_owner(actor),
            "unavailable",
            "请工作区所有者选择并绑定既有会话",
        )
        # The paired owner can bind a task before their remote identity has task grants.
        row = self.store.task(db, OWNER, task)
        require(
            row["executor"] == executor,
            "executor_mismatch",
            "任务与会话的执行器不一致",
        )
        return row

    async def bind_codex(self, actor, task, version, thread_id, key):
        with self.store.tx(False) as db:
            self._binding_target(db, actor, task, "codex")
        async with Codex(self.store.settings, store=self.store) as api:
            thread = await api.thread(thread_id)
        return self.bind(actor, task, version, thread_id, key, cwd=thread["cwd"])

    @staticmethod
    def reserve_archive(db, task, token):
        # A bounded lease excludes new claims across processes without holding
        # SQLite's writer lock during RPC. A crashed caller's lease expires.
        now = time.time()
        return bool(
            db.execute(
                """INSERT INTO thread_archive_leases(task,token,expires) VALUES(?,?,?)
               ON CONFLICT(task) DO UPDATE SET token=excluded.token, expires=excluded.expires
               WHERE thread_archive_leases.expires <= ?""",
                (task, token, now + 60, now),
            ).rowcount
        )

    def finish_archive(self, task, token, *, run=None, archived):
        with self.store.tx() as db:
            if archived:
                self.store.event(db, task, run, "thread_archived")
                if (
                    run
                    and db.execute(
                        """SELECT 1 FROM tasks t JOIN runs r ON r.task=t.id AND r.id=?
                       WHERE t.id=? AND t.auto_archive=1 AND r.plan=t.plan AND r.binding=t.binding
                       AND t.phase IN ('review','complete') AND t.worktree_state NOT IN ('active','conflict')""",
                        (run, task),
                    ).fetchone()
                ):
                    self.store.set_task_archived(db, task, True)
            db.execute(
                "DELETE FROM thread_archive_leases WHERE task=? AND token=?",
                (task, token),
            )

    async def archive_nonprivate_thread(self, actor, task, version=None):
        try:
            return await self.archive_task_thread(
                actor, task, nonprivate_only=True, version=version
            )
        except Exception as exc:
            logging.getLogger(__name__).info(
                "Optional Codex archive for task %s: %s", task, type(exc).__name__
            )

    async def archive_task_thread(
        self, actor, task, *, nonprivate_only=False, version=None
    ):
        token = uid()
        with self.store.tx() as db:
            row = self.store.task(db, actor, task, "execute")
            binding = db.execute(
                """SELECT thread, private FROM bindings
                   WHERE task=? AND version=? AND executor='codex'""",
                (task, row["binding"]),
            ).fetchone()
            require(
                row["executor"] == "codex" and binding,
                "conflict",
                "任务尚未绑定 Codex 会话",
            )
            if nonprivate_only and (
                binding["private"]
                or (version is not None and row["binding"] != version)
            ):
                return None
            if binding["private"]:
                self.store.task(db, actor, task, "private_history")
            require(
                all(
                    run[0] in FINISHED
                    for run in db.execute(
                        "SELECT state FROM runs WHERE task=?", (task,)
                    )
                ),
                "busy",
                "请先结束或取消此任务尚未完成的执行",
            )
            require(self.reserve_archive(db, task, token), "busy", "该会话正在归档")
        archived = False
        try:
            async with (
                asyncio.timeout(30),
                Codex(self.store.settings, store=self.store) as api,
            ):
                await api.archive_thread(binding["thread"])
                archived = True
        finally:
            self.finish_archive(task, token, archived=archived)
        return {"task_id": task, "archived": True}

    async def bind_agy(self, actor, task, version, session_id, key):
        with self.store.tx(False) as db:
            self._binding_target(db, actor, task, "agy")
        async with AgyAcp(self.store.settings, store=self.store) as api:
            cwd = await api.check_session(session_id)
        return self.bind(
            actor, task, version, binding_ref(session_id), key, executor="agy", cwd=cwd
        )

    def bind(self, actor, task, version, thread, key, *, executor="codex", cwd=None):
        with self.store.tx() as db:
            row = self._binding_target(db, actor, task, executor)
            expected_workspace = row["worktree_path"] or row["workspace"]
            workspace = None
            if cwd is not None:
                workspace = self.store.match_workspace(cwd, db=db)
                require(
                    workspace is not None
                    and (
                        not expected_workspace or str(workspace) == expected_workspace
                    ),
                    "workspace_mismatch",
                    "会话与任务的工作区不一致"
                    if expected_workspace
                    else "会话与登记工作区不一致",
                )

            def bind():
                require(row["binding"] == version, "stale_binding", "请刷新绑定")
                existing = db.execute(
                    "SELECT thread FROM bindings WHERE task=? AND version=?",
                    (task, version),
                ).fetchone()
                current = version
                if not existing or existing["thread"] != thread:
                    pending = db.execute("SELECT state FROM runs WHERE task=?", (task,))
                    require(
                        all(r["state"] in FINISHED for r in pending),
                        "busy",
                        "先取消或核对未结束的执行",
                    )
                    current = self.add_binding(db, task, version, thread, private=True)
                if actor != OWNER:
                    self.grant_private_history(db, task, actor)
                self._grant_default_desktop_queue(
                    db, task, actor, executor, opted_out=row["desktop_queue_opt_out"]
                )
                return {"binding_version": current}

            result = self.store.once(
                db, actor, key, "bind", [task, version, thread], bind
            )
            if workspace and not row["workspace"]:
                db.execute(
                    "UPDATE tasks SET workspace=? WHERE id=? AND binding=?",
                    (str(workspace), task, result["binding_version"]),
                )
            return result

    @staticmethod
    def add_binding(db, task, version, thread, private):
        executor = db.execute(
            "SELECT executor FROM tasks WHERE id=?", (task,)
        ).fetchone()[0]
        require(
            thread.startswith(AGY_PREFIX) == (executor == "agy"),
            "executor_mismatch",
            "任务与会话的执行器不一致",
        )
        existing = db.execute(
            "SELECT task FROM threads WHERE id=?", (thread,)
        ).fetchone()
        require(
            not existing or existing["task"] == task,
            "binding_conflict",
            "线程已归属另一任务",
        )
        db.execute("INSERT OR IGNORE INTO threads VALUES(?,?)", (thread, task))
        changed = db.execute(
            "UPDATE tasks SET binding=binding+1 WHERE id=? AND binding=?",
            (task, version),
        )
        require(changed.rowcount == 1, "stale_binding", "请刷新绑定")
        db.execute(
            "INSERT INTO bindings(task,version,thread,private,executor) VALUES(?,?,?,?,?)",
            (task, version + 1, thread, private, executor),
        )
        Store.event(db, task, None, "binding_updated")
        return version + 1
