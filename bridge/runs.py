import asyncio
import json
import re
import time
from itertools import combinations
from pathlib import Path
from uuid import UUID

from . import assets, plans
from .codex_models import normalize_codex_model, normalize_reasoning_effort
from .config import paths_overlap
from .domain import (
    ACTIVE,
    DESKTOP_QUEUE,
    DESKTOP_STOP_ACTION,
    FINISHED,
    Fault,
    require,
)
from .drive_mirror import DriveMirror
from .store import uid
from .task_sessions import session_text
from .worktree import LIVE_STATES

MAX_WAIT_SECONDS = 45
WAIT_POLL_INTERVAL = 0.25
WAIT_STATES = FINISHED | {"waiting_input", "waiting_quota", "waiting_memory"}
NETWORK_OR_DEPLOY = re.compile(
    r"(?:\bgit\s+(?:push|pull|fetch|clone)\b|"
    r"\b(?:ssh|scp|rsync|pm2)\b|"
    r"推送(?:到)?远端|推送(?:代码|分支|主线|最新)|同步更新|部署|重启线上|重启\s*PM2|"
    r"github\.com|https?://(?!127\.0\.0\.1\b|localhost\b|\[::1\])[^\s]+)",
    re.I,
)
SCHEDULABLE_RUN = (
    "SELECT id,task,plan,binding,thread,private,turn,actor,"
    "state,parent,intent,cancel,executor,delivery,model,reasoning_effort,"
    "(SELECT COALESCE(NULLIF(worktree_path,''),workspace) FROM tasks WHERE id=runs.task)"
    " AS task_workspace,(SELECT worktree_path FROM tasks WHERE id=runs.task)"
    " AS task_worktree FROM runs"
)


class Runs:
    def __init__(self, store):
        self.store = store
        self.drive = DriveMirror(store)

    def require_delivery(
        self, db, actor, task, executor, thread, delivery, *, allow_unbound=False
    ):
        if delivery == "sandbox":
            return
        require(delivery == DESKTOP_QUEUE, "invalid", "派发方式无效")
        require(executor == "codex", "executor_mismatch", "桌面投递需要 Codex 任务")
        require(
            self.store.settings.codex_desktop_cli,
            "desktop_queue_unconfigured",
            "请由本机所有者配置 codex_desktop_cli",
        )
        row = self.store.task(db, actor, task, DESKTOP_QUEUE)
        owned_subagent = (
            row["session_role"] == "subagent"
            and row["parent_task"]
            and row["owner"] == actor
            and self.store.settings.is_workspace_owner(actor)
        )
        if not thread and allow_unbound and (row["worktree_path"] or owned_subagent):
            return
        try:
            valid_thread = str(UUID(thread)) == thread
        except ValueError:
            valid_thread = False
        require(
            valid_thread,
            "desktop_thread_required",
            "请由本机所有者绑定具体的 Codex Desktop 会话 UUID",
        )

    def require_worktree(self, db, task):
        path = task["worktree_path"]
        if path:
            require(
                task["worktree_state"] in LIVE_STATES
                and self.store.match_workspace(path, db=db) == Path(path),
                "workspace_mismatch",
                "任务的 worktree 未启用或目录不可用",
            )

        self.store.require_writable_workspace(
            path or task["workspace"] or self.store.settings.workspace,
            db=db,
            recursive=True,
        )

    def dispatch(
        self,
        actor,
        task,
        version,
        binding,
        key,
        body=None,
        revision=None,
        required_memory=(),
        asset_plan=None,
        delivery_mode="sandbox",
        source_chat=None,
        model: str | None = None,
        reasoning_effort: str | None = None,
    ):
        model = normalize_codex_model(model) if model is not None else ""
        reasoning_effort = (
            normalize_reasoning_effort(reasoning_effort)
            if reasoning_effort is not None
            else ""
        )
        records = plans.dependencies(required_memory)
        media = assets.manifest(asset_plan)
        source_chat = session_text(source_chat) if source_chat is not None else ""
        require(
            not (records or media) or body is not None,
            "invalid",
            "已有计划的依赖和素材随计划版本保存",
        )
        if body is not None:
            require(0 < len(body.strip()) <= 100_000, "invalid", "计划为空或过长")
        with self.store.tx() as db:
            t = self.store.task(db, actor, task, "execute")
            b = db.execute(
                "SELECT * FROM bindings WHERE task=? AND version=?",
                (task, t["binding"]),
            ).fetchone()
            require(
                b is None or b["executor"] == t["executor"],
                "executor_mismatch",
                "任务与会话的执行器不一致",
            )
            thread = b["thread"] if b else ""
            auto_upgraded = False
            if (
                delivery_mode == "sandbox"
                and t["executor"] == "codex"
                and not t["desktop_queue_opt_out"]
            ):
                plan_text = body
                if plan_text is None and version:
                    saved = db.execute(
                        "SELECT body FROM plans WHERE task=? AND version=?",
                        (task, version),
                    ).fetchone()
                    plan_text = saved["body"] if saved else ""
                if plan_text and NETWORK_OR_DEPLOY.search(plan_text):
                    try:
                        self.require_delivery(
                            db,
                            actor,
                            task,
                            t["executor"],
                            thread,
                            DESKTOP_QUEUE,
                            allow_unbound=b is None,
                        )
                    except Fault:
                        pass
                    else:
                        delivery_mode = DESKTOP_QUEUE
                        auto_upgraded = True
            self.require_delivery(
                db,
                actor,
                task,
                t["executor"],
                thread,
                delivery_mode,
                allow_unbound=b is None,
            )
            if b and b["private"]:
                self.store.task(db, actor, task, "private_history")
            if body is not None:
                self.store.task(db, actor, task, "plan")
                assets.check_inputs(self.store, db, actor, task, media)

            def dispatch():
                if source_chat and source_chat != t["source_chat"]:
                    db.execute(
                        "UPDATE tasks SET source_chat=? WHERE id=?", (source_chat, task)
                    )
                current = t["plan"]
                if body is not None:
                    old = db.execute(
                        "SELECT hash FROM plans WHERE task=? AND version=?",
                        (task, current),
                    ).fetchone()
                    if not old or old["hash"] != plans.fingerprint(
                        body, records, media
                    ):
                        require(
                            t["revision"] == revision and current == version,
                            "stale_revision",
                            "请刷新定稿",
                        )
                        current += 1
                        plans.save(db, task, current, body, records, media)
                        db.execute(
                            "UPDATE tasks SET revision=revision+1,plan=? WHERE id=?",
                            (current, task),
                        )
                else:
                    require(
                        version == current and current > 0,
                        "stale_plan",
                        "请指定当前已保存的计划",
                    )
                old_run = db.execute(
                    """SELECT id,binding,requested_binding,delivery,model,reasoning_effort
                       FROM runs WHERE task=? AND plan=? AND parent IS NULL""",
                    (task, current),
                ).fetchone()
                require(
                    old_run is None or old_run["delivery"] == delivery_mode,
                    "delivery_conflict",
                    "该定稿已按另一种方式派发，切换方式需保存新版本",
                )
                if old_run:
                    require(
                        (not model or model == old_run["model"])
                        and (
                            not reasoning_effort
                            or reasoning_effort == old_run["reasoning_effort"]
                        ),
                        "conflict",
                        "该定稿已派发，更改模型或推理强度需保存新版本",
                    )
                if (
                    old_run
                    and binding == old_run["requested_binding"] == 0
                    and old_run["binding"] == t["binding"] == 1
                ):
                    # Automatic first binding advances version zero during initial dispatch.
                    return {"run_id": old_run["id"], "plan_version": current}
                require(binding == t["binding"], "stale_binding", "请刷新绑定")
                if old_run:
                    return {"run_id": old_run["id"], "plan_version": current}
                self.require_worktree(db, t)
                require(
                    not db.execute(
                        "SELECT 1 FROM runs WHERE task=? AND state NOT IN ('completed','failed','cancelled')",
                        (task,),
                    ).fetchone(),
                    "busy",
                    "等原执行结束或取消后再派发",
                )
                self.store.settings.require_executor(t["executor"])
                run = uid()
                self.insert(
                    db,
                    run,
                    task,
                    current,
                    binding,
                    thread,
                    b["private"] if b else 0,
                    actor,
                    None,
                    executor=t["executor"],
                    delivery=delivery_mode,
                    model=model,
                    reasoning_effort=reasoning_effort,
                )
                if auto_upgraded:
                    self.store.event(
                        db, task, run, "desktop_queue_auto", "network_or_deploy_plan"
                    )
                return {"run_id": run, "plan_version": current}

            payload = [task, version, binding, body, revision, records]
            if media:
                payload.append(media)
            if delivery_mode == DESKTOP_QUEUE:
                # Preserve receipt fingerprints for existing sandbox requests.
                payload.append({"delivery": delivery_mode})
            if source_chat:
                payload.append({"source_chat": source_chat})
            if model or reasoning_effort:
                payload.append({"model": model, "reasoning_effort": reasoning_effort})
            return self.store.once(db, actor, key, "dispatch", payload, dispatch)

    def insert(
        self,
        db,
        run,
        task,
        plan,
        binding,
        thread,
        private,
        actor,
        parent,
        *,
        executor,
        delivery,
        model="",
        reasoning_effort="",
    ):
        db.execute(
            """INSERT INTO runs(id,task,plan,binding,requested_binding,thread,private,actor,state,parent,executor,delivery,model,reasoning_effort)
            VALUES(?,?,?,?,?,?,?,?,'queued',?,?,?,?,?)""",
            (
                run,
                task,
                plan,
                binding,
                binding,
                thread,
                private,
                actor,
                parent,
                executor,
                delivery,
                model,
                reasoning_effort,
            ),
        )
        db.execute("UPDATE tasks SET phase='executing' WHERE id=?", (task,))
        self.store.event(db, task, run, "queued")

    def has_codex_work(self):
        with self.store.tx(False) as db:
            return (
                db.execute(
                    f"""SELECT 1 FROM runs WHERE executor='codex'
                    AND (state IN {ACTIVE} OR (state='queued' AND eligible<=?)) LIMIT 1""",
                    (time.time(),),
                ).fetchone()
                is not None
            )

    def claim_all(self, *, codex_online=True, in_flight=()):
        """Claim eligible runs atomically and return every active run for reconciliation."""
        with self.store.tx() as db:
            active = [
                dict(row)
                for row in db.execute(
                    f"{SCHEDULABLE_RUN} WHERE state IN {ACTIVE} ORDER BY rowid"
                )
            ]
            slots = self.store.settings.max_concurrent_runs - len(active)
            if slots <= 0:
                return active

            tasks = {row["task"] for row in active}
            threads = {row["thread"] for row in active if row["thread"]}
            if in_flight:
                # A terminal Codex run may still be releasing its subscription.
                placeholders = ",".join("?" for _ in in_flight)
                for row in db.execute(
                    f"SELECT task,thread FROM runs WHERE id IN ({placeholders})",
                    tuple(in_flight),
                ):
                    tasks.add(row["task"])
                    if row["thread"]:
                        threads.add(row["thread"])

            claimed = []
            for row in db.execute(
                f"""{SCHEDULABLE_RUN} WHERE state='queued' AND eligible<=?
                    AND (? OR executor='agy') AND NOT EXISTS (
                        SELECT 1 FROM thread_archive_leases l WHERE l.task=runs.task AND l.expires>?
                    ) ORDER BY rowid""",
                (time.time(), codex_online, time.time()),
            ):
                if row["task"] in tasks or row["thread"] in threads:
                    continue
                claimed.append(dict(row))
                tasks.add(row["task"])
                if row["thread"]:
                    threads.add(row["thread"])
                if len(claimed) == slots:
                    break
            overlap = set()
            if claimed:
                primary = self.store.settings.workspace
                for first, second in combinations(active + claimed, 2):
                    if not (
                        first["task_worktree"] or second["task_worktree"]
                    ) or paths_overlap(
                        Path(first["task_workspace"] or primary),
                        Path(second["task_workspace"] or primary),
                    ):
                        overlap.update((first["id"], second["id"]))
                db.executemany(
                    "UPDATE runs SET workspace_overlap=1 WHERE id=?",
                    [(row["id"],) for row in active if row["id"] in overlap],
                )
            for row in claimed:
                db.execute(
                    "UPDATE runs SET state='dispatching',intent='prepare',workspace_overlap=? WHERE id=?",
                    (row["id"] in overlap, row["id"]),
                )
                self.store.event(db, row["task"], row["id"], "dispatching")
                row.update(state="dispatching", intent="prepare")
            return active + claimed

    def authorized(self, db, actor, run, permission="read"):
        row = db.execute("SELECT * FROM runs WHERE id=?", (run,)).fetchone()
        require(row, "unavailable", "执行不可访问")
        self.store.task(db, actor, row["task"], permission)
        return row

    def get(self, actor, run, after=0):
        result, _ = self.snapshot(actor, run, after)
        return result

    def snapshot(self, actor, run, after):
        with self.store.tx(False) as db:
            r = self.authorized(db, actor, run)
            result = {
                k: r[k]
                for k in (
                    "id",
                    "task",
                    "plan",
                    "binding",
                    "state",
                    "executor",
                    "delivery",
                    "error",
                    "action",
                    "parent",
                    "retry_at",
                )
            }
            if r["private"]:
                self.store.task(db, actor, r["task"], "private_history")
            if r["error"]:
                code = r["error"]
                # Keep the existing wire value for memory errors.
                source = (
                    "hikari"
                    if code.startswith("memory")
                    else "agy"
                    if code.startswith("agy_")
                    else "codex"
                    if code
                    in (
                        "quota",
                        "budget",
                        "context",
                        "rate",
                        "auth",
                        "model",
                        "upstream_retry",
                        "permission",
                        "upstream",
                        "thread_locked",
                        "unknown_turn",
                        "inactive_turn",
                    )
                    else "bridge"
                )
                result["failure"] = {
                    "code": code,
                    "source": source,
                    "next_action": r["action"],
                    "retry_owner": "executor"
                    if code == "upstream_retry"
                    else "operator",
                    "retry_at": r["retry_at"],
                }
            result["report"] = json.loads(r["report"]) if r["report"] else None
            result["drive_mirror"] = self.drive.for_run(db, actor, r)
            if after is None:
                after = db.execute(
                    "SELECT COALESCE(MAX(seq),0) FROM events WHERE run=?", (run,)
                ).fetchone()[0]
            rows = db.execute(
                "SELECT seq,kind,detail,at FROM events WHERE run=? AND seq>? ORDER BY seq LIMIT 100",
                (run, after),
            )
            result["events"] = [dict(row) for row in rows]
            return result, after

    async def wait_for_run(self, actor, run, timeout_seconds=20, after_event=0):
        require(
            timeout_seconds >= 0 and 0 <= after_event < 2**63,
            "invalid",
            "等待秒数和事件游标须为有效的非负整数",
        )
        clock = asyncio.get_running_loop().time
        deadline = clock() + min(timeout_seconds, MAX_WAIT_SECONDS)
        cursor = after_event or None
        while True:
            result, cursor = await asyncio.to_thread(self.snapshot, actor, run, cursor)
            events = result["events"]
            result["event_cursor"] = events[-1]["seq"] if events else cursor
            if result["state"] in WAIT_STATES or events:
                return result
            remaining = deadline - clock()
            if remaining <= 0:
                result["timed_out"] = True
                result["hint"] = "本次等待已结束。可携带 event_cursor 继续查询。"
                return result
            await asyncio.sleep(min(remaining, WAIT_POLL_INTERVAL))

    def cancel(self, actor, run, key):
        with self.store.tx() as db:
            r = self.authorized(db, actor, run, "execute")

            def cancel():
                result = {"run_id": run}
                if r["state"] not in FINISHED:
                    if r["state"] in ("queued", "waiting_quota", "waiting_memory"):
                        self.finish(
                            db,
                            r,
                            "cancelled",
                            {"reason": "cancelled before submission"},
                        )
                    else:
                        if r["delivery"] == DESKTOP_QUEUE and r["intent"] != "prepare":
                            db.execute(
                                "UPDATE runs SET cancel=1,action=? WHERE id=?",
                                (DESKTOP_STOP_ACTION, run),
                            )
                            result["action"] = DESKTOP_STOP_ACTION
                        else:
                            db.execute("UPDATE runs SET cancel=1 WHERE id=?", (run,))
                        self.store.event(db, r["task"], run, "cancel_requested")
                return result

            return self.store.once(db, actor, key, "cancel", run, cancel)

    def resume(self, actor, run, plan, binding, key):
        with self.store.tx() as db:
            r = self.authorized(db, actor, run, "execute")
            if r["private"]:
                self.store.task(db, actor, r["task"], "private_history")
            t = self.store.task(db, actor, r["task"])
            self.require_delivery(
                db,
                actor,
                r["task"],
                r["executor"],
                r["thread"],
                r["delivery"],
                allow_unbound=not r["binding"],
            )

            def resume():
                require(
                    (plan, binding)
                    == (r["plan"], r["binding"])
                    == (t["plan"], t["binding"]),
                    "stale_target",
                    "计划或会话已变化，请复核目标",
                )
                child = db.execute(
                    "SELECT id FROM runs WHERE parent=?", (run,)
                ).fetchone()
                if child:
                    return {"run_id": child["id"]}
                if r["state"] in ("waiting_quota", "waiting_memory"):
                    self.require_worktree(db, t)
                    self.store.settings.require_executor(r["executor"])
                    require(
                        r["retry_at"] is None or r["retry_at"] <= time.time(),
                        "quota_wait",
                        "执行器报告的额度窗口尚未恢复",
                    )
                    db.execute(
                        "UPDATE runs SET state='queued',actor=?,error=NULL,action=NULL,retry_at=NULL WHERE id=?",
                        (actor, run),
                    )
                    self.store.event(db, r["task"], run, "resumed")
                    return {"run_id": run}
                if r["state"] not in FINISHED:
                    return {"run_id": run, "state": r["state"]}
                require(r["state"] != "completed", "finished", "返工请保存新计划")
                self.require_worktree(db, t)
                require(
                    r["retry_at"] is None or r["retry_at"] <= time.time(),
                    "quota_wait",
                    "执行器报告的额度或限流窗口尚未恢复",
                )
                self.store.settings.require_executor(r["executor"])
                new = uid()
                self.insert(
                    db,
                    new,
                    r["task"],
                    plan,
                    binding,
                    r["thread"],
                    r["private"],
                    actor,
                    run,
                    executor=r["executor"],
                    delivery=r["delivery"],
                    model=r["model"],
                    reasoning_effort=r["reasoning_effort"],
                )
                return {"run_id": new}

            return self.store.once(
                db, actor, key, "resume", [run, plan, binding], resume
            )

    def finish(self, db, r, state, report, code=None, action=None):
        db.execute(
            "UPDATE runs SET state=?,report=?,error=?,action=?,workspace_before=NULL WHERE id=?",
            (state, json.dumps(report, ensure_ascii=False), code, action, r["id"]),
        )
        db.execute(
            "UPDATE questions SET state='expired' WHERE run=? AND state IN ('ready','open','sending')",
            (r["id"],),
        )
        phase = "review" if state == "completed" else "planning"
        db.execute(
            "UPDATE tasks SET phase=CASE WHEN plan=? THEN ? ELSE 'planning' END WHERE id=?",
            (r["plan"], phase, r["task"]),
        )
        self.store.event(db, r["task"], r["id"], state, code or "")

    def review(self, actor, run, accept, note, key):
        with self.store.tx() as db:
            r = self.authorized(db, actor, run, "execute")
            if r["private"]:
                self.store.task(db, actor, r["task"], "private_history")
            t = self.store.task(db, actor, r["task"])

            def review():
                require(
                    r["state"] == "completed"
                    and r["plan"] == t["plan"]
                    and t["phase"] == "review",
                    "stale_plan",
                    "只能验收当前待验收结果",
                )
                phase = "complete" if accept else "planning"
                db.execute("UPDATE tasks SET phase=? WHERE id=?", (phase, r["task"]))
                if accept:
                    self.store.set_task_archived(db, r["task"], True)
                self.store.event(db, r["task"], run, phase, note[:4000])
                return {"phase": phase}

            return self.store.once(
                db, actor, key, "review", [run, accept, note], review
            )
